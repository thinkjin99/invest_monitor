---
ticker: 047050
company: 포스코인터내셔널
updated_at: 2026-12-13
---

# 047050 커스텀 데이터 수집 지침서

### [ACTIVE] 호주 세넥스(Senex) 가스전 분기 판매량 (`posco_senex_gas_volume_expansion`)
- **연결 가설**: `posco_senex_gas_volume_expansion`
- **수집 계층**: `collector_agent`
- **갱신 주기**: `quarterly` (허용 신선도: `120`일)
- **단위 / 값 유형**: `억cf` | `actual`
- **우선 출처**: `broker_report`, `dart`
- **탐색 키워드**: `세넥스`, `Senex`, `판매량`, `생산량`, `증산`, `억cf`, `PJ`
- **참고 URL**: `https://www.poscointl.com`
- **수집 지침**:
  > 포스코인터내셔널 최신 분기 실적 리뷰 리포트 또는 IR/공시 자료에서 호주 세넥스(Senex) 가스전의 최신 확정(Actual) 분기 가스 판매량(또는 생산량, 단위: 억cf)을 추출한다. 만약 억cf 대신 다른 단위(예: PJ, 천톤 등)로만 표기된 경우 payload에 원 단위 수치를 함께 기록하고, 미래 추정치(E)가 아닌 최신 확정 실적치만 채택한다.

### [ACTIVE] 인도네시아 팜 사업 CPO 연간/분기 생산·판매량 (`posco_indonesia_palm_volume_and_capacity`)
- **연결 가설**: `posco_indonesia_palm_volume_and_capacity`
- **수집 계층**: `collector_agent`
- **갱신 주기**: `quarterly` (허용 신선도: `120`일)
- **단위 / 값 유형**: `만톤` | `actual`
- **우선 출처**: `broker_report`, `dart`
- **탐색 키워드**: `CPO`, `인니팜`, `PT.PAR`, `PT.BIA`, `생산능력`, `생산량`, `판매량`, `만톤`
- **참고 URL**: `https://www.poscointl.com`
- **수집 지침**:
  > 포스코인터내셔널 최신 증권사 리포트 또는 IR/공시 자료에서 인도네시아 팜 농장(PT.BIA + PT.PAR 합산)의 최신 확정(Actual) CPO 연간 생산능력 또는 연간 환산/누적 판매량(단위: 만톤)을 추출한다. 톤 단위로 표기된 경우 만톤으로 환산하고(예: 55만톤 -> 55.0), 원문 발췌 근거를 반드시 남긴다.

### [ACTIVE] 인도네시아 PT.ARC 팜유 정제공장 가동률 (`posco_palm_refinery_utilization`)
- **연결 가설**: `posco_palm_refinery_utilization`
- **수집 계층**: `collector_agent`
- **갱신 주기**: `quarterly` (허용 신선도: `120`일)
- **단위 / 값 유형**: `%` | `actual`
- **우선 출처**: `broker_report`, `dart`
- **탐색 키워드**: `PT.ARC`, `정제공장`, `발릭파판`, `가동률`, `상업가동`
- **참고 URL**: `https://www.poscointl.com`
- **수집 지침**:
  > 포스코인터내셔널 최신 증권사 리포트 또는 IR 자료에서 인도네시아 발릭파판 팜유 정제공장(PT.ARC)의 최신 확정(Actual) 가동률(%) 또는 현재 가동 현황을 추출한다. 확정 가동률 수치가 아직 미공개이고 상업가동/램프업 초기 단계라면 그 수치를 정확히 추출하고, 전망치만 있고 확정치가 없으면 found=false로 반환한다.
