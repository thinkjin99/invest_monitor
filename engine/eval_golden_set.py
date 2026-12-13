from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from engine.extract_assumptions import (
    DEFAULT_EXTRACT_SKILL_PATH,
    DEFAULT_EXTRACTOR_ROLE_PATH,
    ExtractorFn,
    compile_spec_to_rules,
    extract_assumptions,
    extract_to_spec_markdown,
)
from engine.schemas import AssumptionRule
from engine.spec_markdown import parse_spec_markdown

DEFAULT_RESEARCH_DIR = Path("research")

GOLDEN_SOURCES: dict[str, dict[str, str]] = {
    "047050": {
        "golden_file": "tests/fixtures/golden_set/047050_posco_intl.json",
        "golden_md": "tests/fixtures/golden_set/047050_posco_intl.md",
        "report_file": "research/포스코인터내셔널/2026-12-08-포스코인터내셔널-미얀마와-호주-4분기-판매가.md",
        "fallback_report": "tests/fixtures/senex_report_sample.md",
    },
    "004170": {
        "golden_file": "tests/fixtures/golden_set/004170_shinsegae.json",
        "golden_md": "tests/fixtures/golden_set/004170_shinsegae.md",
        "report_file": "research/신세계/2026-09-28-신세계-내수지속성-성과급-투자가설-종합검토.md",
        "fallback_report": "",
    },
    "010060": {
        "golden_file": "tests/fixtures/golden_set/010060_oci_holdings.json",
        "golden_md": "tests/fixtures/golden_set/010060_oci_holdings.md",
        "report_file": "research/OCI홀딩스/2026-09-15-OCI홀딩스-MIP와-LTA-실현가격.md",
        "fallback_report": "",
    },
    "000660": {
        "golden_file": "tests/fixtures/golden_set/000660_sk_hynix.json",
        "golden_md": "tests/fixtures/golden_set/000660_sk_hynix.md",
        "report_file": "research/SK하이닉스/2026-10-28-SK하이닉스-3Q-LTA-valuation-review.md",
        "fallback_report": "",
    },
}


@dataclass(frozen=True)
class TickerEvalScore:
    ticker: str
    expected_count: int
    extracted_count: int
    matched_count: int
    exact_id_match_count: int
    status_match_count: int
    condition_match_count: int
    source_match_count: int
    polarity_match_count: int
    deadline_match_count: int
    evidence_present_count: int
    recall: float
    status_accuracy: float
    condition_accuracy: float
    source_accuracy: float
    polarity_accuracy: float
    deadline_accuracy: float
    mode: str


@dataclass(frozen=True)
class GoldenSetEvalReport:
    results: list[TickerEvalScore]
    overall_recall: float
    overall_status_accuracy: float
    overall_condition_accuracy: float
    overall_source_accuracy: float
    overall_polarity_accuracy: float
    overall_deadline_accuracy: float


def _norm_unit(unit: object) -> str:
    return str(unit or "").strip().lower().replace(" ", "")


def _conditions_match(expected: dict, actual: dict) -> bool:
    if expected.get("eval_mode") != actual.get("eval_mode"):
        return False

    mode = expected.get("eval_mode")
    if mode == "NUMERIC":
        if expected.get("operator") != actual.get("operator"):
            return False
        exp_val = expected.get("target_value")
        act_val = actual.get("target_value")
        if exp_val is None or act_val is None:
            return False
        if not math.isclose(float(exp_val), float(act_val), rel_tol=1e-4, abs_tol=1e-6):
            return False
        if expected.get("unit") and _norm_unit(expected.get("unit")) != _norm_unit(actual.get("unit")):
            return False
        if expected.get("lag_months") is not None and expected.get("lag_months") != actual.get("lag_months"):
            return False
        exp_sub = expected.get("sub_metric")
        if isinstance(exp_sub, dict):
            act_sub = actual.get("sub_metric")
            if not isinstance(act_sub, dict):
                return False
            if exp_sub.get("operator") != act_sub.get("operator"):
                return False
            if not math.isclose(
                float(exp_sub.get("target_value", 0)),
                float(act_sub.get("target_value", -999999)),
                rel_tol=1e-4,
                abs_tol=1e-6,
            ):
                return False
        return True

    if mode == "EVENT":
        exp_kws = {str(k).strip().lower() for k in expected.get("keywords", []) if str(k).strip()}
        act_kws = {str(k).strip().lower() for k in actual.get("keywords", []) if str(k).strip()}
        if not exp_kws:
            return True
        return bool(exp_kws & act_kws)

    return True


