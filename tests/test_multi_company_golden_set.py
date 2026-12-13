import json
from datetime import date
from pathlib import Path

from engine.monitor_and_compare import monitor_and_compare
from engine.schemas import AssumptionRule
from engine.storage import load_alert_history, save_rules

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "golden_set"
MONITOR_ROLE = Path(__file__).parent.parent / "roles" / "monitor_agent.md"
MONITOR_SKILL = Path(__file__).parent.parent / "skills" / "monitor_and_compare.md"


def _load_all_golden_sets() -> dict[str, list[AssumptionRule]]:
    datasets: dict[str, list[AssumptionRule]] = {}
    for path in sorted(GOLDEN_DIR.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        rules = [AssumptionRule.model_validate(item) for item in raw]
        assert rules, f"Empty golden set: {path}"
        ticker = rules[0].ticker
        datasets[ticker] = rules
    return datasets


def test_multi_company_golden_set_coverage_and_markdown_pairs() -> None:
    datasets = _load_all_golden_sets()
    assert set(datasets.keys()) == {"047050", "004170", "010060", "000660"}

    # 모든 골든셋 JSON에는 1:1 대응하는 정답 Spec Markdown(.md)이 존재해야 한다.
    for json_path in sorted(GOLDEN_DIR.glob("*.json")):
        md_path = json_path.with_suffix(".md")
        assert md_path.exists(), f"Missing paired golden Spec MD: {md_path}"
        md_text = md_path.read_text(encoding="utf-8")
        rules = [AssumptionRule.model_validate(item) for item in json.loads(json_path.read_text(encoding="utf-8"))]
        for rule in rules:
            assert f"(`{rule.hypothesis_id}`)" in md_text
            assert f"[{rule.status}]" in md_text
            assert rule.asset_name
            assert rule.monitoring_method

    total_rules = sum(len(v) for v in datasets.values())
    assert total_rules == 17

    all_rules = [r for rules in datasets.values() for r in rules]
    statuses = {r.status for r in all_rules}
    assert statuses == {"AUTO_MONITOR", "NEEDS_THRESHOLD", "NO_SOURCE"}

    exec_modes = {r.execution_mode for r in all_rules}
    assert exec_modes == {"DETERMINISTIC", "AGENT"}


def test_multi_company_monitoring_and_dedup(tmp_path: Path) -> None:
    datasets = _load_all_golden_sets()
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"

    # DETERMINISTIC 규칙 기준으로 데모 모니터링 및 중복 차단 검증 (AGENT 트랙은 Phase 3에서 별도 검증)
    det_datasets = {
        ticker: [r for r in rules if r.execution_mode == "DETERMINISTIC"]
        for ticker, rules in datasets.items()
    }
    for ticker, rules in det_datasets.items():
        save_rules(ticker, rules, rules_dir=rules_dir)

    # Normal state (demo_trigger=False) -> 0 alerts across all 4 companies
    for ticker in det_datasets:
        res = monitor_and_compare(
            ticker=ticker,
            rules_dir=rules_dir,
            history_path=history_path,
            role_path=MONITOR_ROLE,
            skill_path=MONITOR_SKILL,
            demo_trigger=False,
            as_of_date=date(2026, 12, 10),
            checked_at="2026-12-10T09:00:00+09:00",
        )
        assert len(res.triggered_alerts) == 0, f"Unexpected alert for {ticker}: {res.triggered_alerts}"

    # Triggered state (demo_trigger=True) -> all DETERMINISTIC AUTO_MONITOR rules trigger & send once
    expected_auto_total = sum(
        1 for rules in det_datasets.values() for r in rules if r.status == "AUTO_MONITOR"
    )
    assert expected_auto_total == 7

    for ticker in det_datasets:
        first = monitor_and_compare(
            ticker=ticker,
            rules_dir=rules_dir,
            history_path=history_path,
            role_path=MONITOR_ROLE,
            skill_path=MONITOR_SKILL,
            demo_trigger=True,
            as_of_date=date(2026, 12, 10),
            checked_at="2026-12-10T09:00:00+09:00",
        )
        assert all(r.sent for r in first.send_results)

    assert len(load_alert_history(history_path)) == expected_auto_total

    # 2nd run -> 100% duplicate blocked across all 4 companies
    for ticker in det_datasets:
        second = monitor_and_compare(
            ticker=ticker,
            rules_dir=rules_dir,
            history_path=history_path,
            role_path=MONITOR_ROLE,
            skill_path=MONITOR_SKILL,
            demo_trigger=True,
            as_of_date=date(2026, 12, 10),
            checked_at="2026-12-10T15:00:00+09:00",
        )
        assert all(r.duplicate_blocked for r in second.send_results)
