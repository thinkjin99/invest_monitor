---
ticker: 000660
company: SK하이닉스
source_note: 2026-10-28-SK하이닉스-3Q-LTA-valuation-review.md
updated_at: 2026-12-11
---

# 000660 모니터링 가정 명세

### [AUTO_MONITOR] SK하이닉스 기존 정상화 모델 기준가 159만원 도달 (`skhynix_base_valuation_price`)
- **자산 / 대상**: SK하이닉스 종가 (000660)
- **부문 / 종류**: 메모리 반도체(밸류에이션) | `asset`
- **영향 / 중요도**: `GOOD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `market_mcp` : `000660_close_price`
- **유효 기한**: `2027-02-15`
- **맥락**: 기존 정상화 모델(OP 180조원 × 78% = NI 140.4조원, PER 8배, 소각 후 706,422,365주 기준 약 159만원) 도달 여부 추적
- **모니터링 방법**: market_mcp의 000660_close_price에서 SK하이닉스 일별 종가를 조회해 1590000 KRW 이상이면 기존 모델 기준가 도달 알림
- **정형 조건**: `NUMERIC | >= 1590000.0 KRW`
- **근거 원문**:
  > 기존 모델: 정상화 OP 180조원 × 78% = NI 140.4조원; PER 8배; 예상 소각 후 706,422,365주 → 약 159만원 (2026-10-28-SK하이닉스-3Q-LTA-valuation-review.md)

### [AUTO_MONITOR] 자사주 20조원 매입 중 10조원 소각 이행 확인 (`skhynix_treasury_share_cancellation`)
- **자산 / 대상**: SK하이닉스 자기주식 소각 공시
- **부문 / 종류**: 주주환원 | `disclosure`
- **영향 / 중요도**: `GOOD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `dart_mcp` : `000660_treasury_cancellation`
- **유효 기한**: `2027-03-31`
- **맥락**: 임직원 보상용 제외 실제 소각 10조원 이행 여부가 예상 소각 주식 수 분모 산정의 핵심
- **모니터링 방법**: dart_mcp의 000660_treasury_cancellation에서 자기주식 소각 공시를 조회해 소각 금액이 10.0 조원 이상이면 이행 확인
- **정형 조건**: `NUMERIC | >= 10.0 조원`
- **근거 원문**:
  > 이번 20조원 매입 중 10조원은 소각, 나머지는 임직원 보상용이며 환원 합계에서 제외한다. (2026-10-28-SK하이닉스-3Q-LTA-valuation-review.md)

### [NO_SOURCE] 2027~2028년 CAPA 대비 LTA 확보 비중 50% 이상 유지 (`skhynix_lta_capa_coverage`)
- **자산 / 대상**: SK하이닉스 CAPA 대비 LTA 확보 비중
- **부문 / 종류**: HBM / 다년 LTA | `fundamental`
- **영향 / 중요도**: `GOOD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2027-03-31`
- **맥락**: LTA 고객 14개, 확보 물량 전체 생산능력의 50% 이상 유지 여부가 이익 지속성 핵심이나 자동 조회 가능한 MCP 수집원 부재
- **모니터링 방법**: 실적발표/컨콜에서 2027~2028년 전체 생산능력 대비 LTA 확보 비중이 50.0% 이상인지 수동 확인 (자동 수집원 없음)
- **정형 조건**: `NUMERIC | >= 50.0 %`
- **근거 원문**:
  > LTA 고객 14개, 확보 물량은 2027~2028년 전체 생산능력의 50% 이상 (2026-10-28-SK하이닉스-3Q-LTA-valuation-review.md)

### [NEEDS_THRESHOLD] LTA 계약별 가격 하단 및 취소/연기 조건 확인 (`skhynix_lta_price_floor_and_cancel_clause`)
- **자산 / 대상**: SK하이닉스 LTA 계약 조건·재협상 뉴스
- **부문 / 종류**: HBM / 다년 LTA | `news`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `news_mcp` : `000660_lta_terms`
- **유효 기한**: `2027-02-15`
- **맥락**: 컨콜 원문 미확보 및 계약별 하단 가격·취소조항 비공개로 하방 완충 수치 기준이 미확정이라 보완 필요
- **모니터링 방법**: news_mcp의 000660_lta_terms에서 LTA 재협상·계약 취소·가격 하단 관련 뉴스를 추적하되 원문 컨콜 확보 후 임계치 보완 필요
- **정형 조건**: `EVENT | keywords=LTA 재협상, 계약 취소, 가격 하단`
- **근거 원문**:
  > 계약별 하단 가격·취소조항은 미공개, LTA의 하방 완충 정도를 수치로 확정할 근거는 없다 (2026-10-28-SK하이닉스-3Q-LTA-valuation-review.md)