def _sources_match(expected: dict, actual: dict) -> bool:
    return (
        str(expected.get("provider", "")).strip() == str(actual.get("provider", "")).strip()
        and str(expected.get("query_key", "")).strip() == str(actual.get("query_key", "")).strip()
    )


def _same_numeric_target(expected: dict, actual: dict) -> bool:
    if expected.get("eval_mode") != "NUMERIC" or actual.get("eval_mode") != "NUMERIC":
        return False
    exp_val = expected.get("target_value")
    act_val = actual.get("target_value")
    if exp_val is None or act_val is None:
        return False
    if not math.isclose(float(exp_val), float(act_val), rel_tol=1e-3, abs_tol=1e-6):
        return False
    if expected.get("unit") and actual.get("unit"):
        return _norm_unit(expected.get("unit")) == _norm_unit(actual.get("unit"))
    return True


def _match_extracted_rule(
    exp: AssumptionRule,
    by_id: dict[str, AssumptionRule],
    unmatched_pool: list[AssumptionRule],
) -> tuple[AssumptionRule | None, bool]:
    """hypothesis_id 완전 일치 -> type+condition 일치 -> 동일 target_value 또는 동일 non-none source 순으로 매칭한다."""
    exact = by_id.get(exp.hypothesis_id)
    if exact is not None:
        if exact in unmatched_pool:
            unmatched_pool.remove(exact)
        return exact, True

    for candidate in unmatched_pool:
        if candidate.type == exp.type and _conditions_match(exp.condition, candidate.condition):
            unmatched_pool.remove(candidate)
            return candidate, False

    for candidate in unmatched_pool:
        if _same_numeric_target(exp.condition, candidate.condition):
            unmatched_pool.remove(candidate)
            return candidate, False

    exp_prov = str(exp.source.get("provider", "")).strip()
    exp_qk = str(exp.source.get("query_key", "")).strip()
    if exp_prov and exp_prov != "none" and exp_qk and exp_qk != "none":
        for candidate in unmatched_pool:
            if _sources_match(exp.source, candidate.source):
                unmatched_pool.remove(candidate)
                return candidate, False

    return None, False


def evaluate_ticker_against_golden_set(
    ticker: str,
    golden_rules: list[AssumptionRule],
    report_text: str,
    rules_dir: Path,
    role_path: Path = DEFAULT_EXTRACTOR_ROLE_PATH,
    skill_path: Path = DEFAULT_EXTRACT_SKILL_PATH,
    extractor: ExtractorFn | None = None,
    prefer_llm: bool = True,
) -> TickerEvalScore:
    """단일 종목 리포트를 파싱해 골든셋 대비 재현율·상태·조건·출처·영향·기한 정확도를 채점한다."""
    res = extract_assumptions(
        report_text=report_text,
        ticker=ticker,
        rules_dir=rules_dir,
        role_path=role_path,
        skill_path=skill_path,
        extractor=extractor,
        prefer_llm=prefer_llm,
    )

    extracted = res.rule_set.assumptions
    by_id = {r.hypothesis_id: r for r in extracted}
    unmatched_pool = list(extracted)

    matched = 0
    exact_id = 0
    status_ok = 0
    cond_ok = 0
    src_ok = 0
    pol_ok = 0
    deadline_ok = 0
    evidence_ok = sum(1 for r in extracted if bool(r.evidence_quote.strip()))

    for exp in golden_rules:
        act, is_exact = _match_extracted_rule(exp, by_id, unmatched_pool)
        if act is None:
            continue
        matched += 1
        if is_exact:
            exact_id += 1
        if act.status == exp.status:
            status_ok += 1
        if _conditions_match(exp.condition, act.condition):
            cond_ok += 1
        if _sources_match(exp.source, act.source):
            src_ok += 1
        if act.polarity == exp.polarity:
            pol_ok += 1
        if act.deadline == exp.deadline:
            deadline_ok += 1

    total = max(len(golden_rules), 1)
    return TickerEvalScore(
        ticker=ticker,
        expected_count=len(golden_rules),
        extracted_count=len(extracted),
        matched_count=matched,
        exact_id_match_count=exact_id,
        status_match_count=status_ok,
        condition_match_count=cond_ok,
        source_match_count=src_ok,
        polarity_match_count=pol_ok,
        deadline_match_count=deadline_ok,
        evidence_present_count=evidence_ok,
        recall=round(matched / total, 4),
        status_accuracy=round(status_ok / total, 4),
        condition_accuracy=round(cond_ok / total, 4),
        source_accuracy=round(src_ok / total, 4),
        polarity_accuracy=round(pol_ok / total, 4),
        deadline_accuracy=round(deadline_ok / total, 4),
        mode=res.mode,
    )


