from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from engine.catalog import format_catalog_for_prompt
from engine.llm_retry import gemini_retry_delay, get_gemini_api_key
from engine.prompts import compose_agent_prompt
from engine.research_loader import (
    DEFAULT_RESEARCH_DIR,
    ResearchFileInfo,
    discover_research_files,
    parse_research_file_info,
)
from engine.schemas import (
    AssumptionRule,
    AssumptionRuleSet,
    enforce_quality_gate,
)
from engine.spec_markdown import (
    DEFAULT_SPECS_DIR,
    broker_spec_file_path,
    load_broker_spec_markdown,
    load_spec_markdown,
    load_spec_state,
    parse_spec_markdown,
    resolve_spec_file_path,
    save_broker_spec_markdown,
    save_spec_state,
    spec_file_path,
    upsert_spec_markdown,
)
from engine.storage import DEFAULT_RULES_DIR, UpsertResult, load_rules, save_rules, upsert_rules

logger = logging.getLogger("hr_ax_monitor.extract")

DEFAULT_EXTRACTOR_ROLE_PATH = Path("roles/extractor_agent.md")
DEFAULT_EXTRACT_SKILL_PATH = Path("skills/extract_assumptions.md")

ExtractorFn = Callable[[str, str, list[Path] | None, str], AssumptionRuleSet]


def load_extract_skill(skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH) -> str:
    """skills/extract_assumptions.md 도메인 스킬 본문을 로드한다."""
    if not skill_path.exists():
        raise FileNotFoundError(f"Extract skill file not found: {skill_path}")
    return skill_path.read_text(encoding="utf-8")


def extract_text_from_bytes(filename: str, data: bytes) -> str:
    """TXT/MD/PDF 바이트에서 텍스트를 안전하게 추출한다 (인코딩 폴백 및 빈 PDF 검사)."""
    suffix = Path(filename).suffix.lower()
    if suffix in {".txt", ".md"}:
        for encoding in ("utf-8", "utf-8-sig", "cp949", "euc-kr"):
            try:
                text = data.decode(encoding)
                if not text.strip():
                    raise ValueError(f"업로드된 파일 '{filename}'의 내용이 비어 있습니다.")
                return text
            except UnicodeDecodeError:
                continue
        raise ValueError(
            f"파일 '{filename}'의 문자 인코딩을 해석할 수 없습니다 (UTF-8/CP949/EUC-KR 실패)."
        )

    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages_text = [page.extract_text() or "" for page in reader.pages]
        joined = "\n".join(pages_text).strip()
        if not joined:
            raise ValueError(
                f"PDF 파일 '{filename}'에서 추출 가능한 텍스트가 없습니다. 스캔본 이미지 PDF인 경우 페이지 이미지를 첨부하세요."
            )
        return joined

    raise ValueError(f"지원하지 않는 텍스트 파일 형식입니다: {filename}")


def _build_extractor_system_prompt(
    role_path: Path,
    skill_path: Path,
    existing_rules: list[AssumptionRule],
    as_of_date: str | None = None,
    *,
    broker_snapshot_mode: bool = False,
    broker_name: str = "",
) -> str:
    base_prompt = compose_agent_prompt(role_path, skill_path)
    catalog_section = format_catalog_for_prompt()
    ref_date = as_of_date or date.today().isoformat()

    existing_lines = ""
    if existing_rules:
        if broker_snapshot_mode:
            summary_items = [
                f"- {r.hypothesis_id} ({r.status} | {r.execution_mode} | deadline={r.deadline} | source_date={r.source_date}): {r.name} | condition={r.condition}"
                for r in existing_rules
            ]
            existing_lines = (
                f"\n\n=== EXISTING BROKER SNAPSHOT ({broker_name}) ===\n"
                "아래는 이 증권사의 직전 스냅샷 가설 목록이다. 신규 리포트 기준으로 여전히 유효한 가설은 기존 hypothesis_id를 유지해 최신 수치/기한으로 갱신하고, "
                "이미 종료된 과거 분기 실적·만료 가설·최신 리포트로 대체된 구형 가정은 반드시 제거(반환 목록에서 제외)하라.\n"
                + "\n".join(summary_items)
            )
        else:
            summary_items = [
                f"- {r.hypothesis_id} ({r.status} | {r.execution_mode}): {r.name}"
                for r in existing_rules
            ]
            existing_lines = (
                "\n\n=== EXISTING RULES FOR THIS TICKER (동일 가설 재파싱 시 기존 hypothesis_id 유지) ===\n"
                + "\n".join(summary_items)
            )

    broker_mode_block = ""
    if broker_snapshot_mode:
        broker_mode_block = (
            f"\n\n=== BROKER SNAPSHOT UPDATE MODE (Stage 1A: {broker_name}) ===\n"
            f"- 기준일({ref_date}) 현재 시점에서 '{broker_name}'가 주시하는 **실적 발표 이전 사업부 실적 예측 선행 변수(Leading Drivers) 4~8개**만 정선해 완전한 최신 스냅샷을 반환하라.\n"
            "- [추출 제외 - 사후 결과치] 목표주가/적정주가, 단순 전사·사업부 연간/분기 영업이익(OP)·매출 절대 달성 목표, 단순 예상 DPS는 실적 발표일에야 확인되는 사후 결과치이므로 절대 추출하지 마라.\n"
            "- [집중 추출 - 선행 드라이버] 각 사업부 실적을 사전에 추측할 수 있는 지표에 집중하라: ① 가격/매크로(P: WTI/Brent 유가, Henry Hub 천연가스, CPO 팜유가, SMP 전력가격, AUD/KRW·USD/KRW 환율), ② 물량·가동률·증설(Q: 세넥스/미얀마 생산·판매량, 팜 수확량·CPO 판매량·정제공장 가동률, 광양 LNG 터미널 저장용량·준공, 마셀러스 가스전 거래종결·생산 개시, 미얀마 4단계 공정 일정), ③ 원가·스프레드(C: 단위비용, 생산원가), ④ 정책·규제·수급 이벤트(인니 B50·수출세·DMO, 장기 오프테이크, M&A, 대주주 PRS 매각 등).\n"
            "- 카탈로그에 없는 선행 지표(CPO 가격, SMP, 정제 가동률, 가스전 생산량 등)는 억지로 dart_mcp에 매핑하지 말고 source={'provider':'none','query_key':'none'}, status='NO_SOURCE'로 분류하라.\n"
            f"- 시간순으로 제공되는 리포트 중 최신 리포트가 구형 가정을 대체(Supersede)하며, 이미 종료된 과거 분기 실적이나 deadline < {ref_date}인 만료 가설은 절대 포함하지 마라.\n"
            "- hypothesis_id는 증권사명/순번(예: hana_01) 없이 의미 기반 스네이크 케이스(예: posco_marcellus_henry_hub_floor, posco_cpo_price_floor, posco_palm_refinery_utilization)로 작성하라.\n"
            "- 방향 정합성: 가격·환율·판매량·가동률 유지 가정은 훼손 조건(BAD, < 또는 <=), 비용 상한은 상방 이탈(BAD, > 또는 >=)로 작성하고, monitoring_method의 '미만/하회' vs '이상/초과'와 condition.operator가 반드시 일치해야 한다.\n"
            "- 원문에 직접 등장하지 않은 규제 키워드(예: ADGSM 등)를 카탈로그 설명에서 역유추해 추가하지 마라.\n"
            "- 각 가설의 source_date에는 해당 가설을 뒷받침/최신화한 리포트 발간일(YYYY-MM-DD)을 기록하고, evidence_quote에는 원문 근거와 리포트 발간일/위치를 명시하라.\n"
        )

    return (
        f"{base_prompt}\n\n"
        f"=== REFERENCE DATE (as_of_date) ===\n"
        f"기준일: {ref_date}\n\n"
        f"=== DATA SOURCE CATALOG ===\n"
        f"{catalog_section}{broker_mode_block}{existing_lines}"
    )


