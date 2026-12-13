from __future__ import annotations

import urllib.error
from datetime import date
from pathlib import Path

import pytest

from engine.briefing_renderer import render_daily_briefing_html, render_daily_briefing_md
from engine.catalog import resolve_cadence
from engine.collection_guides import CollectionGuide, save_collection_guides
from engine.daily_briefing import (
    TickerBriefingInput,
    build_briefing_report,
    extract_previous_seen_event_ids,
    load_previous_briefing,
    save_daily_briefing,
)
from engine.monitor_and_compare import (
    EventVerificationDecision,
    evaluate_rule,
    extract_event_item_id,
    monitor_and_compare,
)
from engine.observation_store import MetricObservation, get_latest_observation, record_observation
from engine.schemas import AssumptionRule, RuleEvaluationRecord
from engine.spec_markdown import (
    SpecMarkdownParseError,
    format_condition_line,
    parse_condition_line,
)
from engine.storage import save_rules
from engine.synthesize_rules import compute_rule_diff
from mcp_servers.collector_mcp import query_custom_metric
from mcp_servers.external_fetcher import fetch_google_news_rss


def _make_target_rule(
    *,
    hypothesis_id: str = "posco_palm_refinery_utilization",
    operator: str = "<",
    target_value: float = 90.0,
    polarity: str = "BAD",
    deadline: str = "2027-12-31",
    target_type: str = "TARGET",
) -> AssumptionRule:
    cond = {
        "eval_mode": "NUMERIC",
        "operator": operator,
        "target_value": target_value,
        "unit": "%",
    }
    if target_type != "FLOOR":
        cond["target_type"] = target_type
    return AssumptionRule(
        hypothesis_id=hypothesis_id,
        ticker="047050",
        segment="소재바이오 (인니 팜 / 정제)",
        type="fundamental",
        name="인도네시아 팜유 정제공장(PT.ARC) 가동률 90% 달성",
        asset_name="PT.ARC 가동률",
        monitoring_context="2027년 목표 가동률 90% 램프업 추적",
        monitoring_method="collector_agent로 PT.ARC 가동률 추적",
        execution_mode="DETERMINISTIC",
        polarity=polarity,  # type: ignore[arg-type]
        severity="MEDIUM",
        condition=cond,
        source={"provider": "collector_agent", "query_key": hypothesis_id},
        deadline=deadline,
        status="AUTO_MONITOR",
        evidence_quote="2027년 목표 가동률 90%",
    )


def test_spec_markdown_target_type_roundtrip_and_diff() -> None:
    rule_target = _make_target_rule(target_type="TARGET")
    line = format_condition_line(rule_target)
    assert line == "NUMERIC | < 90.0 % | target_type=TARGET"
    parsed = parse_condition_line(line)
    assert parsed["target_type"] == "TARGET"
    assert parsed["target_value"] == 90.0

    rule_floor = _make_target_rule(target_type="FLOOR")
    line_floor = format_condition_line(rule_floor)
    assert line_floor == "NUMERIC | < 90.0 %"
    assert "target_type" not in parse_condition_line(line_floor)

    with pytest.raises(SpecMarkdownParseError):
        parse_condition_line("NUMERIC | < 90.0 % | target_type=UNKNOWN")

    diffs = compute_rule_diff([rule_floor], [rule_target])
    assert len(diffs) == 1
    assert "condition.target_type" in diffs[0].changed_fields


def test_catalog_resolve_cadence() -> None:
    assert resolve_cadence("market_mcp", "natural_gas_futures", eval_mode="NUMERIC") == ("daily", "daily")
    assert resolve_cadence("public_data_mcp", "kpx_smp_land", eval_mode="NUMERIC") == ("daily", "daily")
    assert resolve_cadence("market_mcp", "cpo_palm_oil_price", eval_mode="NUMERIC") == ("periodic", "monthly")
    assert resolve_cadence("collector_agent", "pt_arc_util", eval_mode="NUMERIC", refresh_cycle="quarterly") == (
        "periodic",
        "quarterly",
    )
    assert resolve_cadence("collector_agent", "custom_daily", eval_mode="NUMERIC", refresh_cycle="daily") == (
        "daily",
        "daily",
    )
    assert resolve_cadence("news_mcp", "policy_news_search", eval_mode="EVENT") == ("event", "event")
    assert resolve_cadence("dart_mcp", "047050_quarterly_report", eval_mode="NUMERIC") == ("periodic", "quarterly")
    assert resolve_cadence("dart_mcp", "047050_disclosure", eval_mode="EVENT") == ("event", "event")


