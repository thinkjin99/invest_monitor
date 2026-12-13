from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import streamlit as st
import streamlit.components.v1 as components

from engine.catalog import LIVE_SOURCE_CATALOG
from engine.daily_briefing import DEFAULT_DAILY_REPORTS_DIR
from engine.gap_tracker import DEFAULT_DB_GAPS_PATH, load_db_gaps
from engine.monitor_and_compare import MonitorRunResult, monitor_and_compare
from engine.observation_store import (
    DEFAULT_OBSERVATIONS_DIR,
    MetricObservation,
    compute_next_refresh_at,
    record_observation,
)
from engine.research_loader import DEFAULT_RESEARCH_DIR
from engine.rule_update import SynthesisSettings, run_rule_update
from engine.run_daily import DEFAULT_RUNS_LOG_PATH, load_daily_runs, run_daily
from engine.schemas import AssumptionRule, RuleEvaluationRecord
from engine.spec_markdown import (
    DEFAULT_SPECS_DIR,
    SpecMarkdownParseError,
    broker_spec_file_path,
    final_spec_file_path,
    list_broker_specs,
    load_final_spec_markdown,
    load_spec_state,
)
from engine.spec_sync import (
    discover_registered_tickers,
    preview_markdown_diff,
    save_and_compile_final_markdown,
    update_rule_and_sync_spec,
)
from engine.storage import (
    DEFAULT_ALERTS_HISTORY_PATH,
    DEFAULT_RULES_DIR,
    load_alert_history,
    load_rules,
)
from engine.synthesize_rules import RuleDiffItem, format_rule_change_detail

st.set_page_config(
    page_title="HR-AX 투자 아이디어 데일리 브리핑 & 모니터링",
    layout="wide",
)

st.title("HR-AX 투자 아이디어 모니터링 시스템")
st.caption(
    "2계층 컨센서스 Spec MD(brokers/*.md → final.md) · 결정론적 JSON 컴파일 · "
    "2-Track 하이브리드 모니터링 · Stage 4 데일리 브리핑 리포트"
)

RESEARCH_DIR = DEFAULT_RESEARCH_DIR
SPECS_DIR = DEFAULT_SPECS_DIR
RULES_DIR = DEFAULT_RULES_DIR
HISTORY_PATH = DEFAULT_ALERTS_HISTORY_PATH
GAPS_PATH = DEFAULT_DB_GAPS_PATH
RUNS_LOG_PATH = DEFAULT_RUNS_LOG_PATH
REPORTS_DIR = DEFAULT_DAILY_REPORTS_DIR
OBSERVATIONS_DIR = DEFAULT_OBSERVATIONS_DIR

RULE_CHANGE_STATES = frozenset({"RULE_ADDED", "RULE_MODIFIED", "RULE_REMOVED"})
DATA_TRIGGER_STATES = frozenset({"TRIGGERED", "DEADLINE_EXPIRED", "NEEDS_CHECK"})


def _alert_category(payload: dict[str, Any]) -> str:
    details = payload.get("details") or {}
    if details.get("alert_category") in {"RULE_CHANGE", "DATA_TRIGGER"}:
        return str(details["alert_category"])
    state = str(payload.get("alert_state", ""))
    if state in RULE_CHANGE_STATES:
        return "RULE_CHANGE"
    return "DATA_TRIGGER"


def _render_diff_items(
    diff_items: list[RuleDiffItem],
    removal_reasons: dict[str, str] | None = None,
) -> None:
    if not diff_items:
        st.success("직전 실행 JSON(`rules/{ticker}.json`) 대비 구조적 변경 사항이 없습니다.")
        return

    reasons = removal_reasons or {}
    added = sum(1 for d in diff_items if d.change_type == "RULE_ADDED")
    modified = sum(1 for d in diff_items if d.change_type == "RULE_MODIFIED")
    removed = sum(1 for d in diff_items if d.change_type == "RULE_REMOVED")

    c1, c2, c3 = st.columns(3)
    c1.metric("RULE_ADDED (신규 편입)", added)
    c2.metric("RULE_MODIFIED (핵심 변경)", modified)
    c3.metric("RULE_REMOVED (제외/만료)", removed)

    for item in diff_items:
        r = item.rule
        if item.change_type == "RULE_ADDED":
            st.info(
                f"**[RULE_ADDED]** `{r.hypothesis_id}` · {r.name} "
                f"(`{r.status}` | `{r.polarity}/{r.severity}` | 동의 {r.consensus_count}/{r.active_broker_count})"
            )
        elif item.change_type == "RULE_MODIFIED":
            detail_text = format_rule_change_detail(item)
            st.warning(
                f"**[RULE_MODIFIED]** `{r.hypothesis_id}` · {r.name}\n\n"
                f"- 변경 항목: `{', '.join(item.changed_fields)}`\n"
                f"- 상세: {detail_text}"
            )
        else:
            reason = reasons.get(r.hypothesis_id, "")
            reason_suffix = f" — 사유: {reason}" if reason else ""
            st.error(
                f"**[RULE_REMOVED]** `{r.hypothesis_id}` · {r.name}{reason_suffix}"
            )


def _format_consensus_badge(rule: AssumptionRule) -> str:
    if rule.consensus_count is not None and rule.active_broker_count:
        ratio = (rule.consensus_count / rule.active_broker_count) * 100.0
        return f"{rule.consensus_count}/{rule.active_broker_count}개사 ({ratio:.1f}%)"
    if rule.source_brokers:
        return f"{len(rule.source_brokers)}개사"
    if rule.source_broker:
        return f"{rule.source_broker} ({rule.source_date or '-'})"
    return "-"