def _extract_with_openai(
    report_text: str,
    ticker: str,
    image_paths: list[Path] | None,
    system_prompt: str,
) -> AssumptionRuleSet:
    import base64
    from openai import OpenAI

    client = OpenAI()
    user_content: list[dict] = [
        {
            "type": "text",
            "text": (
                f"대상 종목 코드(ticker): {ticker}\n\n"
                f"아래 리서치 리포트에서 핵심 투자 가정을 추출하라.\n\n{report_text}"
            ),
        }
    ]
    for img_path in image_paths or []:
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        ext = img_path.suffix.lower().lstrip(".") or "png"
        mime = "jpeg" if ext in {"jpg", "jpeg"} else ext
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/{mime};base64,{b64}"},
            }
        )

    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    response = client.beta.chat.completions.parse(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        response_format=AssumptionRuleSet,
        temperature=0.0,
    )
    parsed = response.choices[0].message.parsed
    if parsed is None:
        raise RuntimeError("OpenAI structured output returned None")
    return parsed


def _extract_with_gemini(
    report_text: str,
    ticker: str,
    image_paths: list[Path] | None,
    system_prompt: str,
) -> AssumptionRuleSet:
    from google import genai
    from google.genai import types
    from pydantic import BaseModel, Field

    class _GeminiSubMetric(BaseModel):
        metric: str = ""
        operator: str = ""
        target_value: float | None = None
        unit: str = ""

    class _GeminiCondition(BaseModel):
        eval_mode: str = Field(default="", description="NUMERIC | EVENT | 빈 문자열(AGENT 또는 미확정)")
        operator: str = Field(default="", description="< | <= | > | >= | == (NUMERIC 전용)")
        target_value: float | None = Field(default=None, description="NUMERIC 임계치")
        unit: str = Field(default="", description="단위 (예: USD/bbl, KRW, 억원, %)")
        lag_months: int | None = Field(default=None, description="월 시차 (해당 시)")
        keywords: list[str] = Field(default_factory=list, description="EVENT 키워드 목록")
        sub_metric: _GeminiSubMetric | None = None

    class _GeminiSource(BaseModel):
        provider: str = Field(default="none", description="market_mcp | dart_mcp | news_mcp | none")
        query_key: str = Field(default="none", description="카탈로그 query_key 또는 none")

    class _GeminiRule(BaseModel):
        hypothesis_id: str
        ticker: str
        segment: str
        type: str = Field(description="asset | fundamental | disclosure | news")
        name: str
        asset_name: str
        monitoring_context: str
        monitoring_method: str
        execution_mode: str = Field(default="DETERMINISTIC", description="DETERMINISTIC | AGENT")
        polarity: str = Field(description="GOOD | BAD")
        severity: str = Field(description="HIGH | MEDIUM | LOW")
        condition: _GeminiCondition = Field(default_factory=_GeminiCondition)
        source: _GeminiSource = Field(default_factory=_GeminiSource)
        deadline: str = Field(description="YYYY-MM-DD")
        status: str = Field(description="AUTO_MONITOR | NEEDS_THRESHOLD | NO_SOURCE")
        evidence_quote: str
        source_date: str = Field(default="", description="근거 리포트 발간일 (YYYY-MM-DD)")

    class _GeminiRuleSet(BaseModel):
        ticker: str
        assumptions: list[_GeminiRule] = Field(default_factory=list)

    client = genai.Client(api_key=get_gemini_api_key("flash"))
    contents: list = [
        f"대상 종목 코드(ticker): {ticker}\n\n아래 리서치 리포트에서 핵심 투자 가정을 추출하라.\n\n{report_text}"
    ]
    for attach_path in image_paths or []:
        ext = attach_path.suffix.lower().lstrip(".") or "png"
        if ext == "pdf":
            mime_type = "application/pdf"
        else:
            mime_type = f"image/{'jpeg' if ext in {'jpg', 'jpeg'} else ext}"
        contents.append(
            types.Part.from_bytes(data=attach_path.read_bytes(), mime_type=mime_type)
        )

    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    max_retries = 5
    response = None
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    response_schema=_GeminiRuleSet,
                    temperature=0.0,
                ),
            )
            break
        except Exception as exc:
            sleep_sec = gemini_retry_delay(exc, attempt)
            if sleep_sec is not None and attempt < max_retries - 1:
                logger.warning(
                    "Gemini transient error (attempt %d/%d), retrying in %.0fs: %s",
                    attempt + 1,
                    max_retries,
                    sleep_sec,
                    str(exc)[:120],
                )
                time.sleep(sleep_sec)
                continue
            raise
    if response is None or not response.text:
        raise RuntimeError("Gemini structured output returned empty text")

    raw_set = _GeminiRuleSet.model_validate_json(response.text)
    converted: list[AssumptionRule] = []
    for item in raw_set.assumptions:
        exec_mode = item.execution_mode.strip().upper()
        if exec_mode not in {"DETERMINISTIC", "AGENT"}:
            exec_mode = "DETERMINISTIC"

        cond_dict: dict = {}
        if exec_mode != "AGENT":
            em = item.condition.eval_mode.strip().upper()
            if em == "NUMERIC" and item.condition.operator and item.condition.target_value is not None:
                cond_dict = {
                    "eval_mode": "NUMERIC",
                    "operator": item.condition.operator.strip(),
                    "target_value": float(item.condition.target_value),
                    "unit": item.condition.unit.strip(),
                }
                if item.condition.lag_months is not None:
                    cond_dict["lag_months"] = int(item.condition.lag_months)
                if (
                    item.condition.sub_metric is not None
                    and item.condition.sub_metric.metric.strip()
                    and item.condition.sub_metric.operator.strip()
                    and item.condition.sub_metric.target_value is not None
                ):
                    cond_dict["sub_metric"] = {
                        "metric": item.condition.sub_metric.metric.strip(),
                        "operator": item.condition.sub_metric.operator.strip(),
                        "target_value": float(item.condition.sub_metric.target_value),
                        "unit": item.condition.sub_metric.unit.strip(),
                    }
            elif em == "EVENT" and item.condition.keywords:
                cond_dict = {
                    "eval_mode": "EVENT",
                    "keywords": [k.strip() for k in item.condition.keywords if k.strip()],
                }

        norm_hid = re.sub(r"[^a-z0-9_]+", "_", item.hypothesis_id.strip().lower()).strip("_") or f"{ticker.lower()}_rule"
        prov = item.source.provider.strip() or "none"
        raw_type = item.type.strip().lower()
        if raw_type in {"asset", "fundamental", "disclosure", "news"}:
            norm_type = raw_type
        elif raw_type in {"event", "policy", "regulatory", "regulation", "catalyst"}:
            norm_type = "disclosure" if prov == "dart_mcp" else "news"
        elif raw_type in {"macro", "commodity", "price", "fx", "market"}:
            norm_type = "asset"
        else:
            norm_type = "news" if cond_dict.get("eval_mode") == "EVENT" else "fundamental"

        norm_pol = item.polarity.strip().upper()
        if norm_pol not in {"GOOD", "BAD"}:
            norm_pol = "BAD"
        norm_sev = item.severity.strip().upper()
        if norm_sev not in {"HIGH", "MEDIUM", "LOW"}:
            norm_sev = "MEDIUM"
        norm_status = item.status.strip().upper()
        if norm_status not in {"AUTO_MONITOR", "NEEDS_THRESHOLD", "NO_SOURCE"}:
            norm_status = "NEEDS_THRESHOLD"

        converted.append(
            AssumptionRule(
                hypothesis_id=norm_hid,
                ticker=item.ticker.strip() or ticker,
                segment=item.segment.strip(),
                type=norm_type,  # type: ignore[arg-type]
                name=item.name.strip(),
                asset_name=item.asset_name.strip(),
                monitoring_context=item.monitoring_context.strip(),
                monitoring_method=item.monitoring_method.strip(),
                execution_mode=exec_mode,  # type: ignore[arg-type]
                polarity=norm_pol,  # type: ignore[arg-type]
                severity=norm_sev,  # type: ignore[arg-type]
                condition=cond_dict,
                source={
                    "provider": prov,
                    "query_key": item.source.query_key.strip() or "none",
                },
                deadline=item.deadline.strip(),
                status=norm_status,  # type: ignore[arg-type]
                evidence_quote=item.evidence_quote.strip(),
                source_date=item.source_date.strip(),
            )
        )

    return AssumptionRuleSet(ticker=raw_set.ticker or ticker, assumptions=converted)


