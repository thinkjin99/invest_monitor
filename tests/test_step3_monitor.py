import json
from datetime import date
from pathlib import Path

from engine.monitor_and_compare import load_monitor_skill, monitor_and_compare
from engine.schemas import AssumptionRule
from engine.storage import load_alert_history, save_rules

GOLDEN_SET_PATH = Path(__file__).parent / "fixtures" / "senex_golden_set.json"
MONITOR_SKILL_PATH = Path(__file__).parent.parent / "skills" / "monitor_and_compare.md"


def _seed_senex_rules(rules_dir: Path) -> None:
    raw = json.loads(GOLDEN_SET_PATH.read_text(encoding="utf-8"))
    rules = [AssumptionRule.model_validate(item) for item in raw]
    save_rules("047050", rules, rules_dir=rules_dir)


def test_monitor_skill_loaded() -> None:
    text = load_monitor_skill(MONITOR_SKILL_PATH)
    assert "AUTO_MONITOR" in text
    assert "DEADLINE_EXPIRED" in text


def test_monitor_normal_state_triggers_no_alerts(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    _seed_senex_rules(rules_dir)

    res = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        skill_path=MONITOR_SKILL_PATH,
        demo_trigger=False,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T09:00:00+09:00",
    )

    assert res.evaluated_rules == 5
    assert res.skipped_rules == 1
    assert len(res.triggered_alerts) == 0
    assert load_alert_history(history_path) == []


def test_monitor_demo_trigger_and_deduplication(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    _seed_senex_rules(rules_dir)
    dispatched_ids: list[str] = []

    first = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        skill_path=MONITOR_SKILL_PATH,
        demo_trigger=True,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T09:00:00+09:00",
        notifier=lambda a: dispatched_ids.append(a.hypothesis_id),
    )

    assert first.evaluated_rules == 5
    assert first.skipped_rules == 1
    assert len(first.triggered_alerts) == 5
    assert all(r.sent is True and r.duplicate_blocked is False for r in first.send_results)
    assert len(dispatched_ids) == 5

    # 2회차 동일 실행 시 중복 알림 100% 차단 검증
    second = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        skill_path=MONITOR_SKILL_PATH,
        demo_trigger=True,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T15:00:00+09:00",
        notifier=lambda a: dispatched_ids.append(a.hypothesis_id),
    )

    assert len(second.triggered_alerts) == 5
    assert all(r.sent is False and r.duplicate_blocked is True for r in second.send_results)
    assert len(dispatched_ids) == 5
    assert len(load_alert_history(history_path)) == 5
