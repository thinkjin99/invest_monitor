import json
from datetime import date
from pathlib import Path

from engine.extract_assumptions import extract_assumptions
from engine.monitor_and_compare import (
    _dispatch_agent_mcp_call,
    _mcp_tool_declarations,
    evaluate_rule,
    monitor_and_compare,
)
from engine.prompts import compose_agent_prompt
from engine.schemas import AlertPayload, AssumptionRule, AssumptionRuleSet
from engine.storage import load_alert_history, save_rules

ROOT = Path(__file__).parent.parent
EXTRACTOR_ROLE = ROOT / "roles" / "extractor_agent.md"
MONITOR_ROLE = ROOT / "roles" / "monitor_agent.md"
EXTRACT_SKILL = ROOT / "skills" / "extract_assumptions.md"
MONITOR_SKILL = ROOT / "skills" / "monitor_and_compare.md"
GOLDEN_SET_PATH = Path(__file__).parent / "fixtures" / "senex_golden_set.json"


def test_role_and_skill_composition() -> None:
    ext_prompt = compose_agent_prompt(EXTRACTOR_ROLE, EXTRACT_SKILL)
    assert "=== AGENT ROLE ===" in ext_prompt
    assert "리서치 파싱 전담 에이전트" in ext_prompt
    assert "=== DOMAIN SKILL ===" in ext_prompt
    assert "AUTO_MONITOR" in ext_prompt

    mon_prompt = compose_agent_prompt(MONITOR_ROLE, MONITOR_SKILL)
    assert "=== AGENT ROLE ===" in mon_prompt
    assert "데일리 모니터링 전담 에이전트" in mon_prompt
    assert "=== DOMAIN SKILL ===" in mon_prompt
    assert "DEADLINE_EXPIRED" in mon_prompt


def test_extractor_receives_role_and_skill(tmp_path: Path) -> None:
    captured_prompts: list[str] = []

    def mock_extractor(
        report_text: str,
        ticker: str,
        image_paths: list[Path] | None,
        system_prompt: str,
    ) -> AssumptionRuleSet:
        captured_prompts.append(system_prompt)
        return AssumptionRuleSet(ticker=ticker, assumptions=[])

    extract_assumptions(
        report_text="sample",
        ticker="047050",
        rules_dir=tmp_path / "rules",
        role_path=EXTRACTOR_ROLE,
        skill_path=EXTRACT_SKILL,
        extractor=mock_extractor,
    )
    assert len(captured_prompts) == 1
    assert "리서치 파싱 전담 에이전트" in captured_prompts[0]
    assert "NEEDS_THRESHOLD" in captured_prompts[0]


def test_monitor_agent_runner_uses_role_skill_and_mcp_dispatch(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    history_path = tmp_path / "alerts" / "history.json"
    raw = json.loads(GOLDEN_SET_PATH.read_text(encoding="utf-8"))
    rules = [AssumptionRule.model_validate(item) for item in raw]
    save_rules("047050", rules, rules_dir=rules_dir)

    tool_names = {t["function"]["name"] for t in _mcp_tool_declarations()}
    assert tool_names == {
        "query_market_metric",
        "query_macro_series",
        "query_stock_series",
        "query_dart_disclosure",
        "query_policy_news",
    }

    captured_prompts: list[str] = []

    def mock_monitor_agent(
        rule: AssumptionRule,
        system_prompt: str,
        as_of_date: date,
        checked_at: str,
        demo_trigger: bool,
    ) -> AlertPayload | None:
        captured_prompts.append(system_prompt)
        provider = rule.source["provider"]
        tool_map = {
            "market_mcp": "query_market_metric",
            "dart_mcp": "query_dart_disclosure",
            "news_mcp": "query_policy_news",
        }
        obs = _dispatch_agent_mcp_call(
            tool_map[provider],
            {
                "query_key": rule.source["query_key"],
                "lag_months": rule.condition.get("lag_months", 0),
                "keywords": rule.condition.get("keywords", []),
            },
            demo_trigger=demo_trigger,
        )
        return evaluate_rule(rule, obs, as_of_date=as_of_date, checked_at=checked_at)

    res = monitor_and_compare(
        ticker="047050",
        rules_dir=rules_dir,
        history_path=history_path,
        role_path=MONITOR_ROLE,
        skill_path=MONITOR_SKILL,
        demo_trigger=True,
        as_of_date=date(2026, 12, 10),
        checked_at="2026-12-10T09:00:00+09:00",
        agent_runner=mock_monitor_agent,
    )

    assert res.mode == "custom_agent"
    assert res.evaluated_rules == 5
    assert len(res.triggered_alerts) == 5
    assert len(captured_prompts) == 5
    assert "데일리 모니터링 전담 에이전트" in captured_prompts[0]
    assert len(load_alert_history(history_path)) == 5
