from __future__ import annotations

from pathlib import Path

from engine.extract_assumptions import (
    compile_spec_to_rules,
    extract_broker_snapshot,
    extract_ticker_broker_snapshots,
    filter_redundant_english_reports,
)
from engine.research_loader import ResearchFileInfo
from engine.schemas import AlertPayload, AssumptionRule, AssumptionRuleSet
from engine.spec_markdown import (
    list_broker_specs,
    load_broker_spec_markdown,
    load_final_spec_markdown,
    load_spec_state,
    parse_spec_markdown,
    render_spec_markdown,
    save_final_spec_markdown,
)
from engine.storage import compute_alert_hash, save_rules_snapshot, send_alert


def _make_rule(
    hid: str = "posco_wti_floor",
    *,
    ticker: str = "047050",
    deadline: str = "2027-03-31",
    target_value: float = 82.0,
    source_broker: str = "삼성증권",
    source_date: str = "2026-11-12",
    **extra,
) -> AssumptionRule:
    return AssumptionRule(
        hypothesis_id=hid,
        ticker=ticker,
        segment="세넥스(호주 가스)",
        type="asset",
        name="WTI 4개월 시차 방어선",
        asset_name="국제 유가 (WTI)",
        monitoring_context="세넥스 판가 연동 핵심 유가 하단 추적",
        monitoring_method=f"4개월 시차 WTI {target_value} USD/bbl 미만 시 경고",
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition={
            "eval_mode": "NUMERIC",
            "operator": "<",
            "target_value": target_value,
            "unit": "USD/bbl",
            "lag_months": 4,
        },
        source={"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"},
        deadline=deadline,
        status="AUTO_MONITOR",
        evidence_quote="판가 공식 상 4개월 시차 WTI 하회 시 마진 축소 (2026-11-12, p.4)",
        source_broker=source_broker,
        source_date=source_date,
        **extra,
    )


