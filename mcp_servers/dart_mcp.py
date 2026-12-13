from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from mcp_servers.db_readonly import (
    query_latest_dart_filing_from_db,
    query_recent_dart_filings_from_db,
)
from mcp_servers.external_fetcher import fetch_opendart_disclosures

mcp = FastMCP("dart_mcp")


@mcp.tool(name="query_dart_disclosure", description="DART 전자공시 잠정/분기 실적 및 최근 공시 이벤트를 읽기 전용으로 조회한다.")
def query_dart_disclosure(
    query_key: str,
    demo_trigger: bool = False,
    use_live_db: bool = False,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
    eval_mode: str = "NUMERIC",
    keywords: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only DART disclosure lookup with live DB, OpenDART fallback, and demo_trigger."""
    if use_live_db and not demo_trigger:
        ticker = query_key.split("_")[0]
        if not (ticker.isdigit() and len(ticker) == 6):
            return {
                "query_key": query_key,
                "value": None,
                "unit": "",
                "status": "UNSUPPORTED_QUERY",
                "data_origin": "none",
                "source_label": f"dart_mcp:{query_key} (unsupported)",
                "db_gap": {
                    "gap_type": "UNSUPPORTED_QUERY",
                    "improvement_note": f"DART query_key '{query_key}'에서 6자리 종목코드를 식별할 수 없음",
                },
            }

        # EVENT 모드: 최근 공시 목록을 articles 형태로 반환하여 키워드 + LLM 이벤트 판정 지원
        if str(eval_mode).upper() == "EVENT":
            recent = query_recent_dart_filings_from_db(ticker, as_of_date=as_of_date, limit=15)
            if recent is not None:
                top_filing = recent["filings"][0]
                res_payload: dict[str, Any] = {
                    "query_key": query_key,
                    "articles": recent["filings"],
                    "filing_title": top_filing["title"],
                    "filing_rcp_no": top_filing["article_id"],
                    "as_of": (recent["latest_disclosure_datetime"] or "")[:10]
                    or (as_of_date or "2026-12-10"),
                    "staleness_days": recent.get("staleness_days"),
                    "is_stale": recent.get("is_stale", False),
                    "data_origin": "live_db",
                    "source_label": f"dart_mcp:{query_key} (live:{recent['db_source']})",
                }
                if recent.get("is_stale"):
                    res_payload["db_gap"] = {
                        "gap_type": "DB_STALE",
                        "db_as_of": (recent["latest_disclosure_datetime"] or "")[:10] or None,
                        "staleness_days": recent.get("staleness_days"),
                        "external_success": False,
                        "improvement_note": f"dart_filings '{ticker}' 최근 공시가 90일 초과 노후화됨 (최신 목록 기준 점검)",
                    }
                return res_payload

        filing = query_latest_dart_filing_from_db(ticker, as_of_date=as_of_date)
        if filing is not None:
            gap_type = "DB_STALE" if filing.get("is_stale") else "DB_VALUE_UNEXTRACTED"
            return {
                "query_key": query_key,
                "value": None,
                "unit": "억원",
                "status": "DB_VALUE_UNEXTRACTED",
                "data_origin": "live_db_partial",
                "filing_title": filing["report_name"],
                "filing_rcp_no": filing["receipt_no"],
                "disclosure_datetime": filing["disclosure_datetime"],
                "source_url": filing["source_url"],
                "as_of": filing["disclosure_datetime"][:10] or (as_of_date or "2026-12-10"),
                "staleness_days": filing.get("staleness_days"),
                "is_stale": filing.get("is_stale", False),
                "source_label": f"dart_mcp:{query_key} (live:{filing['db_source']})",
                "db_gap": {
                    "gap_type": gap_type,
                    "db_as_of": filing["disclosure_datetime"][:10] or None,
                    "staleness_days": filing.get("staleness_days"),
                    "external_success": False,
                    "improvement_note": (
                        "DART 공시 목록은 조회되나 가설 수치(영업이익·소각금액 등) 자동 추출/매핑 미구현"
                    ),
                },
            }

        if enable_external_fallback:
            ext = fetch_opendart_disclosures()
            if ext.get("available") and ext.get("filings"):
                top = ext["filings"][0]
                return {
                    "query_key": query_key,
                    "value": None,
                    "unit": "억원",
                    "status": "DB_VALUE_UNEXTRACTED",
                    "data_origin": "external_fallback",
                    "filing_title": top.get("report_nm", ""),
                    "filing_rcp_no": top.get("rcept_no", ""),
                    "as_of": top.get("rcept_dt", "") or (as_of_date or "2026-12-10"),
                    "source_label": f"dart_mcp:{query_key} (external:opendart_api)",
                    "db_gap": {
                        "gap_type": "DB_MISSING",
                        "external_source": "opendart_api",
                        "external_success": True,
                        "improvement_note": f"dart_filings '{ticker}' 누락 -> OpenDART 목록 보충(수치 추출 별도 필요)",
                    },
                }

        return {
            "query_key": query_key,
            "value": None,
            "unit": "억원",
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"dart_mcp:{query_key} (missing)",
            "db_gap": {
                "gap_type": "DB_MISSING",
                "external_success": False,
                "improvement_note": f"dart_filings '{ticker}' 공시 없음 및 OpenDART 미연결(DART_API_KEY 필요)",
            },
        }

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
            "as_of": as_of_date or "2026-12-10",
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
            "as_of": as_of_date or "2026-12-10",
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
            "as_of": as_of_date or "2026-12-10",
            "data_origin": "demo_fixture",
            "source_label": "dart_mcp:000660_treasury_cancellation",
        }

    return {
        "query_key": query_key,
        "value": None if not demo_trigger else 0.0,
        "unit": "억원",
        "status": "DATA_MISSING" if not demo_trigger else "OK",
        "filing_title": f"{query_key} 공시 내역 없음",
        "as_of": as_of_date or "2026-12-10",
        "data_origin": "demo_fixture" if demo_trigger else "none",
        "source_label": f"dart_mcp:{query_key}",
    }


if __name__ == "__main__":
    mcp.run()
