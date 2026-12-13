from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.catalog import CadenceType, is_registered_source

AssumptionType = Literal["asset", "fundamental", "disclosure", "news"]
ExecutionMode = Literal["DETERMINISTIC", "AGENT"]
Polarity = Literal["GOOD", "BAD"]
Severity = Literal["HIGH", "MEDIUM", "LOW"]
RuleStatus = Literal["AUTO_MONITOR", "NEEDS_THRESHOLD", "NO_SOURCE"]
TargetType = Literal["FLOOR", "TARGET"]
AlertState = Literal[
    "TRIGGERED",
    "WARNING",
    "DEADLINE_EXPIRED",
    "NEEDS_CHECK",
    "RULE_ADDED",
    "RULE_MODIFIED",
    "RULE_REMOVED",
]
RuleEvalStatus = Literal["OK", "TRIGGERED", "DEADLINE_EXPIRED", "NEEDS_CHECK", "SKIPPED"]
SignalLevel = Literal["OK", "WATCH", "TRIGGERED", "NEEDS_CHECK", "DEADLINE_EXPIRED", "SKIPPED"]
ImpactDirection = Literal["POSITIVE", "NEGATIVE", "NEUTRAL"]

VALID_NUMERIC_OPERATORS = frozenset({"<", "<=", ">", ">=", "=="})
VALID_TARGET_TYPES = frozenset({"FLOOR", "TARGET"})


class AssumptionRule(BaseModel):
    """리서치 리포트에서 추출된 개별 핵심 투자 가정 스키마 (Ver1 MVP)."""

    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str = Field(
        ...,
        min_length=1,
        description="고유 식별자 문자열 (예: senex_unit_cost_downside)",
    )
    ticker: str = Field(
        ...,
        min_length=1,
        description="모니터링 대상 종목 코드 (예: 047050)",
    )
    segment: str = Field(
        ...,
        min_length=1,
        description="세부 사업 부문 (예: 세넥스(호주 가스))",
    )
    type: AssumptionType = Field(
        ...,
        description="지표 성격 분류 (asset | fundamental | disclosure | news)",
    )
    name: str = Field(
        ...,
        min_length=1,
        description="모니터링 가설 명칭",
    )
    asset_name: str = Field(
        default="",
        description="추적 대상이 되는 구체적 자산·지표·이벤트 명칭",
    )
    monitoring_context: str = Field(
        ...,
        min_length=1,
        description="왜 추적하는지와 가정 훼손 시 실적/밸류에이션 영향 (Why & Impact)",
    )
    monitoring_method: str = Field(
        default="",
        description="조회 대상/기간, 계산·비교 절차, 트리거 기준을 서술하는 실행 지침 (How & Trigger)",
    )
    execution_mode: ExecutionMode = Field(
        default="DETERMINISTIC",
        description="실행 방식 (DETERMINISTIC: 단순 수치/키워드 | AGENT: 복합 계산 절차)",
    )
    polarity: Polarity = Field(
        ...,
        description="가설 성립 시 포트폴리오 영향 (GOOD | BAD)",
    )
    severity: Severity = Field(
        ...,
        description="위험도/중요도 (HIGH | MEDIUM | LOW)",
    )
    condition: dict[str, Any] = Field(
        default_factory=dict,
        description="유연한 평가 규칙 객체 (eval_mode, operator, target_value, unit, lag_months, sub_metric, keywords 등)",
    )
    source: dict[str, Any] = Field(
        default_factory=dict,
        description="유연한 데이터 출처 객체 (provider, query_key 등)",
    )
    deadline: str = Field(
        ...,
        description="유효 기한 (YYYY-MM-DD 형식)",
    )
    status: RuleStatus = Field(
        ...,
        description="관리 상태 (AUTO_MONITOR | NEEDS_THRESHOLD | NO_SOURCE)",
    )
    evidence_quote: str = Field(
        ...,
        min_length=1,
        description="리서치 원문 내 추출 근거 문장 및 위치 표기",
    )
    source_broker: str = Field(
        default="",
        description="근거 리포트 증권사 또는 발행처 (예: 삼성증권, KB증권, 자체리포트)",
    )
    source_date: str = Field(
        default="",
        description="근거 리포트 발간일 (YYYY-MM-DD)",
    )
    source_brokers: list[str] = Field(
        default_factory=list,
        description="최종 컨센서스 룰에서 동의한 활성 증권사·발간일 목록",
    )
    consensus_count: int | None = Field(
        default=None,
        description="최종 룰에 동의한 최근 3개월 활성 증권사 수",
    )
    active_broker_count: int | None = Field(
        default=None,
        description="최근 3개월 이내 리포트를 발간한 활성 증권사 총 수",
    )
    broker_values: list[float] = Field(
        default_factory=list,
        description="수치 임계치 중앙값(Median) 산출에 사용된 증권사별 원 수치 목록",
    )
    manual_lock: bool = Field(
        default=False,
        description="사람이 final.md에서 수동 고정·보완한 가설 보호 플래그",
    )

    @field_validator("deadline")
    @classmethod
    def validate_deadline_format(cls, value: str) -> str:
        date.fromisoformat(value)
        return value