def evaluate_all_golden_sets(
    project_root: Path = Path("."),
    tmp_rules_dir: Path | None = None,
    extractor_factory: Callable[[list[AssumptionRule]], ExtractorFn] | None = None,
    prefer_llm: bool = True,
) -> GoldenSetEvalReport:
    """4종목 전체 골든셋을 순회하며 일괄 채점 리포트를 생성한다."""
    rules_dir = tmp_rules_dir or (project_root / ".eval_rules")
    scores: list[TickerEvalScore] = []

    for ticker, cfg in GOLDEN_SOURCES.items():
        golden_path = project_root / cfg["golden_file"]
        raw = json.loads(golden_path.read_text(encoding="utf-8"))
        golden_rules = [AssumptionRule.model_validate(item) for item in raw]

        report_file = project_root / cfg["report_file"]
        if report_file.exists():
            report_text = report_file.read_text(encoding="utf-8")
        elif cfg["fallback_report"] and (project_root / cfg["fallback_report"]).exists():
            report_text = (project_root / cfg["fallback_report"]).read_text(encoding="utf-8")
        else:
            report_text = "\n".join(r.evidence_quote for r in golden_rules)

        custom_ext = extractor_factory(golden_rules) if extractor_factory else None
        score = evaluate_ticker_against_golden_set(
            ticker=ticker,
            golden_rules=golden_rules,
            report_text=report_text,
            rules_dir=rules_dir,
            role_path=project_root / DEFAULT_EXTRACTOR_ROLE_PATH,
            skill_path=project_root / DEFAULT_EXTRACT_SKILL_PATH,
            extractor=custom_ext,
            prefer_llm=prefer_llm,
        )
        scores.append(score)

    total_expected = max(sum(s.expected_count for s in scores), 1)
    return GoldenSetEvalReport(
        results=scores,
        overall_recall=round(sum(s.matched_count for s in scores) / total_expected, 4),
        overall_status_accuracy=round(sum(s.status_match_count for s in scores) / total_expected, 4),
        overall_condition_accuracy=round(sum(s.condition_match_count for s in scores) / total_expected, 4),
        overall_source_accuracy=round(sum(s.source_match_count for s in scores) / total_expected, 4),
        overall_polarity_accuracy=round(sum(s.polarity_match_count for s in scores) / total_expected, 4),
        overall_deadline_accuracy=round(sum(s.deadline_match_count for s in scores) / total_expected, 4),
    )


@dataclass(frozen=True)
class Stage2TickerScore:
    ticker: str
    expected_count: int
    parsed_count: int
    exact_match_count: int
    accuracy: float


@dataclass(frozen=True)
class Stage2EvalReport:
    results: list[Stage2TickerScore]
    overall_accuracy: float


