from __future__ import annotations

from pathlib import Path

from engine.schemas import AssumptionRule
from engine.spec_markdown import (
    load_ticker_map,
    save_broker_spec_markdown,
    save_final_spec_markdown,
    spec_changelog_path,
    spec_history_dir,
    ticker_spec_dir,
)
from engine.spec_sync import save_and_compile_final_markdown, update_rule_and_sync_spec
from engine.storage import save_rules
from engine.synthesize_rules import (
    ConsensusCluster,
    ConsensusClusterSet,
    ConsensusSource,
    synthesize_final_spec,
)


def _rule(hid: str = "wti_floor", target: float = 80.0, status: str = "AUTO_MONITOR") -> AssumptionRule:
    return AssumptionRule(
        hypothesis_id=hid,
        ticker="047050",
        name="WTI 유가 방어선",
        segment="세넥스",
        asset_name="국제 유가 (WTI)",
        type="asset",
        monitoring_context="판가 연동 핵심 유가",
        monitoring_method=f"WTI 월평균이 {target} USD/bbl 미만이면 경고",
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
        deadline="2027-03-31",
        status=status,
        evidence_quote="WTI 하회 시 마진 감소",
        source_broker="삼성증권",
        source_date="2026-10-15",
    )


def test_broker_spec_archives_previous_version_on_update_only(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    broker_path = specs_dir / "포스코인터내셔널" / "brokers" / "삼성증권.md"
    broker_hist_dir = specs_dir / "포스코인터내셔널" / "history" / "brokers"
    changelog = specs_dir / "포스코인터내셔널" / "history" / "CHANGELOG.md"

    # 1) 최초 생성 -> 최신본만 생성 (이전 버전 없으므로 history/brokers/ 비어있음)
    save_broker_spec_markdown(
        "047050",
        "삼성증권",
        [_rule(target=80.0)],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        latest_report_date="2026-10-15",
        updated_at="2026-10-15",
    )
    assert ticker_spec_dir("047050", specs_dir) == specs_dir / "포스코인터내셔널"
    assert load_ticker_map(specs_dir) == {"047050": "포스코인터내셔널"}
    assert "< 80.0 USD/bbl" in broker_path.read_text(encoding="utf-8")
    assert not broker_hist_dir.exists()
    assert "초기 스냅샷 생성" in changelog.read_text(encoding="utf-8")

    # 2) 동일 내용 재저장 -> 변경 없음, 히스토리 미생성
    save_broker_spec_markdown(
        "047050",
        "삼성증권",
        [_rule(target=80.0)],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        latest_report_date="2026-10-15",
        updated_at="2026-10-15",
    )
    assert not broker_hist_dir.exists()

    # 3) 같은 날 업데이트(80.0 -> 75.0) -> 기존(80.0)을 history/brokers/삼성증권_2026-10-15.md로 보관 + 신규(75.0) 생성
    save_broker_spec_markdown(
        "047050",
        "삼성증권",
        [_rule(target=75.0)],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        latest_report_date="2026-10-15",
        updated_at="2026-10-15",
    )
    assert "< 75.0 USD/bbl" in broker_path.read_text(encoding="utf-8")
    assert sorted(p.name for p in broker_hist_dir.glob("*.md")) == ["삼성증권_2026-10-15.md"]
    assert "< 80.0 USD/bbl" in (broker_hist_dir / "삼성증권_2026-10-15.md").read_text(encoding="utf-8")

    # 4) 다음 달 신규 리포트(75.0 -> 72.0) -> 기존(75.0, 2026-10-15)을 _v2로 보관 + 신규(72.0, 2026-11-20) 생성
    save_broker_spec_markdown(
        "047050",
        "삼성증권",
        [_rule(target=72.0)],
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        latest_report_date="2026-11-20",
        updated_at="2026-11-20",
    )
    assert "< 72.0 USD/bbl" in broker_path.read_text(encoding="utf-8")
    assert sorted(p.name for p in broker_hist_dir.glob("*.md")) == [
        "삼성증권_2026-10-15.md",
        "삼성증권_2026-10-15_v2.md",
    ]
    assert "< 75.0 USD/bbl" in (broker_hist_dir / "삼성증권_2026-10-15_v2.md").read_text(encoding="utf-8")


def test_stage1b_archives_previous_final_only_when_diff_occurs(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"

    for broker in ("삼성증권", "키움증권", "하나증권"):
        save_broker_spec_markdown(
            "047050",
            broker,
            [_rule(target=80.0)],
            specs_dir=specs_dir,
            company="포스코인터내셔널",
            latest_report_date="2026-11-10",
            updated_at="2026-11-10",
        )

    def fake_clusterer(ticker, active_specs, existing_final, system_prompt):
        return ConsensusClusterSet(
            ticker=ticker,
            clusters=[
                ConsensusCluster(
                    canonical_hypothesis_id="wti_floor",
                    member_refs=[f"{b}::wti_floor" for b in active_specs.keys()],
                    name="WTI 유가 방어선",
                    segment="세넥스",
                    asset_name="국제 유가 (WTI)",
                    type="asset",
                    monitoring_context="판가 연동 핵심 유가",
                    monitoring_method="WTI 월평균이 기준 미만이면 경고",
                    execution_mode="DETERMINISTIC",
                    source=ConsensusSource(provider="market_mcp", query_key="eia_wti_monthly_avg"),
                    polarity="BAD",
                    severity="HIGH",
                    representative_quote="WTI 하회 시 마진 감소",
                )
            ],
        )

    # 1) 최초 종합(80.0) -> final.md만 생성 (이전 버전 없으므로 history/final_*.md 없음, CHANGELOG에 초기 기록)
    synthesize_final_spec(
        "047050",
        as_of_date="2026-11-15",
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        clusterer=fake_clusterer,
    )
    final_path = specs_dir / "포스코인터내셔널" / "final.md"
    final_hist_dir = spec_history_dir("047050", specs_dir)
    assert "< 80.0 USD/bbl" in final_path.read_text(encoding="utf-8")
    assert sorted(p.name for p in final_hist_dir.glob("final_*.md")) == []
    assert not (rules_dir / "history").exists()

    # 2) 강제 재종합(Diff 0건) -> 기존 파일 보관 불필요
    synthesize_final_spec(
        "047050",
        as_of_date="2026-11-20",
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        clusterer=fake_clusterer,
        force=True,
    )
    assert sorted(p.name for p in final_hist_dir.glob("final_*.md")) == []

    # 3) 임계치 변경 후 재종합(80.0 -> 70.0, Diff 1건) -> 기존 final.md(80.0)를 history/final_2026-11-20.md로 보관 + 신규(70.0) 생성
    for broker in ("삼성증권", "키움증권", "하나증권"):
        save_broker_spec_markdown(
            "047050",
            broker,
            [_rule(target=70.0)],
            specs_dir=specs_dir,
            company="포스코인터내셔널",
            latest_report_date="2026-12-01",
            updated_at="2026-12-01",
        )
    synthesize_final_spec(
        "047050",
        as_of_date="2026-12-01",
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        clusterer=fake_clusterer,
    )
    assert "< 70.0 USD/bbl" in final_path.read_text(encoding="utf-8")
    archived_finals = sorted(final_hist_dir.glob("final_*.md"))
    assert len(archived_finals) == 1
    assert "< 80.0 USD/bbl" in archived_finals[0].read_text(encoding="utf-8")

    changelog_text = spec_changelog_path("047050", specs_dir).read_text(encoding="utf-8")
    assert "이전 버전 보관:" in changelog_text
    assert "[MODIFIED]" in changelog_text


def test_manual_sync_and_inline_edit_archive_previous_versions(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    base = [_rule(target=80.0)]
    final_path = save_final_spec_markdown(
        "047050",
        base,
        specs_dir=specs_dir,
        company="포스코인터내셔널",
        updated_at="2026-12-10",
    )
    save_rules("047050", base, rules_dir=rules_dir)

    # 1) 보완 폼(80.0 -> 75.0) -> 기존(80.0, 2026-12-10)을 history/final_2026-12-10.md로 보관 + 신규(75.0, 2026-12-11) 생성
    update_rule_and_sync_spec(
        "047050",
        "wti_floor",
        {
            "condition": {
                "eval_mode": "NUMERIC",
                "operator": "<",
                "target_value": 75.0,
                "unit": "USD/bbl",
                "lag_months": 4,
            }
        },
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        as_of_date="2026-12-11",
    )

    # 2) 인라인 편집(75.0 -> 70.0) -> 기존(75.0, 2026-12-11)을 history/final_2026-12-11.md로 보관 + 신규(70.0) 생성
    edited = final_path.read_text(encoding="utf-8").replace("< 75.0 USD/bbl", "< 70.0 USD/bbl")
    save_and_compile_final_markdown("047050", edited, specs_dir=specs_dir, rules_dir=rules_dir)

    hist_dir = specs_dir / "포스코인터내셔널" / "history"
    assert sorted(p.name for p in hist_dir.glob("final_*.md")) == [
        "final_2026-12-10.md",
        "final_2026-12-11.md",
    ]
    assert "< 80.0 USD/bbl" in (hist_dir / "final_2026-12-10.md").read_text(encoding="utf-8")
    assert "< 75.0 USD/bbl" in (hist_dir / "final_2026-12-11.md").read_text(encoding="utf-8")
    assert "< 70.0 USD/bbl" in final_path.read_text(encoding="utf-8")
