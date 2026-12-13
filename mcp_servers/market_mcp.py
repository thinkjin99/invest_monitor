from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP

from engine.catalog import lookup_source_spec
from mcp_servers.db_readonly import (
    query_latest_wti_from_db,
    query_macro_indicator_from_db,
    query_macro_series_from_db,
    query_stock_info_from_db,
    query_stock_price_from_db,
    query_stock_series_from_db,
)
from mcp_servers.demo_fixtures import (
    get_demo_macro_series,
    get_demo_market_metric,
    get_demo_stock_series,
)
from mcp_servers.external_fetcher import (
    fetch_fred_series,
    fetch_yahoo_kr_stock,
    fetch_yahoo_kr_stock_series,
    fetch_yahoo_macro,
    fetch_yahoo_macro_series,
)

logger = logging.getLogger("hr_ax_monitor.market_mcp")

mcp = FastMCP("market_mcp")


@mcp.tool(name="query_market_metric", description="사내 DB 및 외부 시장/펀더멘털 지표를 읽기 전용으로 조회한다.")
def query_market_metric(
    query_key: str,
    lag_months: int = 0,
    demo_trigger: bool = False,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
) -> dict[str, Any]:
    """Read-only market & fundamental metric lookup with DB-first + external fallback."""
    if use_live_db and not demo_trigger:
        spec = lookup_source_spec("market_mcp", query_key)
        if spec is None:
            return {
                "query_key": query_key,
                "value": None,
                "unit": "",
                "status": "UNSUPPORTED_QUERY",
                "data_origin": "none",
                "source_label": f"market_mcp:{query_key} (unsupported)",
                "db_gap": {
                    "gap_type": "UNSUPPORTED_QUERY",
                    "improvement_note": f"카탈로그 미등록 query_key '{query_key}' — DB/외부 어댑터 매핑 필요",
                },
            }

        if spec.demo_only:
            return {
                "query_key": query_key,
                "value": None,
                "unit": spec.unit,
                "status": "DATA_MISSING",
                "data_origin": "none",
                "source_label": f"market_mcp:{query_key} (missing_in_db)",
                "db_gap": {
                    "gap_type": "DB_MISSING",
                    "improvement_note": f"'{query_key}'({spec.description})는 사내 DB 및 공개 외부 수집원이 미구축됨",
                },
            }

        # 1) 국내 주식 종가 조회
        if spec.query_key == "stock_close_price":
            ticker = query_key.removesuffix("_close_price")
            db_res = query_stock_price_from_db(
                ticker,
                as_of_date=as_of_date,
                max_staleness_days=spec.max_staleness_days,
            )
            if db_res is not None and not db_res.get("is_stale"):
                return {
                    "query_key": query_key,
                    "value": db_res["value"],
                    "unit": spec.unit,
                    "as_of": db_res["as_of"],
                    "staleness_days": db_res["staleness_days"],
                    "is_stale": False,
                    "data_origin": "live_db",
                    "source_label": f"market_mcp:{query_key} (live:{db_res['db_source']})",
                }

            gap_type = "DB_STALE" if db_res is not None else "DB_MISSING"
            db_as_of = db_res["as_of"] if db_res is not None else None
            staleness = db_res.get("staleness_days") if db_res is not None else None
            if enable_external_fallback and ticker.isdigit() and len(ticker) == 6:
                try:
                    ext = fetch_yahoo_kr_stock(ticker, as_of_date=as_of_date)
                    return {
                        "query_key": query_key,
                        "value": ext["value"],
                        "unit": spec.unit,
                        "as_of": ext["as_of"],
                        "is_stale": False,
                        "data_origin": "external_fallback",
                        "source_label": f"market_mcp:{query_key} (external:{ext['external_source']})",
                        "db_gap": {
                            "gap_type": gap_type,
                            "db_as_of": db_as_of,
                            "staleness_days": staleness,
                            "external_source": ext["external_source"],
                            "external_success": True,
                            "improvement_note": f"stock_daily_ohlcv '{ticker}' {gap_type} -> {ext['external_source']} 보충 조회",
                        },
                    }
                except Exception as exc:
                    logger.warning("External stock fallback failed for %s: %s", ticker, exc)

            return {
                "query_key": query_key,
                "value": None,
                "unit": spec.unit,
                "status": "DATA_MISSING",
                "data_origin": "none",
                "source_label": f"market_mcp:{query_key} (missing)",
                "db_gap": {
                    "gap_type": gap_type,
                    "db_as_of": db_as_of,
                    "staleness_days": staleness,
                    "external_success": False,
                    "improvement_note": f"stock_daily_ohlcv '{ticker}' {gap_type} 및 외부 조회 실패",
                },
            }

        # 2) 거시/환율/원자재 지표 조회 (DB 우선 -> 노후화/부재 시 Yahoo Finance Fallback)
        db_res = None
        if spec.db_indicator_name:
            if query_key == "eia_wti_monthly_avg":
                db_res = query_latest_wti_from_db(lag_months=lag_months, as_of_date=as_of_date)
            else:
                db_res = query_macro_indicator_from_db(
                    spec.db_indicator_name,
                    lag_months=lag_months,
                    as_of_date=as_of_date,
                    max_staleness_days=spec.max_staleness_days,
                )

        if db_res is not None and not db_res.get("is_stale"):
            return {
                "query_key": query_key,
                "value": db_res["value"],
                "unit": spec.unit or db_res["unit"],
                "lag_months": lag_months,
                "reference_period": db_res.get("reference_period"),
                "as_of": db_res["as_of"],
                "staleness_days": db_res.get("staleness_days"),
                "is_stale": False,
                "data_origin": "live_db",
                "source_label": f"market_mcp:{query_key} (live:{db_res['db_source']})",
            }

        gap_type = "DB_STALE" if db_res is not None else "DB_MISSING"
        db_as_of = db_res["as_of"] if db_res is not None else None
        staleness = db_res.get("staleness_days") if db_res is not None else None
        reason_detail = (
            db_res.get("staleness_reason")
            if db_res is not None
            else f"indicator '{spec.db_indicator_name or query_key}' not in macro_indicators"
        )

        if enable_external_fallback and spec.yahoo_symbol:
            try:
                ext = fetch_yahoo_macro(
                    spec.yahoo_symbol,
                    lag_months=lag_months,
                    as_of_date=as_of_date,
                    unit=spec.unit,
                )
                return {
                    "query_key": query_key,
                    "value": ext["value"],
                    "unit": spec.unit or ext["unit"],
                    "lag_months": lag_months,
                    "reference_period": ext.get("reference_period"),
                    "as_of": ext["as_of"],
                    "is_stale": False,
                    "data_origin": "external_fallback",
                    "source_label": f"market_mcp:{query_key} (external:{ext['external_source']})",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of,
                        "staleness_days": staleness,
                        "external_source": ext["external_source"],
                        "external_success": True,
                        "improvement_note": f"DB {gap_type} ({reason_detail}) -> {ext['external_source']} 직접 보충",
                    },
                }
            except Exception as exc:
                logger.warning("External Yahoo fallback failed for %s (%s): %s", query_key, spec.yahoo_symbol, exc)
                return {
                    "query_key": query_key,
                    "value": None,
                    "unit": spec.unit,
                    "status": "DATA_MISSING",
                    "data_origin": "none",
                    "source_label": f"market_mcp:{query_key} (fallback_failed)",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of,
                        "staleness_days": staleness,
                        "external_source": f"yahoo_finance:{spec.yahoo_symbol}",
                        "external_success": False,
                        "improvement_note": f"DB {gap_type} ({reason_detail}) 및 외부 조회 실패: {exc}",
                    },
                }

        if enable_external_fallback and spec.fred_series_id:
            try:
                ext = fetch_fred_series(
                    spec.fred_series_id,
                    as_of_date=as_of_date,
                    unit=spec.unit,
                )
                return {
                    "query_key": query_key,
                    "value": ext["value"],
                    "unit": spec.unit or ext["unit"],
                    "lag_months": lag_months,
                    "reference_period": ext.get("reference_period"),
                    "as_of": ext["as_of"],
                    "is_stale": False,
                    "data_origin": "external_fallback",
                    "source_label": f"market_mcp:{query_key} (external:{ext['external_source']})",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of,
                        "staleness_days": staleness,
                        "external_source": ext["external_source"],
                        "external_success": True,
                        "improvement_note": f"DB {gap_type} ({reason_detail}) -> {ext['external_source']} 직접 보충",
                    },
                }
            except Exception as exc:
                logger.warning("External FRED fallback failed for %s (%s): %s", query_key, spec.fred_series_id, exc)
                return {
                    "query_key": query_key,
                    "value": None,
                    "unit": spec.unit,
                    "status": "DATA_MISSING",
                    "data_origin": "none",
                    "source_label": f"market_mcp:{query_key} (fallback_failed)",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of,
                        "staleness_days": staleness,
                        "external_source": f"fred:{spec.fred_series_id}",
                        "external_success": False,
                        "improvement_note": f"DB {gap_type} ({reason_detail}) 및 외부 FRED 조회 실패: {exc}",
                    },
                }

        return {
            "query_key": query_key,
            "value": None,
            "unit": spec.unit,
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"market_mcp:{query_key} (db_gap)",
            "db_gap": {
                "gap_type": gap_type,
                "db_as_of": db_as_of,
                "staleness_days": staleness,
                "external_success": False,
                "improvement_note": f"DB {gap_type} ({reason_detail}), 연결된 외부 어댑터 없음",
            },
        }

    return get_demo_market_metric(
        query_key,
        lag_months=lag_months,
        demo_trigger=demo_trigger,
        as_of_date=as_of_date,
    )


