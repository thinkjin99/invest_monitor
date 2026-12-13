from __future__ import annotations

import logging
import operator as op_module
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from engine.catalog import resolve_cadence
from engine.gap_tracker import (
    DEFAULT_DB_GAPS_PATH,
    DbGapRecord,
    build_db_gap_record,
    record_db_gap,
)
from engine.llm_retry import get_gemini_api_key
from engine.prompts import compose_agent_prompt
from engine.research_loader import resolve_krx_ticker_from_filename
from engine.schemas import AlertPayload, AssumptionRule, RuleEvaluationRecord
from engine.storage import (
    DEFAULT_ALERTS_HISTORY_PATH,
    DEFAULT_RULES_DIR,
    SendAlertResult,
    load_rules,
    send_alert,
)
from mcp_servers.collector_mcp import query_custom_metric
from mcp_servers.dart_mcp import query_dart_disclosure
from mcp_servers.market_mcp import (
    query_macro_series,
    query_market_metric,
    query_stock_series,
)
from mcp_servers.news_mcp import query_policy_news
from mcp_servers.public_data_mcp import query_public_metric

logger = logging.getLogger("hr_ax_monitor.monitor")

DEFAULT_MONITOR_ROLE_PATH = Path("roles/monitor_agent.md")
DEFAULT_MONITOR_SKILL_PATH = Path("skills/monitor_and_compare.md")
DEFAULT_NEWS_SKILL_PATH = Path("skills/verify_news_signals.md")
DEFAULT_DART_SKILL_PATH = Path("skills/verify_dart_disclosures.md")

_OPERATORS: dict[str, Callable[[float, float], bool]] = {
    "<": op_module.lt,
    "<=": op_module.le,
    ">": op_module.gt,
    ">=": op_module.ge,
    "==": op_module.eq,
}


class MonitorDecision(BaseModel):
    """모니터링 에이전트의 단일 가설 판정 결과 (Structured Output)."""

    model_config = ConfigDict(extra="forbid")

    triggered: bool = Field(..., description="트리거 발동 여부")
    alert: AlertPayload | None = Field(
        default=None,
        description="triggered=True일 때 생성할 AlertPayload",
    )


class EventVerificationDecision(BaseModel):
    """뉴스·공시(EVENT) 후보군에 대한 경량 LLM 관련성·트리거 검증 결과."""

    triggered: bool = Field(..., description="가설에 실질적 영향을 주는 핵심 이벤트가 확정되면 True")
    signal_level: Literal["NOISE", "WATCH", "TRIGGERED"] | None = Field(
        default=None,
        description="시그널 강도: NOISE(무관) | WATCH(가설 연관 관찰·진행 업데이트) | TRIGGERED(가설 조건 훼손/충족 확정)",
    )
    impact_direction: Literal["POSITIVE", "NEGATIVE", "NEUTRAL"] | None = Field(
        default=None,
        description="해당 이벤트가 투자 아이디어에 미치는 방향: POSITIVE(호재) | NEGATIVE(악재) | NEUTRAL(중립/관찰)",
    )
    relevant_indices: list[int] = Field(
        default_factory=list,
        description="실제 관련이 있는 후보 기사/공시의 0-based 인덱스 목록",
    )
    reason: str = Field(..., description="판정 사유 (한국어 1~2문장)")
    summary: str = Field(
        default="",
        description="TRIGGERED 또는 WATCH일 때 브리핑/알람에 표시할 핵심 요약 (한국어 1문장)",
    )


PROXIMITY_WATCH_THRESHOLD_PCT = 5.0


def extract_event_item_id(
    item: dict[str, Any],
    *,
    ticker: str = "",
    hypothesis_id: str = "",
) -> str:
    """뉴스·공시 항목의 중복 차단용 정규화 ID를 생성한다."""
    rcp = str(item.get("rcept_no") or item.get("filing_rcp_no") or "").strip()
    if rcp:
        return f"dart:{rcp}"
    url = str(item.get("url") or item.get("link") or "").strip()
    if url:
        return f"url:{url}"
    art_id = str(item.get("article_id") or "").strip()
    if art_id:
        return f"art:{art_id}"
    title = str(item.get("title") or "").strip().lower()
    if title:
        return f"title:{ticker}:{hypothesis_id}:{title}"
    return ""


def compute_target_progress_pct(
    observed: float,
    target: float,
    *,
    higher_is_better: bool = True,
) -> float | None:
    """미래 목표(TARGET) 대비 진척률(%)을 계산한다."""
    if higher_is_better:
        if target <= 0:
            return None
        return round((observed / target) * 100.0, 1)
    if observed <= 0 or target <= 0:
        return None
    return round((target / observed) * 100.0, 1)


