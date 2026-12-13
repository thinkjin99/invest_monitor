from __future__ import annotations

from pathlib import Path

from engine.schemas import AssumptionRule
from engine.spec_markdown import (
    load_final_spec_markdown,
    save_broker_spec_markdown,
    save_final_spec_markdown,
)
from engine.storage import load_alert_history, load_rules
from engine.synthesize_rules import (
    ConsensusCluster,
    ConsensusClusterSet,
    ConsensusSource,
    aggregate_clusters_deterministically,
    compute_rule_diff,
    filter_active_broker_specs,
    synthesize_final_spec,
)


def _broker_rule(
    hid: str,
    *,
    broker: str,
    source_date: str = "2026-11-15",
    deadline: str = "2027-12-31",
    target_value: float | None = 3.5,
    operator: str = "<",
    unit: str = "USD/MMBtu",
    provider: str = "market_mcp",
    query_key: str = "natural_gas_futures",
    keywords: list[str] | None = None,
    name: str = "북미 가스전 Henry Hub 가격 하단",
    status: str = "AUTO_MONITOR",
    manual_lock: bool = False,
) -> AssumptionRule:
    if keywords is not None:
        cond = {"eval_mode": "EVENT", "keywords": keywords}
        method = f"키워드({', '.join(keywords)}) 관련 뉴스 감지 시 경고"
    elif target_value is not None:
        cond = {
            "eval_mode": "NUMERIC",
            "operator": operator,
            "target_value": target_value,
            "unit": unit,
        }
        method = f"지표가 {target_value} {unit} 미만으로 하회 시 경고"
    else:
        cond = {}
        method = "정성 점검 필요"

    return AssumptionRule(
        hypothesis_id=hid,
        ticker="047050",
        segment="에너지/북미가스전",
        type="news" if keywords is not None else "asset",
        name=name,
        asset_name="미국 천연가스 선물 (Henry Hub)",
        monitoring_context="북미 마셀러스 가스전 수익성 핵심 변수",
        monitoring_method=method,
        execution_mode="DETERMINISTIC",
        polarity="BAD",
        severity="HIGH",
        condition=cond,
        source={"provider": provider, "query_key": query_key},
        deadline=deadline,
        status=status,  # type: ignore[arg-type]
        evidence_quote=f"{broker} ({source_date}) 원문 근거",
        source_broker=broker,
        source_date=source_date,
        manual_lock=manual_lock,
    )


