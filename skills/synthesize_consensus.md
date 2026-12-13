---
name: synthesize_consensus
description: 최근 3개월 활성 증권사별 모니터링 룰을 의미 단위로 클러스터링해 최종 컨센서스 명세 후보를 생성하는 도메인 스킬
---

# 증권사별 룰 컨센서스 종합(Stage 1B) 원칙

## 1. 의미적 클러스터링(Semantic Deduplication) 기준
증권사마다 가설 명칭과 `hypothesis_id`가 다르게 작성되므로, 아래 3가지 축이 일치하면 **동일 클러스터**로 묶는다.
1. **동일 사업부/자산(Segment & Asset)**: 예) 북미 마셀러스 가스전, 호주 세넥스 가스전, 인도네시아 팜(PT.PAR/PT.ARC), 광양 LNG 터미널, 미얀마 가스전
2. **동일 선행 변수 유형(Driver Axis)**:
   - **P(가격/환율/매크로)**: WTI 유가, Henry Hub 천연가스, CPO 판가, SMP, AUD/KRW 환율
   - **Q(물량/가동률/증설·인수 일정)**: 세넥스 판매량, 팜 정제 가동률, CPO 판매량, 광양 제2 LNG 터미널 준공, 마셀러스 거래종결, 미얀마 4단계 첫 생산
   - **C(원가/비용)**: 생산원가, 단위비용
   - **Event/Policy(규제·정책)**: 인도네시아 B50 의무 혼합, 인니 팜 수출세/DMO, EU EUDR/RSPO 인증, 대주주 PRS 오버행
3. **금지되는 억지 병합 (측정 지표·단위가 다른 축 분리 필수)**:
   - 가격(P)과 물량(Q), 수익성(마진/OPM)을 하나로 합치지 않는다 (예: `CPO 판가(USD/ton)` ≠ `CPO 생산·판매량(만톤)` ≠ `팜 영업이익률(%)` ≠ `정제공장 가동률(%)`).
   - 같은 사업부라도 **물량(Bcf/억cf/만대/만톤)**과 **재무 실적(억원/조원)**을 하나의 클러스터로 합치지 않는다 (예: `세넥스 가스 판매량(Bcf)` ≠ `세넥스 영업이익(억원)`).
   - 서로 다른 원자재/지표를 하나로 합치지 않는다 (예: `WTI 유가` ≠ `Henry Hub 천연가스`).
   - 이벤트(`EVENT`: 거래종결·준공·규제)와 수치 임계치(`NUMERIC`: 가격·물량·가동률)를 억지로 한 클러스터에 섞지 않는다.
   - 한 증권사의 서로 다른 가설 2개를 같은 클러스터에 중복 넣지 않도록 가장 직접 대응되는 1개만 매핑한다(불가피하게 같은 증권사의 세부 가설이 모두 해당하면 포함하되, Python 코드가 증권사당 1표로 정규화한다).

## 2. 보수적 `hypothesis_id` 및 문구 안정화 원칙
- 입력에 `EXISTING FINAL RULES`가 주어진 경우:
  - 기존 최종 룰과 의미가 같은 클러스터는 **반드시 기존 `hypothesis_id`를 `canonical_hypothesis_id`로 재사용**한다.
  - 기존 최종 룰의 `name`, `monitoring_context`, `monitoring_method`가 여전히 유효하면 표현을 불필요하게 바꾸지 않는다.
- 신규 클러스터인 경우:
  - 증권사명이나 순번 없이 의미 기반 영문 스네이크 케이스(예: `posco_marcellus_henry_hub_floor`, `posco_palm_refinery_utilization`, `posco_indonesia_b50_policy`)를 부여한다.

## 3. 결정론적 Python 후처리와의 역할 분담
- **LLM(`synthesizer_agent`) 담당**:
  - `member_refs`: 실제 입력에 존재하는 `증권사명::hypothesis_id` 목록을 빠짐없이 정확히 매핑.
  - 대표 메타데이터(`name`, `segment`, `type`, `asset_name`, `monitoring_context`, `monitoring_method`, `execution_mode`, `polarity`, `severity`, `source`, `merged_keywords`, `representative_quote`) 정리.
  - **2개 이상 증권사가 공통 언급한 클러스터는 모두 출력**한다 (컨센서스 게이트 필터링은 Python이 결정론적으로 수행하므로, LLM이 임의로 탈락시키거나 비율을 암산하지 않는다).
- **Python 코드 담당 (LLM 암산 금지)**:
  - 최근 3개월 활성 증권사 수(`active_broker_count`) 및 동의 증권사 수(`consensus_count`) 집계
  - 유동 컨센서스 게이트(히스테리시스: 진입 35%+ & 최소 3개사 / 기존 유지 25%+) 판정
  - `NUMERIC` 임계치의 **중앙값(Median)** 계산, 단위 버킷·`EVENT/NUMERIC`·`severity` 히스테리시스 및 `broker_values` 기록
  - `manual_lock: true` 수동 편집 항목 보호
  - 직전 최종 룰 대비 구조적 Diff (`RULE_ADDED` / `RULE_MODIFIED` / `RULE_REMOVED`) 판정

## 4. `source` 및 `execution_mode` 선택 기준
- 클러스터 내 증권사 중 `DATA SOURCE CATALOG`에 등록된 유효 `source(provider, query_key)`를 제시한 곳이 다수이고 해당 지표가 실제로 매핑 가능하면 그 `source`를 채택한다.
- 정제공장 가동률, 가스전 세부 생산량, 회사별 실현 ASP, 단위비용 등 카탈로그에 없는 선행 지표는 `provider="none"`, `query_key="none"`으로 유지한다.
- 시계열 이동평균 비교 등 복합 계산 절차(`AGENT`)가 핵심인 클러스터만 `execution_mode="AGENT"`로 지정하고, 나머지는 `DETERMINISTIC`을 사용한다.
