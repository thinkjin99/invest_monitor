# HR-AX Monitor 설계서 (Architecture & Spec Design)

## 1. 시스템 목적 및 핵심 가치

애널리스트/운용역의 리서치 보고서(텍스트, 마크다운, PDF, 차트 이미지)에서 **사후 검증 가능한 핵심 투자 아이디어(가정)**를 추출·종합해 항상 최신 컨센서스로 유지하고, **관심 종목의 투자 아이디어에 영향을 미칠 수 있는 ① 컨센서스 변경(`RULE_CHANGE`), ② 핵심 지표 추이·여유폭, ③ 연관 뉴스·공시 이벤트를 매일 자동으로 수집·해석해 한 편의 데일리 브리핑 리포트(Markdown/HTML 페이지)로 자동 발행**하는 투자 아이디어 사후 추적 시스템이다.

> **방향성 진화 (Alert-first → Daily Thesis Briefing-first)**: 건별 경보(Push Alert)만 단편적으로 발송하는 구조는 알람 피로도와 무알람 시 가시성 저하 문제가 있다. 기존 2계층 컨센서스(`brokers/*.md` → `final.md`)와 실데이터 검증 파이프라인을 그대로 핵심 엔진으로 활용하되, 최종 사용자 접점은 **매일 관심 종목들의 투자 아이디어 상태를 한눈에 점검하는 데일리 리포트 자동 발행**으로 확장·전환한다.

핵심 문제 해결 포인트:
1. **리서치-운용 단절 해소**: 보고서 발간 후 시간이 지나도 핵심 전제(유가·환율·판매량·규제·실적)를 매일 자동 추적.
2. **컨센서스 변화(Rule Drift) 감지 & 노이즈 억제**: 1개 증권사의 일회성 코멘트에 흔들리지 않고, **증권사별 최신 스냅샷(`brokers/*.md`) → 최근 3개월 활성 증권사 히스테리시스 컨센서스 게이트(진입 ≥ 35% & 최소 3개사 / 유지 ≥ 25%)** 2계층 구조를 통해 핵심 드라이버만 선별하고, 최종 룰 자체의 추가·수정·삭제를 알림으로 포착.
3. **환각·자의적 추정 차단**: 리포트에 수치/기준/수집원이 불분명한 항목은 AI가 임의로 채우지 않고 `NEEDS_THRESHOLD` / `NO_SOURCE`로 분리해 사람이 보완.
4. **사람 중심 중간 계층**: AI가 뽑은 결과를 곧바로 난해한 JSON으로 굳히지 않고, 사람이 읽고 고칠 수 있는 **표준 마크다운 명세(`specs/{ticker}/final.md`)** 를 거쳐 정형화하며 수동 편집분을 보호.

---

## 2. 전체 파이프라인 구조 (2-Tier Spec + 3-Stage Pipeline)

```text
[Stage 1A] 증권사별 증분 추출 (research/{종목명}/{증권사명}/*.pdf|md|txt)
   │  담당: extractor_agent (LLM 멀티모달: Gemini 우선, Pydantic Structured Output)
   │  종목·증권사 식별: engine/research_loader.py (폴더/파일명 → ticker, broker, report_date 자동 매핑)
   │  증분 처리: .state.json으로 기처리 파일 스킵, 신규 리포트가 유입된 증권사만 기존 스냅샷과 대조 갱신
   │  렌더링: 결정론적 render_spec_markdown()
   ▼
specs/{ticker}/brokers/{증권사명}.md   (각 증권사의 최신 관점 스냅샷 — 오래된/해소 가설은 최신 리포트로 대체·만료)
   │
[Stage 1B] 최종 컨센서스 종합 & 룰 변경 감지
   │  활성 창 필터(코드): 기준일(as_of_date) 기준 최근 3개월(90일) 이내 리포트 발간 증권사만 분모(active_brokers)로 산정
   │  의미적 클러스터링: synthesizer_agent (보수적·저빈도 변경 원칙, 기존 final.md의 hypothesis_id 최대한 유지)
   │  결정론적 집계(코드):
   │    ├─ 컨센서스 게이트: 최근 3개월 활성 증권사 히스테리시스 기준(진입 ≥ 35% & 최소 3개사 / 유지 ≥ 25%) 통과 가설만 최종 룰 편입
   │    ├─ 수치 임계치 병합: 증권사별 NUMERIC 임계치 충돌 시 Python에서 결정론적 중앙값(Median) 산출
   │    └─ 수동 편집 보호: final.md에서 사람이 잠금/보완한 가설(manual_lock)은 자동 재합성 시 보존
   │  구조적 Diff(코드): 직전 rules/{ticker}.json과 비교 → 핵심 필드 변경 시 [룰 변경 알림(RULE_CHANGE)] 발송
   ▼
specs/{ticker}/final.md   ──▶ [사람 검토/수정 지점: Obsidian 또는 UI에서 가설 보완·수동 잠금]
   │
[Stage 2] 표준 명세 → 실행 JSON 컴파일
   │  담당: 결정론적 Markdown 파서(parse_spec_markdown) + 품질 게이트(enforce_quality_gate) [에이전트 X]
   ▼
rules/{ticker}.json (+ rules/history/{ticker}_{YYYY-MM-DD}.json 스냅샷)
   │
[Stage 3] 데일리 모니터링 & 비교 판정 (final 기반 rules/{ticker}.json만 대상)
   │  실데이터 전략: DB-First(financial_agent.db) → External Fallback(Yahoo/RSS/OpenDART)
   │  실행 라우팅:
   │    ├─ Track A (DETERMINISTIC): 단순 수치/키워드 조건 → 결정론적 엔진(evaluate_rule) + EVENT 2차 검증
   │    └─ Track B (AGENT): 복합 계산 절차(예: 4개월 평균 vs 12개월 평균) → monitor_agent + 시계열 MCP
   ▼
AlertPayload(DATA_TRIGGER | RULE_CHANGE) + RuleEvaluationRecord(관측치·여유폭·연관 뉴스) + logs/db_gaps.jsonl
   │
[Stage 4] 데일리 투자 아이디어 브리핑 리포트 발행 (`engine/daily_briefing.py` + `engine/briefing_renderer.py`)
   │  전 종목의 RULE_CHANGE + 지표 스냅샷 + 투자 아이디어 연관 뉴스·공시 해석을 종합
   ▼
reports/daily/{YYYY-MM-DD}.md / .html / .json  (관심 종목 데일리 브리핑 페이지 자동 발행)
```

### 디렉터리 구조 (리서치 대칭형 2계층 + 종목 내부 통합 히스토리)
```text
research/{종목명}/{증권사명}/*.pdf                    # 원본 리서치 (종목별/증권사별)
specs/
  ├── tickers.json                                   # 종목코드 ↔ 종목폴더명 매핑 (SSoT)
  └── {종목명}/                                       # 종목명 기반 폴더 (research/와 1:1 대칭)
      ├── brokers/
      │   ├── 삼성증권.md                             # Stage 1A 최신본: 증권사별 현재 관점 스냅샷
      │   └── 키움증권.md
      ├── final.md                                   # Stage 1B 최신본: 활성 증권사 합의 최종 명세 (사람 편집 지점)
      ├── sources.md                                 # ★ 종목별 커스텀 데이터 수집 지침서 (Tier 2 collector_agent 참조)
      ├── .state.json                                # 처리 완료 리포트 목록·해시, 증권사별 최신 발간일, 종합 입력 지문
      └── history/                                   # ★ 모든 변경 이력 통합 폴더 (임시 폴더·외부 history 분산 금지)
          ├── CHANGELOG.md                           # ★ 사람이 흐름을 한눈에 추적하는 누적 변경 타임라인
          ├── final_{YYYY-MM-DD}[_vN].md             # 통합 명세 스냅샷 (최초 생성·구조적 Diff≥1·수동 편집 시 누적)
          └── brokers/
              └── {증권사명}_{발간일}[_vN].md         # 증권사별 스냅샷 (내용 변경 시마다 비덮어쓰기 누적)
rules/
  └── {ticker}.json                                  # Stage 2 실행 JSON 캐시 (final.md에서 언제든 결정론적 컴파일)
data/
  └── observations/                                  # Tier 2 수집 에이전트 및 수동 보완 관측 결과 캐시 ({ticker}.jsonl)
alerts/
  └── history.json                                   # RULE_CHANGE + DATA_TRIGGER 통합 알림 이력 (중복 차단)
reports/
  └── daily/                                         # Stage 4 데일리 투자 아이디어 브리핑 리포트
      ├── {YYYY-MM-DD}.json                          # 브리핑 구조화 SSoT 데이터
      ├── {YYYY-MM-DD}.md                            # Markdown 브리핑 (Obsidian/Notion 호환)
      └── {YYYY-MM-DD}.html                          # 정적 웹 페이지 브리핑 (브라우저/UI 열람 · PDF 인쇄)
logs/
  ├── db_gaps.jsonl                                  # DB 미보유·노후화·미추출 개선 백로그
  ├── collector_runs.jsonl                           # Tier 2 수집 에이전트 실행 이력 (Tier 1 승격 판단 근거)
  └── runs.jsonl                                     # 전체 종목 일괄 실행 CLI(run_daily) 요약 이력
```
*(종목 폴더명은 직관성을 위해 `specs/{종목명}/`을 기본으로 하며, `specs/tickers.json`으로 6자리 종목코드와 결정론적으로 매핑한다. 모든 변경 이력은 종목 폴더 내부 `history/` 한 곳에서 `CHANGELOG.md` + 비덮어쓰기 마크다운 스냅샷(`_v2`, `_v3`...)으로 영구 누적한다.)*

