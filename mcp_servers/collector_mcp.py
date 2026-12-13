"""Tier 2 커스텀 지표 조회용 FastMCP 서버 (collector_mcp).

- specs/{종목명}/sources.md의 수집 지침과 data/observations/{ticker}.jsonl 관측 캐시를 연결한다.
- 모니터링 실행 시 Cache-First로 관측치를 반환하며, allow_live_collect=True이고 갱신 주기가
  도래한 경우에만 collector_agent를 호출해 최신 관측치를 갱신한다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from engine.collection_guides import get_collection_guide
from engine.collector_agent import collect_metric_for_guide
from engine.observation_store import (
    DEFAULT_COLLECTOR_RUNS_PATH,
    DEFAULT_OBSERVATIONS_DIR,
    get_latest_observation,
)
from engine.spec_markdown import DEFAULT_SPECS_DIR

mcp = FastMCP("collector_mcp")


def _format_observation_response(
    *,
    query_key: str,
    obs: Any,
    staleness_days: int,
    is_stale: bool,
    data_origin: str,
    previous_obs: Any = None,
) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "query_key": query_key,
        "value": obs.value,
        "unit": obs.unit,
        "as_of": obs.as_of,
        "reference_period": obs.period,
        "value_type": obs.value_type,
        "source_type": obs.source_type,
        "source_ref": obs.source_ref,
        "evidence_quote": obs.evidence_quote,
        "refresh_cycle": obs.refresh_cycle,
        "next_refresh_at": obs.next_refresh_at,
        "staleness_days": staleness_days,
        "is_stale": is_stale,
        "data_origin": data_origin,
        "source_label": f"collector_agent:{query_key} ({obs.source_type}:{obs.source_ref})",
    }
    if previous_obs is not None:
        resp["previous_value"] = previous_obs.value
        resp["previous_as_of"] = previous_obs.as_of
        resp["previous_period"] = previous_obs.period
    if obs.payload:
        resp["payload"] = obs.payload
    return resp


@mcp.tool(
    name="query_custom_metric",
    description="종목별 수집 지침서(specs/{종목명}/sources.md)와 관측 캐시에서 커스텀 지표를 조회한다.",
)
def query_custom_metric(
    ticker: str,
    query_key: str,
    as_of_date: str | None = None,
    company_name: str | None = None,
    allow_live_collect: bool = False,
    enable_external_fallback: bool = False,
    specs_dir: str | None = None,
    observations_dir: str | None = None,
    runs_path: str | None = None,
) -> dict[str, Any]:
    """Read-through custom metric lookup backed by sources.md + Observation Store."""
    specs_root = Path(specs_dir) if specs_dir else DEFAULT_SPECS_DIR
    obs_root = Path(observations_dir) if observations_dir else DEFAULT_OBSERVATIONS_DIR
    runs_file = Path(runs_path) if runs_path else DEFAULT_COLLECTOR_RUNS_PATH
    safe_ticker = ticker.strip()
    safe_company = (company_name or "").strip()

    guide = get_collection_guide(
        safe_ticker,
        query_key,
        specs_dir=specs_root,
        company=safe_company,
    )

    # 1) 지침서가 없어도 캐시에 수동 입력(manual) 등 관측치가 있으면 조회 허용
    if guide is None:
        cached = get_latest_observation(
            safe_ticker,
            query_key,
            as_of_date=as_of_date,
            observations_dir=obs_root,
        )
        if cached is not None and not cached.is_stale:
            return _format_observation_response(
                query_key=query_key,
                obs=cached.observation,
                staleness_days=cached.staleness_days,
                is_stale=cached.is_stale,
                data_origin="observation_cache",
                previous_obs=cached.previous_observation,
            )
        return {
            "query_key": query_key,
            "value": None,
            "unit": "",
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"collector_agent:{query_key} (guide_missing)",
            "db_gap": {
                "gap_type": "DB_MISSING",
                "improvement_note": f"specs/{safe_company or safe_ticker}/sources.md에 '{query_key}' 수집 지침이 없습니다.",
            },
        }

    if guide.status != "ACTIVE":
        return {
            "query_key": query_key,
            "value": None,
            "unit": guide.unit,
            "status": "DATA_MISSING",
            "data_origin": "none",
            "source_label": f"collector_agent:{query_key} (inactive)",
            "db_gap": {
                "gap_type": "DB_MISSING",
                "improvement_note": f"수집 지침 '{query_key}'가 INACTIVE 상태입니다.",
            },
        }

    # 2) Cache-First 조회
    cached = get_latest_observation(
        safe_ticker,
        query_key,
        as_of_date=as_of_date,
        max_staleness_days=guide.max_staleness_days,
        observations_dir=obs_root,
    )
    if cached is not None and not cached.is_refresh_due:
        return _format_observation_response(
            query_key=query_key,
            obs=cached.observation,
            staleness_days=cached.staleness_days,
            is_stale=cached.is_stale,
            data_origin="observation_cache",
            previous_obs=cached.previous_observation,
        )

    # 3) 갱신 필요 시 allow_live_collect=True이면 collector_agent 실행
    if allow_live_collect:
        outcome = collect_metric_for_guide(
            guide,
            as_of_date=as_of_date,
            company_name=safe_company,
            enable_external_fetch=enable_external_fallback,
            observations_dir=obs_root,
            runs_path=runs_file,
        )
        if outcome.found and outcome.observation is not None:
            refreshed = get_latest_observation(
                safe_ticker,
                query_key,
                as_of_date=as_of_date,
                max_staleness_days=guide.max_staleness_days,
                observations_dir=obs_root,
            )
            prev_obs = (
                refreshed.previous_observation
                if refreshed is not None
                else (cached.observation if cached is not None else None)
            )
            return _format_observation_response(
                query_key=query_key,
                obs=outcome.observation,
                staleness_days=outcome.staleness_days or 0,
                is_stale=outcome.is_stale,
                data_origin="collector_agent_live",
                previous_obs=prev_obs,
            )

    # 4) 캐시에 노후 데이터만 있거나 아예 없는 경우 DATA_MISSING 반환 (침묵 실패 금지)
    gap_type = "DB_STALE" if cached is not None else "DB_MISSING"
    return {
        "query_key": query_key,
        "value": None,
        "unit": guide.unit,
        "status": "DATA_MISSING",
        "data_origin": "none",
        "as_of": cached.observation.as_of if cached is not None else None,
        "staleness_days": cached.staleness_days if cached is not None else None,
        "is_stale": cached.is_stale if cached is not None else False,
        "source_label": f"collector_agent:{query_key} ({gap_type.lower()})",
        "db_gap": {
            "gap_type": gap_type,
            "db_as_of": cached.observation.as_of if cached is not None else None,
            "staleness_days": cached.staleness_days if cached is not None else None,
            "improvement_note": (
                f"커스텀 지표 '{query_key}'({guide.name}) 관측 캐시 {gap_type} — "
                f"collector_agent 수집 실행 또는 수동 보완 필요"
            ),
        },
    }