def test_target_numeric_lifecycle_in_progress_regressed_achieved_and_missed() -> None:
    rule = _make_target_rule(deadline="2027-12-31")

    # 1) 기한 전 초기 램프업(60% < 90%) -> 이탈 아님(OK)
    res_init = evaluate_rule(
        rule,
        {"value": 60.0, "unit": "%", "as_of": "2026-12-08", "data_origin": "observation_cache"},
        as_of_date=date(2026, 12, 13),
        checked_at="2026-12-13T09:00:00+09:00",
    )
    assert res_init is None

    # 2) 기한 전 정상 진척(60% -> 72%) -> 이탈 아님(OK)
    res_up = evaluate_rule(
        rule,
        {
            "value": 72.0,
            "previous_value": 60.0,
            "unit": "%",
            "as_of": "2027-03-08",
            "data_origin": "observation_cache",
        },
        as_of_date=date(2027, 3, 10),
        checked_at="2027-03-10T09:00:00+09:00",
    )
    assert res_up is None

    # 3) 기한 전 램프업 역행(60% -> 50%) -> 리스크 이탈(NEGATIVE)
    res_reg = evaluate_rule(
        rule,
        {
            "value": 50.0,
            "previous_value": 60.0,
            "unit": "%",
            "as_of": "2027-03-08",
            "data_origin": "observation_cache",
        },
        as_of_date=date(2027, 3, 10),
        checked_at="2027-03-10T09:00:00+09:00",
    )
    assert res_reg is not None
    assert res_reg.alert_state == "TRIGGERED"
    assert res_reg.details["target_outcome"] == "REGRESSED"
    assert res_reg.details["impact_direction"] == "NEGATIVE"

    # 4) 목표 조기 달성(92% >= 90%) -> 호재 확정(POSITIVE)
    res_hit = evaluate_rule(
        rule,
        {"value": 92.0, "unit": "%", "as_of": "2027-09-01", "data_origin": "observation_cache"},
        as_of_date=date(2027, 9, 5),
        checked_at="2027-09-05T09:00:00+09:00",
    )
    assert res_hit is not None
    assert res_hit.alert_state == "TRIGGERED"
    assert res_hit.polarity == "GOOD"
    assert res_hit.details["target_outcome"] == "ACHIEVED"
    assert res_hit.details["impact_direction"] == "POSITIVE"

    # 5) 기한 도달/경과 후 미달 확정(80% < 90% on 2028-01-05) -> DEADLINE_EXPIRED가 아니라 미달 TRIGGERED(NEGATIVE)
    res_miss = evaluate_rule(
        rule,
        {"value": 80.0, "unit": "%", "as_of": "2027-12-31", "data_origin": "observation_cache"},
        as_of_date=date(2028, 1, 5),
        checked_at="2028-01-05T09:00:00+09:00",
    )
    assert res_miss is not None
    assert res_miss.alert_state == "TRIGGERED"
    assert res_miss.details["target_outcome"] == "MISSED_AT_DEADLINE"
    assert res_miss.details["impact_direction"] == "NEGATIVE"