### 에이전트 배치 및 보수적 종합 원칙
- **Stage 1A (`리서치 → Broker Spec MD`)**: **AI 에이전트 (`extractor_agent`) + 결정론적 렌더러** — LLM이 비정형 문서·이미지를 Pydantic Structured Output(`AssumptionRuleSet`)으로 안전하게 추출하고, 코드(`render_spec_markdown()`)가 100% 규격화된 `specs/{종목명}/brokers/{증권사명}.md`를 갱신한다. 동일 증권사의 신규 리포트 유입 시 기존 스냅샷의 가설을 갱신·대체·만료하며, **내용이 실제로 바뀐 경우에만** `specs/{종목명}/history/brokers/{증권사명}_{발간일}[_vN].md` 스냅샷과 `history/CHANGELOG.md` 항목을 자동 누적한다.
- **Stage 1B (`Broker Spec MD들 → Final Spec MD + Rule Diff`)**: **AI 에이전트 (`synthesizer_agent`) + 결정론적 집계/Diff 엔진** — `synthesizer_agent`는 표현이 다른 증권사별 가설을 의미 단위로 클러스터링하고 기존 `final.md`의 `hypothesis_id`를 최대한 보존한다(**신중·보수적 변경 원칙**: 사소한 문구 재작성이나 일시적 노이즈로 최종 룰을 흔들지 않는다). 단, **합의 비율 판정**, **수치 임계치 중앙값(Median) 계산**, **수동 잠금(`manual_lock`) 보존**, **구조적 Diff(`RULE_ADDED`/`RULE_MODIFIED`/`RULE_REMOVED`) 판정**, **변경 시 통합 이력(`specs/{종목명}/history/final_*.md` + `CHANGELOG.md`) 누적**은 100% 결정론적 Python 코드로 실행한다. (UI 수동 편집·보완 시에도 동일하게 `history/`에 누적한다.)
- **Stage 2 (`Final Spec MD → JSON`)**: **결정론적 코드** — 고정 포맷 1:1 변환(비용 0원, 오차 0%, 재현성 100%). 사람이 Obsidian/에디터에서 수동 편집할 때의 공백·백틱 차이는 관용 파싱하되, 구문 오류 시 가설/라인 단위로 명확한 에러를 반환한다.
- **Stage 3 (`JSON → 모니터링`)**: **하이브리드 (읽기 전용)** — `monitor_agent`는 `rules/{ticker}.json`을 **읽기 전용**으로만 소비하며 `specs/`·`rules/` 파일을 절대 수정·생성하지 않는다.
  - 단순 `NUMERIC` 비교는 결정론적 Python 엔진(`evaluate_rule`)이 0원으로 판정한다.
  - LLM 판정이 필요한 영역은 `roles/monitor_agent.md` 아래 **대상별 전용 스킬 3종**을 결합해 실행한다: 복합 시계열(`skills/monitor_and_compare.md`), 뉴스 이벤트(`skills/verify_news_signals.md`), DART 공시 이벤트(`skills/verify_dart_disclosures.md`).

### 역할별 모델 및 API 키 분리 정책 (`engine/llm_retry.py`)
호출 빈도와 추론 난이도가 다른 Stage 1A/3과 Stage 1B의 모델·API 키를 독립 분리해 **비용 효율**과 **컨센서스 정밀도**, **프로젝트별 지출 상한(Spend Cap) 관리**를 동시에 확보한다.

| 역할 / 단계 | 모델 환경변수 (기본값) | API 키 우선순위 (`get_gemini_api_key`) | 배치 근거 |
|---|---|---|---|
| **Stage 1A (증권사별 추출)** & **Stage 3 (모니터링/이벤트 검증)** | `GEMINI_MODEL` (`gemini-3.5-flash`) | `FLASH_KEY` → `flash_key` → `GEMINI_API_KEY` | 대량 PDF 추출·데일리 검증으로 호출 빈도가 높아 속도·비용 최적 모델 사용 |
| **Stage 1B (최종 컨센서스 종합)** & **Stage 4 (데일리 브리핑 작성)** | `GEMINI_SYNTHESIZER_MODEL` / `GEMINI_BRIEFING_MODEL` (운영: `gemini-4-neon`) | `NEON_KEY` → `neon_key` → `GEMINI_API_KEY` | 종목당 1회·일 1회만 호출되는 고난도 의미 클러스터링·최종 브리핑 종합 해석에 상위 모델 투입 및 Stage 3 할당량과 독립 분리 |

- **Rate-limit / 할당량 방어**: `gemini_retry_delay()`는 일시적 `503` 및 분당 한도(`PerMinute`)만 백오프 재시도하고, 일일 한도(`PerDay`)·지출 상한 초과 시 즉시 실패한다. `--strict` 옵션과 `.state.json` 증분 저장을 결합해 중간 실패 시 불완전한 Stage 1B 종합을 차단하고, 완료된 증권사는 보존한 채 재실행 시 실패분만 이어서 처리한다.

### 알림 이원화 및 룰 변경 알림(Rule Diff) 정책
모든 알림은 **최종 모니터링 룰(`final.md` → `rules/{ticker}.json`)**을 기준으로 아래 2가지 경우에만 발송한다.
1. **룰 변경 알림 (`RULE_CHANGE`)**: Stage 1B 결과 직전 최종 룰 대비 **구조적 변경**이 발생한 경우에만 발송한다.
   - `RULE_ADDED`: 신규 `hypothesis_id`가 활성 증권사 진입 기준(기본 ≥ 35% & 최소 3개사)을 통과해 최종 룰에 편입됨.
   - `RULE_REMOVED`: 기존 `hypothesis_id`가 유지 기준(기본 ≥ 25%) 미만으로 하락하거나 만료되어 최종 룰에서 제외됨.
   - `RULE_MODIFIED`: 단순 설명 문구 변경은 무시하고, 핵심 실행 필드가 실제로 변경된 경우에만 발송.
2. **실데이터 트리거 알림 (`DATA_TRIGGER`)**: Stage 3 데일리 모니터링에서 `rules/{ticker}.json` 조건이 충족되거나(`TRIGGERED`), 기한 만료(`DEADLINE_EXPIRED`), 데이터 결측(`NEEDS_CHECK`)이 발생한 경우 발송한다.

---

## 2.5. 2계층 컨센서스 종합 및 룰 변경 알림 상세 설계

### (1) Stage 1A: 증권사별 증분 스냅샷 & `.state.json`
- **처리 단위**: `research/{종목명}/{증권사명}/` 폴더의 파일을 발간일 오름차순으로 읽는다.
- **중복 파싱 방지 (`.state.json`)**:
  ```json
  {
    "ticker": "004170",
    "processed_files": {
      "삼성증권/2026-11-10_신세계_부의 효과 완화 우려는 상당 부분 반영한 valuation.pdf": {
        "sha256": "...",
        "broker": "삼성증권",
        "report_date": "2026-11-10",
        "processed_at": "2026-12-11T09:00:00+09:00"
      }
    },
    "broker_latest_date": {
      "삼성증권": "2026-11-10",
      "키움증권": "2026-12-08"
    },
    "last_synthesized_at": "2026-12-11"
  }
  ```
