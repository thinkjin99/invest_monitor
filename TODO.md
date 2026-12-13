# HR-AX Monitor 프로젝트 TODO (MVP 핵심 검증 우선: 2-Tier Consensus + 3-Stage Hybrid)

설계 기준 상세는 `DESIGN.md`를 따른다.
**현재 목표(MVP):** 골든셋 정합성 확보 → 증권사별 추출(Stage 1A) → 최근 3개월 활성 증권사 ≥50% 컨센서스 종합 & 룰 변경 알림(Stage 1B) → JSON 무손실 컴파일(Stage 2) → 하이브리드 모니터링 정확도(Stage 3) 핵심 기술을 4종목 실전 리서치(8개월 베이스라인 + 4개월 리플레이)로 검증·개선한다.

---

## Phase 0. 실행 환경 및 기반 정비 (완료)
- [x] `pyproject.toml` 의존성(`pypdf` 포함) 정리 및 `.venv` 동기화(`uv sync --extra dev`)
- [x] `.gitignore` 추가 (`.venv/`, `rules/`, `alerts/`, `logs/`, `.pytest_cache/`, `__pycache__/`)
- [x] 기본 테스트 21개 + Core 1차 검증 테스트 9개 = 총 30개 그린 확인

## Phase 1. 골든셋 정합성 재정비 & 3종 세트화 (선행 필수 — 완료)
- [x] **1-1. 기존 4종목 골든셋 원문 대조 교정**:
  - `047050` 원문 불일치 해소: 가짜 샘플(`tests/fixtures/senex_report_sample.md` ↔ `senex_golden_set.json`)은 단위/시연 픽스처로 분리하고, 실제 `invest_wiki` 노트 기반 골든셋(`047050_posco_intl.json/.md`)을 별도 구성
  - 원문 없는 임의 임계치·수치 오인 교정: 신세계 `197억원`(감가상각→비용 오인) 및 임의 방어선(`< 15%`, `>= 8.0%`), SK하이닉스 임의 `분기 OP >= 80조원`, OCI `웨이퍼 MIP $100/kg` 성격 교정, 원문 미명시 `deadline` 처리 규칙 통일
  - 원칙 준수 재분류: 원문에 수치/조건이 명확한 항목만 `AUTO_MONITOR`, 모호/미공개 항목은 `NEEDS_THRESHOLD`·`NO_SOURCE`로 정확히 분류
- [x] **1-2. 새 설계 검증용 케이스 보강 & 골든셋 3종 세트(원문 · 정답 MD · 정답 JSON) 구축**:
  - 전 항목에 새 스키마 필드(`asset_name`, `monitoring_method`, `execution_mode`) 반영
  - `execution_mode = "AGENT"` 복합 절차 케이스(`posco_myanmar_wti_12m_avg_trend`: WTI 12개월 평균 & 4개월 vs 12개월 비교) 및 실DB/Yahoo로 즉시 검증 가능한 `AUTO_MONITOR` 케이스 포함
  - 종목별 **`정답 Spec MD` (`tests/fixtures/golden_set/{ticker}_*.md`)**와 **`정답 JSON` (`tests/fixtures/golden_set/{ticker}_*.json`)**을 1:1 쌍으로 구축 (총 4종목 17개 가설)

## Phase 2. 3-Stage 스키마 · 표준 Spec MD · 결정론적 컴파일러 (핵심 1: MD 생성 & JSON 변환 — 완료)
- [x] **2-1. 스키마 확장 (`engine/schemas.py`)**:
  - `AssumptionRule`에 `asset_name`, `monitoring_method`, `execution_mode` (`DETERMINISTIC` | `AGENT`) 필드 추가 (기존 테스트 하위 호환 기본값 포함)
  - `enforce_quality_gate()` 보강: `AUTO_MONITOR` 3요소(대상·절차·트리거 기준), `DETERMINISTIC`의 `정형 조건` SSoT 정합성, `AGENT`의 `monitoring_method` 완결성 검증
