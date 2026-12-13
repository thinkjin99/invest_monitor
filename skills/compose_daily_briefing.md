---
name: compose_daily_briefing
description: 검증된 Stage 1B·3 구조화 결과를 바탕으로 데일리 투자 아이디어 브리핑의 Executive Summary와 종목별 해석(So What?)을 작성하는 스킬
---

# 데일리 투자 아이디어 브리핑 작성 스킬

## 1. 입력 데이터 구조
Python 집계 엔진이 전달하는 JSON에는 아래 정보가 포함됩니다.
- `as_of_date`: 기준일 (`YYYY-MM-DD`), `previous_briefing_date`: 직전 브리핑 기준일
- `counts`: `triggered`, `triggered_negative`, `triggered_positive`, `rule_change`, `watch`, `updated`, `needs_check`, `unchanged_tickers`, `total_tickers`
- `active_tickers`: 변동(`TRIGGERED` / `RULE_CHANGE` / `WATCH` / `UPDATED` / `NEEDS_CHECK`)이 1건 이상 발생한 종목 목록
  - `ticker`, `company`
  - `rule_changes`: Stage 1B에서 발생한 `RULE_ADDED` / `RULE_MODIFIED` / `RULE_REMOVED` 요약 목록
  - `signals`: 금일 변화가 발생한 가설(`daily` 이탈/근접, 신규 갱신된 `periodic` KPI, 미노출 신규 `event`)의 `cadence`, `target_type`, 관측치, `delta_text`, 기준선/목표치, `buffer_pct`/`progress_pct`, 검증 뉴스 요약
  - `ok_count`: 정상 유지(및 금일 미갱신 정기 KPI 포함) 활성 가설 수
- `unchanged_tickers`: 특이 업데이트가 없는 정상 종목 목록 (`ticker`, `company`, `ok_count`)

## 2. 출력 작성 규칙 (`BriefingNarrative`)

### (1) `executive_summary` (2~3문장, 220자 이내 권장)
- **첫 문장**: 전체 관심 종목 중 업데이트가 발생한 종목명과 핵심 변화 성격(리스크 이탈/호재 확정/룰 변경/관찰/정기 갱신)을 명확히 제시한다.
- **둘째 문장**: 우선순위가 가장 높은 변화(`리스크 이탈` → `호재 확정` → `룰 변경` → `관찰` → `정기 갱신` 순) 1~2개를 구체적 수치 또는 사건으로 짚어준다.
- **마지막 문장(무변동 종목 존재 시)**: 특이사항이 없는 나머지 종목명을 묶어 기존 가설이 유지 중임을 1줄로 확인해준다.

### (2) `ticker_commentaries` (변동 있는 종목별 1~2문장)
- `active_tickers`에 포함된 종목 코드(`ticker`)를 키로 하여 각 종목당 **1~2문장**의 "투자 아이디어 관점 해석(So What?)"을 작성한다.
- 단순히 숫자를 기계적으로 나열하지 말고, **해당 가설의 `monitoring_context`(왜 중요한지)와 연결**해 투자 아이디어에 어떤 의미가 있는지 짚는다.
- 한 종목 안에서 호재/유지 신호와 악재/이탈 신호가 함께 있으면 대조해서 균형 있게 정리한다.
- `target_type="TARGET"`(미래 목표/램프업) 가설이 정상 진척(`UPDATED`)으로 보고된 경우 "이탈"로 오해하지 말고 직전 대비 변화(`delta_text`)와 목표 대비 진척률(`progress_pct`) 중심으로 서술한다.
- `unchanged_tickers`에 대해서는 commentary를 생성하지 않는다(결정론적 1줄 요약 사용).

## 3. 톤 & 스타일
- 간결하고 건조한 애널리스트/운용역 데일리 노트 톤 (`~했습니다`, `~유지 중입니다`, `~점검이 필요합니다`).
- 과장된 수식어("충격", "폭락", "긴급")나 매매 지시("매도 권고") 금지.
- 입력에 없는 숫자를 반올림 외에 임의 계산하거나 추정하지 않는다.

## 4. Few-shot 예시
- **executive_summary 예시**:
  "관심 4종목 중 포스코인터내셔널과 신세계에서 투자 아이디어 관련 업데이트 4건이 확인되었습니다. 포스코인터내셔널은 Henry Hub 선물이 기준선($3.50)을 하회하며 이탈 경보가 발생했고, 신세계는 원/달러 환율 컨센서스 방어선 상향과 기준선 근접(+2.8%)이 포착되었습니다. SK하이닉스·OCI홀딩스는 특이사항 없이 기존 가설을 유지 중입니다."
- **ticker_commentaries["047050"] 예시**:
  "에너지 E&P 부문에서 Henry Hub 선물 가격이 하한선($3.50)을 깨며 단기 수익성 점검이 필요하나, 북미 Marcellus 인수 종결은 순항 보도되어 중장기 성장 축은 유지 중입니다. WTI 시차 유가 및 LNG·B50 가설은 정상 범위입니다."
