---
ticker: 047050
company: 포스코인터내셔널
scope: broker
broker: KB증권
latest_report_date: 2026-04-30
source_note: 2026-04-30_포스코인터내셔널_No Domestic Substitute_영문.pdf
updated_at: 2026-08-31
---

# 047050 모니터링 가정 명세 (KB증권)

### [NO_SOURCE] Senex 가스전 증설 후 연간 생산·판매량 타겟 달성 여부 (`posco_senex_production_rampup`)
- **자산 / 대상**: Senex 호주 가스전 연간 판매량 (BCF)
- **부문 / 종류**: Energy | `fundamental`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2026-12-31`
- **맥락**: 호주 Senex 가스전 증설 완료 후 생산 정상화에 따른 연간 판매량 타겟(가이던스 45 BCF, 증설 능력 ~57 BCF) 달성 여부가 에너지 부문 이익 성장의 핵심 선행 지표임.
- **모니터링 방법**: 회사 분기 실적발표 및 경영공시를 통해 Senex의 연간 누적 가스 판매량이 최소 가이던스인 45 BCF 미만으로 하회하는지 모니터링
- **정형 조건**: `NUMERIC | < 45.0 BCF`
- **근거 리포트**: KB증권 (2026-01-29)
- **근거 원문**:
  > Senex sales guidance of 45 BCF (vs. 35 BCF in 2025E) looks somewhat conservative given an annual production target of ~57 BCF following capacity expansion. However, expansion has already normalized, so we see guidance as prudent.

### [NEEDS_THRESHOLD] 인도네시아 팜농장 M&A 신규 편입 및 물량 성장·스팟 가격 전가 (`posco_palm_mna_consolidation`)
- **자산 / 대상**: 인도네시아 팜유 신규 농장 연결 편입 및 팜유 판매실적
- **부문 / 종류**: Material | `fundamental`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2026-12-31`
- **맥락**: 인도네시아 팜농장 추가 인수 효과가 연결 편입되고 스팟 가격 반영에 따른 판매량 증가 및 마진 개선이 2026년 2분기부터 소재 부문 수익성을 견인하는 핵심 동인임.
- **모니터링 방법**: 포스코인터내셔널의 팜유 판매실적 공시 및 팜 사업부 가동률/물량을 추적. 세부 단위 생산량 수치가 비공개이므로 전문가 보완 필요.
- **정형 조건**: `NONE`
- **근거 리포트**: KB증권 (2026-04-30)
- **근거 원문**:
  > Palm should deliver both volume growth and margin improvement from 2Q26, with clear passthrough given spot pricing... palm OP rose KRW3.1bn YoY on new plantation consolidation

### [AUTO_MONITOR] 유가 상승에 따른 미얀마·Senex 판매단가 및 발전 SMP 수혜 (`posco_oil_price_upstream_linked`)
- **자산 / 대상**: 국제 유가 (EIA WTI 현물)
- **부문 / 종류**: Energy | `asset`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `market_mcp` : `eia_wti_monthly_avg`
- **유효 기한**: `2026-12-31`
- **맥락**: 미얀마 LNG 판매가 및 Senex 호주 가스 판매가가 유가에 연동되어 있으며, 민간발전 SMP도 시차를 두고 유가 상승 수혜를 받으므로 유가 하락 시 에너지 사업부 판가 하락 위험 발생.
- **모니터링 방법**: market_mcp의 eia_wti_monthly_avg 지표를 통해 4개월 시차 월평균 WTI 유가가 유가 약세 시나리오 하단(70 USD/bbl) 미만으로 하락하는지 모니터링
- **정형 조건**: `NUMERIC | < 70.0 USD/bbl | lag_months=4`
- **근거 리포트**: KB증권 (2026-03-09)
- **근거 원문**:
  > If oil prices are sustained at the current level, profitability may improve. In the Myanmar LNG upstream business, oil prices are the most important factor in price determination, while LNG prices for Senex Energy in Australia in part are also linked to oil prices.

