"""한국 공공 OpenAPI 및 공식 통계 조회용 FastMCP 서버 (public_data_mcp).

Tier 1 다목적 정형 MCP 서버로, 여러 종목에서 공통으로 참조하는 한국 공공 지표
(전력거래소 SMP, 추후 산업부 유통동향·관광통계·수출입 통계 등)를 결정론적으로 조회한다.
"""

from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP

from engine.catalog import lookup_source_spec
from mcp_servers.demo_fixtures import get_demo_public_metric
from mcp_servers.external_fetcher import fetch_kpx_smp_land

logger = logging.getLogger("hr_ax_monitor.public_data_mcp")

mcp = FastMCP("public_data_mcp")


@mcp.tool(
    name="query_public_metric",
    description="한국전력거래소 SMP 등 한국 공공 OpenAPI 및 공식 통계 지표를 조회한다.",
)
def query_public_metric(
    query_key: str,
    as_of_date: str | None = None,
    enable_external_fallback: bool = True,
    demo_trigger: bool = False,
    use_live_db: bool = True,
) -> dict[str, Any]:
    """Read-only Korean public data metric lookup."""
    if demo_trigger or not use_live_db:
        return get_demo_public_metric(
            query_key,
            demo_trigger=demo_trigger,
            as_of_date=as_of_date,
        )

    spec = lookup_source_spec("public_data_mcp", query_key)
    if spec is None:
        return {
            "query_key": query_key,
            "value": None,
            "unit": "",
            "status": "UNSUPPORTED_QUERY",
            "data_origin": "none",
            "source_label": f"public_data_mcp:{query_key} (unsupported)",
            "db_gap": {
                "gap_type": "UNSUPPORTED_QUERY",
                "improvement_note": f"public_data_mcp 미등록 query_key '{query_key}'",
            },
        }

    if not enable_external_fallback:
        return {
            "query_key": query_key,
            "value": None,
            "unit": spec.unit,
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"public_data_mcp:{query_key} (external_disabled)",
            "db_gap": {
                "gap_type": "NO_EXTERNAL_FALLBACK",
                "improvement_note": f"public_data_mcp '{query_key}' 외부 조회 비활성화됨",
            },
        }

    if query_key == "kpx_smp_land":
        try:
            ext = fetch_kpx_smp_land(as_of_date=as_of_date)
            return {
                "query_key": query_key,
                "value": ext["value"],
                "unit": ext.get("unit") or spec.unit,
                "reference_period": ext.get("reference_period"),
                "as_of": ext["as_of"],
                "sample_count": ext.get("sample_count"),
                "is_stale": False,
                "data_origin": "external_live",
                "source_label": f"public_data_mcp:{query_key} ({ext['external_source']})",
            }
        except Exception as exc:
            logger.warning("KPX SMP lookup failed: %s", exc)
            return {
                "query_key": query_key,
                "value": None,
                "unit": spec.unit,
                "status": "DATA_MISSING",
                "data_origin": "none",
                "source_label": f"public_data_mcp:{query_key} (fetch_failed)",
                "db_gap": {
                    "gap_type": "DB_MISSING",
                    "external_source": "kpx_epsis:smp_land",
                    "external_success": False,
                    "improvement_note": f"KPX 육지 SMP 조회 실패: {exc}",
                },
            }

    return {
        "query_key": query_key,
        "value": None,
        "unit": spec.unit,
        "status": "UNSUPPORTED_QUERY",
        "data_origin": "none",
        "source_label": f"public_data_mcp:{query_key} (not_implemented)",
    }
