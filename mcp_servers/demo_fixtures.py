"""오프라인/시연(Demo/Fixture) 모드 전용 데이터 픽스처.

운영 데이터 어댑터(market_mcp, dart_mcp, news_mcp)에서 특정 종목·날짜 하드코딩을
분리하여 프로덕션 코드의 가독성과 유지보수성을 유지한다.
"""

from __future__ import annotations

from datetime import date
from typing import Any

_DEFAULT_DEMO_DATE = "2026-12-10"

MARKET_DEMO_FIXTURES: dict[str, dict[str, Any]] = {
    "senex_quarterly_production": {
        "normal": 144.2,
        "triggered": 134.5,
        "unit": "억cf",
        "sub_metrics_normal": {"daily_sales": 121.0},
        "sub_metrics_triggered": {"daily_sales": 114.2},
    },
    "eia_wti_monthly_avg": {
        "normal": 85.4,
        "triggered": 81.4,
        "unit": "USD/bbl",
        "extra": {"reference_month": "2026-08"},
    },
    "fx_aud_krw": {"normal": 932.5, "triggered": 912.0, "unit": "KRW"},
    "fx_usd_krw": {"normal": 1380.0, "triggered": 1450.0, "unit": "KRW"},
    "senex_cost_per_volume": {"normal": 8.90, "triggered": 9.85, "unit": "억원/억cf"},
    "004170_monthly_gmv_yoy": {"normal": 18.5, "triggered": 12.4, "unit": "%"},
    "004170_foreign_sales_share": {"normal": 7.5, "triggered": 8.9, "unit": "%"},
    "oci_us_polysilicon_asp": {"normal": 19.2, "triggered": 21.8, "unit": "USD/kg"},
    "us_wafer_mip": {"normal": 104.5, "triggered": 96.0, "unit": "USD/kg"},
    "004170_close_price": {"normal": 185000.0, "triggered": 375000.0, "unit": "KRW"},
    "000660_close_price": {"normal": 1453000.0, "triggered": 1620000.0, "unit": "KRW"},
    "000660_lta_capa_ratio": {"normal": 45.0, "triggered": 54.0, "unit": "%"},
}


def _resolve_demo_date(as_of_date: str | None) -> str:
    if as_of_date and as_of_date.strip():
        return as_of_date.strip()[:10]
    return date.today().isoformat() or _DEFAULT_DEMO_DATE


