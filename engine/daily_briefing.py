"""Stage 4: 데일리 투자 아이디어 브리핑 리포트 생성 엔진 (`engine/daily_briefing.py`).

Stage 1B(컨센서스 룰 변경)와 Stage 3(실데이터 모니터링·이벤트 검증)의 구조화 결과를 집계하고,
`briefing_agent`의 내러티브(Executive Summary + 종목별 1~2줄 해석)를 결합해
`reports/daily/{YYYY-MM-DD}.{json, html, md}` 파일을 자동 생성한다.
"""

from __future__ import annotations

import html
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from engine.llm_retry import get_gemini_api_key
from engine.prompts import compose_agent_prompt
from engine.schemas import AlertPayload, ImpactDirection, RuleEvaluationRecord

logger = logging.getLogger("hr_ax_monitor.daily_briefing")

DEFAULT_BRIEFING_ROLE_PATH = Path("roles/briefing_agent.md")
DEFAULT_BRIEFING_SKILL_PATH = Path("skills/compose_daily_briefing.md")
DEFAULT_DAILY_REPORTS_DIR = Path("reports/daily")

BriefingBadge = Literal["TRIGGERED", "RULE_CHANGE", "WATCH", "NEEDS_CHECK"]

_BADGE_PRIORITY: dict[str, int] = {
    "TRIGGERED": 1,
    "RULE_CHANGE": 2,
    "WATCH": 3,
    "NEEDS_CHECK": 4,
}