- [x] **2-2. 표준 Spec Markdown 렌더러 & 결정론적 파서 (`engine/spec_markdown.py`)**:
  - `render_spec_markdown()`: YAML frontmatter(`ticker`, `company`, `source_note`, `updated_at`) + 가설 블록 → 100% 규격화된 `specs/{ticker}.md` 생성
  - `parse_spec_markdown()`: `specs/{ticker}.md` → `AssumptionRuleSet` 결정론적 파싱 (사람 수동 편집 시 공백·백틱 관용 처리 + 구문 오류 시 `hypothesis_id`/라인별 명확한 에러 반환)
  - `정형 조건` 5종 규격(`NUMERIC`, `NUMERIC + sub_metric`, `EVENT`, `AGENT_METHOD`, `NONE`) 전체 무손실 지원
  - 기존 `specs/{ticker}.md` 로드 후 `hypothesis_id` 기준 Upsert 병합 렌더링 지원 (`save_spec_markdown` / `load_spec_markdown` / `upsert_spec_markdown`)
  - 골든셋 3종 세트 Round-trip 검증 (`골든 MD → JSON == 골든 JSON`, `골든 JSON → MD → JSON == 골든 JSON` 100%) 및 수동 마크다운 편집 → 재컴파일 테스트 (`tests/test_spec_markdown.py`)
- [x] **2-3. `extractor_agent` Role/Skill 및 2단계 추출·컴파일 파이프라인 개편**:
  - `roles/extractor_agent.md` & `skills/extract_assumptions.md`: `asset_name`, `맥락(Why)` vs `모니터링 방법(How)` 분리, `execution_mode` 분류 기준, `as_of_date` 기반 `deadline` 규칙, Few-shot 명시
  - `engine/extract_assumptions.py`: `load_dotenv()` 추가, **Gemini 우선**(`GEMINI_API_KEY` → `OPENAI_API_KEY` → 폴백)
  - Stage 1(`extract_to_spec_markdown`: Gemini Structured Output 추출 → 기존 `specs/{ticker}.md` 병합 → `render_spec_markdown()`으로 `specs/{ticker}.md` 저장) + Stage 2(`compile_spec_to_rules`: `parse_spec_markdown()` + `enforce_quality_gate()` → `rules/{ticker}.json` 저장) 분리 및 기존 `extract_assumptions()` 하위 호환 래퍼 유지
- [x] **2-4. 2단계 분리 평가 체계 (`engine/eval_golden_set.py`)**:
  - **Stage 2 단독 채점**(`evaluate_stage2_golden_compile`): `골든 Spec MD → parse_spec_markdown()` vs `골든 JSON` (100% 통과 확인)
  - **Stage 1+2 통합 채점**(`evaluate_all_stage1_and_stage2`): `원문 리포트 → Stage 1(Spec MD) → Stage 2(JSON)` vs `골든 JSON`
  - 샘플 픽스처(`senex_report_sample.md`) 테스트와 실제 `invest_wiki` 4종목 벤치마크 실행 경로 분리

## Phase 3. Gemini 실호출 검증 & `AGENT` 실행 경로 완성 (핵심 2: 모니터링 정확도 — 완료)
- [x] **3-1. 시계열 MCP 도구 추가 (`mcp_servers/db_readonly.py`, `external_fetcher.py`, `market_mcp.py`)**:
  - `query_macro_series(query_key, months=12)` / `query_stock_series(ticker, days=...)` 구현 (DB 우선 + Yahoo Finance 시계열 Fallback + `summary` 사전 집계)
  - "최근 4개월 평균 vs 12개월 평균 비교" 같은 복합 `monitoring_method`를 `monitor_agent`가 직접 조회·판정 가능하게 지원
- [x] **3-2. 2-Track 하이브리드 라우팅 & Gemini 모니터링 에이전트 (`engine/monitor_and_compare.py`)**:
  - `execution_mode == "DETERMINISTIC"` → 결정론적 `evaluate_rule()` 실행
  - `execution_mode == "AGENT"` → `_run_monitor_agent_gemini()` / `_run_monitor_agent_openai()` 실행 (`use_live_db` 전달, `DEADLINE_EXPIRED` 사전 차단, `details`에 관측치·중간 계산값 기록 강제, 호출/파싱 실패 시 `NEEDS_CHECK` 강등)
- [x] **3-3. 4종목 실전 추출·모니터링 벤치마크 (`GEMINI_API_KEY` 실호출)**:
  - `gemini-3.5-flash`로 4종목 Stage 1(`specs/*.md`) → Stage 2(`rules/*.json`) 실호출 채점 및 프롬프트/카탈로그 튜닝 (Recall 41.2% → 70.6%, Source 29.4% → 70.6%, Stage 2 컴파일 100%)
  - `047050` 복합 `AGENT`("12개월 평균 & 4개월 vs 12개월 비교") + `DETERMINISTIC` 실DB/Yahoo Fallback 2-Track E2E 실호출 검증 완료 (23초, 단위 테스트 42/42 통과)