def _deterministic_fallback_extract(
    report_text: str,
    ticker: str,
    image_paths: list[Path] | None = None,
    system_prompt: str = "",
) -> AssumptionRuleSet:
    """API 키가 없는 오프라인/시연 환경에서 동작하는 결정론적 규칙 기반 파서."""
    rules: list[AssumptionRule] = []
    text = report_text

    # 1. 판매량 유지 가설
    sales_match = re.search(
        r"4Q26\s*세넥스\s*판매량은\s*(\d+(?:\.\d+)?)억cf\s*\(일평균\s*(\d+(?:\.\d+)?)TJ/d\)\s*수준을\s*하회",
        text,
    )
    if sales_match:
        vol = float(sales_match.group(1))
        daily = float(sales_match.group(2))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_4q26_sales_volume",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="fundamental",
                name="4Q26 판매량 유지 가설",
                monitoring_context="증설 후 판매량 유지 여부 점검. 일평균 판매량 보조지표 지속 모니터링",
                polarity="BAD",
                severity="HIGH",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": "<",
                    "target_value": vol,
                    "unit": "억cf",
                    "sub_metric": {
                        "metric": "daily_sales",
                        "operator": "<",
                        "target_value": daily,
                        "unit": "TJ/d",
                    },
                },
                source={
                    "provider": "market_mcp",
                    "query_key": "senex_quarterly_production",
                },
                deadline="2027-01-31",
                status="AUTO_MONITOR",
                evidence_quote=f"4Q26 세넥스 판매량은 {sales_match.group(1)}억cf(일평균 {sales_match.group(2)}TJ/d) 수준을 하회할 경우 증설 지연으로 판단 (p.14)",
            )
        )

    # 2. WTI 4개월 시차 연동
    wti_match = re.search(
        r"(\d+)개월\s*시차를\s*두고\s*WTI\s*\$(\d+(?:\.\d+)?)/bbl을\s*하회",
        text,
    )
    if wti_match:
        lag = int(wti_match.group(1))
        wti = float(wti_match.group(2))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_lagged_wti_floor",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="asset",
                name=f"EIA 현물 WTI {lag}개월 시차 연동",
                monitoring_context=f"호주 내수 및 수출 단가 산식에 직전 {lag}개월 시차 EIA 월평균 WTI 적용",
                polarity="BAD",
                severity="MEDIUM",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": "<",
                    "target_value": wti,
                    "unit": "USD/bbl",
                    "lag_months": lag,
                },
                source={
                    "provider": "market_mcp",
                    "query_key": "eia_wti_monthly_avg",
                },
                deadline="2026-12-31",
                status="AUTO_MONITOR",
                evidence_quote=f"판가 공식 상 {lag}개월 시차를 두고 WTI ${wti_match.group(2)}/bbl을 하회할 경우 마진 스프레드 급감 (p.16)",
            )
        )

    # 3. AUD/KRW 환율 방어선
    fx_match = re.search(r"AUD/KRW\s*환율\s*(\d+(?:\.\d+)?)원\s*미만", text)
    if fx_match:
        fx = float(fx_match.group(1))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_aud_krw_exchange_rate",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="asset",
                name="호주달러 환율 방어선",
                monitoring_context="원화 환산 매출 인식에 직결되는 AUD/KRW 마지노선 모니터링",
                polarity="BAD",
                severity="MEDIUM",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": "<",
                    "target_value": fx,
                    "unit": "KRW",
                },
                source={"provider": "market_mcp", "query_key": "fx_aud_krw"},
                deadline="2026-12-31",
                status="AUTO_MONITOR",
                evidence_quote=f"AUD/KRW 환율 {fx_match.group(1)}원 미만 시 원화 환산 이익 방어력 약화 (p.18)",
            )
        )

    # 4. 원화 단위비용 상한선
    cost_match = re.search(
        r"단위비용이\s*(\d+(?:\.\d+)?)억원/억cf를\s*넘길\s*경우", text
    )
    if cost_match:
        cost = float(cost_match.group(1))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_krw_unit_cost_cap",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="fundamental",
                name="원화 단위비용 상한선 초과",
                monitoring_context="충족 시 4분기 세넥스 영업이익 전망치를 기존 418억원에서 328억원(-90억원)으로 하향 조정 필요",
                polarity="BAD",
                severity="HIGH",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": ">=",
                    "target_value": cost,
                    "unit": "억원/억cf",
                },
                source={
                    "provider": "market_mcp",
                    "query_key": "senex_cost_per_volume",
                },
                deadline="2027-01-31",
                status="AUTO_MONITOR",
                evidence_quote=f"단위비용이 {cost_match.group(1)}억원/억cf를 넘길 경우 4Q 영업이익은 328억원으로 90억원 감소 불가피 (p.19)",
            )
        )

    # 5. 4Q26 잠정 실적 확인
    op_match = re.search(r"4Q26\s*영업이익\s*(\d+(?:\.\d+)?)억원\s*달성", text)
    if op_match:
        op = float(op_match.group(1))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_4q26_operating_profit_target",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="disclosure",
                name="4Q26 잠정 실적 확인",
                monitoring_context="실적 공시 발표 시 목표 영업이익 달성 여부 확인",
                polarity="GOOD",
                severity="HIGH",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": ">=",
                    "target_value": op,
                    "unit": "억원",
                },
                source={
                    "provider": "dart_mcp",
                    "query_key": f"{ticker}_quarterly_report",
                },
                deadline="2027-02-15",
                status="AUTO_MONITOR",
                evidence_quote=f"4Q26 영업이익 {op_match.group(1)}억원 달성 여부가 증설 모멘텀의 최종 확인 잣대 (p.21)",
            )
        )

    # 6. 호주 내수 가스 공급 규제 (NEEDS_THRESHOLD)
    if "ADGSM" in text or "호주 내수 가스 공급 규제" in text:
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_aus_domestic_gas_cap",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="news",
                name="호주 내수 가스 공급 규제 및 가격 상한제",
                monitoring_context="호주 정부 규제 뉴스 감지 대상이나 구체적 규제 상한가 및 적용 일자 미기재로 보완 필요",
                polarity="BAD",
                severity="MEDIUM",
                condition={
                    "eval_mode": "EVENT",
                    "keywords": ["호주 가스 가격 상한", "ADGSM", "호주 공급 의무"],
                },
                source={
                    "provider": "news_mcp",
                    "query_key": "australia_gas_policy",
                },
                deadline="2026-12-31",
                status="NEEDS_THRESHOLD",
                evidence_quote="정부 규제 및 내수 가스 공급 의무 강화 가능성 상존하나 수치적 영향은 명시되지 않음 (p.23)",
            )
        )

    # 일반 종목/사용자 리포트용 경량 패턴 (타 종목 교차 E2E 지원)
    if not rules:
        generic_num = re.search(
            r"(?P<metric>[가-힣A-Za-z0-9_/\s]{2,25}?)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>원|억원|%|달러|USD|p)?\s*(?P<dir>하회|미만|이상|초과)",
            text,
        )
        if generic_num:
            direction = generic_num.group("dir")
            op = "<" if direction in {"하회", "미만"} else ">="
            metric_name = generic_num.group("metric").strip()
            val = float(generic_num.group("val"))
            unit = (generic_num.group("unit") or "").strip() or "unit"
            rules.append(
                AssumptionRule(
                    hypothesis_id=f"{ticker.lower()}_primary_threshold",
                    ticker=ticker,
                    segment="핵심 지표",
                    type="fundamental",
                    name=f"{metric_name} 임계치 점검",
                    monitoring_context="리포트에서 추출된 명시적 수치 조건 모니터링",
                    polarity="BAD" if op == "<" else "GOOD",
                    severity="HIGH",
                    condition={
                        "eval_mode": "NUMERIC",
                        "operator": op,
                        "target_value": val,
                        "unit": unit,
                    },
                    source={"provider": "market_mcp", "query_key": f"{ticker}_metric"},
                    deadline="2026-12-31",
                    status="AUTO_MONITOR",
                    evidence_quote=generic_num.group(0).strip(),
                )
            )
        elif "수치" in text or "미정" in text or "보완" in text or "규제" in text:
            rules.append(
                AssumptionRule(
                    hypothesis_id=f"{ticker.lower()}_needs_threshold",
                    ticker=ticker,
                    segment="정성 리스크",
                    type="news",
                    name="정성적 리스크 (수치 기준 보완 필요)",
                    monitoring_context="명시적 수치 기준이 누락되어 애널리스트 보완 필요",
                    polarity="BAD",
                    severity="MEDIUM",
                    condition={"eval_mode": "EVENT", "keywords": [ticker]},
                    source={"provider": "news_mcp", "query_key": f"{ticker}_news"},
                    deadline="2026-12-31",
                    status="NEEDS_THRESHOLD",
                    evidence_quote=text.strip().splitlines()[0][:120],
                )
            )

    return AssumptionRuleSet(ticker=ticker, assumptions=rules)


