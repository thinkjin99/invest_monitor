from __future__ import annotations

import logging
from datetime import date
from typing import Any

from fastmcp import FastMCP

from mcp_servers.db_readonly import query_articles_from_db
from mcp_servers.demo_fixtures import get_demo_policy_news
from mcp_servers.external_fetcher import fetch_google_news_rss

logger = logging.getLogger("hr_ax_monitor.news_mcp")

mcp = FastMCP("news_mcp")


@mcp.tool(name="query_policy_news", description="정책 및 규제 관련 최신 뉴스를 읽기 전용으로 조회한다.")
def query_policy_news(
    query_key: str,
    keywords: list[str] | None = None,
    company_name: str | None = None,
    demo_trigger: bool = False,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
    lookback_days: int = 7,
) -> dict[str, Any]:
    """Read-only policy & market news lookup with live DB + Google News RSS fallback."""
    ref_date_str = (as_of_date or date.today().isoformat())[:10]
    if use_live_db and not demo_trigger:
        kws = keywords or [query_key.replace("_", " ")]
        db_res = query_articles_from_db(kws, as_of_date=as_of_date)

        if db_res is not None and not db_res.get("is_stale"):
            return {
                "query_key": query_key,
                "articles": db_res["articles"],
                "as_of": (db_res.get("db_latest_published_at") or "")[:10] or ref_date_str,
                "staleness_days": db_res.get("staleness_days"),
                "is_stale": False,
                "data_origin": "live_db",
                "source_label": f"news_mcp:{query_key} (live:{db_res['db_source']})",
            }

        gap_type = "DB_STALE" if db_res is not None else "DB_MISSING"
        db_as_of = (db_res.get("db_latest_published_at") or "")[:10] if db_res else None
        staleness = db_res.get("staleness_days") if db_res else None

        if enable_external_fallback:
            try:
                try:
                    ext = fetch_google_news_rss(
                        kws,
                        company_name=company_name,
                        as_of_date=ref_date_str,
                        lookback_days=lookback_days,
                    )
                except TypeError:
                    ext = fetch_google_news_rss(kws)
                return {
                    "query_key": query_key,
                    "articles": ext["articles"],
                    "as_of": ref_date_str,
                    "is_stale": False,
                    "data_origin": "external_fallback",
                    "source_label": f"news_mcp:{query_key} (external:{ext['external_source']})",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of or None,
                        "staleness_days": staleness,
                        "external_source": ext["external_source"],
                        "external_success": True,
                        "improvement_note": f"external_articles {gap_type} -> {ext['external_source']} 직접 검색 보충",
                    },
                }
            except Exception as exc:
                logger.warning("External Google News RSS fallback failed for %s: %s", query_key, exc)
                return {
                    "query_key": query_key,
                    "articles": db_res["articles"] if db_res else [],
                    "status": "DATA_MISSING",
                    "as_of": db_as_of or ref_date_str,
                    "data_origin": "none",
                    "source_label": f"news_mcp:{query_key} (fallback_failed)",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of or None,
                        "staleness_days": staleness,
                        "external_source": "google_news_rss",
                        "external_success": False,
                        "improvement_note": f"external_articles {gap_type} 및 Google News RSS 조회 실패: {exc}",
                    },
                }

        return {
            "query_key": query_key,
            "articles": db_res["articles"] if db_res else [],
            "status": "DATA_MISSING",
            "as_of": db_as_of or ref_date_str,
            "data_origin": "none",
            "source_label": f"news_mcp:{query_key} (db_gap)",
            "db_gap": {
                "gap_type": gap_type,
                "db_as_of": db_as_of or None,
                "staleness_days": staleness,
                "external_success": False,
                "improvement_note": f"external_articles {gap_type}, 외부 폴백 비활성",
            },
        }

    return get_demo_policy_news(
        query_key,
        demo_trigger=demo_trigger,
        as_of_date=as_of_date,
    )


if __name__ == "__main__":
    mcp.run()
