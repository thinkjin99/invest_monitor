import json
from pathlib import Path

import pytest

from engine.schemas import AssumptionRule
from engine.spec_markdown import (
    SpecMarkdownParseError,
    load_spec_markdown,
    parse_spec_markdown,
    render_spec_markdown,
    upsert_spec_markdown,
)

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "golden_set"
LEGACY_SENEX_PATH = Path(__file__).parent / "fixtures" / "senex_golden_set.json"


def test_all_four_golden_sets_md_to_json_exact_match() -> None:
    """4종목 17개 골든 Spec MD를 파싱한 결과가 골든 JSON과 100% 무손실 일치하는지 검증한다."""
    json_files = sorted(GOLDEN_DIR.glob("*.json"))
    assert len(json_files) == 4

    total_checked = 0
    for json_path in json_files:
        md_path = json_path.with_suffix(".md")
        expected_rules = [
            AssumptionRule.model_validate(item)
            for item in json.loads(json_path.read_text(encoding="utf-8"))
        ]
        parsed_doc = parse_spec_markdown(md_path.read_text(encoding="utf-8"))

        assert parsed_doc.metadata.ticker == expected_rules[0].ticker
        assert len(parsed_doc.rule_set.assumptions) == len(expected_rules)

        for exp, act in zip(expected_rules, parsed_doc.rule_set.assumptions):
            assert act.model_dump() == exp.model_dump(), (
                f"Mismatch in {md_path.name} / {exp.hypothesis_id}"
            )
            total_checked += 1

    assert total_checked == 17


def test_all_four_golden_sets_json_md_json_roundtrip() -> None:
    """4종목 17개 골든 JSON -> render_spec_markdown -> parse_spec_markdown 100% 무손실 Round-trip."""
    for json_path in sorted(GOLDEN_DIR.glob("*.json")):
        expected_rules = [
            AssumptionRule.model_validate(item)
            for item in json.loads(json_path.read_text(encoding="utf-8"))
        ]
        rendered = render_spec_markdown(
            expected_rules,
            ticker=expected_rules[0].ticker,
            company="테스트종목",
            source_note="sample.md",
            updated_at="2026-12-11",
        )
        reparsed = parse_spec_markdown(rendered)
        assert [r.model_dump() for r in reparsed.rule_set.assumptions] == [
            r.model_dump() for r in expected_rules
        ]


def test_legacy_senex_sub_metric_and_lag_roundtrip() -> None:
    """sub_metric과 lag_months, EVENT 키워드가 포함된 레거시 세넥스 6건도 무손실 Round-trip된다."""
    rules = [
        AssumptionRule.model_validate(item)
        for item in json.loads(LEGACY_SENEX_PATH.read_text(encoding="utf-8"))
    ]
    rendered = render_spec_markdown(rules, ticker="047050", updated_at="2026-12-11")
    reparsed = parse_spec_markdown(rendered)

    assert len(reparsed.rule_set.assumptions) == len(rules)
    for exp, act in zip(rules, reparsed.rule_set.assumptions):
        assert act.hypothesis_id == exp.hypothesis_id
        assert act.status == exp.status
        assert act.condition == exp.condition
        assert act.source == exp.source
        assert act.deadline == exp.deadline
        assert act.evidence_quote == exp.evidence_quote


def test_human_manual_edit_lenient_parsing() -> None:
    """사람이 Obsidian에서 백틱을 빼거나 공백을 바꾸고 수치/상태를 수정해도 정상 파싱된다."""
    edited_md = """---
ticker: 047050
company: 포스코인터내셔널
source_note: manual.md
updated_at: 2026-12-11
---

# 047050 모니터링 가정 명세

### [AUTO_MONITOR] WTI 기준선 수동 조정 (posco_wti_manual)
- **자산/대상**: 국제 유가 (WTI)
- **부문/종류**: 세넥스 | asset
- **영향/중요도**: BAD / HIGH
- **실행방식**: DETERMINISTIC
- **데이터출처**: market_mcp : eia_wti_monthly_avg
- **유효기한**: 2027-01-31
- **맥락**: 수동으로 임계치를 83.06에서 80.0으로 하향 조정
- **모니터링 방법**: 4개월 시차 WTI 80.0 미만 시 경고
- **정형조건**: NUMERIC | < 80.0 USD/bbl | lag_months=4
- **근거 원문**:
  > 수동 수정 테스트 원문
"""
    doc = parse_spec_markdown(edited_md)
    assert len(doc.rule_set.assumptions) == 1
    rule = doc.rule_set.assumptions[0]
    assert rule.hypothesis_id == "posco_wti_manual"
    assert rule.status == "AUTO_MONITOR"
    assert rule.condition == {
        "eval_mode": "NUMERIC",
        "operator": "<",
        "target_value": 80.0,
        "unit": "USD/bbl",
        "lag_months": 4,
    }
    assert rule.source == {"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"}


