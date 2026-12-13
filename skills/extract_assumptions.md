---
name: extract_assumptions
description: 리서치 보고서(텍스트/차트/표 이미지)에서 핵심 투자 가정을 추출하여 표준 Spec MD 및 AssumptionRule JSON으로 구조화하는 도메인 스킬
---

# 핵심 투자 가정 추출 및 품질 게이트 원칙

## 1. 결정론적 감시 & 환각 차단 원칙
- 리서치 원문·표·차트에 포함된 **향후 사후 검증이 필요한 명시적 수치, 비교 조건, 정책/통상 이벤트, 시계열 추세**만 추출한다.
- **이미 발표·확정된 과거 실적 수치 제외:** 예를 들어 "3Q26 잠정실적 OP 83.3338조원 발표"처럼 이미 지나가 확정된 과거 실적은 향후 모니터링 조건(`>= 83.3338조원`)으로 만들지 않는다. 대신 향후 확인할 결산 실적 목표, 원문에 명시된 조건부 밸류에이션 기준가(`{ticker}_close_price`), 주주환원 이행, 통상·규제 이벤트, 미확인 리스크를 추출한다.
- 과거 실적 관측치만 적혀 있고 훼손/목표 기준선이 없는 경우, 임의로 반올림한 임계치를 만들지 말고 `status="NEEDS_THRESHOLD"`로 분류한다.
- 원문에 통상·규제 시행 일정이나 정책 키워드(예: 미국 Section 232 / CBP / 온쇼어링 / MIP)가 핵심 리스크로 제시되어 있으면 반드시 `news_mcp` 기반 `EVENT` 가설로 추출한다. 단, **원문에 언급되지 않은 키워드·규제명을 `DATA SOURCE CATALOG` 설명에서 역으로 끌어와 가설을 생성하는 것은 절대 금지**한다.
- 모든 항목에 원문 발췌 문장과 위치(섹션/페이지/파일명)를 `evidence_quote`에 기록한다.

## 2. `맥락(Why)` vs `모니터링 방법(How)` 엄격 분리
- `asset_name`: 추적 대상이 되는 구체적 자산·지표·이벤트 명칭 (예: `국제 유가 (EIA WTI 현물)`, `SK하이닉스 종가 (000660)`).
- `monitoring_context` (**Why & Impact**): 왜 이 가정이 중요한지, 훼손 또는 달성 시 실적/밸류에이션에 어떤 영향을 미치는지 서술한다.
- `monitoring_method` (**How & Trigger**): 아래 3요소를 명확히 서술한다.
  1. **조회 대상 및 기간** (예: `market_mcp의 eia_wti_monthly_avg에서 lag_months=4 기준 월평균 WTI`)
  2. **계산·비교 절차** (예: `최근 4개월 평균과 최근 12개월 평균을 비교`)
  3. **명확한 트리거 기준** (예: `83.06 USD/bbl 미만이면 경고`)

## 3. 실행 방식 (`execution_mode`) 분기 기준
- **`DETERMINISTIC`**: 단일 시점(또는 단순 `lag_months` 단일 월) 수치 비교(`NUMERIC`) 또는 키워드 매칭(`EVENT`)으로 코드가 100% 결정론적으로 판정할 수 있는 경우. `condition`에 기계 조건을 반드시 채운다.
- **`AGENT`**: **다개월 평균(예: 직전 12개월 월평균, 최근 4개월 평균 vs 12개월 평균)**, 추세 전환, 복수 시계열 비교 등 `lag_months` 단일 월 조회나 단순 `operator + target_value`로 표현할 수 없는 복합 시계열 계산 절차인 경우. `condition`은 `{}`로 두고 `monitoring_method`에 3요소를 완결적으로 서술한다.
- **주의 (`NEEDS_THRESHOLD`·`NO_SOURCE`에 `AGENT` 남발 금지):** 임계치나 출처가 없어서 `NEEDS_THRESHOLD`·`NO_SOURCE`로 분류하는 항목은 복합 시계열 계산이 아닌 한 기본 `execution_mode="DETERMINISTIC"`을 유지한다. 키워드 감시 대상이면 `condition={"eval_mode": "EVENT", "keywords": [...]}`를 채우고, 정성 항목이면 `condition={}`로 둔다.

