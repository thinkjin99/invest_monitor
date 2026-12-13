from __future__ import annotations

from pathlib import Path

import pytest

from engine.schemas import AssumptionRule
from engine.spec_markdown import (
    SpecMarkdownParseError,
    load_final_spec_markdown,
    save_final_spec_markdown,
)
from engine.spec_sync import (
    discover_registered_tickers,
    preview_markdown_diff,
    save_and_compile_final_markdown,
    update_rule_and_sync_spec,
)
from engine.storage import load_rules, save_rules


def _sample_rules() -> list[AssumptionRule]:
    return [
        AssumptionRule(
            hypothesis_id="wti_floor",
            ticker="047050",
            name="WTI 유가 방어선",
            segment="세넥스",
            asset_name="국제 유가 (WTI)",
            type="asset",
            monitoring_context="판가 연동 핵심 변수",
            monitoring_method="WTI 월평균이 75.0 USD/bbl 미만이면 경고",
            execution_mode="DETERMINISTIC",
            condition={
                "eval_mode": "NUMERIC",
                "operator": "<",
                "target_value": 75.0,
                "unit": "USD/bbl",
                "lag_months": 4,
            },
            source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
            polarity="BAD",
            severity="HIGH",
            deadline="2026-12-31",
            status="AUTO_MONITOR",
            evidence_quote="WTI $75 하회 시 마진 축소",
            source_brokers=["삼성증권(2026-11-10)", "키움증권(2026-11-12)"],
            consensus_count=2,
            active_broker_count=3,
            broker_values=[74.0, 76.0],
        ),
        AssumptionRule(
            hypothesis_id="gas_price_cap",
            ticker="047050",
            name="호주 가스 가격 상한",
            segment="세넥스",
            asset_name="호주 가스 가격",
            type="fundamental",
            monitoring_context="내수 판매가 변동",
            monitoring_method="임계치 미확정",
            execution_mode="DETERMINISTIC",
            condition={},
            source={"provider": "market_mcp", "query_key": "senex_quarterly_production"},
            polarity="BAD",
            severity="MEDIUM",
            deadline="2026-12-31",
            status="NEEDS_THRESHOLD",
            evidence_quote="호주 가스 가격 변동 주의",
        ),
        AssumptionRule(
            hypothesis_id="cpo_price_drop",
            ticker="047050",
            name="팜오일(CPO) 가격 하락",
            segment="인니팜",
            asset_name="CPO 현물가",
            type="asset",
            monitoring_context="팜 사업부 수익성 핵심",
            monitoring_method="CPO 가격이 900 USD/톤 미만이면 경고",
            execution_mode="DETERMINISTIC",
            condition={
                "eval_mode": "NUMERIC",
                "operator": "<",
                "target_value": 900.0,
                "unit": "USD/톤",
            },
            source={},
            polarity="BAD",
            severity="MEDIUM",
            deadline="2026-12-31",
            status="NO_SOURCE",
            evidence_quote="CPO $900 하회 시 이익 감소",
        ),
    ]


def test_discover_registered_tickers_unions_all_sources(tmp_path: Path) -> None:
    research_dir = tmp_path / "research"
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"

    # 1) research/ only
    p1 = research_dir / "신세계" / "삼성증권" / "2026-11-10_신세계_점검.md"
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text("본문", encoding="utf-8")

    # 2) specs/ with final.md + broker
    save_final_spec_markdown("047050", _sample_rules(), specs_dir=specs_dir, company="포스코인터내셔널")
    broker_p = specs_dir / "047050" / "brokers" / "삼성증권.md"
    broker_p.parent.mkdir(parents=True, exist_ok=True)
    broker_p.write_text("# dummy", encoding="utf-8")

    # 3) rules/ only
    save_rules("010060", [], rules_dir=rules_dir)

    items = discover_registered_tickers(
        research_dir=research_dir,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
    )
    by_tk = {i.ticker: i for i in items}
    assert set(by_tk.keys()) == {"004170", "047050", "010060"}
    assert by_tk["004170"].has_research is True
    assert by_tk["004170"].company == "신세계"
    assert by_tk["047050"].has_final_spec is True
    assert by_tk["047050"].broker_count == 1
    assert by_tk["010060"].has_rules_json is True