def enforce_quality_gate(
    rule: AssumptionRule,
    *,
    require_registered_source: bool = False,
) -> tuple[AssumptionRule, str | None]:
    """추출된 AssumptionRule이 AUTO_MONITOR 자격 요건을 충족하는지 결정론적으로 검증·보정한다."""
    if rule.status != "AUTO_MONITOR":
        return rule, None

    provider = str(rule.source.get("provider", "")).strip()
    query_key = str(rule.source.get("query_key", "")).strip()

    if not provider or provider == "none" or not query_key:
        updated = rule.model_copy(
            update={
                "status": "NO_SOURCE",
                "monitoring_context": f"{rule.monitoring_context} [자동검증: source(provider/query_key) 누락으로 NO_SOURCE 전환]",
            }
        )
        return updated, "missing_source_mapping"

    if require_registered_source and not is_registered_source(provider, query_key):
        updated = rule.model_copy(
            update={
                "status": "NO_SOURCE",
                "monitoring_context": f"{rule.monitoring_context} [자동검증: 미지원 출처({provider}:{query_key})로 NO_SOURCE 전환]",
            }
        )
        return updated, "unregistered_source"

    if rule.execution_mode == "AGENT":
        if not rule.monitoring_method.strip():
            updated = rule.model_copy(
                update={
                    "status": "NEEDS_THRESHOLD",
                    "monitoring_context": f"{rule.monitoring_context} [자동검증: AGENT monitoring_method 누락으로 NEEDS_THRESHOLD 전환]",
                }
            )
            return updated, "missing_agent_monitoring_method"
        return rule, None

    eval_mode = rule.condition.get("eval_mode", "NUMERIC")
    if eval_mode == "NUMERIC":
        op = rule.condition.get("operator")
        target = rule.condition.get("target_value")
        is_num = isinstance(target, (int, float)) and not isinstance(target, bool)
        if op not in VALID_NUMERIC_OPERATORS or not is_num:
            updated = rule.model_copy(
                update={
                    "status": "NEEDS_THRESHOLD",
                    "monitoring_context": f"{rule.monitoring_context} [자동검증: operator/target_value 누락으로 NEEDS_THRESHOLD 전환]",
                }
            )
            return updated, "incomplete_numeric_condition"
        raw_target_type = rule.condition.get("target_type")
        if raw_target_type is not None and str(raw_target_type).upper() not in VALID_TARGET_TYPES:
            updated = rule.model_copy(
                update={
                    "status": "NEEDS_THRESHOLD",
                    "monitoring_context": f"{rule.monitoring_context} [자동검증: 미지원 target_type({raw_target_type})으로 NEEDS_THRESHOLD 전환]",
                }
            )
            return updated, "invalid_target_type"
    elif eval_mode == "EVENT":
        keywords = rule.condition.get("keywords")
        if not isinstance(keywords, list) or not any(str(k).strip() for k in keywords):
            updated = rule.model_copy(
                update={
                    "status": "NEEDS_THRESHOLD",
                    "monitoring_context": f"{rule.monitoring_context} [자동검증: EVENT keywords 누락으로 NEEDS_THRESHOLD 전환]",
                }
            )
            return updated, "incomplete_event_keywords"

    if eval_mode == "NUMERIC" and rule.monitoring_method.strip():
        op = rule.condition.get("operator")
        method = rule.monitoring_method
        has_below = any(tok in method for tok in ("미만", "하회", "미달", "이하"))
        has_above = any(tok in method for tok in ("이상", "초과", "상회"))
        if has_below and not has_above and op in {">", ">="}:
            updated = rule.model_copy(
                update={
                    "status": "NEEDS_THRESHOLD",
                    "monitoring_context": f"{rule.monitoring_context} [자동검증: monitoring_method(하회/미만)와 operator({op}) 방향 모순으로 NEEDS_THRESHOLD 전환]",
                }
            )
            return updated, "operator_method_direction_mismatch"
        if has_above and not has_below and op in {"<", "<="}:
            updated = rule.model_copy(
                update={
                    "status": "NEEDS_THRESHOLD",
                    "monitoring_context": f"{rule.monitoring_context} [자동검증: monitoring_method(이상/초과)와 operator({op}) 방향 모순으로 NEEDS_THRESHOLD 전환]",
                }
            )
            return updated, "operator_method_direction_mismatch"

    return rule, None