def _evaluate_target_numeric(
    *,
    rule: AssumptionRule,
    observed_f: float,
    target_f: float,
    op_str: str,
    unit: str,
    today: date,
    deadline_date: date,
    observation: dict[str, Any],
    source_label: str,
    checked_at_iso: str,
) -> tuple[AlertPayload | None, float | None, str]:
    """미래 목표·램프업(target_type='TARGET') 정량 지표를 평가한다."""
    op_fn = _OPERATORS[op_str]
    if rule.polarity == "BAD":
        achieved = not op_fn(observed_f, target_f)
        higher_is_better = op_str in {"<", "<="}
    else:
        achieved = op_fn(observed_f, target_f)
        higher_is_better = op_str in {">", ">="}

    progress_pct = compute_target_progress_pct(
        observed_f,
        target_f,
        higher_is_better=higher_is_better,
    )
    prog_str = f"진척률 {progress_pct:.1f}%" if progress_pct is not None else ""

    prev_raw = observation.get("previous_value")
    prev_f: float | None = None
    if isinstance(prev_raw, (int, float)) and not isinstance(prev_raw, bool):
        prev_f = float(prev_raw)

    base_details: dict[str, Any] = {
        "observed": observed_f,
        "operator": op_str,
        "target": target_f,
        "target_type": "TARGET",
        "progress_pct": progress_pct,
        "unit": unit,
        "deadline": rule.deadline,
        "data_origin": observation.get("data_origin", "unknown"),
        "data_as_of": observation.get("as_of"),
        "monitoring_context": rule.monitoring_context,
    }
    if prev_f is not None:
        base_details["previous_value"] = prev_f
        base_details["previous_as_of"] = observation.get("previous_as_of")

    # 1) 목표 조기/정상 달성 -> 호재 확정 (POSITIVE)
    if achieved:
        summary = (
            f"[{rule.name}] 목표 달성: 현재 {observed_f}{unit} "
            f"(목표 {target_f}{unit}{', ' + prog_str if prog_str else ''})"
        )
        return (
            AlertPayload(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                polarity="GOOD",
                severity=rule.severity,
                alert_state="TRIGGERED",
                summary=summary,
                checked_source=source_label,
                checked_at=checked_at_iso,
                details={
                    **base_details,
                    "target_outcome": "ACHIEVED",
                    "impact_direction": "POSITIVE",
                },
            ),
            progress_pct,
            summary,
        )

    # 2) 목표 기한(deadline) 도달/경과 후 미달 확정 -> 리스크 이탈 (NEGATIVE)
    if today >= deadline_date:
        summary = (
            f"[{rule.name}] 목표 기한({rule.deadline}) 도달 — 미달 확정: "
            f"현재 {observed_f}{unit} vs 목표 {target_f}{unit}"
            f"{' (' + prog_str + ')' if prog_str else ''}"
        )
        return (
            AlertPayload(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                polarity="BAD",
                severity=rule.severity,
                alert_state="TRIGGERED",
                summary=summary,
                checked_source=source_label,
                checked_at=checked_at_iso,
                details={
                    **base_details,
                    "target_outcome": "MISSED_AT_DEADLINE",
                    "impact_direction": "NEGATIVE",
                },
            ),
            progress_pct,
            summary,
        )

    # 3) 기한 이전 & 직전 관측치 대비 역행(램프업 하락) -> 리스크 이탈 (NEGATIVE)
    regressed = False
    if prev_f is not None:
        regressed = (observed_f < prev_f) if higher_is_better else (observed_f > prev_f)
    if regressed and prev_f is not None:
        summary = (
            f"[{rule.name}] 목표 램프업 역행 감지: {prev_f}{unit} → {observed_f}{unit} "
            f"(목표 {target_f}{unit}, 기한 ~{rule.deadline})"
        )
        return (
            AlertPayload(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                polarity="BAD",
                severity=rule.severity,
                alert_state="TRIGGERED",
                summary=summary,
                checked_source=source_label,
                checked_at=checked_at_iso,
                details={
                    **base_details,
                    "target_outcome": "REGRESSED",
                    "impact_direction": "NEGATIVE",
                },
            ),
            progress_pct,
            summary,
        )

    # 4) 기한 이전 정상 진행 중 -> OK (진척률 보고)
    delta_part = ""
    if prev_f is not None and observed_f != prev_f:
        diff = observed_f - prev_f
        delta_part = f", 직전 {prev_f}{unit} → {observed_f}{unit} ({diff:+.1f}{unit})"
    note = (
        f"목표 {target_f}{unit}(~{rule.deadline}) 대비 "
        f"{prog_str or f'현재 {observed_f}{unit}'}{delta_part}"
    )
    return None, progress_pct, note


def compute_numeric_buffer_pct(
    observed: float,
    target: float,
    op_str: str,
) -> float | None:
    """정량 지표의 기준선 대비 여유폭(%)을 계산한다. 양수=안전 여유, 음수=기준선 이탈."""
    if target == 0:
        return None
    denom = abs(target)
    if op_str in {"<", "<="}:
        return round(((observed - target) / denom) * 100.0, 1)
    if op_str in {">", ">="}:
        return round(((target - observed) / denom) * 100.0, 1)
    if op_str == "==":
        return round((abs(observed - target) / denom) * 100.0, 1)
    return None


def _format_agent_observed_value(observation: dict[str, Any]) -> float | str | None:
    """AGENT 시계열 관측 결과에서 브리핑 표시에 쓸 대표 관측 문자열을 추출한다."""
    if observation.get("value") is not None:
        return observation.get("value")
    summary = observation.get("summary")
    if isinstance(summary, dict):
        parts: list[str] = []
        avg_4m = summary.get("avg_recent_4m")
        if avg_4m is None:
            avg_4m = summary.get("avg_4m")
        if avg_4m is not None:
            parts.append(f"4M {round(float(avg_4m), 2)}")
        if summary.get("avg_all") is not None:
            parts.append(f"12M {round(float(summary['avg_all']), 2)}")
        else:
            latest = summary.get("latest_value")
            if latest is None:
                latest = summary.get("latest")
            if latest is not None:
                parts.append(f"최근 {round(float(latest), 2)}")
        if parts:
            return " / ".join(parts)
    if observation.get("agent_observed_summary"):
        return str(observation["agent_observed_summary"])
    return None


EventVerifierFn = Callable[
    [AssumptionRule, str, list[dict[str, Any]], str],
    EventVerificationDecision,
]


def _resolve_company_name(ticker: str) -> str:
    _, company = resolve_krx_ticker_from_filename(ticker.strip())
    return company or ""


def resolve_event_skill_path(
    provider: str,
    *,
    news_skill_path: Path = DEFAULT_NEWS_SKILL_PATH,
    dart_skill_path: Path = DEFAULT_DART_SKILL_PATH,
) -> Path:
    """모니터링 대상(provider)에 대응하는 전용 이벤트 검증 스킬 경로를 반환한다."""
    if provider == "dart_mcp":
        return dart_skill_path
    return news_skill_path


def _verify_event_candidates_gemini(
    rule: AssumptionRule,
    company_name: str,
    candidates: list[dict[str, Any]],
    source_type: str,
    *,
    role_path: Path = DEFAULT_MONITOR_ROLE_PATH,
    news_skill_path: Path = DEFAULT_NEWS_SKILL_PATH,
    dart_skill_path: Path = DEFAULT_DART_SKILL_PATH,
) -> EventVerificationDecision:
    """monitor_agent Role + 대상별 Skill(verify_news_signals / verify_dart_disclosures)로 이벤트를 판정한다."""
    from google import genai
    from google.genai import types

    skill_path = resolve_event_skill_path(
        source_type,
        news_skill_path=news_skill_path,
        dart_skill_path=dart_skill_path,
    )
    system_instruction = compose_agent_prompt(role_path, skill_path)

    items_lines: list[str] = []
    for idx, item in enumerate(candidates[:12]):
        title = str(item.get("title", "")).strip()
        pub = str(item.get("published_at", "")).strip()
        snippet = str(item.get("snippet", "")).strip()
        items_lines.append(f"[{idx}] ({pub}) {title}" + (f" — {snippet}" if snippet else ""))

    source_label_kr = "DART 전자공시 목록" if source_type == "dart_mcp" else "최신 뉴스 기사 목록"
    user_prompt = (
        f"[대상 종목] {rule.ticker} ({company_name or '미상'})\n"
        f"[가설명] {rule.name}\n"
        f"[부문] {rule.segment} | [영향] {rule.polarity}\n"
        f"[맥락(Why)] {rule.monitoring_context}\n"
        f"[모니터링 방법(How)] {rule.monitoring_method}\n"
        f"[참고 키워드] {rule.condition.get('keywords', [])}\n\n"
        f"[{source_label_kr}]\n" + "\n".join(items_lines)
    )

    client = genai.Client(api_key=get_gemini_api_key("flash"))
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    resp = client.models.generate_content(
        model=model,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=EventVerificationDecision,
            temperature=0.0,
        ),
    )
    return EventVerificationDecision.model_validate_json(resp.text)


