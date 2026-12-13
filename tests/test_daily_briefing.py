from __future__ import annotations

from datetime import date
from pathlib import Path

from engine.daily_briefing import (
    BriefingNarrative,
    TickerBriefingInput,
    TickerCommentaryItem,
    build_briefing_report,
    render_daily_briefing_html,
    render_daily_briefing_md,
    save_daily_briefing,
)
from engine.monitor_and_compare import (
    EventVerificationDecision,
    compute_numeric_buffer_pct,
    monitor_and_compare,
)
from engine.schemas import AlertPayload, AssumptionRule, RuleEvaluationRecord
from engine.storage import save_rules


def test_compute_numeric_buffer_pct_directions() -> None:
    # Lower-bound breach rule (< 3.5)
    assert compute_numeric_buffer_pct(3.32, 3.5, "<") == -5.1
    assert compute_numeric_buffer_pct(3.64, 3.5, "<") == 4.0
    # Upper-bound breach rule (> 100)
    assert compute_numeric_buffer_pct(96.0, 100.0, ">") == 4.0
    assert compute_numeric_buffer_pct(105.0, 100.0, ">") == -5.0
    # Zero target guard
    assert compute_numeric_buffer_pct(1.0, 0.0, "<") is None


def test_monitor_event_watch_level_does_not_fire_alert_but_records_watch(tmp_path: Path) -> None:
    rule = AssumptionRule(
        hypothesis_id="posco_marcellus_closing",
        ticker="047050",
        segment="에너지(E&P)",
        type="news",
        name="북미 Marcellus 자산 인수 연내 거래 종결",
        asset_name="Marcellus 자산 인수",
        monitoring_context="연내 종결 여부가 2027년 이익 기여 핵심",
        monitoring_method="news_mcp로 거래종결 지연 또는 무산 뉴스 모니터링",
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition={"eval_mode": "EVENT", "keywords": ["Marcellus", "거래종결"]},
        source={"provider": "news_mcp", "query_key": "australia_gas_policy"},
        deadline="2027-12-31",
        status="AUTO_MONITOR",
        evidence_quote="연내 거래종결 목표",
    )
    save_rules("047050", [rule], rules_dir=tmp_path / "rules")

    def fake_watch_verifier(r, company, articles, provider) -> EventVerificationDecision:
        return EventVerificationDecision(
            triggered=False,
            signal_level="WATCH",
            impact_direction="POSITIVE",
            relevant_indices=[0],
            reason="규제 승인 막바지 단계 보도로 연내 종결 진행 확인",
            summary="북미 Marcellus 인수 규제 심사 막바지, 연내 클로징 목표 유지 보도",
        )

    res = monitor_and_compare(
        ticker="047050",
        rules_dir=tmp_path / "rules",
        history_path=tmp_path / "alerts.json",
        gaps_path=tmp_path / "gaps.jsonl",
        demo_trigger=True,
        use_live_db=False,
        as_of_date=date(2026, 12, 13),
        event_verifier=fake_watch_verifier,
    )

    assert len(res.triggered_alerts) == 0
    assert len(res.rule_records) == 1
    rec = res.rule_records[0]
    assert rec.eval_status == "OK"
    assert rec.signal_level == "WATCH"
    assert rec.impact_direction == "POSITIVE"
    assert len(rec.matched_items) == 1
    assert "연내 클로징" in rec.summary