def evaluate_stage2_golden_compile(
    project_root: Path = Path("."),
    tmp_dir: Path | None = None,
) -> Stage2EvalReport:
    """[Stage 2 단독 채점] 골든 Spec MD -> parse_spec_markdown -> compile_spec_to_rules 결과를 골든 JSON과 1:1 대조한다."""
    work_dir = tmp_dir or (project_root / ".eval_stage2_md_to_json")
    specs_dir = work_dir / "specs"
    rules_dir = work_dir / "rules"
    specs_dir.mkdir(parents=True, exist_ok=True)
    rules_dir.mkdir(parents=True, exist_ok=True)

    scores: list[Stage2TickerScore] = []
    for ticker, cfg in GOLDEN_SOURCES.items():
        golden_json_path = project_root / cfg["golden_file"]
        golden_md_path = project_root / cfg["golden_md"]
        expected_rules = [
            AssumptionRule.model_validate(item)
            for item in json.loads(golden_json_path.read_text(encoding="utf-8"))
        ]

        md_text = golden_md_path.read_text(encoding="utf-8")
        # parse_spec_markdown 검증 + compile_spec_to_rules 실행
        (specs_dir / f"{ticker}.md").write_text(md_text, encoding="utf-8")
        compiled = compile_spec_to_rules(
            ticker=ticker,
            specs_dir=specs_dir,
            rules_dir=rules_dir,
            require_registered_source=False,
        )
        parsed = compiled.rule_set.assumptions

        exact = 0
        parsed_by_id = {r.hypothesis_id: r for r in parsed}
        for exp in expected_rules:
            act = parsed_by_id.get(exp.hypothesis_id)
            if act is not None and act.model_dump() == exp.model_dump():
                exact += 1

        total = max(len(expected_rules), 1)
        scores.append(
            Stage2TickerScore(
                ticker=ticker,
                expected_count=len(expected_rules),
                parsed_count=len(parsed),
                exact_match_count=exact,
                accuracy=round(exact / total, 4),
            )
        )

    total_expected = max(sum(s.expected_count for s in scores), 1)
    overall = round(sum(s.exact_match_count for s in scores) / total_expected, 4)
    return Stage2EvalReport(results=scores, overall_accuracy=overall)