def test_filter_active_broker_specs_90_day_window_and_excludes_house(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    save_broker_spec_markdown(
        "047050", "DB증권", [_broker_rule("r1", broker="DB증권", source_date="2026-12-03")],
        specs_dir=specs_dir, latest_report_date="2026-12-03", updated_at="2026-12-11",
    )
    save_broker_spec_markdown(
        "047050", "KB증권", [_broker_rule("r1", broker="KB증권", source_date="2026-04-30")],
        specs_dir=specs_dir, latest_report_date="2026-04-30", updated_at="2026-12-11",
    )
    save_broker_spec_markdown(
        "047050", "자체리포트", [_broker_rule("r1", broker="자체리포트", source_date="2026-12-11")],
        specs_dir=specs_dir, latest_report_date="2026-12-11", updated_at="2026-12-11",
    )

    from engine.spec_markdown import list_broker_specs

    all_specs = list_broker_specs("047050", specs_dir=specs_dir)
    active, inactive = filter_active_broker_specs(all_specs, as_of_date="2026-12-11", active_window_days=90)

    assert list(active.keys()) == ["DB증권"]
    assert "KB증권" in inactive
    assert "자체리포트" not in active


def test_consensus_gate_50_percent_median_and_hallucination_guard(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    # 4개 활성 증권사 중 3곳이 Henry Hub 동의 (3.0, 3.5, 4.2 -> median=3.5), 1곳만 단독 가설
    brokers_data = {
        "DB증권": [_broker_rule("hh_db", broker="DB증권", target_value=3.5)],
        "하나증권": [_broker_rule("hh_hana", broker="하나증권", target_value=3.0)],
        "IBK투자증권": [_broker_rule("hh_ibk", broker="IBK투자증권", target_value=4.2)],
        "유안타증권": [_broker_rule("solo_yuanta", broker="유안타증권", target_value=1200.0, unit="USD/ton", provider="none", query_key="none", status="NO_SOURCE")],
    }
    for b, rules in brokers_data.items():
        save_broker_spec_markdown("047050", b, rules, specs_dir=specs_dir, latest_report_date="2026-11-20", updated_at="2026-12-11")

    from engine.spec_markdown import list_broker_specs

    active_specs = list_broker_specs("047050", specs_dir=specs_dir)
    cluster_set = ConsensusClusterSet(
        ticker="047050",
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id="posco_marcellus_henry_hub_floor",
                # 중복 표 + 가짜 증권사 참조가 섞여 있어도 결정론적으로 3/4로 정규화되어야 함
                member_refs=[
                    "DB증권::hh_db",
                    "DB증권::hh_db",
                    "하나증권::hh_hana",
                    "IBK투자증권::hh_ibk",
                    "유령증권::fake_id",
                ],
                name="북미 마셀러스 Henry Hub 천연가스 하한선",
                segment="에너지/북미가스전",
                type="asset",
                asset_name="미국 천연가스 선물 (Henry Hub)",
                monitoring_context="북미 가스전 수익성 핵심 변수",
                monitoring_method="Henry Hub 천연가스 선물이 기준선 미만으로 하락 시 경고",
                execution_mode="DETERMINISTIC",
                polarity="BAD",
                severity="HIGH",
                source=ConsensusSource(provider="market_mcp", query_key="natural_gas_futures"),
            ),
            ConsensusCluster(
                canonical_hypothesis_id="posco_solo_cpo",
                member_refs=["유안타증권::solo_yuanta"],  # 1/4 = 25% -> 50% 미만 탈락
                name="CPO 판가",
                segment="인니팜",
                type="asset",
                asset_name="CPO",
                monitoring_context="단독 언급",
                monitoring_method="CPO 1200 미만 시 경고",
                execution_mode="DETERMINISTIC",
                polarity="BAD",
                severity="MEDIUM",
                source=ConsensusSource(provider="none", query_key="none"),
            ),
        ],
    )

    final_rules, diags, _ = aggregate_clusters_deterministically(
        "047050",
        cluster_set,
        active_specs,
        existing_final_rules=[],
        as_of_date="2026-12-11",
        consensus_threshold=0.5,
    )
    assert len(final_rules) == 1
    r = final_rules[0]
    assert r.hypothesis_id == "posco_marcellus_henry_hub_floor"
    assert r.consensus_count == 3
    assert r.active_broker_count == 4
    assert r.broker_values == [3.0, 3.5, 4.2]
    assert r.condition["target_value"] == 3.5
    assert r.status == "AUTO_MONITOR"

    rejected = [d for d in diags if not d.promoted]
    assert len(rejected) == 1
    assert rejected[0].canonical_hypothesis_id == "posco_solo_cpo"


