from __future__ import annotations

import urllib.parse
from pathlib import Path

from engine.monitor_and_compare import (
    DEFAULT_DART_SKILL_PATH,
    DEFAULT_MONITOR_ROLE_PATH,
    DEFAULT_NEWS_SKILL_PATH,
    EventVerificationDecision,
    monitor_and_compare,
    resolve_event_skill_path,
)
from engine.prompts import compose_agent_prompt
from engine.schemas import AssumptionRule
from engine.storage import save_rules
from mcp_servers.external_fetcher import fetch_google_news_rss


def test_fetch_google_news_rss_anchors_company_and_filters_generic_stopwords() -> None:
    requested_urls: list[str] = []

    def fake_get(url: str) -> bytes:
        requested_urls.append(urllib.parse.unquote(url))
        return b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
            <item><title>a1</title><link>http://a1</link><pubDate>Thu, 10 Dec 2026</pubDate><description>d1</description></item>
            <item><title>a2</title><link>http://a2</link><pubDate>Thu, 10 Dec 2026</pubDate><description>d2</description></item>
            <item><title>a3</title><link>http://a3</link><pubDate>Thu, 10 Dec 2026</pubDate><description>d3</description></item>
        </channel></rss>"""

    res = fetch_google_news_rss(
        ["마셀러스", "셰일가스", "클로징", "선적"],
        company_name="포스코인터내셔널",
        http_get=fake_get,
    )
    assert len(res["articles"]) == 3
    assert len(requested_urls) == 1
    assert '"포스코인터내셔널"' in requested_urls[0]
    assert "마셀러스" in requested_urls[0]
    assert "클로징" not in requested_urls[0]
    assert "선적" not in requested_urls[0]


def test_monitor_and_compare_llm_event_verifier_filters_false_positive_and_confirms_true(
    tmp_path: Path,
) -> None:
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    gaps_path = tmp_path / "logs" / "db_gaps.jsonl"

    rule = AssumptionRule(
        hypothesis_id="au_gas_policy_event",
        ticker="047050",
        name="호주 가스 규제 이벤트",
        segment="세넥스",
        asset_name="호주 가스 정책",
        type="news",
        monitoring_context="호주 ADGSM 발동 시 판가 하방 압력",
        monitoring_method="호주 정부 ADGSM 발동 또는 가격 상한 연장 뉴스 발생 시 경고",
        execution_mode="DETERMINISTIC",
        condition={"eval_mode": "EVENT", "keywords": ["ADGSM", "호주 가스 가격 상한"]},
        source={"provider": "news_mcp", "query_key": "australia_gas_policy"},
        polarity="BAD",
        severity="HIGH",
        deadline="2026-12-31",
        status="AUTO_MONITOR",
        evidence_quote="ADGSM 발동 시 위험",
    )
    save_rules("047050", [rule], rules_dir=rules_dir)

    # 1) Verifier가 오탐으로 판단해 필터링하는 경우
    def reject_verifier(r, company, candidates, provider):
        assert company == "포스코인터내셔널"
        assert len(candidates) == 1
        return EventVerificationDecision(
            triggered=False,
            relevant_indices=[],
            reason="동음이의어 방송 프로그램 기사로 가설과 무관함",
            summary="",
        )

    res_rejected = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        gaps_path=gaps_path,
        demo_trigger=True,
        use_live_db=False,
        as_of_date=None,
        event_verifier=reject_verifier,
    )
    assert len(res_rejected.triggered_alerts) == 0
    assert res_rejected.rule_records[0].eval_status == "OK"
    assert "llm_filtered:" in res_rejected.rule_records[0].reason

    # 2) Verifier가 실질 이벤트로 확정하는 경우
    def confirm_verifier(r, company, candidates, provider):
        return EventVerificationDecision(
            triggered=True,
            relevant_indices=[0],
            reason="호주 정부의 ADGSM 발동 검토 및 가격 상한 연장 논의가 확인됨",
            summary="[호주 가스 규제] 호주 정부 ADGSM 발동 검토 착수",
        )

    res_confirmed = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        gaps_path=gaps_path,
        demo_trigger=True,
        use_live_db=False,
        event_verifier=confirm_verifier,
    )
    assert len(res_confirmed.triggered_alerts) == 1
    alert = res_confirmed.triggered_alerts[0]
    assert alert.alert_state == "TRIGGERED"
    assert alert.summary == "[호주 가스 규제] 호주 정부 ADGSM 발동 검토 착수"
    assert alert.details["llm_verified"] is True
    assert alert.details["applied_skill"] == "verify_news_signals.md"
    assert "ADGSM" in alert.details["verification_reason"]


def test_monitor_role_composes_target_specific_skills() -> None:
    news_skill = resolve_event_skill_path("news_mcp")
    dart_skill = resolve_event_skill_path("dart_mcp")
    assert news_skill == DEFAULT_NEWS_SKILL_PATH
    assert dart_skill == DEFAULT_DART_SKILL_PATH

    news_prompt = compose_agent_prompt(DEFAULT_MONITOR_ROLE_PATH, news_skill)
    assert "데일리 모니터링 에이전트" in news_prompt
    assert "뉴스 시그널 검증 스킬" in news_prompt

    dart_prompt = compose_agent_prompt(DEFAULT_MONITOR_ROLE_PATH, dart_skill)
    assert "데일리 모니터링 에이전트" in dart_prompt
    assert "DART 전자공시 검증 스킬" in dart_prompt
