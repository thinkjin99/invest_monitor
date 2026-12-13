from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from engine.eval_golden_set import _conditions_match, evaluate_ticker_against_golden_set
from engine.extract_assumptions import extract_assumptions, extract_text_from_bytes
from engine.gap_tracker import load_db_gaps
from engine.monitor_and_compare import evaluate_rule, monitor_and_compare
from engine.schemas import AssumptionRule, AssumptionRuleSet
from engine.storage import compute_alert_hash, load_rules, save_rules, send_alert
from mcp_servers import market_mcp as market_mcp_mod
from mcp_servers import news_mcp as news_mcp_mod
from mcp_servers.db_readonly import (
    DEFAULT_INVEST_WIKI_DB,
    query_articles_from_db,
    query_latest_wti_from_db,
    query_macro_indicator_from_db,
)
from mcp_servers.external_fetcher import fetch_google_news_rss, fetch_yahoo_macro


def _make_yahoo_chart_bytes(points: list[tuple[str, float]]) -> bytes:
    from datetime import datetime, timezone

    timestamps = [
        int(datetime.fromisoformat(f"{d}T12:00:00+00:00").timestamp())
        for d, _ in points
    ]
    closes = [v for _, v in points]
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketPrice": closes[-1] if closes else None},
                    "timestamp": timestamps,
                    "indicators": {"quote": [{"close": closes}]},
                }
            ]
        }
    }
    return json.dumps(payload).encode("utf-8")