@dataclass(frozen=True)
class ExtractResult:
    rule_set: AssumptionRuleSet
    upsert: UpsertResult
    mode: str
    quality_gate_adjustments: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class SpecExtractResult:
    """Stage 1 (리서치 원문 -> specs/{ticker}.md) 실행 결과."""

    ticker: str
    spec_path: Path
    markdown_text: str
    rule_set: AssumptionRuleSet
    mode: str
    inserted: int
    updated: int
    total: int
    quality_gate_adjustments: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class CompileSpecResult:
    """Stage 2 (specs/{ticker}.md -> rules/{ticker}.json) 결정론적 컴파일 결과."""

    ticker: str
    spec_path: Path
    rules_path: Path
    rule_set: AssumptionRuleSet
    quality_gate_adjustments: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class BrokerSnapshotResult:
    """Stage 1A (증권사별 리서치 배치 -> specs/{ticker}/brokers/{증권사명}.md) 실행 결과."""

    ticker: str
    broker: str
    spec_path: Path
    rule_set: AssumptionRuleSet
    mode: str
    processed_files: list[str]
    skipped_files: list[str]
    latest_report_date: str
    pruned_expired: int = 0
    quality_gate_adjustments: list[dict[str, str]] = field(default_factory=list)
    updated: bool = True