def evaluate_all_stage1_and_stage2(
    project_root: Path = Path("."),
    tmp_dir: Path | None = None,
    extractor_factory: Callable[[list[AssumptionRule]], ExtractorFn] | None = None,
    prefer_llm: bool = True,
) -> GoldenSetEvalReport:
    """[Stage 1+2 통합 채점] research/ 원문 리포트 -> Stage 1(Spec MD) -> Stage 2(JSON 컴파일) 전체 파이프라인을 채점한다."""
    work_dir = tmp_dir or (project_root / ".eval_stage1_2_llm_e2e")
    specs_dir = work_dir / "specs"
    rules_dir = work_dir / "rules"
    scores: list[TickerEvalScore] = []

    for ticker, cfg in GOLDEN_SOURCES.items():
        golden_path = project_root / cfg["golden_file"]
        golden_rules = [
            AssumptionRule.model_validate(item)
            for item in json.loads(golden_path.read_text(encoding="utf-8"))
        ]

        report_file = project_root / cfg["report_file"]
        if report_file.exists():
            report_text = report_file.read_text(encoding="utf-8")
        elif cfg["fallback_report"] and (project_root / cfg["fallback_report"]).exists():
            report_text = (project_root / cfg["fallback_report"]).read_text(encoding="utf-8")
        else:
            report_text = "\n".join(r.evidence_quote for r in golden_rules)

        custom_ext = extractor_factory(golden_rules) if extractor_factory else None
        stage1 = extract_to_spec_markdown(
            report_text=report_text,
            ticker=ticker,
            source_note=Path(cfg["report_file"]).name,
            specs_dir=specs_dir,
            role_path=project_root / DEFAULT_EXTRACTOR_ROLE_PATH,
            skill_path=project_root / DEFAULT_EXTRACT_SKILL_PATH,
            extractor=custom_ext,
            prefer_llm=prefer_llm,
        )
        stage2 = compile_spec_to_rules(
            ticker=ticker,
            specs_dir=specs_dir,
            rules_dir=rules_dir,
            require_registered_source=False,
        )

        extracted = stage2.rule_set.assumptions
        by_id = {r.hypothesis_id: r for r in extracted}
        unmatched_pool = list(extracted)

        matched = exact_id = status_ok = cond_ok = src_ok = pol_ok = deadline_ok = 0
        evidence_ok = sum(1 for r in extracted if bool(r.evidence_quote.strip()))

        for exp in golden_rules:
            act, is_exact = _match_extracted_rule(exp, by_id, unmatched_pool)
            if act is None:
                continue
            matched += 1
            if is_exact:
                exact_id += 1
            if act.status == exp.status:
                status_ok += 1
            if _conditions_match(exp.condition, act.condition):
                cond_ok += 1
            if _sources_match(exp.source, act.source):
                src_ok += 1
            if act.polarity == exp.polarity:
                pol_ok += 1
            if act.deadline == exp.deadline:
                deadline_ok += 1

        total = max(len(golden_rules), 1)
        scores.append(
            TickerEvalScore(
                ticker=ticker,
                expected_count=len(golden_rules),
                extracted_count=len(extracted),
                matched_count=matched,
                exact_id_match_count=exact_id,
                status_match_count=status_ok,
                condition_match_count=cond_ok,
                source_match_count=src_ok,
                polarity_match_count=pol_ok,
                deadline_match_count=deadline_ok,
                evidence_present_count=evidence_ok,
                recall=round(matched / total, 4),
                status_accuracy=round(status_ok / total, 4),
                condition_accuracy=round(cond_ok / total, 4),
                source_accuracy=round(src_ok / total, 4),
                polarity_accuracy=round(pol_ok / total, 4),
                deadline_accuracy=round(deadline_ok / total, 4),
                mode=stage1.mode,
            )
        )

    total_expected = max(sum(s.expected_count for s in scores), 1)
    return GoldenSetEvalReport(
        results=scores,
        overall_recall=round(sum(s.matched_count for s in scores) / total_expected, 4),
        overall_status_accuracy=round(sum(s.status_match_count for s in scores) / total_expected, 4),
        overall_condition_accuracy=round(sum(s.condition_match_count for s in scores) / total_expected, 4),
        overall_source_accuracy=round(sum(s.source_match_count for s in scores) / total_expected, 4),
        overall_polarity_accuracy=round(sum(s.polarity_match_count for s in scores) / total_expected, 4),
        overall_deadline_accuracy=round(sum(s.deadline_match_count for s in scores) / total_expected, 4),
    )


if __name__ == "__main__":
    s2 = evaluate_stage2_golden_compile()
    print("=== [Stage 2] Spec MD -> JSON Compile Accuracy ===")
    for item in s2.results:
        print(f"  [{item.ticker}] {item.exact_match_count}/{item.expected_count} ({item.accuracy:.1%})")
    print(f"  OVERALL Stage 2 -> {s2.overall_accuracy:.1%}\n")

    print("=== [Stage 1+2] Research -> Spec MD -> JSON Integrated Eval ===")
    report = evaluate_all_stage1_and_stage2(prefer_llm=True)
    for item in report.results:
        print(
            f"  [{item.ticker}] mode={item.mode} | recall={item.recall:.1%} "
            f"status={item.status_accuracy:.1%} cond={item.condition_accuracy:.1%} "
            f"src={item.source_accuracy:.1%} pol={item.polarity_accuracy:.1%} "
            f"({item.matched_count}/{item.expected_count})"
        )
    print(
        f"  OVERALL Stage 1+2 -> recall={report.overall_recall:.1%}, "
        f"status={report.overall_status_accuracy:.1%}, "
        f"condition={report.overall_condition_accuracy:.1%}, "
        f"source={report.overall_source_accuracy:.1%}, "
        f"polarity={report.overall_polarity_accuracy:.1%}, "
        f"deadline={report.overall_deadline_accuracy:.1%}"
    )
