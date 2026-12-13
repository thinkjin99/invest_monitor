"""코드 정리 및 실용성·설계 개선 회귀 테스트."""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from engine.briefing_renderer import render_daily_briefing_html, render_daily_briefing_md
from engine.collection_guides import CollectionGuide
from engine.collector_agent import gather_collection_context
from engine.daily_briefing import TickerBriefingInput, build_briefing_report
from engine.monitor_and_compare import _format_agent_observed_value
from engine.schemas import RuleEvaluationRecord
from mcp_servers import dart_mcp as dart_mcp_mod
from mcp_servers import db_readonly
from mcp_servers.external_fetcher import fetch_google_news_rss, fetch_yahoo_macro


def test_news_rss_lookback_filters_stale_and_future_articles() -> None:
    requested_urls: list[str] = []

    def fake_get(url: str) -> bytes:
        requested_urls.append(urllib.parse.unquote(url))
        return b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
            <item><title>old-nov</title><link>http://old</link><pubDate>Tue, 10 Nov 2026 08:00:00 GMT</pubDate><description>stale</description></item>
            <item><title>fresh-dec</title><link>http://fresh</link><pubDate>Fri, 11 Dec 2026 08:00:00 GMT</pubDate><description>recent</description></item>
            <item><title>future-dec</title><link>http://future</link><pubDate>Tue, 15 Dec 2026 08:00:00 GMT</pubDate><description>future</description></item>
        </channel></rss>"""

    res = fetch_google_news_rss(
        ["셰일가스"],
        company_name="포스코인터내셔널",
        as_of_date="2026-12-13",
        lookback_days=7,
        http_get=fake_get,
    )
    titles = [a["title"] for a in res["articles"]]
    assert titles == ["fresh-dec"]
    assert any("when:7d" in u for u in requested_urls)


def test_collector_agent_web_channel_calls_google_news_rss_safely(monkeypatch) -> None:
    captured: dict = {}

    def fake_rss(
        keywords,
        *,
        company_name=None,
        as_of_date=None,
        lookback_days=7,
        max_items=10,
        http_get=None,
    ):
        captured["keywords"] = keywords
        captured["company_name"] = company_name
        captured["as_of_date"] = as_of_date
        captured["lookback_days"] = lookback_days
        captured["max_items"] = max_items
        return {
            "articles": [
                {
                    "title": "PT.ARC 가동률 75% 도달",
                    "published_at": "2026-12-12",
                    "snippet": "확정 가동률 발표",
                    "url": "https://example.com/ptarc",
                }
            ]
        }

    monkeypatch.setattr("engine.collector_agent.fetch_google_news_rss", fake_rss)
    guide = CollectionGuide(
        ticker="047050",
        query_key="posco_palm_refinery_utilization",
        name="PT.ARC 가동률",
        preferred_sources=["web"],
        search_keywords=["PT.ARC", "가동률"],
        instructions="확정 가동률 추출",
    )
    contexts = gather_collection_context(
        guide,
        as_of_date="2026-12-13",
        company_name="포스코인터내셔널",
        enable_external_fetch=True,
    )
    assert len(contexts) == 1
    assert captured["company_name"] == "포스코인터내셔널"
    assert captured["as_of_date"] == "2026-12-13"
    assert captured["max_items"] == 6


def test_format_agent_observed_value_reads_avg_recent_4m_and_latest_value() -> None:
    obs_series = {
        "summary": {
            "avg_recent_4m": 78.456,
            "avg_all": 84.8283,
            "latest_value": 76.1,
        }
    }
    assert _format_agent_observed_value(obs_series) == "4M 78.46 / 12M 84.83"

    obs_latest = {"summary": {"latest_value": 91.234}}
    assert _format_agent_observed_value(obs_latest) == "최근 91.23"


def test_dart_mcp_does_not_fetch_random_opendart_without_corp_code(monkeypatch, tmp_path: Path) -> None:
    # 빈 DB를 연결해 로컬 공시가 없는 상황을 구성
    db_path = tmp_path / "empty.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE dart_filings (filing_id INTEGER PRIMARY KEY, code TEXT, receipt_no TEXT, report_name TEXT, filing_type TEXT, disclosure_datetime TEXT, period_end TEXT, source_url TEXT)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("INVEST_WIKI_DB_PATH", str(db_path))

    called = {"count": 0}

    def should_not_be_called(*args, **kwargs):
        called["count"] += 1
        return {"available": True, "filings": [{"report_nm": "타사 공시", "rcept_no": "999"}]}

    monkeypatch.setattr(dart_mcp_mod, "fetch_opendart_disclosures", should_not_be_called)

    res = dart_mcp_mod.query_dart_disclosure(
        query_key="047050_quarterly_report",
        use_live_db=True,
        demo_trigger=False,
        as_of_date="2026-12-13",
        enable_external_fallback=True,
    )
    assert called["count"] == 0
    assert res["status"] == "DATA_MISSING"


def test_db_readonly_and_yahoo_prevent_lookahead_bias(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "lookahead.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE macro_indicators (macro_indicator_id INTEGER PRIMARY KEY, indicator_name TEXT);
        CREATE TABLE macro_indicator_values (macro_value_id INTEGER PRIMARY KEY, macro_indicator_id INTEGER, data_as_of TEXT, period TEXT, value NUMERIC, unit TEXT);
        CREATE TABLE stock_daily_ohlcv (daily_ohlcv_id INTEGER PRIMARY KEY, code TEXT, trade_date TEXT, close NUMERIC);
        CREATE TABLE dart_filings (filing_id INTEGER PRIMARY KEY, code TEXT, receipt_no TEXT, report_name TEXT, filing_type TEXT, disclosure_datetime TEXT, period_end TEXT, source_url TEXT);
        """
    )
    conn.execute("INSERT INTO macro_indicators VALUES (1, 'USD/KRW')")
    conn.execute("INSERT INTO macro_indicator_values VALUES (1, 1, '2026-11-10', '2026-11-10', 1350.0, 'KRW')")
    conn.execute("INSERT INTO macro_indicator_values VALUES (2, 1, '2026-12-20', '2026-12-20', 1490.0, 'KRW')")
    conn.execute("INSERT INTO stock_daily_ohlcv VALUES (1, '047050', '2026-11-10', 50000)")
    conn.execute("INSERT INTO stock_daily_ohlcv VALUES (2, '047050', '2026-12-20', 99000)")
    conn.execute("INSERT INTO dart_filings VALUES (1, '047050', '202611100001', '3Q 보고서', '정기', '2026-11-10', '2026-09-30', '')")
    conn.execute("INSERT INTO dart_filings VALUES (2, '047050', '202612200002', '미래 공시', '수시', '2026-12-20', '2026-12-31', '')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("INVEST_WIKI_DB_PATH", str(db_path))

    fx = db_readonly.query_macro_indicator_from_db("USD/KRW", as_of_date="2026-11-15", max_staleness_days=14)
    assert fx is not None and fx["value"] == 1350.0

    px = db_readonly.query_stock_price_from_db("047050", as_of_date="2026-11-15", max_staleness_days=14)
    assert px is not None and px["value"] == 50000.0

    filing = db_readonly.query_latest_dart_filing_from_db("047050", as_of_date="2026-11-15")
    assert filing is not None and filing["receipt_no"] == "202611100001"

    # Yahoo unlagged lookahead 차단 검증
    pts = [("2026-11-10", 3.5), ("2026-12-20", 9.9)]
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {},
                    "timestamp": [
                        int(datetime.fromisoformat(f"{d}T12:00:00+00:00").timestamp())
                        for d, _ in pts
                    ],
                    "indicators": {"quote": [{"close": [v for _, v in pts]}]},
                }
            ]
        }
    }
    yahoo = fetch_yahoo_macro(
        "NG=F",
        lag_months=0,
        as_of_date="2026-11-15",
        unit="USD/MMBtu",
        http_get=lambda _u: json.dumps(payload).encode("utf-8"),
    )
    assert yahoo["value"] == 3.5
    assert yahoo["as_of"] == "2026-11-10"