def _run_extraction_core(
    *,
    report_text: str,
    ticker: str,
    image_paths: list[Path] | None,
    existing_rules: list[AssumptionRule],
    role_path: Path,
    skill_path: Path,
    extractor: ExtractorFn | None,
    prefer_llm: bool,
    fallback_on_error: bool,
    require_registered_source: bool | None,
    as_of_date: str | None = None,
    source_broker: str = "",
    source_date: str = "",
    broker_snapshot_mode: bool = False,
) -> tuple[AssumptionRuleSet, str, list[dict[str, str]]]:
    if not ticker.strip():
        raise ValueError("ticker must not be empty")
    if not report_text.strip() and not image_paths:
        raise ValueError("report_text or image_paths must be provided")

    system_prompt = _build_extractor_system_prompt(
        role_path,
        skill_path,
        existing_rules,
        as_of_date=as_of_date,
        broker_snapshot_mode=broker_snapshot_mode,
        broker_name=source_broker,
    )

    mode = "custom"
    try:
        if extractor is not None:
            rule_set = extractor(report_text, ticker, image_paths, system_prompt)
        elif prefer_llm and get_gemini_api_key("flash"):
            mode = "gemini"
            rule_set = _extract_with_gemini(report_text, ticker, image_paths, system_prompt)
        elif prefer_llm and os.getenv("OPENAI_API_KEY"):
            mode = "openai"
            rule_set = _extract_with_openai(report_text, ticker, image_paths, system_prompt)
        else:
            mode = "deterministic_fallback"
            rule_set = _deterministic_fallback_extract(
                report_text, ticker, image_paths, system_prompt
            )
    except Exception as exc:
        logger.exception("Extraction failed in mode=%s for ticker=%s", mode, ticker)
        if not fallback_on_error:
            raise
        logger.warning(
            "Falling back to deterministic extractor for ticker=%s due to %s", ticker, exc
        )
        mode = "deterministic_fallback_after_error"
        rule_set = _deterministic_fallback_extract(
            report_text, ticker, image_paths, system_prompt
        )

    strict_source = (
        require_registered_source
        if require_registered_source is not None
        else mode in {"openai", "gemini"}
    )

    validated_rules: list[AssumptionRule] = []
    adjustments: list[dict[str, str]] = []
    for raw_rule in rule_set.assumptions:
        updates: dict = {}
        if raw_rule.ticker != ticker:
            updates["ticker"] = ticker
        if source_broker and not raw_rule.source_broker:
            updates["source_broker"] = source_broker
        if source_date and not raw_rule.source_date:
            updates["source_date"] = source_date
        normalized = raw_rule.model_copy(update=updates) if updates else raw_rule
        gated_rule, reason = enforce_quality_gate(
            normalized,
            require_registered_source=strict_source,
        )
        if reason is not None:
            adjustments.append(
                {
                    "hypothesis_id": gated_rule.hypothesis_id,
                    "original_status": raw_rule.status,
                    "adjusted_status": gated_rule.status,
                    "reason": reason,
                }
            )
            logger.info(
                "Quality gate adjusted %s: %s -> %s (%s)",
                gated_rule.hypothesis_id,
                raw_rule.status,
                gated_rule.status,
                reason,
            )
        validated_rules.append(gated_rule)

    return AssumptionRuleSet(ticker=ticker, assumptions=validated_rules), mode, adjustments


def extract_to_spec_markdown(
    report_text: str,
    ticker: str,
    *,
    company: str = "",
    source_note: str = "",
    source_broker: str = "",
    source_date: str = "",
    as_of_date: str | None = None,
    image_paths: list[Path] | None = None,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    role_path: Path = DEFAULT_EXTRACTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH,
    extractor: ExtractorFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    require_registered_source: bool | None = None,
) -> SpecExtractResult:
    """[Stage 1] 리서치 원문에서 핵심 가정을 추출해 표준 specs/{ticker}.md로 병합 저장한다."""
    existing_doc = load_spec_markdown(ticker, specs_dir=specs_dir)
    existing_rules = existing_doc.rule_set.assumptions if existing_doc else []

    cleaned_rule_set, mode, adjustments = _run_extraction_core(
        report_text=report_text,
        ticker=ticker,
        image_paths=image_paths,
        existing_rules=existing_rules,
        role_path=role_path,
        skill_path=skill_path,
        extractor=extractor,
        prefer_llm=prefer_llm,
        fallback_on_error=fallback_on_error,
        require_registered_source=require_registered_source,
        as_of_date=as_of_date,
        source_broker=source_broker,
        source_date=source_date,
    )

    spec_path, merged_rules, inserted, updated = upsert_spec_markdown(
        ticker=ticker,
        incoming_rules=cleaned_rule_set.assumptions,
        specs_dir=specs_dir,
        company=company,
        source_note=source_note,
        updated_at=as_of_date,
    )
    markdown_text = spec_path.read_text(encoding="utf-8")
    logger.info(
        "Stage 1 spec extraction complete: ticker=%s mode=%s inserted=%d updated=%d total=%d path=%s",
        ticker,
        mode,
        inserted,
        updated,
        len(merged_rules),
        spec_path,
    )
    return SpecExtractResult(
        ticker=ticker,
        spec_path=spec_path,
        markdown_text=markdown_text,
        rule_set=AssumptionRuleSet(ticker=ticker, assumptions=merged_rules),
        mode=mode,
        inserted=inserted,
        updated=updated,
        total=len(merged_rules),
        quality_gate_adjustments=adjustments,
    )


def extract_from_research_file(
    file_path: Path,
    *,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    ticker: str | None = None,
    company: str = "",
    as_of_date: str | None = None,
    image_paths: list[Path] | None = None,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    role_path: Path = DEFAULT_EXTRACTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH,
    extractor: ExtractorFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    require_registered_source: bool | None = None,
) -> SpecExtractResult:
    """research/{종목명}/{증권사명}/... 파일을 읽어 종목·증권사·발간일을 자동 인식한 뒤 Stage 1을 실행한다."""
    info = parse_research_file_info(file_path, research_dir=research_dir)
    resolved_ticker = (ticker or info.ticker or "").strip()
    if not resolved_ticker:
        raise ValueError(
            f"파일 경로 '{file_path}'에서 국장 종목코드를 식별할 수 없습니다. ticker를 명시하세요."
        )
    report_text = extract_text_from_bytes(file_path.name, file_path.read_bytes())
    return extract_to_spec_markdown(
        report_text=report_text,
        ticker=resolved_ticker,
        company=company or (info.company_name or ""),
        source_note=info.filename,
        source_broker=info.broker or "자체리포트",
        source_date=info.report_date or "",
        as_of_date=as_of_date,
        image_paths=image_paths,
        specs_dir=specs_dir,
        role_path=role_path,
        skill_path=skill_path,
        extractor=extractor,
        prefer_llm=prefer_llm,
        fallback_on_error=fallback_on_error,
        require_registered_source=require_registered_source,
    )


