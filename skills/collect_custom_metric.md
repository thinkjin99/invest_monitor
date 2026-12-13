---
name: collect_custom_metric
description: 종목별 수집 지침서(sources.md)와 원문 컨텍스트에서 커스텀 KPI 관측치를 구조화 추출하는 스킬
---

# Skill: 커스텀 지표 구조화 수집 (`collect_custom_metric`)

## 입력 구조
1. **수집 지침 (`CollectionGuide`)**: 지표명, `query_key`, 목표 단위(`unit`), 요구 값 유형(`actual | guidance | estimate | proxy`), 탐색 키워드, 구체적 추출 지침(`instructions`).
2. **기준일 (`as_of_date`)**: 이 날짜 이전의 가장 최신 관측치를 찾는다.
3. **원문 컨텍스트 목록**: 각 항목은 `[source_type | source_ref | date]` 헤더와 발췌 본문으로 구성된다.

## 추출 절차
1. 지침의 `instructions`와 `value_type`을 먼저 확인한다.
2. 원문 컨텍스트 중 **가장 최신 기준일/기간**에 해당하는 문장을 찾는다.
3. 지침이 `actual`을 요구한다면, "예상/전망/목표/추정(E)" 표현은 제외하고 "기록/달성/발표/집계(확정)"된 수치만 채택한다.
4. 정량 수치(`value`)가 명확하면 숫자로 기입하고, 정량 단일 숫자가 아닌 복합/이벤트 정보라면 `payload`에 구조화해 기록한다.
5. `evidence_quote`에는 해당 수치나 사실이 나타난 원문 문장을 그대로 발췌한다.
6. 조건을 충족하는 근거가 원문에 없으면 `found=false`, `value=null`로 반환하고 `reason`에 미발견 사유를 1문장으로 적는다.