def _eval_badge(record: RuleEvaluationRecord | None) -> str:
    if record is None:
        return "미실행"
    mapping = {
        "OK": "OK (정상)",
        "TRIGGERED": "TRIGGERED (발동)",
        "NEEDS_CHECK": "NEEDS_CHECK (점검필요)",
        "DEADLINE_EXPIRED": "DEADLINE_EXPIRED (기한만료)",
        "SKIPPED": "SKIPPED (미감시)",
    }
    return mapping.get(record.eval_status, record.eval_status)


# ---------------------------------------------------------------------------
# Sidebar: 등록 종목 선택 & 실행 옵션
# ---------------------------------------------------------------------------
registered_tickers = discover_registered_tickers(
    research_dir=RESEARCH_DIR,
    specs_dir=SPECS_DIR,
    rules_dir=RULES_DIR,
)
ticker_map = {item.ticker: item for item in registered_tickers}

with st.sidebar:
    st.header("종목 및 실행 설정")
    if registered_tickers:
        options = [item.ticker for item in registered_tickers] + ["__CUSTOM__"]
        default_idx = 0
        if "selected_ticker" in st.session_state and st.session_state["selected_ticker"] in options:
            default_idx = options.index(st.session_state["selected_ticker"])

        def _fmt_option(opt: str) -> str:
            if opt == "__CUSTOM__":
                return "직접 입력..."
            return ticker_map[opt].label

        chosen = st.selectbox(
            "등록 종목 선택",
            options=options,
            index=default_idx,
            format_func=_fmt_option,
        )
        if chosen == "__CUSTOM__":
            ticker = st.text_input("종목 코드 직접 입력 (6자리)", value="047050").strip()
        else:
            ticker = chosen
    else:
        ticker = st.text_input("종목 코드 (Ticker)", value="047050").strip()

    st.session_state["selected_ticker"] = ticker
    selected_meta = ticker_map.get(ticker)
    if selected_meta:
        st.caption(
            f"증권사 스냅샷: {selected_meta.broker_count}개사 | "
            f"final.md: {'O' if selected_meta.has_final_spec else 'X'} | "
            f"rules.json: {'O' if selected_meta.has_rules_json else 'X'}"
        )

    st.divider()
    as_of_str = st.text_input("기준일 (as_of_date)", value=date.today().isoformat()).strip()
    prefer_llm = st.checkbox("LLM API 사용 (Gemini)", value=True)
    use_live_db = st.toggle("로컬 DB 우선 조회 (Stage 3)", value=True)
    enable_external_fallback = st.toggle("외부 Fallback 허용 (Yahoo/FRED/KPX/RSS)", value=True)
    demo_trigger = st.toggle("시연용 트리거 활성화 (demo_trigger)", value=False)
    news_lookback_days = st.number_input("뉴스 조회 기간 (일)", min_value=1, max_value=90, value=7, step=1)

    with st.expander("컨센서스 게이트 설정 (Stage 1B)", expanded=False):
        active_window_days = st.number_input("활성 증권사 기준 창 (일)", min_value=30, max_value=365, value=90, step=10)
        consensus_threshold = st.slider("진입 동의율 기준", min_value=0.20, max_value=0.80, value=0.35, step=0.05)
        retain_threshold = st.slider("유지 동의율 기준 (히스테리시스)", min_value=0.10, max_value=0.70, value=0.25, step=0.05)
        min_agreeing_brokers = st.number_input("최소 동의 증권사 수", min_value=1, max_value=10, value=3, step=1)


tab_briefing, tab_spec, tab_status, tab_alerts = st.tabs(
    [
        "0. 데일리 브리핑 리포트 (Stage 4)",
        "1. 2계층 Spec MD · 컨센서스 · 편집",
        "2. 최종 룰 실시간 상태판 & 보완",
        "3. 통합 알림 이력 & DB 백로그",
    ]
)

# ===========================================================================
# TAB 0: Stage 4 데일리 투자 아이디어 브리핑 뷰어 & 즉시 발행
# ===========================================================================
with tab_briefing:
    st.subheader("Stage 4 — 데일리 투자 아이디어 브리핑")
    b_c1, b_c2 = st.columns([2, 3])
    if b_c1.button("전체 종목 데일리 브리핑 즉시 생성 (모니터링 → 브리핑)", type="primary"):
        with st.spinner("전 종목 모니터링 및 데일리 브리핑 생성 중..."):
            try:
                run_res = run_daily(
                    as_of_date=as_of_str or date.today().isoformat(),
                    research_dir=RESEARCH_DIR,
                    specs_dir=SPECS_DIR,
                    rules_dir=RULES_DIR,
                    history_path=HISTORY_PATH,
                    gaps_path=GAPS_PATH,
                    runs_log_path=RUNS_LOG_PATH,
                    reports_dir=REPORTS_DIR,
                    skip_rule_update=True,
                    use_llm_briefing=prefer_llm,
                    use_live_db=use_live_db,
                    demo_trigger=demo_trigger,
                    enable_external_fallback=enable_external_fallback,
                    news_lookback_days=int(news_lookback_days),
                )
                if run_res.briefing_html_path:
                    st.success(f"브리핑 생성 완료: `{run_res.briefing_html_path}`")
                    st.rerun()
                else:
                    st.warning("생성된 브리핑 대상 종목이 없습니다.")
            except Exception as exc:
                st.error(f"데일리 브리핑 생성 실패: {exc}")

    html_files = sorted(REPORTS_DIR.glob("*.html"), reverse=True) if REPORTS_DIR.exists() else []
    if not html_files:
        st.info(
            "생성된 데일리 브리핑이 없습니다. 상단 버튼을 누르거나 "
            "`uv run python -m engine.run_daily --monitor-only`를 실행하세요."
        )
    else:
        selected_report = b_c2.selectbox(
            "열람할 브리핑 날짜 선택",
            options=html_files,
            format_func=lambda p: p.stem,
        )
        html_content = selected_report.read_text(encoding="utf-8")
        st.download_button(
            label="HTML 브리핑 다운로드",
            data=html_content,
            file_name=selected_report.name,
            mime="text/html",
        )
        components.html(html_content, height=920, scrolling=True)