def _create_temp_financial_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE macro_indicators (
            macro_indicator_id INTEGER PRIMARY KEY,
            indicator_name TEXT NOT NULL
        );
        CREATE TABLE macro_indicator_values (
            macro_value_id INTEGER PRIMARY KEY,
            macro_indicator_id INTEGER NOT NULL,
            data_as_of TEXT NOT NULL,
            period TEXT NOT NULL,
            value NUMERIC,
            unit TEXT
        );
        CREATE TABLE external_articles (
            article_id INTEGER PRIMARY KEY,
            title TEXT,
            url TEXT,
            publisher TEXT,
            published_at TEXT,
            body_excerpt TEXT,
            body_text TEXT
        );
        CREATE TABLE stock_daily_ohlcv (
            daily_ohlcv_id INTEGER PRIMARY KEY,
            code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            close NUMERIC
        );
        CREATE TABLE dart_filings (
            filing_id INTEGER PRIMARY KEY,
            code TEXT NOT NULL,
            receipt_no TEXT NOT NULL,
            report_name TEXT NOT NULL,
            filing_type TEXT,
            disclosure_datetime TEXT,
            period_end TEXT,
            source_url TEXT
        );
        """
    )
    conn.execute("INSERT INTO macro_indicators VALUES (1, 'WTI Crude Oil Futures')")
    conn.execute("INSERT INTO macro_indicators VALUES (2, 'USD/KRW')")

    # 2026-08 하루 2건씩 총 4건 (평균 = (80 + 82 + 84 + 86) / 4 = 83.0)
    # 2026-07 2건 (평균 = 75.0)
    wti_rows = [
        ("2026-08-04T15:00:00+09:00", "2026-08-04", 80.0, "usd_per_barrel"),
        ("2026-08-04T07:30:00+09:00", "2026-08-04", 82.0, "usd_per_barrel"),
        ("2026-08-03T15:00:00+09:00", "2026-08-03", 84.0, "usd_per_barrel"),
        ("2026-08-03T07:30:00+09:00", "2026-08-03", 86.0, "usd_per_barrel"),
        ("2026-07-31T15:00:00+09:00", "2026-07-31", 74.0, "usd_per_barrel"),
        ("2026-07-30T15:00:00+09:00", "2026-07-30", 76.0, "usd_per_barrel"),
    ]
    for idx, (as_of, period, val, unit) in enumerate(wti_rows, start=1):
        conn.execute(
            "INSERT INTO macro_indicator_values VALUES (?, 1, ?, ?, ?, ?)",
            (idx, as_of, period, val, unit),
        )

    # USD/KRW는 2026-08-04까지만 있음 (2026-12-11 기준 stale)
    conn.execute(
        "INSERT INTO macro_indicator_values VALUES (100, 2, '2026-08-04T07:30:00+09:00', '2026-08-03', 1370.0, 'krw_per_usd')"
    )
    conn.execute(
        "INSERT INTO external_articles VALUES (1, '옛날 기사', 'https://example.com/1', 'test', '2026-08-01T09:00:00+09:00', '과거 뉴스', '과거 뉴스 본문')"
    )
    conn.execute(
        "INSERT INTO dart_filings VALUES (1, '047050', '20261114000001', '분기보고서 (2026.09)', '정기공시', '2026-11-14T16:00:00+09:00', '2026-09-30', 'https://dart.fss.or.kr')"
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# 1. 리서치 -> JSON 파싱 품질 게이트 & 채점기 테스트
# ---------------------------------------------------------------------------


def test_extract_injects_catalog_existing_rules_and_enforces_quality_gate(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"

    existing = AssumptionRule(
        hypothesis_id="existing_wti_rule",
        ticker="047050",
        segment="세넥스",
        type="asset",
        name="기존 WTI 가설",
        monitoring_context="기존 맥락",
        polarity="BAD",
        severity="MEDIUM",
        condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 80.0, "unit": "USD/bbl"},
        source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="기존 근거",
    )
    save_rules("047050", [existing], rules_dir=rules_dir)

    captured_prompts: list[str] = []

    def flawed_llm_mock(
        report_text: str,
        ticker: str,
        image_paths: list[Path] | None,
        system_prompt: str,
    ) -> AssumptionRuleSet:
        captured_prompts.append(system_prompt)
        return AssumptionRuleSet(
            ticker=ticker,
            assumptions=[
                # 1) NUMERIC인데 target_value가 누락됨 -> NEEDS_THRESHOLD로 강제 보정되어야 함
                AssumptionRule(
                    hypothesis_id="broken_numeric",
                    ticker="WRONG_TICKER",
                    segment="가스",
                    type="fundamental",
                    name="임계치 누락 가설",
                    monitoring_context="수치 미기재",
                    polarity="BAD",
                    severity="HIGH",
                    condition={"eval_mode": "NUMERIC", "operator": "<"},
                    source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
                    deadline="2026-12-31",
                    status="AUTO_MONITOR",
                    evidence_quote="판매량이 감소할 수 있음",
                ),
                # 2) 미등록 query_key를 임의로 지어냄 -> require_registered_source=True 시 NO_SOURCE 보정
                AssumptionRule(
                    hypothesis_id="hallucinated_source",
                    ticker=ticker,
                    segment="가스",
                    type="fundamental",
                    name="미지원 출처 가설",
                    monitoring_context="임의 키 생성",
                    polarity="BAD",
                    severity="MEDIUM",
                    condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 10.0, "unit": "%"},
                    source={"provider": "market_mcp", "query_key": "made_up_internal_kpi"},
                    deadline="2026-12-31",
                    status="AUTO_MONITOR",
                    evidence_quote="내부 지표 10% 미만",
                ),
                # 3) EVENT인데 keywords가 비어있음 -> NEEDS_THRESHOLD 보정
                AssumptionRule(
                    hypothesis_id="empty_event_keywords",
                    ticker=ticker,
                    segment="규제",
                    type="news",
                    name="키워드 누락 이벤트",
                    monitoring_context="키워드 없음",
                    polarity="BAD",
                    severity="LOW",
                    condition={"eval_mode": "EVENT", "keywords": []},
                    source={"provider": "news_mcp", "query_key": "australia_gas_policy"},
                    deadline="2026-12-31",
                    status="AUTO_MONITOR",
                    evidence_quote="규제 우려",
                ),
            ],
        )

    res = extract_assumptions(
        report_text="샘플 리서치 본문",
        ticker="047050",
        rules_dir=rules_dir,
        extractor=flawed_llm_mock,
        require_registered_source=True,
    )

    assert "DATA SOURCE CATALOG" in captured_prompts[0]
    assert "eia_wti_monthly_avg" in captured_prompts[0]
    assert "existing_wti_rule" in captured_prompts[0]

    by_id = {r.hypothesis_id: r for r in res.rule_set.assumptions}
    assert by_id["broken_numeric"].ticker == "047050"
    assert by_id["broken_numeric"].status == "NEEDS_THRESHOLD"
    assert by_id["hallucinated_source"].status == "NO_SOURCE"
    assert by_id["empty_event_keywords"].status == "NEEDS_THRESHOLD"
    assert len(res.quality_gate_adjustments) == 3


def test_extract_text_from_bytes_handles_cp949_and_empty_inputs() -> None:
    korean_text = "삼성전자 HBM3E 수율 80% 이상 유지"
    cp949_bytes = korean_text.encode("cp949")
    assert extract_text_from_bytes("report.txt", cp949_bytes) == korean_text

    with pytest.raises(ValueError, match="비어"):
        extract_text_from_bytes("empty.md", b"   \n")


def test_eval_golden_set_strict_condition_and_fuzzy_id_matching(tmp_path: Path) -> None:
    # _conditions_match가 unit / lag_months / EVENT keyword 불일치를 정확히 잡아내는지 검증
    exp_num = {"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.1, "unit": "USD/bbl", "lag_months": 4}
    assert _conditions_match(exp_num, {**exp_num}) is True
    assert _conditions_match(exp_num, {**exp_num, "unit": "KRW"}) is False
    assert _conditions_match(exp_num, {**exp_num, "lag_months": 1}) is False

    exp_evt = {"eval_mode": "EVENT", "keywords": ["ADGSM", "호주 가스 가격 상한"]}
    assert _conditions_match(exp_evt, {"eval_mode": "EVENT", "keywords": ["ADGSM"]}) is True
    assert _conditions_match(exp_evt, {"eval_mode": "EVENT", "keywords": ["완전다른키워드"]}) is False

    golden = [
        AssumptionRule(
            hypothesis_id="expected_wti_id",
            ticker="047050",
            segment="세넥스",
            type="asset",
            name="WTI 4개월 시차",
            monitoring_context="시차",
            polarity="BAD",
            severity="MEDIUM",
            condition=exp_num,
            source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="4개월 시차 WTI $83.1/bbl",
        )
    ]

    def renamed_id_extractor(report_text, ticker, image_paths, system_prompt):
        return AssumptionRuleSet(
            ticker=ticker,
            assumptions=[golden[0].model_copy(update={"hypothesis_id": "llm_generated_wti_id"})],
        )

    score = evaluate_ticker_against_golden_set(
        ticker="047050",
        golden_rules=golden,
        report_text="dummy",
        rules_dir=tmp_path / "rules",
        extractor=renamed_id_extractor,
    )
    assert score.matched_count == 1
    assert score.exact_id_match_count == 0
    assert score.condition_accuracy == 1.0
    assert score.source_accuracy == 1.0


# ---------------------------------------------------------------------------
# 2. JSON -> 모니터링 (DB-First 월평균 집계 + 외부 Fallback + DB Gap 기록 + NEEDS_CHECK)
# ---------------------------------------------------------------------------


def test_db_readonly_monthly_lag_aggregation_and_staleness(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "financial_agent.db"
    _create_temp_financial_db(db_path)
    monkeypatch.setenv("INVEST_WIKI_DB_PATH", str(db_path))

    # 2026-12-11 기준 lag_months=4 -> 정확히 2026-08 월평균(83.0)이어야 함 (단순 rows[4]의 74.0이 아님!)
    wti = query_latest_wti_from_db(lag_months=4, as_of_date="2026-12-11")
    assert wti is not None
    assert wti["reference_period"] == "2026-08"
    assert wti["value"] == 83.0
    assert wti["sample_count"] == 4
    assert wti["is_stale"] is False

    # lag_months=2 -> 2026-10 요청 시 DB에 2026-08까지만 있으므로 is_stale=True
    wti_missing_month = query_latest_wti_from_db(lag_months=2, as_of_date="2026-12-11")
    assert wti_missing_month is not None
    assert wti_missing_month["is_stale"] is True
    assert "target_month_missing:2026-10" in wti_missing_month["staleness_reason"]

    # USD/KRW unlagged -> 2026-08-04 데이터이므로 2026-12-11 기준 stale
    fx = query_macro_indicator_from_db("USD/KRW", lag_months=0, as_of_date="2026-12-11", max_staleness_days=7)
    assert fx is not None
    assert fx["is_stale"] is True
    assert fx["staleness_days"] > 100

    # external_articles -> 2026-08-01까지만 있으므로 2026-12-11 기준 stale
    news = query_articles_from_db(["옛날"], as_of_date="2026-12-11", max_staleness_days=14)
    assert news is not None
    assert news["is_stale"] is True


def test_monitoring_db_stale_and_missing_trigger_external_fallback_and_log_gaps(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "financial_agent.db"
    _create_temp_financial_db(db_path)
    monkeypatch.setenv("INVEST_WIKI_DB_PATH", str(db_path))

    # Yahoo Finance / Google News RSS 외부 호출 목 주입
    def mock_yahoo_macro(symbol: str, *, lag_months: int = 0, as_of_date=None, unit: str = ""):
        if symbol == "AUDKRW=X":
            return {
                "value": 910.5,  # < 917 트리거!
                "unit": "KRW",
                "as_of": "2026-12-11",
                "reference_period": "2026-12-11",
                "external_source": "yahoo_finance:AUDKRW=X",
            }
        if symbol == "KRW=X":
            return {
                "value": 1410.0,  # < 1450 미트리거 (OK)
                "unit": "KRW",
                "as_of": "2026-12-11",
                "reference_period": "2026-12-11",
                "external_source": "yahoo_finance:KRW=X",
            }
        raise ValueError(f"unexpected symbol: {symbol}")

    def mock_google_news(keywords: list[str], *, max_items: int = 10):
        return {
            "articles": [
                {
                    "article_id": "gnews-1",
                    "title": "호주 연방정부 ADGSM 발동 및 가스 가격 상한 검토",
                    "url": "https://news.example/adgsm",
                    "published_at": "2026-12-11",
                    "snippet": "호주 가스 가격 상한 연장 논의",
                }
            ],
            "external_source": "google_news_rss",
        }

    monkeypatch.setattr(market_mcp_mod, "fetch_yahoo_macro", mock_yahoo_macro)
    monkeypatch.setattr(news_mcp_mod, "fetch_google_news_rss", mock_google_news)

    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    gaps_path = tmp_path / "logs" / "db_gaps.jsonl"

    rules = [
        # 1) DB Hit (2026-08 WTI 월평균=83.0, 기준 < 83.1 -> TRIGGERED via live_db)
        AssumptionRule(
            hypothesis_id="wti_4m_lag",
            ticker="047050",
            segment="세넥스",
            type="asset",
            name="WTI 4개월 시차 하회",
            monitoring_context="2026-08 월평균 83.0 < 83.1",
            polarity="BAD",
            severity="MEDIUM",
            condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.1, "unit": "USD/bbl", "lag_months": 4},
            source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="WTI $83.1/bbl 하회",
        ),
        # 2) DB Missing (AUD/KRW) -> External Fallback (910.5 < 917 -> TRIGGERED + DB_MISSING gap)
        AssumptionRule(
            hypothesis_id="aud_krw_floor",
            ticker="047050",
            segment="세넥스",
            type="asset",
            name="AUD/KRW 방어선",
            monitoring_context="917원 미만",
            polarity="BAD",
            severity="MEDIUM",
            condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 917.0, "unit": "KRW"},
            source={"provider": "market_mcp", "query_key": "fx_aud_krw"},
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="AUD/KRW 917원 미만",
        ),
        # 3) DB Stale (USD/KRW 2026-08-04) -> External Fallback (1410.0 >= 1450 False -> OK + DB_STALE gap)
        AssumptionRule(
            hypothesis_id="usd_krw_spike",
            ticker="047050",
            segment="환율",
            type="asset",
            name="원달러 1450원 돌파",
            monitoring_context="1450원 이상 여부",
            polarity="BAD",
            severity="LOW",
            condition={"eval_mode": "NUMERIC", "operator": ">=", "target_value": 1450.0, "unit": "KRW"},
            source={"provider": "market_mcp", "query_key": "fx_usd_krw"},
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="USD/KRW 1450원 이상",
        ),
        # 4) News DB Stale -> Google News RSS Fallback -> TRIGGERED + DB_STALE gap
        AssumptionRule(
            hypothesis_id="aus_gas_policy",
            ticker="047050",
            segment="정책",
            type="news",
            name="호주 가스 규제",
            monitoring_context="ADGSM 뉴스 감시",
            polarity="BAD",
            severity="HIGH",
            condition={"eval_mode": "EVENT", "keywords": ["ADGSM", "호주 가스 가격 상한"]},
            source={"provider": "news_mcp", "query_key": "australia_gas_policy"},
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="ADGSM 발동 우려",
        ),
        # 5) DART 공시는 있으나 수치 추출 미구현 -> NEEDS_CHECK + DB_VALUE_UNEXTRACTED gap
        AssumptionRule(
            hypothesis_id="dart_op_target",
            ticker="047050",
            segment="공시",
            type="disclosure",
            name="4Q 영업이익 418억 확인",
            monitoring_context="공시 실적 확인",
            polarity="GOOD",
            severity="HIGH",
            condition={"eval_mode": "NUMERIC", "operator": ">=", "target_value": 418.0, "unit": "억원"},
            source={"provider": "dart_mcp", "query_key": "047050_quarterly_report"},
            deadline="2027-02-15",
            status="AUTO_MONITOR",
            evidence_quote="영업이익 418억원 달성",
        ),
        # 6) 미지원 query_key -> 가짜 100.0 대신 NEEDS_CHECK + UNSUPPORTED_QUERY gap
        AssumptionRule(
            hypothesis_id="unknown_metric_rule",
            ticker="047050",
            segment="기타",
            type="fundamental",
            name="미지원 지표",
            monitoring_context="미등록 키 방어 검증",
            polarity="BAD",
            severity="LOW",
            condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 50.0, "unit": "%"},
            source={"provider": "market_mcp", "query_key": "nonexistent_indicator_key"},
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="미지원 지표 50% 미만",
        ),
    ]
    save_rules("047050", rules, rules_dir=rules_dir)

    run_res = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        gaps_path=gaps_path,
        use_live_db=True,
        demo_trigger=False,
        as_of_date=date(2026, 12, 11),
        checked_at="2026-12-11T09:00:00+09:00",
    )

    records_by_id = {r.hypothesis_id: r for r in run_res.rule_records}
    assert records_by_id["wti_4m_lag"].eval_status == "TRIGGERED"
    assert records_by_id["wti_4m_lag"].data_origin == "live_db"
    assert records_by_id["wti_4m_lag"].observed_value == 83.0

    assert records_by_id["aud_krw_floor"].eval_status == "TRIGGERED"
    assert records_by_id["aud_krw_floor"].data_origin == "external_fallback"

    assert records_by_id["usd_krw_spike"].eval_status == "OK"
    assert records_by_id["usd_krw_spike"].data_origin == "external_fallback"

    assert records_by_id["aus_gas_policy"].eval_status == "TRIGGERED"
    assert records_by_id["aus_gas_policy"].data_origin == "external_fallback"

    assert records_by_id["dart_op_target"].eval_status == "NEEDS_CHECK"
    assert records_by_id["unknown_metric_rule"].eval_status == "NEEDS_CHECK"

    persisted_gaps = load_db_gaps(gaps_path)
    gaps_by_hid = {g.hypothesis_id: g for g in persisted_gaps}
    assert "wti_4m_lag" not in gaps_by_hid  # live DB fresh hit -> gap 없음
    assert gaps_by_hid["aud_krw_floor"].gap_type == "DB_MISSING"
    assert gaps_by_hid["aud_krw_floor"].external_success is True
    assert gaps_by_hid["usd_krw_spike"].gap_type == "DB_STALE"
    assert gaps_by_hid["usd_krw_spike"].external_success is True
    assert gaps_by_hid["aus_gas_policy"].gap_type == "DB_STALE"
    assert gaps_by_hid["dart_op_target"].gap_type == "DB_VALUE_UNEXTRACTED"
    assert gaps_by_hid["unknown_metric_rule"].gap_type == "UNSUPPORTED_QUERY"


def test_external_fetcher_parses_yahoo_and_google_rss_payloads() -> None:
    yahoo_bytes = _make_yahoo_chart_bytes(
        [
            ("2026-08-05", 80.0),
            ("2026-08-15", 84.0),
            ("2026-12-10", 72.0),
        ]
    )
    lagged = fetch_yahoo_macro(
        "CL=F",
        lag_months=4,
        as_of_date="2026-12-11",
        unit="USD/bbl",
        http_get=lambda _url: yahoo_bytes,
    )
    assert lagged["reference_period"] == "2026-08"
    assert lagged["value"] == 82.0

    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>ADGSM policy update</title>
        <link>https://news.example/1</link>
        <pubDate>Fri, 11 Dec 2026 00:00:00 GMT</pubDate>
        <description>Australia gas cap review</description>
      </item>
    </channel></rss>"""
    news = fetch_google_news_rss(["ADGSM"], http_get=lambda _url: rss_xml)
    assert len(news["articles"]) == 1
    assert news["articles"][0]["title"] == "ADGSM policy update"