def filter_redundant_english_reports(
    files: list[ResearchFileInfo],
    *,
    window_days: int = 10,
) -> tuple[list[ResearchFileInfo], list[ResearchFileInfo]]:
    """동일 증권사에 한글 리포트가 인접 일자(window_days) 내에 존재할 때 중복 영문판(_영문)을 분리한다.

    영문 리포트만 발간하는 증권사(예: KB증권)의 파일은 그대로 유지한다.
    """
    ko_dates: list[date] = []
    for info in files:
        if "_영문" not in info.filename and info.report_date:
            try:
                ko_dates.append(date.fromisoformat(info.report_date))
            except ValueError:
                pass

    kept: list[ResearchFileInfo] = []
    redundant: list[ResearchFileInfo] = []
    for info in files:
        if "_영문" in info.filename and info.report_date and ko_dates:
            try:
                d = date.fromisoformat(info.report_date)
                if any(abs((d - kd).days) <= window_days for kd in ko_dates):
                    redundant.append(info)
                    continue
            except ValueError:
                pass
        kept.append(info)
    return kept, redundant


def _truncate_report_text(text: str, *, max_chars: int = 18000) -> str:
    """긴 리포트에서 앞부분 핵심 분석과 끝부분 결론/밸류에이션을 균형 있게 보존한다."""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    head_len = int(max_chars * 0.72)
    tail_len = max_chars - head_len - 60
    return (
        cleaned[:head_len].rstrip()
        + "\n\n... [중간 분량 생략: 핵심 분석·결론 위주 보존] ...\n\n"
        + cleaned[-tail_len:].lstrip()
    )


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _state_file_key(info: ResearchFileInfo, broker: str) -> str:
    return f"{broker}/{info.filename}"


