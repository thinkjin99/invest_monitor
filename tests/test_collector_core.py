from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from engine.catalog import format_catalog_for_prompt, is_registered_source, lookup_source_spec
from engine.collection_guides import (
    CollectionGuide,
    CollectionGuideParseError,
    get_collection_guide,
    load_collection_guides,
    parse_collection_guides_markdown,
    render_collection_guides_markdown,
    save_collection_guides,
    upsert_collection_guide,
)
from engine.collector_agent import CollectorExtractionResult, collect_metric_for_guide
from engine.monitor_and_compare import monitor_and_compare
from engine.observation_store import (
    CollectorRunRecord,
    MetricObservation,
    get_latest_observation,
    load_collector_runs,
    record_collector_run,
    record_observation,
    summarize_promotion_candidates,
)
from engine.schemas import AssumptionRule, enforce_quality_gate
from engine.storage import save_rules
from mcp_servers.collector_mcp import query_custom_metric


def _sample_guide(
    *,
    ticker: str = "047050",
    query_key: str = "posco_palm_refinery_utilization",
    status: str = "ACTIVE",
) -> CollectionGuide:
    return CollectionGuide(
        query_key=query_key,
        ticker=ticker,
        name="인도네시아 PT.ARC 팜유 정제공장 가동률",
        hypothesis_id=query_key,
        tier="collector_agent",
        status=status,  # type: ignore[arg-type]
        refresh_cycle="quarterly",
        max_staleness_days=120,
        unit="%",
        value_type="actual",
        preferred_sources=["broker_report", "dart"],
        search_keywords=["PT.ARC", "가동률", "발릭파판"],
        reference_urls=["https://www.poscointl.com"],
        instructions="최신 분기 IR 또는 증권사 리뷰 리포트에서 PT.ARC 확정(Actual) 가동률(%)을 추출한다.",
    )