class AssumptionRuleSet(BaseModel):
    """LLM Structured Output용 가설 리스트 래퍼 모델."""

    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(..., min_length=1, description="대상 종목 코드")
    assumptions: list[AssumptionRule] = Field(
        default_factory=list,
        description="추출된 핵심 투자 가정 목록",
    )


class AlertPayload(BaseModel):
    """데일리 모니터링 트리거 감지 시 생성되는 정형 알람 객체."""

    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str = Field(..., min_length=1, description="대상 가설 고유 식별자")
    ticker: str = Field(..., min_length=1, description="종목 코드")
    hypothesis_name: str = Field(..., min_length=1, description="대상 가설 명칭")
    polarity: Polarity = Field(..., description="포트폴리오 영향 (GOOD | BAD)")
    severity: Severity = Field(..., description="위험도 (HIGH | MEDIUM | LOW)")
    alert_state: AlertState = Field(
        ...,
        description="알람 상태 (TRIGGERED | WARNING | DEADLINE_EXPIRED | NEEDS_CHECK)",
    )
    summary: str = Field(..., min_length=1, description="알람 발생 사유 요약 문장")
    checked_source: str = Field(
        ...,
        min_length=1,
        description="확인에 사용된 출처 및 MCP 명칭",
    )
    checked_at: str = Field(
        ...,
        description="확인 일시 (ISO-8601 문자열)",
    )
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="상세 맥락 데이터 (관측치 vs 기준치, 뉴스 URL, 공시 제목, 보조지표 등)",
    )

    @field_validator("checked_at")
    @classmethod
    def validate_checked_at_iso(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value


class RuleEvaluationRecord(BaseModel):
    """단일 가설 평가 결과 레코드 (정상 OK / 관찰 WATCH / 이탈 TRIGGERED / 스킵 / 결측 포함)."""

    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str
    ticker: str
    hypothesis_name: str
    rule_status: RuleStatus
    eval_status: RuleEvalStatus
    data_origin: str = "none"
    observed_value: float | str | None = None
    target_value: float | str | None = None
    unit: str = ""
    data_as_of: str | None = None
    staleness_days: int | None = None
    reason: str = ""
    segment: str = ""
    polarity: Polarity | None = None
    severity: Severity | None = None
    execution_mode: ExecutionMode = "DETERMINISTIC"
    eval_mode: str = ""
    provider: str = ""
    query_key: str = ""
    operator: str = ""
    buffer_pct: float | None = None
    signal_level: SignalLevel = "OK"
    impact_direction: ImpactDirection | None = None
    matched_items: list[dict[str, Any]] = Field(default_factory=list)
    monitoring_context: str = ""
    summary: str = ""
    cadence: CadenceType = "daily"
    refresh_cycle: str = ""
    next_refresh_at: str | None = None
    deadline: str = ""
    target_type: TargetType = "FLOOR"
    progress_pct: float | None = None
    is_fresh_update: bool = True
    prev_observed_value: float | str | None = None
    delta_value: float | None = None
    delta_text: str = ""