def test_build_briefing_report_with_updates_and_unchanged(tmp_path: Path) -> None:
    rc_alert = AlertPayload(
        hypothesis_id="shinsegae_fx_risk",
        ticker="004170",
        hypothesis_name="원/달러 환율 방어선",
        polarity="BAD",
        severity="MEDIUM",
        alert_state="RULE_MODIFIED",
        summary="[룰 변경] 중앙값 임계치 상향: < 1300.0 → < 1350.0",
        checked_source="synthesizer_agent:consensus_diff",
        checked_at="2026-12-13T00:00:00+00:00",
        details={"changed_fields": ["condition.target_value"], "trigger_brokers": ["키움증권(2026-12-08)"]},
    )

    posco_records = [
        RuleEvaluationRecord(
            hypothesis_id="posco_henry_hub",
            ticker="047050",
            hypothesis_name="Henry Hub 천연가스 선물 하한",
            rule_status="AUTO_MONITOR",
            eval_status="TRIGGERED",
            signal_level="TRIGGERED",
            impact_direction="NEGATIVE",
            eval_mode="NUMERIC",
            segment="에너지(E&P)",
            provider="market_mcp",
            query_key="natural_gas_futures",
            operator="<",
            observed_value=3.32,
            target_value=3.5,
            unit="USD/MMBtu",
            buffer_pct=-5.1,
            data_as_of="2026-12-12",
            summary="Henry Hub 선물이 $3.32로 기준($3.50)을 하회했습니다.",
        ),
        RuleEvaluationRecord(
            hypothesis_id="posco_cpo_price",
            ticker="047050",
            hypothesis_name="인니팜 CPO 판가",
            rule_status="NO_SOURCE",
            eval_status="SKIPPED",
            signal_level="SKIPPED",
        ),
    ]

    shinsegae_records = [
        RuleEvaluationRecord(
            hypothesis_id="shinsegae_fx_risk",
            ticker="004170",
            hypothesis_name="원/달러 환율 방어선",
            rule_status="AUTO_MONITOR",
            eval_status="OK",
            signal_level="WATCH",
            eval_mode="NUMERIC",
            segment="백화점/면세점",
            provider="market_mcp",
            query_key="fx_usd_krw",
            operator="<",
            observed_value=1388.0,
            target_value=1350.0,
            unit="KRW",
            buffer_pct=2.8,
            data_as_of="2026-12-12",
        ),
    ]

    hynix_records = [
        RuleEvaluationRecord(
            hypothesis_id="hynix_hbm_demand",
            ticker="000660",
            hypothesis_name="HBM 수급 유지",
            rule_status="AUTO_MONITOR",
            eval_status="OK",
            signal_level="OK",
            eval_mode="EVENT",
            segment="메모리",
            provider="news_mcp",
            query_key="policy_news_search",
        ),
    ]

    inputs = [
        TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=posco_records),
        TickerBriefingInput(
            ticker="004170",
            company="신세계",
            rule_change_alerts=[rc_alert],
            rule_records=shinsegae_records,
        ),
        TickerBriefingInput(ticker="000660", company="SK하이닉스", rule_records=hynix_records),
    ]

    called = {"count": 0}

    def fake_narrative(payload: dict) -> BriefingNarrative:
        called["count"] += 1
        assert len(payload["active_tickers"]) == 2
        assert len(payload["unchanged_tickers"]) == 1
        return BriefingNarrative(
            executive_summary="포스코인터내셔널 이탈 1건과 신세계 룰 변경·근접 관찰이 확인되었습니다.",
            ticker_commentaries=[
                TickerCommentaryItem(ticker="047050", commentary="Henry Hub 하한 이탈로 단기 수익성 점검 필요."),
                TickerCommentaryItem(ticker="004170", commentary="환율 방어선 상향 및 기준선 근접 관찰 구간."),
            ],
        )

    report = build_briefing_report(
        inputs,
        as_of_date="2026-12-13",
        generated_at="2026-12-13T08:00:00+09:00",
        narrative_fn=fake_narrative,
    )

    assert called["count"] == 1
    assert report.narrative_mode == "custom_agent"
    assert report.counts.total_tickers == 3
    assert report.counts.active_tickers == 2
    assert report.counts.unchanged_tickers == 1
    assert report.counts.triggered == 1
    assert report.counts.rule_change == 1
    assert report.counts.watch == 1
    # Priority ordering: TRIGGERED -> RULE_CHANGE -> WATCH
    assert [f.badge for f in report.feed_items] == ["TRIGGERED", "RULE_CHANGE", "WATCH"]
    assert report.active_tickers[0].ticker == "047050"
    assert report.active_tickers[0].no_source_names == ["인니팜 CPO 판가"]
    assert report.unchanged_tickers[0].ticker == "000660"

    paths = save_daily_briefing(report, output_dir=tmp_path / "daily")
    assert paths.json_path.exists()
    assert paths.html_path.exists()
    assert paths.md_path.exists()

    html_text = paths.html_path.read_text(encoding="utf-8")
    assert "@media print" in html_text
    assert "포스코인터내셔널" in html_text
    assert "인니팜 CPO 판가" in html_text
    assert "SK하이닉스" in html_text

    md_text = paths.md_path.read_text(encoding="utf-8")
    assert "# 2026-12-13 투자 아이디어 데일리 브리핑" in md_text
    assert "Henry Hub 천연가스 선물 하한" in md_text


def test_zero_updates_skips_llm_call() -> None:
    inputs = [
        TickerBriefingInput(
            ticker="000660",
            company="SK하이닉스",
            rule_records=[
                RuleEvaluationRecord(
                    hypothesis_id="hynix_ok",
                    ticker="000660",
                    hypothesis_name="HBM 수급 유지",
                    rule_status="AUTO_MONITOR",
                    eval_status="OK",
                    signal_level="OK",
                    eval_mode="EVENT",
                )
            ],
        )
    ]

    def should_not_be_called(payload: dict) -> BriefingNarrative:
        raise AssertionError("LLM narrative_fn must not be called when there are zero updates")

    report = build_briefing_report(
        inputs,
        as_of_date="2026-12-13",
        narrative_fn=should_not_be_called,
    )
    assert report.narrative_mode == "deterministic_zero_updates"
    assert report.counts.active_tickers == 0
    assert report.counts.unchanged_tickers == 1
    assert "정상 유지 중" in report.executive_summary
    assert "오늘 투자 아이디어에 변동을 줄 만한 업데이트가 없습니다" in render_daily_briefing_html(report)
    assert "오늘 투자 아이디어에 변동을 줄 만한 업데이트가 없습니다" in render_daily_briefing_md(report)


def test_llm_failure_falls_back_gracefully() -> None:
    inputs = [
        TickerBriefingInput(
            ticker="047050",
            company="포스코인터내셔널",
            rule_records=[
                RuleEvaluationRecord(
                    hypothesis_id="posco_hh",
                    ticker="047050",
                    hypothesis_name="Henry Hub 하한",
                    rule_status="AUTO_MONITOR",
                    eval_status="TRIGGERED",
                    signal_level="TRIGGERED",
                    eval_mode="NUMERIC",
                    operator="<",
                    observed_value=3.2,
                    target_value=3.5,
                    unit="USD/MMBtu",
                    buffer_pct=-8.6,
                )
            ],
        )
    ]

    def failing_narrative(payload: dict) -> BriefingNarrative:
        raise RuntimeError("simulated API timeout")

    report = build_briefing_report(
        inputs,
        as_of_date="2026-12-13",
        narrative_fn=failing_narrative,
    )
    assert report.narrative_mode == "deterministic_fallback"
    assert "포스코인터내셔널" in report.executive_summary
    assert report.active_tickers[0].commentary != ""