AgentRunnerFn = Callable[
    [AssumptionRule, str, date, str, bool],
    AlertPayload | None,
]


def load_monitor_skill(skill_path: Path = DEFAULT_MONITOR_SKILL_PATH) -> str:
    """skills/monitor_and_compare.md 스킬 문서를 로드한다."""
    if not skill_path.exists():
        raise FileNotFoundError(f"Monitor skill file not found: {skill_path}")
    return skill_path.read_text(encoding="utf-8")


def fetch_mcp_observation(
    provider: str,
    query_key: str,
    condition: dict[str, Any],
    demo_trigger: bool = False,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
    company_name: str | None = None,
    ticker: str | None = None,
    allow_live_collect: bool = False,
    news_lookback_days: int = 7,
) -> dict[str, Any]:
    """읽기 전용 데이터 어댑터 도구를 동기 함수로 직접 호출한다.

    각 mcp_servers/*.py 모듈은 외부 에이전트용 FastMCP 서버 엔트리포인트로도 동작하며,
    내부 파이프라인에서는 이벤트 루프 오버헤드와 중첩 async 충돌을 피하기 위해 직접 호출한다.
    """
    if provider == "market_mcp":
        tool_name = str(condition.get("_tool_name", "query_market_metric"))
        if tool_name == "query_macro_series":
            return query_macro_series(
                query_key=query_key,
                months=int(condition.get("months", 12) or 12),
                demo_trigger=demo_trigger,
                use_live_db=use_live_db,
                as_of_date=as_of_date,
                enable_external_fallback=enable_external_fallback,
            )
        if tool_name == "query_stock_series":
            return query_stock_series(
                ticker=str(condition.get("ticker", query_key)),
                days=int(condition.get("days", 30) or 30),
                demo_trigger=demo_trigger,
                use_live_db=use_live_db,
                as_of_date=as_of_date,
                enable_external_fallback=enable_external_fallback,
            )
        return query_market_metric(
            query_key=query_key,
            lag_months=int(condition.get("lag_months", 0) or 0),
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
        )

    if provider == "dart_mcp":
        return query_dart_disclosure(
            query_key=query_key,
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
            eval_mode=str(condition.get("eval_mode", "NUMERIC")),
            keywords=condition.get("keywords", []),
        )

    if provider == "news_mcp":
        return query_policy_news(
            query_key=query_key,
            keywords=condition.get("keywords", []),
            company_name=company_name,
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
            lookback_days=news_lookback_days,
        )

    if provider == "public_data_mcp":
        return query_public_metric(
            query_key=query_key,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
        )

    if provider == "collector_agent":
        return query_custom_metric(
            ticker=str(ticker or condition.get("ticker") or ""),
            query_key=query_key,
            as_of_date=as_of_date,
            company_name=company_name,
            allow_live_collect=allow_live_collect or bool(condition.get("allow_live_collect", False)),
            enable_external_fallback=enable_external_fallback,
        )

    raise ValueError(f"Unsupported MCP provider: {provider}")


def _mcp_tool_declarations() -> list[dict[str, Any]]:
    """모니터링 에이전트에게 노출할 읽기 전용 FastMCP 도구 스키마."""
    return [
        {
            "type": "function",
            "function": {
                "name": "query_market_metric",
                "description": "market_mcp에서 시장/펀더멘털 지표를 읽기 전용으로 조회한다.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query_key": {"type": "string"},
                        "lag_months": {"type": "integer", "default": 0},
                    },
                    "required": ["query_key"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "query_macro_series",
                "description": "market_mcp에서 거시/원자재/환율 지표의 최근 N개월 월평균 시계열과 요약 통계(전체 평균·최근 4개월 평균)를 조회한다.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query_key": {"type": "string"},
                        "months": {"type": "integer", "default": 12},
                    },
                    "required": ["query_key"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "query_stock_series",
                "description": "market_mcp에서 국내 주식의 최근 N거래일 일별 종가 시계열과 요약 통계를 조회한다.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "days": {"type": "integer", "default": 30},
                    },
                    "required": ["ticker"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "query_dart_disclosure",
                "description": "dart_mcp에서 DART 전자공시 잠정/분기 실적을 조회한다.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query_key": {"type": "string"},
                    },
                    "required": ["query_key"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "query_policy_news",
                "description": "news_mcp에서 정책 및 규제 관련 최신 뉴스를 조회한다.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query_key": {"type": "string"},
                        "keywords": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["query_key"],
                },
            },
        },
    ]


def _dispatch_agent_mcp_call(
    tool_name: str,
    arguments: dict[str, Any],
    demo_trigger: bool,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
) -> dict[str, Any]:
    if tool_name == "query_market_metric":
        return fetch_mcp_observation(
            provider="market_mcp",
            query_key=arguments["query_key"],
            condition={"lag_months": arguments.get("lag_months", 0)},
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
        )
    if tool_name == "query_macro_series":
        return fetch_mcp_observation(
            provider="market_mcp",
            query_key=arguments["query_key"],
            condition={"_tool_name": "query_macro_series", "months": arguments.get("months", 12)},
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
        )
    if tool_name == "query_stock_series":
        return fetch_mcp_observation(
            provider="market_mcp",
            query_key=arguments["ticker"],
            condition={
                "_tool_name": "query_stock_series",
                "ticker": arguments["ticker"],
                "days": arguments.get("days", 30),
            },
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
        )
    if tool_name == "query_dart_disclosure":
        return fetch_mcp_observation(
            provider="dart_mcp",
            query_key=arguments["query_key"],
            condition={},
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
        )
    if tool_name == "query_policy_news":
        return fetch_mcp_observation(
            provider="news_mcp",
            query_key=arguments["query_key"],
            condition={"keywords": arguments.get("keywords", [])},
            demo_trigger=demo_trigger,
            use_live_db=use_live_db,
            as_of_date=as_of_date,
            enable_external_fallback=enable_external_fallback,
        )
    raise ValueError(f"Unknown MCP tool: {tool_name}")


def _build_agent_needs_check_alert(
    rule: AssumptionRule,
    checked_at_iso: str,
    reason: str,
    *,
    tool_observations: list[dict[str, Any]] | None = None,
) -> AlertPayload:
    provider = str(rule.source.get("provider", "unknown"))
    query_key = str(rule.source.get("query_key", ""))
    return AlertPayload(
        hypothesis_id=rule.hypothesis_id,
        ticker=rule.ticker,
        hypothesis_name=rule.name,
        polarity=rule.polarity,
        severity="MEDIUM",
        alert_state="NEEDS_CHECK",
        summary=f"[{rule.name}] AGENT 모니터링 판정 불가로 수동 확인이 필요합니다: {reason}",
        checked_source=f"{provider}:{query_key} (agent_track_b)",
        checked_at=checked_at_iso,
        details={
            "execution_mode": "AGENT",
            "monitoring_method": rule.monitoring_method,
            "reason": reason,
            "tool_observations": tool_observations or [],
        },
    )


