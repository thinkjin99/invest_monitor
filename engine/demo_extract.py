"""오프라인/시연(Demo) 모드용 결정론적 규칙 기반 추출기.

LLM API 키가 없는 오프라인 테스트·데모 환경에서 샘플 리포트를 파싱하기 위해
운영 추출 엔진(`engine/extract_assumptions.py`)으로부터 분리해 관리한다.
"""

from __future__ import annotations

import re
from pathlib import Path

from engine.schemas import AssumptionRule, AssumptionRuleSet


def deterministic_fallback_extract(
    report_text: str,
    ticker: str,
    image_paths: list[Path] | None = None,
    system_prompt: str = "",
) -> AssumptionRuleSet:
    """API 키가 없는 오프라인/시연 환경에서 동작하는 결정론적 규칙 기반 파서."""
    rules: list[AssumptionRule] = []
    text = report_text

    # --- 샘플 리포트(tests/fixtures/senex_report_sample.md) 단위 테스트/시연 패턴 ---
    sales_match = re.search(
        r"4Q26\s*세넥스\s*판매량은\s*(\d+(?:\.\d+)?)억cf\s*\(일평균\s*(\d+(?:\.\d+)?)TJ/d\)\s*수준을\s*하회",
        text,
    )
    if sales_match:
        vol = float(sales_match.group(1))
        daily = float(sales_match.group(2))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_4q26_sales_volume",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="fundamental",
                name="4Q26 판매량 유지 가설",
                monitoring_context="증설 후 판매량 유지 여부 점검. 일평균 판매량 보조지표 지속 모니터링",
                polarity="BAD",
                severity="HIGH",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": "<",
                    "target_value": vol,
                    "unit": "억cf",
                    "sub_metric": {
                        "metric": "daily_sales",
                        "operator": "<",
                        "target_value": daily,
                        "unit": "TJ/d",
                    },
                },
                source={
                    "provider": "market_mcp",
                    "query_key": "senex_quarterly_production",
                },
                deadline="2027-01-31",
                status="AUTO_MONITOR",
                evidence_quote=f"4Q26 세넥스 판매량은 {sales_match.group(1)}억cf(일평균 {sales_match.group(2)}TJ/d) 수준을 하회할 경우 증설 지연으로 판단 (p.14)",
            )
        )

    wti_match = re.search(
        r"(\d+)개월\s*시차를\s*두고\s*WTI\s*\$(\d+(?:\.\d+)?)/bbl을\s*하회",
        text,
    )
    if wti_match:
        lag = int(wti_match.group(1))
        wti = float(wti_match.group(2))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_lagged_wti_floor",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="asset",
                name=f"EIA 현물 WTI {lag}개월 시차 연동",
                monitoring_context=f"호주 내수 및 수출 단가 산식에 직전 {lag}개월 시차 EIA 월평균 WTI 적용",
                polarity="BAD",
                severity="MEDIUM",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": "<",
                    "target_value": wti,
                    "unit": "USD/bbl",
                    "lag_months": lag,
                },
                source={
                    "provider": "market_mcp",
                    "query_key": "eia_wti_monthly_avg",
                },
                deadline="2026-12-31",
                status="AUTO_MONITOR",
                evidence_quote=f"판가 공식 상 {lag}개월 시차를 두고 WTI ${wti_match.group(2)}/bbl을 하회할 경우 마진 스프레드 급감 (p.16)",
            )
        )

    fx_match = re.search(r"AUD/KRW\s*환율\s*(\d+(?:\.\d+)?)원\s*미만", text)
    if fx_match:
        fx = float(fx_match.group(1))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_aud_krw_exchange_rate",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="asset",
                name="호주달러 환율 방어선",
                monitoring_context="원화 환산 매출 인식에 직결되는 AUD/KRW 마지노선 모니터링",
                polarity="BAD",
                severity="MEDIUM",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": "<",
                    "target_value": fx,
                    "unit": "KRW",
                },
                source={"provider": "market_mcp", "query_key": "fx_aud_krw"},
                deadline="2026-12-31",
                status="AUTO_MONITOR",
                evidence_quote=f"AUD/KRW 환율 {fx_match.group(1)}원 미만 시 원화 환산 이익 방어력 약화 (p.18)",
            )
        )

    cost_match = re.search(
        r"단위비용이\s*(\d+(?:\.\d+)?)억원/억cf를\s*넘길\s*경우", text
    )
    if cost_match:
        cost = float(cost_match.group(1))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_krw_unit_cost_cap",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="fundamental",
                name="원화 단위비용 상한선 초과",
                monitoring_context="충족 시 4분기 세넥스 영업이익 전망치를 기존 418억원에서 328억원(-90억원)으로 하향 조정 필요",
                polarity="BAD",
                severity="HIGH",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": ">=",
                    "target_value": cost,
                    "unit": "억원/억cf",
                },
                source={
                    "provider": "market_mcp",
                    "query_key": "senex_cost_per_volume",
                },
                deadline="2027-01-31",
                status="AUTO_MONITOR",
                evidence_quote=f"단위비용이 {cost_match.group(1)}억원/억cf를 넘길 경우 4Q 영업이익은 328억원으로 90억원 감소 불가피 (p.19)",
            )
        )

    op_match = re.search(r"4Q26\s*영업이익\s*(\d+(?:\.\d+)?)억원\s*달성", text)
    if op_match:
        op = float(op_match.group(1))
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_4q26_operating_profit_target",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="disclosure",
                name="4Q26 잠정 실적 확인",
                monitoring_context="실적 공시 발표 시 목표 영업이익 달성 여부 확인",
                polarity="GOOD",
                severity="HIGH",
                condition={
                    "eval_mode": "NUMERIC",
                    "operator": ">=",
                    "target_value": op,
                    "unit": "억원",
                },
                source={
                    "provider": "dart_mcp",
                    "query_key": f"{ticker}_quarterly_report",
                },
                deadline="2027-02-15",
                status="AUTO_MONITOR",
                evidence_quote=f"4Q26 영업이익 {op_match.group(1)}억원 달성 여부가 증설 모멘텀의 최종 확인 잣대 (p.21)",
            )
        )

    if "ADGSM" in text or "호주 내수 가스 공급 규제" in text:
        rules.append(
            AssumptionRule(
                hypothesis_id="senex_aus_domestic_gas_cap",
                ticker=ticker,
                segment="세넥스(호주 가스)",
                type="news",
                name="호주 내수 가스 공급 규제 및 가격 상한제",
                monitoring_context="호주 정부 규제 뉴스 감지 대상이나 구체적 규제 상한가 및 적용 일자 미기재로 보완 필요",
                polarity="BAD",
                severity="MEDIUM",
                condition={
                    "eval_mode": "EVENT",
                    "keywords": ["호주 가스 가격 상한", "ADGSM", "호주 공급 의무"],
                },
                source={
                    "provider": "news_mcp",
                    "query_key": "australia_gas_policy",
                },
                deadline="2026-12-31",
                status="NEEDS_THRESHOLD",
                evidence_quote="정부 규제 및 내수 가스 공급 의무 강화 가능성 상존하나 수치적 영향은 명시되지 않음 (p.23)",
            )
        )

    # 일반 종목/사용자 리포트용 경량 패턴 (타 종목 교차 E2E 지원)
    if not rules:
        generic_num = re.search(
            r"(?P<metric>[가-힣A-Za-z0-9_/\s]{2,25}?)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>원|억원|%|달러|USD|p)?\s*(?P<dir>하회|미만|이상|초과)",
            text,
        )
        if generic_num:
            direction = generic_num.group("dir")
            op = "<" if direction in {"하회", "미만"} else ">="
            metric_name = generic_num.group("metric").strip()
            val = float(generic_num.group("val"))
            unit = (generic_num.group("unit") or "").strip() or "unit"
            rules.append(
                AssumptionRule(
                    hypothesis_id=f"{ticker.lower()}_primary_threshold",
                    ticker=ticker,
                    segment="핵심 지표",
                    type="fundamental",
                    name=f"{metric_name} 임계치 점검",
                    monitoring_context="리포트에서 추출된 명시적 수치 조건 모니터링",
                    polarity="BAD" if op == "<" else "GOOD",
                    severity="HIGH",
                    condition={
                        "eval_mode": "NUMERIC",
                        "operator": op,
                        "target_value": val,
                        "unit": unit,
                    },
                    source={"provider": "market_mcp", "query_key": f"{ticker}_metric"},
                    deadline="2026-12-31",
                    status="AUTO_MONITOR",
                    evidence_quote=generic_num.group(0).strip(),
                )
            )
        elif "수치" in text or "미정" in text or "보완" in text or "규제" in text:
            rules.append(
                AssumptionRule(
                    hypothesis_id=f"{ticker.lower()}_needs_threshold",
                    ticker=ticker,
                    segment="정성 리스크",
                    type="news",
                    name="정성적 리스크 (수치 기준 보완 필요)",
                    monitoring_context="명시적 수치 기준이 누락되어 애널리스트 보완 필요",
                    polarity="BAD",
                    severity="MEDIUM",
                    condition={"eval_mode": "EVENT", "keywords": [ticker]},
                    source={"provider": "news_mcp", "query_key": f"{ticker}_news"},
                    deadline="2026-12-31",
                    status="NEEDS_THRESHOLD",
                    evidence_quote=text.strip().splitlines()[0][:120],
                )
            )

    return AssumptionRuleSet(ticker=ticker, assumptions=rules)
