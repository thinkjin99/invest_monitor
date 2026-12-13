from __future__ import annotations

import json
from pathlib import Path

from engine.rule_update import monthly_checkpoints, run_replay, run_rule_update
from engine.schemas import AssumptionRule, AssumptionRuleSet
from engine.spec_markdown import list_broker_specs, save_broker_spec_markdown
from engine.storage import load_alert_history
from engine.synthesize_rules import (
    ConsensusCluster,
    ConsensusClusterSet,
    ConsensusSource,
    RuleDiffItem,
    aggregate_clusters_deterministically,
    build_rule_change_alerts,
    derive_removal_reasons,
)

TICKER = "047050"
COMPANY = "포스코인터내셔널"


# ---------------------------------------------------------------------------
# 테스트용 가짜 추출기: 리포트 본문 안의 'RULE|...' 라인을 그대로 가설로 변환
#   RULE|hid|NUM|op|value|unit|provider|query_key|deadline
#   RULE|hid|EVT|kw1,kw2|provider|query_key|deadline
# ---------------------------------------------------------------------------


def _rule_from_line(line: str) -> AssumptionRule:
    parts = line.strip().split("|")
    hid, kind = parts[1], parts[2]
    if kind == "NUM":
        op, val, unit, prov, qk, deadline = parts[3], float(parts[4]), parts[5], parts[6], parts[7], parts[8]
        cond = {"eval_mode": "NUMERIC", "operator": op, "target_value": val, "unit": unit}
        method = f"지표가 {val} {unit} 미만으로 하회 시 경고"
        rtype = "asset"
    else:
        kws, prov, qk, deadline = parts[3].split(","), parts[4], parts[5], parts[6]
        cond = {"eval_mode": "EVENT", "keywords": kws}
        method = f"키워드({', '.join(kws)}) 관련 뉴스 감지 시 경고"
        rtype = "news"
    status = "AUTO_MONITOR" if prov != "none" else "NO_SOURCE"
    return AssumptionRule(
        hypothesis_id=hid,
        ticker=TICKER,
        segment="테스트",
        type=rtype,  # type: ignore[arg-type]
        name=f"{hid} 가정",
        asset_name=hid,
        monitoring_context=f"{hid} 핵심 변수",
        monitoring_method=method,
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition=cond,
        source={"provider": prov, "query_key": qk},
        deadline=deadline,
        status=status,  # type: ignore[arg-type]
        evidence_quote=f"{hid} 원문 근거",
    )


def fake_extractor(report_text: str, ticker: str, image_paths, system_prompt: str) -> AssumptionRuleSet:
    rules = [_rule_from_line(ln) for ln in report_text.splitlines() if ln.startswith("RULE|")]
    # 동일 배치 내 중복 hid는 마지막(최신) 리포트가 우선
    by_id: dict[str, AssumptionRule] = {}
    for r in rules:
        by_id[r.hypothesis_id] = r
    return AssumptionRuleSet(ticker=ticker, assumptions=list(by_id.values()))


HH = "RULE|hh_floor|NUM|<|{v}|USD/MMBtu|market_mcp|natural_gas_futures|2027-12-31"
PALM = "RULE|palm_util|NUM|<|90|%|none|none|2027-12-31"
LNG = "RULE|lng_terminal|EVT|광양 2터미널,셰니에르|news_mcp|policy_news_search|2027-12-31"


