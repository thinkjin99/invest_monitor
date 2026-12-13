# HR-AX Monitor

> 상세 아키텍처, 스키마 규격 및 설계 근거는 [`DESIGN.md`](./DESIGN.md)를 참고하세요.

---

## 1. 프로젝트 개요

프로젝트의 목표는 본인이 관심 갖는 종목의 투자 아이디어를 데일리마다 편하게 체크하고 가설이 변동될만한 이벤트가 발생했는지 체크하는 것입니다. 이를 통해 투자자는 본인의 관심 종목에서 투자 아이디어가 흔들릴 만한 상황이 발생했는지 데일리로 체크할 수 있습니다.

### 데일리 리포트 출력 예시

![데일리 투자 아이디어 브리핑 예시](./docs/daily_briefing_example.png)

---

## 2. 동작 방식

전체 흐름은 **리서치 → 에이전트 → Rule → 모니터링 에이전트 → 리포트** 3단계로 동작하며, LLM의 의미 해석과 Python의 결정론적 계산을 분리합니다.

```mermaid
flowchart LR
    A["리서치 보고서<br/>(PDF / MD / TXT)"] --> B["추출·종합 에이전트<br/>extractor · synthesizer"]
    B --> C["최종 Rule<br/>final.md → rules/*.json"]
    C --> D["모니터링·수집 에이전트<br/>monitor · collector"]
    D --> E["브리핑 에이전트<br/>briefing"]
    E --> F["데일리 리포트<br/>HTML / MD / JSON"]
```

### 에이전트 구성

| 에이전트 | 담당 단계 | 역할 |
|---|---|---|
| `extractor_agent` | 리서치 → Rule | 증권사 리포트에서 검증 가능한 핵심 투자 가설(선행 지표·이벤트)을 추출하고, 과거/만료 가설을 정리해 증권사별 최신 스냅샷을 유지 |
| `synthesizer_agent` | 리서치 → Rule | 증권사별로 표현이 다른 가설을 의미 단위로 묶어 최종 컨센서스(`final.md`)를 구성 |
| `monitor_agent` | Rule → 모니터링 | 단순 수치 비교로 처리할 수 없는 복합 시계열 조건과 뉴스·DART 공시 이벤트를 실제 데이터 기반으로 검증 |
| `collector_agent` | Rule → 모니터링 | 정형 API/DB에 없는 종목 특화 비정형 지표(가동률, 외국인 매출 비중 등)를 수집 지침(`sources.md`)에 따라 추출 |
| `briefing_agent` | 모니터링 → 리포트 | 집계된 모니터링 결과와 룰 변경 내역을 바탕으로 데일리 리포트의 핵심 요약(Executive Summary) 및 종목별 해석 작성 |

### 단계별 주요 동작

#### 1) 리서치 → Rule
- **증권사별 증분 추출**: 신규 리포트가 들어온 증권사만 `extractor_agent`로 처리해 `specs/{종목명}/brokers/*.md`를 갱신합니다.
- **컨센서스 종합 및 룰 변경 감지**: 최근 90일 활성 증권사 기준으로 `synthesizer_agent`가 가설을 클러스터링하고, 합의 비율 판정·수치 임계치 중앙값(Median) 계산·수동 잠금(`manual_lock`) 보존은 Python 코드가 결정론적으로 처리합니다.
- **실행 Rule 컴파일**: 최종 마크다운(`final.md`)을 사람이 직접 검토·수정할 수 있으며, 결정론적 파서가 100% 무손실로 실행용 `rules/{ticker}.json`을 생성합니다.

#### 2) Rule → 모니터링
- **DB-First + 외부 Fallback**: 선택적 로컬 DB(`INVEST_WIKI_DB_PATH`)를 우선 조회하고, 미보유·노후화된 지표는 Yahoo Finance, FRED, KPX, Google News RSS(최근 N일 Lookback, 기본 7일), OpenDART 등으로 보충합니다. 모든 조회에 `<= as_of_date` 기준일 컷오프를 적용해 미래 데이터 누수를 방지합니다.
- **하이브리드 판정**: 단순 수치·키워드 조건은 Python 엔진이 즉시 판정하고, 복합 계산이나 뉴스·공시 해석이 필요한 조건만 `monitor_agent`가 검증합니다.
- **비정형 지표 수집**: 정형 API가 없는 종목 특화 지표는 `collector_agent`가 수집해 관측 캐시(`data/observations/`)에 저장하고 갱신 주기에 맞춰 재사용합니다.