@mcp.tool(name="query_stock_snapshot", description="invest_wiki 로컬 DB에서 종목 기본 메타데이터를 읽기 전용으로 조회한다.")
def query_stock_snapshot(ticker: str) -> dict[str, Any]:
    """Read-only stock metadata lookup from financial_agent.db."""
    info = query_stock_info_from_db(ticker)
    if info is None:
        return {"ticker": ticker, "found": False}
    return {"ticker": ticker, "found": True, **info}


@mcp.tool(
    name="query_macro_series",
    description="거시/원자재/환율 지표의 최근 N개월 월평균 시계열과 요약 통계(전체 평균·최근 4개월 평균)를 조회한다.",
)
def query_macro_series(
    query_key: str,
    months: int = 12,
    demo_trigger: bool = False,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
) -> dict[str, Any]:
    """Read-only monthly time-series lookup for AGENT complex comparisons (DB-first + Yahoo fallback)."""
    n_months = max(int(months), 1)
    if use_live_db and not demo_trigger:
        spec = lookup_source_spec("market_mcp", query_key)
        if spec is None:
            return {
                "query_key": query_key,
                "series": [],
                "status": "UNSUPPORTED_QUERY",
                "data_origin": "none",
                "source_label": f"market_mcp:{query_key} (unsupported)",
                "db_gap": {
                    "gap_type": "UNSUPPORTED_QUERY",
                    "improvement_note": f"카탈로그 미등록 시계열 query_key '{query_key}'",
                },
            }

        db_res = None
        if spec.db_indicator_name:
            db_res = query_macro_series_from_db(
                spec.db_indicator_name,
                months=n_months,
                as_of_date=as_of_date,
                max_staleness_days=max(spec.max_staleness_days, 45),
            )

        if db_res is not None and not db_res.get("is_stale"):
            return {
                "query_key": query_key,
                "unit": spec.unit or db_res["unit"],
                "series": db_res["series"],
                "summary": db_res["summary"],
                "as_of": db_res["as_of"],
                "staleness_days": db_res["staleness_days"],
                "is_stale": False,
                "data_origin": "live_db",
                "source_label": f"market_mcp:{query_key}:series_{n_months}m (live:{db_res['db_source']})",
            }

        gap_type = "DB_STALE" if db_res is not None else "DB_MISSING"
        db_as_of = db_res["as_of"] if db_res is not None else None
        staleness = db_res.get("staleness_days") if db_res is not None else None

        if enable_external_fallback and spec.yahoo_symbol:
            try:
                ext = fetch_yahoo_macro_series(
                    spec.yahoo_symbol,
                    months=n_months,
                    as_of_date=as_of_date,
                    unit=spec.unit,
                )
                return {
                    "query_key": query_key,
                    "unit": spec.unit or ext["unit"],
                    "series": ext["series"],
                    "summary": ext["summary"],
                    "as_of": ext["as_of"],
                    "is_stale": False,
                    "data_origin": "external_fallback",
                    "source_label": f"market_mcp:{query_key}:series_{n_months}m (external:{ext['external_source']})",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of,
                        "staleness_days": staleness,
                        "external_source": ext["external_source"],
                        "external_success": True,
                        "improvement_note": f"시계열 DB {gap_type} -> {ext['external_source']} 보충",
                    },
                }
            except Exception as exc:
                logger.warning("External Yahoo series fallback failed for %s: %s", query_key, exc)

        # DB에 일부라도 있고 외부 폴백이 실패한 경우 부족한 시계열 대신 DATA_MISSING 노출
        return {
            "query_key": query_key,
            "series": db_res["series"] if db_res else [],
            "summary": db_res["summary"] if db_res else {},
            "unit": spec.unit,
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"market_mcp:{query_key}:series_{n_months}m (missing)",
            "db_gap": {
                "gap_type": gap_type,
                "db_as_of": db_as_of,
                "staleness_days": staleness,
                "external_success": False,
                "improvement_note": f"시계열 DB {gap_type} 및 외부 보충 실패",
            },
        }

    return get_demo_macro_series(
        query_key,
        months=n_months,
        demo_trigger=demo_trigger,
        as_of_date=as_of_date,
    )