def _write_report(research_dir: Path, broker: str, report_date: str, lines: list[str]) -> None:
    d = research_dir / COMPANY / broker
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{report_date}_{COMPANY}_리포트.md").write_text(
        f"{COMPANY} {broker} {report_date} 리포트\n" + "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def _build_research_tree(tmp_path: Path) -> Path:
    research = tmp_path / "research"
    # 베이스라인(7월): 3개사가 Henry Hub 3.5 + 팜 가동률 90% 동의
    _write_report(research, "DB증권", "2026-07-10", [HH.format(v=3.5), PALM])
    _write_report(research, "하나증권", "2026-07-12", [HH.format(v=3.5), PALM])
    _write_report(research, "삼성증권", "2026-07-14", [HH.format(v=3.5), PALM])
    # 9월 증분: DB증권 신규 리포트(팜 언급 철회) + 신규 2개사 → Henry Hub 하향(3.0) + LNG 터미널 신규 축
    _write_report(research, "DB증권", "2026-09-15", [HH.format(v=3.0), LNG])
    _write_report(research, "키움증권", "2026-09-20", [HH.format(v=3.0), LNG])
    _write_report(research, "신한투자증권", "2026-09-22", [HH.format(v=3.0), LNG])
    return research


def test_monthly_checkpoints() -> None:
    assert monthly_checkpoints("2026-08-31", "2026-12-11") == [
        "2026-09-30",
        "2026-10-31",
        "2026-11-30",
        "2026-12-11",
    ]
    assert monthly_checkpoints("2026-12-11", "2026-12-11") == []


def test_replay_captures_added_modified_removed_and_zero_noop(tmp_path: Path) -> None:
    research = _build_research_tree(tmp_path)
    report = run_replay(
        TICKER,
        baseline_end="2026-08-31",
        final_date="2026-12-11",
        workdir=tmp_path / ".replay",
        research_dir=research,
        extractor=fake_extractor,
        prefer_llm=False,
        verify_noop=True,
    )
    steps = {s.label: s for s in report.steps}
    assert [s.label for s in report.steps] == ["baseline", "step1", "step2", "step3", "step4"]

    # 베이스라인: 최초 생성 → 룰 2개, 알림 0건
    base = steps["baseline"]
    assert sorted(base.final_rule_ids) == ["hh_floor", "palm_util"]
    assert base.alerts_sent == 0
    assert len(base.new_files) == 3

    # 9월: Henry Hub 중앙값 3.5 → 3.0 (MODIFIED), LNG 신규(ADDED), 팜은 2/5=40%로 히스테리시스 유지
    s1 = steps["step1"]
    assert sorted(s1.updated_brokers) == ["DB증권", "신한투자증권", "키움증권"]
    assert s1.counts == {"RULE_ADDED": 1, "RULE_MODIFIED": 1, "RULE_REMOVED": 0}
    modified = next(d for d in s1.diffs if d["change_type"] == "RULE_MODIFIED")
    assert modified["hypothesis_id"] == "hh_floor"
    assert "임계치 3.5 → 3.0" in modified["detail"]
    added = next(d for d in s1.diffs if d["change_type"] == "RULE_ADDED")
    assert added["hypothesis_id"] == "lng_terminal"
    assert "palm_util" in s1.final_rule_ids
    assert s1.alerts_sent == 2

    # 10월: 신규 파일 없음. 7월 리포트 증권사(하나·삼성)가 90일 창 밖으로 빠지며 팜 언급 소멸 → REMOVED
    s2 = steps["step2"]
    assert s2.new_files == []
    assert s2.counts == {"RULE_ADDED": 0, "RULE_MODIFIED": 0, "RULE_REMOVED": 1}
    removed = s2.diffs[0]
    assert removed["hypothesis_id"] == "palm_util"
    assert "더 이상 언급되지 않음" in removed["removal_reason"]

    # 11월/12월: 입력 지문 동일 → LLM 재합성 생략, 변경 0건
    for label in ("step3", "step4"):
        assert steps[label].synth_mode == "skipped_unchanged"
        assert steps[label].diffs == []

    # 강제 재합성(no-op probe) 오탐 0건
    assert report.noop_false_positives == 0
    assert report.total_counts == {"RULE_ADDED": 1, "RULE_MODIFIED": 1, "RULE_REMOVED": 1}

    # 알림 이력 & 리포트 산출물
    history = load_alert_history(tmp_path / ".replay" / TICKER / "alerts" / "history.json")
    states = sorted(h["payload"]["alert_state"] for h in history)
    assert states == ["RULE_ADDED", "RULE_MODIFIED", "RULE_REMOVED"]
    removed_alert = next(h for h in history if h["payload"]["alert_state"] == "RULE_REMOVED")
    assert removed_alert["payload"]["details"]["removal_reason"]

    run_dir = tmp_path / ".replay" / TICKER
    data = json.loads((run_dir / "replay_report.json").read_text(encoding="utf-8"))
    assert data["total_counts"]["RULE_MODIFIED"] == 1
    assert (run_dir / "replay_report.md").exists()
    # 9월(step1) 변경 발생 시 직전 베이스라인(2026-08-31)이 history/로 보관되고, 10월(step2) 변경 시 09-30이 보관됨
    assert (run_dir / "specs" / "포스코인터내셔널" / "history" / "final_2026-08-31.md").exists()
    assert (run_dir / "specs" / "포스코인터내셔널" / "history" / "final_2026-09-30.md").exists()
    assert (run_dir / "specs" / "포스코인터내셔널" / "history" / "CHANGELOG.md").exists()


