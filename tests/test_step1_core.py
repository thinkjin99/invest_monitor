import json
from pathlib import Path

import pytest

from engine.schemas import AlertPayload, AssumptionRule
from engine.storage import (
    compute_alert_hash,
    is_duplicate_alert,
    load_alert_history,
    load_rules,
    send_alert,
    upsert_rules,
)

GOLDEN_SET_PATH = Path(__file__).parent / "fixtures" / "senex_golden_set.json"


@pytest.fixture
def senex_golden_rules() -> list[AssumptionRule]:
    raw = json.loads(GOLDEN_SET_PATH.read_text(encoding="utf-8"))
    return [AssumptionRule.model_validate(item) for item in raw]


def test_golden_set_schema_validation(senex_golden_rules: list[AssumptionRule]) -> None:
    assert len(senex_golden_rules) == 6
    statuses = {r.hypothesis_id: r.status for r in senex_golden_rules}
    assert statuses["senex_aus_domestic_gas_cap"] == "NEEDS_THRESHOLD"
    auto_count = sum(1 for r in senex_golden_rules if r.status == "AUTO_MONITOR")
    assert auto_count == 5


def test_invalid_deadline_rejected(senex_golden_rules: list[AssumptionRule]) -> None:
    bad_payload = senex_golden_rules[0].model_dump()
    bad_payload["deadline"] = "2026/12/31"
    with pytest.raises(ValueError):
        AssumptionRule.model_validate(bad_payload)


def test_upsert_rules_insert_and_update(
    tmp_path: Path, senex_golden_rules: list[AssumptionRule]
) -> None:
    rules_dir = tmp_path / "rules"

    first = upsert_rules("047050", senex_golden_rules[:3], rules_dir=rules_dir)
    assert first.inserted == 3
    assert first.updated == 0
    assert first.total == 3

    updated_first = senex_golden_rules[0].model_copy(
        update={
            "condition": {
                **senex_golden_rules[0].condition,
                "target_value": 142.0,
            }
        }
    )
    second = upsert_rules(
        "047050",
        [updated_first, senex_golden_rules[3]],
        rules_dir=rules_dir,
    )
    assert second.inserted == 1
    assert second.updated == 1
    assert second.total == 4

    loaded = load_rules("047050", rules_dir=rules_dir)
    assert len(loaded) == 4
    assert loaded[0].condition["target_value"] == 142.0


def test_send_alert_deduplication(tmp_path: Path) -> None:
    history_path = tmp_path / "alerts" / "history.json"
    dispatched: list[AlertPayload] = []

    alert = AlertPayload(
        hypothesis_id="senex_krw_unit_cost_cap",
        ticker="047050",
        hypothesis_name="원화 단위비용 상한선 초과",
        polarity="BAD",
        severity="HIGH",
        alert_state="TRIGGERED",
        summary="세넥스 단위비용이 9.85억원/억cf로 기준치(9.50억원/억cf)를 초과했습니다.",
        checked_source="market_mcp:senex_cost_per_volume",
        checked_at="2026-12-10T09:00:00+09:00",
        details={"observed": 9.85, "target": 9.50, "unit": "억원/억cf"},
    )

    first = send_alert(alert, history_path=history_path, notifier=dispatched.append)
    assert first.sent is True
    assert first.duplicate_blocked is False
    assert len(dispatched) == 1
    assert is_duplicate_alert(alert, history_path=history_path) is True

    second = send_alert(alert, history_path=history_path, notifier=dispatched.append)
    assert second.sent is False
    assert second.duplicate_blocked is True
    assert second.alert_hash == compute_alert_hash(alert)
    assert len(dispatched) == 1
    assert len(load_alert_history(history_path=history_path)) == 1