_BADGE_LABELS: dict[str, tuple[str, str]] = {
    "TRIGGERED": ("🔴", "이탈/확정"),
    "RULE_CHANGE": ("🟠", "룰 변경"),
    "WATCH": ("🟡", "관찰"),
    "NEEDS_CHECK": ("⚪", "점검 필요"),
    "DEADLINE_EXPIRED": ("⚪", "기한 만료"),
    "OK": ("🟢", "정상"),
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
    needs_check_count: int = 0
    ok_count: int = 0
    active_rule_count: int = 0
    rule_changes: list[RuleChangeSummary] = Field(default_factory=list)
    quant_records: list[RuleEvaluationRecord] = Field(default_factory=list)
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
    rule_change: int = 0
    watch: int = 0
    needs_check: int = 0
    ok_rules: int = 0


class DailyBriefingReport(BaseModel):
    """Stage 4 최종 브리핑 SSoT 데이터 모델 (`reports/daily/{YYYY-MM-DD}.json`)."""

    model_config = ConfigDict(extra="forbid")

    as_of_date: str
    generated_at: str
    executive_summary: str
    narrative_mode: str = "deterministic_fallback"
    counts: BriefingCounts
    feed_items: list[BriefingFeedItem] = Field(default_factory=list)
    active_tickers: list[TickerBriefingSection] = Field(default_factory=list)
    unchanged_tickers: list[TickerBriefingSection] = Field(default_factory=list)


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


def _format_metric_summary(rec: RuleEvaluationRecord) -> str:
    if rec.eval_mode == "NUMERIC" and rec.observed_value is not None and rec.target_value is not None:
        unit = f" {rec.unit}" if rec.unit else ""
        buf = ""
        if rec.buffer_pct is not None:
            sign = "+" if rec.buffer_pct > 0 else ""
            buf = f" ({sign}{rec.buffer_pct:.1f}%)"
        return f"현재 {rec.observed_value}{unit} vs 기준 {rec.operator} {rec.target_value}{unit}{buf}"
    if rec.eval_mode == "AGENT" and rec.observed_value is not None:
        return f"관측: {rec.observed_value}"
    if rec.data_as_of:
        return f"기준일 {rec.data_as_of}"
    return ""


def _extract_links(rec: RuleEvaluationRecord) -> list[BriefingLink]:
    links: list[BriefingLink] = []
    for item in rec.matched_items[:3]:
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        links.append(
            BriefingLink(
                title=title,
                url=str(item.get("url") or item.get("link") or "").strip(),
                published_at=str(item.get("published_at") or item.get("rcept_dt") or "").strip(),
                source=str(item.get("source") or "").strip(),
            )
        )
    return links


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
    role_path: Path = DEFAULT_BRIEFING_ROLE_PATH,
    skill_path: Path = DEFAULT_BRIEFING_SKILL_PATH,
) -> DailyBriefingReport:
    """Stage 1B + Stage 3 결과를 종합해 DailyBriefingReport(SSoT)를 구축한다."""
    gen_iso = generated_at or datetime.now(timezone.utc).isoformat()

    feed_items: list[BriefingFeedItem] = []
    active_tickers: list[TickerBriefingSection] = []
    unchanged_tickers: list[TickerBriefingSection] = []

    total_triggered = 0
    total_rule_change = 0
    total_watch = 0
    total_needs_check = 0
    total_ok_rules = 0

    for inp in ticker_inputs:
        company = inp.company or inp.ticker
        rule_changes: list[RuleChangeSummary] = []
        quant_records: list[RuleEvaluationRecord] = []
        event_records: list[RuleEvaluationRecord] = []
        no_source_names: list[str] = []
        needs_threshold_names: list[str] = []

        t_triggered = 0
        t_rule_change = 0
        t_watch = 0
        t_needs_check = 0
        t_ok = 0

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

        # 2) Stage 3 RuleEvaluationRecords
        for rec in inp.rule_records:
            if rec.rule_status == "NO_SOURCE":
                no_source_names.append(rec.hypothesis_name)
                continue
            if rec.rule_status == "NEEDS_THRESHOLD":
                needs_threshold_names.append(rec.hypothesis_name)
                continue
            if rec.eval_status == "SKIPPED":
                continue

            if rec.eval_mode == "EVENT":
                event_records.append(rec)
            else:
                quant_records.append(rec)

            sig = rec.signal_level
            if sig == "TRIGGERED":
                t_triggered += 1
                sub = "이벤트" if rec.eval_mode == "EVENT" else "임계치 이탈"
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
                        metric_summary=_format_metric_summary(rec),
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
                        metric_summary=_format_metric_summary(rec),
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
            else:
                t_ok += 1

        has_updates = (t_triggered + t_rule_change + t_watch + t_needs_check) > 0
        total_triggered += t_triggered
        total_rule_change += t_rule_change
        total_watch += t_watch
        total_needs_check += t_needs_check
        total_ok_rules += t_ok

        section = TickerBriefingSection(
            ticker=inp.ticker,
            company=company,
            has_updates=has_updates,
            triggered_count=t_triggered,
            rule_change_count=t_rule_change,
            watch_count=t_watch,
            needs_check_count=t_needs_check,
            ok_count=t_ok,
            active_rule_count=len(quant_records) + len(event_records),
            rule_changes=rule_changes,
            quant_records=quant_records,
            event_records=event_records,
            no_source_names=no_source_names,
            needs_threshold_names=needs_threshold_names,
            spec_path=inp.spec_path or f"specs/{company}/final.md",
        )
        if has_updates:
            active_tickers.append(section)
        else:
            unchanged_tickers.append(section)

    # Sort feed items by badge priority, then ticker
    feed_items.sort(key=lambda item: (_BADGE_PRIORITY.get(item.badge, 99), item.ticker, item.hypothesis_id))
    # Sort active tickers by highest urgency
    active_tickers.sort(
        key=lambda sec: (
            -sec.triggered_count,
            -sec.rule_change_count,
            -sec.watch_count,
            -sec.needs_check_count,
            sec.ticker,
        )
    )

    counts = BriefingCounts(
        total_tickers=len(ticker_inputs),
        active_tickers=len(active_tickers),
        unchanged_tickers=len(unchanged_tickers),
        triggered=total_triggered,
        rule_change=total_rule_change,
        watch=total_watch,
        needs_check=total_needs_check,
        ok_rules=total_ok_rules,
    )

    # Generate narrative (skip LLM completely if no updates -> 0 cost)
    narrative_mode = "deterministic_fallback"
    narrative: BriefingNarrative | None = None
    if active_tickers and (narrative_fn is not None or (use_llm and bool(get_gemini_api_key("neon")))):
        llm_payload = {
            "as_of_date": as_of_date,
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
                            "signal_level": r.signal_level,
                            "impact_direction": r.impact_direction,
                            "observed_value": r.observed_value,
                            "target_value": r.target_value,
                            "operator": r.operator,
                            "unit": r.unit,
                            "buffer_pct": r.buffer_pct,
                            "summary": r.summary or r.reason,
                            "monitoring_context": r.monitoring_context,
                        }
                        for r in (sec.quant_records + sec.event_records)
                        if r.signal_level != "OK"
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
        executive_summary=narrative.executive_summary,
        narrative_mode=narrative_mode,
        counts=counts,
        feed_items=feed_items,
        active_tickers=active_tickers,
        unchanged_tickers=unchanged_tickers,
    )


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _badge_html(level: str, sub_label: str = "") -> str:
    emoji, base_label = _BADGE_LABELS.get(level, ("⚪", level))
    label = f"{base_label} · {sub_label}" if sub_label else base_label
    css_cls = {
        "TRIGGERED": "badge-triggered",
        "RULE_CHANGE": "badge-rule",
        "WATCH": "badge-watch",
        "OK": "badge-ok",
        "NEEDS_CHECK": "badge-check",
        "DEADLINE_EXPIRED": "badge-check",
    }.get(level, "badge-check")
    return f'<span class="badge {css_cls}">{emoji} {_esc(label)}</span>'