## 4. 3상태 분기 규칙 (Research Quality Gate)
1. **`AUTO_MONITOR`**:
   - `monitoring_method`에 ① 조회 대상/기간 ② 계산·비교 절차 ③ 명확한 트리거 기준이 모두 존재하고,
   - `DATA SOURCE CATALOG`에 등록된 `source(provider, query_key)`에 매핑되며,
   - `DETERMINISTIC`이면 `condition`(`operator`+`target_value` 또는 `keywords`)이 완결된 경우.
2. **`NEEDS_THRESHOLD`**:
   - 리스크나 이벤트는 중요하나 구체적 임계치·연산자·적용 기준이 원문에 누락되거나 비공개인 경우.
3. **`NO_SOURCE`**:
   - 수치 기준은 원문에 명확히 있으나 `DATA SOURCE CATALOG`에서 자동 수집할 수 없는 회사 내부/세부 지표(예: 세부 단위비용, 회사별 실현 ASP, 비공개 LTA 비중)인 경우. `source={"provider": "none", "query_key": "none"}`으로 설정한다.

## 5. 기준일(`as_of_date`) 및 유효 기한(`deadline`) 규칙
- 원문에 명시적 기한(예: 4Q26 결산 → `2027-02-15`, 2027년 1분기 확인 → `2027-03-31`)이 있으면 해당 일자를 `YYYY-MM-DD`로 기입한다.
- 원문에 기한이 명시되지 않은 경우, `as_of_date` 기준 해당 분기말 또는 `as_of_date`로부터 90일 뒤의 분기말을 기본값으로 사용하며, `as_of_date` 이전의 과거 날짜를 넣지 않는다.

## 6. Few-Shot 예시
- **예시 1 (`AUTO_MONITOR` / `DETERMINISTIC`)**:
  - `asset_name`: `국제 유가 (EIA WTI 현물)`
  - `execution_mode`: `DETERMINISTIC`, `source`: `{"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"}`
  - `condition`: `{"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.06, "unit": "USD/bbl", "lag_months": 4}`
- **예시 2 (`AUTO_MONITOR` / `AGENT`)**:
  - `asset_name`: `국제 유가 (WTI 12개월 월평균)`
  - `execution_mode`: `AGENT`, `source`: `{"provider": "market_mcp", "query_key": "eia_wti_monthly_avg"}`
  - `monitoring_method`: `market_mcp에서 WTI 최근 12개월 월평균 시계열을 조회해 최근 12개월 평균이 78.65 USD/bbl 미만이거나 최근 4개월 평균이 12개월 평균을 하회하면 경고`
  - `condition`: `{}`
- **예시 3 (`NO_SOURCE`)**:
  - `asset_name`: `세넥스 원화 단위비용`
  - `source`: `{"provider": "none", "query_key": "none"}`, `status`: `NO_SOURCE`
- **예시 4 (`NEEDS_THRESHOLD`)**:
  - `asset_name`: `SK하이닉스 LTA 계약 조건·재협상 뉴스`
  - `status`: `NEEDS_THRESHOLD` (원문에 계약별 가격 하단·취소 조항 미공개 명시)

