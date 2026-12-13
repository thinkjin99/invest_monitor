from pathlib import Path

import pytest

from mcp_servers.dart_mcp import query_dart_disclosure
from mcp_servers.db_readonly import (
    DEFAULT_INVEST_WIKI_DB,
    query_latest_dart_filing_from_db,
    query_latest_wti_from_db,
    query_stock_info_from_db,
)
from mcp_servers.market_mcp import query_market_metric, query_stock_snapshot

pytestmark = pytest.mark.skipif(
    not DEFAULT_INVEST_WIKI_DB.exists(),
    reason="invest_wiki local SQLite DB not present",
)


def test_live_db_readonly_queries() -> None:
    wti = query_latest_wti_from_db(lag_months=4)
    assert wti is not None
    assert wti["value"] > 0

    for ticker in ("047050", "004170", "010060", "000660"):
        stock = query_stock_info_from_db(ticker)
        assert stock is not None
        assert stock["code"] == ticker

        filing = query_latest_dart_filing_from_db(ticker)
        assert filing is not None
        assert len(filing["receipt_no"]) > 0


def test_mcp_tools_use_live_db() -> None:
    wti_obs = query_market_metric(
        query_key="eia_wti_monthly_avg",
        lag_months=4,
        demo_trigger=False,
        use_live_db=True,
    )
    assert "live:" in wti_obs["source_label"]
    assert wti_obs["value"] > 0

    snap = query_stock_snapshot("047050")
    assert snap["found"] is True
    assert snap["name"] == "포스코인터내셔널"

    dart_obs = query_dart_disclosure(
        query_key="047050_quarterly_report",
        demo_trigger=False,
        use_live_db=True,
    )
    assert "live:" in dart_obs["source_label"]
    assert len(dart_obs["filing_rcp_no"]) > 0
