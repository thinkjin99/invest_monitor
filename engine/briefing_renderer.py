"""Stage 4 데일리 브리핑 렌더러 (`engine/briefing_renderer.py`).

DailyBriefingReport(SSoT)를 오프라인 열람·PDF 인쇄 가능한 자급형 HTML과
Obsidian/Notion 호환 Markdown 문서로 결정론적 렌더링한다.
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING, Any

from engine.schemas import ImpactDirection, RuleEvaluationRecord

if TYPE_CHECKING:
    from engine.daily_briefing import BriefingLink, DailyBriefingReport

_BADGE_LABELS: dict[str, tuple[str, str]] = {
    "TRIGGERED": ("🔴", "리스크 이탈"),
    "TRIGGERED_POSITIVE": ("🔵", "호재 확정"),
    "RULE_CHANGE": ("🟠", "룰 변경"),
    "WATCH": ("🟡", "관찰"),
    "UPDATED": ("🟢", "정기 갱신"),
    "NEEDS_CHECK": ("⚪", "점검 필요"),
    "DEADLINE_EXPIRED": ("⚪", "기한 만료"),
    "OK": ("🟢", "정상"),
}

_CYCLE_LABELS: dict[str, str] = {
    "daily": "일간",
    "weekly": "주간",
    "monthly": "월간",
    "quarterly": "분기",
    "event": "이벤트",
}


def format_metric_summary(rec: RuleEvaluationRecord) -> str:
    if rec.eval_mode == "NUMERIC" and rec.observed_value is not None and rec.target_value is not None:
        unit = f" {rec.unit}" if rec.unit else ""
        delta_part = (
            f" ({rec.delta_text})"
            if rec.delta_text and rec.delta_text != "보합"
            else ""
        )
        as_of = f" · {rec.data_as_of}" if rec.data_as_of else ""
        if rec.target_type == "TARGET":
            prog = f"진척률 {rec.progress_pct:.1f}%" if rec.progress_pct is not None else ""
            dl = f"~{rec.deadline[:7]}" if rec.deadline else ""
            meta = " · ".join(p for p in (prog, dl) if p)
            meta_str = f" ({meta})" if meta else ""
            return f"현재 {rec.observed_value}{unit}{delta_part} / 목표 {rec.target_value}{unit}{meta_str}{as_of}"
        buf = ""
        if rec.buffer_pct is not None:
            sign = "+" if rec.buffer_pct > 0 else ""
            buf = f" ({sign}{rec.buffer_pct:.1f}%)"
        return f"현재 {rec.observed_value}{unit}{delta_part} vs 기준 {rec.operator} {rec.target_value}{unit}{buf}{as_of}"
    if rec.eval_mode == "AGENT" and rec.observed_value is not None:
        as_of = f" ({rec.data_as_of})" if rec.data_as_of else ""
        return f"관측: {rec.observed_value}{as_of}"
    if rec.data_as_of:
        return f"기준일 {rec.data_as_of}"
    return ""


def extract_record_links(rec: RuleEvaluationRecord) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for item in rec.matched_items[:3]:
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        links.append(
            {
                "title": title,
                "url": str(item.get("url") or item.get("link") or "").strip(),
                "published_at": str(item.get("published_at") or item.get("rcept_dt") or "").strip(),
                "source": str(item.get("source") or "").strip(),
            }
        )
    return links


def _resolve_badge_key(level: str, impact_direction: ImpactDirection | None = None) -> str:
    if level == "TRIGGERED" and impact_direction == "POSITIVE":
        return "TRIGGERED_POSITIVE"
    return level


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _badge_html(
    level: str,
    sub_label: str = "",
    *,
    impact_direction: ImpactDirection | None = None,
) -> str:
    key = _resolve_badge_key(level, impact_direction)
    emoji, base_label = _BADGE_LABELS.get(key, ("⚪", level))
    label = f"{base_label} · {sub_label}" if sub_label else base_label
    css_cls = {
        "TRIGGERED": "badge-triggered",
        "TRIGGERED_POSITIVE": "badge-positive",
        "RULE_CHANGE": "badge-rule",
        "WATCH": "badge-watch",
        "UPDATED": "badge-updated",
        "OK": "badge-ok",
        "NEEDS_CHECK": "badge-check",
        "DEADLINE_EXPIRED": "badge-check",
    }.get(key, "badge-check")
    return f'<span class="badge {css_cls}">{emoji} {_esc(label)}</span>'


def _impact_pill_html(direction: ImpactDirection | None) -> str:
    if direction == "POSITIVE":
        return '<span class="pill pill-pos">호재 방향</span>'
    if direction == "NEGATIVE":
        return '<span class="pill pill-neg">악재 방향</span>'
    return ""


def _render_links_html(links: list[BriefingLink]) -> str:
    if not links:
        return ""
    link_parts: list[str] = []
    for lk in links:
        pub = f" ({lk.published_at[:16]})" if lk.published_at else ""
        if lk.url:
            link_parts.append(
                f'<a class="ext-link" href="{_esc(lk.url)}" target="_blank" rel="noopener">{_esc(lk.title)}{_esc(pub)} ↗</a>'
            )
        else:
            link_parts.append(f'<span class="muted">{_esc(lk.title)}{_esc(pub)}</span>')
    return '<div class="feed-links">' + " · ".join(link_parts) + "</div>"


def render_daily_briefing_html(report: DailyBriefingReport) -> str:
    """외부 CDN 없이 오프라인 열람 및 PDF 인쇄(@media print)가 가능한 자급형 HTML을 렌더링한다."""
    c = report.counts
    neg_cnt = c.triggered_negative
    pos_cnt = c.triggered_positive
    if neg_cnt == 0 and pos_cnt == 0 and c.triggered > 0:
        neg_cnt = c.triggered

    # Layer 1 feed items HTML
    feed_cards: list[str] = []
    for item in report.feed_items:
        links_html = _render_links_html(item.links)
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
                  {_badge_html(item.badge, item.sub_label, impact_direction=item.impact_direction)}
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
              <button class="filter-btn" data-filter="TRIGGERED">🔴/🔵 이탈·확정 ({c.triggered})</button>
              <button class="filter-btn" data-filter="RULE_CHANGE">🟠 룰 변경 ({c.rule_change})</button>
              <button class="filter-btn" data-filter="WATCH">🟡 관찰 ({c.watch})</button>
              {f'<button class="filter-btn" data-filter="UPDATED">🟢 정기 갱신 ({c.updated})</button>' if c.updated else ''}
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
        sec_neg = sum(
            1
            for r in (sec.quant_records + sec.event_records)
            if r.signal_level == "TRIGGERED" and r.impact_direction != "POSITIVE"
        )
        sec_pos = sum(
            1
            for r in (sec.quant_records + sec.event_records)
            if r.signal_level == "TRIGGERED" and r.impact_direction == "POSITIVE"
        )
        header_badges: list[str] = []
        if sec_neg:
            header_badges.append(_badge_html("TRIGGERED", f"{sec_neg}"))
        if sec_pos:
            header_badges.append(_badge_html("TRIGGERED", f"{sec_pos}", impact_direction="POSITIVE"))
        if not sec_neg and not sec_pos and sec.triggered_count:
            header_badges.append(_badge_html("TRIGGERED", f"{sec.triggered_count}"))
        if sec.rule_change_count:
            header_badges.append(_badge_html("RULE_CHANGE", f"{sec.rule_change_count}"))
        if sec.watch_count:
            header_badges.append(_badge_html("WATCH", f"{sec.watch_count}"))
        if sec.updated_count:
            header_badges.append(_badge_html("UPDATED", f"{sec.updated_count}"))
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

        # Quant tables split: Daily (always visible) + Periodic (collapsed accordion unless fresh update)
        daily_recs = sec.daily_records or [
            r for r in sec.quant_records if r.cadence != "periodic"
        ]
        periodic_recs = sec.periodic_records or [
            r for r in sec.quant_records if r.cadence == "periodic"
        ]

        def _render_quant_rows(records: list[RuleEvaluationRecord], *, is_periodic: bool) -> str:
            rows: list[str] = []
            for r in records:
                unit = f" {r.unit}" if r.unit else ""
                if r.eval_mode == "AGENT":
                    target_str = "복합 절차 (AGENT)"
                    obs_str = str(r.observed_value) if r.observed_value is not None else "-"
                elif r.target_type == "TARGET":
                    dl_tag = f" (~{r.deadline[:7]})" if r.deadline else ""
                    target_str = f"목표 {r.target_value}{unit}{dl_tag}" if r.target_value is not None else "-"
                    obs_str = f"{r.observed_value}{unit}" if r.observed_value is not None else "-"
                else:
                    target_str = f"{r.operator} {r.target_value}{unit}" if r.target_value is not None else "-"
                    obs_str = f"{r.observed_value}{unit}" if r.observed_value is not None else "-"

                delta_str = r.delta_text or "-"
                if r.target_type == "TARGET":
                    buf_str = f"진척 {r.progress_pct:.1f}%" if r.progress_pct is not None else "-"
                elif r.buffer_pct is not None:
                    sign = "+" if r.buffer_pct > 0 else ""
                    buf_str = f"{sign}{r.buffer_pct:.1f}%"
                else:
                    buf_str = "-"

                as_of_str = r.data_as_of or "-"
                if is_periodic and r.next_refresh_at:
                    as_of_str = f"{as_of_str} (다음 {r.next_refresh_at})"

                cycle_label = _CYCLE_LABELS.get(r.refresh_cycle, r.refresh_cycle or ("정기" if is_periodic else "일간"))
                origin_tag = (
                    f"{cycle_label} · 캐시"
                    if r.data_origin == "observation_cache"
                    else f"{cycle_label} · {r.provider or r.eval_mode}"
                )
                note_text = ""
                if r.eval_mode == "AGENT" and r.summary:
                    note_text = r.summary
                elif r.target_type == "TARGET" and r.summary:
                    note_text = r.summary
                note_html = f'<div class="muted small mt-1">{_esc(note_text)}</div>' if note_text else ""

                badge_level = r.signal_level
                badge_sub = ""
                if is_periodic and r.is_fresh_update and r.signal_level == "OK" and report.previous_briefing_date:
                    badge_level = "UPDATED"
                elif is_periodic and not r.is_fresh_update:
                    badge_sub = "미갱신"

                rows.append(
                    f"""
                    <tr>
                      <td>
                        <div class="row-title">{_esc(r.hypothesis_name)}</div>
                        <div class="muted small">{_esc(r.segment)} · {_esc(origin_tag)}</div>
                        {note_html}
                      </td>
                      <td class="mono">{_esc(target_str)}</td>
                      <td class="mono"><strong>{_esc(obs_str)}</strong></td>
                      <td class="mono muted">{_esc(delta_str)}</td>
                      <td class="mono">{_esc(buf_str)}</td>
                      <td class="mono muted">{_esc(as_of_str)}</td>
                      <td class="text-right">{_badge_html(badge_level, badge_sub, impact_direction=r.impact_direction)}</td>
                    </tr>
                    """
                )
            return "".join(rows)

        quant_html = ""
        if daily_recs:
            quant_html += f"""
            <div class="sub-block">
              <h4>일간 추적 지표 (Daily)</h4>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>투자 가설</th>
                      <th>기준선</th>
                      <th>현재 관측치</th>
                      <th>전일비</th>
                      <th>여유폭</th>
                      <th>기준일</th>
                      <th class="text-right">상태</th>
                    </tr>
                  </thead>
                  <tbody>{_render_quant_rows(daily_recs, is_periodic=False)}</tbody>
                </table>
              </div>
            </div>
            """

        if periodic_recs:
            open_attr = " open" if sec.has_periodic_updates else ""
            periodic_status = (
                "신규 갱신 있음"
                if sec.has_periodic_updates
                else "금일 신규 갱신 없음 · 클릭하여 현황 확인"
            )
            quant_html += f"""
            <details class="periodic-accordion"{open_attr}>
              <summary>
                <span class="periodic-title">정기 점검 지표 (Periodic · {len(periodic_recs)}건)</span>
                <span class="muted small">{_esc(periodic_status)} ▾</span>
              </summary>
              <div class="periodic-body">
                <div class="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>투자 가설</th>
                        <th>기준 / 목표</th>
                        <th>최신 관측치</th>
                        <th>직전 대비</th>
                        <th>여유폭 / 진척률</th>
                        <th>기준일 (예정)</th>
                        <th class="text-right">상태</th>
                      </tr>
                    </thead>
                    <tbody>{_render_quant_rows(periodic_recs, is_periodic=True)}</tbody>
                  </table>
                </div>
              </div>
            </details>
            """

        # Event list block
        event_html = ""
        if sec.event_records:
            e_rows: list[str] = []
            for r in sec.event_records:
                note = r.summary or ("당일 관련 특이 기사·공시 없음" if r.signal_level == "OK" else r.reason)
                raw_links = extract_record_links(r)
                link_markup = ""
                if raw_links:
                    l_items = [
                        f'<a class="ext-link" href="{_esc(lk["url"])}" target="_blank" rel="noopener">{_esc(lk["title"])} ↗</a>'
                        if lk["url"]
                        else f'<span>{_esc(lk["title"])}</span>'
                        for lk in raw_links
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
                      {_badge_html(r.signal_level, impact_direction=r.impact_direction)}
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
                metric = format_metric_summary(r)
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

    pos_badge_html = (
        _badge_html("TRIGGERED", f"{pos_cnt}", impact_direction="POSITIVE") if pos_cnt else ""
    )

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
    .badge-positive {{ background: #eff6ff; color: var(--primary); border: 1px solid #bfdbfe; }}
    .badge-rule {{ background: #fff7ed; color: var(--rule); border: 1px solid #fed7aa; }}
    .badge-watch {{ background: #fffbeb; color: var(--warn); border: 1px solid #fde68a; }}
    .badge-updated {{ background: #ecfdf5; color: #059669; border: 1px solid #a7f3d0; }}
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
    th {{ text-align: left; padding: 8px 8px; border-bottom: 1px solid var(--border); color: var(--muted); font-weight: 600; white-space: nowrap; }}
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
    .periodic-accordion {{
      border: 1px dashed var(--border); border-radius: 8px; background: #fbfdff; overflow: hidden;
    }}
    .periodic-accordion summary {{
      padding: 9px 12px; display: flex; justify-content: space-between; align-items: center;
      cursor: pointer; list-style: none;
    }}
    .periodic-accordion summary::-webkit-details-marker {{ display: none; }}
    .periodic-title {{ font-size: 12px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }}
    .periodic-body {{ padding: 6px 12px 10px; border-top: 1px solid var(--border); background: var(--card); }}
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
          {_badge_html("TRIGGERED", f"{neg_cnt}")}
          {pos_badge_html}
          {_badge_html("RULE_CHANGE", f"{c.rule_change}")}
          {_badge_html("WATCH", f"{c.watch}")}
          {_badge_html("UPDATED", f"{c.updated}") if c.updated else ""}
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
    neg_cnt = c.triggered_negative
    pos_cnt = c.triggered_positive
    if neg_cnt == 0 and pos_cnt == 0 and c.triggered > 0:
        neg_cnt = c.triggered

    pos_part = f" | 🔵 호재 확정: **{pos_cnt}**" if pos_cnt else ""
    upd_part = f" | 🟢 정기 갱신: **{c.updated}**" if c.updated else ""
    lines: list[str] = [
        "---",
        f"date: {report.as_of_date}",
        f"generated_at: {report.generated_at}",
        *(
            [f"previous_briefing_date: {report.previous_briefing_date}"]
            if report.previous_briefing_date
            else []
        ),
        f"total_tickers: {c.total_tickers}",
        f"triggered: {c.triggered}",
        f"triggered_negative: {neg_cnt}",
        f"triggered_positive: {pos_cnt}",
        f"rule_change: {c.rule_change}",
        f"watch: {c.watch}",
        f"updated: {c.updated}",
        f"needs_check: {c.needs_check}",
        "---",
        "",
        f"# {report.as_of_date} 투자 아이디어 데일리 브리핑",
        "",
        "## 오늘의 한 줄 결론 (Layer 0)",
        (
            f"- 🔴 리스크 이탈: **{neg_cnt}**{pos_part} | 🟠 룰 변경: **{c.rule_change}** | "
            f"🟡 관찰: **{c.watch}**{upd_part} | ⚪ 점검: **{c.needs_check}** | "
            f"🟢 정상 종목: **{c.unchanged_tickers}/{c.total_tickers}**"
        ),
        "",
        f"> {report.executive_summary}",
        "",
        f"## 오늘 주목해야 할 변화 ({len(report.feed_items)}건)",
    ]

    if not report.feed_items:
        lines.append("- 🟢 오늘 투자 아이디어에 변동을 줄 만한 업데이트가 없습니다.")
    else:
        for item in report.feed_items:
            key = _resolve_badge_key(item.badge, item.impact_direction)
            emoji, label = _BADGE_LABELS.get(key, ("⚪", item.badge))
            sub = f" · {item.sub_label}" if item.sub_label else ""
            metric = f" (`{item.metric_summary}`)" if item.metric_summary else ""
            lines.append(
                f"- {emoji} **[{label}{sub}] {item.company} (`{item.ticker}`)** — **{item.headline}**{metric}"
            )
            if item.detail_text:
                lines.append(f"  - {item.detail_text}")
            for lk in item.links:
                pub = f" ({lk.published_at[:16]})" if lk.published_at else ""
                if lk.url:
                    lines.append(f"  - 참고: [{lk.title}{pub}]({lk.url})")

    lines.extend(["", "## 종목별 투자 아이디어 체크 카드 (Layer 2)"])

    for sec in report.active_tickers:
        lines.extend(["", f"### {sec.company} (`{sec.ticker}`)"])
        if sec.commentary:
            lines.append(f"> **종목 해석**: {sec.commentary}")
            lines.append("")
        if sec.rule_changes:
            lines.append("#### 컨센서스 룰 변경")
            for rc in sec.rule_changes:
                lines.append(f"- 🟠 `{rc.change_type}` **{rc.hypothesis_name}**: {rc.summary}")
            lines.append("")
        daily_recs = sec.daily_records or [
            r for r in sec.quant_records if r.cadence != "periodic"
        ]
        periodic_recs = sec.periodic_records or [
            r for r in sec.quant_records if r.cadence == "periodic"
        ]

        def _append_md_quant_table(
            heading: str,
            records: list[RuleEvaluationRecord],
            *,
            is_periodic: bool,
        ) -> None:
            if not records:
                return
            lines.append(heading)
            target_col = "기준 / 목표" if is_periodic else "기준선"
            delta_col = "직전 대비" if is_periodic else "전일비"
            buf_col = "여유폭 / 진척률" if is_periodic else "여유폭"
            lines.append(f"| 가설 | {target_col} | 현재 관측치 | {delta_col} | {buf_col} | 기준일 | 상태 |")
            lines.append("|---|---|---|---|---|---|---|")
            for r in records:
                unit = f" {r.unit}" if r.unit else ""
                if r.eval_mode == "AGENT":
                    target_str = "AGENT"
                elif r.target_type == "TARGET":
                    dl_tag = f" (~{r.deadline[:7]})" if r.deadline else ""
                    target_str = f"목표 {r.target_value}{unit}{dl_tag}" if r.target_value is not None else "-"
                else:
                    target_str = f"{r.operator} {r.target_value}{unit}" if r.target_value is not None else "-"
                obs_str = (
                    str(r.observed_value)
                    if r.eval_mode == "AGENT" and r.observed_value is not None
                    else (f"{r.observed_value}{unit}" if r.observed_value is not None else "-")
                )
                delta_str = r.delta_text or "-"
                if r.target_type == "TARGET":
                    buf_str = f"진척 {r.progress_pct:.1f}%" if r.progress_pct is not None else "-"
                elif r.buffer_pct is not None:
                    buf_str = f"{'+' if r.buffer_pct > 0 else ''}{r.buffer_pct:.1f}%"
                else:
                    buf_str = "-"
                as_of_str = r.data_as_of or "-"
                if is_periodic and r.refresh_cycle:
                    cyc = _CYCLE_LABELS.get(r.refresh_cycle, r.refresh_cycle)
                    as_of_str = f"{as_of_str} ({cyc})"
                badge_level = (
                    "UPDATED"
                    if (is_periodic and r.is_fresh_update and r.signal_level == "OK" and report.previous_briefing_date)
                    else r.signal_level
                )
                key = _resolve_badge_key(badge_level, r.impact_direction)
                emoji, label = _BADGE_LABELS.get(key, ("⚪", badge_level))
                if is_periodic and not r.is_fresh_update:
                    label = f"{label} · 미갱신"
                lines.append(
                    f"| {r.hypothesis_name} | {target_str} | {obs_str} | {delta_str} | {buf_str} | {as_of_str} | {emoji} {label} |"
                )
            extra_notes = [
                f"  - _{r.hypothesis_name} 판정 근거_: {r.summary}"
                for r in records
                if (r.eval_mode == "AGENT" or r.target_type == "TARGET") and r.summary
            ]
            if extra_notes:
                lines.extend(extra_notes)
            lines.append("")

        _append_md_quant_table("#### 일간 추적 지표 (Daily)", daily_recs, is_periodic=False)
        periodic_heading = (
            "#### 정기 점검 지표 (Periodic · 신규 갱신 있음)"
            if sec.has_periodic_updates
            else "#### 정기 점검 지표 (Periodic · 금일 변동 없음)"
        )
        _append_md_quant_table(periodic_heading, periodic_recs, is_periodic=True)
        if sec.event_records:
            lines.append("#### 이벤트·뉴스·공시 체크")
            for r in sec.event_records:
                key = _resolve_badge_key(r.signal_level, r.impact_direction)
                emoji, label = _BADGE_LABELS.get(key, ("⚪", r.signal_level))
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