def test_briefing_separates_negative_risk_and_positive_milestone_badges() -> None:
    records = [
        RuleEvaluationRecord(
            hypothesis_id="posco_lng_milestone",
            ticker="047050",
            hypothesis_name="광양 제2 LNG 터미널 준공",
            rule_status="AUTO_MONITOR",
            eval_status="TRIGGERED",
            signal_level="TRIGGERED",
            impact_direction="POSITIVE",
            eval_mode="EVENT",
            data_as_of="2026-12-13",
            summary="광양 제2 LNG 터미널이 준공되었습니다.",
        ),
        RuleEvaluationRecord(
            hypothesis_id="posco_ptarc_util",
            ticker="047050",
            hypothesis_name="PT.ARC 가동률",
            rule_status="AUTO_MONITOR",
            eval_status="TRIGGERED",
            signal_level="TRIGGERED",
            impact_direction="NEGATIVE",
            eval_mode="NUMERIC",
            operator="<",
            observed_value=60.0,
            target_value=90.0,
            unit="%",
            buffer_pct=-33.3,
            data_as_of="2026-12-08",
            summary="가동률 60%로 기준 미달",
        ),
    ]
    report = build_briefing_report(
        [TickerBriefingInput(ticker="047050", company="포스코인터내셔널", rule_records=records)],
        as_of_date="2026-12-13",
        generated_at="2026-12-13T08:00:00+09:00",
        use_llm=False,
    )
    assert report.counts.triggered == 2
    assert report.counts.triggered_negative == 1
    assert report.counts.triggered_positive == 1
    # 리스크 이탈(NEGATIVE)이 호재 확정(POSITIVE)보다 먼저 노출되어야 함
    assert report.feed_items[0].hypothesis_id == "posco_ptarc_util"
    assert report.feed_items[1].hypothesis_id == "posco_lng_milestone"

    html_out = render_daily_briefing_html(report)
    assert "badge-triggered" in html_out
    assert "badge-positive" in html_out
    assert "리스크 이탈" in html_out
    assert "호재 확정" in html_out

    md_out = render_daily_briefing_md(report)
    assert "🔴 리스크 이탈: **1**" in md_out
    assert "🔵 호재 확정: **1**" in md_out
    assert "| 가설 | 기준선 | 현재 관측치 | 전일비 | 여유폭 | 기준일 | 상태 |" in md_out


def test_db_readonly_has_no_hardcoded_personal_home_path() -> None:
    src = Path(db_readonly.__file__).read_text(encoding="utf-8")
    assert "/Users/" not in src