def test_manual_lock_preserves_human_threshold_and_prevents_auto_deletion(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    save_broker_spec_markdown("047050", "DB증권", [_broker_rule("hh", broker="DB증권", target_value=4.0)], specs_dir=specs_dir, latest_report_date="2026-11-20", updated_at="2026-12-11")
    save_broker_spec_markdown("047050", "하나증권", [_broker_rule("hh", broker="하나증권", target_value=4.4)], specs_dir=specs_dir, latest_report_date="2026-11-20", updated_at="2026-12-11")

    locked_existing = [
        _broker_rule("hh", broker="", target_value=3.25, manual_lock=True),
        _broker_rule("custom_house_rule", broker="", target_value=78.0, unit="USD/bbl", query_key="eia_wti_monthly_avg", manual_lock=True),
    ]
    from engine.spec_markdown import list_broker_specs

    active_specs = list_broker_specs("047050", specs_dir=specs_dir)
    cluster_set = ConsensusClusterSet(
        ticker="047050",
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id="hh",
                member_refs=["DB증권::hh", "하나증권::hh"],
                name="Henry Hub",
                segment="에너지",
                type="asset",
                monitoring_context="맥락",
                monitoring_method="미만 시 경고",
                source=ConsensusSource(provider="market_mcp", query_key="natural_gas_futures"),
            )
        ],
    )
    final_rules, _, _ = aggregate_clusters_deterministically(
        "047050",
        cluster_set,
        active_specs,
        existing_final_rules=locked_existing,
        as_of_date="2026-12-11",
    )
    by_id = {r.hypothesis_id: r for r in final_rules}
    # 1) 수동 잠금된 hh는 중앙값 4.2로 덮어쓰이지 않고 수동 3.25 유지 (컨센서스 메타만 업데이트)
    assert by_id["hh"].condition["target_value"] == 3.25
    assert by_id["hh"].manual_lock is True
    assert by_id["hh"].broker_values == [4.0, 4.4]
    assert by_id["hh"].consensus_count == 2
    # 2) 컨센서스 클러스터에 없는 수동 잠금 가설도 삭제되지 않고 보존
    assert "custom_house_rule" in by_id
    assert by_id["custom_house_rule"].manual_lock is True


def test_structural_diff_ignores_wording_and_tiny_drift_but_catches_real_changes() -> None:
    base = _broker_rule("r1", broker="", target_value=3.5, name="기존 이름")
    # 문구만 재작성 + 1.4% 미세 변동 (3% 미만) -> 변경 없음(0건)
    wording_only = base.model_copy(
        update={
            "name": "살짝 바뀐 이름",
            "monitoring_context": "표현만 바뀐 맥락",
            "monitoring_method": "표현만 바뀐 방법",
            "evidence_quote": "새 인용구",
            "condition": {**base.condition, "target_value": 3.55},
        }
    )
    assert compute_rule_diff([base], [wording_only], numeric_rel_tolerance=0.03) == []

    # 실질 변동 (3.5 -> 3.8 = +8.6%) + 신규 추가 + 기존 삭제
    shifted = base.model_copy(update={"condition": {**base.condition, "target_value": 3.8}})
    added = _broker_rule("r_new", broker="", target_value=80.0, unit="USD/bbl")
    removed = _broker_rule("r_old", broker="", target_value=90.0, unit="%")

    diffs = compute_rule_diff([base, removed], [shifted, added], numeric_rel_tolerance=0.03)
    by_type = {d.change_type: d for d in diffs}
    assert set(by_type.keys()) == {"RULE_MODIFIED", "RULE_ADDED", "RULE_REMOVED"}
    assert by_type["RULE_MODIFIED"].changed_fields == ["condition.target_value"]
    assert by_type["RULE_MODIFIED"].before["target_value"] == 3.5
    assert by_type["RULE_MODIFIED"].after["target_value"] == 3.8