def test_parse_error_reports_line_and_hypothesis_id() -> None:
    bad_md = """---
ticker: 047050
---

### [AUTO_MONITOR] 깨진 조건 테스트 (`broken_rule_id`)
- **자산 / 대상**: WTI
- **부문 / 종류**: 세넥스 | `asset`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `market_mcp` : `eia_wti_monthly_avg`
- **유효 기한**: `2026-12-31`
- **맥락**: 테스트
- **모니터링 방법**: 테스트
- **정형 조건**: `NUMERIC | invalid_expr`
- **근거 원문**:
  > 테스트 원문
"""
    with pytest.raises(SpecMarkdownParseError) as exc_info:
        parse_spec_markdown(bad_md)

    err = exc_info.value
    assert err.hypothesis_id == "broken_rule_id"
    assert err.line_no == 14


def test_upsert_spec_markdown_merges_by_hypothesis_id(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    r1 = AssumptionRule(
        hypothesis_id="rule_a",
        ticker="047050",
        segment="세넥스",
        type="asset",
        name="가설 A",
        asset_name="WTI",
        monitoring_context="초기 맥락",
        monitoring_method="WTI < 83",
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition={"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.0, "unit": "USD/bbl"},
        source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="초기 원문",
    )
    path1, merged1, ins1, upd1 = upsert_spec_markdown(
        "047050",
        [r1],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        source_note="note1.md",
        updated_at="2026-12-11",
    )
    assert path1.exists()
    assert (ins1, upd1, len(merged1)) == (1, 0, 1)

    r1_updated = r1.model_copy(
        update={
            "condition": {"eval_mode": "NUMERIC", "operator": "<", "target_value": 80.0, "unit": "USD/bbl"}
        }
    )
    r2 = r1.model_copy(update={"hypothesis_id": "rule_b", "name": "가설 B"})

    _, merged2, ins2, upd2 = upsert_spec_markdown(
        "047050",
        [r1_updated, r2],
        specs_dir=specs_dir,
        updated_at="2026-12-11",
    )
    assert (ins2, upd2, len(merged2)) == (1, 1, 2)

    loaded = load_spec_markdown("047050", specs_dir=specs_dir)
    assert loaded is not None
    assert loaded.metadata.company == "포스코인터내셔널"
    assert [r.hypothesis_id for r in loaded.rule_set.assumptions] == ["rule_a", "rule_b"]
    assert loaded.rule_set.assumptions[0].condition["target_value"] == 80.0


def test_source_broker_and_date_roundtrip() -> None:
    rule = AssumptionRule(
        hypothesis_id="broker_cite_rule",
        ticker="004170",
        segment="백화점",
        type="asset",
        name="목표 주가 도달",
        asset_name="신세계 종가",
        monitoring_context="밸류에이션 목표",
        monitoring_method="종가 >= 369000",
        execution_mode="DETERMINISTIC",
        polarity="GOOD",
        severity="MEDIUM",
        condition={"eval_mode": "NUMERIC", "operator": ">=", "target_value": 369000.0, "unit": "KRW"},
        source={"provider": "market_mcp", "query_key": "004170_close_price"},
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="목표 주가 369,000원 제시",
        source_broker="삼성증권",
        source_date="2026-01-22",
    )
    md = render_spec_markdown([rule], ticker="004170", company="신세계", updated_at="2026-12-11")
    assert "- **근거 리포트**: 삼성증권 (2026-01-22)" in md
    parsed = parse_spec_markdown(md)
    assert parsed.rule_set.assumptions[0].source_broker == "삼성증권"
    assert parsed.rule_set.assumptions[0].source_date == "2026-01-22"
    assert parsed.rule_set.assumptions[0].model_dump() == rule.model_dump()