# ===========================================================================
# TAB 1: 리서치 유입 -> brokers/*.md -> final.md 종합 & Diff -> 인라인 에디터 -> JSON 컴파일
# ===========================================================================
with tab_spec:
    company_label = selected_meta.company if selected_meta and selected_meta.company else ticker
    st.subheader(f"[{ticker}] {company_label} — 2계층 Spec MD 파이프라인")

    # 1) 신규 리서치 업로드 (research/{종목명}/{증권사명}/ 저장)
    with st.expander("신규 리서치 파일 업로드 (research/{종목명}/{증권사명}/)", expanded=False):
        up_c1, up_c2 = st.columns(2)
        upload_company = up_c1.text_input(
            "종목 폴더명",
            value=company_label or ticker,
            key="upload_company_dir",
        ).strip()
        upload_broker = up_c2.text_input(
            "증권사명 (폴더명)",
            value="삼성증권",
            key="upload_broker_dir",
        ).strip()
        uploaded_files = st.file_uploader(
            "PDF / MD / TXT 리포트 업로드",
            type=["pdf", "md", "txt"],
            accept_multiple_files=True,
        )
        if st.button("리서치 폴더에 저장", disabled=not uploaded_files):
            if not upload_company or not upload_broker:
                st.error("종목 폴더명과 증권사명을 모두 입력해주세요.")
            else:
                dest_dir = RESEARCH_DIR / upload_company / upload_broker
                dest_dir.mkdir(parents=True, exist_ok=True)
                saved_names: list[str] = []
                for uf in uploaded_files:
                    dest_path = dest_dir / uf.name
                    dest_path.write_bytes(uf.read())
                    saved_names.append(uf.name)
                st.success(f"{dest_dir} 에 {len(saved_names)}건 저장 완료: {', '.join(saved_names)}")
                st.rerun()

    # 2) Stage 1A -> 1B -> 2 일괄 실행
    act_c1, act_c2 = st.columns([2, 1])
    force_synth = act_c2.checkbox("입력 지문 동일 시에도 강제 재종합", value=False)
    if act_c1.button("Stage 1A→1B→2 룰 업데이트 실행 (증분 추출 · 컨센서스 종합 · 컴파일)", type="primary"):
        if not ticker:
            st.error("종목 코드를 선택하거나 입력해주세요.")
        else:
            settings = SynthesisSettings(
                active_window_days=int(active_window_days),
                consensus_threshold=float(consensus_threshold),
                retain_threshold=float(retain_threshold),
                min_agreeing_brokers=int(min_agreeing_brokers),
            )
            with st.spinner(f"{ticker} 신규 리서치 증분 추출 및 컨센서스 종합 중..."):
                try:
                    upd_res = run_rule_update(
                        ticker,
                        as_of_date=as_of_str or date.today().isoformat(),
                        research_cutoff=as_of_str or date.today().isoformat(),
                        research_dir=RESEARCH_DIR,
                        specs_dir=SPECS_DIR,
                        rules_dir=RULES_DIR,
                        history_path=HISTORY_PATH,
                        prefer_llm=prefer_llm,
                        settings=settings,
                        force_synthesis=force_synth,
                    )
                    st.session_state[f"last_rule_update_{ticker}"] = upd_res
                    st.success(
                        f"완료 — 신규 파일 {len(upd_res.new_files)}건 | "
                        f"갱신 증권사 {len(upd_res.updated_brokers)}개사 | "
                        f"종합 모드 `{upd_res.synthesis.mode}` | "
                        f"최종 룰 {len(upd_res.synthesis.final_rules)}건 | "
                        f"구조적 Diff {len(upd_res.diff_items)}건"
                    )
                except Exception as exc:
                    st.error(f"룰 업데이트 실패: {exc}")

    # 직전 실행 결과의 구조적 Diff 미리보기
    last_upd = st.session_state.get(f"last_rule_update_{ticker}")
    if last_upd is not None:
        st.markdown("#### 최근 컨센서스 종합 결과 — 룰 변경 Diff")
        _render_diff_items(last_upd.diff_items, last_upd.synthesis.removal_reasons)

    st.divider()

    # 3) 증권사별 스냅샷 뷰어 (specs/{ticker}/brokers/*.md)
    broker_docs = list_broker_specs(ticker, specs_dir=SPECS_DIR) if ticker else {}
    spec_state = load_spec_state(ticker, specs_dir=SPECS_DIR) if ticker else {}
    broker_dates = spec_state.get("broker_latest_date", {})

    with st.expander(f"증권사별 스냅샷 보기 (`specs/{ticker}/brokers/*.md` — {len(broker_docs)}개사)", expanded=False):
        if not broker_docs:
            st.info("생성된 증권사별 스냅샷이 없습니다. 위 버튼으로 Stage 1A→1B→2를 실행하세요.")
        else:
            broker_names = sorted(broker_docs.keys())
            sel_broker = st.selectbox(
                "증권사 선택",
                options=broker_names,
                format_func=lambda b: (
                    f"{b} (최신: {broker_dates.get(b) or broker_docs[b].metadata.latest_report_date or '-'}, "
                    f"가설 {len(broker_docs[b].rule_set.assumptions)}건)"
                ),
            )
            b_doc = broker_docs[sel_broker]
            b_path = broker_spec_file_path(ticker, sel_broker, specs_dir=SPECS_DIR)
            st.caption(
                f"파일: `{b_path}` | 최신 리포트: `{b_doc.metadata.latest_report_date or '-'}` | "
                f"가설 수: {len(b_doc.rule_set.assumptions)}건"
            )
            if b_path.exists():
                st.code(b_path.read_text(encoding="utf-8"), language="markdown")

    # 4) final.md 인라인 마크다운 에디터 + Diff 미리보기 + JSON 컴파일
    st.markdown(f"#### 최종 컨센서스 명세 편집 (`specs/{ticker}/final.md`)")
    final_path = final_spec_file_path(ticker, specs_dir=SPECS_DIR) if ticker else Path("specs/final.md")
    if final_path.exists():
        disk_md = final_path.read_text(encoding="utf-8")
    else:
        disk_md = ""

    editor_key = f"final_md_editor_{ticker}"
    if editor_key not in st.session_state or st.session_state.get(f"{editor_key}_source") != disk_md:
        st.session_state[editor_key] = disk_md
        st.session_state[f"{editor_key}_source"] = disk_md

    if not disk_md:
        st.info(
            f"`{final_path}` 파일이 아직 없습니다. 위에서 Stage 1A→1B→2를 실행하거나 "
            "Tab 2에서 가설을 보완하면 자동 생성됩니다."
        )
    else:
        st.caption(
            "사람이 직접 수치·조건을 수정하거나 `- **수동 잠금**: `true`` 로 변경한 뒤 "
            "'Diff 미리보기' 또는 '저장 & rules/{ticker}.json 컴파일'을 실행할 수 있습니다."
        )
        edited_md = st.text_area(
            "final.md 마크다운 에디터",
            key=editor_key,
            height=420,
        )

        ed_c1, ed_c2, ed_c3 = st.columns([1, 1, 2])
        if ed_c1.button("변경 Diff 미리보기"):
            try:
                _, preview_diffs = preview_markdown_diff(ticker, edited_md, rules_dir=RULES_DIR)
                _render_diff_items(preview_diffs)
            except SpecMarkdownParseError as exc:
                st.error(f"마크다운 구문 오류: {exc}")

        if ed_c2.button("저장 & JSON 컴파일", type="primary"):
            try:
                sync_res = save_and_compile_final_markdown(
                    ticker,
                    edited_md,
                    specs_dir=SPECS_DIR,
                    rules_dir=RULES_DIR,
                )
                st.session_state[f"{editor_key}_source"] = (
                    edited_md if edited_md.endswith("\n") else edited_md + "\n"
                )
                st.success(
                    f"저장 및 컴파일 완료 — `{sync_res.final_spec_path}` → "
                    f"`{sync_res.compile_result.rules_path}` "
                    f"(총 {len(sync_res.compile_result.rule_set.assumptions)}건, "
                    f"품질게이트 조정 {len(sync_res.compile_result.quality_gate_adjustments)}건)"
                )
                if sync_res.compile_result.quality_gate_adjustments:
                    st.warning("품질 게이트 자동 조정 내역:")
                    st.json(sync_res.compile_result.quality_gate_adjustments)
                _render_diff_items(sync_res.diff_items)
            except SpecMarkdownParseError as exc:
                st.error(f"마크다운 파싱/검증 실패 (저장 취소): {exc}")
            except Exception as exc:
                st.error(f"저장·컴파일 실패: {exc}")

        if ed_c3.button("디스크 원본으로 되돌리기"):
            st.session_state[editor_key] = disk_md
            st.rerun()