def test_alert_dedup_ignores_minor_numeric_jitter_same_day(tmp_path: Path) -> None:
    history_path = tmp_path / "alerts" / "history.json"
    rule = AssumptionRule(
        hypothesis_id="jitter_test",
        ticker="047050",
        segment="환율",
        type="asset",
        name="AUD/KRW 방어선",
        monitoring_context="917 미만",
        polarity="BAD",
        severity="MEDIUM",
        condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 917.0, "unit": "KRW"},
        source={"provider": "market_mcp", "query_key": "fx_aud_krw"},
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="917원 미만",
    )
    a1 = evaluate_rule(rule, {"value": 912.1, "unit": "KRW"}, as_of_date=date(2026, 12, 11), checked_at="2026-12-11T09:00:00+09:00")
    a2 = evaluate_rule(rule, {"value": 911.8, "unit": "KRW"}, as_of_date=date(2026, 12, 11), checked_at="2026-12-11T15:00:00+09:00")
    assert a1 is not None and a2 is not None
    assert compute_alert_hash(a1) == compute_alert_hash(a2)

    assert send_alert(a1, history_path=history_path).sent is True
    assert send_alert(a2, history_path=history_path).duplicate_blocked is True


@pytest.mark.skipif(
    not DEFAULT_INVEST_WIKI_DB.exists(),
    reason="invest_wiki local SQLite DB not present",
)
def test_live_db_wti_lag_returns_exact_august_monthly_average() -> None:
    res = query_latest_wti_from_db(lag_months=4, as_of_date="2026-12-11")
    assert res is not None
    assert res["reference_period"] == "2026-08"
    assert res["is_stale"] is False
    assert res["sample_count"] > 1