def test_observation_store_and_collector_mcp_expose_previous_value_and_cycle(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    obs_dir = tmp_path / "observations"
    guide = CollectionGuide(
        query_key="posco_palm_refinery_utilization",
        ticker="047050",
        name="PT.ARC 가동률",
        refresh_cycle="quarterly",
        max_staleness_days=120,
        unit="%",
        instructions="확정 가동률 추출",
    )
    save_collection_guides("047050", [guide], specs_dir=specs_dir, company="포스코인터내셔널")

    record_observation(
        MetricObservation(
            metric_key="posco_palm_refinery_utilization",
            ticker="047050",
            period="2026-Q3",
            as_of="2026-09-15",
            value=60.0,
            unit="%",
            source_ref="broker_report:A.pdf",
            evidence_quote="초기 가동률 60%",
            refresh_cycle="quarterly",
        ),
        observations_dir=obs_dir,
    )
    record_observation(
        MetricObservation(
            metric_key="posco_palm_refinery_utilization",
            ticker="047050",
            period="2026-Q4",
            as_of="2026-12-08",
            value=72.0,
            unit="%",
            source_ref="broker_report:B.pdf",
            evidence_quote="4분기 가동률 72%로 상승",
            refresh_cycle="quarterly",
        ),
        observations_dir=obs_dir,
    )

    lookup = get_latest_observation(
        "047050",
        "posco_palm_refinery_utilization",
        as_of_date="2026-12-13",
        observations_dir=obs_dir,
    )
    assert lookup is not None
    assert lookup.observation.value == 72.0
    assert lookup.previous_observation is not None
    assert lookup.previous_observation.value == 60.0

    resp = query_custom_metric(
        ticker="047050",
        query_key="posco_palm_refinery_utilization",
        as_of_date="2026-12-13",
        company_name="포스코인터내셔널",
        specs_dir=str(specs_dir),
        observations_dir=str(obs_dir),
    )
    assert resp["value"] == 72.0
    assert resp["previous_value"] == 60.0
    assert resp["refresh_cycle"] == "quarterly"
    assert resp["next_refresh_at"] == "2027-03-08"


def test_delta_first_periodic_suppression_updated_badge_and_idempotency(tmp_path: Path) -> None:
    reports_dir = tmp_path / "daily"

    def _day_records(
        *,
        hh_val: float,
        hh_date: str,
        cpo_val: float,
        cpo_date: str,
        arc_val: float,
        arc_date: str,
        arc_prog: float,
    ) -> list[RuleEvaluationRecord]:
        return [
            RuleEvaluationRecord(
                hypothesis_id="posco_hh",
                ticker="047050",
                hypothesis_name="Henry Hub 하한",
                rule_status="AUTO_MONITOR",
                eval_status="OK",
                signal_level="OK",
                eval_mode="NUMERIC",
                provider="market_mcp",
                query_key="natural_gas_futures",
                operator="<",
                observed_value=hh_val,
                target_value=3.5,
                unit="USD/MMBtu",
                buffer_pct=round((hh_val - 3.5) / 3.5 * 100, 1),
                data_as_of=hh_date,
                cadence="daily",
                refresh_cycle="daily",
            ),
            RuleEvaluationRecord(
                hypothesis_id="posco_cpo",
                ticker="047050",
                hypothesis_name="인니팜 CPO 판가",
                rule_status="AUTO_MONITOR",
                eval_status="OK",
                signal_level="WATCH",
                eval_mode="NUMERIC",
                provider="market_mcp",
                query_key="cpo_palm_oil_price",
                operator="<",
                observed_value=cpo_val,
                target_value=1050.0,
                unit="USD/ton",
                buffer_pct=3.6,
                data_as_of=cpo_date,
                cadence="periodic",
                refresh_cycle="monthly",
            ),
            RuleEvaluationRecord(
                hypothesis_id="posco_arc",
                ticker="047050",
                hypothesis_name="PT.ARC 가동률 90% 목표",
                rule_status="AUTO_MONITOR",
                eval_status="OK",
                signal_level="OK",
                eval_mode="NUMERIC",
                provider="collector_agent",
                query_key="posco_palm_refinery_utilization",
                operator="<",
                observed_value=arc_val,
                target_value=90.0,
                unit="%",
                data_as_of=arc_date,
                cadence="periodic",
                refresh_cycle="quarterly",
                next_refresh_at="2027-03-08",
                deadline="2027-12-31",
                target_type="TARGET",
                progress_pct=arc_prog,
            ),
        ]

    # Day 1 (2026-12-12): 초기 브리핑 -> WATCH(CPO) 1건 노출
    r1 = build_briefing_report(
        [TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=_day_records(
            hh_val=3.90, hh_date="2026-12-11",
            cpo_val=1087.0, cpo_date="2026-10-01",
            arc_val=60.0, arc_date="2026-12-08", arc_prog=66.7,
        ))],
        as_of_date="2026-12-12",
        use_llm=False,
    )
    save_daily_briefing(r1, output_dir=reports_dir)
    assert r1.counts.watch == 1
    assert r1.counts.updated == 0

    # Day 2 (2026-12-13): periodic 2건 모두 미갱신, daily(HH)만 3.90 -> 3.97 정상 변동
    prev_for_day2 = load_previous_briefing(reports_dir, before_date="2026-12-13")
    assert prev_for_day2 is not None and prev_for_day2.as_of_date == "2026-12-12"
    r2 = build_briefing_report(
        [TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=_day_records(
            hh_val=3.97, hh_date="2026-12-12",
            cpo_val=1087.0, cpo_date="2026-10-01",
            arc_val=60.0, arc_date="2026-12-08", arc_prog=66.7,
        ))],
        as_of_date="2026-12-13",
        use_llm=False,
        previous_report=prev_for_day2,
    )
    save_daily_briefing(r2, output_dir=reports_dir)
    # 미갱신 periodic WATCH는 Layer 1과 Layer 0 카운트에서 제외 -> 특이사항 없는 정상 종목!
    assert r2.counts.watch == 0
    assert r2.counts.triggered == 0
    assert r2.counts.active_tickers == 0
    assert r2.counts.unchanged_tickers == 1
    assert len(r2.feed_items) == 0
    sec2 = r2.unchanged_tickers[0]
    assert sec2.has_periodic_updates is False
    assert sec2.daily_records[0].delta_text == "+0.07 USD/MMBtu"

    # 당일 재실행 멱등성 확인: 2026-12-13.json이 이미 있어도 before_date="2026-12-13"은 2026-12-12를 읽어야 함
    prev_rerun = load_previous_briefing(reports_dir, before_date="2026-12-13")
    assert prev_rerun is not None and prev_rerun.as_of_date == "2026-12-12"

    # Day 3 (2026-12-14): PT.ARC 가동률 60% -> 72% 신규 갱신 -> UPDATED 배지 & Periodic 아코디언 open!
    prev_for_day3 = load_previous_briefing(reports_dir, before_date="2026-12-14")
    assert prev_for_day3 is not None and prev_for_day3.as_of_date == "2026-12-13"
    r3 = build_briefing_report(
        [TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=_day_records(
            hh_val=3.97, hh_date="2026-12-13",
            cpo_val=1087.0, cpo_date="2026-10-01",
            arc_val=72.0, arc_date="2026-12-14", arc_prog=80.0,
        ))],
        as_of_date="2026-12-14",
        use_llm=False,
        previous_report=prev_for_day3,
    )
    assert r3.counts.updated == 1
    assert r3.counts.watch == 0
    assert [f.badge for f in r3.feed_items] == ["UPDATED"]
    assert "+12.0%p" in r3.feed_items[0].metric_summary
    assert "진척률 80.0%" in r3.feed_items[0].metric_summary
    assert r3.active_tickers[0].has_periodic_updates is True

    html_out = render_daily_briefing_html(r3)
    assert "일간 추적 지표 (Daily)" in html_out
    assert '<details class="periodic-accordion" open>' in html_out
    assert "정기 갱신" in html_out

    md_out = render_daily_briefing_md(r3)
    assert "#### 일간 추적 지표 (Daily)" in md_out
    assert "#### 정기 점검 지표 (Periodic · 신규 갱신 있음)" in md_out


