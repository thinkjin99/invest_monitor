import json
from pathlib import Path

from engine.extract_assumptions import extract_assumptions, load_extract_skill
from engine.schemas import AssumptionRule, AssumptionRuleSet
from engine.storage import load_rules

SAMPLE_REPORT_PATH = Path(__file__).parent / "fixtures" / "senex_report_sample.md"
GOLDEN_SET_PATH = Path(__file__).parent / "fixtures" / "senex_golden_set.json"
SKILL_PATH = Path(__file__).parent.parent / "skills" / "extract_assumptions.md"


def test_skill_file_loaded() -> None:
    content = load_extract_skill(SKILL_PATH)
    assert "AUTO_MONITOR" in content
    assert "NEEDS_THRESHOLD" in content
    assert "NO_SOURCE" in content


def test_extract_senex_matches_golden_set(tmp_path: Path) -> None:
    report_text = SAMPLE_REPORT_PATH.read_text(encoding="utf-8")
    golden = json.loads(GOLDEN_SET_PATH.read_text(encoding="utf-8"))
    rules_dir = tmp_path / "rules"

    result = extract_assumptions(
        report_text=report_text,
        ticker="047050",
        rules_dir=rules_dir,
        skill_path=SKILL_PATH,
        prefer_llm=False,
    )

    assert len(result.rule_set.assumptions) == 6
    assert result.upsert.inserted == 6
    assert result.upsert.updated == 0

    extracted_by_id = {r.hypothesis_id: r for r in result.rule_set.assumptions}
    for expected in golden:
        hid = expected["hypothesis_id"]
        assert hid in extracted_by_id
        actual = extracted_by_id[hid]
        assert actual.status == expected["status"]
        assert actual.polarity == expected["polarity"]
        assert actual.condition == expected["condition"]
        assert actual.deadline == expected["deadline"]
        assert len(actual.evidence_quote) > 0


def test_reparse_upsert_updates_existing_hypothesis(tmp_path: Path) -> None:
    report_text = SAMPLE_REPORT_PATH.read_text(encoding="utf-8")
    rules_dir = tmp_path / "rules"

    extract_assumptions(
        report_text=report_text,
        ticker="047050",
        rules_dir=rules_dir,
        skill_path=SKILL_PATH,
        prefer_llm=False,
    )

    updated_report = report_text.replace("9.50억원/억cf", "9.80억원/억cf")
    second = extract_assumptions(
        report_text=updated_report,
        ticker="047050",
        rules_dir=rules_dir,
        skill_path=SKILL_PATH,
        prefer_llm=False,
    )

    assert second.upsert.inserted == 0
    assert second.upsert.updated == 6
    assert second.upsert.total == 6

    persisted = {r.hypothesis_id: r for r in load_rules("047050", rules_dir=rules_dir)}
    assert persisted["senex_krw_unit_cost_cap"].condition["target_value"] == 9.80


def test_custom_extractor_handles_no_source(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"

    def mock_extractor(
        report_text: str, ticker: str, image_paths: list[Path] | None, system_prompt: str
    ) -> AssumptionRuleSet:
        assert "NO_SOURCE" in system_prompt
        return AssumptionRuleSet(
            ticker=ticker,
            assumptions=[
                AssumptionRule(
                    hypothesis_id="custom_no_source_metric",
                    ticker=ticker,
                    segment="신규 사업",
                    type="fundamental",
                    name="비공개 계약 단가",
                    monitoring_context="외부 데이터 수집원 부재",
                    polarity="BAD",
                    severity="MEDIUM",
                    condition={
                        "eval_mode": "NUMERIC",
                        "operator": "<",
                        "target_value": 50.0,
                        "unit": "USD",
                    },
                    source={"provider": "none", "query_key": "unavailable"},
                    deadline="2026-12-31",
                    status="NO_SOURCE",
                    evidence_quote="비공개 단가 50달러 미만 시 수익성 훼손 (p.5)",
                )
            ],
        )

    res = extract_assumptions(
        report_text="dummy",
        ticker="005930",
        rules_dir=rules_dir,
        skill_path=SKILL_PATH,
        extractor=mock_extractor,
    )
    assert res.upsert.inserted == 1
    loaded = load_rules("005930", rules_dir=rules_dir)
    assert loaded[0].status == "NO_SOURCE"