def test_synthesize_final_spec_end_to_end_rule_change_alerts(tmp_path: Path) -> None:
    specs_dir = tmp_path / "specs"
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"

    # 1차 베이스라인 구축 (2개사 공통: Henry Hub < 3.5)
    for b, val in [("DB증권", 3.4), ("하나증권", 3.6)]:
        save_broker_spec_markdown(
            "047050", b, [_broker_rule("posco_hh_floor", broker=b, target_value=val)],
            specs_dir=specs_dir, company="포스코인터내셔널", latest_report_date="2026-11-10", updated_at="2026-11-15",
        )

    res1 = synthesize_final_spec(
        "047050",
        as_of_date="2026-11-15",
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        prefer_llm=False,
        emit_alerts_on_initial=False,
    )
    assert len(res1.final_rules) == 1
    assert res1.final_rules[0].condition["target_value"] == 3.5
    assert res1.alerts == []  # 최초 베이스라인 구축 시 알람 미발송
    assert load_final_spec_markdown("047050", specs_dir=specs_dir) is not None
    assert len(load_rules("047050", rules_dir=rules_dir)) == 1

    # 2차 업데이트: 증권사 컨센서스 하향(3.5 -> 3.0) + 신규 공통 가설 편입 -> RULE_MODIFIED + RULE_ADDED 알람 발생!
    for b, val in [("DB증권", 2.9), ("하나증권", 3.1)]:
        save_broker_spec_markdown(
            "047050",
            b,
            [
                _broker_rule("posco_hh_floor", broker=b, target_value=val, source_date="2026-12-05"),
                _broker_rule(
                    "posco_b50_policy",
                    broker=b,
                    target_value=None,
                    keywords=["인도네시아 B50", "바이오디젤", "B50 철회"],
                    provider="news_mcp",
                    query_key="policy_news_search",
                    name="인도네시아 B50 정책",
                    source_date="2026-12-05",
                ),
            ],
            specs_dir=specs_dir,
            company="포스코인터내셔널",
            latest_report_date="2026-12-05",
            updated_at="2026-12-11",
        )

    res2 = synthesize_final_spec(
        "047050",
        as_of_date="2026-12-11",
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        prefer_llm=False,
    )
    assert len(res2.final_rules) == 2
    alert_states = {a.alert_state for a in res2.alerts}
    assert alert_states == {"RULE_MODIFIED", "RULE_ADDED"}
    assert len(load_alert_history(history_path)) == 2

    # 3차 동일 상태 재실행 -> 0 diffs, 0 alerts (중복/오탐 완전 차단)
    res3 = synthesize_final_spec(
        "047050",
        as_of_date="2026-12-11",
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        prefer_llm=False,
    )
    assert res3.diff_items == []
    assert res3.alerts == []


def test_deterministic_majority_vote_for_polarity_and_source(tmp_path: Path) -> None:
    """LLM이 소수 의견의 GOOD/dart_mcp를 고르더라도 동의 증권사 다수결(BAD / NO_SOURCE)이 우선한다."""
    specs_dir = tmp_path / "specs"
    # 5개사 중 4곳이 BAD + none:none, 1곳만 GOOD + dart_mcp
    for b in ("DB증권", "유안타증권", "미래에셋증권", "신한투자증권"):
        save_broker_spec_markdown(
            "047050",
            b,
            [_broker_rule("senex_vol", broker=b, target_value=130.0, unit="억cf", provider="none", query_key="none", status="NO_SOURCE")],
            specs_dir=specs_dir,
            latest_report_date="2026-11-15",
            updated_at="2026-12-11",
        )
    minority = _broker_rule(
        "senex_vol",
        broker="흥국증권",
        target_value=130.0,
        unit="억cf",
        provider="dart_mcp",
        query_key="047050_quarterly_report",
        status="AUTO_MONITOR",
    ).model_copy(update={"polarity": "GOOD"})
    save_broker_spec_markdown(
        "047050", "흥국증권", [minority], specs_dir=specs_dir, latest_report_date="2026-11-15", updated_at="2026-12-11"
    )

    from engine.spec_markdown import list_broker_specs

    active_specs = list_broker_specs("047050", specs_dir=specs_dir)
    cluster_set = ConsensusClusterSet(
        ticker="047050",
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id="senex_vol",
                member_refs=[f"{b}::senex_vol" for b in active_specs],
                name="호주 세넥스 판매량",
                segment="에너지",
                type="fundamental",
                monitoring_context="세넥스 판매량",
                monitoring_method="130억cf 미만 시 경고",
                polarity="GOOD",  # LLM이 소수 의견을 잘못 선택
                source=ConsensusSource(provider="dart_mcp", query_key="047050_quarterly_report"),
            )
        ],
    )
    final_rules, _, _ = aggregate_clusters_deterministically(
        "047050", cluster_set, active_specs, existing_final_rules=[], as_of_date="2026-12-11"
    )
    assert len(final_rules) == 1
    assert final_rules[0].polarity == "BAD"
    assert final_rules[0].source == {"provider": "none", "query_key": "none"}
    assert final_rules[0].status == "NO_SOURCE"