- **증권사 스냅샷 갱신 및 낡은 가정 퇴출(Anti-Staleness) 원칙**:
  - 신규 리포트가 유입된 증권사만 `extractor_agent`를 재실행한다.
  - 기존 `brokers/{증권사명}.md`를 함께 입력하되, **과거 데이터·낡은 가정이 누적되어 남지 않도록** 아래 3가지를 강제한다:
    1. **최신 관점 대체(Supersede)**: 동일 주제의 구형 수치·구 목표주가·구 시나리오(예: 상반기 프리뷰·과거 분기 기준가)는 최신 리포트의 가정으로 덮어쓴다.
    2. **만료·종료 이슈 퇴출(Prune)**: 이미 발표 완료된 과거 분기 실적(`4Q25`, `1Q26`, `2Q26` 등), 지나간 월간 확인 이슈, `deadline < as_of_date`인 가설은 스냅샷에서 제거한다.
    3. **유효 관점 수렴**: 1~8월 리포트는 종목 맥락과 초기 베이스라인 형성용으로 활용하되, 최신 3개월(4분기) 리포트가 유입되면 해당 증권사의 현재 유효 관점으로 자연스럽게 수렴시킨다.

### (2) Stage 1B: `synthesizer_agent` + 결정론적 합의·중앙값 엔진
LLM의 의미 이해 능력과 Python 코드의 결정론적 계산을 엄격히 분리한다.

| 책임 영역 | 담당 | 상세 규칙 |
|---|---|---|
| **활성 증권사 필터링** | Python 코드 | 기준일(`as_of_date`) 기준 최근 **3개월(90일)** 이내 리포트를 1건 이상 발간한 증권사만 활성 분모(`active_brokers`)로 인정. 90일 초과 미발간 증권사는 분모와 투표에서 제외. |
| **의미적 클러스터링** | `synthesizer_agent` | 표현이 다른 증권사별 가설(예: "부의 효과 둔화" ↔ "자산효과 둔화")을 동일 의미 클러스터로 묶고, **기존 `final.md`의 `hypothesis_id`를 최대한 유지**. (신중·보수적 변경 원칙: 애매한 경우 새 ID를 만들거나 기존 ID를 쪼개지 않음) |
| **유동 컨센서스 게이트 (히스테리시스)** | Python 코드 | 다사업부 기업 특성상 특정 사업부 핵심 드라이버가 50% 미만(예: 35~49%)에 걸리는 문제를 보완하고 경계 플립플롭을 막기 위해 **진입 기준(기본 35% 이상 & 최소 3개사, 조정 가능) / 유지 기준(기본 25% 이상)** 2단계 히스테리시스 게이트 적용. `polarity`와 `source`도 동의 증권사 다수결로 결정론적 고정. |
| **수치 임계치 병합 (중앙값)** | Python 코드 | 동일 클러스터 내 `NUMERIC` 가설의 증권사별 `target_value` 목록(`broker_values`)에서 **`statistics.median()`**으로 최종 `target_value`를 결정론적 산출. (연산자/단위가 충돌하거나 수치 미기재 증권사가 다수면 `NEEDS_THRESHOLD`로 안전 격리) |
| **수동 편집 보호 (`manual_lock`)** | Python 코드 | `final.md`에서 사람이 `manual_lock: true`로 고정·보완한 가설은 자동 재합성 시 삭제하거나 `condition`/`status`를 덮어쓰지 않고 보존(컨센서스 비율 메타만 갱신). |

> **에이전트 자산**: `roles/synthesizer_agent.md` (보수적 종합 전담 역할, 암산·임의 임계치 생성 금지) + `skills/synthesize_consensus.md` (동의어 클러스터링, 기존 `hypothesis_id` 보존, 대표 문구 선택, 충돌 격리 규칙).

### (3) 구조적 Diff(Structural Diff) & 룰 변경 알림 기준
LLM 재합성 시 표현만 살짝 바뀌어 발생하는 **거짓 알림(False Positive)을 원천 차단**하기 위해, 직전 `rules/{ticker}.json`과 신규 최종 룰을 아래 기준으로 비교한다.

| 변경 유형 | 판정 기준 (결정론적 Python) | 알림 발송 여부 |
|---|---|---|
| **`RULE_ADDED`** | 신규 `hypothesis_id`가 최종 룰에 진입 | **발송 (`RULE_ADDED`)** |
| **`RULE_REMOVED`** | 기존 `hypothesis_id`가 최종 룰에서 제외 (`manual_lock=false`) | **발송 (`RULE_REMOVED`)** |
| **`RULE_MODIFIED` (핵심 실행 필드)** | `condition.operator`, `condition.target_value`(중앙값), `condition.keywords`, `polarity`, `severity`, `status`, `execution_mode` 변경 | **발송 (`RULE_MODIFIED`)** *(단, `target_value` 미세 반올림 변동은 상대 변동 ≥ 3% 등 허용 오차로 노이즈 필터링 가능)* |
| **비핵심 문구·메타 변경** | `name`, `monitoring_context`, `monitoring_method` 문구 재작성, `evidence_quote` 갱신, `consensus_count` 소폭 증감 | **무시 (알림 미발송)** |

**재합성 오탐 방지 가드레일 (결정론적 Python)**:

| 가드레일 | 동작 |
|---|---|
| **입력 지문(Fingerprint) 스킵** | 활성 증권사 집합 + 증권사별 유효 가설 + 게이트 파라미터의 SHA-256을 `.state.json`(`last_synthesis_fingerprint`)에 저장. 직전과 동일하고 만료된 최종 룰이 없으면 LLM 재클러스터링 자체를 생략(`skipped_unchanged`) → 입력 변화 없는 오탐 0건 보장 |
| **ID Drift 복원** | LLM이 기존 축에 새 `hypothesis_id`를 붙여도, 동의 증권사 겹침 계수 ≥ 0.6(최소 2개사) + 조건 형태 호환(NUMERIC: 방향·단위 일치 / EVENT: 키워드 공유)이면 기존 ID로 복원 → 가짜 `REMOVED`+`ADDED` 쌍 차단, 기존 룰 유지 기준(히스테리시스)도 그대로 적용 |
| **만료 가설 투표 차단** | 증권사가 신규 리포트를 내지 않아 Stage 1A Prune이 없더라도 `deadline < as_of_date` 가설은 컨센서스 투표에서 제외 |
| **제외 사유 분류** | `RULE_REMOVED` 알림에 `유효기한 만료` / `동의율 하락 (x/y < 유지 기준)` / `활성 증권사 언급 소멸(90일 경과·가정 철회)` 중 하나를 `details.removal_reason`으로 명시 |

### (3-1) 룰 업데이트 오케스트레이터 (`engine/rule_update.py`)
신규 리서치 유입 시 운영 경로는 단일 진입점 `run_rule_update()`로 묶는다.

```text
python -m engine.rule_update update --ticker 047050 [--as-of-date YYYY-MM-DD]
  ① Stage 1A: .state.json 기준 신규 리포트가 있는 증권사만 증분 추출 (research_cutoff 이후 발간분 무시)
  ② Stage 1B: 활성 90일 창 재종합 (입력 지문 동일 시 생략) → 구조적 Diff → RULE_* 알림
  ③ Stage 2 : rules/{ticker}.json 컴파일 + rules/history/{ticker}_{as_of}.json 스냅샷
```

- 신규 파일이 없어도 Stage 1B는 항상 평가한다: 시간 경과만으로 증권사가 90일 창 밖으로 밀려나거나 가설이 만료되어 `RULE_REMOVED`가 발생할 수 있기 때문이다. 입력이 정말 그대로면 지문 스킵으로 비용 0.
- `probe_resynthesis_stability()`: 임시 복사본에서 강제 재합성(`force=True`)을 돌려 LLM 비결정성으로 인한 Diff 건수를 측정 (운영 산출물 무변경).