def _impact_pill_html(direction: ImpactDirection | None) -> str:
    if direction == "POSITIVE":
        return '<span class="pill pill-pos">호재 방향</span>'
    if direction == "NEGATIVE":
        return '<span class="pill pill-neg">악재 방향</span>'
    return ""


def render_daily_briefing_html(report: DailyBriefingReport) -> str:
    """외부 CDN 없이 오프라인 열람 및 PDF 인쇄(@media print)가 가능한 자급형 HTML을 렌더링한다."""
    c = report.counts

    # Layer 1 feed items HTML
    feed_cards: list[str] = []
    for item in report.feed_items:
        links_html = ""
        if item.links:
            link_parts: list[str] = []
            for lk in item.links:
                if lk.url:
                    link_parts.append(
                        f'<a class="ext-link" href="{_esc(lk.url)}" target="_blank" rel="noopener">{_esc(lk.title)} ↗</a>'
                    )
                else:
                    link_parts.append(f'<span class="muted">{_esc(lk.title)}</span>')
            links_html = '<div class="feed-links">' + " · ".join(link_parts) + "</div>"

        seg_html = f'<span class="muted">· {_esc(item.segment)}</span>' if item.segment else ""
        metric_html = (
            f'<span class="metric-tag">{_esc(item.metric_summary)}</span>'
            if item.metric_summary
            else ""
        )
        feed_cards.append(
            f"""
            <article class="feed-card print-avoid" data-badge="{_esc(item.badge)}">
              <div class="feed-head">
                <div class="feed-meta">
                  {_badge_html(item.badge, item.sub_label)}
                  <strong class="ticker-name">{_esc(item.company)}</strong>
                  <span class="mono muted">{_esc(item.ticker)}</span>
                  {seg_html}
                  {_impact_pill_html(item.impact_direction)}
                </div>
                {metric_html}
              </div>
              <div class="feed-title">{_esc(item.headline)}</div>
              <p class="feed-desc">{_esc(item.detail_text)}</p>
              {links_html}
            </article>
            """
        )

    if feed_cards:
        feed_section_html = f"""
        <section class="section">
          <div class="section-head">
            <div class="section-title-group">
              <span class="layer-tag">Layer 1</span>
              <h2>오늘 주목해야 할 변화 ({len(report.feed_items)}건)</h2>
            </div>
            <div class="filter-bar no-print">
              <button class="filter-btn active" data-filter="ALL">전체 ({len(report.feed_items)})</button>
              <button class="filter-btn" data-filter="TRIGGERED">🔴 이탈 ({c.triggered})</button>
              <button class="filter-btn" data-filter="RULE_CHANGE">🟠 룰 변경 ({c.rule_change})</button>
              <button class="filter-btn" data-filter="WATCH">🟡 관찰 ({c.watch})</button>
              <button class="filter-btn" data-filter="NEEDS_CHECK">⚪ 점검 ({c.needs_check})</button>
            </div>
          </div>
          <div class="feed-list">{''.join(feed_cards)}</div>
        </section>
        """
    else:
        feed_section_html = """
        <section class="section">
          <div class="section-head">
            <div class="section-title-group">
              <span class="layer-tag">Layer 1</span>
              <h2>오늘 주목해야 할 변화 (0건)</h2>
            </div>
          </div>
          <div class="empty-box">🟢 오늘 투자 아이디어에 변동을 줄 만한 업데이트가 없습니다.</div>
        </section>
        """

    # Layer 2 active ticker cards
    active_cards_html: list[str] = []
    for sec in report.active_tickers:
        header_badges: list[str] = []
        if sec.triggered_count:
            header_badges.append(_badge_html("TRIGGERED", f"{sec.triggered_count}"))
        if sec.rule_change_count:
            header_badges.append(_badge_html("RULE_CHANGE", f"{sec.rule_change_count}"))
        if sec.watch_count:
            header_badges.append(_badge_html("WATCH", f"{sec.watch_count}"))
        if sec.needs_check_count:
            header_badges.append(_badge_html("NEEDS_CHECK", f"{sec.needs_check_count}"))

        # Rule changes block
        rc_html = ""
        if sec.rule_changes:
            rc_rows = "".join(
                f"""
                <div class="event-row">
                  <div>
                    <div class="row-title">{_esc(rc.hypothesis_name)}</div>
                    <div class="muted small">{_esc(rc.summary)}</div>
                  </div>
                  {_badge_html("RULE_CHANGE", rc.change_type)}
                </div>
                """
                for rc in sec.rule_changes
            )
            rc_html = f"""
            <div class="sub-block">
              <h4>컨센서스 룰 변경 (RULE_CHANGE)</h4>
              <div class="event-list">{rc_rows}</div>
            </div>
            """

        # Quant table block
        quant_html = ""
        if sec.quant_records:
            q_rows: list[str] = []
            for r in sec.quant_records:
                unit = f" {r.unit}" if r.unit else ""
                if r.eval_mode == "AGENT":
                    target_str = "복합 절차 (AGENT)"
                    obs_str = str(r.observed_value) if r.observed_value is not None else "-"
                else:
                    target_str = f"{r.operator} {r.target_value}{unit}" if r.target_value is not None else "-"
                    obs_str = f"{r.observed_value}{unit}" if r.observed_value is not None else "-"
                if r.buffer_pct is not None:
                    sign = "+" if r.buffer_pct > 0 else ""
                    buf_str = f"{sign}{r.buffer_pct:.1f}%"
                else:
                    buf_str = "-"
                as_of_str = r.data_as_of or "-"
                q_rows.append(
                    f"""
                    <tr>
                      <td>
                        <div class="row-title">{_esc(r.hypothesis_name)}</div>
                        <div class="muted small">{_esc(r.segment)} · {_esc(r.provider or r.eval_mode)}</div>
                      </td>
                      <td class="mono">{_esc(target_str)}</td>
                      <td class="mono"><strong>{_esc(obs_str)}</strong></td>
                      <td class="mono">{_esc(buf_str)}</td>
                      <td class="mono muted">{_esc(as_of_str)}</td>
                      <td class="text-right">{_badge_html(r.signal_level)}</td>
                    </tr>
                    """
                )
            quant_html = f"""
            <div class="sub-block">
              <h4>정량 지표 스냅샷 (NUMERIC / AGENT)</h4>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>투자 가설</th>
                      <th>기준선</th>
                      <th>현재 관측치</th>
                      <th>여유폭</th>
                      <th>기준일</th>
                      <th class="text-right">상태</th>
                    </tr>
                  </thead>
                  <tbody>{''.join(q_rows)}</tbody>
                </table>
              </div>
            </div>
            """

        # Event list block
        event_html = ""
        if sec.event_records:
            e_rows: list[str] = []
            for r in sec.event_records:
                note = r.summary or ("당일 관련 특이 기사·공시 없음" if r.signal_level == "OK" else r.reason)
                links = _extract_links(r)
                link_markup = ""
                if links:
                    l_items = [
                        f'<a class="ext-link" href="{_esc(lk.url)}" target="_blank" rel="noopener">{_esc(lk.title)} ↗</a>'
                        if lk.url
                        else f"<span>{_esc(lk.title)}</span>"
                        for lk in links
                    ]
                    link_markup = '<div class="small mt-1">' + " · ".join(l_items) + "</div>"
                e_rows.append(
                    f"""
                    <div class="event-row">
                      <div>
                        <div class="row-title">{_esc(r.hypothesis_name)} {_impact_pill_html(r.impact_direction)}</div>
                        <div class="muted small">{_esc(note)}</div>
                        {link_markup}
                      </div>
                      {_badge_html(r.signal_level)}
                    </div>
                    """
                )
            event_html = f"""
            <div class="sub-block">
              <h4>이벤트·뉴스·공시 체크 (EVENT)</h4>
              <div class="event-list">{''.join(e_rows)}</div>
            </div>
            """

        # Footnote for NO_SOURCE / NEEDS_THRESHOLD
        footnote_parts: list[str] = []
        if sec.no_source_names:
            joined = ", ".join(sec.no_source_names[:5])
            if len(sec.no_source_names) > 5:
                joined += f" 외 {len(sec.no_source_names) - 5}건"
            footnote_parts.append(f"미연결(NO_SOURCE) {len(sec.no_source_names)}건 제외: {joined}")
        if sec.needs_threshold_names:
            footnote_parts.append(f"임계치 미확정(NEEDS_THRESHOLD) {len(sec.needs_threshold_names)}건")
        footnote_left = " · ".join(footnote_parts) if footnote_parts else "전체 가설 자동 모니터링 연결 완료"

        commentary_html = (
            f'<div class="commentary"><strong>종목 해석:</strong> {_esc(sec.commentary)}</div>'
            if sec.commentary
            else ""
        )

        active_cards_html.append(
            f"""
            <div class="ticker-card print-avoid">
              <div class="ticker-card-head">
                <div class="feed-meta">
                  <h3>{_esc(sec.company)}</h3>
                  <span class="mono muted">{_esc(sec.ticker)}</span>
                  {''.join(header_badges)}
                </div>
                <span class="muted small">활성 {sec.active_rule_count}건 · 미연결 {len(sec.no_source_names)}건</span>
              </div>
              <div class="ticker-card-body">
                {commentary_html}
                {rc_html}
                {quant_html}
                {event_html}
                <div class="card-foot">
                  <span>※ {_esc(footnote_left)}</span>
                  <span class="mono">{_esc(sec.spec_path)}</span>
                </div>
              </div>
            </div>
            """
        )

    # Layer 2 unchanged tickers (1-line compressed accordions)
    unchanged_html = ""
    if report.unchanged_tickers:
        acc_items: list[str] = []
        for sec in report.unchanged_tickers:
            detail_lines: list[str] = []
            for r in sec.quant_records:
                metric = _format_metric_summary(r)
                detail_lines.append(f"<li><strong>{_esc(r.hypothesis_name)}</strong>: {_esc(metric or '정상')}</li>")
            for r in sec.event_records:
                detail_lines.append(f"<li><strong>{_esc(r.hypothesis_name)}</strong>: 당일 특이 이벤트 없음</li>")
            no_src_note = (
                f'<div class="muted small mt-1">※ 미연결(NO_SOURCE) {len(sec.no_source_names)}건 제외</div>'
                if sec.no_source_names
                else ""
            )
            acc_items.append(
                f"""
                <details class="accordion print-avoid">
                  <summary>
                    <div class="feed-meta">
                      {_badge_html("OK")}
                      <strong>{_esc(sec.company)}</strong>
                      <span class="mono muted">{_esc(sec.ticker)}</span>
                      <span class="muted small">— 활성 가설 {sec.ok_count}/{sec.active_rule_count} 정상 유지 · 특이 업데이트 없음</span>
                    </div>
                    <span class="muted small no-print">▾</span>
                  </summary>
                  <div class="accordion-body">
                    <ul class="compact-list">{''.join(detail_lines) or '<li>모니터링 대상 가설 없음</li>'}</ul>
                    {no_src_note}
                  </div>
                </details>
                """
            )
        unchanged_html = f"""
        <div class="unchanged-block">
          <div class="sub-label-title">특이사항 없는 종목 ({len(report.unchanged_tickers)}종목 · 클릭하여 상세 확인)</div>
          {''.join(acc_items)}
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Daily Thesis Briefing — {_esc(report.as_of_date)}</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --card: #ffffff;
      --border: #e2e8f0;
      --fg: #0f172a;
      --muted: #64748b;
      --secondary: #f1f5f9;
      --primary: #2563eb;
      --err: #dc2626;
      --warn: #d97706;
      --ok: #16a34a;
      --rule: #ea580c;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px 16px 48px;
      background: var(--bg);
      color: var(--fg);
      font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Pretendard", "Noto Sans KR", sans-serif;
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }}
    .container {{ max-width: 920px; margin: 0 auto; }}
    .header {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end;
      gap: 12px; padding-bottom: 16px; border-bottom: 2px solid var(--border); margin-bottom: 20px;
    }}
    .eyebrow {{ font-size: 12px; font-weight: 600; color: var(--muted); letter-spacing: 0.04em; text-transform: uppercase; }}
    h1 {{ margin: 4px 0 0; font-size: 22px; font-weight: 700; }}
    h2 {{ margin: 0; font-size: 16px; font-weight: 700; }}
    h3 {{ margin: 0; font-size: 16px; font-weight: 700; }}
    h4 {{ margin: 0 0 8px; font-size: 12px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }}
    .muted {{ color: var(--muted); }}
    .small {{ font-size: 12px; }}
    .mt-1 {{ margin-top: 4px; }}
    .text-right {{ text-align: right; }}
    .print-btn {{
      padding: 6px 12px; border-radius: 6px; border: 1px solid var(--border);
      background: var(--card); color: var(--fg); font-size: 12px; font-weight: 600; cursor: pointer;
    }}
    .print-btn:hover {{ background: var(--secondary); }}
    .summary-box {{
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      padding: 18px 20px; margin-bottom: 24px;
    }}
    .summary-top {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }}
    .summary-text {{ margin: 0; font-size: 15px; font-weight: 500; line-height: 1.65; }}
    .layer-tag {{
      display: inline-block; font-size: 11px; font-weight: 700; padding: 2px 7px;
      border-radius: 5px; background: var(--secondary); color: var(--fg);
    }}
    .badge {{
      display: inline-flex; align-items: center; gap: 3px; font-size: 12px; font-weight: 600;
      padding: 2px 9px; border-radius: 999px; white-space: nowrap;
    }}
    .badge-triggered {{ background: #fef2f2; color: var(--err); border: 1px solid #fecaca; }}
    .badge-rule {{ background: #fff7ed; color: var(--rule); border: 1px solid #fed7aa; }}
    .badge-watch {{ background: #fffbeb; color: var(--warn); border: 1px solid #fde68a; }}
    .badge-ok {{ background: #f0fdf4; color: var(--ok); border: 1px solid #bbf7d0; }}
    .badge-check {{ background: #f1f5f9; color: #475569; border: 1px solid #cbd5e1; }}
    .pill {{ font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 4px; }}
    .pill-pos {{ background: #dcfce7; color: #15803d; }}
    .pill-neg {{ background: #fee2e2; color: #b91c1c; }}
    .section {{ margin-bottom: 28px; }}
    .section-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }}
    .section-title-group {{ display: flex; align-items: center; gap: 8px; }}
    .filter-bar {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .filter-btn {{
      font-size: 12px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--card); color: var(--fg); cursor: pointer; font-weight: 500;
    }}
    .filter-btn.active {{ background: var(--primary); color: #ffffff; border-color: var(--primary); }}
    .feed-list {{ display: flex; flex-direction: column; gap: 10px; }}
    .feed-card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
    }}
    .feed-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; }}
    .feed-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }}
    .metric-tag {{ font-size: 12px; font-weight: 600; font-family: ui-monospace, monospace; color: var(--fg); }}
    .feed-title {{ font-size: 14px; font-weight: 700; margin-bottom: 4px; }}
    .feed-desc {{ margin: 0; font-size: 13px; color: #334155; }}
    .feed-links {{ margin-top: 6px; font-size: 12px; }}
    .ext-link {{ color: var(--primary); text-decoration: underline; }}
    .empty-box {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      padding: 18px; text-align: center; color: var(--muted); font-weight: 500;
    }}
    .ticker-card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      overflow: hidden; margin-bottom: 16px;
    }}
    .ticker-card-head {{
      padding: 14px 18px; border-bottom: 1px solid var(--border);
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px;
      background: #fcfdff;
    }}
    .ticker-card-body {{ padding: 16px 18px; display: flex; flex-direction: column; gap: 16px; }}
    .commentary {{
      font-size: 13px; background: var(--secondary); border-left: 3px solid var(--primary);
      padding: 10px 12px; border-radius: 0 6px 6px 0; color: #1e293b;
    }}
    .table-wrap {{ overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th {{ text-align: left; padding: 8px 8px; border-bottom: 1px solid var(--border); color: var(--muted); font-weight: 600; }}
    td {{ padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }}
    tr:last-child td {{ border-bottom: none; }}
    .row-title {{ font-weight: 600; color: var(--fg); }}
    .event-list {{ border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }}
    .event-row {{
      padding: 10px 12px; border-bottom: 1px solid var(--border);
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px;
    }}
    .event-row:last-child {{ border-bottom: none; }}
    .card-foot {{
      padding-top: 10px; border-top: 1px solid var(--border);
      display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px;
      font-size: 12px; color: var(--muted);
    }}
    .unchanged-block {{ display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }}
    .sub-label-title {{ font-size: 12px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }}
    .accordion {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow: hidden;
    }}
    .accordion summary {{
      padding: 12px 16px; display: flex; justify-content: space-between; align-items: center;
      cursor: pointer; list-style: none;
    }}
    .accordion summary::-webkit-details-marker {{ display: none; }}
    .accordion-body {{ padding: 10px 16px 14px; border-top: 1px solid var(--border); font-size: 12px; color: #334155; }}
    .compact-list {{ margin: 0; padding-left: 18px; }}
    .compact-list li {{ margin-bottom: 4px; }}
    .footer-meta {{ text-align: center; font-size: 11px; color: var(--muted); margin-top: 32px; }}
    @media print {{
      body {{ background: #ffffff; padding: 0; font-size: 12px; }}
      .no-print {{ display: none !important; }}
      .print-avoid {{ break-inside: avoid; page-break-inside: avoid; }}
      .summary-box, .feed-card, .ticker-card, .accordion {{ box-shadow: none; }}
      * {{ -webkit-print-color-adjust: exact !important; print-color-adjust: exact !important; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="header">
      <div>
        <div class="eyebrow">HR-AX Monitor · Daily Thesis Briefing</div>
        <h1>{_esc(report.as_of_date)} 투자 아이디어 데일리 브리핑</h1>
      </div>
      <div class="feed-meta no-print">
        <span class="muted small">생성: {_esc(report.generated_at[:19].replace('T', ' '))}</span>
        <button class="print-btn" onclick="window.print()">PDF 인쇄 / 저장</button>
      </div>
    </header>

    <section class="summary-box print-avoid">
      <div class="summary-top">
        <div class="section-title-group">
          <span class="layer-tag">Layer 0</span>
          <h2>오늘의 한 줄 결론</h2>
        </div>
        <div class="feed-meta">
          {_badge_html("TRIGGERED", f"{c.triggered}")}
          {_badge_html("RULE_CHANGE", f"{c.rule_change}")}
          {_badge_html("WATCH", f"{c.watch}")}
          {_badge_html("NEEDS_CHECK", f"{c.needs_check}") if c.needs_check else ""}
          {_badge_html("OK", f"{c.unchanged_tickers}종목")}
        </div>
      </div>
      <p class="summary-text">{_esc(report.executive_summary)}</p>
    </section>

    {feed_section_html}

    <section class="section">
      <div class="section-head">
        <div class="section-title-group">
          <span class="layer-tag">Layer 2</span>
          <h2>종목별 투자 아이디어 체크 카드</h2>
        </div>
      </div>
      {''.join(active_cards_html)}
      {unchanged_html}
    </section>

    <div class="footer-meta">
      HR-AX Monitor Stage 4 · Narrative Mode: {_esc(report.narrative_mode)} · Total Tickers: {c.total_tickers}
    </div>
  </div>

  <script>
    (function() {{
      var buttons = document.querySelectorAll('.filter-btn');
      var cards = document.querySelectorAll('.feed-card');
      buttons.forEach(function(btn) {{
        btn.addEventListener('click', function() {{
          var target = btn.getAttribute('data-filter');
          buttons.forEach(function(b) {{ b.classList.remove('active'); }});
          btn.classList.add('active');
          cards.forEach(function(card) {{
            var badge = card.getAttribute('data-badge');
            card.style.display = (target === 'ALL' || badge === target) ? '' : 'none';
          }});
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def render_daily_briefing_md(report: DailyBriefingReport) -> str:
    """Obsidian / 텍스트 아카이브용 Markdown 브리핑을 렌더링한다."""
    c = report.counts
    lines: list[str] = [
        "---",
        f"date: {report.as_of_date}",
        f"generated_at: {report.generated_at}",
        f"total_tickers: {c.total_tickers}",
        f"triggered: {c.triggered}",
        f"rule_change: {c.rule_change}",
        f"watch: {c.watch}",
        f"needs_check: {c.needs_check}",
        "---",
        "",
        f"# {report.as_of_date} 투자 아이디어 데일리 브리핑",
        "",
        "## 오늘의 한 줄 결론 (Layer 0)",
        f"- 🔴 이탈/확정: **{c.triggered}** | 🟠 룰 변경: **{c.rule_change}** | 🟡 관찰: **{c.watch}** | ⚪ 점검: **{c.needs_check}** | 🟢 정상 종목: **{c.unchanged_tickers}/{c.total_tickers}**",
        "",
        f"> {report.executive_summary}",
        "",
        f"## 오늘 주목해야 할 변화 ({len(report.feed_items)}건)",
    ]

    if not report.feed_items:
        lines.append("- 🟢 오늘 투자 아이디어에 변동을 줄 만한 업데이트가 없습니다.")
    else:
        for item in report.feed_items:
            emoji, label = _BADGE_LABELS.get(item.badge, ("⚪", item.badge))
            sub = f" · {item.sub_label}" if item.sub_label else ""
            metric = f" (`{item.metric_summary}`)" if item.metric_summary else ""
            lines.append(
                f"- {emoji} **[{label}{sub}] {item.company} (`{item.ticker}`)** — **{item.headline}**{metric}"
            )
            if item.detail_text:
                lines.append(f"  - {item.detail_text}")
            for lk in item.links:
                if lk.url:
                    lines.append(f"  - 참고: [{lk.title}]({lk.url})")

    lines.extend(["", "## 종목별 투자 아이디어 체크 카드 (Layer 2)"])

    for sec in report.active_tickers:
        lines.extend(
            [
                "",
                f"### {sec.company} (`{sec.ticker}`)",
            ]
        )
        if sec.commentary:
            lines.append(f"> **종목 해석**: {sec.commentary}")
            lines.append("")
        if sec.rule_changes:
            lines.append("#### 컨센서스 룰 변경")
            for rc in sec.rule_changes:
                lines.append(f"- 🟠 `{rc.change_type}` **{rc.hypothesis_name}**: {rc.summary}")
            lines.append("")
        if sec.quant_records:
            lines.append("#### 정량 지표 스냅샷")
            lines.append("| 가설 | 기준선 | 현재 관측치 | 여유폭 | 상태 |")
            lines.append("|---|---|---|---|---|")
            for r in sec.quant_records:
                unit = f" {r.unit}" if r.unit else ""
                target_str = (
                    "AGENT"
                    if r.eval_mode == "AGENT"
                    else (f"{r.operator} {r.target_value}{unit}" if r.target_value is not None else "-")
                )
                obs_str = f"{r.observed_value}{unit}" if r.observed_value is not None else "-"
                buf_str = (
                    f"{'+' if r.buffer_pct > 0 else ''}{r.buffer_pct:.1f}%"
                    if r.buffer_pct is not None
                    else "-"
                )
                emoji, label = _BADGE_LABELS.get(r.signal_level, ("⚪", r.signal_level))
                lines.append(f"| {r.hypothesis_name} | {target_str} | {obs_str} | {buf_str} | {emoji} {label} |")
            lines.append("")
        if sec.event_records:
            lines.append("#### 이벤트·뉴스·공시 체크")
            for r in sec.event_records:
                emoji, label = _BADGE_LABELS.get(r.signal_level, ("⚪", r.signal_level))
                note = r.summary or ("특이 이벤트 없음" if r.signal_level == "OK" else r.reason)
                lines.append(f"- {emoji} **{r.hypothesis_name}** ({label}): {note}")
            lines.append("")
        if sec.no_source_names:
            lines.append(
                f"_※ 데이터 소스 미연결(`NO_SOURCE`) {len(sec.no_source_names)}건 제외: {', '.join(sec.no_source_names)}_"
            )

    if report.unchanged_tickers:
        lines.extend(["", "### 특이사항 없는 종목"])
        for sec in report.unchanged_tickers:
            lines.append(
                f"- 🟢 **{sec.company} (`{sec.ticker}`)** — 활성 가설 {sec.ok_count}/{sec.active_rule_count} 정상 유지 · 특이 업데이트 없음"
            )

    return "\n".join(lines) + "\n"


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
