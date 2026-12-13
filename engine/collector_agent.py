"""Tier 2 커스텀 지표 수집 에이전트 (Collector Agent).

- specs/{종목명}/sources.md의 CollectionGuide를 입력받아
  1) 관측 캐시(data/observations/{ticker}.jsonl)를 먼저 확인(Cache-First),
  2) 갱신이 필요한 경우에만 컨텍스트(research/ 리포트, DART 공시, 웹)를 모아
     collector_agent(LLM Structured Output)로 관측치를 추출·검증 후 캐시와 실행 로그에 기록한다.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from engine.collection_guides import CollectionGuide, SourceChannel, ValueType
from engine.extract_assumptions import extract_text_from_bytes
from engine.llm_retry import get_gemini_api_key
from engine.observation_store import (
    DEFAULT_COLLECTOR_RUNS_PATH,
    DEFAULT_OBSERVATIONS_DIR,
    CollectorRunRecord,
    MetricObservation,
    compute_next_refresh_at,
    extract_source_domain,
    get_latest_observation,
    record_collector_run,
    record_observation,
)
from engine.prompts import compose_agent_prompt
from engine.research_loader import DEFAULT_RESEARCH_DIR, discover_research_files
from mcp_servers.db_readonly import query_recent_dart_filings_from_db
from mcp_servers.external_fetcher import fetch_google_news_rss

logger = logging.getLogger("hr_ax_monitor.collector_agent")

DEFAULT_COLLECTOR_ROLE_PATH = Path("roles/collector_agent.md")
DEFAULT_COLLECTOR_SKILL_PATH = Path("skills/collect_custom_metric.md")


class CollectorExtractionResult(BaseModel):
    """collector_agent의 구조화 추출 결과 (환각 차단용 근거 필드 강제)."""

    found: bool = Field(..., description="원문에서 지침에 부합하는 유효 관측치를 찾았는지 여부")
    value: float | None = Field(default=None, description="추출된 정량 수치 (비정형 지표는 None)")
    unit: str = Field(default="", description="관측 수치 단위")
    period: str = Field(default="", description="관측 대상 기간 (예: 2026-Q3, 2026-11)")
    as_of: str = Field(default="", description="발표일 또는 관측 기준일 (YYYY-MM-DD)")
    value_type: ValueType = Field(default="actual", description="actual | guidance | estimate | proxy")
    source_type: SourceChannel = Field(default="broker_report", description="실제 채택된 출처 유형")
    source_ref: str = Field(default="", description="채택된 출처 파일명·공시번호·URL")
    evidence_quote: str = Field(default="", description="원문 발췌 문장 (found=True 시 필수)")
    payload_note: str = Field(default="", description="복합/보조 관측 정보 요약 (선택)")
    reason: str = Field(default="", description="추출 또는 미발견 사유 (한국어 1~2문장)")


CollectorExtractorFn = Callable[[CollectionGuide, str, list[dict[str, Any]], str], CollectorExtractionResult]


@dataclass(frozen=True)
class CollectionOutcome:
    observation: MetricObservation | None
    from_cache: bool
    found: bool
    staleness_days: int | None = None
    is_stale: bool = False
    reason: str = ""


def _extract_keyword_windows(text: str, keywords: list[str], *, max_chars: int = 3000) -> str:
    """긴 리포트 텍스트에서 키워드 주변 문맥만 발췌해 토큰을 절약한다."""
    clean = text.strip()
    if not clean:
        return ""
    if not keywords or len(clean) <= max_chars:
        return clean[:max_chars]

    lower_text = clean.lower()
    windows: list[str] = []
    seen_spans: list[tuple[int, int]] = []
    radius = 350

    for kw in keywords:
        token = kw.strip().lower()
        if not token:
            continue
        start = 0
        hits = 0
        while hits < 3:
            idx = lower_text.find(token, start)
            if idx == -1:
                break
            w_start = max(0, idx - radius)
            w_end = min(len(clean), idx + len(token) + radius)
            if not any(not (w_end < s or w_start > e) for s, e in seen_spans):
                seen_spans.append((w_start, w_end))
                windows.append(clean[w_start:w_end].strip())
            start = idx + len(token)
            hits += 1

    if not windows:
        return clean[:max_chars]
    joined = "\n...\n".join(windows)
    return joined[:max_chars]


def gather_collection_context(
    guide: CollectionGuide,
    *,
    as_of_date: str | None = None,
    company_name: str = "",
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    enable_external_fetch: bool = False,
    max_reports: int = 5,
) -> list[dict[str, Any]]:
    """CollectionGuide의 preferred_sources 순서에 따라 원문 컨텍스트 후보를 수집한다."""
    ref_date = (as_of_date or date.today().isoformat())[:10]
    contexts: list[dict[str, Any]] = []

    for channel in guide.preferred_sources:
        if channel == "broker_report":
            files = [
                f
                for f in discover_research_files(research_dir=research_dir)
                if f.ticker == guide.ticker
                and (not f.report_date or f.report_date <= ref_date)
            ]
            files.sort(key=lambda f: (f.report_date or "", f.filename), reverse=True)
            for info in files[:max_reports]:
                try:
                    raw_text = extract_text_from_bytes(info.path.name, info.path.read_bytes())
                except Exception as exc:
                    logger.debug("Skipping unreadable report %s: %s", info.path, exc)
                    continue
                snippet = _extract_keyword_windows(raw_text, guide.search_keywords, max_chars=2500)
                if snippet:
                    contexts.append(
                        {
                            "source_type": "broker_report",
                            "source_ref": f"broker_report:{info.broker}/{info.filename}",
                            "date": info.report_date or ref_date,
                            "text": snippet,
                        }
                    )

        elif channel == "dart":
            try:
                recent = query_recent_dart_filings_from_db(
                    guide.ticker,
                    as_of_date=ref_date,
                    limit=10,
                )
            except Exception as exc:
                logger.debug("DART DB lookup failed for %s: %s", guide.ticker, exc)
                recent = None
            if recent and recent.get("filings"):
                lines = [
                    f"- ({f.get('published_at', '')}) {f.get('title', '')} [{f.get('article_id', '')}]"
                    for f in recent["filings"]
                ]
                contexts.append(
                    {
                        "source_type": "dart",
                        "source_ref": f"dart:{guide.ticker}_recent_filings",
                        "date": (recent.get("latest_disclosure_datetime") or ref_date)[:10],
                        "text": "\n".join(lines),
                    }
                )

        elif channel == "web" and enable_external_fetch:
            keywords = guide.search_keywords or [guide.name]
            try:
                rss = fetch_google_news_rss(
                    keywords[:4],
                    company_name=company_name or None,
                    as_of_date=ref_date,
                    lookback_days=30,
                    max_items=6,
                )
                articles = rss.get("articles") or []
                if articles:
                    lines = [
                        f"- ({a.get('published_at', '')}) {a.get('title', '')} — {a.get('snippet', '')} ({a.get('url', '')})"
                        for a in articles
                    ]
                    contexts.append(
                        {
                            "source_type": "web",
                            "source_ref": guide.reference_urls[0] if guide.reference_urls else "google_news_rss",
                            "date": ref_date,
                            "text": "\n".join(lines),
                        }
                    )
            except Exception as exc:
                logger.warning("External web RSS fetch failed for %s: %s", guide.query_key, exc)

    return contexts


def _extract_with_gemini(
    guide: CollectionGuide,
    as_of_date: str,
    contexts: list[dict[str, Any]],
    system_instruction: str,
) -> CollectorExtractionResult:
    from google import genai
    from google.genai import types

    context_blocks: list[str] = []
    for idx, ctx in enumerate(contexts[:8], start=1):
        context_blocks.append(
            f"--- 컨텍스트 #{idx} [{ctx.get('source_type')} | {ctx.get('source_ref')} | {ctx.get('date')}] ---\n"
            f"{ctx.get('text', '')}"
        )

    user_prompt = (
        f"[기준일(as_of_date)] {as_of_date}\n"
        f"[종목코드] {guide.ticker}\n"
        f"[지표명] {guide.name} (`{guide.query_key}`)\n"
        f"[목표 단위] {guide.unit or '없음'} | [요구 값 유형] {guide.value_type}\n"
        f"[탐색 키워드] {', '.join(guide.search_keywords) if guide.search_keywords else '없음'}\n"
        f"[참고 URL] {', '.join(guide.reference_urls) if guide.reference_urls else '없음'}\n"
        f"[수집 지침]\n{guide.instructions}\n\n"
        f"=== 원문 컨텍스트 ===\n" + "\n\n".join(context_blocks)
    )

    client = genai.Client(api_key=get_gemini_api_key("flash"))
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    resp = client.models.generate_content(
        model=model,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=CollectorExtractionResult,
            temperature=0.0,
        ),
    )
    return CollectorExtractionResult.model_validate_json(resp.text)


def _validate_extraction_guardrail(result: CollectorExtractionResult) -> CollectorExtractionResult:
    """환각 차단: 근거 문장·출처·관측값이 누락된 found=True 결과를 강등한다."""
    if not result.found:
        return result
    if not result.evidence_quote.strip():
        return result.model_copy(
            update={
                "found": False,
                "value": None,
                "reason": "환각 차단 가드레일: evidence_quote가 누락되어 관측치를 채택하지 않음",
            }
        )
    if not result.source_ref.strip():
        return result.model_copy(
            update={
                "found": False,
                "value": None,
                "reason": "환각 차단 가드레일: source_ref가 누락되어 관측치를 채택하지 않음",
            }
        )
    if result.value is None and not result.payload_note.strip():
        return result.model_copy(
            update={
                "found": False,
                "reason": "환각 차단 가드레일: value와 payload_note가 모두 비어 있음",
            }
        )
    return result


def collect_metric_for_guide(
    guide: CollectionGuide,
    *,
    as_of_date: str | None = None,
    company_name: str = "",
    force_refresh: bool = False,
    enable_external_fetch: bool = False,
    observations_dir: Path = DEFAULT_OBSERVATIONS_DIR,
    runs_path: Path = DEFAULT_COLLECTOR_RUNS_PATH,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    role_path: Path = DEFAULT_COLLECTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_COLLECTOR_SKILL_PATH,
    extractor: CollectorExtractorFn | None = None,
) -> CollectionOutcome:
    """Cache-First로 커스텀 지표를 조회하고, 갱신 필요 시에만 collector_agent를 실행한다."""
    ref_date = (as_of_date or date.today().isoformat())[:10]

    if guide.status != "ACTIVE":
        return CollectionOutcome(
            observation=None,
            from_cache=False,
            found=False,
            reason=f"수집 지침 '{guide.query_key}'가 INACTIVE 상태입니다.",
        )

    # 1) Cache-First 조회
    cached = get_latest_observation(
        guide.ticker,
        guide.query_key,
        as_of_date=ref_date,
        max_staleness_days=guide.max_staleness_days,
        observations_dir=observations_dir,
    )
    if cached is not None and not cached.is_refresh_due and not force_refresh:
        return CollectionOutcome(
            observation=cached.observation,
            from_cache=True,
            found=True,
            staleness_days=cached.staleness_days,
            is_stale=cached.is_stale,
            reason="관측 캐시 신선도 유효 (LLM 호출 생략)",
        )

    # 2) 컨텍스트 수집
    contexts = gather_collection_context(
        guide,
        as_of_date=ref_date,
        company_name=company_name,
        research_dir=research_dir,
        enable_external_fetch=enable_external_fetch,
    )
    if not contexts and extractor is None:
        record_collector_run(
            CollectorRunRecord(
                ticker=guide.ticker,
                metric_key=guide.query_key,
                source_domain=extract_source_domain(
                    guide.reference_urls[0] if guide.reference_urls else "no_context"
                ),
                source_ref="",
                found=False,
                success=True,
                error="수집 가능한 원문 컨텍스트 없음",
            ),
            runs_path=runs_path,
        )
        return CollectionOutcome(
            observation=cached.observation if cached is not None else None,
            from_cache=cached is not None,
            found=False,
            staleness_days=cached.staleness_days if cached is not None else None,
            is_stale=cached.is_stale if cached is not None else False,
            reason="수집 가능한 원문 컨텍스트(리포트/공시/웹)가 없습니다.",
        )

    # 3) collector_agent 실행
    system_instruction = compose_agent_prompt(role_path, skill_path)
    run_extractor = extractor or _extract_with_gemini
    try:
        raw_res = run_extractor(guide, ref_date, contexts, system_instruction)
        checked = _validate_extraction_guardrail(raw_res)
    except Exception as exc:
        logger.warning("collector_agent failed for %s/%s: %s", guide.ticker, guide.query_key, exc)
        record_collector_run(
            CollectorRunRecord(
                ticker=guide.ticker,
                metric_key=guide.query_key,
                source_domain=extract_source_domain(
                    guide.reference_urls[0] if guide.reference_urls else "collector_error"
                ),
                source_ref="",
                found=False,
                success=False,
                error=str(exc),
            ),
            runs_path=runs_path,
        )
        return CollectionOutcome(
            observation=cached.observation if cached is not None else None,
            from_cache=cached is not None,
            found=False,
            staleness_days=cached.staleness_days if cached is not None else None,
            is_stale=True if cached is not None else False,
            reason=f"수집 에이전트 실행 실패: {exc}",
        )

    source_domain = extract_source_domain(
        checked.source_ref or (guide.reference_urls[0] if guide.reference_urls else "unknown")
    )
    record_collector_run(
        CollectorRunRecord(
            ticker=guide.ticker,
            metric_key=guide.query_key,
            source_domain=source_domain,
            source_ref=checked.source_ref,
            found=checked.found,
            success=True,
        ),
        runs_path=runs_path,
    )

    if not checked.found:
        return CollectionOutcome(
            observation=cached.observation if cached is not None else None,
            from_cache=cached is not None,
            found=False,
            staleness_days=cached.staleness_days if cached is not None else None,
            is_stale=cached.is_stale if cached is not None else False,
            reason=checked.reason or "원문에서 유효한 관측치를 찾지 못했습니다.",
        )

    obs_as_of = (
        checked.as_of[:10]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", (checked.as_of or "")[:10])
        else ref_date
    )
    obs = MetricObservation(
        metric_key=guide.query_key,
        ticker=guide.ticker,
        period=checked.period or obs_as_of,
        as_of=obs_as_of,
        value=checked.value,
        unit=checked.unit or guide.unit,
        value_type=checked.value_type,
        payload={"note": checked.payload_note} if checked.payload_note.strip() else {},
        source_type=checked.source_type,
        source_ref=checked.source_ref,
        evidence_quote=checked.evidence_quote,
        refresh_cycle=guide.refresh_cycle,
        next_refresh_at=compute_next_refresh_at(obs_as_of, guide.refresh_cycle),
    )
    record_observation(obs, observations_dir=observations_dir)

    return CollectionOutcome(
        observation=obs,
        from_cache=False,
        found=True,
        staleness_days=0,
        is_stale=False,
        reason=checked.reason or "신규 관측치 추출 및 캐시 저장 완료",
    )


def collect_all_guides_for_ticker(
    ticker: str,
    *,
    as_of_date: str | None = None,
    company_name: str = "",
    force_refresh: bool = False,
    enable_external_fetch: bool = False,
) -> list[tuple[CollectionGuide, CollectionOutcome]]:
    """종목의 specs/{종목명}/sources.md 내 모든 ACTIVE 수집 지침을 순회 실행한다."""
    from engine.collection_guides import load_collection_guides

    guides = load_collection_guides(ticker, company=company_name)
    results: list[tuple[CollectionGuide, CollectionOutcome]] = []
    for guide in guides:
        if guide.status != "ACTIVE":
            continue
        outcome = collect_metric_for_guide(
            guide,
            as_of_date=as_of_date,
            company_name=company_name,
            force_refresh=force_refresh,
            enable_external_fetch=enable_external_fetch,
        )
        results.append((guide, outcome))
    return results


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run Tier 2 collector_agent for a ticker's sources.md")
    parser.add_argument("--ticker", required=True, help="6-digit KRX ticker (e.g., 047050)")
    parser.add_argument("--company", default="", help="Optional company name")
    parser.add_argument("--as-of-date", default=None, help="Reference date YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="Ignore fresh cache and re-collect")
    parser.add_argument("--external", action="store_true", help="Enable external web RSS fetch")
    args = parser.parse_args()

    for g, out in collect_all_guides_for_ticker(
        args.ticker,
        as_of_date=args.as_of_date,
        company_name=args.company,
        force_refresh=args.force,
        enable_external_fetch=args.external,
    ):
        val_str = f"{out.observation.value} {out.observation.unit}" if out.observation else "NONE"
        print(
            f"[{g.query_key}] found={out.found} from_cache={out.from_cache} "
            f"val={val_str} | {out.reason}"
        )