def test_replay_aborts_on_partial_failure_and_resumes_with_keep(tmp_path: Path) -> None:
    import pytest

    research = _build_research_tree(tmp_path)
    workdir = tmp_path / ".replay"

    def flaky_extractor(report_text: str, ticker: str, image_paths, system_prompt: str) -> AssumptionRuleSet:
        if "신한투자증권" in report_text:
            raise RuntimeError("429 RESOURCE_EXHAUSTED (simulated)")
        return fake_extractor(report_text, ticker, image_paths, system_prompt)

    common = dict(
        baseline_end="2026-08-31",
        final_date="2026-12-11",
        workdir=workdir,
        research_dir=research,
        prefer_llm=False,
    )
    with pytest.raises(RuntimeError, match="신한투자증권"):
        run_replay(TICKER, extractor=flaky_extractor, **common)

    # 실패 단계(step1)에서 Stage 1B가 돌지 않았으므로 알림/최종 룰은 베이스라인 상태 그대로
    partial = json.loads((workdir / TICKER / "replay_report.json").read_text(encoding="utf-8"))
    assert [s["label"] for s in partial["steps"]] == ["baseline"]
    assert load_alert_history(workdir / TICKER / "alerts" / "history.json") == []

    report = run_replay(TICKER, extractor=fake_extractor, reset=False, **common)
    steps = {s.label: s for s in report.steps}
    # step1에서는 실패했던 신한투자증권만 재시도되고, 성공했던 증권사는 재추출되지 않는다
    assert steps["step1"].updated_brokers == ["신한투자증권"]
    assert report.total_counts == {"RULE_ADDED": 1, "RULE_MODIFIED": 1, "RULE_REMOVED": 1}


def test_run_rule_update_is_idempotent_on_rerun(tmp_path: Path) -> None:
    research = _build_research_tree(tmp_path)
    kwargs = dict(
        as_of_date="2026-09-30",
        research_dir=research,
        specs_dir=tmp_path / "specs",
        rules_dir=tmp_path / "rules",
        history_path=tmp_path / "alerts" / "history.json",
        extractor=fake_extractor,
        prefer_llm=False,
    )
    first = run_rule_update(TICKER, **kwargs)
    assert len(first.new_files) == 6
    assert first.synthesis.mode == "deterministic_fallback"

    second = run_rule_update(TICKER, **kwargs)
    assert second.new_files == []
    assert second.synthesis.mode == "skipped_unchanged"
    assert second.diff_items == []

    forced = run_rule_update(TICKER, force_synthesis=True, **kwargs)
    assert forced.synthesis.mode == "deterministic_fallback"
    assert forced.diff_items == []


def test_research_cutoff_ignores_future_reports(tmp_path: Path) -> None:
    research = _build_research_tree(tmp_path)
    res = run_rule_update(
        TICKER,
        as_of_date="2026-08-31",
        research_dir=research,
        specs_dir=tmp_path / "specs",
        rules_dir=tmp_path / "rules",
        history_path=tmp_path / "alerts" / "history.json",
        extractor=fake_extractor,
        prefer_llm=False,
    )
    assert all("2026-07" in f for f in res.new_files)
    assert sorted(res.updated_brokers) == ["DB증권", "삼성증권", "하나증권"]