@mcp.tool(
    name="query_stock_series",
    description="국내 상장 종목의 최근 N거래일 일별 종가 시계열과 요약 통계(평균·최저·최고·최신가)를 조회한다.",
)
def query_stock_series(
    ticker: str,
    days: int = 30,
    demo_trigger: bool = False,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
) -> dict[str, Any]:
    """Read-only daily stock price series lookup (DB-first + Yahoo fallback)."""
    n_days = max(int(days), 1)
    if use_live_db and not demo_trigger:
        db_res = query_stock_series_from_db(ticker, days=n_days, as_of_date=as_of_date)
        if db_res is not None and not db_res.get("is_stale"):
            return {
                "ticker": ticker,
                "unit": "KRW",
                "series": db_res["series"],
                "summary": db_res["summary"],
                "as_of": db_res["as_of"],
                "staleness_days": db_res["staleness_days"],
                "is_stale": False,
                "data_origin": "live_db",
                "source_label": f"market_mcp:{ticker}_series_{n_days}d (live:{db_res['db_source']})",
            }

        gap_type = "DB_STALE" if db_res is not None else "DB_MISSING"
        db_as_of = db_res["as_of"] if db_res is not None else None
        staleness = db_res.get("staleness_days") if db_res is not None else None

        if enable_external_fallback and ticker.isdigit() and len(ticker) == 6:
            try:
                ext = fetch_yahoo_kr_stock_series(ticker, days=n_days, as_of_date=as_of_date)
                return {
                    "ticker": ticker,
                    "unit": "KRW",
                    "series": ext["series"],
                    "summary": ext["summary"],
                    "as_of": ext["as_of"],
                    "is_stale": False,
                    "data_origin": "external_fallback",
                    "source_label": f"market_mcp:{ticker}_series_{n_days}d (external:{ext['external_source']})",
                    "db_gap": {
                        "gap_type": gap_type,
                        "db_as_of": db_as_of,
                        "staleness_days": staleness,
                        "external_source": ext["external_source"],
                        "external_success": True,
                        "improvement_note": f"stock_daily_ohlcv '{ticker}' 시계열 {gap_type} -> {ext['external_source']} 보충",
                    },
                }
            except Exception as exc:
                logger.warning("External stock series fallback failed for %s: %s", ticker, exc)

        return {
            "ticker": ticker,
            "series": [],
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"market_mcp:{ticker}_series_{n_days}d (missing)",
            "db_gap": {
                "gap_type": gap_type,
                "db_as_of": db_as_of,
                "staleness_days": staleness,
                "external_success": False,
                "improvement_note": f"stock_daily_ohlcv '{ticker}' 시계열 {gap_type} 및 외부 조회 실패",
            },
        }

    return get_demo_stock_series(
        ticker,
        days=n_days,
        demo_trigger=demo_trigger,
        as_of_date=as_of_date,
    )


if __name__ == "__main__":
    mcp.run()
