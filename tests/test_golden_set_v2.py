from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.schemas import AssumptionRule, enforce_quality_gate
from engine.spec_markdown import parse_spec_markdown, render_spec_markdown

GOLDEN_V2_DIR = Path(__file__).parent / "fixtures" / "golden_set_v2"


def _golden_v2_pairs() -> list[tuple[Path, Path]]:
    pairs: list[tuple[Path, Path]] = []
    for md_path in sorted(GOLDEN_V2_DIR.glob("*.md")):
        json_path = md_path.with_suffix(".json")
        pairs.append((md_path, json_path))
    return pairs


def test_golden_set_v2_has_posco_baseline() -> None:
    assert (GOLDEN_V2_DIR / "047050_posco_intl.md").exists()
    assert (GOLDEN_V2_DIR / "047050_posco_intl.json").exists()


@pytest.mark.parametrize("md_path,json_path", _golden_v2_pairs(), ids=lambda p: p.name if isinstance(p, Path) else str(p))
def test_golden_set_v2_md_json_lossless_parity_and_quality_gate(md_path: Path, json_path: Path) -> None:
    assert json_path.exists(), f"Missing paired JSON for {md_path.name}"

    parsed = parse_spec_markdown(md_path.read_text(encoding="utf-8"))
    assert parsed.metadata.scope == "final"
    assert parsed.metadata.active_window_days == 90
    assert (parsed.metadata.active_broker_count or 0) >= 3

    expected_raw = json.loads(json_path.read_text(encoding="utf-8"))
    expected_rules = [AssumptionRule.model_validate(item) for item in expected_raw]
    assert len(parsed.rule_set.assumptions) == len(expected_rules)

    for parsed_rule, expected_rule in zip(parsed.rule_set.assumptions, expected_rules):
        assert parsed_rule.model_dump(mode="json") == expected_rule.model_dump(mode="json")
        assert parsed_rule.consensus_count is not None and parsed_rule.consensus_count >= 1
        assert parsed_rule.active_broker_count is not None and parsed_rule.active_broker_count >= parsed_rule.consensus_count
        assert len(parsed_rule.source_brokers) == parsed_rule.consensus_count

        gated, reason = enforce_quality_gate(parsed_rule, require_registered_source=True)
        assert reason is None, f"Quality gate adjusted {parsed_rule.hypothesis_id}: {reason}"
        assert gated.status == parsed_rule.status

    # 무손실 Round-trip 검증 (MD -> Parse -> Render -> Parse)
    rerendered = render_spec_markdown(
        parsed.rule_set.assumptions,
        ticker=parsed.metadata.ticker,
        company=parsed.metadata.company,
        source_note=parsed.metadata.source_note,
        updated_at=parsed.metadata.updated_at,
        scope=parsed.metadata.scope,
        active_window_days=parsed.metadata.active_window_days or 90,
        active_broker_count=parsed.metadata.active_broker_count,
        consensus_threshold=parsed.metadata.consensus_threshold or 0.35,
    )
    reparsed = parse_spec_markdown(rerendered)
    assert [r.model_dump(mode="json") for r in reparsed.rule_set.assumptions] == [
        r.model_dump(mode="json") for r in expected_rules
    ]
