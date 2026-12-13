import json
from datetime import date
from pathlib import Path

from engine.monitor_and_compare import _dispatch_agent_mcp_call, monitor_and_compare
from engine.schemas import AssumptionRule
from engine.storage import save_rules
from mcp_servers.external_fetcher import fetch_yahoo_macro_series
from mcp_servers.market_mcp import query_macro_series, query_stock_series


def test_query_macro_and_stock_series_demo_modes() -> None:
    normal = query_macro_series("eia_wti_monthly_avg", months=12, demo_trigger=False)
    assert normal["data_origin"] == "demo_fixture"
    assert len(normal["series"]) == 12
    assert normal["summary"]["avg_recent_4m"] > normal["summary"]["avg_all"]

    trig = query_macro_series("eia_wti_monthly_avg", months=12, demo_trigger=True)
    assert len(trig["series"]) == 12
    assert trig["summary"]["avg_recent_4m"] < trig["summary"]["avg_all"]

    stock_s = query_stock_series("000660", days=10, demo_trigger=False)
    assert stock_s["data_origin"] == "demo_fixture"
    assert stock_s["summary"]["count"] == 10
    assert stock_s["summary"]["latest_close"] == stock_s["series"][-1]["close"]


def test_fetch_yahoo_macro_series_parses_monthly_averages() -> None:
    # 2026-07 (2 points: 80, 82 -> avg 81.0), 2026-08 (2 points: 70, 74 -> avg 72.0)
    fake_payload = {
        "chart": {
            "result": [
                {
                    "timestamp": [
                        1783036800,  # 2026-07-03
                        1783641600,  # 2026-07-10
                        1785801600,  # 2026-08-04
                        1786406400,  # 2026-08-11
                    ],
                    "indicators": {"quote": [{"close": [80.0, 82.0, 70.0, 74.0]}]},
                }
            ]
        }
    }
    raw = json.dumps(fake_payload).encode("utf-8")
    res = fetch_yahoo_macro_series(
        "CL=F",
        months=12,
        as_of_date="2026-08-31",
        unit="USD/bbl",
        http_get=lambda _url: raw,
    )
    assert res["summary"]["count"] == 2
    assert res["series"][0]["value"] == 81.0
    assert res["series"][1]["value"] == 72.0
    assert res["summary"]["avg_all"] == 76.5


def test_dispatch_agent_mcp_series_tools() -> None:
    macro = _dispatch_agent_mcp_call(
        "query_macro_series",
        {"query_key": "eia_wti_monthly_avg", "months": 12},
        demo_trigger=True,
        use_live_db=False,
    )
    assert macro["summary"]["avg_recent_4m"] < macro["summary"]["avg_all"]

    stock = _dispatch_agent_mcp_call(
        "query_stock_series",
        {"ticker": "004170", "days": 5},
        demo_trigger=False,
        use_live_db=False,
    )
    assert stock["summary"]["count"] == 5


def test_hybrid_2track_routing_and_agent_fail_safe_needs_check(
    tmp_path: Path, monkeypatch
) -> None:
    """DETERMINISTIC은 코드로 판정되고, AGENT는 키 부재 시 침묵 OK 대신 NEEDS_CHECK로 강등된다."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("FLASH_KEY", raising=False)
    monkeypatch.delenv("flash_key", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"

    det_rule = AssumptionRule(
        hypothesis_id="det_wti",
        ticker="047050",
        segment="세넥스",
        type="asset",
        name="WTI 단순 기준선",
        asset_name="WTI",
        monitoring_context="단순 수치 비교",
        monitoring_method="WTI < 83.1",
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.1, "unit": "USD/bbl", "lag_months": 4},
        source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="원문",
    )
    agent_rule = AssumptionRule(
        hypothesis_id="agent_wti_12m",
        ticker="047050",
        segment="미얀마",
        type="asset",
        name="WTI 4개월 vs 12개월 평균",
        asset_name="WTI 12개월 시계열",
        monitoring_context="복합 추세 비교",
        monitoring_method="최근 4개월 평균 < 12개월 평균이면 경고",
        execution_mode="AGENT",
        polarity="BAD",
        severity="MEDIUM",
        condition={},
        source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="원문",
    )
    expired_agent = agent_rule.model_copy(
        update={"hypothesis_id": "agent_expired", "deadline": "2026-12-01"}
    )

    save_rules("047050", [det_rule, agent_rule, expired_agent], rules_dir=rules_dir)

    res = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        demo_trigger=False,
        use_live_db=False,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T09:00:00+09:00",
    )

    assert res.mode == "hybrid_2track"
    by_id = {r.hypothesis_id: r for r in res.rule_records}
    assert by_id["det_wti"].eval_status == "OK"
    assert by_id["agent_wti_12m"].eval_status == "NEEDS_CHECK"
    assert by_id["agent_expired"].eval_status == "DEADLINE_EXPIRED"