- **룰 변경 알림 `AlertPayload` 예시**:
  ```json
  {
    "hypothesis_id": "shinsegae_dept_sssg_slowdown",
    "ticker": "004170",
    "hypothesis_name": "백화점 기존점 성장률 둔화 방어선",
    "polarity": "BAD",
    "severity": "HIGH",
    "alert_state": "RULE_MODIFIED",
    "summary": "[룰 변경] 중앙값 임계치 하향: < 10.0% → < 8.0% (활성 증권사 11/17개사 동의, 64.7%)",
    "checked_source": "synthesizer_agent:consensus_diff",
    "checked_at": "2026-11-15T09:00:00+09:00",
    "details": {
      "alert_category": "RULE_CHANGE",
      "change_type": "RULE_MODIFIED",
      "changed_fields": ["condition.target_value"],
      "before": {"operator": "<", "target_value": 10.0, "unit": "%"},
      "after": {"operator": "<", "target_value": 8.0, "unit": "%"},
      "consensus_count": 11,
      "active_broker_count": 17,
      "broker_values": [6.5, 7.0, 8.0, 8.0, 8.5, 9.0, 10.0],
      "trigger_brokers": ["삼성증권(2026-11-10)", "키움증권(2026-11-11)", "하나증권(2026-11-11)"]
    }
  }
  ```

### (4) 12개월 데이터 활용, 시계열 리플레이 및 골든셋 v2 재정비 (8+4개월)
> **추진 배경**: 기존 단일 노트 기반 골든셋(`tests/fixtures/golden_set/*.md`)은 특정 과거 시점 노트 1건에 묶여 있어 옛날 데이터와 낡은 가정이 혼재하는 한계가 있었다. 기존 골든셋은 **단일 문서 추출·Stage 2 파서 회귀 테스트용**으로 보존하고, 실제 운용·모니터링 품질의 기준은 아래 **4분기 컨센서스 기반 골든셋 v2**로 재정비한다.

현재 `research/`에 적재된 4종목 12개월치(2026-01 ~ 2026-12) 리포트를 아래와 같이 분할해 낡은 가정 퇴출과 룰 변경 감지 품질을 검증한다.
1. **베이스라인 구축 구간 (초기 8개월: `2026-01 ~ 2026-08`)**:
   - 종목별/증권사별 초기 스냅샷(`brokers/*.md`)과 초기 베이스 최종 룰(`final.md`, `as_of_date=2026-08-31`)을 구축하여 종목 맥락과 초기 컨센서스를 형성한다.
2. **증분 리플레이 구간 (후속 4개월 / 4분기 유효 관점: `2026-09 ~ 2026-12`)**:
   - 9월~12월 리포트를 시계열 순(월별 또는 배치 단위)으로 투입하면서, 각 시점의 `as_of_date` 기준 최근 3개월 활성 증권사 창을 이동시킨다.
   - **검증 포인트**:
     - 상반기(1~8월)의 낡은 가정·지나간 이벤트가 4분기 시점의 `final.md`에 잔존하지 않고 정상적으로 `RULE_REMOVED` 퇴출되는지 확인.
     - 실제 4분기 내러티브 전환(예: 신세계 '부의 효과 둔화', SK하이닉스/포스코인터내셔널 실적 눈높이 변화)이 `RULE_ADDED` / `RULE_MODIFIED`로 포착되는지 확인.
     - 동일 상태 재합성 시 단순 문구 변화로 인한 거짓 `RULE_MODIFIED` 알림이 **0건**인지 확인.
   - **리플레이 하네스**: `python -m engine.rule_update replay --ticker 047050 --baseline-end 2026-08-31 --final-date 2026-12-11 [--verify-noop]`
     - 격리 디렉터리 `.replay/{ticker}/`(specs·rules·alerts)에서 베이스라인 → 월말 체크포인트(9/30, 10/31, 11/30) → final-date 순으로 `run_rule_update()`를 재생 (`research_cutoff = as_of_date`로 미래 리포트 차단)
     - 단계별 신규 파일·갱신 증권사·활성 증권사·ADDED/MODIFIED/REMOVED·제외 사유·ID Drift 복원·no-op 오탐을 `replay_report.md/json`으로 기록
3. **골든셋 v2 확정**:
   - 12월 기준(`as_of_date=2026-12-11`) 4분기 활성 증권사 컨센서스 `final.md` 결과를 사람이 검토·교정하여, 낡은 가정이 제거된 **최신 실전 골든셋 v2**로 고정한다.

---

## 3. 통일 필드 구조 (`Spec MD` ↔ `JSON` 1:1 대응)

변동성이 큰 계산 방식(예: 4개월 평균 vs 12개월 평균, 시차 연동, 분기 누적 등)을 일일이 스키마 필드로 쪼개지 않고, **`모니터링 방법(monitoring_method)` 자연어 실행 지침 필드**에 위임함으로써 전체 필드 골격을 작고 고정적으로 유지한다.

### 공통 고정 필드 정의

| 필드명 | JSON 키 | 설명 및 작성 원칙 | 예시 |
|---|---|---|---|
| **가설 ID** | `hypothesis_id` | 영문 소문자 스네이크 케이스 고유 ID (Upsert 키) | `senex_wti_4m_vs_12m_avg` |
| **종목코드 / 부문** | `ticker`, `segment` | 6자리 종목코드 및 세부 사업 부문 | `047050` / `세넥스(호주 가스)` |
| **자산 / 대상** | `asset_name` | 추적 대상이 되는 구체적 자산·지표·이벤트 명칭 | `국제 유가 (WTI 현물/선물)` |
| **종류** | `type` | `asset` \| `fundamental` \| `disclosure` \| `news` | `asset` |
| **맥락 (Why)** | `monitoring_context` | **왜 추적하는지**와 가정 훼손 시 실적/밸류에이션 영향 | `호주 세넥스 및 미얀마 가스전 판가 연동 핵심 변수` |
| **모니터링 방법 (How)** | `monitoring_method` | **① 조회 대상/기간 ② 계산·비교 절차 ③ 트리거 조건**을 명확히 서술 | `WTI 최근 4개월 평균과 12개월 평균을 조회해 4개월 평균 < 12개월 평균이면 경고` |
| **실행 방식** | `execution_mode` | `DETERMINISTIC` (단순 수치/키워드) \| `AGENT` (복합 절차) | `AGENT` |
| **데이터 출처** | `source` | 1차 연결할 MCP `provider`와 `query_key` (없으면 `none`) | `market_mcp : eia_wti_monthly_avg` |
| **정형 조건** *(선택)* | `condition` | `DETERMINISTIC`일 때 코드가 즉시 쓰는 기계 조건(`NUMERIC`/`EVENT`) | `{"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.1, "unit": "USD/bbl", "lag_months": 4}` |
| **영향 / 중요도** | `polarity`, `severity` | 가설/조건 성립 시 영향(`GOOD`/`BAD`) 및 심각도(`HIGH`/`MEDIUM`/`LOW`) | `BAD` / `HIGH` |
| **유효 기한** | `deadline` | `YYYY-MM-DD` (추적 종료 또는 재검토 시점) | `2026-12-31` |
| **관리 상태** | `status` | `AUTO_MONITOR` \| `NEEDS_THRESHOLD` \| `NO_SOURCE` | `AUTO_MONITOR` |
| **근거 리포트** *(선택)* | `source_broker`, `source_date` | (증권사별 룰) 리포트 발행 증권사 및 발간일(`YYYY-MM-DD`) | `삼성증권 (2026-01-22)` |
| **컨센서스 근거** *(최종 룰)* | `source_brokers`, `consensus_count`, `active_broker_count`, `broker_values` | (최종 룰) 동의한 최근 3개월 활성 증권사 목록, 동의 비율(진입 ≥35% / 유지 ≥25%), 중앙값 산출에 쓰인 증권사별 원 임계치 | `10/14개사 (71.4%)` / `[80.0, 83.1, 85.0]` |
| **수동 잠금** *(선택)* | `manual_lock` | 사람이 `final.md`에서 직접 보완·확정한 가설을 자동 재합성 덮어쓰기로부터 보호 | `true` / `false` |
| **근거 원문** | `evidence_quote` | 리서치 원문 발췌 문장 및 위치(페이지/섹션) | `판가 공식 상 ... (p.16)` |

