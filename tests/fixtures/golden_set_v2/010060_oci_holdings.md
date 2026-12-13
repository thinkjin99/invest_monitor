---
ticker: 010060
company: OCI홀딩스
scope: final
active_window_days: 90
active_broker_count: 10
consensus_threshold: 0.35
source_note: synthesized_from_10_active_brokers
updated_at: 2026-12-11
---

# 010060 모니터링 가정 명세 (최종 컨센서스)

### [NO_SOURCE] 비중국산 폴리실리콘 가격 및 ASP 하한 유지 (`oci_non_china_polysilicon_price_floor`)
- **자산 / 대상**: 비중국산 폴리실리콘 가격 (USD/kg)
- **부문 / 종류**: OCI TerraSus(폴리) | `asset`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `none` : `none`
- **유효 기한**: `2027-03-31`
- **맥락**: 미국의 탈중국 규제와 Section 232 시행 속에서 비중국산 폴리실리콘 가격 및 ASP가 주요 하한선 이상을 유지하며 실적 개선세를 지지하는지 모니터링하기 위함.
- **모니터링 방법**: 마켓 데이터 또는 리서치 언급 비중국산 폴리실리콘 평균 가격이 기준선 이상을 유지하는지 모니터링 (활성 증권사 중앙값 기준: < 17.0 USD/kg)
- **정형 조건**: `NUMERIC | < 17.0 USD/kg`
- **컨센서스**: `5/10` (50.0%) | values=`[17.0, 17.0, 17.0, 17.3]` | DB증권(2026-10-14), 교보증권(2026-10-30), 미래에셋증권(2026-10-29), 키움증권(2026-10-15), 하나증권(2026-10-30)
- **수동 잠금**: `false`
- **근거 원문**:
  > 비중국산 폴리실리콘 가격의 상승세가 유지되는지 확인하기 위함

### [AUTO_MONITOR] 미국 Section 232 및 MIP 규제 정책 시행 및 탈중국 공급망 강화 (`oci_us_section_232_policy_trend`)
- **자산 / 대상**: 미국 Section 232 및 MIP 정책
- **부문 / 종류**: OCI TerraSus | `news`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `news_mcp` : `us_section_232_policy`
- **유효 기한**: `2026-12-31`
- **맥락**: 미국의 Section 232 시행, 최저수입가격(MIP) 및 추가관세 도입에 따른 비중국산 폴리실리콘 프리미엄 확대와 규제 불확실성 해소 여부를 점검.
- **모니터링 방법**: news_mcp의 us_section_232_policy 또는 policy_news_search를 통해 Section 232, MIP 관련 규제 집행 및 세부 지침 발표 뉴스 모니터링
- **정형 조건**: `EVENT | keywords=Section 232, MIP, 최저수입가격, 탈중국, 추가관세`
- **컨센서스**: `7/10` (70.0%) | iM증권(2026-11-05), 미래에셋증권(2026-10-29), 삼성증권(2026-10-30), 신영증권(2026-10-30), 유진투자증권(2026-10-30), 키움증권(2026-10-15), 하나증권(2026-10-30)
- **수동 잠금**: `false`
- **근거 원문**:
  > Section 232 MIP 및 추가관세가 시행됨에 따라 저가 수입품의 가격 경쟁력이 약화되고 비중국산 폴리실리콘 가격 프리미엄 확대

### [AUTO_MONITOR] OCI TerraSus 폴리실리콘 출하량 및 LTA 비중 확대 (`oci_terrasus_shipment_growth`)
- **자산 / 대상**: OCI TerraSus 폴리실리콘 판매량 및 LTA 비중
- **부문 / 종류**: OCI TerraSus(폴리) | `fundamental`
- **영향 / 중요도**: `BAD` / `HIGH`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `dart_mcp` : `010060_quarterly_report`
- **유효 기한**: `2027-03-31`
- **맥락**: 미국 고객사향 LTA 계약 개시 및 신규 계약에 힘입어 TerraSus의 분기 출하량 회복 및 연간 판매량 증가세가 이어지는지 확인.
- **모니터링 방법**: 분기 보고서 또는 공시를 통해 OCI TerraSus의 분기별 출하량, 판매량 및 LTA 계약 비중 추적
- **정형 조건**: `EVENT | keywords=TerraSus, 출하량, 판매량, LTA, 가동률`
- **컨센서스**: `5/10` (50.0%) | values=`[7000.0]` | DB증권(2026-10-14), iM증권(2026-11-24), 삼성증권(2026-12-09), 유진투자증권(2026-10-30), 키움증권(2026-10-15)
- **수동 잠금**: `false`
- **근거 원문**:
  > 연간 TerraSus 판매량이 YoY +30% 증가하여 3만톤에 근접할 것으로 예상된다.

### [AUTO_MONITOR] OCI Enterprise(OCIE) 발전소 프로젝트 매각 및 이익 인식 (`oci_holdings_enterprise_project_sale_recognition`)
- **자산 / 대상**: OCI Enterprise 발전소 프로젝트 매각 영업이익
- **부문 / 종류**: OCI Enterprise | `fundamental`
- **영향 / 중요도**: `BAD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `dart_mcp` : `010060_quarterly_report`
- **유효 기한**: `2027-02-15`
- **맥락**: 4분기 및 차년도 초로 이연된 태양광 발전소 프로젝트(약 250MW~700MW) 매각 영업이익이 정상적으로 실적에 반영되는지 점검.
- **모니터링 방법**: dart_mcp의 분기 실적 공시를 통해 Enterprise 부문의 발전소 프로젝트 매각 이익 인식 여부 확인
- **정형 조건**: `EVENT | keywords=Enterprise, 프로젝트 매각, 영업이익, 발전소`
- **컨센서스**: `5/10` (50.0%) | values=`[200.0]` | DB증권(2026-10-14), iM증권(2026-11-05), 교보증권(2026-10-30), 신영증권(2026-10-30), 유진투자증권(2026-10-30)
- **수동 잠금**: `false`
- **근거 원문**:
  > 이연된 250MW 프로젝트 매각이익이 4Q와 내년초에 순차적으로 인식되어야 실적 변동성 우려가 해소됨.