def _run_monitor_agent_gemini(
    rule: AssumptionRule,
    system_prompt: str,
    as_of_date: date,
    checked_at: str,
    demo_trigger: bool,
    use_live_db: bool = False,
    enable_external_fallback: bool = True,
    collected_gaps: list[dict[str, Any]] | None = None,
) -> tuple[AlertPayload | None, dict[str, Any]]:
    """Gemini Function Calling 기반 Track B (AGENT) 복합 시계열 모니터링 에이전트."""
    from google import genai
    from google.genai import types

    class _GeminiMonitorDecision(BaseModel):
        triggered: bool = Field(description="트리거 또는 NEEDS_CHECK 알람 발동 여부")
        alert_state: str = Field(
            default="TRIGGERED",
            description="TRIGGERED | WARNING | NEEDS_CHECK",
        )
        summary: str = Field(default="", description="알람 발생 사유 요약 (한국어 1~2문장)")
        checked_source: str = Field(default="", description="실제 호출한 MCP 출처 라벨")
        observed_summary: str = Field(
            default="",
            description="조회된 실제 관측치·시계열 요약 (예: 12개월 평균=77.10, 최근 4개월 평균=75.20)",
        )
        calculation_notes: str = Field(
            default="",
            description="비교 계산 중간 근거 (예: 75.20 < 77.10 이므로 경고 조건 충족)",
        )

    tool_declarations = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="query_macro_series",
                description="market_mcp에서 거시/원자재/환율 지표의 최근 N개월 월평균 시계열과 요약 통계(avg_all, avg_recent_4m 등)를 조회한다.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query_key": types.Schema(type=types.Type.STRING),
                        "months": types.Schema(type=types.Type.INTEGER),
                    },
                    required=["query_key"],
                ),
            ),
            types.FunctionDeclaration(
                name="query_stock_series",
                description="market_mcp에서 국내 주식의 최근 N거래일 종가 시계열과 요약 통계를 조회한다.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "ticker": types.Schema(type=types.Type.STRING),
                        "days": types.Schema(type=types.Type.INTEGER),
                    },
                    required=["ticker"],
                ),
            ),
            types.FunctionDeclaration(
                name="query_market_metric",
                description="market_mcp에서 단일 시점/시차 시장 지표를 조회한다.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query_key": types.Schema(type=types.Type.STRING),
                        "lag_months": types.Schema(type=types.Type.INTEGER),
                    },
                    required=["query_key"],
                ),
            ),
            types.FunctionDeclaration(
                name="query_dart_disclosure",
                description="dart_mcp에서 DART 공시를 조회한다.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"query_key": types.Schema(type=types.Type.STRING)},
                    required=["query_key"],
                ),
            ),
            types.FunctionDeclaration(
                name="query_policy_news",
                description="news_mcp에서 정책/규제 뉴스를 조회한다.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query_key": types.Schema(type=types.Type.STRING),
                        "keywords": types.Schema(
                            type=types.Type.ARRAY,
                            items=types.Schema(type=types.Type.STRING),
                        ),
                    },
                    required=["query_key"],
                ),
            ),
        ]
    )

    client = genai.Client(api_key=get_gemini_api_key("flash"))
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    contents: list[Any] = [
        types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text=(
                        f"기준일(as_of_date): {as_of_date.isoformat()}\n"
                        f"확인시각(checked_at): {checked_at}\n"
                        f"아래 AGENT 가설의 monitoring_method를 수행하기 위해 필요한 읽기 전용 MCP 도구를 호출하고, "
                        f"도구가 반환한 수치(summary 포함)를 근거로 트리거 여부를 판정하라.\n\n"
                        f"{rule.model_dump_json(indent=2)}"
                    )
                )
            ],
        )
    ]

    tool_observations: list[dict[str, Any]] = []
    last_obs: dict[str, Any] = {}

    for _ in range(4):
        resp = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                tools=[tool_declarations],
                temperature=0.0,
            ),
        )
        fn_calls = list(resp.function_calls or [])
        if fn_calls:
            if resp.candidates and resp.candidates[0].content:
                contents.append(resp.candidates[0].content)
            response_parts: list[types.Part] = []
            for fc in fn_calls:
                args = dict(fc.args or {})
                obs = _dispatch_agent_mcp_call(
                    fc.name,
                    args,
                    demo_trigger=demo_trigger,
                    use_live_db=use_live_db,
                    as_of_date=as_of_date.isoformat(),
                    enable_external_fallback=enable_external_fallback,
                )
                last_obs = obs
                tool_observations.append(
                    {
                        "tool": fc.name,
                        "args": args,
                        "data_origin": obs.get("data_origin"),
                        "as_of": obs.get("as_of"),
                        "summary": obs.get("summary"),
                        "value": obs.get("value"),
                        "status": obs.get("status"),
                        "source_label": obs.get("source_label"),
                    }
                )
                if collected_gaps is not None and isinstance(obs.get("db_gap"), dict):
                    collected_gaps.append(
                        {
                            "gap": obs["db_gap"],
                            "provider": "market_mcp" if fc.name in {"query_market_metric", "query_macro_series", "query_stock_series"} else ("dart_mcp" if fc.name == "query_dart_disclosure" else "news_mcp"),
                            "query_key": str(args.get("query_key") or args.get("ticker") or rule.source.get("query_key", "")),
                        }
                    )
                response_parts.append(
                    types.Part.from_function_response(
                        name=fc.name,
                        response={"result": obs},
                    )
                )
            contents.append(types.Content(role="user", parts=response_parts))
            continue

        # 최종 구조화 판정 요청
        decision_prompt = types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text=(
                        "지금까지 MCP 도구에서 조회한 실제 수치만을 근거로 최종 판정을 JSON으로 반환하라. "
                        "도구 결과가 DATA_MISSING/UNSUPPORTED_QUERY이면 triggered=true, alert_state='NEEDS_CHECK'로 반환하라. "
                        "반드시 observed_summary와 calculation_notes에 실제 숫자와 비교 계산 근거를 명시하라."
                    )
                )
            ],
        )
        final_resp = client.models.generate_content(
            model=model,
            contents=[*contents, decision_prompt],
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                response_mime_type="application/json",
                response_schema=_GeminiMonitorDecision,
                temperature=0.0,
            ),
        )
        if not final_resp.text:
            return (
                _build_agent_needs_check_alert(
                    rule, checked_at, "Gemini 최종 판정 응답이 비어 있음", tool_observations=tool_observations
                ),
                last_obs,
            )

        decision = _GeminiMonitorDecision.model_validate_json(final_resp.text)
        if not decision.triggered:
            return None, {
                **last_obs,
                "agent_observed_summary": decision.observed_summary,
                "agent_calculation_notes": decision.calculation_notes,
            }

        state = decision.alert_state.strip().upper()
        if state not in {"TRIGGERED", "WARNING", "NEEDS_CHECK"}:
            state = "TRIGGERED"

        source_label = decision.checked_source.strip() or str(
            last_obs.get("source_label")
            or f"{rule.source.get('provider', 'unknown')}:{rule.source.get('query_key', '')}"
        )
        alert = AlertPayload(
            hypothesis_id=rule.hypothesis_id,
            ticker=rule.ticker,
            hypothesis_name=rule.name,
            polarity=rule.polarity,
            severity="MEDIUM" if state == "NEEDS_CHECK" else rule.severity,
            alert_state=state,  # type: ignore[arg-type]
            summary=decision.summary.strip() or f"[{rule.name}] AGENT 조건이 충족되었습니다.",
            checked_source=source_label,
            checked_at=checked_at,
            details={
                "execution_mode": "AGENT",
                "model": model,
                "observed_summary": decision.observed_summary,
                "calculation_notes": decision.calculation_notes,
                "data_origin": last_obs.get("data_origin", "agent"),
                "data_as_of": last_obs.get("as_of"),
                "monitoring_context": rule.monitoring_context,
                "monitoring_method": rule.monitoring_method,
                "tool_observations": tool_observations,
            },
        )
        return alert, last_obs

    return (
        _build_agent_needs_check_alert(
            rule, checked_at, "AGENT 도구 호출 한도(4회) 초과", tool_observations=tool_observations
        ),
        last_obs,
    )


