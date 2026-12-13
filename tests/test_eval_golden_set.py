from pathlib import Path

from engine.eval_golden_set import (
    evaluate_all_golden_sets,
    evaluate_all_stage1_and_stage2,
    evaluate_stage2_golden_compile,
)
from engine.schemas import AssumptionRule, AssumptionRuleSet

PROJECT_ROOT = Path(__file__).parent.parent


def _perfect_mock(golden_rules: list[AssumptionRule]):
    def _extract(
        report_text: str,
        ticker: str,
        image_paths: list[Path] | None,
        system_prompt: str,
    ) -> AssumptionRuleSet:
        assert len(report_text) > 0
        assert "=== AGENT ROLE ===" in system_prompt
        assert "=== REFERENCE DATE (as_of_date) ===" in system_prompt
        return AssumptionRuleSet(ticker=ticker, assumptions=golden_rules)

    return _extract


def test_golden_set_evaluator_perfect_baseline(tmp_path: Path) -> None:
    report = evaluate_all_golden_sets(
        project_root=PROJECT_ROOT,
        tmp_rules_dir=tmp_path / "eval_rules",
        extractor_factory=_perfect_mock,
        prefer_llm=False,
    )

    assert len(report.results) == 4
    assert report.overall_recall == 1.0
    assert report.overall_status_accuracy == 1.0
    assert report.overall_condition_accuracy == 1.0


def test_stage2_golden_compile_100_percent(tmp_path: Path) -> None:
    """[Stage 2 단독] 4종목 17개 골든 Spec MD -> JSON 컴파일이 100% 무손실인지 검증한다."""
    report = evaluate_stage2_golden_compile(
        project_root=PROJECT_ROOT,
        tmp_dir=tmp_path / "stage2",
    )
    assert len(report.results) == 4
    assert report.overall_accuracy == 1.0
    assert all(r.accuracy == 1.0 for r in report.results)


def test_stage1_and_stage2_integrated_two_stage_baseline(tmp_path: Path) -> None:
    """[Stage 1+2 통합] 원문 -> specs/{ticker}.md -> rules/{ticker}.json 전체 2단계 흐름을 검증한다."""
    report = evaluate_all_stage1_and_stage2(
        project_root=PROJECT_ROOT,
        tmp_dir=tmp_path / "two_stage",
        extractor_factory=_perfect_mock,
        prefer_llm=False,
    )
    assert len(report.results) == 4
    assert report.overall_recall == 1.0
    assert report.overall_status_accuracy == 1.0
    assert report.overall_condition_accuracy == 1.0
    assert report.overall_source_accuracy == 1.0
    for ticker in ("047050", "004170", "010060", "000660"):
        assert (tmp_path / "two_stage" / "specs" / f"{ticker}.md").exists()
        assert (tmp_path / "two_stage" / "rules" / f"{ticker}.json").exists()