def test_hysteresis_promotes_at_35pct_retains_at_30pct_demotes_below_25pct(tmp_path: Path) -> None:
    """10개 활성 증권사 기준: 3/10(30%)은 신규 진입 불가, 기존 final 룰은 3/10(30%)에서 유지, 2/10(20%)에서 퇴출."""
    specs_dir = tmp_path / "specs"
    brokers = [f"증권{i:02d}" for i in range(1, 11)]
    for idx, b in enumerate(brokers):
        rules = []
        if idx < 3:
            rules.append(_broker_rule("borderline_rule", broker=b, target_value=90.0, unit="%", provider="none", query_key="none", status="NO_SOURCE"))
        if idx < 2:
            rules.append(_broker_rule("fading_rule", broker=b, target_value=80.0, unit="USD/bbl", query_key="eia_wti_monthly_avg"))
        save_broker_spec_markdown("047050", b, rules, specs_dir=specs_dir, latest_report_date="2026-11-20", updated_at="2026-12-11")

    from engine.spec_markdown import list_broker_specs

    active_specs = list_broker_specs("047050", specs_dir=specs_dir)
    cluster_set = ConsensusClusterSet(
        ticker="047050",
        clusters=[
            ConsensusCluster(
                canonical_hypothesis_id="borderline_rule",
                member_refs=[f"증권{i:02d}::borderline_rule" for i in range(1, 4)],  # 3/10 = 30%
                name="경계선 가설",
                segment="인니팜",
                type="fundamental",
                monitoring_context="가동률",
                monitoring_method="90% 미만 경고",
                source=ConsensusSource(provider="none", query_key="none"),
            ),
            ConsensusCluster(
                canonical_hypothesis_id="fading_rule",
                member_refs=[f"증권{i:02d}::fading_rule" for i in range(1, 3)],  # 2/10 = 20%
                name="퇴출 가설",
                segment="에너지",
                type="asset",
                monitoring_context="유가",
                monitoring_method="80 미만 경고",
                source=ConsensusSource(provider="market_mcp", query_key="eia_wti_monthly_avg"),
            ),
        ],
    )

    # 1) 기존 final이 비어있으면 30%는 진입(35%) 미달 -> 0건
    res_new, _, _ = aggregate_clusters_deterministically(
        "047050", cluster_set, active_specs, existing_final_rules=[], as_of_date="2026-12-11",
        consensus_threshold=0.35, retain_threshold=0.25, min_agreeing_brokers=3,
    )
    assert res_new == []

    # 2) 기존 final에 둘 다 있었다면: 30%(>=25%)는 유지, 20%(<25%)는 퇴출!
    existing = [
        _broker_rule("borderline_rule", broker="", target_value=90.0, unit="%", provider="none", query_key="none", status="NO_SOURCE"),
        _broker_rule("fading_rule", broker="", target_value=80.0, unit="USD/bbl", query_key="eia_wti_monthly_avg"),
    ]
    res_retained, _, _ = aggregate_clusters_deterministically(
        "047050", cluster_set, active_specs, existing_final_rules=existing, as_of_date="2026-12-11",
        consensus_threshold=0.35, retain_threshold=0.25, min_agreeing_brokers=3,
    )
    assert [r.hypothesis_id for r in res_retained] == ["borderline_rule"]
