---
name: monitor_and_compare
description: rules/{ticker}.json의 가설(DETERMINISTIC/AGENT)을 2-Track 하이브리드 방식으로 평가해 읽기 전용 FastMCP 지표를 조회하고 AlertPayload를 생성하는 스킬
---

# 데일리 모니터링 및 비교 평가 원칙 (Hybrid 2-Track)

## 1. 상태 및 트랙별 처리 기준
- `AUTO_MONITOR`: `execution_mode`에 따라 `Track A (DETERMINISTIC)` 또는 `Track B (AGENT)`로 평가한다.
- `NEEDS_THRESHOLD` / `NO_SOURCE`: 자동 판정을 수행하지 않고 `SKIPPED` 처리한다.
- 기한 만료(`as_of_date > deadline`): 일반 방어선(`FLOOR`)·`EVENT`·`AGENT`는 결정론적으로 `DEADLINE_EXPIRED` 알람을 생성한다. 단, 미래 목표·램프업(`target_type="TARGET"`) 가설은 기한 도달·경과 시 최신 관측치로 **목표 달성(`POSITIVE`) vs 미달 확정(`NEGATIVE`)**을 먼저 판정하고 관측치 부재 시에만 `DEADLINE_EXPIRED` 처리한다.
- **`Track A (DETERMINISTIC)`**: 결정론적 Python 엔진(`evaluate_rule`)이 `condition`(`NUMERIC` — `FLOOR`/`TARGET` 분리 — 또는 `EVENT`)을 100% 오차 없이 평가한다. `EVENT`는 직전 브리핑의 `seen_event_ids`와 대조해 기노출 기사·공시를 LLM 검증 전에 사전 필터링한다.
- **`Track B (AGENT)`**: `monitor_agent`가 `monitoring_method`를 해석해 시계열 MCP(`query_macro_series`, `query_stock_series`) 등 읽기 전용 도구를 호출하고 판정한다.

## 2. `Track B (AGENT)` 시계열 비교 절차
1. `monitoring_method`에 명시된 기간(예: 최근 12개월)과 `source.query_key`를 확인해 `query_macro_series(query_key=..., months=12)` 또는 `query_stock_series(ticker=..., days=...)`를 호출한다.
2. 도구가 반환한 `summary`(`avg_all`, `avg_recent_4m`, `latest_period`, `latest_value`)와 월별/일별 `series`를 기반으로 `monitoring_method`의 트리거 조건을 평가한다.
3. 도구 결과가 `DATA_MISSING` 또는 `UNSUPPORTED_QUERY`이면 `triggered=True`, `alert_state="NEEDS_CHECK"`를 반환한다.
4. 트리거 조건 충족 시 `triggered=True`, `alert_state="TRIGGERED"`와 함께 관측치·중간 계산 수치(예: `12개월 평균=77.10, 최근 4개월 평균=75.20, 기준=78.65`)를 반드시 `observed_summary`와 `calculation_notes`에 남긴다.

## 3. 알람 중복 차단
- 모든 `AlertPayload`는 `send_alert()`를 통해 `alerts/history.json`의 `alert_hash` 중복 검증을 거친 후에만 발송/기록된다.