def _build_deadline_expired_alert(
    rule: AssumptionRule,
    today: date,
    checked_at_iso: str,
    source_label: str,
) -> AlertPayload:
    return AlertPayload(
        hypothesis_id=rule.hypothesis_id,
        ticker=rule.ticker,
        hypothesis_name=rule.name,
        polarity=rule.polarity,
        severity=rule.severity,
        alert_state="DEADLINE_EXPIRED",
        summary=f"[{rule.name}] 유효 기한({rule.deadline})이 경과하여 최종 판정이 필요합니다.",
        checked_source=source_label,
        checked_at=checked_at_iso,
        details={
            "deadline": rule.deadline,
            "as_of": today.isoformat(),
            "monitoring_context": rule.monitoring_context,
        },
    )


def evaluate_rule(
    rule: AssumptionRule,
    observation: dict[str, Any],
    as_of_date: date | None = None,
    checked_at: str | None = None,
) -> AlertPayload | None:
    """단일 AssumptionRule과 MCP 관측치를 비교하여 트리거/점검 필요 시 AlertPayload를 생성한다."""
    if rule.status != "AUTO_MONITOR":
        return None


    now_dt = datetime.now(timezone.utc)
    checked_at_iso = checked_at or now_dt.isoformat()
    today = as_of_date or date.fromisoformat(checked_at_iso[:10])
    deadline_date = date.fromisoformat(rule.deadline)
    source_label = observation.get(
        "source_label",
        f"{rule.source.get('provider', 'unknown')}:{rule.source.get('query_key', '')}",
    )

    obs_status = observation.get("status")
    eval_mode = rule.condition.get("eval_mode", "NUMERIC")
    target_type = str(rule.condition.get("target_type", "FLOOR")).strip().upper()
    if target_type not in {"FLOOR", "TARGET"}:
        target_type = "FLOOR"

    if today > deadline_date and not (eval_mode == "NUMERIC" and target_type == "TARGET"):
        return _build_deadline_expired_alert(rule, today, checked_at_iso, source_label)

    if obs_status in {"UNSUPPORTED_QUERY", "DATA_MISSING", "DB_VALUE_UNEXTRACTED"}:
        if today > deadline_date:
            return _build_deadline_expired_alert(rule, today, checked_at_iso, source_label)
        db_gap = observation.get("db_gap") or {}
        note = db_gap.get("improvement_note") or obs_status
        details: dict[str, Any] = {
            "observation_status": obs_status,
            "data_origin": observation.get("data_origin", "none"),
            "monitoring_context": rule.monitoring_context,
            "reason": note,
        }
        if "filing_title" in observation:
            details["filing_title"] = observation["filing_title"]
        if "filing_rcp_no" in observation:
            details["filing_rcp_no"] = observation["filing_rcp_no"]
        return AlertPayload(
            hypothesis_id=rule.hypothesis_id,
            ticker=rule.ticker,
            hypothesis_name=rule.name,
            polarity=rule.polarity,
            severity="MEDIUM",
            alert_state="NEEDS_CHECK",
            summary=f"[{rule.name}] 데이터 미확보/미지원({obs_status})으로 수동 확인이 필요합니다: {note}",
            checked_source=source_label,
            checked_at=checked_at_iso,
            details=details,
        )

    if eval_mode == "NUMERIC":
        op_str = rule.condition.get("operator")
        target = rule.condition.get("target_value")
        observed = observation.get("value")
        if op_str not in _OPERATORS or target is None or observed is None:
            return AlertPayload(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                polarity=rule.polarity,
                severity="MEDIUM",
                alert_state="NEEDS_CHECK",
                summary=f"[{rule.name}] 관측치 또는 임계 조건 누락(value={observed}, op={op_str}, target={target})으로 확인이 필요합니다.",
                checked_source=source_label,
                checked_at=checked_at_iso,
                details={
                    "observed": observed,
                    "operator": op_str,
                    "target": target,
                    "data_origin": observation.get("data_origin", "none"),
                    "monitoring_context": rule.monitoring_context,
                },
            )

        op_fn = _OPERATORS[op_str]
        observed_f = float(observed)
        target_f = float(target)
        unit = rule.condition.get("unit", observation.get("unit", ""))

        if target_type == "TARGET":
            target_alert, _, _ = _evaluate_target_numeric(
                rule=rule,
                observed_f=observed_f,
                target_f=target_f,
                op_str=op_str,
                unit=unit,
                today=today,
                deadline_date=deadline_date,
                observation=observation,
                source_label=source_label,
                checked_at_iso=checked_at_iso,
            )
            return target_alert

        sub_triggered = False
        sub_details: dict[str, Any] = {}
        sub_cfg = rule.condition.get("sub_metric")
        if isinstance(sub_cfg, dict):
            sub_key = sub_cfg.get("metric")
            sub_op = sub_cfg.get("operator")
            sub_target = sub_cfg.get("target_value")
            sub_obs = (observation.get("sub_metrics") or {}).get(sub_key)
            if sub_op in _OPERATORS and sub_target is not None and sub_obs is not None:
                sub_triggered = _OPERATORS[sub_op](float(sub_obs), float(sub_target))
                sub_details = {
                    "sub_metric": sub_key,
                    "sub_observed": float(sub_obs),
                    "sub_target": float(sub_target),
                    "sub_unit": sub_cfg.get("unit", ""),
                    "sub_triggered": sub_triggered,
                }

        if op_fn(observed_f, target_f):
            details = {
                "observed": observed_f,
                "operator": op_str,
                "target": target_f,
                "unit": unit,
                "data_origin": observation.get("data_origin", "unknown"),
                "data_as_of": observation.get("as_of"),
                "monitoring_context": rule.monitoring_context,
            }
            if sub_details:
                details["sub_metric"] = sub_details
            if "filing_title" in observation:
                details["filing_title"] = observation["filing_title"]
            if "filing_rcp_no" in observation:
                details["filing_rcp_no"] = observation["filing_rcp_no"]

            return AlertPayload(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                polarity=rule.polarity,
                severity=rule.severity,
                alert_state="TRIGGERED",
                summary=(
                    f"[{rule.name}] 관측치 {observed_f}{unit}가 "
                    f"기준({op_str} {target_f}{unit})을 충족했습니다."
                ),
                checked_source=source_label,
                checked_at=checked_at_iso,
                details=details,
            )

    elif eval_mode == "EVENT":
        keywords = [str(k).lower() for k in rule.condition.get("keywords", []) if str(k).strip()]
        articles = observation.get("articles", [])
        matched: list[dict[str, Any]] = []
        for art in articles:
            haystack = f"{art.get('title', '')} {art.get('snippet', '')}".lower()
            hits = [kw for kw in keywords if kw in haystack]
            if hits:
                matched.append({**art, "matched_keywords": hits})
        if matched:
            first = matched[0]
            return AlertPayload(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                polarity=rule.polarity,
                severity=rule.severity,
                alert_state="TRIGGERED",
                summary=f"[{rule.name}] 키워드 매칭 이벤트 감지: {first.get('title', '')}",
                checked_source=source_label,
                checked_at=checked_at_iso,
                details={
                    "matched_articles": matched,
                    "data_origin": observation.get("data_origin", "unknown"),
                    "monitoring_context": rule.monitoring_context,
                },
            )

    return None