def _final_rule(hid: str, brokers: list[str], *, unit: str = "USD/MMBtu", value: float = 3.0) -> AssumptionRule:
    r = _rule_from_line(f"RULE|{hid}|NUM|<|{value}|{unit}|market_mcp|natural_gas_futures|2027-12-31")
    return r.model_copy(
        update={
            "source_brokers": [f"{b}(2026-09-20)" for b in brokers],
            "consensus_count": len(brokers),
            "active_broker_count": len(brokers),
        }
    )


def _setup_three_brokers(tmp_path: Path, hid: str) -> dict:
    specs_dir = tmp_path / "specs"
    for b in ("DB증권", "키움증권", "신한투자증권"):
        rule = _rule_from_line(HH.format(v=3.0)).model_copy(
            update={"hypothesis_id": hid, "source_broker": b, "source_date": "2026-09-20"}
        )
        save_broker_spec_markdown(
            TICKER, b, [rule], specs_dir=specs_dir, latest_report_date="2026-09-20", updated_at="2026-09-30"
        )
    return list_broker_specs(TICKER, specs_dir=specs_dir)


def _hh_cluster(canonical_id: str, member_hid: str) -> ConsensusClusterSet:
    return ConsensusClusterSet(
        ticker=TICKER,
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id=canonical_id,
                member_refs=[f"{b}::{member_hid}" for b in ("DB증권", "키움증권", "신한투자증권")],
                name="Henry Hub 하단",
                segment="에너지",
                type="asset",
                monitoring_context="북미 가스전 수익성",
                monitoring_method="3.0 미만 시 경고",
                source=ConsensusSource(provider="market_mcp", query_key="natural_gas_futures"),
            )
        ],
    )


def test_id_drift_is_reconciled_to_existing_final_id(tmp_path: Path) -> None:
    active = _setup_three_brokers(tmp_path, "henry_hub_v2")
    existing = [_final_rule("hh_floor", ["DB증권", "키움증권", "신한투자증권"])]

    final_rules, diags, _ = aggregate_clusters_deterministically(
        TICKER,
        _hh_cluster("henry_hub_price_floor_v2", "henry_hub_v2"),
        active,
        existing,
        as_of_date="2026-09-30",
    )
    assert [r.hypothesis_id for r in final_rules] == ["hh_floor"]
    assert diags[0].reconciled_from == "henry_hub_price_floor_v2"


def test_id_drift_not_reconciled_when_unit_differs(tmp_path: Path) -> None:
    active = _setup_three_brokers(tmp_path, "henry_hub_v2")
    existing = [_final_rule("hh_floor_krw", ["DB증권", "키움증권", "신한투자증권"], unit="KRW/MMBtu", value=4000)]

    final_rules, diags, _ = aggregate_clusters_deterministically(
        TICKER,
        _hh_cluster("henry_hub_price_floor_v2", "henry_hub_v2"),
        active,
        existing,
        as_of_date="2026-09-30",
    )
    assert [r.hypothesis_id for r in final_rules] == ["henry_hub_price_floor_v2"]
    assert diags[0].reconciled_from == ""