def test_seen_event_ids_prefilters_stage3_and_carries_forward_multiday(tmp_path: Path) -> None:
    rule = AssumptionRule(
        hypothesis_id="posco_marcellus_closing",
        ticker="047050",
        segment="에너지(E&P)",
        type="news",
        name="북미 Marcellus 인수 거래종결",
        asset_name="Marcellus 인수",
        monitoring_context="연내 종결 추적",
        monitoring_method="news_mcp 추적",
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition={"eval_mode": "EVENT", "keywords": ["호주", "ADGSM"]},
        source={"provider": "news_mcp", "query_key": "australia_gas_policy"},
        deadline="2027-12-31",
        status="AUTO_MONITOR",
        evidence_quote="연내 거래종결",
    )
    save_rules("047050", [rule], rules_dir=tmp_path / "rules")

    # Day 1: 기사 1건 노출
    calls = {"count": 0}

    def verifier_day1(r, company, articles, provider) -> EventVerificationDecision:
        calls["count"] += 1
        return EventVerificationDecision(
            triggered=False,
            signal_level="WATCH",
            impact_direction="POSITIVE",
            relevant_indices=[0],
            reason="관련 기사 확인",
            summary="호주 가스 정책 관련 업데이트 확인",
        )

    mon1 = monitor_and_compare(
        ticker="047050",
        rules_dir=tmp_path / "rules",
        history_path=tmp_path / "alerts.json",
        gaps_path=tmp_path / "gaps.jsonl",
        demo_trigger=True,
        use_live_db=False,
        as_of_date=date(2026, 12, 11),
        event_verifier=verifier_day1,
    )
    assert calls["count"] == 1
    assert mon1.rule_records[0].signal_level == "WATCH"
    eid = extract_event_item_id(
        mon1.rule_records[0].matched_items[0],
        ticker="047050",
        hypothesis_id="posco_marcellus_closing",
    )
    assert eid

    rep1 = build_briefing_report(
        [TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=mon1.rule_records)],
        as_of_date="2026-12-11",
        use_llm=False,
    )
    assert eid in rep1.seen_event_ids
    assert rep1.counts.watch == 1

    # Day 2: seen_event_ids를 Stage 3에 전달 -> LLM event_verifier 호출 0회 & 억제
    seen_day2 = extract_previous_seen_event_ids(rep1, as_of_date="2026-12-12")
    assert eid in seen_day2

    def verifier_should_not_run(r, company, articles, provider) -> EventVerificationDecision:
        raise AssertionError("Already-seen articles must be filtered BEFORE LLM event verification")

    mon2 = monitor_and_compare(
        ticker="047050",
        rules_dir=tmp_path / "rules",
        history_path=tmp_path / "alerts.json",
        gaps_path=tmp_path / "gaps.jsonl",
        demo_trigger=True,
        use_live_db=False,
        as_of_date=date(2026, 12, 12),
        event_verifier=verifier_should_not_run,
        seen_event_ids=seen_day2,
    )
    assert mon2.rule_records[0].signal_level == "OK"
    assert mon2.rule_records[0].reason == "all_articles_already_seen"

    rep2 = build_briefing_report(
        [TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=mon2.rule_records)],
        as_of_date="2026-12-12",
        use_llm=False,
        previous_report=rep1,
    )
    # Day 2에 기사가 노출되지 않았더라도 seen_event_ids는 Day 3로 이월되어야 함!
    assert eid in rep2.seen_event_ids
    seen_day3 = extract_previous_seen_event_ids(rep2, as_of_date="2026-12-13")
    assert eid in seen_day3


def test_google_news_rss_retries_429_with_backoff() -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Test Fresh Article</title>
        <link>https://example.com/fresh-1</link>
        <pubDate>Fri, 11 Dec 2026 09:00:00 GMT</pubDate>
        <description>Fresh snippet</description>
      </item>
    </channel></rss>
    """
    attempts = {"n": 0}
    sleeps: list[float] = []

    def flaky_http_get(url: str) -> bytes:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs=None, fp=None)  # type: ignore[arg-type]
        return rss_xml

    res = fetch_google_news_rss(
        ["세넥스", "Senex"],
        as_of_date="2026-12-13",
        lookback_days=7,
        http_get=flaky_http_get,
        sleep_fn=sleeps.append,
    )
    assert attempts["n"] == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 2.0 and sleeps[1] == 4.0
    assert len(res["articles"]) == 1
    assert res["articles"][0]["url"] == "https://example.com/fresh-1"