@dataclass(frozen=True)
class MonitorRunResult:
    ticker: str
    evaluated_rules: int
    skipped_rules: int
    triggered_alerts: list[AlertPayload]
    send_results: list[SendAlertResult]
    mode: str = "deterministic_fallback"
    rule_records: list[RuleEvaluationRecord] = field(default_factory=list)
    db_gaps: list[DbGapRecord] = field(default_factory=list)


def monitor_and_compare(
    ticker: str,
    rules_dir: Path = DEFAULT_RULES_DIR,
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
    role_path: Path = DEFAULT_MONITOR_ROLE_PATH,
    skill_path: Path = DEFAULT_MONITOR_SKILL_PATH,
    news_skill_path: Path = DEFAULT_NEWS_SKILL_PATH,
    dart_skill_path: Path = DEFAULT_DART_SKILL_PATH,
    demo_trigger: bool = False,
    use_live_db: bool = False,
    enable_external_fallback: bool = True,
    gaps_path: Path = DEFAULT_DB_GAPS_PATH,
    as_of_date: date | None = None,
    checked_at: str | None = None,
    notifier: Callable[[AlertPayload], None] | None = None,
    agent_runner: AgentRunnerFn | None = None,
    prefer_llm: bool = False,
    use_llm: bool = True,
    verify_events_with_llm: bool = True,
    event_verifier: EventVerifierFn | None = None,
    proximity_watch_pct: float = PROXIMITY_WATCH_THRESHOLD_PCT,
    allow_live_collect: bool = True,
    news_lookback_days: int = 7,
    seen_event_ids: set[str] | dict[str, str] | None = None,
) -> MonitorRunResult:
    """종목별 rules/{ticker}.json을 읽어 Role+Skill 기반 에이전트 또는 결정론적 엔진으로 평가 후 중복 방지 알람을 발송한다."""
    system_prompt = compose_agent_prompt(role_path, skill_path)
    rules = load_rules(ticker, rules_dir=rules_dir)
    company_name = _resolve_company_name(ticker)

    now_dt = datetime.now(timezone.utc)
    checked_at_iso = checked_at or now_dt.isoformat()
    today = as_of_date or date.fromisoformat(checked_at_iso[:10])

    if agent_runner is not None:
        mode = "custom_agent"
    elif any(r.status == "AUTO_MONITOR" and r.execution_mode == "AGENT" for r in rules):
        mode = "hybrid_2track"
    else:
        mode = "deterministic_fallback"

    effective_live_collect = (
        allow_live_collect
        and use_live_db
        and not demo_trigger
        and bool(get_gemini_api_key("flash"))
    )

    evaluated = 0
    skipped = 0
    alerts: list[AlertPayload] = []
    send_results: list[SendAlertResult] = []
    rule_records: list[RuleEvaluationRecord] = []
    db_gaps: list[DbGapRecord] = []
    seen_event_id_set: set[str] = (
        set(seen_event_ids.keys())
        if isinstance(seen_event_ids, dict)
        else set(seen_event_ids or ())
    )

    for rule in rules:
        if rule.status != "AUTO_MONITOR":
            skipped += 1
            rule_records.append(
                RuleEvaluationRecord(
                    hypothesis_id=rule.hypothesis_id,
                    ticker=rule.ticker,
                    hypothesis_name=rule.name,
                    rule_status=rule.status,
                    eval_status="SKIPPED",
                    reason=f"status={rule.status}",
                    segment=rule.segment,
                    polarity=rule.polarity,
                    severity=rule.severity,
                    execution_mode=rule.execution_mode,
                    eval_mode=str(rule.condition.get("eval_mode", "")),
                    provider=str(rule.source.get("provider", "")),
                    query_key=str(rule.source.get("query_key", "")),
                    operator=str(rule.condition.get("operator", "")),
                    target_value=rule.condition.get("target_value"),
                    unit=str(rule.condition.get("unit", "")),
                    signal_level="SKIPPED",
                    monitoring_context=rule.monitoring_context,
                )
            )
            continue

        provider = str(rule.source.get("provider", ""))
        query_key = str(rule.source.get("query_key", ""))
        if not provider or not query_key:
            skipped += 1
            rule_records.append(
                RuleEvaluationRecord(
                    hypothesis_id=rule.hypothesis_id,
                    ticker=rule.ticker,
                    hypothesis_name=rule.name,
                    rule_status=rule.status,
                    eval_status="SKIPPED",
                    reason="missing_provider_or_query_key",
                    segment=rule.segment,
                    polarity=rule.polarity,
                    severity=rule.severity,
                    execution_mode=rule.execution_mode,
                    eval_mode=str(rule.condition.get("eval_mode", "")),
                    provider=provider,
                    query_key=query_key,
                    signal_level="SKIPPED",
                    monitoring_context=rule.monitoring_context,
                )
            )
            continue

        evaluated += 1
        observation: dict[str, Any] = {}
        eval_reason_override: str | None = None
        event_signal_override: str | None = None
        event_impact_direction: str | None = None
        event_matched_items: list[dict[str, Any]] = []
        event_summary_override: str = ""
        rule_target_type = str(rule.condition.get("target_type", "FLOOR")).strip().upper()
        if rule_target_type not in {"FLOOR", "TARGET"}:
            rule_target_type = "FLOOR"
        is_deterministic_target = (
            rule.execution_mode == "DETERMINISTIC"
            and str(rule.condition.get("eval_mode", "NUMERIC")).upper() == "NUMERIC"
            and rule_target_type == "TARGET"
        )

        if today > date.fromisoformat(rule.deadline) and not is_deterministic_target:
            alert = _build_deadline_expired_alert(
                rule, today, checked_at_iso, f"{provider}:{query_key}"
            )
        elif agent_runner is not None:
            alert = agent_runner(rule, system_prompt, today, checked_at_iso, demo_trigger)
        elif rule.execution_mode == "AGENT":
            agent_gaps: list[dict[str, Any]] = []
            try:
                if use_llm and get_gemini_api_key("flash"):
                    alert, observation = _run_monitor_agent_gemini(
                        rule,
                        system_prompt,
                        today,
                        checked_at_iso,
                        demo_trigger,
                        use_live_db=use_live_db,
                        enable_external_fallback=enable_external_fallback,
                        collected_gaps=agent_gaps,
                    )
                else:
                    alert = _build_agent_needs_check_alert(
                        rule,
                        checked_at_iso,
                        (
                            "오프라인(--no-llm) 모드에서는 AGENT 복합 가설을 수동 점검(NEEDS_CHECK)으로 분류함"
                            if not use_llm
                            else "AGENT 가설 평가를 위한 GEMINI_API_KEY(또는 FLASH_KEY)가 미설정됨"
                        ),
                    )
            except Exception as exc:
                logger.exception("AGENT monitor failed for %s: %s", rule.hypothesis_id, exc)
                alert = _build_agent_needs_check_alert(
                    rule,
                    checked_at_iso,
                    f"AGENT 호출/파싱 예외 발생: {exc}",
                )

            if alert is None and observation.get("agent_calculation_notes"):
                eval_reason_override = str(observation["agent_calculation_notes"])
                event_summary_override = str(observation["agent_calculation_notes"])

            for item in agent_gaps:
                gap_dict = item["gap"]
                gap_rec = build_db_gap_record(
                    gap_type=gap_dict["gap_type"],
                    ticker=rule.ticker,
                    hypothesis_id=rule.hypothesis_id,
                    provider=item["provider"],
                    query_key=item["query_key"],
                    db_as_of=gap_dict.get("db_as_of"),
                    staleness_days=gap_dict.get("staleness_days"),
                    external_source=gap_dict.get("external_source"),
                    external_success=bool(gap_dict.get("external_success", False)),
                    improvement_note=str(gap_dict.get("improvement_note", "")),
                )
                db_gaps.append(gap_rec)
                record_db_gap(gap_rec, gaps_path=gaps_path)
        else:
            observation = fetch_mcp_observation(
                provider=provider,
                query_key=query_key,
                condition=rule.condition,
                demo_trigger=demo_trigger,
                use_live_db=use_live_db,
                as_of_date=today.isoformat(),
                enable_external_fallback=enable_external_fallback,
                company_name=company_name or None,
                ticker=rule.ticker,
                allow_live_collect=effective_live_collect,
                news_lookback_days=news_lookback_days,
            )
            gap_dict = observation.get("db_gap")
            if isinstance(gap_dict, dict):
                gap_rec = build_db_gap_record(
                    gap_type=gap_dict["gap_type"],
                    ticker=rule.ticker,
                    hypothesis_id=rule.hypothesis_id,
                    provider=provider,
                    query_key=query_key,
                    db_as_of=gap_dict.get("db_as_of"),
                    staleness_days=gap_dict.get("staleness_days"),
                    external_source=gap_dict.get("external_source"),
                    external_success=bool(gap_dict.get("external_success", False)),
                    improvement_note=str(gap_dict.get("improvement_note", "")),
                )
                db_gaps.append(gap_rec)
                record_db_gap(gap_rec, gaps_path=gaps_path)

            eval_reason_override = None
            articles = list(observation.get("articles") or [])
            if (
                rule.condition.get("eval_mode") == "EVENT"
                and articles
                and seen_event_id_set
            ):
                unseen_articles = [
                    art
                    for art in articles
                    if extract_event_item_id(
                        art,
                        ticker=rule.ticker,
                        hypothesis_id=rule.hypothesis_id,
                    )
                    not in seen_event_id_set
                ]
                if len(unseen_articles) < len(articles):
                    logger.info(
                        "Filtered %d already-seen event item(s) for %s (%s)",
                        len(articles) - len(unseen_articles),
                        rule.hypothesis_id,
                        rule.ticker,
                    )
                    observation = {**observation, "articles": unseen_articles}
                    if not unseen_articles:
                        eval_reason_override = "all_articles_already_seen"
                articles = unseen_articles

            should_verify_event = (
                rule.condition.get("eval_mode") == "EVENT"
                and bool(articles)
                and observation.get("status") not in {"UNSUPPORTED_QUERY", "DATA_MISSING", "DB_VALUE_UNEXTRACTED"}
                and (
                    event_verifier is not None
                    or (verify_events_with_llm and use_live_db and not demo_trigger and bool(get_gemini_api_key("flash")))
                )
            )

            if should_verify_event:
                try:
                    applied_skill = resolve_event_skill_path(
                        provider,
                        news_skill_path=news_skill_path,
                        dart_skill_path=dart_skill_path,
                    )
                    if event_verifier is not None:
                        decision = event_verifier(rule, company_name, articles, provider)
                    else:
                        decision = _verify_event_candidates_gemini(
                            rule,
                            company_name,
                            articles,
                            provider,
                            role_path=role_path,
                            news_skill_path=news_skill_path,
                            dart_skill_path=dart_skill_path,
                        )
                    valid_indices = [i for i in decision.relevant_indices if 0 <= i < len(articles)]
                    resolved_level = decision.signal_level or ("TRIGGERED" if decision.triggered else "NOISE")
                    is_triggered = (decision.triggered or resolved_level == "TRIGGERED") and bool(valid_indices)
                    is_watch = (not is_triggered) and resolved_level == "WATCH" and bool(valid_indices)
                    event_impact_direction = decision.impact_direction

                    if is_triggered:
                        selected = [articles[i] for i in valid_indices]
                        event_matched_items = selected
                        event_signal_override = "TRIGGERED"
                        first_sel = selected[0]
                        source_label = observation.get("source_label", f"{provider}:{query_key}")
                        event_summary_override = (
                            decision.summary.strip()
                            or f"[{rule.name}] 관련 이벤트 감지: {first_sel.get('title', '')}"
                        )
                        alert = AlertPayload(
                            hypothesis_id=rule.hypothesis_id,
                            ticker=rule.ticker,
                            hypothesis_name=rule.name,
                            polarity=rule.polarity,
                            severity=rule.severity,
                            alert_state="TRIGGERED",
                            summary=event_summary_override,
                            checked_source=source_label,
                            checked_at=checked_at_iso,
                            details={
                                "matched_articles": selected,
                                "data_origin": observation.get("data_origin", "unknown"),
                                "monitoring_context": rule.monitoring_context,
                                "llm_verified": True,
                                "applied_skill": applied_skill.name,
                                "verification_reason": decision.reason,
                                "signal_level": "TRIGGERED",
                                "impact_direction": decision.impact_direction,
                            },
                        )
                    elif is_watch:
                        selected = [articles[i] for i in valid_indices]
                        event_matched_items = selected
                        event_signal_override = "WATCH"
                        first_sel = selected[0]
                        event_summary_override = (
                            decision.summary.strip()
                            or f"[{rule.name}] 관찰 필요 이벤트: {first_sel.get('title', '')}"
                        )
                        alert = None
                        eval_reason_override = decision.reason
                    else:
                        alert = None
                        eval_reason_override = f"llm_filtered: {decision.reason}"
                except Exception as exc:
                    logger.warning(
                        "LLM event verification failed for %s (%s), falling back to deterministic evaluate_rule: %s",
                        rule.hypothesis_id,
                        provider,
                        exc,
                    )
                    alert = evaluate_rule(
                        rule=rule,
                        observation=observation,
                        as_of_date=today,
                        checked_at=checked_at_iso,
                    )
            else:
                alert = evaluate_rule(
                    rule=rule,
                    observation=observation,
                    as_of_date=today,
                    checked_at=checked_at_iso,
                )

        if alert is not None:
            alerts.append(alert)
            send_res = send_alert(
                alert=alert,
                history_path=history_path,
                notifier=notifier,
            )
            send_results.append(send_res)
            eval_status = (
                "DEADLINE_EXPIRED"
                if alert.alert_state == "DEADLINE_EXPIRED"
                else ("NEEDS_CHECK" if alert.alert_state == "NEEDS_CHECK" else "TRIGGERED")
            )
            if not event_matched_items and isinstance(alert.details.get("matched_articles"), list):
                event_matched_items = alert.details["matched_articles"]
        else:
            eval_status = "OK"

        eval_mode_str = (
            "AGENT"
            if rule.execution_mode == "AGENT"
            else str(rule.condition.get("eval_mode", "NUMERIC"))
        )
        op_str = str(rule.condition.get("operator", ""))
        target_val = rule.condition.get("target_value")
        observed_val = (
            _format_agent_observed_value(observation)
            if rule.execution_mode == "AGENT"
            else observation.get("value")
        )
        cadence_val, refresh_cycle_val = resolve_cadence(
            provider,
            query_key,
            eval_mode=eval_mode_str,
            refresh_cycle=observation.get("refresh_cycle"),
        )

        buffer_pct: float | None = None
        progress_pct: float | None = None
        if (
            eval_mode_str == "NUMERIC"
            and op_str in _OPERATORS
            and observed_val is not None
            and target_val is not None
        ):
            try:
                obs_f = float(observed_val)
                tgt_f = float(target_val)
                if rule_target_type == "TARGET":
                    _, progress_pct, target_note = _evaluate_target_numeric(
                        rule=rule,
                        observed_f=obs_f,
                        target_f=tgt_f,
                        op_str=op_str,
                        unit=str(rule.condition.get("unit", observation.get("unit", ""))),
                        today=today,
                        deadline_date=date.fromisoformat(rule.deadline),
                        observation=observation,
                        source_label=observation.get("source_label", f"{provider}:{query_key}"),
                        checked_at_iso=checked_at_iso,
                    )
                    if alert is None and not event_summary_override:
                        event_summary_override = target_note
                        if eval_reason_override is None:
                            eval_reason_override = target_note
                else:
                    buffer_pct = compute_numeric_buffer_pct(obs_f, tgt_f, op_str)
            except (TypeError, ValueError):
                buffer_pct = None
                progress_pct = None

        if eval_status == "DEADLINE_EXPIRED":
            signal_level = "DEADLINE_EXPIRED"
        elif eval_status == "NEEDS_CHECK":
            signal_level = "NEEDS_CHECK"
        elif eval_status == "TRIGGERED":
            signal_level = "TRIGGERED"
        elif event_signal_override == "WATCH":
            signal_level = "WATCH"
        elif (
            rule_target_type != "TARGET"
            and buffer_pct is not None
            and 0.0 <= buffer_pct <= proximity_watch_pct
        ):
            signal_level = "WATCH"
        else:
            signal_level = "OK"

        if event_impact_direction is None and alert is not None:
            alert_dir = (alert.details or {}).get("impact_direction")
            if alert_dir in {"POSITIVE", "NEGATIVE", "NEUTRAL"}:
                event_impact_direction = str(alert_dir)
        if event_impact_direction is None and signal_level == "TRIGGERED":
            event_impact_direction = (
                "NEGATIVE"
                if (alert.polarity if alert is not None else rule.polarity) == "BAD"
                else "POSITIVE"
            )

        rule_records.append(
            RuleEvaluationRecord(
                hypothesis_id=rule.hypothesis_id,
                ticker=rule.ticker,
                hypothesis_name=rule.name,
                rule_status=rule.status,
                eval_status=eval_status,
                data_origin=str(observation.get("data_origin", mode)),
                observed_value=observed_val,
                target_value=target_val,
                unit=str(rule.condition.get("unit", observation.get("unit", ""))),
                data_as_of=observation.get("as_of"),
                staleness_days=observation.get("staleness_days"),
                reason=alert.summary if alert else (eval_reason_override or "within_threshold"),
                segment=rule.segment,
                polarity=rule.polarity,
                severity=rule.severity,
                execution_mode=rule.execution_mode,
                eval_mode=eval_mode_str,
                provider=provider,
                query_key=query_key,
                operator=op_str,
                buffer_pct=buffer_pct,
                signal_level=signal_level,  # type: ignore[arg-type]
                impact_direction=event_impact_direction,  # type: ignore[arg-type]
                matched_items=event_matched_items,
                monitoring_context=rule.monitoring_context,
                summary=event_summary_override or (alert.summary if alert else ""),
                cadence=cadence_val,
                refresh_cycle=refresh_cycle_val,
                next_refresh_at=observation.get("next_refresh_at"),
                deadline=rule.deadline,
                target_type=rule_target_type,  # type: ignore[arg-type]
                progress_pct=progress_pct,
                prev_observed_value=observation.get("previous_value"),
            )
        )

    logger.info(
        "Monitor run complete: ticker=%s mode=%s evaluated=%d skipped=%d alerts=%d db_gaps=%d",
        ticker,
        mode,
        evaluated,
        skipped,
        len(alerts),
        len(db_gaps),
    )

    return MonitorRunResult(
        ticker=ticker,
        evaluated_rules=evaluated,
        skipped_rules=skipped,
        triggered_alerts=alerts,
        send_results=send_results,
        mode=mode,
        rule_records=rule_records,
        db_gaps=db_gaps,
    )
