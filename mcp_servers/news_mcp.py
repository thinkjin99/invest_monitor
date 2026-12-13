from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP

from mcp_servers.db_readonly import query_articles_from_db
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
) -> dict[str, Any]:
    """Read-only policy & market news lookup with live DB + Google News RSS fallback."""
    if use_live_db and not demo_trigger:
        kws = keywords or [query_key.replace("_", " ")]
        db_res = query_articles_from_db(kws, as_of_date=as_of_date)

        if db_res is not None and not db_res.get("is_stale"):
            return {
                "query_key": query_key,
                "articles": db_res["articles"],
                "as_of": (db_res.get("db_latest_published_at") or "")[:10] or (as_of_date or "2026-12-10"),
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
                if company_name:
                    try:
                        ext = fetch_google_news_rss(kws, company_name=company_name)
                    except TypeError:
                        ext = fetch_google_news_rss(kws)
                else:
                    ext = fetch_google_news_rss(kws)
                return {
                    "query_key": query_key,
                    "articles": ext["articles"],
                    "as_of": as_of_date or "2026-12-10",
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
                    "as_of": db_as_of or (as_of_date or "2026-12-10"),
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
            "as_of": db_as_of or (as_of_date or "2026-12-10"),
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

    # --- 오프라인/시연(Demo/Fixture) 모드 ---
    if query_key == "australia_gas_policy":
        articles = (
            [
                {
                    "title": "호주 정부, 동부 가스 시장 ADGSM 발동 검토 및 호주 가스 가격 상한 연장 논의",
                    "article_id": "au-adgsm-2026-12-10",
                    "published_at": "2026-12-10T07:30:00+10:00",
                    "snippet": "호주 연방정부가 내수 공급 안정을 위해 호주 공급 의무 강화 및 가격 상한 재검토에 착수했다.",
                }
            ]
            if demo_trigger
            else []
        )
        return {
            "query_key": query_key,
            "articles": articles,
            "as_of": as_of_date or "2026-12-10",
            "data_origin": "demo_fixture",
            "source_label": "news_mcp:australia_gas_policy",
        }

    if query_key == "us_section_232_policy":
        articles = (
            [
                {
                    "title": "미국 CBP, Section 232 온쇼어링 관세 면제 및 MIP 집행 세부 지침 발표",
                    "article_id": "us-sec232-2026-12-10",
                    "published_at": "2026-12-10T06:00:00-05:00",
                    "snippet": "미 세관국경보호청(CBP)이 폴리실리콘·웨이퍼 MIP 적용 및 온쇼어링 승인 기업 면제 기준을 공고했다.",
                }
            ]
            if demo_trigger
            else []
        )
        return {
            "query_key": query_key,
            "articles": articles,
            "as_of": as_of_date or "2026-12-10",
            "data_origin": "demo_fixture",
            "source_label": "news_mcp:us_section_232_policy",
        }

    return {
        "query_key": query_key,
        "articles": [],
        "as_of": as_of_date or "2026-12-10",
        "data_origin": "demo_fixture",
        "source_label": f"news_mcp:{query_key}",
    }


if __name__ == "__main__":
    mcp.run()