def extract_broker_snapshot(
    ticker: str,
    broker: str,
    report_files: list[ResearchFileInfo],
    *,
    company: str = "",
    as_of_date: str | None = None,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    role_path: Path = DEFAULT_EXTRACTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH,
    extractor: ExtractorFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    require_registered_source: bool | None = None,
    skip_processed: bool = True,
    prune_expired: bool = True,
    dedup_english: bool = True,
    max_chars_per_file: int = 18000,
    min_pdf_text_chars: int = 800,
    state_override: dict | None = None,
    persist_state: bool = True,
) -> BrokerSnapshotResult:
    """[Stage 1A] 단일 증권사의 신규 리포트들을 시간순으로 반영해 specs/{ticker}/brokers/{증권사명}.md 스냅샷을 갱신한다."""
    safe_ticker = ticker.strip()
    safe_broker = broker.strip() or "자체리포트"
    ref_date = as_of_date or date.today().isoformat()

    state = state_override if state_override is not None else load_spec_state(safe_ticker, specs_dir=specs_dir)
    processed_map: dict = state.setdefault("processed_files", {})
    broker_latest_map: dict = state.setdefault("broker_latest_date", {})

    existing_doc = load_broker_spec_markdown(safe_ticker, safe_broker, specs_dir=specs_dir)
    existing_rules = existing_doc.rule_set.assumptions if existing_doc else []
    merged_company = company or (existing_doc.metadata.company if existing_doc else "")

    sorted_files = sorted(
        report_files,
        key=lambda f: (f.report_date or "0000-00-00", f.filename),
    )

    if dedup_english:
        active_candidates, redundant_en = filter_redundant_english_reports(sorted_files)
    else:
        active_candidates, redundant_en = sorted_files, []

    skipped_files: list[str] = []
    pending_files: list[ResearchFileInfo] = []
    for info in redundant_en:
        key = _state_file_key(info, safe_broker)
        skipped_files.append(info.filename)
        if key not in processed_map:
            processed_map[key] = {
                "sha256": _file_sha256(info.path),
                "broker": safe_broker,
                "report_date": info.report_date or "",
                "status": "skipped_redundant_english",
                "processed_at": datetime.now(timezone.utc).isoformat(),
            }

    file_hashes: dict[Path, str] = {}
    for info in active_candidates:
        sha = _file_sha256(info.path)
        file_hashes[info.path] = sha
        key = _state_file_key(info, safe_broker)
        prev = processed_map.get(key)
        if skip_processed and isinstance(prev, dict) and prev.get("sha256") == sha:
            skipped_files.append(info.filename)
            continue
        pending_files.append(info)

    all_dates = [f.report_date for f in sorted_files if f.report_date]
    prev_latest = str(broker_latest_map.get(safe_broker, ""))
    if existing_doc and existing_doc.metadata.latest_report_date:
        prev_latest = max(prev_latest, existing_doc.metadata.latest_report_date)
    latest_report_date = max([d for d in [*all_dates, prev_latest] if d], default="")

    if not pending_files:
        if persist_state:
            if latest_report_date:
                broker_latest_map[safe_broker] = latest_report_date
            save_spec_state(safe_ticker, state, specs_dir=specs_dir)
        return BrokerSnapshotResult(
            ticker=safe_ticker,
            broker=safe_broker,
            spec_path=broker_spec_file_path(safe_ticker, safe_broker, specs_dir=specs_dir),
            rule_set=AssumptionRuleSet(ticker=safe_ticker, assumptions=existing_rules),
            mode="skipped_up_to_date",
            processed_files=[],
            skipped_files=skipped_files,
            latest_report_date=latest_report_date,
            updated=False,
        )

    sections: list[str] = []
    attachment_paths: list[Path] = []
    per_file_cap = max_chars_per_file
    if len(pending_files) == 1 and safe_broker == "자체리포트":
        per_file_cap = max(max_chars_per_file, 36000)

    for idx, info in enumerate(pending_files, start=1):
        rdate = info.report_date or "날짜미상"
        header = f"=== [리포트 {idx}/{len(pending_files)}] 증권사: {safe_broker} | 발간일: {rdate} | 파일명: {info.filename} ==="
        raw_bytes = info.path.read_bytes()
        extracted_text = ""
        needs_native_pdf = False
        try:
            extracted_text = extract_text_from_bytes(info.filename, raw_bytes)
            if info.path.suffix.lower() == ".pdf" and len(extracted_text.strip()) < min_pdf_text_chars:
                needs_native_pdf = True
        except ValueError:
            if info.path.suffix.lower() == ".pdf":
                needs_native_pdf = True
            else:
                raise

        if needs_native_pdf:
            attachment_paths.append(info.path)
            note = (
                f"(텍스트 추출 분량이 적거나 이미지/특수폰트 PDF입니다. 첨부된 PDF 파일 '{info.filename}'을 직접 시각 판독하여 핵심 투자 가정을 추출하세요.)"
            )
            if extracted_text.strip():
                note += f"\n[일부 추출 텍스트]\n{extracted_text.strip()[:1200]}"
            sections.append(f"{header}\n{note}")
        else:
            sections.append(f"{header}\n{_truncate_report_text(extracted_text, max_chars=per_file_cap)}")

    combined_text = "\n\n".join(sections)
    batch_latest_date = max((f.report_date or "" for f in pending_files), default="") or latest_report_date

    cleaned_rule_set, mode, adjustments = _run_extraction_core(
        report_text=combined_text,
        ticker=safe_ticker,
        image_paths=attachment_paths or None,
        existing_rules=existing_rules,
        role_path=role_path,
        skill_path=skill_path,
        extractor=extractor,
        prefer_llm=prefer_llm,
        fallback_on_error=fallback_on_error,
        require_registered_source=require_registered_source,
        as_of_date=ref_date,
        source_broker=safe_broker,
        source_date=batch_latest_date,
        broker_snapshot_mode=True,
    )

    # 결정론적 후처리: 만료 가설(deadline < as_of_date) 퇴출 및 중복 hypothesis_id 정리
    pruned_expired = 0
    dedup_by_id: dict[str, AssumptionRule] = {}
    ordered_ids: list[str] = []
    for rule in cleaned_rule_set.assumptions:
        if prune_expired and rule.deadline < ref_date:
            pruned_expired += 1
            continue
        if rule.hypothesis_id not in dedup_by_id:
            ordered_ids.append(rule.hypothesis_id)
        dedup_by_id[rule.hypothesis_id] = rule

    final_rules = [dedup_by_id[hid] for hid in ordered_ids]
    source_note = pending_files[-1].filename
    spec_path = save_broker_spec_markdown(
        ticker=safe_ticker,
        broker=safe_broker,
        rules=final_rules,
        specs_dir=specs_dir,
        company=merged_company,
        latest_report_date=latest_report_date,
        source_note=source_note,
        updated_at=ref_date,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    for info in pending_files:
        processed_map[_state_file_key(info, safe_broker)] = {
            "sha256": file_hashes[info.path],
            "broker": safe_broker,
            "report_date": info.report_date or "",
            "status": "processed",
            "processed_at": now_iso,
        }
    if latest_report_date:
        broker_latest_map[safe_broker] = latest_report_date

    if persist_state:
        save_spec_state(safe_ticker, state, specs_dir=specs_dir)

    logger.info(
        "Stage 1A broker snapshot complete: ticker=%s broker=%s files=%d rules=%d pruned=%d mode=%s path=%s",
        safe_ticker,
        safe_broker,
        len(pending_files),
        len(final_rules),
        pruned_expired,
        mode,
        spec_path,
    )
    return BrokerSnapshotResult(
        ticker=safe_ticker,
        broker=safe_broker,
        spec_path=spec_path,
        rule_set=AssumptionRuleSet(ticker=safe_ticker, assumptions=final_rules),
        mode=mode,
        processed_files=[f.filename for f in pending_files],
        skipped_files=skipped_files,
        latest_report_date=latest_report_date,
        pruned_expired=pruned_expired,
        quality_gate_adjustments=adjustments,
        updated=True,
    )


def extract_ticker_broker_snapshots(
    ticker: str,
    *,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    as_of_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    brokers: list[str] | None = None,
    include_root_report: bool = True,
    role_path: Path = DEFAULT_EXTRACTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH,
    extractor: ExtractorFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    require_registered_source: bool | None = None,
    skip_processed: bool = True,
    prune_expired: bool = True,
    max_workers: int = 1,
    raise_on_error: bool = False,
) -> list[BrokerSnapshotResult]:
    """[Stage 1A 일괄 실행] 특정 종목의 증권사별 리서치 파일을 그룹핑해 증권사별 스냅샷 MD를 생성·갱신한다.

    raise_on_error=True면 일부 증권사만 실패해도 (성공분 상태 저장 후) 예외를 던져 불완전한 입력으로 후속 종합이 진행되지 않게 한다.
    """
    safe_ticker = ticker.strip()
    all_files = [
        info
        for info in discover_research_files(research_dir=research_dir)
        if info.ticker == safe_ticker
    ]

    grouped: dict[str, list[ResearchFileInfo]] = {}
    company_name = ""
    allowed_brokers = {b.strip() for b in brokers} if brokers else None

    for info in all_files:
        if info.company_name and not company_name:
            company_name = info.company_name
        broker_name = info.broker or "자체리포트"
        if info.broker is None and not include_root_report:
            continue
        if allowed_brokers is not None and broker_name not in allowed_brokers:
            continue
        if date_from and info.report_date and info.report_date < date_from:
            continue
        if date_to and info.report_date and info.report_date > date_to:
            continue
        grouped.setdefault(broker_name, []).append(info)

    shared_state = load_spec_state(safe_ticker, specs_dir=specs_dir)

    def _run_one(broker_name: str, files: list[ResearchFileInfo]) -> tuple[BrokerSnapshotResult, dict]:
        local_state = {
            "ticker": safe_ticker,
            "processed_files": dict(shared_state.get("processed_files", {})),
            "broker_latest_date": dict(shared_state.get("broker_latest_date", {})),
            "last_synthesized_at": shared_state.get("last_synthesized_at", ""),
        }
        res = extract_broker_snapshot(
            ticker=safe_ticker,
            broker=broker_name,
            report_files=files,
            company=company_name,
            as_of_date=as_of_date,
            specs_dir=specs_dir,
            role_path=role_path,
            skill_path=skill_path,
            extractor=extractor,
            prefer_llm=prefer_llm,
            fallback_on_error=fallback_on_error,
            require_registered_source=require_registered_source,
            skip_processed=skip_processed,
            prune_expired=prune_expired,
            state_override=local_state,
            persist_state=False,
        )
        return res, local_state

    results: list[BrokerSnapshotResult] = []
    errors: dict[str, str] = {}
    items = sorted(grouped.items(), key=lambda kv: kv[0])

    if max_workers <= 1 or len(items) <= 1:
        for bname, files in items:
            try:
                res, local_state = _run_one(bname, files)
                shared_state["processed_files"].update(local_state["processed_files"])
                shared_state["broker_latest_date"].update(local_state["broker_latest_date"])
                save_spec_state(safe_ticker, shared_state, specs_dir=specs_dir)
                results.append(res)
            except Exception as exc:
                logger.error("Broker snapshot failed for %s/%s: %s", safe_ticker, bname, exc)
                errors[bname] = str(exc)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_run_one, bname, files): bname for bname, files in items}
            for fut in as_completed(futs):
                bname = futs[fut]
                try:
                    res, local_state = fut.result()
                    shared_state["processed_files"].update(local_state["processed_files"])
                    shared_state["broker_latest_date"].update(local_state["broker_latest_date"])
                    save_spec_state(safe_ticker, shared_state, specs_dir=specs_dir)
                    results.append(res)
                except Exception as exc:
                    logger.error("Broker snapshot failed for %s/%s: %s", safe_ticker, bname, exc)
                    errors[bname] = str(exc)
        results.sort(key=lambda r: r.broker)

    save_spec_state(safe_ticker, shared_state, specs_dir=specs_dir)
    if errors and (raise_on_error or not results):
        raise RuntimeError(
            f"Broker extraction failed for {safe_ticker} ({len(errors)}/{len(items)}): "
            + "; ".join(f"{b}: {e[:160]}" for b, e in sorted(errors.items()))
        )
    if errors:
        logger.warning("Partial broker extraction failures for %s: %s", safe_ticker, list(errors.keys()))
    return results