### 필드 설계상의 핵심 가드레일 (함정 방지 규칙)
1. **선행 드라이버 우선 원칙 (Leading Business Drivers Only — 사후 결과치 제외)**:
   - 모니터링의 목적은 **실적 발표 이전에 각 사업부 실적을 추측·선행 검증하는 것**이다.
   - **제외 대상(Lagging Outcome)**: 단순 **목표주가(Target Price)**, 단순 **전사/사업부 분기·연간 영업이익(OP) 절대 달성 목표**("FY26 OP 1.46조 달성", "인니팜 OP 2,609억 달성" 등 실적 발표일에야 확인되는 사후 결과치)는 원칙적으로 모니터링 룰에서 제외한다.
   - **집중 추출 대상(Leading Drivers)**: 사업부 실적을 사전에 예측할 수 있는 **P(유가·Henry Hub·CPO·SMP·환율) · Q(생산량·판매량·팜 수확량·터미널/정제공장 가동률·증설/준공 마일스톤) · C(단위비용·생산원가·스프레드) · 정책/규제/M&A 이벤트(B50·DMO·수출세·자산 거래종결·개발 일정 지연)**에 집중한다.
   - 현재 MCP 카탈로그에 없는 핵심 선행 지표(예: 팜 정제 가동률, 세넥스 세부 생산량, 회사별 실현 ASP, 단위비용)는 억지로 DART 공시에 끼워 맞추지 말고 `NO_SOURCE`로 정확히 기록해 수집원 확장 근거로 삼는다.
2. **`맥락`과 `모니터링 방법`의 엄격한 분리**:
   - `monitoring_context` = **Why & Impact** (투자 논리/민감도)
   - `monitoring_method` = **How & Trigger** (조회·계산·비교 절차)
3. **`AUTO_MONITOR` 3요소 완결성 & 방향(`polarity`/`operator`) 정합성 규칙**:
   - `monitoring_method`에 ① 조회 대상/기간 ② 계산·비교 방법 ③ 명확한 트리거 기준(수치 또는 키워드) 3가지가 모두 있어야 `AUTO_MONITOR` 자격을 부여한다.
   - 기준이 모호하면(예: "유가 하락 시 주의") `status = "NEEDS_THRESHOLD"`로 강제 분류한다.
   - **방향 정합성**: 가격·환율·가동률·판매량 유지 가정은 정상 상태에서 매일 알람이 울리지 않도록 **훼손 이탈 조건(`BAD` + `<`/`<=`, 비용·부담 상한은 `BAD` + `>`/`>=`)**으로 작성하며, `monitoring_method`의 방향 문구(미만/하회 vs 이상/초과)와 `condition.operator`가 모순되지 않아야 한다.
4. **에이전트 판정 증거 의무화 (`Track B`)**:
   - `execution_mode = "AGENT"`로 판정할 때도 `monitor_agent`는 MCP에서 조회한 **실제 시계열/관측 값과 계산 중간 결과**(예: `4개월 평균=81.2`, `12개월 평균=84.5`)를 반드시 `AlertPayload.details`에 남긴다.
   - `monitor_agent` 호출/파싱 실패 시 침묵 정상(`OK`) 처리하지 않고 `NEEDS_CHECK`로 강등한다.
5. **`DETERMINISTIC` 단일 진실 원천(Single Source of Truth) 원칙**:
   - `execution_mode = "DETERMINISTIC"`일 때 실제 판정 엔진이 참조하는 기준은 **`정형 조건(condition)` 1곳**이다.
   - `모니터링 방법(monitoring_method)`은 사람이 읽는 절차 설명이므로, 마크다운에서 임계치를 수정할 때는 반드시 `정형 조건` 라인을 함께 수정한다.

---

## 4. 표준 마크다운 포맷 규격 (`brokers/{증권사}.md` & `final.md`)

사람이 Obsidian/에디터에서 읽기 편하고, Stage 2 Python 파서가 100% 결정론적으로 읽을 수 있는 단일 표준 포맷을 증권사별 스냅샷과 최종 종합 `final.md`가 공유한다.

### 4-1. 증권사별 스냅샷 예시 (`specs/{ticker}/brokers/{증권사명}.md`)
```markdown
---
ticker: 047050
company: 포스코인터내셔널
scope: broker
broker: 삼성증권
latest_report_date: 2026-11-12
source_note: 2026-11-12_포스코인터내셔널_세넥스_증설_점검.pdf
updated_at: 2026-12-11
---

# 047050 모니터링 가정 명세 (삼성증권)

### [AUTO_MONITOR] EIA 현물 WTI 4개월 시차 방어선 (`senex_lagged_wti_floor`)
- **자산 / 대상**: 국제 유가 (WTI)
- **부문 / 종류**: 세넥스(호주 가스) | `asset`
- **영향 / 중요도**: `BAD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `market_mcp` : `eia_wti_monthly_avg`
- **유효 기한**: `2026-12-31`
- **맥락**: 호주 세넥스 판가 연동 핵심 유가 하단 점검
- **모니터링 방법**: market_mcp에서 4개월 시차 WTI 월평균이 83.1 USD/bbl 미만이면 경고
- **정형 조건**: `NUMERIC | < 83.1 USD/bbl | lag_months=4`
- **근거 리포트**: 삼성증권 (2026-11-12)
- **근거 원문**:
  > 판가 공식 상 4개월 시차 WTI $83.1/bbl 하회 시 마진 스프레드 급감 (p.16)
```

### 4-2. 최종 컨센서스 명세 예시 (`specs/{ticker}/final.md`)
```markdown
---
ticker: 047050
company: 포스코인터내셔널
scope: final
active_window_days: 90
active_broker_count: 14
consensus_threshold: 0.35
source_note: synthesized_from_14_active_brokers
updated_at: 2026-12-11
---

# 047050 모니터링 가정 명세 (최종 컨센서스)

### [AUTO_MONITOR] EIA 현물 WTI 4개월 시차 방어선 (`senex_lagged_wti_floor`)
- **자산 / 대상**: 국제 유가 (WTI)
- **부문 / 종류**: 세넥스(호주 가스) | `asset`
- **영향 / 중요도**: `BAD` / `MEDIUM`
- **실행 방식**: `DETERMINISTIC`
- **데이터 출처**: `market_mcp` : `eia_wti_monthly_avg`
- **유효 기한**: `2026-12-31`
- **맥락**: 호주 세넥스 및 미얀마 가스전 판가 확인을 위한 핵심 유가 하단 추적
- **모니터링 방법**: market_mcp에서 4개월 시차 WTI 월평균이 82.0 USD/bbl 미만이면 경고 (활성 증권사 중앙값)
- **정형 조건**: `NUMERIC | < 82.0 USD/bbl | lag_months=4`
- **컨센서스**: `9/14` (64.3%) | values=`[78.0, 80.0, 82.0, 83.1, 85.0]` | 삼성증권(2026-11-12), 하나증권(2026-11-05), 유안타증권(2026-10-28)
- **수동 잠금**: `false`
- **근거 원문**:
  > 판가 공식 상 4개월 시차 WTI 하회 시 마진 스프레드 급감 (삼성증권 2026-11-12 외 8개사 공통)