def test_final_spec_consensus_and_manual_lock_roundtrip(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rule = _make_rule(
        source_broker="",
        source_date="",
        source_brokers=["삼성증권(2026-11-12)", "하나증권(2026-11-05)", "유안타증권(2026-10-28)"],
        consensus_count=9,
        active_broker_count=14,
        broker_values=[78.0, 80.0, 82.0, 83.1, 85.0],
        manual_lock=True,
    )
    path = save_final_spec_markdown(
        "047050",
        [rule],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        source_note="synthesized_from_14_active_brokers",
        updated_at="2026-12-11",
        active_window_days=90,
        active_broker_count=14,
        consensus_threshold=0.5,
    )
    assert path == specs_dir / "포스코인터내셔널" / "final.md"

    loaded = load_final_spec_markdown("047050", specs_dir=specs_dir)
    assert loaded is not None
    assert loaded.metadata.scope == "final"
    assert loaded.metadata.active_window_days == 90
    assert loaded.metadata.active_broker_count == 14
    assert loaded.metadata.consensus_threshold == 0.5

    parsed_rule = loaded.rule_set.assumptions[0]
    assert parsed_rule.model_dump() == rule.model_dump()


def test_compile_spec_to_rules_prefers_final_md_over_legacy(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"

    # Legacy file vs new final.md
    legacy_rule = _make_rule(hid="legacy_rule", target_value=70.0)
    (specs_dir).mkdir(parents=True, exist_ok=True)
    (specs_dir / "047050.md").write_text(
        render_spec_markdown([legacy_rule], ticker="047050", updated_at="2026-08-31"),
        encoding="utf-8",
    )

    final_rule = _make_rule(hid="final_consensus_rule", target_value=82.0)
    save_final_spec_markdown("047050", [final_rule], specs_dir=specs_dir, updated_at="2026-12-11")

    compiled = compile_spec_to_rules("047050", specs_dir=specs_dir, rules_dir=rules_dir)
    assert compiled.spec_path.name == "final.md"
    assert [r.hypothesis_id for r in compiled.rule_set.assumptions] == ["final_consensus_rule"]

    snap_path = save_rules_snapshot("047050", compiled.rule_set.assumptions, "2026-12-11", rules_dir=rules_dir)
    assert snap_path == rules_dir / "history" / "047050_2026-12-11.json"
    assert snap_path.exists()


def test_filter_redundant_english_reports_keeps_english_only_broker() -> None:
    # 삼성증권: 한글 + 인접 영문판 -> 영문판 스킵
    samsung_files = [
        ResearchFileInfo(Path("a.pdf"), "2026-11-03_포스코인터내셔널_에너지.pdf", "047050", "포스코인터내셔널", "삼성증권", "2026-11-03"),
        ResearchFileInfo(Path("b.pdf"), "2026-11-06_포스코인터내셔널_Energy_영문.pdf", "047050", "포스코인터내셔널", "삼성증권", "2026-11-06"),
    ]
    kept, redundant = filter_redundant_english_reports(samsung_files)
    assert len(kept) == 1 and kept[0].filename.endswith("에너지.pdf")
    assert len(redundant) == 1 and "_영문" in redundant[0].filename

    # KB증권: 영문판만 존재 -> 유지
    kb_files = [
        ResearchFileInfo(Path("c.pdf"), "2026-04-30_포스코인터내셔널_No Domestic Substitute_영문.pdf", "047050", "포스코인터내셔널", "KB증권", "2026-04-30"),
    ]
    kept_kb, redundant_kb = filter_redundant_english_reports(kb_files)
    assert len(kept_kb) == 1 and len(redundant_kb) == 0


def test_extract_broker_snapshot_prunes_expired_and_skips_processed(tmp_path: Path) -> None:
    research_dir = tmp_path / "research" / "포스코인터내셔널" / "하나증권"
    research_dir.mkdir(parents=True)
    rep1 = research_dir / "2026-11-03_포스코인터내셔널_실적.md"
    rep1.write_text("포스코인터내셔널 4분기 전망 및 WTI $82/bbl 가정", encoding="utf-8")

    specs_dir = tmp_path / "specs"
    calls: list[str] = []

    def fake_extractor(report_text: str, ticker: str, image_paths, system_prompt: str) -> AssumptionRuleSet:
        calls.append(report_text)
        assert "BROKER SNAPSHOT UPDATE MODE" in system_prompt
        return AssumptionRuleSet(
            ticker=ticker,
            assumptions=[
                _make_rule("valid_rule", deadline="2027-03-31", source_broker="하나증권", source_date="2026-11-03"),
                _make_rule("expired_rule", deadline="2026-09-30", source_broker="하나증권", source_date="2026-05-01"),
            ],
        )

    info = ResearchFileInfo(rep1, rep1.name, "047050", "포스코인터내셔널", "하나증권", "2026-11-03")
    res1 = extract_broker_snapshot(
        "047050",
        "하나증권",
        [info],
        company="포스코인터내셔널",
        as_of_date="2026-12-11",
        specs_dir=specs_dir,
        extractor=fake_extractor,
    )
    assert res1.updated is True
    assert res1.pruned_expired == 1
    assert [r.hypothesis_id for r in res1.rule_set.assumptions] == ["valid_rule"]
    assert res1.spec_path == specs_dir / "포스코인터내셔널" / "brokers" / "하나증권.md"

    # 동일 파일 재실행 시 .state.json 기반 스킵
    res2 = extract_broker_snapshot(
        "047050",
        "하나증권",
        [info],
        company="포스코인터내셔널",
        as_of_date="2026-12-11",
        specs_dir=specs_dir,
        extractor=fake_extractor,
    )
    assert res2.updated is False
    assert res2.mode == "skipped_up_to_date"
    assert len(calls) == 1

    loaded = load_broker_spec_markdown("047050", "하나증권", specs_dir=specs_dir)
    assert loaded is not None
    assert loaded.metadata.scope == "broker"
    assert loaded.metadata.broker == "하나증권"
    assert loaded.metadata.latest_report_date == "2026-11-03"

    all_brokers = list_broker_specs("047050", specs_dir=specs_dir)
    assert "하나증권" in all_brokers

    state = load_spec_state("047050", specs_dir=specs_dir)
    assert state["broker_latest_date"]["하나증권"] == "2026-11-03"


def test_extract_ticker_broker_snapshots_date_filter_and_group(tmp_path: Path) -> None:
    base = tmp_path / "research" / "포스코인터내셔널"
    (base / "DB증권").mkdir(parents=True)
    (base / "KB증권").mkdir(parents=True)
    (base / "DB증권" / "2026-12-03_포스코인터내셔널_수확.md").write_text("DB증권 12월 리포트", encoding="utf-8")
    (base / "KB증권" / "2026-04-30_포스코인터내셔널_Old_영문.md").write_text("KB 4월 리포트", encoding="utf-8")

    specs_dir = tmp_path / "specs"

    def fake_extractor(report_text: str, ticker: str, image_paths, system_prompt: str) -> AssumptionRuleSet:
        return AssumptionRuleSet(
            ticker=ticker,
            assumptions=[_make_rule("r1", deadline="2027-03-31")],
        )

    results = extract_ticker_broker_snapshots(
        "047050",
        research_dir=tmp_path / "research",
        specs_dir=specs_dir,
        as_of_date="2026-12-11",
        date_from="2026-09-11",
        extractor=fake_extractor,
    )
    assert [r.broker for r in results] == ["DB증권"]


def test_rule_change_alert_hash_dedup(tmp_path: Path) -> None:
    history_path = tmp_path / "alerts" / "history.json"
    alert1 = AlertPayload(
        hypothesis_id="posco_wti_floor",
        ticker="047050",
        hypothesis_name="WTI 방어선",
        polarity="BAD",
        severity="HIGH",
        alert_state="RULE_MODIFIED",
        summary="[룰 변경] 중앙값 하향 83 -> 80",
        checked_source="synthesizer_agent:consensus_diff",
        checked_at="2026-12-11T09:00:00+09:00",
        details={
            "alert_category": "RULE_CHANGE",
            "change_type": "RULE_MODIFIED",
            "changed_fields": ["condition.target_value"],
            "before": {"target_value": 83.0},
            "after": {"target_value": 80.0},
        },
    )
    alert2_same_change_diff_summary = alert1.model_copy(
        update={"summary": "[룰 변경] 표현만 다른 동일 변경"}
    )
    assert compute_alert_hash(alert1) == compute_alert_hash(alert2_same_change_diff_summary)

    r1 = send_alert(alert1, history_path=history_path)
    r2 = send_alert(alert2_same_change_diff_summary, history_path=history_path)
    assert r1.sent is True
    assert r2.sent is False and r2.duplicate_blocked is True


def test_quality_gate_catches_operator_method_direction_mismatch() -> None:
    from engine.schemas import enforce_quality_gate

    bad_rule = _make_rule("posco_bad_dir").model_copy(
        update={
            "condition": {
                "eval_mode": "NUMERIC",
                "operator": ">=",
                "target_value": 3.5,
                "unit": "USD/MMBtu",
            },
            "monitoring_method": "Henry Hub 천연가스 가격이 3.5 USD/MMBtu 미만으로 하락 시 경고",
        }
    )
    gated, reason = enforce_quality_gate(bad_rule)
    assert gated.status == "NEEDS_THRESHOLD"
    assert reason == "operator_method_direction_mismatch"