def test_update_needs_threshold_syncs_final_md_and_rules_json_with_manual_lock(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    rules = _sample_rules()
    save_final_spec_markdown("047050", rules, specs_dir=specs_dir, company="포스코인터내셔널")
    save_rules("047050", rules, rules_dir=rules_dir)

    res = update_rule_and_sync_spec(
        "047050",
        "gas_price_cap",
        {
            "status": "AUTO_MONITOR",
            "condition": {
                "eval_mode": "NUMERIC",
                "operator": "<",
                "target_value": 12.0,
                "unit": "AUD/GJ",
            },
            "monitoring_method": "호주 가스 판매가가 12.0 AUD/GJ 미만이면 경고",
        },
        lock_manual=True,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        as_of_date="2026-12-11",
    )

    assert res.updated_rule is not None
    assert res.updated_rule.status == "AUTO_MONITOR"
    assert res.updated_rule.manual_lock is True

    # final.md와 rules/{ticker}.json 양쪽 모두 동일하게 동기화되어야 함
    final_doc = load_final_spec_markdown("047050", specs_dir=specs_dir)
    assert final_doc is not None
    final_by_id = {r.hypothesis_id: r for r in final_doc.rule_set.assumptions}
    assert final_by_id["gas_price_cap"].status == "AUTO_MONITOR"
    assert final_by_id["gas_price_cap"].manual_lock is True
    assert final_by_id["gas_price_cap"].condition["target_value"] == 12.0

    json_rules = {r.hypothesis_id: r for r in load_rules("047050", rules_dir=rules_dir)}
    assert json_rules["gas_price_cap"].status == "AUTO_MONITOR"
    assert json_rules["gas_price_cap"].manual_lock is True
    assert json_rules["gas_price_cap"].condition["target_value"] == 12.0
    assert any(d.hypothesis_id == "gas_price_cap" and d.change_type == "RULE_MODIFIED" for d in res.diff_items)


def test_update_no_source_syncs_and_promotes_to_auto_monitor(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    rules = _sample_rules()
    save_final_spec_markdown("047050", rules, specs_dir=specs_dir, company="포스코인터내셔널")
    save_rules("047050", rules, rules_dir=rules_dir)

    res = update_rule_and_sync_spec(
        "047050",
        "cpo_price_drop",
        {
            "source": {"provider": "market_mcp", "query_key": "cpo_spot_price"},
            "status": "AUTO_MONITOR",
        },
        lock_manual=True,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
    )

    assert res.updated_rule is not None
    assert res.updated_rule.status == "AUTO_MONITOR"
    assert res.updated_rule.manual_lock is True
    assert res.updated_rule.source == {"provider": "market_mcp", "query_key": "cpo_spot_price"}

    json_rules = {r.hypothesis_id: r for r in load_rules("047050", rules_dir=rules_dir)}
    assert json_rules["cpo_price_drop"].source["query_key"] == "cpo_spot_price"
    assert json_rules["cpo_price_drop"].manual_lock is True


def test_inline_markdown_preview_and_save_compile(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    rules = _sample_rules()
    final_path = save_final_spec_markdown("047050", rules, specs_dir=specs_dir, company="포스코인터내셔널")
    save_rules("047050", rules, rules_dir=rules_dir)

    edited_md = final_path.read_text(encoding="utf-8").replace("< 75.0 USD/bbl", "< 70.0 USD/bbl")
    parsed_rules, preview_diffs = preview_markdown_diff("047050", edited_md, rules_dir=rules_dir)
    assert len(parsed_rules) == 3
    assert any(d.hypothesis_id == "wti_floor" and d.change_type == "RULE_MODIFIED" for d in preview_diffs)

    sync_res = save_and_compile_final_markdown(
        "047050",
        edited_md,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
    )
    compiled_by_id = {r.hypothesis_id: r for r in load_rules("047050", rules_dir=rules_dir)}
    assert compiled_by_id["wti_floor"].condition["target_value"] == 70.0
    assert len(sync_res.diff_items) == 1

    # 잘못된 ticker frontmatter는 거부되어야 함
    bad_md = edited_md.replace("ticker: 047050", "ticker: 999999", 1)
    with pytest.raises(SpecMarkdownParseError):
        save_and_compile_final_markdown("047050", bad_md, specs_dir=specs_dir, rules_dir=rules_dir)