def test_expired_broker_rules_do_not_vote(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    for b, dl in (("DB증권", "2026-09-30"), ("키움증권", "2026-09-30"), ("신한투자증권", "2027-12-31")):
        rule = _rule_from_line(HH.format(v=3.0)).model_copy(
            update={"deadline": dl, "source_broker": b, "source_date": "2026-09-20"}
        )
        save_broker_spec_markdown(
            TICKER, b, [rule], specs_dir=specs_dir, latest_report_date="2026-09-20", updated_at="2026-09-30"
        )
    active = list_broker_specs(TICKER, specs_dir=specs_dir)
    final_rules, diags, _ = aggregate_clusters_deterministically(
        TICKER,
        _hh_cluster("hh_floor", "hh_floor"),
        active,
        [],
        as_of_date="2026-10-15",
    )
    # 3개사 중 2개사 가설이 만료 → 1/3(33%) < 35% → 신규 편입 불가
    assert final_rules == []
    assert diags[0].consensus_count == 1


def test_removal_reason_deadline_and_consensus_drop() -> None:
    from engine.synthesize_rules import ClusterDiagnostic

    expired = _final_rule("old_rule", ["DB증권"]).model_copy(update={"deadline": "2026-09-30"})
    dropped = _final_rule("weak_rule", ["DB증권", "키움증권"])
    items = [
        RuleDiffItem("RULE_REMOVED", "old_rule", TICKER, expired, expired),
        RuleDiffItem("RULE_REMOVED", "weak_rule", TICKER, dropped, dropped),
    ]
    diags = [
        ClusterDiagnostic(
            canonical_hypothesis_id="weak_rule",
            name="weak",
            agreeing_brokers=["DB증권"],
            consensus_count=1,
            active_broker_count=6,
            consensus_ratio=1 / 6,
            promoted=False,
        )
    ]
    reasons = derive_removal_reasons(items, diags, as_of_date="2026-10-31", retain_threshold=0.25)
    assert "유효기한 만료" in reasons["old_rule"]
    assert "동의율 하락: 1/6" in reasons["weak_rule"]

    alerts = build_rule_change_alerts(items, as_of_date="2026-10-31", removal_reasons=reasons)
    assert "유효기한 만료" in alerts[0].summary
    assert alerts[1].details["removal_reason"].startswith("동의율 하락")


def test_unit_bucket_hysteresis_and_physical_tiebreak(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    # 2곳은 Bcf(실물), 2곳은 억원(재무) — 동률
    for b, val, unit in (
        ("DB증권", 45.0, "Bcf"),
        ("하나증권", 50.0, "Bcf"),
        ("키움증권", 1600.0, "억원"),
        ("삼성증권", 1500.0, "억원"),
    ):
        rule = _rule_from_line(f"RULE|senex|NUM|<|{val}|{unit}|none|none|2027-12-31").model_copy(
            update={"source_broker": b, "source_date": "2026-11-10"}
        )
        save_broker_spec_markdown(
            TICKER, b, [rule], specs_dir=specs_dir, latest_report_date="2026-11-10", updated_at="2026-11-30"
        )
    active = list_broker_specs(TICKER, specs_dir=specs_dir)
    cset = ConsensusClusterSet(
        ticker=TICKER,
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id="senex",
                member_refs=[f"{b}::senex" for b in active],
                name="세넥스 증산",
                segment="에너지",
                type="fundamental",
                monitoring_context="세넥스 가스전",
                monitoring_method="판매량 점검",
            )
        ],
    )

    # 1) 기존 룰 없을 때 동률이면 재무 단위(억원)보다 실물 단위(Bcf) 우선
    res_fresh, _, _ = aggregate_clusters_deterministically(TICKER, cset, active, [], as_of_date="2026-11-30")
    assert res_fresh[0].condition["unit"] == "Bcf"
    assert res_fresh[0].condition["target_value"] == 47.5

    # 2) 기존 룰이 억원이고 Bcf가 +1표(3 vs 2)여도 히스테리시스로 억원 유지
    extra_rule = _rule_from_line("RULE|senex|NUM|<|48.0|Bcf|none|none|2027-12-31").model_copy(
        update={"source_broker": "신한투자증권", "source_date": "2026-11-10"}
    )
    save_broker_spec_markdown(
        TICKER, "신한투자증권", [extra_rule], specs_dir=specs_dir, latest_report_date="2026-11-10", updated_at="2026-11-30"
    )
    active5 = list_broker_specs(TICKER, specs_dir=specs_dir)
    cset5 = ConsensusClusterSet(
        ticker=TICKER,
        clusters=[cset.clusters[0].model_copy(update={"member_refs": [f"{b}::senex" for b in active5]})],
    )
    existing_krw = [_final_rule("senex", list(active.keys()), unit="억원", value=1550.0)]
    res_hold, _, _ = aggregate_clusters_deterministically(TICKER, cset5, active5, existing_krw, as_of_date="2026-11-30")
    assert res_hold[0].condition["unit"] == "억원"

    # 3) Bcf가 +2표 이상(4 vs 2) 앞서면 Bcf로 전환
    extra2 = _rule_from_line("RULE|senex|NUM|<|49.0|Bcf|none|none|2027-12-31").model_copy(
        update={"source_broker": "미래에셋증권", "source_date": "2026-11-10"}
    )
    save_broker_spec_markdown(
        TICKER, "미래에셋증권", [extra2], specs_dir=specs_dir, latest_report_date="2026-11-10", updated_at="2026-11-30"
    )
    active6 = list_broker_specs(TICKER, specs_dir=specs_dir)
    cset6 = ConsensusClusterSet(
        ticker=TICKER,
        clusters=[cset.clusters[0].model_copy(update={"member_refs": [f"{b}::senex" for b in active6]})],
    )
    res_switch, _, _ = aggregate_clusters_deterministically(TICKER, cset6, active6, existing_krw, as_of_date="2026-11-30")
    assert res_switch[0].condition["unit"] == "Bcf"


