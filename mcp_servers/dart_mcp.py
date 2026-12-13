from __future__ import annotations

from datetime import date
from typing import Any

from fastmcp import FastMCP

from mcp_servers.db_readonly import (
    query_latest_dart_filing_from_db,
    query_recent_dart_filings_from_db,
)
from mcp_servers.demo_fixtures import get_demo_dart_disclosure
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
    corp_code: str | None = None,
) -> dict[str, Any]:
    """Read-only DART disclosure lookup with live DB, OpenDART fallback, and demo_trigger."""
    ref_date_str = (as_of_date or date.today().isoformat())[:10]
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
                    "as_of": (recent["latest_disclosure_datetime"] or "")[:10] or ref_date_str,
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
                "as_of": filing["disclosure_datetime"][:10] or ref_date_str,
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

        # OpenDART list.json은 8자리 corp_code 없이 호출하면 전 상장사 공시를 반환하므로
        # corp_code가 명시된 경우에만 외부 조회를 허용해 타사 공시 오매칭을 차단한다.
        if enable_external_fallback and corp_code:
            ext = fetch_opendart_disclosures(
                corp_code=corp_code,
                end_de=ref_date_str.replace("-", ""),
            )
            if ext.get("available") and ext.get("filings"):
                if str(eval_mode).upper() == "EVENT":
                    mapped = [
                        {
                            "article_id": str(f.get("rcept_no", "")),
                            "title": str(f.get("report_nm", "")),
                            "published_at": str(f.get("rcept_dt", "")),
                            "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={f.get('rcept_no', '')}"
                            if f.get("rcept_no")
                            else "",
                            "snippet": str(f.get("flr_nm", "")),
                        }
                        for f in ext["filings"]
                    ]
                    return {
                        "query_key": query_key,
                        "articles": mapped,
                        "filing_title": mapped[0]["title"],
                        "filing_rcp_no": mapped[0]["article_id"],
                        "as_of": mapped[0]["published_at"] or ref_date_str,
                        "data_origin": "external_fallback",
                        "source_label": f"dart_mcp:{query_key} (external:opendart_api)",
                        "db_gap": {
                            "gap_type": "DB_MISSING",
                            "external_source": "opendart_api",
                            "external_success": True,
                            "improvement_note": f"dart_filings '{ticker}' 누락 -> OpenDART EVENT 목록 보충",
                        },
                    }
                top = ext["filings"][0]
                return {
                    "query_key": query_key,
                    "value": None,
                    "unit": "억원",
                    "status": "DB_VALUE_UNEXTRACTED",
                    "data_origin": "external_fallback",
                    "filing_title": top.get("report_nm", ""),
                    "filing_rcp_no": top.get("rcept_no", ""),
                    "as_of": top.get("rcept_dt", "") or ref_date_str,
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
                "improvement_note": (
                    f"dart_filings '{ticker}' 공시 없음 및 OpenDART corp_code 미매핑/미연결"
                ),
            },
        }

    return get_demo_dart_disclosure(
        query_key,
        demo_trigger=demo_trigger,
        as_of_date=as_of_date,
    )


if __name__ == "__main__":
    mcp.run()