def test_collection_guides_markdown_roundtrip_and_upsert(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    g1 = _sample_guide()
    path = save_collection_guides(
        "047050",
        [g1],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        updated_at="2026-12-13",
    )
    assert path == specs_dir / "포스코인터내셔널" / "sources.md"

    parsed = parse_collection_guides_markdown(path.read_text(encoding="utf-8"))
    assert parsed.metadata.ticker == "047050"
    assert parsed.metadata.company == "포스코인터내셔널"
    assert len(parsed.guides) == 1
    assert parsed.guides[0] == g1

    # Upsert update + insert
    g1_updated = g1.model_copy(update={"max_staleness_days": 95})
    g2 = _sample_guide(query_key="posco_senex_gas_volume_expansion").model_copy(
        update={"name": "호주 세넥스 가스전 판매량", "unit": "억cf"}
    )
    upsert_collection_guide("047050", g1_updated, specs_dir=specs_dir, company="포스코인터내셔널")
    upsert_collection_guide("047050", g2, specs_dir=specs_dir, company="포스코인터내셔널")

    loaded = load_collection_guides("047050", specs_dir=specs_dir, company="포스코인터내셔널")
    assert len(loaded) == 2
    assert get_collection_guide("047050", g1.query_key, specs_dir=specs_dir) == g1_updated
    assert get_collection_guide("047050", g2.query_key, specs_dir=specs_dir) == g2


def test_collection_guides_parse_rejects_duplicate_and_empty_instructions() -> None:
    g1 = _sample_guide()
    md = render_collection_guides_markdown("047050", [g1, g1], company="포스코인터내셔널")
    with pytest.raises(CollectionGuideParseError, match="중복된 query_key"):
        parse_collection_guides_markdown(md)

    bad_md = """---
ticker: 047050
---

# 047050 커스텀 데이터 수집 지침서

### [ACTIVE] 테스트 (`test_key`)
- **수집 계층**: `collector_agent`
- **갱신 주기**: `quarterly` (허용 신선도: `120`일)
- **수집 지침**:
"""
    with pytest.raises(CollectionGuideParseError, match="비어 있습니다"):
        parse_collection_guides_markdown(bad_md)


def test_observation_store_refresh_policy_and_promotion_candidates(tmp_path: Path) -> None:
    obs_dir = tmp_path / "data" / "observations"
    runs_path = tmp_path / "logs" / "collector_runs.jsonl"

    obs = MetricObservation(
        metric_key="004170_foreigner_sales_share",
        ticker="004170",
        period="2026-Q3",
        as_of="2026-11-11",
        value=7.5,
        unit="%",
        value_type="actual",
        source_type="broker_report",
        source_ref="broker_report:삼성증권/2026-11-11.pdf",
        evidence_quote="3Q26 백화점 외국인 매출 비중 7.5% 기록",
        refresh_cycle="quarterly",
    )
    record_observation(obs, observations_dir=obs_dir)

    # Fresh within 90 days
    fresh = get_latest_observation(
        "004170",
        "004170_foreigner_sales_share",
        as_of_date="2026-12-13",
        observations_dir=obs_dir,
    )
    assert fresh is not None
    assert fresh.observation.value == 7.5
    assert fresh.is_stale is False
    assert fresh.is_refresh_due is False

    # Past next_refresh_at (90 days after 2026-11-11 = 2027-02-09)
    due = get_latest_observation(
        "004170",
        "004170_foreigner_sales_share",
        as_of_date="2027-02-15",
        observations_dir=obs_dir,
    )
    assert due is not None
    assert due.is_refresh_due is True

    # Promotion candidates aggregation
    for tk, mk in [("047050", "posco_smp"), ("015760", "kepco_smp")]:
        record_collector_run(
            CollectorRunRecord(
                ticker=tk,
                metric_key=mk,
                source_domain="epsis.kpx.or.kr",
                source_ref="https://epsis.kpx.or.kr/smp",
                found=True,
                success=True,
            ),
            runs_path=runs_path,
        )
    candidates = summarize_promotion_candidates(runs_path=runs_path, min_tickers=2, min_runs=5)
    assert len(candidates) == 1
    assert candidates[0].source_domain == "epsis.kpx.or.kr"
    assert candidates[0].ticker_count == 2


def test_collector_agent_cache_first_and_hallucination_guardrail(tmp_path: Path) -> None:
    obs_dir = tmp_path / "data" / "observations"
    runs_path = tmp_path / "logs" / "collector_runs.jsonl"
    research_dir = tmp_path / "research"
    (research_dir / "포스코인터내셔널" / "신한투자증권").mkdir(parents=True)
    (
        research_dir / "포스코인터내셔널" / "신한투자증권" / "2026-11-30_포스코인터내셔널_인니팜.md"
    ).write_text("PT.ARC 발릭파판 정제공장 3분기 가동률 84.5% 달성.", encoding="utf-8")

    guide = _sample_guide()
    calls: list[int] = []

    # 1) Hallucination guardrail: missing evidence_quote must demote to found=False
    def bad_extractor(g, ref_date, contexts, sys_prompt) -> CollectorExtractionResult:
        calls.append(1)
        return CollectorExtractionResult(
            found=True,
            value=91.0,
            unit="%",
            period="2026-Q3",
            as_of="2026-11-30",
            source_type="broker_report",
            source_ref="broker_report:신한투자증권/2026-11-30_포스코인터내셔널_인니팜.md",
            evidence_quote="",
        )

    bad_out = collect_metric_for_guide(
        guide,
        as_of_date="2026-12-13",
        observations_dir=obs_dir,
        runs_path=runs_path,
        research_dir=research_dir,
        extractor=bad_extractor,
    )
    assert bad_out.found is False
    assert "환각 차단" in bad_out.reason
    assert len(calls) == 1

    # 2) Valid extraction writes to cache
    def good_extractor(g, ref_date, contexts, sys_prompt) -> CollectorExtractionResult:
        calls.append(1)
        assert any("PT.ARC" in c["text"] for c in contexts)
        return CollectorExtractionResult(
            found=True,
            value=84.5,
            unit="%",
            period="2026-Q3",
            as_of="2026-11-30",
            source_type="broker_report",
            source_ref="broker_report:신한투자증권/2026-11-30_포스코인터내셔널_인니팜.md",
            evidence_quote="PT.ARC 발릭파판 정제공장 3분기 가동률 84.5% 달성.",
        )

    good_out = collect_metric_for_guide(
        guide,
        as_of_date="2026-12-13",
        observations_dir=obs_dir,
        runs_path=runs_path,
        research_dir=research_dir,
        extractor=good_extractor,
    )
    assert good_out.found is True
    assert good_out.from_cache is False
    assert good_out.observation is not None
    assert good_out.observation.value == 84.5
    assert len(calls) == 2

    # 3) Second call hits cache with 0 LLM invocations
    cached_out = collect_metric_for_guide(
        guide,
        as_of_date="2026-12-13",
        observations_dir=obs_dir,
        runs_path=runs_path,
        research_dir=research_dir,
        extractor=good_extractor,
    )
    assert cached_out.found is True
    assert cached_out.from_cache is True
    assert len(calls) == 2
    assert len(load_collector_runs(runs_path=runs_path)) == 2


def test_catalog_and_collector_mcp_and_monitor_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Catalog: collector_agent is registered dynamically, but NOT exposed in Stage 1A prompt
    assert is_registered_source("collector_agent", "posco_palm_refinery_utilization")
    assert lookup_source_spec("collector_agent", "none") is None
    assert "collector_agent" not in format_catalog_for_prompt()

    specs_dir = tmp_path / "specs"
    obs_dir = tmp_path / "data" / "observations"
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    gaps_path = tmp_path / "logs" / "db_gaps.jsonl"

    guide = _sample_guide()
    save_collection_guides("047050", [guide], specs_dir=specs_dir, company="포스코인터내셔널")
    record_observation(
        MetricObservation(
            metric_key=guide.query_key,
            ticker="047050",
            period="2026-Q3",
            as_of="2026-11-30",
            value=84.5,
            unit="%",
            value_type="actual",
            source_type="broker_report",
            source_ref="broker_report:신한투자증권/2026-11-30.md",
            evidence_quote="PT.ARC 가동률 84.5%",
            refresh_cycle="quarterly",
        ),
        observations_dir=obs_dir,
    )

    # Direct MCP tool call
    mcp_res = query_custom_metric(
        ticker="047050",
        query_key=guide.query_key,
        as_of_date="2026-12-13",
        company_name="포스코인터내셔널",
        specs_dir=str(specs_dir),
        observations_dir=str(obs_dir),
    )
    assert mcp_res["value"] == 84.5
    assert mcp_res["data_origin"] == "observation_cache"

    # Quality gate accepts collector_agent rule as AUTO_MONITOR
    rule = AssumptionRule(
        hypothesis_id=guide.query_key,
        ticker="047050",
        segment="소재바이오 (인니 팜 / 정제)",
        type="fundamental",
        name="PT.ARC 가동률 90% 달성",
        asset_name="PT.ARC 가동률",
        monitoring_context="정제 가공 마진 확보 핵심 지표",
        monitoring_method="PT.ARC 가동률이 90% 미만이면 경고",
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="MEDIUM",
        condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 90.0, "unit": "%"},
        source={"provider": "collector_agent", "query_key": guide.query_key},
        deadline="2027-12-31",
        status="AUTO_MONITOR",
        evidence_quote="PT.ARC 가동률 목표 90%",
    )
    gated, _ = enforce_quality_gate(rule)
    assert gated.status == "AUTO_MONITOR"
    save_rules("047050", [gated], rules_dir=rules_dir)

    # Point default paths in collector_mcp to tmp_path for E2E monitor_and_compare test
    import mcp_servers.collector_mcp as cmcp

    monkeypatch.setattr(cmcp, "DEFAULT_SPECS_DIR", specs_dir)
    monkeypatch.setattr(cmcp, "DEFAULT_OBSERVATIONS_DIR", obs_dir)

    result = monitor_and_compare(
        "047050",
        use_live_db=True,
        as_of_date=date(2026, 12, 13),
        rules_dir=rules_dir,
        history_path=history_path,
        gaps_path=gaps_path,
    )
    assert result.evaluated_rules == 1
    assert len(result.triggered_alerts) == 1
    assert result.triggered_alerts[0].alert_state == "TRIGGERED"
    assert result.rule_records[0].observed_value == 84.5
