"""Stage 4: 데일리 투자 아이디어 브리핑 리포트 생성 엔진 (`engine/daily_briefing.py`).

Stage 1B(컨센서스 룰 변경)와 Stage 3(실데이터 모니터링·이벤트 검증)의 구조화 결과를 집계하고,
`briefing_agent`의 내러티브(Executive Summary + 종목별 1~2줄 해석)를 결합해
`reports/daily/{YYYY-MM-DD}.{json, html, md}` 파일을 자동 생성한다.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from engine.briefing_renderer import (
    extract_record_links,
    format_metric_summary,
    render_daily_briefing_html,
    render_daily_briefing_md,
)
from engine.catalog import resolve_cadence
from engine.llm_retry import get_gemini_api_key
from engine.monitor_and_compare import extract_event_item_id
from engine.prompts import compose_agent_prompt
from engine.schemas import AlertPayload, ImpactDirection, RuleEvaluationRecord

logger = logging.getLogger("hr_ax_monitor.daily_briefing")

DEFAULT_BRIEFING_ROLE_PATH = Path("roles/briefing_agent.md")
DEFAULT_BRIEFING_SKILL_PATH = Path("skills/compose_daily_briefing.md")
DEFAULT_DAILY_REPORTS_DIR = Path("reports/daily")
DEFAULT_SEEN_EVENT_RETENTION_DAYS = 14

BriefingBadge = Literal["TRIGGERED", "RULE_CHANGE", "WATCH", "UPDATED", "NEEDS_CHECK"]

_BADGE_PRIORITY: dict[str, int] = {
    "TRIGGERED": 1,
    "RULE_CHANGE": 2,
    "WATCH": 3,
    "UPDATED": 4,
    "NEEDS_CHECK": 5,
}


class TickerCommentaryItem(BaseModel):
    """변동이 발생한 개별 종목의 투자 아이디어 관점 해석."""

    ticker: str = Field(..., min_length=1, description="6자리 종목코드")
    commentary: str = Field(..., min_length=1, description="투자 아이디어 관점의 1~2문장 해석")


class BriefingNarrative(BaseModel):
    """briefing_agent가 생성하는 Structured Output 내러티브."""

    executive_summary: str = Field(
        ...,
        min_length=1,
        description="오늘의 한 줄 결론 (2~3문장, 220자 이내 권장)",
    )
    ticker_commentaries: list[TickerCommentaryItem] = Field(
        default_factory=list,
        description="변동이 발생한 종목별 1~2문장 해석 목록",
    )


class BriefingLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    url: str = ""
    published_at: str = ""
    source: str = ""


class BriefingFeedItem(BaseModel):
    """Layer 1 피드 항목 (오늘 주목해야 할 변화)."""

    model_config = ConfigDict(extra="forbid")

    badge: BriefingBadge
    sub_label: str = ""
    ticker: str
    company: str
    segment: str = ""
    hypothesis_id: str
    hypothesis_name: str
    headline: str
    metric_summary: str = ""
    detail_text: str = ""
    impact_direction: ImpactDirection | None = None
    source_label: str = ""
    links: list[BriefingLink] = Field(default_factory=list)


class RuleChangeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str
    hypothesis_name: str
    change_type: str
    summary: str
    changed_fields: list[str] = Field(default_factory=list)
    trigger_brokers: list[str] = Field(default_factory=list)


class TickerBriefingSection(BaseModel):
    """Layer 2 종목별 투자 아이디어 체크 카드."""

    model_config = ConfigDict(extra="forbid")

    ticker: str
    company: str
    has_updates: bool
    commentary: str = ""
    triggered_count: int = 0
    rule_change_count: int = 0
    watch_count: int = 0
    updated_count: int = 0
    needs_check_count: int = 0
    ok_count: int = 0
    active_rule_count: int = 0
    has_periodic_updates: bool = False
    rule_changes: list[RuleChangeSummary] = Field(default_factory=list)
    quant_records: list[RuleEvaluationRecord] = Field(default_factory=list)
    daily_records: list[RuleEvaluationRecord] = Field(default_factory=list)
    periodic_records: list[RuleEvaluationRecord] = Field(default_factory=list)
    event_records: list[RuleEvaluationRecord] = Field(default_factory=list)
    no_source_names: list[str] = Field(default_factory=list)
    needs_threshold_names: list[str] = Field(default_factory=list)
    spec_path: str = ""


class BriefingCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_tickers: int = 0
    active_tickers: int = 0
    unchanged_tickers: int = 0
    triggered: int = 0
    triggered_negative: int = 0
    triggered_positive: int = 0
    rule_change: int = 0
    watch: int = 0
    updated: int = 0
    needs_check: int = 0
    ok_rules: int = 0


class DailyBriefingReport(BaseModel):
    """Stage 4 최종 브리핑 SSoT 데이터 모델 (`reports/daily/{YYYY-MM-DD}.json`)."""

    model_config = ConfigDict(extra="forbid")

    as_of_date: str
    generated_at: str
    previous_briefing_date: str | None = None
    executive_summary: str
    narrative_mode: str = "deterministic_fallback"
    counts: BriefingCounts
    feed_items: list[BriefingFeedItem] = Field(default_factory=list)
    active_tickers: list[TickerBriefingSection] = Field(default_factory=list)
    unchanged_tickers: list[TickerBriefingSection] = Field(default_factory=list)
    seen_event_ids: dict[str, str] = Field(default_factory=dict)


@dataclass
class TickerBriefingInput:
    """run_daily.py가 종목별로 Stage 4에 넘기는 입력 묶음."""

    ticker: str
    company: str = ""
    rule_change_alerts: list[AlertPayload] = field(default_factory=list)
    rule_records: list[RuleEvaluationRecord] = field(default_factory=list)
    spec_path: str = ""


@dataclass(frozen=True)
class DailyBriefingPaths:
    json_path: Path
    html_path: Path
    md_path: Path


NarrativeFn = Callable[[dict[str, Any]], BriefingNarrative]


def _extract_links(rec: RuleEvaluationRecord) -> list[BriefingLink]:
    return [BriefingLink(**item) for item in extract_record_links(rec)]


def load_previous_briefing(
    reports_dir: Path = DEFAULT_DAILY_REPORTS_DIR,
    *,
    before_date: str,
) -> DailyBriefingReport | None:
    """기준일(before_date)보다 이전 날짜 중 가장 최신 브리핑 JSON을 로드한다 (당일 재실행 멱등성 보장)."""
    if not reports_dir.exists():
        return None
    try:
        ref = date.fromisoformat(before_date.strip()[:10])
    except ValueError:
        return None

    candidates: list[tuple[date, Path]] = []
    for path in reports_dir.glob("*.json"):
        try:
            stem_date = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if stem_date < ref:
            candidates.append((stem_date, path))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, path in candidates:
        try:
            return DailyBriefingReport.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse previous briefing %s: %s", path, exc)
            continue
    return None


def extract_previous_seen_event_ids(
    previous_report: DailyBriefingReport | None,
    *,
    as_of_date: str,
    retention_days: int = DEFAULT_SEEN_EVENT_RETENTION_DAYS,
) -> dict[str, str]:
    """직전 브리핑에서 최근 retention_days 이내 기노출 이벤트 ID 맵(event_id -> first_seen_date)을 이월한다."""
    if previous_report is None:
        return {}
    try:
        ref = date.fromisoformat(as_of_date.strip()[:10])
    except ValueError:
        ref = date.today()
    cutoff = ref - timedelta(days=max(1, retention_days))

    retained: dict[str, str] = {}

    def _keep(eid: str, seen_date_str: str) -> None:
        if not eid:
            return
        try:
            seen_dt = date.fromisoformat(seen_date_str[:10])
        except ValueError:
            seen_dt = ref
        if cutoff <= seen_dt <= ref:
            existing = retained.get(eid)
            if existing is None or seen_date_str[:10] < existing:
                retained[eid] = seen_date_str[:10]

    for eid, seen_str in (previous_report.seen_event_ids or {}).items():
        _keep(eid, seen_str)

    # 구버전 리포트(seen_event_ids 미포함) 호환: 직전 리포트의 이벤트 매칭 항목에서도 추출
    prev_date = previous_report.as_of_date
    for sec in (*previous_report.active_tickers, *previous_report.unchanged_tickers):
        for rec in sec.event_records:
            if rec.signal_level not in {"TRIGGERED", "WATCH"}:
                continue
            for item in rec.matched_items:
                eid = extract_event_item_id(
                    item,
                    ticker=sec.ticker,
                    hypothesis_id=rec.hypothesis_id,
                )
                _keep(eid, prev_date)

    return retained


def _build_previous_record_map(
    previous_report: DailyBriefingReport | None,
) -> dict[tuple[str, str], RuleEvaluationRecord]:
    if previous_report is None:
        return {}
    rec_map: dict[tuple[str, str], RuleEvaluationRecord] = {}
    for sec in (*previous_report.active_tickers, *previous_report.unchanged_tickers):
        for rec in (*sec.quant_records, *sec.daily_records, *sec.periodic_records, *sec.event_records):
            rec_map[(sec.ticker, rec.hypothesis_id)] = rec
    return rec_map


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _format_delta_text(diff: float, unit: str) -> str:
    if abs(diff) < 1e-6:
        return "보합"
    unit_clean = (unit or "").strip()
    if unit_clean == "%":
        return f"{diff:+.1f}%p"
    abs_d = abs(diff)
    if abs_d >= 100:
        num = f"{diff:+.1f}"
    elif abs_d >= 1:
        num = f"{diff:+.2f}".rstrip("0").rstrip(".")
        if "." not in num:
            num += ".0"
    else:
        num = f"{diff:+.3f}".rstrip("0").rstrip(".")
    return f"{num} {unit_clean}".strip() if unit_clean else num


def _enrich_record_with_delta(
    rec: RuleEvaluationRecord,
    *,
    ticker: str,
    as_of_date: str,
    previous_report: DailyBriefingReport | None,
    prev_rec: RuleEvaluationRecord | None,
    active_seen_events: dict[str, str],
) -> tuple[RuleEvaluationRecord, list[str]]:
    """단일 평가 레코드에 cadence, delta, is_fresh_update, 이벤트 중복 차단을 결정론적으로 적용한다."""
    cadence_val, refresh_cycle_val = resolve_cadence(
        rec.provider,
        rec.query_key,
        eval_mode=rec.eval_mode,
        refresh_cycle=rec.refresh_cycle or None,
    )

    updates: dict[str, Any] = {
        "cadence": cadence_val,
        "refresh_cycle": refresh_cycle_val,
    }

    # 1) 수치 Delta 계산 (직전 브리핑 관측치 우선, 없으면 observation_store의 previous_value 활용)
    base_prev: float | str | None = None
    if prev_rec is not None and _is_real_number(prev_rec.observed_value):
        base_prev = prev_rec.observed_value
    elif _is_real_number(rec.prev_observed_value):
        base_prev = rec.prev_observed_value

    if _is_real_number(rec.observed_value) and _is_real_number(base_prev):
        diff = round(float(rec.observed_value) - float(base_prev), 4)
        updates["prev_observed_value"] = float(base_prev)
        updates["delta_value"] = diff
        updates["delta_text"] = _format_delta_text(diff, rec.unit)

    # 2) Cadence별 is_fresh_update & 이벤트 중복 차단
    newly_seen_ids: list[str] = []
    if cadence_val == "daily":
        updates["is_fresh_update"] = True
    elif cadence_val == "periodic":
        if previous_report is None or prev_rec is None:
            updates["is_fresh_update"] = True
        else:
            data_changed = (
                (rec.data_as_of or "") != (prev_rec.data_as_of or "")
                or rec.observed_value != prev_rec.observed_value
            )
            deadline_reached = bool(rec.deadline) and as_of_date >= rec.deadline
            new_check_issue = (
                rec.signal_level in {"NEEDS_CHECK", "DEADLINE_EXPIRED"}
                and prev_rec.signal_level != rec.signal_level
            )
            updates["is_fresh_update"] = data_changed or deadline_reached or new_check_issue
    else:  # event
        if rec.signal_level in {"TRIGGERED", "WATCH"} and rec.matched_items:
            unseen_items: list[dict[str, Any]] = []
            for item in rec.matched_items:
                eid = extract_event_item_id(item, ticker=ticker, hypothesis_id=rec.hypothesis_id)
                if eid and eid in active_seen_events:
                    continue
                unseen_items.append(item)
                if eid:
                    newly_seen_ids.append(eid)
            if not unseen_items:
                updates["matched_items"] = []
                updates["signal_level"] = "OK"
                updates["eval_status"] = "OK"
                updates["impact_direction"] = None
                updates["summary"] = ""
                updates["reason"] = "already_seen_in_previous_briefing"
                updates["is_fresh_update"] = False
            else:
                updates["matched_items"] = unseen_items
                updates["is_fresh_update"] = True
        else:
            updates["is_fresh_update"] = rec.signal_level in {"TRIGGERED", "WATCH", "NEEDS_CHECK", "DEADLINE_EXPIRED"}

    return rec.model_copy(update=updates), newly_seen_ids


def _build_deterministic_narrative(
    as_of_date: str,
    counts: BriefingCounts,
    active_tickers: list[TickerBriefingSection],
    unchanged_tickers: list[TickerBriefingSection],
) -> BriefingNarrative:
    """변동이 없거나 LLM 미사용/실패 시 사용하는 결정론적 요약."""
    if not active_tickers:
        summary = (
            f"{as_of_date} 기준 관심 {counts.total_tickers}종목 모두 특이 업데이트 없이 "
            f"기존 투자 아이디어(활성 가설 {counts.ok_rules}건)를 정상 유지 중입니다."
        )
        return BriefingNarrative(executive_summary=summary, ticker_commentaries=[])

    active_names = ", ".join(t.company or t.ticker for t in active_tickers[:4])
    if len(active_tickers) > 4:
        active_names += f" 외 {len(active_tickers) - 4}종목"

    parts: list[str] = []
    if counts.triggered:
        parts.append(f"이탈/확정 {counts.triggered}건")
    if counts.rule_change:
        parts.append(f"룰 변경 {counts.rule_change}건")
    if counts.watch:
        parts.append(f"관찰 {counts.watch}건")
    if counts.updated:
        parts.append(f"정기 갱신 {counts.updated}건")
    if counts.needs_check:
        parts.append(f"점검 필요 {counts.needs_check}건")

    summary = (
        f"관심 {counts.total_tickers}종목 중 {active_names}에서 투자 아이디어 관련 업데이트 "
        f"({', '.join(parts)})가 확인되었습니다."
    )
    if unchanged_tickers:
        ok_names = "·".join(t.company or t.ticker for t in unchanged_tickers[:5])
        if len(unchanged_tickers) > 5:
            ok_names += f" 외 {len(unchanged_tickers) - 5}종목"
        summary += f" {ok_names}은(는) 특이사항 없이 기존 가설을 유지 중입니다."

    commentaries: list[TickerCommentaryItem] = []
    for sec in active_tickers:
        t_parts: list[str] = []
        if sec.triggered_count:
            t_parts.append(f"이탈/확정 {sec.triggered_count}건")
        if sec.rule_change_count:
            t_parts.append(f"컨센서스 룰 변경 {sec.rule_change_count}건")
        if sec.watch_count:
            t_parts.append(f"관찰 시그널 {sec.watch_count}건")
        if sec.updated_count:
            t_parts.append(f"정기 KPI 갱신 {sec.updated_count}건")
        if sec.needs_check_count:
            t_parts.append(f"점검 필요 {sec.needs_check_count}건")
        text = (
            f"활성 가설 {sec.active_rule_count}건 중 {', '.join(t_parts)}이 확인되었습니다. "
            f"나머지 {sec.ok_count}건은 정상 범위입니다."
        )
        commentaries.append(TickerCommentaryItem(ticker=sec.ticker, commentary=text))

    return BriefingNarrative(executive_summary=summary, ticker_commentaries=commentaries)


def _generate_narrative_gemini(
    llm_input: dict[str, Any],
    *,
    role_path: Path = DEFAULT_BRIEFING_ROLE_PATH,
    skill_path: Path = DEFAULT_BRIEFING_SKILL_PATH,
) -> BriefingNarrative:
    """briefing_agent Role + compose_daily_briefing Skill로 Gemini Structured Output을 생성한다."""
    from google import genai
    from google.genai import types

    system_instruction = compose_agent_prompt(role_path, skill_path)
    user_prompt = (
        "아래는 검증 완료된 데일리 모니터링 집계 JSON입니다. "
        "스킬 규칙에 따라 executive_summary와 active_tickers의 종목별 commentary를 작성하십시오.\n\n"
        + json.dumps(llm_input, ensure_ascii=False, indent=2)
    )

    client = genai.Client(api_key=get_gemini_api_key("neon"))
    model = (
        os.getenv("GEMINI_BRIEFING_MODEL")
        or os.getenv("GEMINI_SYNTHESIZER_MODEL")
        or "gemini-4-neon"
    )
    resp = client.models.generate_content(
        model=model,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=BriefingNarrative,
            temperature=0.2,
        ),
    )
    return BriefingNarrative.model_validate_json(resp.text)


def build_briefing_report(
    ticker_inputs: list[TickerBriefingInput],
    *,
    as_of_date: str,
    generated_at: str | None = None,
    use_llm: bool = True,
    narrative_fn: NarrativeFn | None = None,
    previous_report: DailyBriefingReport | None = None,
    seen_event_retention_days: int = DEFAULT_SEEN_EVENT_RETENTION_DAYS,
    role_path: Path = DEFAULT_BRIEFING_ROLE_PATH,
    skill_path: Path = DEFAULT_BRIEFING_SKILL_PATH,
) -> DailyBriefingReport:
    """Stage 1B + Stage 3 결과를 종합해 Delta-First DailyBriefingReport(SSoT)를 구축한다."""
    gen_iso = generated_at or datetime.now(timezone.utc).isoformat()
    prev_record_map = _build_previous_record_map(previous_report)
    active_seen_events = extract_previous_seen_event_ids(
        previous_report,
        as_of_date=as_of_date,
        retention_days=seen_event_retention_days,
    )
    next_seen_events: dict[str, str] = dict(active_seen_events)

    feed_items: list[BriefingFeedItem] = []
    active_tickers: list[TickerBriefingSection] = []
    unchanged_tickers: list[TickerBriefingSection] = []

    total_triggered = 0
    total_triggered_negative = 0
    total_triggered_positive = 0
    total_rule_change = 0
    total_watch = 0
    total_updated = 0
    total_needs_check = 0
    total_ok_rules = 0

    for inp in ticker_inputs:
        company = inp.company or inp.ticker
        rule_changes: list[RuleChangeSummary] = []
        quant_records: list[RuleEvaluationRecord] = []
        daily_records: list[RuleEvaluationRecord] = []
        periodic_records: list[RuleEvaluationRecord] = []
        event_records: list[RuleEvaluationRecord] = []
        no_source_names: list[str] = []
        needs_threshold_names: list[str] = []

        t_triggered = 0
        t_rule_change = 0
        t_watch = 0
        t_updated = 0
        t_needs_check = 0
        t_ok = 0
        has_periodic_updates = False

        # 1) Stage 1B RULE_CHANGE alerts
        for rc in inp.rule_change_alerts:
            if rc.alert_state not in {"RULE_ADDED", "RULE_MODIFIED", "RULE_REMOVED"}:
                continue
            t_rule_change += 1
            details = rc.details or {}
            changed_fields = [str(f) for f in details.get("changed_fields", [])]
            trigger_brokers = [str(b) for b in details.get("trigger_brokers", [])]
            rule_changes.append(
                RuleChangeSummary(
                    hypothesis_id=rc.hypothesis_id,
                    hypothesis_name=rc.hypothesis_name,
                    change_type=rc.alert_state,
                    summary=rc.summary,
                    changed_fields=changed_fields,
                    trigger_brokers=trigger_brokers,
                )
            )
            feed_items.append(
                BriefingFeedItem(
                    badge="RULE_CHANGE",
                    sub_label=rc.alert_state,
                    ticker=inp.ticker,
                    company=company,
                    hypothesis_id=rc.hypothesis_id,
                    hypothesis_name=rc.hypothesis_name,
                    headline=rc.hypothesis_name,
                    metric_summary=rc.alert_state,
                    detail_text=rc.summary,
                    source_label=rc.checked_source,
                )
            )

        # 2) Stage 3 RuleEvaluationRecords (Cadence + Delta-First 게이트 적용)
        for raw_rec in inp.rule_records:
            if raw_rec.rule_status == "NO_SOURCE":
                no_source_names.append(raw_rec.hypothesis_name)
                continue
            if raw_rec.rule_status == "NEEDS_THRESHOLD":
                needs_threshold_names.append(raw_rec.hypothesis_name)
                continue
            if raw_rec.eval_status == "SKIPPED":
                continue

            prev_rec = prev_record_map.get((inp.ticker, raw_rec.hypothesis_id))
            rec, newly_seen = _enrich_record_with_delta(
                raw_rec,
                ticker=inp.ticker,
                as_of_date=as_of_date,
                previous_report=previous_report,
                prev_rec=prev_rec,
                active_seen_events=active_seen_events,
            )
            for eid in newly_seen:
                next_seen_events.setdefault(eid, as_of_date)

            if rec.cadence == "event" or rec.eval_mode == "EVENT":
                event_records.append(rec)
            else:
                quant_records.append(rec)
                if rec.cadence == "periodic":
                    periodic_records.append(rec)
                    if rec.is_fresh_update and (
                        previous_report is not None or rec.signal_level != "OK"
                    ):
                        has_periodic_updates = True
                else:
                    daily_records.append(rec)

            # 주기형(periodic) 미갱신 항목은 Layer 1 피드·Layer 0 변화 카운트에서 제외하고 현황판에만 유지
            if rec.cadence == "periodic" and not rec.is_fresh_update:
                t_ok += 1
                continue

            sig = rec.signal_level
            if sig == "TRIGGERED":
                t_triggered += 1
                if rec.impact_direction == "POSITIVE":
                    total_triggered_positive += 1
                    sub = "마일스톤" if rec.eval_mode == "EVENT" else "목표 달성"
                else:
                    total_triggered_negative += 1
                    sub = "이벤트" if rec.eval_mode == "EVENT" else (
                        "목표 미달/역행" if rec.target_type == "TARGET" else "임계치 이탈"
                    )
                feed_items.append(
                    BriefingFeedItem(
                        badge="TRIGGERED",
                        sub_label=sub,
                        ticker=inp.ticker,
                        company=company,
                        segment=rec.segment,
                        hypothesis_id=rec.hypothesis_id,
                        hypothesis_name=rec.hypothesis_name,
                        headline=rec.hypothesis_name,
                        metric_summary=format_metric_summary(rec),
                        detail_text=rec.summary or rec.reason,
                        impact_direction=rec.impact_direction,
                        source_label=f"{rec.provider}:{rec.query_key}" if rec.provider else rec.data_origin,
                        links=_extract_links(rec),
                    )
                )
            elif sig == "WATCH":
                t_watch += 1
                sub = "뉴스/공시" if rec.eval_mode == "EVENT" else "기준선 근접"
                detail = rec.summary or rec.reason
                if rec.eval_mode == "NUMERIC" and rec.buffer_pct is not None:
                    detail = (
                        f"기준선({rec.operator} {rec.target_value}{rec.unit}) 대비 여유폭 "
                        f"+{rec.buffer_pct:.1f}%로 5% 이내 근접했습니다."
                    )
                feed_items.append(
                    BriefingFeedItem(
                        badge="WATCH",
                        sub_label=sub,
                        ticker=inp.ticker,
                        company=company,
                        segment=rec.segment,
                        hypothesis_id=rec.hypothesis_id,
                        hypothesis_name=rec.hypothesis_name,
                        headline=rec.hypothesis_name,
                        metric_summary=format_metric_summary(rec),
                        detail_text=detail,
                        impact_direction=rec.impact_direction,
                        source_label=f"{rec.provider}:{rec.query_key}" if rec.provider else rec.data_origin,
                        links=_extract_links(rec),
                    )
                )
            elif sig in {"NEEDS_CHECK", "DEADLINE_EXPIRED"}:
                t_needs_check += 1
                sub = "기한 만료" if sig == "DEADLINE_EXPIRED" else "데이터 결측"
                feed_items.append(
                    BriefingFeedItem(
                        badge="NEEDS_CHECK",
                        sub_label=sub,
                        ticker=inp.ticker,
                        company=company,
                        segment=rec.segment,
                        hypothesis_id=rec.hypothesis_id,
                        hypothesis_name=rec.hypothesis_name,
                        headline=rec.hypothesis_name,
                        metric_summary=sub,
                        detail_text=rec.summary or rec.reason,
                        source_label=f"{rec.provider}:{rec.query_key}" if rec.provider else rec.data_origin,
                    )
                )
            elif rec.cadence == "periodic" and rec.is_fresh_update and previous_report is not None:
                t_updated += 1
                t_ok += 1
                delta_clause = f" (직전 대비 {rec.delta_text})" if rec.delta_text and rec.delta_text != "보합" else ""
                if rec.target_type == "TARGET" and rec.progress_pct is not None:
                    detail = (
                        rec.summary
                        or f"신규 관측치가 반영되었습니다: 진척률 {rec.progress_pct:.1f}%{delta_clause}."
                    )
                else:
                    detail = (
                        rec.summary
                        or f"정기 KPI 신규 관측치가 정상 범위로 갱신되었습니다{delta_clause}."
                    )
                feed_items.append(
                    BriefingFeedItem(
                        badge="UPDATED",
                        sub_label="목표 진척" if rec.target_type == "TARGET" else "정기 KPI",
                        ticker=inp.ticker,
                        company=company,
                        segment=rec.segment,
                        hypothesis_id=rec.hypothesis_id,
                        hypothesis_name=rec.hypothesis_name,
                        headline=rec.hypothesis_name,
                        metric_summary=format_metric_summary(rec),
                        detail_text=detail,
                        impact_direction="NEUTRAL",
                        source_label=f"{rec.provider}:{rec.query_key}" if rec.provider else rec.data_origin,
                    )
                )
            else:
                t_ok += 1

        has_updates = (t_triggered + t_rule_change + t_watch + t_updated + t_needs_check) > 0
        total_triggered += t_triggered
        total_rule_change += t_rule_change
        total_watch += t_watch
        total_updated += t_updated
        total_needs_check += t_needs_check
        total_ok_rules += t_ok

        section = TickerBriefingSection(
            ticker=inp.ticker,
            company=company,
            has_updates=has_updates,
            triggered_count=t_triggered,
            rule_change_count=t_rule_change,
            watch_count=t_watch,
            updated_count=t_updated,
            needs_check_count=t_needs_check,
            ok_count=t_ok,
            active_rule_count=len(quant_records) + len(event_records),
            has_periodic_updates=has_periodic_updates,
            rule_changes=rule_changes,
            quant_records=quant_records,
            daily_records=daily_records,
            periodic_records=periodic_records,
            event_records=event_records,
            no_source_names=no_source_names,
            needs_threshold_names=needs_threshold_names,
            spec_path=inp.spec_path or f"specs/{company}/final.md",
        )
        if has_updates:
            active_tickers.append(section)
        else:
            unchanged_tickers.append(section)

    # Sort feed items by badge priority (risk triggers ahead of positive milestones), then ticker
    feed_items.sort(
        key=lambda item: (
            _BADGE_PRIORITY.get(item.badge, 99),
            1 if (item.badge == "TRIGGERED" and item.impact_direction == "POSITIVE") else 0,
            item.ticker,
            item.hypothesis_id,
        )
    )
    # Sort active tickers by highest urgency
    active_tickers.sort(
        key=lambda sec: (
            -sec.triggered_count,
            -sec.rule_change_count,
            -sec.watch_count,
            -sec.updated_count,
            -sec.needs_check_count,
            sec.ticker,
        )
    )

    counts = BriefingCounts(
        total_tickers=len(ticker_inputs),
        active_tickers=len(active_tickers),
        unchanged_tickers=len(unchanged_tickers),
        triggered=total_triggered,
        triggered_negative=total_triggered_negative,
        triggered_positive=total_triggered_positive,
        rule_change=total_rule_change,
        watch=total_watch,
        updated=total_updated,
        needs_check=total_needs_check,
        ok_rules=total_ok_rules,
    )

    # Generate narrative (skip LLM completely if no updates -> 0 cost)
    narrative_mode = "deterministic_fallback"
    narrative: BriefingNarrative | None = None
    if active_tickers and (narrative_fn is not None or (use_llm and bool(get_gemini_api_key("neon")))):
        llm_payload = {
            "as_of_date": as_of_date,
            "previous_briefing_date": previous_report.as_of_date if previous_report else None,
            "counts": counts.model_dump(mode="json"),
            "active_tickers": [
                {
                    "ticker": sec.ticker,
                    "company": sec.company,
                    "ok_count": sec.ok_count,
                    "rule_changes": [rc.model_dump(mode="json") for rc in sec.rule_changes],
                    "signals": [
                        {
                            "hypothesis_id": r.hypothesis_id,
                            "hypothesis_name": r.hypothesis_name,
                            "segment": r.segment,
                            "cadence": r.cadence,
                            "target_type": r.target_type,
                            "signal_level": (
                                "UPDATED"
                                if (r.cadence == "periodic" and r.is_fresh_update and r.signal_level == "OK" and previous_report is not None)
                                else r.signal_level
                            ),
                            "impact_direction": r.impact_direction,
                            "observed_value": r.observed_value,
                            "prev_observed_value": r.prev_observed_value,
                            "delta_text": r.delta_text,
                            "target_value": r.target_value,
                            "operator": r.operator,
                            "unit": r.unit,
                            "buffer_pct": r.buffer_pct,
                            "progress_pct": r.progress_pct,
                            "deadline": r.deadline,
                            "data_as_of": r.data_as_of,
                            "summary": r.summary or r.reason,
                            "monitoring_context": r.monitoring_context,
                        }
                        for r in (sec.quant_records + sec.event_records)
                        if (
                            (r.cadence != "periodic" or r.is_fresh_update)
                            and (
                                r.signal_level != "OK"
                                or (r.cadence == "periodic" and r.is_fresh_update and previous_report is not None)
                            )
                        )
                    ],
                }
                for sec in active_tickers
            ],
            "unchanged_tickers": [
                {"ticker": sec.ticker, "company": sec.company, "ok_count": sec.ok_count}
                for sec in unchanged_tickers
            ],
        }
        try:
            if narrative_fn is not None:
                narrative = narrative_fn(llm_payload)
                narrative_mode = "custom_agent"
            else:
                narrative = _generate_narrative_gemini(
                    llm_payload,
                    role_path=role_path,
                    skill_path=skill_path,
                )
                narrative_mode = "gemini_briefing_agent"
        except Exception as exc:
            logger.warning("Briefing agent failed, falling back to deterministic narrative: %s", exc)
            narrative = None

    fallback = _build_deterministic_narrative(as_of_date, counts, active_tickers, unchanged_tickers)
    if narrative is None:
        narrative = fallback
        narrative_mode = "deterministic_zero_updates" if not active_tickers else "deterministic_fallback"

    commentary_map = {item.ticker: item.commentary for item in narrative.ticker_commentaries}
    fallback_map = {item.ticker: item.commentary for item in fallback.ticker_commentaries}
    for sec in active_tickers:
        sec.commentary = commentary_map.get(sec.ticker) or fallback_map.get(sec.ticker, "")

    return DailyBriefingReport(
        as_of_date=as_of_date,
        generated_at=gen_iso,
        previous_briefing_date=previous_report.as_of_date if previous_report else None,
        executive_summary=narrative.executive_summary,
        narrative_mode=narrative_mode,
        counts=counts,
        feed_items=feed_items,
        active_tickers=active_tickers,
        unchanged_tickers=unchanged_tickers,
        seen_event_ids=next_seen_events,
    )


def save_daily_briefing(
    report: DailyBriefingReport,
    output_dir: Path = DEFAULT_DAILY_REPORTS_DIR,
) -> DailyBriefingPaths:
    """DailyBriefingReport를 reports/daily/{YYYY-MM-DD}.{json, html, md}로 원자적 저장한다."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = report.as_of_date
    json_path = output_dir / f"{stem}.json"
    html_path = output_dir / f"{stem}.html"
    md_path = output_dir / f"{stem}.md"

    json_text = json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2)
    html_text = render_daily_briefing_html(report)
    md_text = render_daily_briefing_md(report)

    for path, content in ((json_path, json_text), (html_path, html_text), (md_path, md_text)):
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    logger.info("Saved daily briefing files: %s, %s, %s", json_path, html_path, md_path)
    return DailyBriefingPaths(json_path=json_path, html_path=html_path, md_path=md_path)