```

### `정형 조건` 1줄 표기 규격 (100% 무손실 Round-trip)

`specs/{ticker}/final.md` (및 `brokers/{증권사명}.md`) ↔ `rules/{ticker}.json` 간 무손실 변환을 위해 `정형 조건` 라인은 아래 5가지 규격 중 하나를 따른다.

| 유형 | 마크다운 표기 예시 | JSON `condition` 대응 |
|---|---|---|
| **단순 수치 (`NUMERIC`)** | ``NUMERIC | < 83.1 USD/bbl | lag_months=4`` | `{"eval_mode": "NUMERIC", "operator": "<", "target_value": 83.1, "unit": "USD/bbl", "lag_months": 4}` |
| **미래 목표·램프업 (`TARGET`)** | ``NUMERIC | < 90.0 % | target_type=TARGET`` | `{"eval_mode": "NUMERIC", "operator": "<", "target_value": 90.0, "unit": "%", "target_type": "TARGET"}` |
| **보조지표 포함 (`NUMERIC` + `sub_metric`)** | ``NUMERIC | < 140.0 억cf | sub_metric=daily_sales<118.0 TJ/d`` | `{"eval_mode": "NUMERIC", ..., "sub_metric": {"metric": "daily_sales", "operator": "<", "target_value": 118.0, "unit": "TJ/d"}}` |
| **키워드 이벤트 (`EVENT`)** | ``EVENT | keywords=ADGSM, 호주 가스 가격 상한, 호주 공급 의무`` | `{"eval_mode": "EVENT", "keywords": ["ADGSM", "호주 가스 가격 상한", "호주 공급 의무"]}` |
| **에이전트 복합 절차 (`AGENT`)** | ``AGENT_METHOD`` | `{}` (`monitoring_method`로 `monitor_agent` 실행) |
| **조건 미확정 (`NEEDS_THRESHOLD` 등)** | ``NONE`` | `{}` |

*(파서는 사람이 마크다운을 직접 편집할 때 발생할 수 있는 불필요한 공백·백틱 유무에 관대하게 동작하며, 규격 위반 시 해당 `hypothesis_id`와 라인 번호를 포함한 검증 에러를 반환한다.)*

---

## 5. 실데이터 전략: DB-First + External Fallback + Gap Logging

1. **1차 조회 (Read-Only 로컬 DB, 선택)**: `INVEST_WIKI_DB_PATH` 환경변수(또는 프로젝트 상대 경로 `data/local/financial_agent.db`)에 SQLite DB가 있으면 우선 조회하고, 미존재 시 외부 API 단독 모드로 동작한다. 모든 DB/외부 조회에는 `<= as_of_date` 기준일 컷오프를 적용해 리플레이 시 미래 데이터 누수(Look-ahead Bias)를 차단한다.
   - 거시/환율/원자재(`macro_indicator_values`, 월평균 시차 집계 지원)
   - 국내 주식(`stock_daily_ohlcv`)
   - 전자공시(`dart_filings`, 추후 `dart_financial_facts` 확장)
   - 뉴스(`external_articles`)
2. **신선도(`staleness_days`) 검사 & 2차 외부 보충**:
   - DB에 데이터가 없거나(`DB_MISSING`) 기준일 대비 노후화(`DB_STALE`)된 경우, 외부 소스(Yahoo Finance Chart API, FRED CSV, KPX EPSIS/공공 OpenAPI, Google News RSS 최근 N일 Lookback 기본 7일 + 요청 간격/HTTP 429 지수 백오프 재시도, OpenDART API)에서 직접 보충 조회.
   - 내부 파이프라인(`engine/monitor_and_compare.py`)은 `mcp_servers/*.py`의 동기 어댑터 함수를 직접 호출하고, `mcp_servers/*.py`는 외부 에이전트 연동용 FastMCP 엔트리포인트 역할을 겸한다. 오프라인 시연 픽스처는 `mcp_servers/demo_fixtures.py`로 완전 분리한다.
3. **DB 개선 백로그 자동 기록 (`logs/db_gaps.jsonl`)**:
   - DB 미보유/노후화/수치 미추출이 발생할 때마다 원인(`gap_type`), `db_as_of`, `staleness_days`, 외부 보충 성공 여부를 자동 누적 기록하여 추후 DB 수집기 개선 근거로 활용.
4. **침묵 실패 금지 (`NEEDS_CHECK`)**:
   - 미지원 `query_key`나 데이터 조회 실패를 가짜 정상값으로 처리하지 않고 `AlertPayload(alert_state="NEEDS_CHECK")`로 명시 노출.

### 5.1. `NO_SOURCE` 해소 프로세스: 2-Tier 수집 + 관측 캐시 + 승격 모델

카탈로그(`engine/catalog.py`)에 없는 `NO_SOURCE` 지표는 종목마다 일회성 크롤러·전용 테이블을 양산하지 않고, **다목적 정형 MCP(Tier 1) + 특수 케이스용 수집 에이전트(Tier 2) + 사용 빈도 기반 승격** 구조로 대응한다.

```text
[Stage 1A/1B] NO_SOURCE 발생 (specs/{종목명}/final.md)
   │
   ▼
[유저 ↔ 모델 리서치] 원천 소스 탐색·검증 및 수집 방법 정의
   ├─ 다목적 정형 소스 (Tier 1) ──▶ 전용 MCP 서버 / 어댑터 추가 (공공 OpenAPI, Yahoo/원자재 등)
   └─ 종목 특화·비정형 (Tier 2) ──▶ specs/{종목명}/sources.md에 수집 지침 기록 (코드 추가 0)
   │
   ▼
[승격] final.md (manual_lock=true) + rules/{ticker}.json → AUTO_MONITOR 전환
   │
   ▼
[Stage 3 모니터링] 관측 캐시 우선 조회 → 갱신 주기 도래 시 Tier 1 MCP 또는 Tier 2 collector_agent 실행
   │
   ▼
[승격 피드백] Tier 2에서 반복 참조되는 사이트·소스는 logs/collector_runs.jsonl 집계 후 Tier 1 MCP로 코드 승격
```

#### (1) 2-Tier 수집 계층 분리
| 계층 | 담당 | 대상 데이터 성격 | 특징 및 유지보수 원칙 |
|---|---|---|---|
| **Tier 1 (다목적 정형 MCP)** | `market_mcp` (DB + Yahoo + FRED CSV), `dart_mcp`, `news_mcp`, **`public_data_mcp`** (`mcp_servers/public_data_mcp.py`) | 하나의 소스로 여러 종목·지표를 폭넓게 커버하는 정형 API·시세·공공통계 (FRED `PPOILUSDM` CPO, 전력거래소 KPX EPSIS/공공데이터 SMP, 추후 산업부 유통동향·관광통계 등) | 결정론적 코드, 고속·저비용, 스키마 안정 |
| **Tier 2 (수집 에이전트)** | **`collector_agent`** (`engine/collector_agent.py`, `mcp_servers/collector_mcp.py`, `roles/collector_agent.md`, `skills/collect_custom_metric.md`) | 종목 특화 운영 KPI, 비정형 IR PDF, 보도자료, 특수 웹페이지, `research/{종목}/` 최신 증권사 리포트 내 확정치(`actual`) | 종목별 크롤러 코드 0 (Dead Code 방지). `specs/{종목명}/sources.md`(`engine/collection_guides.py`)의 수집 지침을 참조해 추출 |

- **환각 차단 가드레일 (`collector_agent`)**: 수집 에이전트는 반드시 `{found: bool, value, unit, period, as_of, source_ref, evidence_quote}` 정형 스키마로 반환한다. `found=false`이거나 `evidence_quote`가 누락되면 값을 임의로 채우지 않고 `NEEDS_CHECK`로 강등한다.
- **확정치/추정치 구분**: 증권사 리포트 등에서 추출할 때는 `value_type`(`actual` | `guidance` | `estimate` | `proxy`)을 명시해 추정치를 확정 실적으로 오인하지 않도록 분리한다.

#### (2) 저장소 설계: 단일 관측 캐시 (`Observation Store`)
종목별·지표별 단편 데이터를 개별 DB 테이블로 모델링하지 않고, **모니터링 판정에 필요한 관측 결과(Observation)만 단일 범용 포맷**(`data/observations/{ticker}.jsonl` 또는 단일 SQLite `metric_observations`)으로 통합 저장한다.

- **단일 공통 스키마**:
  - `metric_key`, `ticker`, `period`, `as_of`, `value`, `unit`, `value_type`
  - `payload_json` (정량 외 복합/비정형 결과 수용)
  - `source_type` (`mcp_api` | `dart` | `ir_pdf` | `broker_report` | `web` | `manual`), `source_ref`, `evidence_quote`
  - `refresh_cycle` (`daily` | `weekly` | `monthly` | `quarterly`), `next_refresh_at`
- **Cache-First + Refresh Policy**: 데일리 모니터링(`run_daily.py`) 실행 시에는 관측 캐시를 우선 조회하며, `next_refresh_at`이 지났거나 신규 공시·리포트가 유입된 경우에만 `collector_agent`를 깨워 토큰 비용과 지연 시간을 통제한다.
- **수동 보완 통합**: UI(`app.py` Tab 2)에서 사람이 직접 입력한 값도 `source_type="manual"`로 동일 관측 캐시에 저장되어 자동 모니터링 파이프라인에 즉시 합류한다.

#### (3) Tier 2 → Tier 1 승격(Promotion) 및 폐기 정책
- `collector_agent` 실행 시 `(source_domain, metric_key, ticker, success)`를 `logs/collector_runs.jsonl`에 누적한다.
- 특정 도메인·데이터 소스가 복수 종목에서 반복 사용되거나 호출 빈도가 높아지면, 검증된 수집 로직을 **Tier 1 정식 MCP 툴/어댑터로 승격**하고 해당 룰의 `provider`를 전환한다.
- 반대로 관심에서 벗어난 종목의 Tier 2 지표는 룰·지침서만 제거/비활성화하면 되므로 미사용 크롤러 코드가 남지 않는다.

#### (4) 1차 적용 및 검증 완료 (포스코인터내셔널 · 신세계 `NO_SOURCE` 8건 → 0건)
- **Tier 1 (다목적 MCP 확장)**:
  - 포스코인터내셔널: `계통한계가격(SMP)` → `public_data_mcp:kpx_smp_land` (공공데이터 OpenAPI / KPX EPSIS 무인증 폴백), `국제 CPO 팜유 가격` → `market_mcp:cpo_palm_oil_price` (IMF/FRED `PPOILUSDM` 무인증 CSV)
  - *추후 Tier 1 확장 후보*: 산업통상자원부 '주요 유통업체 매출 동향' (`motie_dept_store_sales_yoy`, 유통 섹터 월간 업황 프록시)
- **Tier 2 (`collector_agent` + `specs/{종목명}/sources.md`)**:
  - 포스코인터내셔널: `인니팜 CPO 생산능력` · `PT.ARC 정제공장 가동률` (`collector_agent` 추출 완료), `호주 세넥스 증산·판매량` (`news_mcp` EVENT 연결 + `sources.md` 정량 지침 병행)
  - 신세계: `백화점 외국인 매출 비중` · `백화점 기존점 성장률(SSSG)` · `백화점 외국인 매출액 YoY` (`collector_agent` 추출 완료)

---

## 5.5. Stage 4 설계: 데일리 투자 아이디어 브리핑 리포트 (`engine/daily_briefing.py`)

개별 경보 메시지 중심에서 **관심 종목의 투자 아이디어(`specs/{종목명}/final.md`)에 변동을 줄 만한 업데이트를 매일 한 장의 자급형 HTML(PDF 인쇄 대응) · Markdown · JSON 파일로 자동 생성**한다.

### 범위 및 설계 원칙
- **단일 진실 원천(SSoT)**: `specs/{종목명}/final.md` (컨센서스 룰 + 유저 개인 아이디어 직접 추가/`manual_lock` 통합).
- **집중 대상**: `final.md`의 `AUTO_MONITOR` 가설 및 Stage 1B `RULE_CHANGE`에만 집중한다. (유상증자·매크로 급변·가설 외 돌발 이슈 및 `NO_SOURCE` 가설은 제외하며, `NO_SOURCE`는 추후 사람이 데이터 소스를 추가·연결하는 방향으로 개선하고 리포트 하단 각주에만 참고 표시한다.)
- **출력 범위**: `reports/daily/{YYYY-MM-DD}.{json, html, md}` 파일 생성까지 담당한다. HTML은 외부 CDN 의존 없는 자급형 문서로 `@media print` PDF 인쇄 스타일을 내장한다.

### 배지 체계 & 3계층 구성 (1일 1브리핑)
- **배지 체계**: `TRIGGERED`는 영향 방향(`impact_direction`)에 따라 **🔴 `리스크 이탈`(NEGATIVE)**과 **🔵 `호재 확정`(POSITIVE)**으로 시각·카운트를 분리해 매니저가 악재 경보와 마일스톤 달성을 혼동하지 않도록 한다. 그 외 **🟠 `RULE_CHANGE`**(컨센서스 룰 변경) · **🟡 `WATCH`**(기준선 여유폭 ≤ 5% 근접 / 가설 연관 관찰 뉴스·공시) · **⚪ `NEEDS_CHECK`**(데이터 결측·기한 만료) · **🟢 `OK`**(정상).
- **Layer 0 (오늘의 한 줄 결론)**: 방향성 분리 배지 카운트 요약 + `briefing_agent`가 작성한 2~3문장 Executive Summary.
- **Layer 1 (오늘 주목해야 할 변화 피드)**: `리스크 이탈` → `호재 확정` → `RULE_CHANGE` → `WATCH` → `NEEDS_CHECK` 우선순위 순 정렬 + 배지 필터 버튼.
- **Layer 2 (종목별 투자 아이디어 체크 카드)**:
  - 변동 있는 종목: `briefing_agent`의 종목별 1~2문장 해석 + 룰 변경 + 정량 지표 스냅샷 테이블(기준선·현재값·여유폭·기준일·상태, `AGENT` 판정 근거 포함) + 이벤트 체크 + `NO_SOURCE` 각주.
  - 무변동 종목: 1줄 압축 아코디언(클릭 시 상세 확인).

### 에이전트·스킬 배치 및 환각 차단
- **결정론적 집계(`engine/daily_briefing.py`) & 렌더링(`engine/briefing_renderer.py`)**: 정량 수치·여유폭·배지·원문 링크·HTML/MD 렌더링은 100% Python 코드가 처리하며, 집계 모델과 출력 렌더러를 모듈로 분리해 유지보수성을 높였다.
- **`briefing_agent` (`roles/briefing_agent.md` + `skills/compose_daily_briefing.md`)**: 검증된 집계 JSON만 입력받아 `BriefingNarrative`(Executive Summary + 변동 종목별 1~2문장 해석)만 Structured Output으로 생성한다. 전 종목 무변동인 날에는 LLM 호출 0회로 결정론적 요약을 사용하고, 호출 실패 시에도 결정론적 폴백으로 리포트 파일을 정상 생성한다.

### 갱신 주기(Cadence) 기반 Delta-First 브리핑 설계 *(구현 완료)*

> **문제 배경 (포스코인터내셔널 실전 검증에서 도출)**: 투자 아이디어를 구성하는 가설들은 각기 다른 **갱신 주기(Cadence)**와 **평가 시점(Deadline)**을 가진다. 예컨대 Henry Hub·WTI·환율·SMP는 매일 변동하는 반면, PT.ARC 정제공장 가동률(분기)·인니팜 CPO 생산능력(분기)·FRED CPO 판가(월간)는 수주~수개월 동안 관측치가 고정된다. 또한 2026년 8월 상업가동 초기(`60%`) 설비에 2027년 목표치(`90%`)를 즉시형 하한선(`< 90%`)으로 비교하면, 새 데이터 유입이 전혀 없는 평일에도 매일 `🔴 리스크 이탈`과 `🟡 관찰`이 반복 노출되어 운용역의 브리핑 피로도가 급증한다.

핵심 원칙은 **"지표가 가격이냐 아니냐"가 아니라, "해당 데이터가 데일리로 변동하는가, 아니면 고유의 갱신 주기에 따라 갱신되는가"**를 기준으로 브리핑 노출과 판정 방식을 분리하는 것이다.

#### (1) 데이터 갱신 주기(`cadence`) 3분류
별도 수동 태깅 없이 `engine/catalog.py`(`resolve_cadence`)와 `specs/{종목명}/sources.md`(`refresh_cycle`) 메타데이터로부터 결정론적으로 판별한다.

| Cadence | 정의 | 포스코인터내셔널 예시 | Layer 1(오늘의 변화 피드) 노출 조건 | 미갱신 날의 처리 |
|---|---|---|---|---|
| **`daily`** | 매 거래일/매일 관측치가 변동하는 요소 | Henry Hub 선물, WTI, 환율, KPX SMP | 매일 평가하여 이탈·근접 등 상태 반영 | Layer 2 **일간 추적 지표(Daily)** 테이블에 매일 최신값·전일비(`Δ`) 표시 |
| **`periodic`** | 월간·분기 등 고유 주기로만 갱신되는 요소 | PT.ARC 가동률(분기), CPO 생산능력(분기), FRED CPO 판가(월간), DART 정기공시 | **신규 관측치(`data_as_of` / `observed_value` 변경)가 유입된 당일** 또는 `deadline` 도래 시에만 노출 (정상 진척 시 `🟢 정기 갱신(UPDATED)` 배지) | Layer 1·Layer 0 변화 카운트에서 **제외**. Layer 2 하단 **정기 점검 지표(Periodic, 접힌 아코디언)**에만 최신 확정치·기준일 보관 |
| **`event`** | 비정기 뉴스·수시공시 이벤트 | 북미 셰일 M&A, 광양 터미널, B50 정책, 세넥스 착공 | Lookback 창 내 + **기노출 `seen_event_ids` 외 신규 기사/공시** 발생 시에만 노출 (Stage 3 LLM 호출 전 1차 필터링으로 토큰 절감) | Layer 1에서 **제외** (14일 이월 차단으로 재등장 방지) |

#### (2) 직전 브리핑 대비 Delta 판정 (`reports/daily/{prev}.json` 활용)
별도 상태 DB를 추가하지 않고 `before_date < as_of_date` 조건으로 직전 발행된 `reports/daily/{YYYY-MM-DD}.json`을 읽어 각 가설의 갱신 여부를 결정론적으로 판별한다(당일 재실행 시 자기 자신과 비교하지 않아 멱등성 보장).
- **`is_fresh_update`**: `today.data_as_of != prev.data_as_of` 또는 `today.observed_value != prev.observed_value` 또는 `deadline` 도래 (특히 `periodic` 요소의 Layer 1 진입 게이트).
- **`delta`**: 직전 관측치 대비 변화량(`60.0% → 72.0%, +12.0%p`)을 계산해 브리핑 문구와 표에 병기.
- **`seen_event_ids`**: 기노출 뉴스 `url` / 공시 `rcept_no`를 `{event_id: first_seen_date}` 형태로 14일간 이월 보관해 Stage 3 LLM 검증 전·Stage 4 집계 시 동일 이벤트 반복 노출을 이중 차단.

#### (3) 즉시형 방어선(`FLOOR`) vs 미래 목표·램프업(`TARGET`) 분리
동일한 정량 수치(`NUMERIC`)라도 평가 시점 성격에 따라 두 유형으로 구분해 구조적 오탐을 방지한다(`condition.target_type`, 기본값 `FLOOR`).
- **`FLOOR` (즉시형 방어선/상한선)**: 오늘 당장 기준선을 이탈하면 즉시 실적 훼손인 지표(유가·가스·환율·SMP 등) → 기존처럼 즉시 `🔴 리스크 이탈` 판정.
- **`TARGET` (미래 시점 목표/램프업)**: `deadline`(예: `2027-12-31`)까지 점진적으로 도달해야 하는 지표(신규 공장 가동률 `60% → 90%`, 증설 목표 등) →
  - 목표 달성(`observed >= target`): **`🔵 호재 확정`** (목표 조기/정상 달성)
  - `deadline` 이전 & 미달: `observation_store` 직전 관측치 대비 **하락(램프업 역행)** 시에만 **`🔴 리스크 이탈`**, 그 외 신규 갱신 시에는 **`🟢 정기 갱신 (진척률 X%, 직전 대비 Δ)`**로 보고
  - `deadline` 도달/경과 후 미달 확정 시: **`🔴 리스크 이탈`** (목표 미달 확정)

#### (4) Layer 2 종목 카드 구조 개편
- **일간 추적 지표 (Daily)**: 매일 변동하는 요소를 상단 메인 테이블에 항상 노출 (기준선 · 현재 관측치 · 전일비 · 여유폭 · 기준일 · 상태).
- **정기 점검 지표 (Periodic)**: 갱신 주기가 월간/분기인 요소는 별도 하위 `<details>` 아코디언으로 분리해, **신규 갱신이 있는 날만 자동 펼침(`open`)**하고 평상시에는 접힌 현황판으로 유지한다.

---

## 6. 단계별 성공(완료) 기준 (Acceptance Criteria)

| 단계 | 무엇이 되면 "잘됐다"고 판단하는가 |
|---|---|
| **Stage 1A (`리서치 → Broker Spec MD`)** | `research/{종목}/{증권사}/` 리포트를 Gemini에 넣었을 때 핵심 가설 누락 없이(Recall 목표 ≥ 85%) 증권사별 최신 스냅샷 `specs/{ticker}/brokers/{증권사}.md`가 증분 생성·갱신되며, 미확정 항목은 `NEEDS_THRESHOLD`·`NO_SOURCE`로 정확히 분류됨 |
| **Stage 1B (`Broker Spec MD → Final Spec MD + Rule Diff`)** | 최근 3개월 활성 증권사의 **히스테리시스 컨센서스 게이트(진입 ≥ 35% & 최소 3개사 / 유지 ≥ 25%)**를 통과한 가설만 `specs/{ticker}/final.md`로 승격되고, 수치 임계치는 **중앙값(Median)**으로 결정론적 집계되며, `manual_lock` 항목이 보존됨. 12개월 리서치를 **초기 8개월(1~8월) 베이스라인 구축 → 후속 4개월(9~12월, 4분기 유효 관점) 순차 리플레이** 시, 단순 문구 변경에는 오탐 없이 침묵하고 실제 컨센서스/임계치 변화 시에만 `RULE_ADDED`/`RULE_MODIFIED`/`RULE_REMOVED` 알림이 정확히 발생함 |
| **Stage 2 (`Final Spec MD → JSON`)** | 표준 `specs/{ticker}/final.md`를 파싱했을 때 `rules/{ticker}.json`으로 100% 무손실 변환되고(골든셋 Round-trip 100%), 사람이 마크다운에서 수치/상태/잠금을 수정한 뒤 재컴파일하면 그대로 JSON에 반영됨 |
| **Stage 3 (`JSON → 모니터링`)** | `DETERMINISTIC` 가설은 DB-First → 외부 Fallback으로 오차 없이 판정되고, `AGENT` 가설(예: 4개월 vs 12개월 평균 비교)은 `monitor_agent`가 시계열 MCP를 호출해 중간 계산 수치와 함께 정확한 `AlertPayload`를 생성하며, DB 문제는 `logs/db_gaps.jsonl`에 남음 |

---

## 7. MVP 이후 고도화 백로그 (Post-MVP Backlog)

MVP에서는 핵심 파이프라인 4축(**① 증권사별 추출 → ② 컨센서스 종합·룰 변경 알림 → ③ JSON 무손실 컴파일 → ④ 하이브리드 모니터링 정확도**) 검증에 집중한다. 아래 운영·확장 과제는 MVP 검증 이후 순차 반영한다.

1. **가설·알람 생애주기 고도화**: 가설 `RESOLVED` 이력 관리, 알람 `Ack / Snooze / Resolve` 상태 모델, 애널리스트별 과거 예측 정확도 가중치(중앙값 대안 확장).
2. **배치 스케줄러·알림 채널 연동**: 스케줄러 + Telegram/Slack 어댑터 + 배치 장애 전파 (Cadence 기반 Delta-First 브리핑·`seen_event_ids`·`FLOOR`/`TARGET` 분리는 §5.5 반영 완료).
3. **복합 출처 조건 & DART 공시 본문 수치 추출**: 다중 지표 조합식(예: WTI × 환율), `dart_financial_facts` 및 비정형 공시 본문/주석(잠정실적·자사주 소각 등) 수치 자동 추출.
4. **Track B 시계열 집계 위임 & 운영 가드레일**: LLM 암산 방지를 위한 Python/MCP 집계 함수 위임, 토큰/비용 상한 및 Retry/Rate-limit 정책.
5. **다종목·섹터 리포트 분배 및 식별자 매핑**: 섹터/비교 리포트의 공통 매크로 가설 분배, `ticker` ↔ `corp_code`(OpenDART) ↔ Yahoo 심볼 통합 매핑 테이블.
6. **보안·감사 로그 및 Stage 3 사후 평가**: 외부 LLM 전송 시 민감정보 마스킹, `specs/` 수정 및 판정 모델 버전 감사 로그, Stage 3 정밀도(FP/FN) 및 과거 시계열 백테스트.