## Phase 4. Stage 3 실데이터 DB 확장 (1차 완료 / 후속 보강)
- [x] `engine/catalog.py` 단일 출처 카탈로그 및 `engine/gap_tracker.py` (`logs/db_gaps.jsonl`) 구축
- [x] `mcp_servers/db_readonly.py` WTI `lag_months` 월평균 집계 수정, `staleness_days`/`is_stale`, `external_articles`·`stock_daily_ohlcv` 연결
- [x] `mcp_servers/external_fetcher.py` (Yahoo Finance / Google News RSS / OpenDART) 및 `NEEDS_CHECK` 결측 알람 구현
- [x] `engine/storage.py` atomic write 및 당일 미세 변동 중복 차단 해시 적용
- [ ] *(후속 보강)* `dart_financial_facts` 테이블 연계로 DART 공시 재무 수치 자동 판정 지원

## Phase 4.5. 2계층(증권사별 → 최종 컨센서스) Spec 구조 · 룰 변경 알림 · 골든셋 v2 재정비
> **추진 배경:** 기존 단일 노트 기반 골든셋(`tests/fixtures/golden_set/*.md`)에 옛날 데이터와 낡은 가정이 혼재하던 문제를 근본적으로 해결하기 위한 개편. 기존 골든셋은 단일 추출·Stage 2 파서 회귀 테스트로 유지하고, 실제 모니터링 기준은 최신 3개월(4분기) 증권사 컨센서스 기반으로 재정립한다.
- [x] **4.5-1. 스키마 · Spec MD · 알림 모델 확장 (`engine/schemas.py`, `engine/spec_markdown.py`, `engine/storage.py`)**:
  - `AssumptionRule`에 컨센서스 메타 필드(`source_brokers`, `consensus_count`, `active_broker_count`, `broker_values`) 및 수동 편집 보호 필드(`manual_lock`) 추가 (기존 테스트 100% 하위 호환)
  - `AlertState`에 `RULE_ADDED` / `RULE_MODIFIED` / `RULE_REMOVED` 추가 및 `compute_alert_hash()` 룰 변경 알림 중복 차단 지원
  - `specs/{ticker}/brokers/{증권사명}.md`, `specs/{ticker}/final.md`, `specs/{ticker}/.state.json` 2계층 저장/로드 및 무손실 Round-trip 파싱 구현 (기존 `specs/{ticker}.md` 하위 호환 유지)
- [x] **4.5-2. Stage 1A: 증권사별 증분 스냅샷 & 낡은 가정 퇴출 (`engine/extract_assumptions.py`, `roles/extractor_agent.md`, `skills/extract_assumptions.md`)**:
  - 신규 리포트가 유입된 증권사만 `.state.json` 기준으로 감지해 증분 추출 (이미지/특수폰트 PDF Gemini 네이티브 멀티모달 폴백 및 중복 `_영문.pdf` 스킵 포함)
  - 동일 증권사 내 시계열 리포트 반영 시 구형 수치/시나리오 대체(Supersede) 및 종료 분기·만료 가설(`deadline < as_of_date`) 퇴출(Prune) 강제
- [x] **4.5-3. Stage 1B: `synthesizer_agent` & 결정론적 컨센서스·중앙값·구조적 Diff (`roles/synthesizer_agent.md`, `skills/synthesize_consensus.md`, `engine/synthesize_rules.py`)**:
  - 보수적·저빈도 변경 원칙을 담은 `synthesizer_agent` Role/Skill 작성 (동의어 의미 클러스터링, 기존 `final.md`의 `hypothesis_id` 최대한 보존)
  - 결정론적 Python 후처리 엔진:
    - 기준일(`as_of_date`) 기준 최근 3개월(90일) 이내 리포트 발간 증권사 필터링
    - 유동 컨센서스 게이트(히스테리시스: 진입 35%+ & 최소 3개사 / 유지 25%+, 조정 가능) 및 `polarity`/`source` 다수결 결정론적 고정
    - 증권사별 수치 임계치 충돌 시 **중앙값(Median)** 결정론적 산출
    - `final.md`의 `manual_lock` 수동 편집 항목 자동 보호·병합
    - 직전 `rules/{ticker}.json` 대비 **구조적 Diff** 계산(단순 문구 변경 무시, `condition`/`polarity`/`severity`/`status`/`execution_mode` 변경 및 추가/삭제 시에만 `RULE_CHANGE` 알림 발송)