def compile_spec_to_rules(
    ticker: str,
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    require_registered_source: bool = False,
) -> CompileSpecResult:
    """[Stage 2] specs/{ticker}/final.md(또는 레거시 specs/{ticker}.md)를 결정론적으로 파싱·검증해 rules/{ticker}.json으로 컴파일한다."""
    s_path = resolve_spec_file_path(ticker, specs_dir=specs_dir)
    if not s_path.exists():
        raise FileNotFoundError(f"Spec markdown file not found: {s_path}")

    parsed = parse_spec_markdown(s_path.read_text(encoding="utf-8"))
    validated: list[AssumptionRule] = []
    adjustments: list[dict[str, str]] = []
    for raw_rule in parsed.rule_set.assumptions:
        gated, reason = enforce_quality_gate(
            raw_rule,
            require_registered_source=require_registered_source,
        )
        if reason is not None:
            adjustments.append(
                {
                    "hypothesis_id": gated.hypothesis_id,
                    "original_status": raw_rule.status,
                    "adjusted_status": gated.status,
                    "reason": reason,
                }
            )
        validated.append(gated)

    compiled_set = AssumptionRuleSet(ticker=ticker, assumptions=validated)
    r_path = save_rules(ticker, compiled_set.assumptions, rules_dir=rules_dir)
    logger.info(
        "Stage 2 spec compile complete: ticker=%s rules=%d adjustments=%d path=%s",
        ticker,
        len(compiled_set.assumptions),
        len(adjustments),
        r_path,
    )
    return CompileSpecResult(
        ticker=ticker,
        spec_path=s_path,
        rules_path=r_path,
        rule_set=compiled_set,
        quality_gate_adjustments=adjustments,
    )


def extract_assumptions(
    report_text: str,
    ticker: str,
    image_paths: list[Path] | None = None,
    rules_dir: Path = DEFAULT_RULES_DIR,
    role_path: Path = DEFAULT_EXTRACTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH,
    extractor: ExtractorFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    require_registered_source: bool | None = None,
    as_of_date: str | None = None,
) -> ExtractResult:
    """리서치 리포트에서 핵심 투자 가정을 추출하고 품질 게이트 검증 후 rules/{ticker}.json에 Upsert한다 (하위 호환 래퍼)."""
    existing_rules = load_rules(ticker, rules_dir=rules_dir)
    cleaned_rule_set, mode, adjustments = _run_extraction_core(
        report_text=report_text,
        ticker=ticker,
        image_paths=image_paths,
        existing_rules=existing_rules,
        role_path=role_path,
        skill_path=skill_path,
        extractor=extractor,
        prefer_llm=prefer_llm,
        fallback_on_error=fallback_on_error,
        require_registered_source=require_registered_source,
        as_of_date=as_of_date,
    )

    upsert_res = upsert_rules(ticker, cleaned_rule_set.assumptions, rules_dir=rules_dir)
    logger.info(
        "Extraction complete: ticker=%s mode=%s extracted=%d inserted=%d updated=%d adjustments=%d",
        ticker,
        mode,
        len(cleaned_rule_set.assumptions),
        upsert_res.inserted,
        upsert_res.updated,
        len(adjustments),
    )
    return ExtractResult(
        rule_set=cleaned_rule_set,
        upsert=upsert_res,
        mode=mode,
        quality_gate_adjustments=adjustments,
    )


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="HR-AX Monitor Stage 1A: 증권사별 최신 모니터링 룰 스냅샷 추출 CLI"
    )
    parser.add_argument("--ticker", required=True, help="종목코드 (예: 047050)")
    parser.add_argument("--as-of-date", default=None, help="기준일 YYYY-MM-DD (기본: 오늘)")
    parser.add_argument("--date-from", default=None, help="리서치 시작일 필터 YYYY-MM-DD")
    parser.add_argument("--date-to", default=None, help="리서치 종료일 필터 YYYY-MM-DD")
    parser.add_argument("--brokers", nargs="*", default=None, help="특정 증권사만 지정 (생략 시 전체)")
    parser.add_argument("--no-root-report", action="store_true", help="자체리포트(루트 파일) 제외")
    parser.add_argument("--force", action="store_true", help=".state.json 무시하고 재추출")
    parser.add_argument("--max-workers", type=int, default=4, help="증권사 병렬 처리 워커 수")
    parser.add_argument("--specs-dir", default=str(DEFAULT_SPECS_DIR), help="specs 출력 디렉터리")
    args = parser.parse_args(argv)

    results = extract_ticker_broker_snapshots(
        args.ticker,
        specs_dir=Path(args.specs_dir),
        as_of_date=args.as_of_date,
        date_from=args.date_from,
        date_to=args.date_to,
        brokers=args.brokers,
        include_root_report=not args.no_root_report,
        skip_processed=not args.force,
        max_workers=args.max_workers,
    )
    for r in results:
        print(
            f"[{r.broker}] mode={r.mode} files={len(r.processed_files)} "
            f"skipped={len(r.skipped_files)} rules={len(r.rule_set.assumptions)} "
            f"pruned={r.pruned_expired} latest={r.latest_report_date} -> {r.spec_path}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli_main())