## 7. Upsert 및 증권사별 최신 스냅샷 갱신 정책 (Stage 1A)
- 기존 `specs/{ticker}.md` 또는 `specs/{ticker}/brokers/{증권사명}.md`가 주어지면 동일 주제의 가설은 기존 `hypothesis_id`를 유지한다.
- **증권사 스냅샷 갱신(Broker Snapshot Mode)**이 지시된 경우:
  1. **목표 (선행 사업 드라이버 중심 압축)**: 해당 증권사가 `as_of_date` 현재 기준으로 주시하는 **실적 발표 이전 사업부 실적 예측 선행 변수 3~7개**만 정선해 완전한 최신 스냅샷을 반환한다.
  2. **추출 제외 (Lagging Outcome Metrics)**:
     - **목표주가(Target Price) / 적정주가**는 추출하지 않는다.
     - **단순 전사 또는 사업부 연간·분기 영업이익(OP)·매출 절대 달성 목표**(예: "2026년 영업이익 14,640억원 달성", "인니팜 OP 2,609억원 달성", "세넥스 OP 1,705억원 달성") 및 단순 예상 DPS 숫자는 사후 실적 결과치이므로 추출하지 않는다.
  3. **집중 추출 대상 (Leading Business Drivers — P × Q × C + 이벤트)**:
     - **가격/매크로 (P)**: 유가(WTI/Brent, 시차·이동평균 포함), 천연가스(Henry Hub), 팜원유(CPO) 가격, 전력도매가격(SMP), 환율(AUD/KRW, USD/KRW) 등 사업부 판가·수익성 결정 지표
     - **물량/가동률/증설 (Q)**: 가스전 생산·판매량(예: 세넥스 PJ/억cf, 미얀마 판매량), 팜 수확량·CPO 판매량·정제공장 가동률(%), LNG 터미널 저장용량·준공 일정, 신규 가스전(마셀러스 등) 거래종결·생산 개시 일정, 미얀마 4단계 등 개발 공정 일정
     - **원가/스프레드 (C)**: 단위비용, 가스전 생산원가($/MMBtu), 정제/발전 마진
     - **정책/규제/수급 이벤트**: 바이오디젤 B50 의무 혼합 변동, 팜 수출세/DMO 규정 변경, 가스 규제, M&A/장기 오프테이크 계약, 대주주 지분(PRS) 매각·주주환원율 정책 변경
     - *(주의: 정제공장 가동률, 가스전 세부 생산량, 회사별 실현 ASP, 단위비용 등 현재 `DATA SOURCE CATALOG`에 없는 선행 지표는 억지로 `dart_mcp`에 매핑하지 말고 `source={"provider": "none", "query_key": "none"}`, `status="NO_SOURCE"`로 정확히 분류하라.)*
  4. **최신 관점 대체(Supersede) 및 만료 퇴출(Prune)**:
     - 같은 증권사의 과거 리포트에서 제시한 구형 가정·시나리오는 최신 리포트 기준으로 덮어쓴다.
     - 이미 발표된 과거 분기 실적(`4Q25`, `1Q26`, `2Q26`, `3Q26` 확정치 등), 지나간 월간 이벤트, `deadline < as_of_date`인 항목은 반환 목록에서 제거한다.
  5. **알람 방향(`polarity` ↔ `operator`) 정합성, `FLOOR` vs `TARGET` 구분 & 네이밍**:
     - 가격·환율·판매량·가동률 유지 가정은 정상 상태에서 매일 알람이 울리지 않도록 **가정 훼손 이탈 조건(`polarity="BAD"`, 하방 이탈 `<` 또는 `<=`)**으로 작성하고, 원가·비용·부담 상한은 **상방 이탈(`polarity="BAD"`, `>` 또는 `>=`)**으로 작성한다.
     - **즉시형 방어선(`FLOOR`, 기본값) vs 미래 목표·램프업(`TARGET`) 구분**: 신규 공장 상업가동 초기 가동률이나 중장기 증설 목표처럼 `deadline`(예: 2027년 말)까지 점진적으로 도달해야 하는 미래 목표치는 `condition.target_type="TARGET"`으로 명시해 현재 초기 수치가 매일 즉시 이탈로 오탐되지 않도록 한다.
     - **`monitoring_method`와 `condition.operator` 일치 필수**: 설명에 "미만/하회/하락/미달"이라고 적었으면 `operator`는 반드시 `<` 또는 `<=`여야 하며, "이상/초과/상승"이라고 적었으면 `>` 또는 `>=`여야 한다.
     - `hypothesis_id`에는 증권사명이나 일련번호(`hana_01`, `samsung_02`)를 넣지 말고 **의미 기반 영문 스네이크 케이스**(예: `posco_marcellus_henry_hub_floor`, `posco_wti_4m_lag_floor`, `posco_cpo_price_floor`, `posco_palm_refinery_utilization`, `posco_senex_annual_production`, `posco_gwangyang_lng_terminal_expansion`, `posco_indonesia_b50_policy`)로 작성한다.
  6. 각 가설의 `source_date`에 해당 가설을 뒷받침하거나 최신화한 리포트의 발간일(`YYYY-MM-DD`)을 정확히 기입한다. 원문에 직접 언급되지 않은 규제명(예: `ADGSM`)을 카탈로그에서 역유추해 붙이지 않는다.