#### 3) 모니터링 → 리포트
- **갱신 주기(Cadence) 기반 Delta-First 집계 & `FLOOR`/`TARGET` 분리**: 데이터 요소를 갱신 주기에 따라 `daily`(매일 변동)·`periodic`(월간/분기)·`event`(뉴스·공시)로 자동 분류하고, 직전 브리핑 JSON과 대조해 **미갱신 정기 KPI와 기노출 이벤트(14일 이월 차단)는 상단 변화 피드에서 제외**합니다. 또한 즉시형 방어선(`FLOOR`)과 미래 목표·램프업(`TARGET`, 진척률·역행 감지)을 분리해 불필요한 반복 오탐을 차단합니다.
- **방향성 배지 분류 & Layer 2 일간/정기 분리**: 변화 항목을 `🔴 리스크 이탈`(NEGATIVE) · `🔵 호재 확정`(POSITIVE) · `🟠 룰 변경` · `🟡 관찰`(기준선 근접/뉴스) · `🟢 정기 갱신`(UPDATED) · `⚪ 점검 필요`로 분류하고, 종목 카드는 **일간 추적 지표(Daily, 전일비 Δ)**와 **정기 점검 지표(Periodic, 갱신 당일만 자동 펼침)**로 분리 표시합니다.
- **데일리 브리핑 발행**: `briefing_agent`가 검증된 집계 데이터만 입력받아 한 줄 결론과 종목별 코멘트를 작성하고, `briefing_renderer.py`가 브라우저 열람 및 PDF 인쇄가 가능한 자급형 `reports/daily/{YYYY-MM-DD}.html`(+ `.md`, `.json`)을 생성합니다.

> 각 단계의 세부 규칙(히스테리시스 게이트, 환각 차단 가드레일, 마크다운 포맷 규격 등)은 [`DESIGN.md`](./DESIGN.md)에 정리되어 있습니다.

---

## 3. 설치 및 실행 방법

### 1) 설치 및 환경변수 설정
Python 3.11+ 환경에서 의존성을 설치하고 프로젝트 루트에 `.env` 파일을 생성합니다.

```bash
uv sync
```

```env
# 기본 단일 키 설정
GEMINI_API_KEY=your_api_key

# (선택) 역할별 API 키 분리 시 우선 적용
FLASH_KEY=your_flash_key   # extractor_agent, monitor_agent용
NEON_KEY=your_neon_key     # synthesizer_agent, briefing_agent용

# (선택) 로컬 금융 DB 경로 (미설정 시 외부 API 단독 모드로 동작)
INVEST_WIKI_DB_PATH=/path/to/financial_agent.db

# (선택) 모델 지정
GEMINI_MODEL=gemini-3.5-flash
GEMINI_SYNTHESIZER_MODEL=gemini-4-neon
```

### 2) 예시 종목(포스코인터내셔널 `047050`)으로 바로 실행해보기
저장소에 예시 종목인 **포스코인터내셔널(`047050`)**의 자체 리포트(`research/포스코인터내셔널/`), 스펙(`specs/포스코인터내셔널/`), 룰(`rules/047050.json`), 관측 캐시(`data/observations/047050.jsonl`)가 포함되어 있어 클론 직후 바로 실행해볼 수 있습니다.

```bash
# API 키 / 외부 DB 없이 바로 체험해보기 (시연·오프라인 모드)
uv run python -m engine.run_daily --tickers 047050 --monitor-only --no-llm --no-live-db --demo-trigger

# 포스코인터내셔널 실데이터 모니터링 + 데일리 브리핑 생성
uv run python -m engine.run_daily --tickers 047050 --monitor-only --news-lookback-days 7
```

실행이 끝나면 `reports/daily/{기준일}.html` 파일을 브라우저로 열어 데일리 리포트를 확인할 수 있습니다.

### 3) 새 종목을 처음부터 추가해 실행하기
다른 종목을 처음 추가할 때는 `research/` 아래에 아래 규칙으로 리서치 파일(`.pdf`, `.md`, `.txt`)을 배치합니다. (폴더명 또는 파일명에 종목명·6자리 종목코드, 파일명에 `YYYY-MM-DD` 또는 `YYYYMMDD` 날짜 포함)

```text
research/
└── 삼성전자/                                # 종목명(또는 6자리 종목코드) 폴더
    ├── 삼성증권/                            # 증권사별 폴더
    │   └── 2026-12-01_삼성전자_메모리_업황.pdf
    └── 2026-12-05_자체리포트.md             # 종목 폴더 바로 아래에 두면 자체리포트로 인식
```

파일을 넣은 뒤 아래 명령어를 실행하면 **리서치 추출(`specs/`) → 룰 컴파일(`rules/`) → 실데이터 모니터링 → 데일리 브리핑(`reports/daily/`)**까지 한 번에 생성됩니다.

```bash
# 신규 종목 전체 파이프라인 실행 (예: 삼성전자 005930)
uv run python -m engine.run_daily --tickers 005930

# 등록된 전체 종목 일괄 실행
uv run python -m engine.run_daily --as-of-date 2026-12-13 --news-lookback-days 7

# 룰 업데이트만 실행 (모니터링 생략)
uv run python -m engine.run_daily --update-only
```

### 4) 단일 종목 룰 업데이트 · 리플레이 · 테스트
```bash
# 단일 종목 리서치 증분 반영 + 룰 변경 감지
uv run python -m engine.rule_update update --ticker 047050

# 격리 디렉터리(.replay/)에서 시계열 리플레이 검증
uv run python -m engine.rule_update replay \
  --ticker 047050 \
  --baseline-end 2026-08-31 \
  --final-date 2026-12-11 \
  --verify-noop

# 테스트 실행
uv run pytest
```