def test_event_mode_not_overridden_by_minority_numeric_and_severity_hysteresis(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    # 3곳 EVENT(MEDIUM 3표), 1곳만 NUMERIC(HIGH 1표) -> EVENT 유지, 기존 HIGH면 +2표 우위이므로 MEDIUM 전환
    for b in ("DB증권", "하나증권", "삼성증권"):
        rule = _rule_from_line(LNG).model_copy(
            update={"source_broker": b, "source_date": "2026-11-10", "severity": "MEDIUM"}
        )
        save_broker_spec_markdown(
            TICKER, b, [rule], specs_dir=specs_dir, latest_report_date="2026-11-10", updated_at="2026-11-30"
        )
    num_minority = _rule_from_line("RULE|lng_terminal|NUM|<|133|만kL|none|none|2027-12-31").model_copy(
        update={"source_broker": "키움증권", "source_date": "2026-11-10", "severity": "HIGH"}
    )
    save_broker_spec_markdown(
        TICKER, "키움증권", [num_minority], specs_dir=specs_dir, latest_report_date="2026-11-10", updated_at="2026-11-30"
    )
    # 5번째 증권사가 HIGH 1표 추가 -> MEDIUM 3 vs HIGH 2 (+1표 차이) => 기존 HIGH 유지!
    ev_high = _rule_from_line(LNG).model_copy(
        update={"source_broker": "신한투자증권", "source_date": "2026-11-10", "severity": "HIGH"}
    )
    save_broker_spec_markdown(
        TICKER, "신한투자증권", [ev_high], specs_dir=specs_dir, latest_report_date="2026-11-10", updated_at="2026-11-30"
    )

    active = list_broker_specs(TICKER, specs_dir=specs_dir)
    cset = ConsensusClusterSet(
        ticker=TICKER,
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id="lng_terminal",
                member_refs=[f"{b}::lng_terminal" for b in active],
                name="광양 LNG 터미널",
                segment="에너지",
                type="news",
                monitoring_context="광양 터미널 준공",
                monitoring_method="준공 뉴스 감시",
                merged_keywords=["광양 2터미널", "셰니에르"],
            )
        ],
    )
    existing_high = [_rule_from_line(LNG).model_copy(update={"severity": "HIGH"})]
    res, _, _ = aggregate_clusters_deterministically(TICKER, cset, active, existing_high, as_of_date="2026-11-30")
    assert res[0].condition["eval_mode"] == "EVENT"
    assert res[0].severity == "HIGH"  # MEDIUM(3) vs HIGH(2) = +1표 차이 -> 기존 HIGH 유지