def get_demo_market_metric(
    query_key: str,
    *,
    lag_months: int = 0,
    demo_trigger: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    ref_date = _resolve_demo_date(as_of_date)
    if query_key in MARKET_DEMO_FIXTURES:
        cfg = MARKET_DEMO_FIXTURES[query_key]
        res: dict[str, Any] = {
            "query_key": query_key,
            "value": cfg["triggered"] if demo_trigger else cfg["normal"],
            "unit": cfg["unit"],
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": f"market_mcp:{query_key}",
        }
        if query_key == "eia_wti_monthly_avg":
            res["lag_months"] = lag_months
        if "extra" in cfg:
            res.update(cfg["extra"])
        if "sub_metrics_normal" in cfg:
            res["sub_metrics"] = (
                cfg["sub_metrics_triggered"] if demo_trigger else cfg["sub_metrics_normal"]
            )
        return res

    if demo_trigger:
        return {
            "query_key": query_key,
            "value": 80.0,
            "unit": "unit",
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": f"market_mcp:{query_key}",
        }

    return {
        "query_key": query_key,
        "value": None,
        "unit": "",
        "status": "UNSUPPORTED_QUERY",
        "as_of": ref_date,
        "data_origin": "none",
        "source_label": f"market_mcp:{query_key} (unsupported)",
    }


def get_demo_macro_series(
    query_key: str,
    *,
    months: int = 12,
    demo_trigger: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    n_months = max(int(months), 1)
    ref_date = _resolve_demo_date(as_of_date)
    base_vals = (
        [86.0, 85.5, 85.0, 84.8, 84.2, 83.5, 83.0, 82.0, 77.5, 76.2, 75.8, 74.9]
        if demo_trigger
        else [77.0, 77.5, 78.0, 78.2, 78.8, 79.1, 79.5, 80.0, 81.2, 82.0, 82.5, 83.1]
    )
    vals = base_vals[-n_months:]
    series = [
        {"period": f"2026-{i + 1:02d}", "value": v, "sample_count": 20}
        for i, v in enumerate(vals)
    ]
    recent4 = vals[-4:] if len(vals) >= 4 else vals
    return {
        "query_key": query_key,
        "unit": "USD/bbl" if "wti" in query_key or "brent" in query_key else "unit",
        "series": series,
        "summary": {
            "count": len(vals),
            "avg_all": round(sum(vals) / len(vals), 4),
            "avg_recent_4m": round(sum(recent4) / len(recent4), 4),
            "min_value": min(vals),
            "max_value": max(vals),
            "latest_period": series[-1]["period"],
            "latest_value": vals[-1],
        },
        "as_of": ref_date,
        "data_origin": "demo_fixture",
        "source_label": f"market_mcp:{query_key}:series_{n_months}m",
    }


def get_demo_stock_series(
    ticker: str,
    *,
    days: int = 30,
    demo_trigger: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    n_days = max(int(days), 1)
    ref_date = _resolve_demo_date(as_of_date)
    base = 100000.0
    closes = (
        [base - i * 1000.0 for i in range(min(n_days, 10))]
        if demo_trigger
        else [base + i * 500.0 for i in range(min(n_days, 10))]
    )
    series = [{"date": f"2026-12-{i + 1:02d}", "close": c} for i, c in enumerate(closes)]
    return {
        "ticker": ticker,
        "unit": "KRW",
        "series": series,
        "summary": {
            "count": len(closes),
            "avg_close": round(sum(closes) / len(closes), 2),
            "min_close": min(closes),
            "max_close": max(closes),
            "latest_date": series[-1]["date"],
            "latest_close": closes[-1],
        },
        "as_of": ref_date,
        "data_origin": "demo_fixture",
        "source_label": f"market_mcp:{ticker}_series_{n_days}d",
    }


def get_demo_dart_disclosure(
    query_key: str,
    *,
    demo_trigger: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    ref_date = _resolve_demo_date(as_of_date)
    if query_key == "047050_quarterly_report":
        return {
            "query_key": query_key,
            "value": 430.0 if demo_trigger else 405.0,
            "unit": "억원",
            "filing_title": (
                "포스코인터내셔널 4Q26 세넥스 부문 잠정 실적 공시"
                if demo_trigger
                else "포스코인터내셔널 3Q26 실적 참고치 (4Q26 미발표)"
            ),
            "filing_rcp_no": "20261210000123" if demo_trigger else "20261114000099",
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": "dart_mcp:047050_quarterly_report",
        }

    if query_key == "000660_quarterly_op":
        return {
            "query_key": query_key,
            "value": 83.3 if demo_trigger else 74.0,
            "unit": "조원",
            "filing_title": (
                "SK하이닉스 분기 잠정 영업이익 83.3조원 공시"
                if demo_trigger
                else "SK하이닉스 직전 분기 참고 실적 74.0조원"
            ),
            "filing_rcp_no": "20261210000660",
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": "dart_mcp:000660_quarterly_op",
        }

    if query_key == "000660_treasury_cancellation":
        return {
            "query_key": query_key,
            "value": 10.0 if demo_trigger else 5.0,
            "unit": "조원",
            "filing_title": (
                "SK하이닉스 자기주식 10조원 소각 완료 공시"
                if demo_trigger
                else "SK하이닉스 자기주식 매입 진행 공시 (소각 5조원)"
            ),
            "filing_rcp_no": "20261210000661",
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": "dart_mcp:000660_treasury_cancellation",
        }

    return {
        "query_key": query_key,
        "value": None if not demo_trigger else 0.0,
        "unit": "억원",
        "status": "DATA_MISSING" if not demo_trigger else "OK",
        "filing_title": f"{query_key} 공시 내역 없음",
        "as_of": ref_date,
        "data_origin": "demo_fixture" if demo_trigger else "none",
        "source_label": f"dart_mcp:{query_key}",
    }


def get_demo_policy_news(
    query_key: str,
    *,
    demo_trigger: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    ref_date = _resolve_demo_date(as_of_date)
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
            "as_of": ref_date,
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
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": "news_mcp:us_section_232_policy",
        }

    return {
        "query_key": query_key,
        "articles": [],
        "as_of": ref_date,
        "data_origin": "demo_fixture",
        "source_label": f"news_mcp:{query_key}",
    }


def get_demo_public_metric(
    query_key: str,
    *,
    demo_trigger: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    ref_date = _resolve_demo_date(as_of_date)
    if query_key == "kpx_smp_land":
        return {
            "query_key": query_key,
            "value": 112.5 if demo_trigger else 135.4,
            "unit": "원/kWh",
            "reference_period": ref_date[:7],
            "as_of": ref_date,
            "data_origin": "demo_fixture",
            "source_label": "public_data_mcp:kpx_smp_land",
        }
    return {
        "query_key": query_key,
        "value": None,
        "unit": "",
        "status": "UNSUPPORTED_QUERY",
        "as_of": ref_date,
        "data_origin": "none",
        "source_label": f"public_data_mcp:{query_key} (unsupported)",
    }