- [x] **4.5-4. 시계열 리플레이 검증 (8개월 베이스라인 → 4개월 증분) & 실전 골든셋 v2 확정**:
  - [x] 룰 업데이트 오케스트레이터 `engine/rule_update.py` (`run_rule_update`: Stage 1A 증분 → 1B 재종합·알림 → 2 컴파일, `research_cutoff` 지원) + CLI `python -m engine.rule_update update|replay`
  - [x] 재합성 오탐 가드레일: 입력 지문 스킵(`skipped_unchanged`), ID Drift 자동 복원, 만료 가설 투표 차단, 단위 버킷·`EVENT/NUMERIC`·`severity` 히스테리시스, 토큰 기반 키워드 Diff 안정화, `RULE_REMOVED` 제외 사유 분류, `RULE_MODIFIED` 가독형 요약
  - [x] 격리 디렉터리(`.replay/{ticker}/`) 리플레이 하네스 + `replay_report.md/json` + no-op 강제 재합성 오탐 측정(`--verify-noop`), 오프라인 시나리오 테스트(`tests/test_rule_update.py`)
  - [x] 4종목(`포스코인터내셔널 047050`, `신세계 004170`, `OCI홀딩스 010060`, `SK하이닉스 000660`) 12개월 실전 PDF 리플레이 검증 완료
  - [x] 4종목 실전 골든셋 v2 확정 (`tests/fixtures/golden_set_v2/*.{md,json}`) 및 자동 무손실·Quality Gate 회귀 테스트 (`tests/test_golden_set_v2.py`)
  - `research/` 12개월 실전 PDF를 **1~8월(8개월 베이스라인)**과 **9~12월(4개월 증분/4분기 유효 관점)**으로 분리해 순차 투입하는 리플레이 하네스 구축
  - 상반기 낡은 가정의 `RULE_REMOVED` 정상 퇴출, 4분기 핵심 내러티브 변화의 `RULE_ADDED`/`RULE_MODIFIED` 포착, 단순 재합성 오탐 0건 검증
  - 12월 기준(`as_of_date=2026-12-11`) 4종목 최종 `final.md`를 검토·교정해 **최신 컨센서스 기반 실전 골든셋 v2**로 확정

## Phase 5. MVP 데모 UX & 일괄 실행 CLI (Spec MD 동기화 포함 — 완료)
- [x] **5-1. 2계층 Spec MD 중심 Streamlit UI 개편 (`app.py`, `engine/spec_sync.py`)**:
  - Tab 1: 리서치 유입 → 증권사별 `brokers/{증권사}.md` 갱신 → `final.md` 컨센서스 종합 & **룰 변경 Diff 미리보기** → 인라인 마크다운 에디터(수동 보완·`manual_lock`) → `rules/{ticker}.json` 컴파일
  - Tab 2: 등록 종목 셀렉터, 최종 룰 실시간 상태판(`OK` / `TRIGGERED` / `NEEDS_CHECK` / `DEADLINE_EXPIRED`), 증권사별 근거·동의율 표시, `NEEDS_THRESHOLD`·`NO_SOURCE` 보완 폼 (**보완 시 `final.md`(`manual_lock=true`)와 `rules/{ticker}.json` 양쪽 동기화**)
  - Tab 3: 통합 알림 이력 뷰어(`RULE_CHANGE` / `DATA_TRIGGER` 필터), `logs/db_gaps.jsonl` DB 개선 백로그 뷰어, `logs/runs.jsonl` 일괄 실행 이력
- [x] **5-2. 일괄 실행 CLI & 경로 정리 (`engine/run_daily.py`, `.gitignore`)**:
  - 전체 종목 일괄 스캔 CLI (`python -m engine.run_daily`) — 신규 리서치 증분 반영(Stage 1A→1B→2) + 데일리 실데이터 모니터링(Stage 3) + 종목별 장애 격리 + 실행 요약 로그(`logs/runs.jsonl`)
  - `.gitignore`에 로컬 실행 산출물 `specs/` (및 `rules/`, `alerts/`, `logs/`, `.replay/`) 처리 기준 확인 완료