@pytest.mark.skipif(
    not DEFAULT_INVEST_WIKI_DB.exists(),
    reason="invest_wiki local SQLite DB not present",
)
def test_core_e2e_research_to_json_to_live_db_monitor(tmp_path: Path, monkeypatch) -> None:
    """실제 리서치 샘플 -> JSON 파싱 -> 실DB 우선 조회 + 외부 Fallback + DB 개선 로그까지 E2E 검증."""
    sample_path = Path(__file__).parent / "fixtures" / "senex_report_sample.md"
    report_text = sample_path.read_text(encoding="utf-8")
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    gaps_path = tmp_path / "logs" / "db_gaps.jsonl"

    # 외부 Yahoo 호출만 결정론적 목으로 고정 (DB 조회는 실제 financial_agent.db 사용)
    monkeypatch.setattr(
        market_mcp_mod,
        "fetch_yahoo_macro",
        lambda symbol, **kwargs: {
            "value": 925.0,
            "unit": "KRW",
            "as_of": "2026-12-11",
            "reference_period": "2026-12-11",
            "external_source": f"yahoo_finance:{symbol}",
        },
    )

    ext_res = extract_assumptions(
        report_text=report_text,
        ticker="047050",
        rules_dir=rules_dir,
        prefer_llm=False,
    )
    assert ext_res.upsert.total == 6

    mon_res = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        gaps_path=gaps_path,
        use_live_db=True,
        demo_trigger=False,
        as_of_date=date(2026, 12, 11),
        checked_at="2026-12-11T09:00:00+09:00",
    )

    assert mon_res.evaluated_rules == 5
    assert mon_res.skipped_rules == 1
    by_id = {r.hypothesis_id: r for r in mon_res.rule_records}

    # WTI 4개월 시차(2026-08)는 실DB에서 직접 조회됨
    assert by_id["senex_lagged_wti_floor"].data_origin == "live_db"
    assert by_id["senex_lagged_wti_floor"].eval_status in {"OK", "TRIGGERED"}

    # AUD/KRW는 실DB에 없으므로 external_fallback으로 보충 + DB_MISSING 로그 기록
    assert by_id["senex_aud_krw_exchange_rate"].data_origin == "external_fallback"
    assert by_id["senex_aud_krw_exchange_rate"].eval_status == "OK"

    # 판매량/단위비용/DART 수치는 실DB 부재로 가짜 정상 대신 NEEDS_CHECK 생성
    assert by_id["senex_4q26_sales_volume"].eval_status == "NEEDS_CHECK"
    assert by_id["senex_krw_unit_cost_cap"].eval_status == "NEEDS_CHECK"
    assert by_id["senex_4q26_operating_profit_target"].eval_status == "NEEDS_CHECK"

    gaps = load_db_gaps(gaps_path)
    gap_types = {g.hypothesis_id: g.gap_type for g in gaps}
    assert gap_types["senex_aud_krw_exchange_rate"] == "DB_MISSING"
    assert gap_types["senex_4q26_operating_profit_target"] in {"DB_STALE", "DB_VALUE_UNEXTRACTED"}