# ===========================================================================
# TAB 2: 최종 룰 실시간 상태판 & NEEDS_THRESHOLD / NO_SOURCE 보완 폼 (양방향 동기화)
# ===========================================================================
with tab_status:
    st.subheader(f"[{ticker}] {company_label} — 최종 룰 실시간 상태판")

    rules = load_rules(ticker, rules_dir=RULES_DIR) if ticker else []
    final_doc = load_final_spec_markdown(ticker, specs_dir=SPECS_DIR) if ticker else None

    if not rules and final_doc is not None:
        rules = list(final_doc.rule_set.assumptions)

    run_btn_c1, run_btn_c2 = st.columns([2, 3])
    if run_btn_c1.button("Stage 3 데일리 모니터링 즉시 실행", type="primary", disabled=not rules):
        with st.spinner(f"{ticker} 실데이터 모니터링 실행 중..."):
            try:
                mon_res = monitor_and_compare(
                    ticker=ticker,
                    rules_dir=RULES_DIR,
                    history_path=HISTORY_PATH,
                    demo_trigger=demo_trigger,
                    use_live_db=use_live_db,
                    enable_external_fallback=enable_external_fallback,
                    gaps_path=GAPS_PATH,
                    as_of_date=date.fromisoformat(as_of_str) if as_of_str else None,
                    news_lookback_days=int(news_lookback_days),
                )
                st.session_state[f"last_monitor_{ticker}"] = mon_res
            except Exception as exc:
                st.error(f"모니터링 실행 실패: {exc}")

    last_mon: MonitorRunResult | None = st.session_state.get(f"last_monitor_{ticker}")
    eval_by_hid: dict[str, RuleEvaluationRecord] = {}
    if last_mon is not None:
        eval_by_hid = {rec.hypothesis_id: rec for rec in last_mon.rule_records}
        sent_cnt = sum(1 for r in last_mon.send_results if r.sent)
        blocked_cnt = sum(1 for r in last_mon.send_results if r.duplicate_blocked)
        run_btn_c2.info(
            f"[{last_mon.mode}] 평가 {last_mon.evaluated_rules}건 / 스킵 {last_mon.skipped_rules}건 | "
            f"신규 알람 {sent_cnt}건 (중복차단 {blocked_cnt}건) | DB Gap {len(last_mon.db_gaps)}건"
        )

    if not rules:
        st.info("등록된 최종 룰이 없습니다. Tab 1에서 Stage 1A→1B→2를 먼저 실행하세요.")
    else:
        auto_cnt = sum(1 for r in rules if r.status == "AUTO_MONITOR")
        needs_cnt = sum(1 for r in rules if r.status == "NEEDS_THRESHOLD")
        no_src_cnt = sum(1 for r in rules if r.status == "NO_SOURCE")
        locked_cnt = sum(1 for r in rules if r.manual_lock)

        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("전체 최종 룰", len(rules))
        m2.metric("AUTO_MONITOR", auto_cnt)
        m3.metric("NEEDS_THRESHOLD", needs_cnt)
        m4.metric("NO_SOURCE", no_src_cnt)
        m5.metric("수동 잠금 (manual_lock)", locked_cnt)

        if last_mon is not None:
            ok_cnt = sum(1 for rec in last_mon.rule_records if rec.eval_status == "OK")
            trig_cnt = sum(1 for rec in last_mon.rule_records if rec.eval_status == "TRIGGERED")
            check_cnt = sum(1 for rec in last_mon.rule_records if rec.eval_status == "NEEDS_CHECK")
            exp_cnt = sum(1 for rec in last_mon.rule_records if rec.eval_status == "DEADLINE_EXPIRED")
            e1, e2, e3, e4 = st.columns(4)
            e1.metric("실시간 OK", ok_cnt)
            e2.metric("TRIGGERED", trig_cnt)
            e3.metric("NEEDS_CHECK", check_cnt)
            e4.metric("DEADLINE_EXPIRED", exp_cnt)

        status_filter = st.multiselect(
            "관리 상태 필터",
            options=["AUTO_MONITOR", "NEEDS_THRESHOLD", "NO_SOURCE"],
            default=["AUTO_MONITOR", "NEEDS_THRESHOLD", "NO_SOURCE"],
        )
        filtered_rules = [r for r in rules if r.status in status_filter]

        catalog_by_provider: dict[str, list[str]] = {
            "market_mcp": [],
            "public_data_mcp": [],
            "dart_mcp": [],
            "news_mcp": [],
            "collector_agent": [],
        }
        for spec in LIVE_SOURCE_CATALOG:
            catalog_by_provider.setdefault(spec.provider, []).append(spec.query_key)

        for rule in filtered_rules:
            rec = eval_by_hid.get(rule.hypothesis_id)
            lock_tag = " 🔒" if rule.manual_lock else ""
            eval_tag = f" | 실시간: {_eval_badge(rec)}" if rec is not None else ""
            header = f"[{rule.status}]{lock_tag} {rule.name} (`{rule.hypothesis_id}`){eval_tag}"
            is_expanded = (
                rule.status in {"NEEDS_THRESHOLD", "NO_SOURCE"}
                or (rec is not None and rec.eval_status in {"TRIGGERED", "NEEDS_CHECK", "DEADLINE_EXPIRED"})
            )

            with st.expander(header, expanded=is_expanded):
                info_c1, info_c2 = st.columns([3, 2])
                info_c1.markdown(
                    f"- **자산 / 대상**: {rule.asset_name or '-'}\n"
                    f"- **부문 / 종류**: {rule.segment} | `{rule.type}`\n"
                    f"- **영향 / 중요도 / 실행 방식**: `{rule.polarity}` / `{rule.severity}` / `{rule.execution_mode}`\n"
                    f"- **유효 기한**: `{rule.deadline}` | **수동 잠금**: `{rule.manual_lock}`\n"
                    f"- **맥락 (Why)**: {rule.monitoring_context}\n"
                    f"- **모니터링 방법 (How)**: {rule.monitoring_method or '-'}"
                )
                brokers_str = ", ".join(rule.source_brokers) if rule.source_brokers else (rule.source_broker or "-")
                values_str = ", ".join(str(v) for v in rule.broker_values) if rule.broker_values else "-"
                info_c2.markdown(
                    f"- **컨센서스 동의율**: `{_format_consensus_badge(rule)}`\n"
                    f"- **동의 증권사**: {brokers_str}\n"
                    f"- **증권사별 원 임계치**: `{values_str}`\n"
                    f"- **데이터 출처**: `{rule.source.get('provider', 'none')} : {rule.source.get('query_key', 'none')}`"
                )

                if rec is not None:
                    if rec.eval_status == "OK":
                        st.success(f"실시간 판정: OK — {rec.reason or '정상 범위'} (관측치: {rec.observed_value})")
                    elif rec.eval_status == "TRIGGERED":
                        st.error(f"실시간 판정: TRIGGERED — {rec.reason} (관측치: {rec.observed_value})")
                    elif rec.eval_status in {"NEEDS_CHECK", "DEADLINE_EXPIRED"}:
                        st.warning(f"실시간 판정: {rec.eval_status} — {rec.reason}")

                st.code(rule.evidence_quote, language="text")
                st.json({"condition": rule.condition, "source": rule.source})

                # 수동 잠금 빠른 토글
                lock_label = "수동 잠금 해제 (manual_lock=false)" if rule.manual_lock else "수동 잠금 설정 (manual_lock=true)"
                if st.button(lock_label, key=f"toggle_lock_{rule.hypothesis_id}"):
                    try:
                        update_rule_and_sync_spec(
                            ticker,
                            rule.hypothesis_id,
                            {"manual_lock": not rule.manual_lock},
                            lock_manual=False,
                            specs_dir=SPECS_DIR,
                            rules_dir=RULES_DIR,
                            as_of_date=as_of_str or None,
                        )
                        st.success("수동 잠금 상태가 `final.md`와 `rules/{ticker}.json`에 동시 반영되었습니다.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"잠금 토글 실패: {exc}")

                # NEEDS_THRESHOLD 보완 폼 (final.md manual_lock=true + rules/{ticker}.json 동기화)
                if rule.status == "NEEDS_THRESHOLD":
                    with st.form(key=f"form_threshold_{rule.hypothesis_id}"):
                        st.markdown("**기준 보완 입력 (`final.md` `manual_lock=true` & `rules.json` 동시 동기화)**")
                        eval_mode = st.selectbox(
                            "조건 유형",
                            options=["NUMERIC", "EVENT"],
                            index=0 if rule.condition.get("eval_mode", "NUMERIC") != "EVENT" else 1,
                        )
                        fc1, fc2, fc3, fc4 = st.columns(4)
                        op = fc1.selectbox(
                            "연산자",
                            ["<", "<=", ">", ">=", "=="],
                            index=["<", "<=", ">", ">=", "=="].index(rule.condition.get("operator", "<"))
                            if rule.condition.get("operator") in {"<", "<=", ">", ">=", "=="}
                            else 0,
                        )
                        val = fc2.number_input(
                            "임계치 (NUMERIC)",
                            value=float(rule.condition.get("target_value") or 0.0),
                            step=1.0,
                        )
                        unit = fc3.text_input("단위", value=str(rule.condition.get("unit", "")))
                        lag_m = fc4.number_input(
                            "시차 월수 (lag_months)",
                            min_value=0,
                            max_value=24,
                            value=int(rule.condition.get("lag_months") or 0),
                            step=1,
                        )
                        kw_default = ", ".join(rule.condition.get("keywords", [])) if isinstance(rule.condition.get("keywords"), list) else ""
                        keywords_raw = st.text_input(
                            "이벤트 키워드 (EVENT 선택 시 쉼표 구분)",
                            value=kw_default,
                        )
                        new_method = st.text_input(
                            "모니터링 방법 (How)",
                            value=rule.monitoring_method or "",
                        )
                        new_deadline = st.text_input("유효 기한 (YYYY-MM-DD)", value=rule.deadline)
                        submitted = st.form_submit_button("보완 저장 → final.md(잠금) & JSON 동기화")
                        if submitted:
                            if eval_mode == "EVENT":
                                kws = [k.strip() for k in keywords_raw.split(",") if k.strip()]
                                new_cond: dict[str, Any] = {"eval_mode": "EVENT", "keywords": kws}
                                default_method = new_method or f"{', '.join(kws)} 관련 공시/뉴스 발생 시 트리거"
                            else:
                                new_cond = {
                                    "eval_mode": "NUMERIC",
                                    "operator": op,
                                    "target_value": float(val),
                                    "unit": unit.strip(),
                                }
                                if lag_m > 0:
                                    new_cond["lag_months"] = int(lag_m)
                                default_method = (
                                    new_method
                                    or f"{rule.asset_name or rule.name} 관측값이 {op} {val} {unit.strip()} 조건 충족 시 트리거"
                                )
                            try:
                                sync_res = update_rule_and_sync_spec(
                                    ticker,
                                    rule.hypothesis_id,
                                    {
                                        "status": "AUTO_MONITOR",
                                        "execution_mode": "DETERMINISTIC",
                                        "condition": new_cond,
                                        "monitoring_method": default_method,
                                        "deadline": new_deadline.strip(),
                                    },
                                    lock_manual=True,
                                    specs_dir=SPECS_DIR,
                                    rules_dir=RULES_DIR,
                                    as_of_date=as_of_str or None,
                                )
                                st.success(
                                    f"동기화 완료 (`{sync_res.updated_rule.status if sync_res.updated_rule else ''}`, "
                                    f"`manual_lock=true`) — `{sync_res.final_spec_path}` & `{sync_res.compile_result.rules_path}`"
                                )
                                st.rerun()
                            except Exception as exc:
                                st.error(f"보완 저장 실패: {exc}")

                # NO_SOURCE 보완 폼 (데이터 출처 연결 + final.md manual_lock=true + rules.json 동기화)
                if rule.status == "NO_SOURCE":
                    with st.form(key=f"form_source_{rule.hypothesis_id}"):
                        st.markdown("**데이터 출처 보완 (`final.md` `manual_lock=true` & `rules.json` 동시 동기화)**")
                        sc1, sc2 = st.columns(2)
                        provider = sc1.selectbox(
                            "Data Provider",
                            options=[
                                "market_mcp",
                                "public_data_mcp",
                                "dart_mcp",
                                "news_mcp",
                                "collector_agent",
                            ],
                        )
                        suggested_keys = catalog_by_provider.get(provider, [])
                        query_key_choice = sc2.selectbox(
                            "카탈로그 추천 query_key (또는 아래 직접 입력)",
                            options=["(직접 입력)"] + suggested_keys,
                        )
                        custom_query_key = st.text_input(
                            "직접 입력 query_key",
                            value="" if query_key_choice != "(직접 입력)" else str(rule.source.get("query_key", "")),
                        ).strip()
                        promote_auto = st.checkbox(
                            "조건이 이미 갖춰져 있으면 AUTO_MONITOR로 승격 시도",
                            value=bool(rule.condition),
                        )
                        new_deadline_src = st.text_input("유효 기한 (YYYY-MM-DD)", value=rule.deadline)
                        submitted_src = st.form_submit_button("출처 저장 → final.md(잠금) & JSON 동기화")
                        if submitted_src:
                            final_qkey = custom_query_key or (
                                "" if query_key_choice == "(직접 입력)" else query_key_choice
                            )
                            if not final_qkey:
                                st.error("query_key를 선택하거나 직접 입력해주세요.")
                            else:
                                next_status = "AUTO_MONITOR" if promote_auto else "NEEDS_THRESHOLD"
                                try:
                                    sync_res = update_rule_and_sync_spec(
                                        ticker,
                                        rule.hypothesis_id,
                                        {
                                            "source": {"provider": provider, "query_key": final_qkey},
                                            "status": next_status,
                                            "deadline": new_deadline_src.strip(),
                                        },
                                        lock_manual=True,
                                        specs_dir=SPECS_DIR,
                                        rules_dir=RULES_DIR,
                                        as_of_date=as_of_str or None,
                                    )
                                    st.success(
                                        f"출처 연결 완료 (`{sync_res.updated_rule.status if sync_res.updated_rule else ''}`, "
                                        f"`manual_lock=true`) — `{sync_res.final_spec_path}` & `{sync_res.compile_result.rules_path}`"
                                    )
                                    st.rerun()
                                except Exception as exc:
                                    st.error(f"출처 저장 실패: {exc}")

                # 수동 관측치 입력 (collector_agent / 관측 캐시 수동 보완 -> source_type="manual")
                if rule.source.get("provider") == "collector_agent":
                    with st.form(key=f"form_manual_obs_{rule.hypothesis_id}"):
                        st.markdown("**수동 관측치 입력 (`data/observations/{ticker}.jsonl` · `source_type=manual`)**")
                        mc1, mc2, mc3 = st.columns(3)
                        obs_val = mc1.number_input("관측 수치", value=0.0, step=0.1)
                        obs_unit = mc2.text_input("단위", value=str(rule.condition.get("unit", "")))
                        obs_period = mc3.text_input("기준 기간 (예: 2026-Q4)", value=(as_of_str or date.today().isoformat())[:7])
                        obs_quote = st.text_input("근거 메모 / 출처 원문", value="운용역 수동 확인 입력")
                        if st.form_submit_button("관측 캐시에 수동 저장"):
                            ref_as_of = (as_of_str or date.today().isoformat())[:10]
                            qkey = str(rule.source.get("query_key") or rule.hypothesis_id)
                            obs = MetricObservation(
                                metric_key=qkey,
                                ticker=ticker,
                                period=obs_period.strip() or ref_as_of,
                                as_of=ref_as_of,
                                value=float(obs_val),
                                unit=obs_unit.strip(),
                                value_type="actual",
                                source_type="manual",
                                source_ref="manual:streamlit_ui",
                                evidence_quote=obs_quote.strip() or "운용역 수동 입력",
                                refresh_cycle="quarterly",
                                next_refresh_at=compute_next_refresh_at(ref_as_of, "quarterly"),
                            )
                            record_observation(obs, observations_dir=OBSERVATIONS_DIR)
                            st.success(f"수동 관측치 저장 완료 ({qkey}={obs_val} {obs_unit})")
                            st.rerun()


# ===========================================================================
# TAB 3: 통합 알림 이력 뷰어 (RULE_CHANGE / DATA_TRIGGER) & DB 개선 백로그 뷰어
# ===========================================================================
with tab_alerts:
    st.subheader("통합 알림 이력 (`alerts/history.json`)")
    history = load_alert_history(HISTORY_PATH)
    payloads = [entry.get("payload", {}) for entry in reversed(history)]

    rule_change_cnt = sum(1 for p in payloads if _alert_category(p) == "RULE_CHANGE")
    data_trigger_cnt = sum(1 for p in payloads if _alert_category(p) == "DATA_TRIGGER")
    bad_high_cnt = sum(
        1 for p in payloads if p.get("polarity") == "BAD" and p.get("severity") == "HIGH"
    )

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("전체 알림 이력", len(payloads))
    k2.metric("RULE_CHANGE (룰 변경)", rule_change_cnt)
    k3.metric("DATA_TRIGGER (실데이터)", data_trigger_cnt)
    k4.metric("BAD · HIGH 긴급", bad_high_cnt)

    f1, f2, f3, f4 = st.columns(4)
    sel_category = f1.selectbox("알림 구분", ["ALL", "RULE_CHANGE", "DATA_TRIGGER"])
    tickers_avail = ["ALL"] + sorted({str(p.get("ticker", "")) for p in payloads if p.get("ticker")})
    sel_ticker = f2.selectbox("종목 필터", tickers_avail)
    sel_polarity = f3.selectbox("영향 (Polarity)", ["ALL", "BAD", "GOOD"])
    sel_severity = f4.selectbox("심각도 (Severity)", ["ALL", "HIGH", "MEDIUM", "LOW"])

    filtered_alerts = [
        p
        for p in payloads
        if (sel_category == "ALL" or _alert_category(p) == sel_category)
        and (sel_ticker == "ALL" or p.get("ticker") == sel_ticker)
        and (sel_polarity == "ALL" or p.get("polarity") == sel_polarity)
        and (sel_severity == "ALL" or p.get("severity") == sel_severity)
    ]

    if not filtered_alerts:
        st.info("조건에 해당하는 알림 이력이 없습니다.")
    else:
        rules_cache: dict[str, dict[str, AssumptionRule]] = {}
        for p in filtered_alerts:
            tk = str(p.get("ticker", ""))
            if tk and tk not in rules_cache:
                rules_cache[tk] = {r.hypothesis_id: r for r in load_rules(tk, rules_dir=RULES_DIR)}
            matched_rule = rules_cache.get(tk, {}).get(str(p.get("hypothesis_id", "")))
            cat = _alert_category(p)
            badge = f"[{cat} · {p.get('alert_state')} | {p.get('polarity')} / {p.get('severity')}]"
            with st.expander(
                f"{badge} {tk} · {p.get('hypothesis_name')}",
                expanded=(p.get("polarity") == "BAD" and p.get("severity") == "HIGH"),
            ):
                st.write(p.get("summary", ""))
                st.caption(f"출처: `{p.get('checked_source')}` | 확인 시각: `{p.get('checked_at')}`")
                st.json(p.get("details", {}))
                if matched_rule is not None:
                    st.markdown("**연결된 리서치 근거 원문 (`evidence_quote`)**")
                    st.code(matched_rule.evidence_quote, language="text")

    st.divider()

    # DB 개선 백로그 뷰어 (logs/db_gaps.jsonl)
    st.subheader("DB 개선 백로그 (`logs/db_gaps.jsonl`)")
    db_gaps = load_db_gaps(GAPS_PATH)
    if not db_gaps:
        st.info("기록된 DB 개선 백로그가 없습니다.")
    else:
        ext_ok_cnt = sum(1 for g in db_gaps if g.external_success)
        missing_cnt = sum(1 for g in db_gaps if g.gap_type == "DB_MISSING")
        stale_cnt = sum(1 for g in db_gaps if g.gap_type == "DB_STALE")

        g1, g2, g3, g4 = st.columns(4)
        g1.metric("전체 DB Gap", len(db_gaps))
        g2.metric("DB_MISSING", missing_cnt)
        g3.metric("DB_STALE", stale_cnt)
        g4.metric("외부 보충 성공률", f"{(ext_ok_cnt / len(db_gaps)) * 100:.1f}%")

        gf1, gf2 = st.columns(2)
        gap_types = ["ALL"] + sorted({g.gap_type for g in db_gaps})
        gap_tickers = ["ALL"] + sorted({g.ticker for g in db_gaps})
        sel_gap_type = gf1.selectbox("Gap 유형 필터", gap_types)
        sel_gap_ticker = gf2.selectbox("Gap 종목 필터", gap_tickers)

        filtered_gaps = [
            g
            for g in reversed(db_gaps)
            if (sel_gap_type == "ALL" or g.gap_type == sel_gap_type)
            and (sel_gap_ticker == "ALL" or g.ticker == sel_gap_ticker)
        ]
        st.dataframe(
            [
                {
                    "기록시각": g.recorded_at[:19],
                    "유형": g.gap_type,
                    "종목": g.ticker,
                    "가설 ID": g.hypothesis_id,
                    "출처": f"{g.provider}:{g.query_key}",
                    "DB 기준일": g.db_as_of or "-",
                    "경과일": g.staleness_days if g.staleness_days is not None else "-",
                    "외부보충": "성공" if g.external_success else "실패/미지원",
                    "개선 메모": g.improvement_note,
                }
                for g in filtered_gaps
            ],
            width="stretch",
        )

    # 최근 일괄 실행 로그 (logs/runs.jsonl)
    daily_runs = load_daily_runs(RUNS_LOG_PATH)
    with st.expander(f"일괄 실행 CLI 이력 (`logs/runs.jsonl` — 최근 {len(daily_runs)}건)", expanded=False):
        if not daily_runs:
            st.info("기록된 일괄 실행 이력이 없습니다. `python -m engine.run_daily`로 실행할 수 있습니다.")
        else:
            st.dataframe(
                [
                    {
                        "run_id": r.run_id,
                        "기준일": r.as_of_date,
                        "성공/전체": f"{r.succeeded_tickers}/{r.total_tickers}",
                        "신규파일": r.total_new_files,
                        "룰Diff": r.total_rule_diffs,
                        "룰알림": r.total_rule_alerts_sent,
                        "평가룰": r.total_evaluated_rules,
                        "데이터알림": r.total_data_alerts_sent,
                        "DB Gap": r.total_db_gaps,
                        "소요(초)": r.duration_sec,
                    }
                    for r in reversed(daily_runs[-20:])
                ],
                width="stretch",
            )