- [x] **5-3. 뉴스·공시 모니터링 정밀도 개선 & `monitor_agent` 대상별 스킬 분리**:
  - `roles/monitor_agent.md` 아래 대상별 전용 스킬 3종 분리: 복합 시계열(`skills/monitor_and_compare.md`), 뉴스 시그널 검증(`skills/verify_news_signals.md`), DART 공시 검증(`skills/verify_dart_disclosures.md`)
  - Google News RSS 종목명 앵커 검색 + 일반 단어 불용어 차단(`mcp_servers/external_fetcher.py`, `news_mcp.py`) 및 DART 최근 15건 공시 `EVENT` 모드 조회(`db_readonly.py`, `dart_mcp.py`)
  - `engine/monitor_and_compare.py`에서 `NUMERIC`은 결정론적 코드 유지, `EVENT`(뉴스·공시)는 `monitor_agent` + 대상별 스킬 기반 Gemini Structured Output 2차 검증 적용 (`applied_skill` 기록, 4종목 실데이터 E2E 검증 및 `pytest` 86/86 통과)
- [x] **5-4. 역할별 모델·API 키 분리 & 실운영 8+4개월 시계열 반영 (`engine/llm_retry.py`, `engine/synthesize_rules.py`, `engine/extract_assumptions.py`, `engine/monitor_and_compare.py`)**:
  - Stage 1A/3 (`GEMINI_MODEL=gemini-3.5-flash`, `FLASH_KEY`)와 Stage 1B (`GEMINI_SYNTHESIZER_MODEL=gemini-4-neon`, `NEON_KEY`) 모델·키 분리 적용
  - `포스코인터내셔널(047050)` 10개 룰, `신세계(004170)` 6개 룰 실제 운영 폴더(`specs/`, `rules/`, `history/CHANGELOG.md`) 8+4개월 시계열 반영 및 정밀도 검증 완료

## Phase 6. 데일리 브리핑 리포트 전환 & Post-MVP 고도화 백로그 (다음 단계)
- [x] **6-0. Stage 4: 데일리 투자 아이디어 브리핑 리포트 구체화 및 구현 (최우선 방향성)**:
  - 최종 산출물 스펙 확정: `final.md` 단일 기준, `AUTO_MONITOR` + `RULE_CHANGE` 집중(`NO_SOURCE`·가설 외 돌발 이슈 제외), 자급형 HTML(`@media print` PDF 인쇄 대응) + JSON + MD 파일 생성
  - Stage 3 반환 구조 확장: `RuleEvaluationRecord`에 `buffer_pct`·`signal_level`(`OK`/`WATCH`/`TRIGGERED`/`NEEDS_CHECK`)·`impact_direction`·`matched_items` 추가 및 뉴스/공시 검증 스킬 3단계 확장
  - `roles/briefing_agent.md` + `skills/compose_daily_briefing.md` + `engine/daily_briefing.py` 구현 및 `run_daily.py` 말단 연동(`reports/daily/{YYYY-MM-DD}.{json,html,md}` 자동 생성)
- [ ] **6-1. 가설·알람 생애주기 고도화**: 가설 `RESOLVED` 이력 관리, 알람 `Ack / Snooze / Resolve`, 애널리스트 정확도 기반 가중치 확장(중앙값 대안)
- [x] **6-2a. 갱신 주기(Cadence) 기반 Delta-First 브리핑 & `FLOOR`/`TARGET` 분리 (`DESIGN.md §5.5`)**: `daily`/`periodic`/`event` 자동 분류, 직전 브리핑 JSON 대비 신규 갱신(`is_fresh_update`·`UPDATED` 배지)·14일 `seen_event_ids` Stage 3 사전 필터링, `FLOOR` vs `TARGET` 판정 분리, Layer 2 일간/정기 테이블 분리, Google News RSS 요청 간격·429 백오프 반영
- [ ] **6-2b. 배치 스케줄러 & 채널 자동화**: 스케줄러 + Telegram/Slack 어댑터 + 배치 장애 알림
- [ ] **6-3. 복합 출처 & 비정형 공시 본문 추출**: 다중 지표 조합식, DART 비정형 공시 본문/주석(잠정실적·자사주 소각 등) 수치 추출
- [ ] **6-4. Track B 집계 위임 & 운영 가드레일**: LLM 암산 방지용 집계 함수 위임, 토큰/비용 상한 및 Retry/Rate-limit
- [ ] **6-5. 다종목·섹터 리포트 & 식별자 매핑**: 섹터/비교 리포트 공통 매크로 가설 분배, `ticker` ↔ `corp_code`(OpenDART) ↔ Yahoo 심볼 통합 매핑 테이블
- [ ] **6-6. 보안·감사 로그 & Stage 3 사후 평가**: 외부 LLM 전송 민감정보 마스킹, `specs/` 수정·판정 모델 감사 로그, Stage 3 정밀도(FP/FN) 및 과거 시계열 백테스트