### [NEEDS_THRESHOLD] JKM-Henry Hub LNG 스프레드 확대에 따른 트레이딩 마진 창출 (`posco_jkm_hh_lng_spread`)
- **자산 / 대상**: JKM - Henry Hub LNG 가격 스프레드
- **부문 / 종류**: Energy | `fundamental`
- **영향 / 중요도**: `BAD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2026-12-31`
- **맥락**: 동아시아 LNG 가격(JKM)과 미국 천연가스(Henry Hub) 간 스프레드가 유지·확대될수록 미국 셰일가스 기반 오프테이크 물량을 활용한 LNG 트레이딩 수익성이 극대화됨.
- **모니터링 방법**: JKM과 Henry Hub 선물 가격 차이를 추적하여 LNG 트레이딩 마진 악화 조건 여부 판정. JKM 지표는 수집 카탈로그 미등록 항목으로 NO_SOURCE 분류.
- **정형 조건**: `NONE`
- **근거 리포트**: KB증권 (2026-03-09)
- **근거 원문**:
  > The spread between the Japan Korea Marker (JKM) and the U.S. Henry Hub (HH) LNG prices has been widening... LNG trading companies can also benefit by importing relatively low-priced U.S. LNG and reselling at higher prices.

### [NEEDS_THRESHOLD] 미얀마 가스전 4단계 개발 셔트다운 및 가동일수 감소 리스크 (`posco_myanmar_phase4_shutdown_risk`)
- **자산 / 대상**: 미얀마 가스전 4단계 공정 셔트다운 기간 및 가동일수
- **부문 / 종류**: Energy | `fundamental`
- **영향 / 중요도**: `BAD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2026-12-31`
- **맥락**: 미얀마 가스전 4단계 개발 연결 공정 진행에 따른 일시적 셔트다운 및 가동일수 감소는 미얀마 E&P 사업부의 2026년 판매물량 및 영업이익 일시 하락 요인임.
- **모니터링 방법**: 포스코인터내셔널 공시 및 분기 실적 발표를 통해 미얀마 가스전 4단계 공정 셔트다운에 따른 생산 차질 일정 모니터링.
- **정형 조건**: `NONE`
- **근거 리포트**: KB증권 (2026-01-29)
- **근거 원문**:
  > For Myanmar, OP should fall on reduced operating days (Phase 4 development shutdowns).

### [NEEDS_THRESHOLD] Cheniere Energy 40만톤/년 LNG 장기 오프테이크 개시 (`posco_cheniere_lng_offtake_start`)
- **자산 / 대상**: Cheniere 미국 LNG 오프테이크 도입 물량 (40만톤/년)
- **부문 / 종류**: Energy | `fundamental`
- **영향 / 중요도**: `BAD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2026-12-31`
- **맥락**: 2026년부터 개시되는 미국 Cheniere 사와의 연간 40만톤 LNG 장기 오프테이크 계약 도입이 가시화되면서 총 취급 물량 증가 및 트레이딩 기회가 확대되는지 검증 필요.
- **모니터링 방법**: 2026년 도입 개시 예정인 Cheniere 오프테이크 물량의 정상 수송 및 LNG 취급량 증가 여부를 회사 발표를 통해 확인.
- **정형 조건**: `NONE`
- **근거 리포트**: KB증권 (2026-04-30)
- **근거 원문**:
  > POSCO International’s LNG offtake portfolio consists of 400,000 tpa from Cheniere Energy (starting in 2026)... Growing LNG handling volumes should also provide additional trading opportunities.

### [AUTO_MONITOR] 미국 대미투자특별법 기반 희토류/영구자석 밸류체인 및 에너지 투자 가시화 (`posco_us_rare_earth_energy_investment`)
- **자산 / 대상**: 대미투자 특별법 기반 미국 희토류/에너지 공급망 투자 뉴스
- **부문 / 종류**: Material | `news`
- **영향 / 중요도**: `BAD` / `LOW`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `news_mcp` : `policy_news_search`
- **유효 기한**: `2026-12-31`
- **맥락**: 대미투자 특별법 수혜 아래 미국 내 영구자석/희토류 공급망 구축, 농축우라늄 오프테이크, 미국 상류 LNG 투자 추진 가시화가 중장기 멀티플 리레이팅의 핵심 정성 모멘텀임.
- **모니터링 방법**: news_mcp의 policy_news_search를 이용하여 POSCO International의 미국 영구자석/희토류, 우라늄 오프테이크 관련 주요 뉴스 트래킹
- **정형 조건**: `EVENT | keywords=희토류, 영구자석, 대미투자, 우라늄, 오프테이크`
- **근거 리포트**: KB증권 (2026-04-30)
- **근거 원문**:
  > potential upside in asset value from U.S. investments in energy/rare earths under Korea’s Special Act on Investment in the U.S... building of a permanent magnet value chain in the U.S. that secures enriched uranium offtake
