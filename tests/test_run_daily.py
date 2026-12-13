from __future__ import annotations

from pathlib import Path

from engine.run_daily import (
    format_daily_summary,
    load_daily_runs,
    main as run_daily_main,
    run_daily,
)
from engine.schemas import AssumptionRule, AssumptionRuleSet
from engine.storage import load_alert_history, load_rules, save_rules
from engine.synthesize_rules import ConsensusCluster, ConsensusClusterSet, ConsensusSource


def _make_wti_rule(ticker: str = "047050", target: float = 83.1) -> AssumptionRule:
    return AssumptionRule(
        hypothesis_id="senex_lagged_wti_floor",
        ticker=ticker,
        name="EIA 현물 WTI 4개월 시차 방어선",
        segment="세넥스",
        asset_name="국제 유가 (WTI)",
        type="asset",
        monitoring_context="세넥스 판가 연동 핵심 유가",
        monitoring_method=f"4개월 시차 WTI 월평균이 {target} USD/bbl 미만이면 경고",
        execution_mode="DETERMINISTIC",
        condition={
            "eval_mode": "NUMERIC",
            "operator": "<",
            "target_value": target,
            "unit": "USD/bbl",
            "lag_months": 4,
        },
        source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
        polarity="BAD",
        severity="HIGH",
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="WTI 하회 시 마진 급감",
    )


def test_run_daily_end_to_end_with_two_tickers_and_log(tmp_path: Path) -> None:
    research_dir = tmp_path / "research"
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    gaps_path = tmp_path / "logs" / "db_gaps.jsonl"
    runs_log_path = tmp_path / "logs" / "runs.jsonl"

    # 종목 1: research 3개 증권사 (Stage 1A -> 1B -> 2 -> 3 전체 실행)
    for broker in ("삼성증권", "키움증권", "하나증권"):
        p = research_dir / "포스코인터내셔널" / broker / f"2026-11-10_포스코인터내셔널_{broker}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{broker} 리포트 본문: WTI 83.1 하회 주의", encoding="utf-8")

    # 종목 2: rules/{ticker}.json만 존재 (Stage 1A-2 스킵, Stage 3만 실행)
    save_rules("004170", [_make_wti_rule(ticker="004170", target=83.1)], rules_dir=rules_dir)

    def fake_extractor(
        report_text: str,
        ticker: str,
        images: list[Path] | None,
        system_prompt: str,
    ) -> AssumptionRuleSet:
        return AssumptionRuleSet(ticker=ticker, assumptions=[_make_wti_rule(ticker=ticker, target=83.1)])

    def fake_clusterer(
        ticker: str,
        active_specs: dict,
        existing_final_rules: list,
        system_prompt: str,
    ) -> ConsensusClusterSet:
        return ConsensusClusterSet(
            ticker=ticker,
            clusters=[
                ConsensusCluster(
                    canonical_hypothesis_id="senex_lagged_wti_floor",
                    member_refs=[f"{b}::senex_lagged_wti_floor" for b in active_specs.keys()],
                    name="EIA 현물 WTI 4개월 시차 방어선",
                    segment="세넥스",
                    asset_name="국제 유가 (WTI)",
                    type="asset",
                    monitoring_context="세넥스 판가 연동 핵심 유가",
                    monitoring_method="4개월 시차 WTI 월평균이 83.1 USD/bbl 미만이면 경고",
                    execution_mode="DETERMINISTIC",
                    source=ConsensusSource(provider="market_mcp", query_key="eia_wti_monthly_avg"),
                    polarity="BAD",
                    severity="HIGH",
                    representative_quote="WTI 하회 시 마진 급감",
                )
            ],
        )

    summary = run_daily(
        as_of_date="2026-12-11",
        research_dir=research_dir,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        gaps_path=gaps_path,
        runs_log_path=runs_log_path,
        reports_dir=tmp_path / "reports",
        use_llm_briefing=False,
        use_live_db=False,
        demo_trigger=True,
        extractor=fake_extractor,
        clusterer=fake_clusterer,
    )

    assert summary.total_tickers == 2
    assert summary.succeeded_tickers == 2
    assert summary.failed_tickers == 0
    assert summary.total_new_files == 3
    assert summary.total_evaluated_rules == 2
    assert summary.total_data_alerts_sent == 2

    by_tk = {r.ticker: r for r in summary.results}
    assert by_tk["047050"].rule_update_executed is True
    assert by_tk["047050"].monitor_executed is True
    assert by_tk["004170"].rule_update_executed is False
    assert by_tk["004170"].monitor_executed is True

    # rules/047050.json 컴파일 및 alerts/history.json, logs/runs.jsonl 기록 확인
    assert len(load_rules("047050", rules_dir=rules_dir)) == 1
    assert len(load_alert_history(history_path)) == 2

    logged = load_daily_runs(runs_log_path)
    assert len(logged) == 1
    assert logged[0].run_id == summary.run_id
    assert "HR-AX Daily Run" in format_daily_summary(summary)


def test_run_daily_isolates_single_ticker_error_and_cli_exit_code(tmp_path: Path) -> None:
    research_dir = tmp_path / "research"
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    gaps_path = tmp_path / "logs" / "db_gaps.jsonl"
    runs_log_path = tmp_path / "logs" / "runs.jsonl"

    # 정상 종목
    save_rules("047050", [_make_wti_rule(ticker="047050", target=83.1)], rules_dir=rules_dir)
    # 손상된 JSON 종목
    broken_path = rules_dir / "999999.json"
    broken_path.parent.mkdir(parents=True, exist_ok=True)
    broken_path.write_text("{not valid json", encoding="utf-8")

    exit_code = run_daily_main(
        [
            "--tickers",
            "047050",
            "999999",
            "--monitor-only",
            "--no-llm",
            "--no-live-db",
            "--demo-trigger",
            "--as-of-date",
            "2026-12-11",
            "--research-dir",
            str(research_dir),
            "--specs-dir",
            str(specs_dir),
            "--rules-dir",
            str(rules_dir),
            "--history-path",
            str(history_path),
            "--gaps-path",
            str(gaps_path),
            "--runs-log-path",
            str(runs_log_path),
            "--reports-dir",
            str(tmp_path / "reports"),
        ]
    )

    assert exit_code == 1
    logged = load_daily_runs(runs_log_path)
    assert len(logged) == 1
    assert logged[0].succeeded_tickers == 1
    assert logged[0].failed_tickers == 1
    by_tk = {r.ticker: r for r in logged[0].results}
    assert by_tk["047050"].status == "OK"
    assert by_tk["999999"].status == "ERROR"
    assert by_tk["999999"].error is not None
