from datetime import date
from pathlib import Path

from engine.extract_assumptions import extract_assumptions
from engine.monitor_and_compare import monitor_and_compare
from engine.storage import load_alert_history, load_rules, upsert_rules

SAMPLE_REPORT_PATH = Path(__file__).parent / "fixtures" / "senex_report_sample.md"
EXTRACT_SKILL_PATH = Path(__file__).parent.parent / "skills" / "extract_assumptions.md"
MONITOR_SKILL_PATH = Path(__file__).parent.parent / "skills" / "monitor_and_compare.md"


def test_e2e_senex_with_threshold_completion(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    report_text = SAMPLE_REPORT_PATH.read_text(encoding="utf-8")

    # 1. 리포트 추출 -> 5 AUTO_MONITOR, 1 NEEDS_THRESHOLD
    ext = extract_assumptions(
        report_text=report_text,
        ticker="047050",
        rules_dir=rules_dir,
        skill_path=EXTRACT_SKILL_PATH,
        prefer_llm=False,
    )
    assert ext.upsert.total == 6

    # 2. 애널리스트가 NEEDS_THRESHOLD 항목을 EVENT 기반 AUTO_MONITOR로 보완
    rules = {r.hypothesis_id: r for r in load_rules("047050", rules_dir=rules_dir)}
    cap_rule = rules["senex_aus_domestic_gas_cap"].model_copy(
        update={"status": "AUTO_MONITOR"}
    )
    upsert_rules("047050", [cap_rule], rules_dir=rules_dir)

    # 3. 데일리 모니터링 1회차 실행 (demo_trigger=True) -> 6건 모두 발송
    first_run = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        skill_path=MONITOR_SKILL_PATH,
        demo_trigger=True,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T09:00:00+09:00",
    )
    assert first_run.evaluated_rules == 6
    assert len(first_run.triggered_alerts) == 6
    assert all(r.sent for r in first_run.send_results)

    # 4. 2회차 실행 -> 6건 모두 중복 차단
    second_run = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        skill_path=MONITOR_SKILL_PATH,
        demo_trigger=True,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T18:00:00+09:00",
    )
    assert all(r.duplicate_blocked for r in second_run.send_results)
    assert len(load_alert_history(history_path)) == 6


def test_e2e_cross_ticker_samsung(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    custom_report = "삼성전자 HBM3E 출하량 지수가 90p 미만으로 하락할 경우 실적 눈높이 조정이 필요하다."

    ext = extract_assumptions(
        report_text=custom_report,
        ticker="005930",
        rules_dir=rules_dir,
        skill_path=EXTRACT_SKILL_PATH,
        prefer_llm=False,
    )
    assert ext.upsert.inserted == 1

    run_res = monitor_and_compare(
        ticker="005930",
        rules_dir=rules_dir,
        history_path=history_path,
        skill_path=MONITOR_SKILL_PATH,
        demo_trigger=True,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T09:00:00+09:00",
    )
    assert run_res.evaluated_rules == 1
    assert len(run_res.triggered_alerts) == 1
    assert run_res.triggered_alerts[0].ticker == "005930"
    assert run_res.send_results[0].sent is True
