from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from pydantic import BaseModel, Field

from engine.catalog import format_catalog_for_prompt
from engine.extract_assumptions import compile_spec_to_rules
from engine.llm_retry import gemini_retry_delay, get_gemini_api_key
from engine.prompts import compose_agent_prompt
from engine.schemas import (
    AlertPayload,
    AssumptionRule,
    AssumptionRuleSet,
    enforce_quality_gate,
)
from engine.spec_markdown import (
    DEFAULT_SPECS_DIR,
    ParsedSpecDocument,
    append_spec_changelog,
    final_spec_file_path,
    list_broker_specs,
    load_final_spec_markdown,
    load_spec_state,
    save_final_spec_markdown,
    save_final_spec_snapshot,
    save_spec_state,
)
from engine.storage import (
    DEFAULT_ALERTS_HISTORY_PATH,
    DEFAULT_RULES_DIR,
    SendAlertResult,
    load_rules,
    send_alert,
)

logger = logging.getLogger("hr_ax_monitor.synthesize")

DEFAULT_SYNTHESIZER_ROLE_PATH = Path("roles/synthesizer_agent.md")
DEFAULT_SYNTHESIZER_SKILL_PATH = Path("skills/synthesize_consensus.md")


class ConsensusSource(BaseModel):
    provider: str = Field(default="none", description="market_mcp | dart_mcp | news_mcp | none")
    query_key: str = Field(default="none", description="카탈로그 query_key 또는 none")


class ConsensusCluster(BaseModel):
    """synthesizer_agent가 의미 단위로 묶은 증권사별 가설 클러스터."""

    canonical_hypothesis_id: str = Field(..., min_length=1)
    member_refs: list[str] = Field(
        default_factory=list,
        description="실제 입력에 존재하는 '증권사명::hypothesis_id' 참조 키 목록",
    )
    name: str = Field(..., min_length=1)
    segment: str = Field(..., min_length=1)
    type: str = Field(default="fundamental", description="asset | fundamental | disclosure | news")
    asset_name: str = Field(default="")
    monitoring_context: str = Field(..., min_length=1)
    monitoring_method: str = Field(default="")
    execution_mode: str = Field(default="DETERMINISTIC", description="DETERMINISTIC | AGENT")
    polarity: str = Field(default="BAD", description="GOOD | BAD")
    severity: str = Field(default="MEDIUM", description="HIGH | MEDIUM | LOW")
    source: ConsensusSource = Field(default_factory=ConsensusSource)
    merged_keywords: list[str] = Field(default_factory=list)
    representative_quote: str = Field(default="")
    rationale: str = Field(default="")


class ConsensusClusterSet(BaseModel):
    """synthesizer_agent Structured Output 래퍼."""

    ticker: str
    clusters: list[ConsensusCluster] = Field(default_factory=list)


ClustererFn = Callable[[str, dict[str, ParsedSpecDocument], list[AssumptionRule], str], ConsensusClusterSet]


@dataclass(frozen=True)
class ClusterDiagnostic:
    canonical_hypothesis_id: str
    name: str
    agreeing_brokers: list[str]
    consensus_count: int
    active_broker_count: int
    consensus_ratio: float
    promoted: bool
    broker_values: list[float] = field(default_factory=list)
    median_value: float | None = None
    unit: str = ""
    rejection_reason: str = ""
    reconciled_from: str = ""  # LLM이 새 ID를 붙였지만 기존 룰과 동일 축으로 판정되어 기존 ID로 복원된 경우 원래 LLM ID


@dataclass(frozen=True)
class RuleDiffItem:
    change_type: str  # RULE_ADDED | RULE_MODIFIED | RULE_REMOVED
    hypothesis_id: str
    ticker: str
    rule: AssumptionRule
    previous_rule: AssumptionRule | None = None
    changed_fields: list[str] = field(default_factory=list)
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SynthesizeResult:
    ticker: str
    as_of_date: str
    final_spec_path: Path
    rules_path: Path | None
    mode: str
    active_brokers: list[str]
    inactive_brokers: list[str]
    final_rules: list[AssumptionRule]
    cluster_diagnostics: list[ClusterDiagnostic]
    diff_items: list[RuleDiffItem]
    alerts: list[AlertPayload]
    sent_alerts: list[SendAlertResult]
    quality_gate_adjustments: list[dict[str, str]] = field(default_factory=list)
    input_fingerprint: str = ""
    removal_reasons: dict[str, str] = field(default_factory=dict)

    @property
    def skipped(self) -> bool:
        return self.mode == "skipped_unchanged"


def _broker_latest_date(doc: ParsedSpecDocument) -> str:
    if doc.metadata.latest_report_date:
        return doc.metadata.latest_report_date.strip()
    dates = [r.source_date.strip() for r in doc.rule_set.assumptions if r.source_date.strip()]
    return max(dates, default="")


def filter_active_broker_specs(
    broker_specs: dict[str, ParsedSpecDocument],
    *,
    as_of_date: str,
    active_window_days: int = 90,
    exclude_brokers: tuple[str, ...] = ("자체리포트",),
) -> tuple[dict[str, ParsedSpecDocument], list[str]]:
    """기준일 기준 최근 active_window_days(기본 90일) 이내 리포트를 발간한 활성 증권사만 필터링한다."""
    ref = date.fromisoformat(as_of_date)
    excluded = set(exclude_brokers)
    active: dict[str, ParsedSpecDocument] = {}
    inactive: list[str] = []

    for broker, doc in sorted(broker_specs.items()):
        if broker in excluded:
            continue
        latest_str = _broker_latest_date(doc)
        if not latest_str:
            inactive.append(broker)
            continue
        try:
            latest = date.fromisoformat(latest_str[:10])
        except ValueError:
            inactive.append(broker)
            continue
        age_days = (ref - latest).days
        if 0 <= age_days <= active_window_days:
            active[broker] = doc
        else:
            inactive.append(broker)

    return active, inactive


def drop_expired_broker_rules(
    active_specs: dict[str, ParsedSpecDocument],
    *,
    as_of_date: str,
) -> dict[str, ParsedSpecDocument]:
    """기준일 시점에 이미 만료된(deadline < as_of_date) 증권사별 가설을 투표 대상에서 제외한다.

    증권사가 신규 리포트를 내지 않아 Stage 1A 재추출(Prune)이 일어나지 않은 경우에도,
    시간 경과만으로 만료된 가정이 컨센서스에 표를 행사하지 않도록 보장한다.
    """
    result: dict[str, ParsedSpecDocument] = {}
    for broker, doc in active_specs.items():
        alive = [r for r in doc.rule_set.assumptions if not r.deadline or r.deadline >= as_of_date]
        if len(alive) == len(doc.rule_set.assumptions):
            result[broker] = doc
        else:
            result[broker] = replace(
                doc,
                rule_set=doc.rule_set.model_copy(update={"assumptions": alive}),
            )
    return result


def compute_synthesis_fingerprint(
    active_specs: dict[str, ParsedSpecDocument],
    *,
    params: dict[str, Any] | None = None,
) -> str:
    """Stage 1B 입력(활성 증권사 집합 + 증권사별 유효 가설 + 게이트 파라미터)의 결정론적 지문.

    입력이 직전 종합 시점과 동일하면 LLM 재클러스터링을 생략해 '단순 재합성 오탐'을 원천 차단한다.
    """
    payload: dict[str, Any] = {"params": params or {}, "brokers": {}}
    for broker in sorted(active_specs.keys()):
        doc = active_specs[broker]
        payload["brokers"][broker] = {
            "latest_report_date": _broker_latest_date(doc),
            "rules": sorted(
                (r.model_dump(mode="json") for r in doc.rule_set.assumptions),
                key=lambda d: d.get("hypothesis_id", ""),
            ),
        }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_synthesizer_system_prompt(
    role_path: Path,
    skill_path: Path,
    existing_final_rules: list[AssumptionRule],
    *,
    as_of_date: str,
) -> str:
    base_prompt = compose_agent_prompt(role_path, skill_path)
    catalog_section = format_catalog_for_prompt()

    existing_block = ""
    if existing_final_rules:
        lines = [
            f"- {r.hypothesis_id} (locked={r.manual_lock} | {r.status} | {r.execution_mode}): {r.name} | asset={r.asset_name} | condition={r.condition}"
            for r in existing_final_rules
        ]
        existing_block = (
            "\n\n=== EXISTING FINAL RULES (동일 의미 클러스터는 반드시 기존 hypothesis_id 유지, 문구 불필요 재작성 금지) ===\n"
            + "\n".join(lines)
        )

    return (
        f"{base_prompt}\n\n"
        f"=== REFERENCE DATE (as_of_date) ===\n"
        f"기준일: {as_of_date}\n\n"
        f"=== DATA SOURCE CATALOG ===\n"
        f"{catalog_section}{existing_block}"
    )


def _format_active_broker_rules_for_prompt(
    ticker: str,
    active_specs: dict[str, ParsedSpecDocument],
) -> str:
    lines: list[str] = [
        f"대상 종목코드: {ticker}",
        f"최근 3개월 활성 증권사 수: {len(active_specs)}개사",
        "",
        "아래 증권사별 가설 목록을 의미 단위로 클러스터링하고, 각 클러스터의 member_refs에 실제 존재하는 '증권사명::hypothesis_id' 키를 빠짐없이 매핑하라.",
        "(2개 이상 증권사가 언급한 공통 축은 모두 출력하며, 50% 게이트와 수치 중앙값 계산은 후속 코드가 수행한다.)",
        "",
    ]
    for broker, doc in sorted(active_specs.items()):
        latest = _broker_latest_date(doc)
        lines.append(f"## 증권사: {broker} (최신 발간일: {latest})")
        for r in doc.rule_set.assumptions:
            ref_key = f"{broker}::{r.hypothesis_id}"
            lines.append(
                f"- ref=`{ref_key}` | status={r.status} | type={r.type} | segment={r.segment} "
                f"| polarity={r.polarity} | severity={r.severity} | mode={r.execution_mode} "
                f"| source={r.source.get('provider','none')}:{r.source.get('query_key','none')} "
                f"| condition={r.condition} | deadline={r.deadline} | date={r.source_date}"
            )
            lines.append(f"  name: {r.name} | asset: {r.asset_name}")
            lines.append(f"  context: {r.monitoring_context}")
            lines.append(f"  method: {r.monitoring_method}")
        lines.append("")
    return "\n".join(lines)


def _cluster_with_gemini(
    ticker: str,
    active_specs: dict[str, ParsedSpecDocument],
    existing_final_rules: list[AssumptionRule],
    system_prompt: str,
) -> ConsensusClusterSet:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=get_gemini_api_key("neon"))
    user_prompt = _format_active_broker_rules_for_prompt(ticker, active_specs)
    model = (
        os.getenv("GEMINI_SYNTHESIZER_MODEL")
        or os.getenv("GEMINI_MODEL")
        or "gemini-3.5-flash"
    ).strip()
    logger.info("Stage 1B synthesizer model: %s", model)

    max_retries = 5
    response = None
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=model,
                contents=[user_prompt],
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    response_schema=ConsensusClusterSet,
                    temperature=0.0,
                ),
            )
            break
        except Exception as exc:
            sleep_sec = gemini_retry_delay(exc, attempt)
            if sleep_sec is not None and attempt < max_retries - 1:
                logger.warning(
                    "Synthesizer Gemini transient error (attempt %d/%d), retrying in %.0fs: %s",
                    attempt + 1,
                    max_retries,
                    sleep_sec,
                    str(exc)[:120],
                )
                time.sleep(sleep_sec)
                continue
            raise

    if response is None or not response.text:
        raise RuntimeError("Gemini synthesizer returned empty text")

    return ConsensusClusterSet.model_validate_json(response.text)


def _deterministic_fallback_cluster(
    ticker: str,
    active_specs: dict[str, ParsedSpecDocument],
    existing_final_rules: list[AssumptionRule],
    system_prompt: str = "",
) -> ConsensusClusterSet:
    """오프라인/단위 테스트용 결정론적 클러스터러 (동일 hypothesis_id 기준 그룹핑)."""
    grouped: dict[str, list[tuple[str, AssumptionRule]]] = {}
    for broker, doc in sorted(active_specs.items()):
        for r in doc.rule_set.assumptions:
            grouped.setdefault(r.hypothesis_id, []).append((broker, r))

    clusters: list[ConsensusCluster] = []
    for hid, members in sorted(grouped.items()):
        rep = members[0][1]
        kws: list[str] = []
        for _, m in members:
            for k in m.condition.get("keywords", []) or []:
                ks = str(k).strip()
                if ks and ks not in kws:
                    kws.append(ks)
        clusters.append(
            ConsensusCluster(
                canonical_hypothesis_id=hid,
                member_refs=[f"{b}::{m.hypothesis_id}" for b, m in members],
                name=rep.name,
                segment=rep.segment,
                type=rep.type,
                asset_name=rep.asset_name or rep.name,
                monitoring_context=rep.monitoring_context,
                monitoring_method=rep.monitoring_method,
                execution_mode=rep.execution_mode,
                polarity=rep.polarity,
                severity=rep.severity,
                source=ConsensusSource(
                    provider=str(rep.source.get("provider", "none")),
                    query_key=str(rep.source.get("query_key", "none")),
                ),
                merged_keywords=kws[:8],
                representative_quote=rep.evidence_quote,
                rationale="deterministic_hypothesis_id_match",
            )
        )
    return ConsensusClusterSet(ticker=ticker, clusters=clusters)


def _canonicalize_operator(op: str) -> str:
    if op in {"<", "<="}:
        return "<"
    if op in {">", ">="}:
        return ">"
    return op


def _normalize_unit(unit: str) -> str:
    return re.sub(r"\s+", "", unit.strip()).lower()


def _select_median_deadline(deadlines: list[str], as_of_date: str) -> str:
    valid: list[date] = []
    ref = date.fromisoformat(as_of_date)
    for dl in deadlines:
        try:
            d = date.fromisoformat(dl.strip())
            if d >= ref:
                valid.append(d)
        except ValueError:
            continue
    if not valid:
        return (ref + timedelta(days=90)).isoformat()
    valid.sort()
    return valid[len(valid) // 2].isoformat()


def _normalize_hid(raw: str, ticker: str) -> str:
    return (
        re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")
        or f"{ticker.lower()}_consensus_rule"
    )


def _rule_broker_names(rule: AssumptionRule) -> set[str]:
    """'DB증권(2026-09-17)' 형식의 source_brokers에서 증권사명만 추출한다."""
    names = {re.sub(r"\([^)]*\)\s*$", "", b).strip() for b in rule.source_brokers}
    return {n for n in names if n}


def _find_drifted_existing_id(
    agreeing_brokers: list[str],
    numeric_sig: tuple[str, str] | None,
    event_keywords: list[str],
    candidates: dict[str, AssumptionRule],
    *,
    min_overlap: float = 0.6,
) -> str | None:
    """LLM이 동일 의미 축에 새 hypothesis_id를 붙인 경우(ID Drift) 기존 최종 룰 ID를 결정론적으로 찾아낸다.

    판정 기준 (모두 충족 시 동일 축):
    - 동의 증권사 집합 겹침 계수(|A∩B| / min(|A|,|B|)) >= min_overlap, 교집합 최소 2개사(소규모 집합은 그 크기)
    - 조건 형태 호환: NUMERIC은 (방향, 단위) 일치 / EVENT는 키워드 1개 이상 공유 / 그 외는 둘 다 비정형
    """
    current = set(agreeing_brokers)
    if not current:
        return None

    best_id: str | None = None
    best_score = 0.0
    for hid, prev in candidates.items():
        prev_brokers = _rule_broker_names(prev)
        if not prev_brokers:
            continue
        inter = len(current & prev_brokers)
        if inter < min(2, len(current), len(prev_brokers)) or inter == 0:
            continue
        overlap = inter / min(len(current), len(prev_brokers))
        if overlap < min_overlap:
            continue

        pcond = prev.condition or {}
        p_em = str(pcond.get("eval_mode", "")).upper()
        if numeric_sig is not None:
            if p_em != "NUMERIC":
                continue
            p_sig = (
                _canonicalize_operator(str(pcond.get("operator", "")).strip()),
                _normalize_unit(str(pcond.get("unit", ""))),
            )
            if p_sig != numeric_sig:
                continue
        elif event_keywords:
            if p_em != "EVENT":
                continue
            s_new = {k.strip().lower() for k in event_keywords if k.strip()}
            s_prev = {str(k).strip().lower() for k in (pcond.get("keywords") or []) if str(k).strip()}
            if not (s_new & s_prev):
                continue
        elif p_em in {"NUMERIC", "EVENT"}:
            continue

        score = overlap + 0.01 * inter
        if score > best_score:
            best_id, best_score = hid, score
    return best_id


_FINANCIAL_UNITS = frozenset({"억원", "십억원", "조원", "백만원", "krw", "원"})


def _select_numeric_bucket(
    numeric_buckets: dict[tuple[str, str], list[tuple[str, float, str, int | None]]],
    existing_rule: AssumptionRule | None,
) -> tuple[str, str] | None:
    """가장 많은 증권사가 사용한 (방향, 단위) 버킷을 결정론적으로 선택한다.

    기존 최종 룰이 NUMERIC이면 동일 (방향, 단위) 버킷에 히스테리시스(+2표 이상 우위일 때만 단위 전환)를
    적용해 '% ↔ 만톤', '억원 ↔ Bcf' 같은 단위 플립플롭을 차단한다.
    동률 시에는 재무 단위(억원/조원)보다 실물/선행 단위를 우선하고 키 순서로 결정론적 고정한다.
    """
    if not numeric_buckets:
        return None

    def _rank_key(k: tuple[str, str]) -> tuple[int, int, str, str]:
        non_fin = 0 if k[1] in _FINANCIAL_UNITS else 1
        return (len(numeric_buckets[k]), non_fin, k[1], k[0])

    best_key = max(numeric_buckets.keys(), key=_rank_key)
    if existing_rule is not None:
        pcond = existing_rule.condition or {}
        if str(pcond.get("eval_mode", "")).upper() == "NUMERIC":
            prev_key = (
                _canonicalize_operator(str(pcond.get("operator", "")).strip()),
                _normalize_unit(str(pcond.get("unit", ""))),
            )
            if prev_key in numeric_buckets:
                prev_cnt = len(numeric_buckets[prev_key])
                best_cnt = len(numeric_buckets[best_key])
                if best_cnt < prev_cnt + 2:
                    return prev_key
    return best_key


def _replace_numeric_in_method(method: str, old_val: float | None, median_val: float, unit: str, op: str) -> str:
    """중앙값이 산출된 경우 monitoring_method 설명의 대표 수치와 정합을 맞춘다."""
    base = method.strip()
    if not base:
        dir_txt = "미만" if op in {"<", "<="} else "초과" if op in {">", ">="} else "도달"
        return f"활성 증권사 중앙값 기준 {median_val} {unit} {dir_txt} 시 경고".strip()
    if f"{median_val}" in base or (median_val.is_integer() and f"{int(median_val)}" in base):
        return base
    return f"{base} (활성 증권사 중앙값 기준: {op} {median_val} {unit})".strip()


def aggregate_clusters_deterministically(
    ticker: str,
    cluster_set: ConsensusClusterSet,
    active_specs: dict[str, ParsedSpecDocument],
    existing_final_rules: list[AssumptionRule],
    *,
    as_of_date: str,
    consensus_threshold: float = 0.35,
    retain_threshold: float | None = 0.25,
    min_agreeing_brokers: int = 3,
    require_registered_source: bool = True,
) -> tuple[list[AssumptionRule], list[ClusterDiagnostic], list[dict[str, str]]]:
    """LLM 클러스터링 결과를 받아 유동 컨센서스 게이트(히스테리시스)·수치 중앙값·다수결 polarity/source·manual_lock 보호를 결정론적으로 적용한다."""
    active_broker_count = len(active_specs)
    if active_broker_count == 0:
        locked_only = [r for r in existing_final_rules if r.manual_lock]
        return locked_only, [], []

    effective_retain = (
        min(retain_threshold, consensus_threshold)
        if retain_threshold is not None
        else consensus_threshold
    )
    effective_min_brokers = (
        min(min_agreeing_brokers, active_broker_count)
        if active_broker_count >= 5
        else max(1, int((active_broker_count * consensus_threshold) + 0.9999))
    )

    # 실제 존재하는 (broker::hypothesis_id) 인덱스 구축 — LLM 환각 투표 차단 + 만료 가설 투표 차단
    rule_index: dict[str, tuple[str, AssumptionRule, str]] = {}
    for broker, doc in active_specs.items():
        latest_doc_date = _broker_latest_date(doc)
        for r in doc.rule_set.assumptions:
            if r.deadline and r.deadline < as_of_date:
                continue
            rule_index[f"{broker}::{r.hypothesis_id}"] = (
                broker,
                r,
                r.source_date or latest_doc_date,
            )

    existing_by_id: dict[str, AssumptionRule] = {r.hypothesis_id: r for r in existing_final_rules}
    synthesized_by_id: dict[str, AssumptionRule] = {}
    ordered_ids: list[str] = []
    diagnostics: list[ClusterDiagnostic] = []
    adjustments: list[dict[str, str]] = []

    # ID Drift 복원 후보: 어떤 클러스터도 정확히 같은 ID로 주장하지 않은 기존 최종 룰
    exact_claimed = {_normalize_hid(c.canonical_hypothesis_id, ticker) for c in cluster_set.clusters}
    drift_candidates: dict[str, AssumptionRule] = {
        hid: r for hid, r in existing_by_id.items() if hid not in exact_claimed
    }

    for cluster in cluster_set.clusters:
        # 1) 실제 존재하는 증권사별 1표로 정규화
        by_broker: dict[str, tuple[AssumptionRule, str]] = {}
        for ref in cluster.member_refs:
            found = rule_index.get(ref.strip())
            if not found:
                continue
            bname, rule_obj, rdate = found
            if bname not in by_broker:
                by_broker[bname] = (rule_obj, rdate)

        agreeing_brokers = sorted(by_broker.keys())
        consensus_count = len(agreeing_brokers)
        ratio = consensus_count / active_broker_count

        norm_hid = _normalize_hid(cluster.canonical_hypothesis_id, ticker)

        # 2) NUMERIC 임계치 / EVENT 키워드 수집
        numeric_buckets: dict[tuple[str, str], list[tuple[str, float, str, int | None]]] = {}
        event_keywords: list[str] = []
        event_broker_count = 0
        for bname in agreeing_brokers:
            mrule, _ = by_broker[bname]
            cond = mrule.condition or {}
            em = str(cond.get("eval_mode", "")).upper()
            if em == "NUMERIC":
                op = str(cond.get("operator", "")).strip()
                tval = cond.get("target_value")
                unit = str(cond.get("unit", "")).strip()
                lag = cond.get("lag_months")
                if op and isinstance(tval, (int, float)) and not isinstance(tval, bool):
                    # 0.0 더미 임계치 제외
                    if float(tval) == 0.0 and unit in {"억원", "십억원", "조원", "KRW"}:
                        continue
                    bucket_key = (_canonicalize_operator(op), _normalize_unit(unit))
                    numeric_buckets.setdefault(bucket_key, []).append(
                        (op, float(tval), unit, int(lag) if lag is not None else None)
                    )
            elif em == "EVENT":
                event_broker_count += 1
                for kw in cond.get("keywords", []) or []:
                    ks = str(kw).strip()
                    if ks and ks not in event_keywords:
                        event_keywords.append(ks)

        def _extract_numeric_stats(
            prev_rule: AssumptionRule | None,
        ) -> tuple[list[float], float | None, str, str, int | None, int]:
            bkey = _select_numeric_bucket(numeric_buckets, prev_rule)
            if bkey is None:
                return [], None, "", "", None, 0
            entries = numeric_buckets[bkey]
            bvals = sorted(e[1] for e in entries)
            mval = round(float(statistics.median(bvals)), 4)
            cop = Counter(e[0] for e in entries).most_common(1)[0][0]
            cunit = Counter(e[2] for e in entries).most_common(1)[0][0]
            lags = [e[3] for e in entries if e[3] is not None]
            clag = int(round(statistics.median(lags))) if lags and len(lags) >= (len(entries) / 2) else None
            return bvals, mval, cop, cunit, clag, len(entries)

        existing_rule = existing_by_id.get(norm_hid)
        broker_values, median_val, chosen_op, chosen_unit, chosen_lag, best_numeric_count = (
            _extract_numeric_stats(existing_rule)
        )

        # ID Drift 복원: 기존 final에 없는 새 ID지만 동의 증권사·조건 형태가 기존 룰과 같으면 기존 ID 유지
        reconciled_from = ""
        if norm_hid not in existing_by_id and drift_candidates and agreeing_brokers:
            numeric_sig = (
                (_canonicalize_operator(chosen_op), _normalize_unit(chosen_unit))
                if median_val is not None and chosen_op and best_numeric_count >= event_broker_count
                else None
            )
            sig_keywords = [k for k in cluster.merged_keywords if k.strip()] or event_keywords
            matched_id = _find_drifted_existing_id(
                agreeing_brokers,
                numeric_sig,
                sig_keywords,
                drift_candidates,
            )
            if matched_id is not None:
                reconciled_from = norm_hid
                norm_hid = matched_id
                existing_rule = existing_by_id.get(norm_hid)
                drift_candidates.pop(matched_id, None)
                logger.info("ID drift reconciled: %s -> %s", reconciled_from, matched_id)
                broker_values, median_val, chosen_op, chosen_unit, chosen_lag, best_numeric_count = (
                    _extract_numeric_stats(existing_rule)
                )

        # 히스테리시스 컨센서스 게이트:
        # - 신규 진입: ratio >= consensus_threshold AND consensus_count >= effective_min_brokers
        # - 기존 유지: 이미 final.md에 존재하면 ratio >= effective_retain 이상일 때 유지 (경계 플립플롭 차단)
        already_in_final = norm_hid in existing_by_id
        passes_gate = (
            ratio >= effective_retain
            if already_in_final
            else (ratio >= consensus_threshold and consensus_count >= effective_min_brokers)
        )

        if not passes_gate:
            req_pct = effective_retain if already_in_final else consensus_threshold
            diagnostics.append(
                ClusterDiagnostic(
                    canonical_hypothesis_id=norm_hid,
                    name=cluster.name,
                    agreeing_brokers=agreeing_brokers,
                    consensus_count=consensus_count,
                    active_broker_count=active_broker_count,
                    consensus_ratio=round(ratio, 4),
                    promoted=False,
                    broker_values=broker_values,
                    median_value=median_val,
                    unit=chosen_unit,
                    rejection_reason=f"below_consensus_threshold ({consensus_count}/{active_broker_count} < {req_pct:.0%})",
                    reconciled_from=reconciled_from,
                )
            )
            continue

        # 3) 승격된 클러스터의 source / polarity / severity / type을 동의 증권사 다수결로 결정론적 고정
        exec_mode = cluster.execution_mode.strip().upper()
        if exec_mode not in {"DETERMINISTIC", "AGENT"}:
            exec_mode = "DETERMINISTIC"

        source_votes: Counter[tuple[str, str]] = Counter()
        for bname in agreeing_brokers:
            mrule, _ = by_broker[bname]
            prov = str(mrule.source.get("provider", "none")).strip() or "none"
            qk = str(mrule.source.get("query_key", "none")).strip() or "none"
            source_votes[(prov, qk)] += 1

        none_votes = sum(cnt for (p, q), cnt in source_votes.items() if p == "none" or q == "none")
        valid_source_votes = Counter(
            {(p, q): cnt for (p, q), cnt in source_votes.items() if p != "none" and q != "none"}
        )
        if valid_source_votes and none_votes <= (consensus_count / 2):
            top_prov, top_qk = valid_source_votes.most_common(1)[0][0]
            source_dict = {"provider": top_prov, "query_key": top_qk}
        else:
            source_dict = {"provider": "none", "query_key": "none"}
        has_source = source_dict["provider"] != "none" and source_dict["query_key"] != "none"

        cond_dict: dict[str, Any] = {}
        method_str = cluster.monitoring_method.strip() or cluster.monitoring_context.strip()
        merged_kws = [k.strip() for k in cluster.merged_keywords if k.strip()] or event_keywords[:8]

        # NUMERIC vs EVENT 선택 (다수결 + 기존 조건 유형 히스테리시스: +2표 이상 우위일 때만 유형 전환)
        has_numeric = median_val is not None and bool(chosen_op)
        has_event = bool(merged_kws) and event_broker_count > 0
        prev_em = str((existing_rule.condition or {}).get("eval_mode", "")).upper() if existing_rule else ""
        if has_numeric and has_event:
            if prev_em == "EVENT":
                use_numeric = best_numeric_count >= event_broker_count + 2
            elif prev_em == "NUMERIC":
                use_numeric = event_broker_count < best_numeric_count + 2
            else:
                use_numeric = best_numeric_count >= event_broker_count
        else:
            use_numeric = has_numeric

        if exec_mode == "AGENT":
            status = "AUTO_MONITOR" if has_source else "NO_SOURCE"
        elif use_numeric and median_val is not None and chosen_op:
            cond_dict = {
                "eval_mode": "NUMERIC",
                "operator": chosen_op,
                "target_value": median_val,
                "unit": chosen_unit,
            }
            if chosen_lag is not None:
                cond_dict["lag_months"] = chosen_lag
            tt_votes = [
                str((by_broker[b][0].condition or {}).get("target_type", "FLOOR")).upper()
                for b in agreeing_brokers
                if (by_broker[b][0].condition or {}).get("eval_mode") == "NUMERIC"
            ]
            target_votes = sum(1 for v in tt_votes if v == "TARGET")
            prev_tt = (
                str((existing_rule.condition or {}).get("target_type", "FLOOR")).upper()
                if existing_rule is not None
                else "FLOOR"
            )
            if target_votes > len(tt_votes) / 2 or (prev_tt == "TARGET" and target_votes > 0):
                cond_dict["target_type"] = "TARGET"
            method_str = _replace_numeric_in_method(method_str, None, median_val, chosen_unit, chosen_op)
            status = "AUTO_MONITOR" if has_source else "NO_SOURCE"
        elif merged_kws:
            cond_dict = {"eval_mode": "EVENT", "keywords": merged_kws[:8]}
            status = "AUTO_MONITOR" if has_source else "NO_SOURCE"
        else:
            status = "NEEDS_THRESHOLD"

        source_brokers = [
            f"{b}({by_broker[b][1]})" if by_broker[b][1] else b
            for b in agreeing_brokers
        ]
        deadlines = [by_broker[b][0].deadline for b in agreeing_brokers]
        chosen_deadline = _select_median_deadline(deadlines, as_of_date)

        # 대표 근거 원문 구성
        quote = cluster.representative_quote.strip()
        if not quote:
            first_rule = by_broker[agreeing_brokers[0]][0]
            quote = f"{first_rule.evidence_quote} ({agreeing_brokers[0]} 외 {max(0, consensus_count - 1)}개사 공통)"

        # 결정론적 다수결로 polarity / severity / type 고정 (동률 시 BAD / HIGH 우선)
        pol_counts = Counter(by_broker[b][0].polarity for b in agreeing_brokers)
        pol = "BAD" if pol_counts["BAD"] >= pol_counts["GOOD"] else "GOOD"

        sev_counts = Counter(by_broker[b][0].severity for b in agreeing_brokers)
        sev_rank = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
        top_sev = max(sev_counts.keys(), key=lambda s: (sev_counts[s], sev_rank.get(s, 0)))
        if existing_rule is not None and sev_counts.get(existing_rule.severity, 0) > 0:
            prev_sev = existing_rule.severity
            sev = top_sev if sev_counts[top_sev] >= sev_counts[prev_sev] + 2 else prev_sev
        else:
            sev = top_sev

        type_counts = Counter(by_broker[b][0].type for b in agreeing_brokers)
        rtype = type_counts.most_common(1)[0][0]

        candidate = AssumptionRule(
            hypothesis_id=norm_hid,
            ticker=ticker,
            segment=cluster.segment.strip(),
            type=rtype,  # type: ignore[arg-type]
            name=cluster.name.strip(),
            asset_name=cluster.asset_name.strip() or cluster.name.strip(),
            monitoring_context=cluster.monitoring_context.strip(),
            monitoring_method=method_str,
            execution_mode=exec_mode,  # type: ignore[arg-type]
            polarity=pol,  # type: ignore[arg-type]
            severity=sev,  # type: ignore[arg-type]
            condition=cond_dict,
            source=source_dict,
            deadline=chosen_deadline,
            status=status,  # type: ignore[arg-type]
            evidence_quote=quote,
            source_brokers=source_brokers,
            consensus_count=consensus_count,
            active_broker_count=active_broker_count,
            broker_values=broker_values,
            manual_lock=False,
        )
        gated, reason = enforce_quality_gate(
            candidate,
            require_registered_source=require_registered_source,
        )
        if reason is not None:
            adjustments.append(
                {
                    "hypothesis_id": gated.hypothesis_id,
                    "original_status": candidate.status,
                    "adjusted_status": gated.status,
                    "reason": reason,
                }
            )

        if norm_hid not in synthesized_by_id:
            ordered_ids.append(norm_hid)
        synthesized_by_id[norm_hid] = gated

        diagnostics.append(
            ClusterDiagnostic(
                canonical_hypothesis_id=norm_hid,
                name=gated.name,
                agreeing_brokers=agreeing_brokers,
                consensus_count=consensus_count,
                active_broker_count=active_broker_count,
                consensus_ratio=round(ratio, 4),
                promoted=True,
                broker_values=broker_values,
                median_value=median_val,
                unit=chosen_unit,
                reconciled_from=reconciled_from,
            )
        )

    # 4) manual_lock 수동 편집 보호 병합
    final_ordered: list[str] = []
    final_map: dict[str, AssumptionRule] = {}

    for prev in existing_final_rules:
        if prev.manual_lock:
            matched = synthesized_by_id.get(prev.hypothesis_id)
            if matched is not None:
                preserved = prev.model_copy(
                    update={
                        "source_brokers": matched.source_brokers,
                        "consensus_count": matched.consensus_count,
                        "active_broker_count": matched.active_broker_count,
                        "broker_values": matched.broker_values,
                    }
                )
            else:
                preserved = prev.model_copy(
                    update={"active_broker_count": active_broker_count}
                )
            final_map[prev.hypothesis_id] = preserved
            final_ordered.append(prev.hypothesis_id)

    for hid in ordered_ids:
        if hid in final_map:
            continue
        final_map[hid] = synthesized_by_id[hid]
        final_ordered.append(hid)

    return [final_map[hid] for hid in final_ordered], diagnostics, adjustments


def _keyword_tokens(kws: list[str]) -> set[str]:
    """키워드 목록을 공백 단위 소문자 토큰 집합으로 정규화한다 ('인수 종결' ↔ '인수종결' 유사 띄어쓰기 흔들림 흡수)."""
    tokens: set[str] = set()
    for k in kws:
        cleaned = str(k).strip().lower()
        if not cleaned:
            continue
        # 원형(공백 제거) + 공백 분리 토큰 모두 포함하면 '광양 LNG터미널' vs '광양', 'LNG터미널' 차이를 흡수
        parts = [p for p in re.split(r"\s+", cleaned) if p]
        tokens.update(parts)
    return tokens


def _keywords_materially_changed(
    prev_kws: list[str],
    new_kws: list[str],
    *,
    jaccard_threshold: float = 0.5,
) -> bool:
    s1 = _keyword_tokens(prev_kws)
    s2 = _keyword_tokens(new_kws)
    if not s1 and not s2:
        return False
    union = s1 | s2
    if not union:
        return False
    jaccard = len(s1 & s2) / len(union)
    return jaccard < jaccard_threshold


def _numeric_materially_changed(
    prev_val: float,
    new_val: float,
    *,
    rel_tolerance: float = 0.03,
) -> bool:
    if prev_val == new_val:
        return False
    denom = max(abs(prev_val), 1e-9)
    return abs(new_val - prev_val) / denom >= rel_tolerance


def compute_rule_diff(
    previous_rules: list[AssumptionRule],
    new_rules: list[AssumptionRule],
    *,
    numeric_rel_tolerance: float = 0.03,
    keyword_jaccard_threshold: float = 0.5,
) -> list[RuleDiffItem]:
    """직전 최종 룰과 신규 최종 룰을 구조적으로 비교해 유의미한 변경(RULE_ADDED/MODIFIED/REMOVED)만 추출한다.

    단순 문구 재작성(name, monitoring_context, monitoring_method, evidence_quote)은 무시한다.
    """
    prev_map = {r.hypothesis_id: r for r in previous_rules}
    new_map = {r.hypothesis_id: r for r in new_rules}
    diffs: list[RuleDiffItem] = []

    # 1) ADDED & MODIFIED
    for new_rule in new_rules:
        hid = new_rule.hypothesis_id
        prev_rule = prev_map.get(hid)
        if prev_rule is None:
            diffs.append(
                RuleDiffItem(
                    change_type="RULE_ADDED",
                    hypothesis_id=hid,
                    ticker=new_rule.ticker,
                    rule=new_rule,
                    previous_rule=None,
                    changed_fields=["hypothesis_id"],
                    before={},
                    after={
                        "status": new_rule.status,
                        "execution_mode": new_rule.execution_mode,
                        "polarity": new_rule.polarity,
                        "severity": new_rule.severity,
                        "condition": new_rule.condition,
                    },
                )
            )
            continue

        changed_fields: list[str] = []
        before_snap: dict[str, Any] = {}
        after_snap: dict[str, Any] = {}

        for scalar_field in ("status", "execution_mode", "polarity", "severity"):
            pv = getattr(prev_rule, scalar_field)
            nv = getattr(new_rule, scalar_field)
            if pv != nv:
                changed_fields.append(scalar_field)
                before_snap[scalar_field] = pv
                after_snap[scalar_field] = nv

        pcond = prev_rule.condition or {}
        ncond = new_rule.condition or {}
        p_em = str(pcond.get("eval_mode", "")).upper()
        n_em = str(ncond.get("eval_mode", "")).upper()

        if p_em != n_em:
            changed_fields.append("condition.eval_mode")
            before_snap["condition"] = pcond
            after_snap["condition"] = ncond
        elif n_em == "NUMERIC":
            if pcond.get("operator") != ncond.get("operator"):
                changed_fields.append("condition.operator")
                before_snap["operator"] = pcond.get("operator")
                after_snap["operator"] = ncond.get("operator")
            if _normalize_unit(str(pcond.get("unit", ""))) != _normalize_unit(str(ncond.get("unit", ""))):
                changed_fields.append("condition.unit")
                before_snap["unit"] = pcond.get("unit")
                after_snap["unit"] = ncond.get("unit")
            if pcond.get("lag_months") != ncond.get("lag_months"):
                changed_fields.append("condition.lag_months")
                before_snap["lag_months"] = pcond.get("lag_months")
                after_snap["lag_months"] = ncond.get("lag_months")
            p_tt = str(pcond.get("target_type", "FLOOR")).upper()
            n_tt = str(ncond.get("target_type", "FLOOR")).upper()
            if p_tt != n_tt:
                changed_fields.append("condition.target_type")
                before_snap["target_type"] = p_tt
                after_snap["target_type"] = n_tt
            pv_num = pcond.get("target_value")
            nv_num = ncond.get("target_value")
            if isinstance(pv_num, (int, float)) and isinstance(nv_num, (int, float)):
                if _numeric_materially_changed(
                    float(pv_num),
                    float(nv_num),
                    rel_tolerance=numeric_rel_tolerance,
                ):
                    changed_fields.append("condition.target_value")
                    before_snap["target_value"] = float(pv_num)
                    after_snap["target_value"] = float(nv_num)
            elif pv_num != nv_num:
                changed_fields.append("condition.target_value")
                before_snap["target_value"] = pv_num
                after_snap["target_value"] = nv_num
        elif n_em == "EVENT":
            if _keywords_materially_changed(
                pcond.get("keywords", []) or [],
                ncond.get("keywords", []) or [],
                jaccard_threshold=keyword_jaccard_threshold,
            ):
                changed_fields.append("condition.keywords")
                before_snap["keywords"] = pcond.get("keywords", [])
                after_snap["keywords"] = ncond.get("keywords", [])

        if changed_fields:
            diffs.append(
                RuleDiffItem(
                    change_type="RULE_MODIFIED",
                    hypothesis_id=hid,
                    ticker=new_rule.ticker,
                    rule=new_rule,
                    previous_rule=prev_rule,
                    changed_fields=changed_fields,
                    before=before_snap,
                    after=after_snap,
                )
            )

    # 2) REMOVED
    for prev_rule in previous_rules:
        if prev_rule.hypothesis_id not in new_map:
            diffs.append(
                RuleDiffItem(
                    change_type="RULE_REMOVED",
                    hypothesis_id=prev_rule.hypothesis_id,
                    ticker=prev_rule.ticker,
                    rule=prev_rule,
                    previous_rule=prev_rule,
                    changed_fields=["hypothesis_id"],
                    before={
                        "status": prev_rule.status,
                        "condition": prev_rule.condition,
                    },
                    after={},
                )
            )

    return diffs


_CHANGE_FIELD_LABELS: dict[str, str] = {
    "status": "상태",
    "execution_mode": "실행 방식",
    "polarity": "영향",
    "severity": "중요도",
    "condition.eval_mode": "조건 유형",
    "condition.operator": "비교 방향",
    "condition.unit": "단위",
    "condition.lag_months": "시차(개월)",
    "condition.target_type": "목표 유형",
    "condition.target_value": "임계치",
    "condition.keywords": "감시 키워드",
}


def _snap_key(changed_field: str) -> str:
    if changed_field == "condition.eval_mode":
        return "condition"
    if changed_field.startswith("condition."):
        return changed_field.split(".", 1)[1]
    return changed_field


def format_rule_change_detail(item: RuleDiffItem) -> str:
    """RULE_MODIFIED 변경 내역을 사람이 읽기 쉬운 '항목 이전 → 이후' 문장으로 변환한다."""
    parts: list[str] = []
    for cf in item.changed_fields:
        label = _CHANGE_FIELD_LABELS.get(cf, cf)
        key = _snap_key(cf)
        before = item.before.get(key)
        after = item.after.get(key)
        if cf == "condition.target_value":
            unit = str((item.rule.condition or {}).get("unit", "")).strip()
            delta = ""
            if isinstance(before, (int, float)) and isinstance(after, (int, float)) and before:
                delta = f" ({(after - before) / abs(before) * 100:+.1f}%)"
            parts.append(f"{label} {before} → {after} {unit}{delta}".replace("  ", " ").strip())
        elif cf == "condition.keywords":
            b_set = [str(k) for k in (before or [])]
            a_set = [str(k) for k in (after or [])]
            added = [k for k in a_set if k not in b_set]
            removed = [k for k in b_set if k not in a_set]
            seg: list[str] = []
            if added:
                seg.append("추가 " + ", ".join(added))
            if removed:
                seg.append("제외 " + ", ".join(removed))
            parts.append(f"{label} ({' / '.join(seg) or '구성 변경'})")
        elif cf == "condition.eval_mode":
            b_em = (before or {}).get("eval_mode", "-") if isinstance(before, dict) else before
            a_em = (after or {}).get("eval_mode", "-") if isinstance(after, dict) else after
            parts.append(f"{label} {b_em or '-'} → {a_em or '-'}")
        else:
            parts.append(f"{label} {before} → {after}")
    return "; ".join(parts)


def derive_removal_reasons(
    diff_items: list[RuleDiffItem],
    diagnostics: list[ClusterDiagnostic],
    *,
    as_of_date: str,
    retain_threshold: float | None = None,
) -> dict[str, str]:
    """RULE_REMOVED 항목별로 '왜 빠졌는지'를 결정론적으로 분류한다 (만료 / 동의율 하락 / 언급 소멸)."""
    diag_by_id = {d.canonical_hypothesis_id: d for d in diagnostics}
    reasons: dict[str, str] = {}
    for item in diff_items:
        if item.change_type != "RULE_REMOVED":
            continue
        prev = item.previous_rule or item.rule
        diag = diag_by_id.get(item.hypothesis_id)
        if prev.deadline and prev.deadline < as_of_date:
            reasons[item.hypothesis_id] = f"유효기한 만료 (deadline {prev.deadline} < 기준일 {as_of_date})"
        elif diag is not None and not diag.promoted:
            req = f" < 유지 기준 {retain_threshold:.0%}" if retain_threshold is not None else ""
            reasons[item.hypothesis_id] = (
                f"동의율 하락: {diag.consensus_count}/{diag.active_broker_count}개사 "
                f"({diag.consensus_ratio:.0%}){req}"
            )
        else:
            reasons[item.hypothesis_id] = (
                "활성 증권사(최근 90일) 리포트에서 더 이상 언급되지 않음 "
                "(발간 후 90일 경과 또는 최신 리포트에서 가정 철회)"
            )
    return reasons


def build_rule_change_alerts(
    diff_items: list[RuleDiffItem],
    *,
    as_of_date: str | None = None,
    removal_reasons: dict[str, str] | None = None,
) -> list[AlertPayload]:
    """구조적 Diff 결과를 표준 AlertPayload(RULE_ADDED / RULE_MODIFIED / RULE_REMOVED)로 변환한다."""
    checked_at = (
        f"{as_of_date}T09:00:00+09:00"
        if as_of_date
        else datetime.now(timezone.utc).isoformat()
    )
    reasons = removal_reasons or {}
    alerts: list[AlertPayload] = []

    for item in diff_items:
        r = item.rule
        cons_str = ""
        if r.consensus_count is not None and r.active_broker_count:
            pct = (r.consensus_count / r.active_broker_count) * 100.0
            cons_str = f" (활성 증권사 {r.consensus_count}/{r.active_broker_count}개사 동의, {pct:.1f}%)"

        removal_reason = reasons.get(item.hypothesis_id, "") if item.change_type == "RULE_REMOVED" else ""
        if item.change_type == "RULE_ADDED":
            summary = f"[룰 신규 편입] '{r.name}' 최종 컨센서스 모니터링 룰에 추가됨{cons_str}"
        elif item.change_type == "RULE_REMOVED":
            summary = (
                f"[룰 제외] '{r.name}' 최종 룰에서 제외됨 — "
                f"{removal_reason or '최근 3개월 컨센서스 기준 미달/만료'}"
            )
        else:
            summary = f"[룰 변경] '{r.name}' 핵심 조건 변경: {format_rule_change_detail(item)}{cons_str}"

        details: dict[str, Any] = {
            "alert_category": "RULE_CHANGE",
            "change_type": item.change_type,
            "changed_fields": item.changed_fields,
            "before": item.before,
            "after": item.after,
            "consensus_count": r.consensus_count,
            "active_broker_count": r.active_broker_count,
            "broker_values": r.broker_values,
            "trigger_brokers": r.source_brokers,
        }
        if removal_reason:
            details["removal_reason"] = removal_reason

        alerts.append(
            AlertPayload(
                hypothesis_id=r.hypothesis_id,
                ticker=r.ticker,
                hypothesis_name=r.name,
                polarity=r.polarity,
                severity=r.severity,
                alert_state=item.change_type,  # type: ignore[arg-type]
                summary=summary,
                checked_source="synthesizer_agent:consensus_diff",
                checked_at=checked_at,
                details=details,
            )
        )

    return alerts


def synthesize_final_spec(
    ticker: str,
    *,
    as_of_date: str | None = None,
    active_window_days: int = 90,
    consensus_threshold: float = 0.35,
    retain_threshold: float | None = 0.25,
    min_agreeing_brokers: int = 3,
    exclude_brokers: tuple[str, ...] = ("자체리포트",),
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
    role_path: Path = DEFAULT_SYNTHESIZER_ROLE_PATH,
    skill_path: Path = DEFAULT_SYNTHESIZER_SKILL_PATH,
    clusterer: ClustererFn | None = None,
    prefer_llm: bool = True,
    compile_rules: bool = True,
    emit_alerts: bool = True,
    emit_alerts_on_initial: bool = False,
    numeric_rel_tolerance: float = 0.03,
    notifier: Callable[[AlertPayload], None] | None = None,
    force: bool = False,
) -> SynthesizeResult:
    """[Stage 1B] 최근 3개월 활성 증권사별 Spec MD를 종합해 specs/{ticker}/final.md 생성 및 룰 변경 알림을 수행한다.

    입력 지문(fingerprint)이 직전 종합과 동일하고 만료된 최종 룰도 없으면 LLM 호출 없이 건너뛴다(force=True로 강제 재합성).
    """
    safe_ticker = ticker.strip()
    ref_date = as_of_date or date.today().isoformat()

    broker_specs = list_broker_specs(safe_ticker, specs_dir=specs_dir)
    active_specs, inactive_brokers = filter_active_broker_specs(
        broker_specs,
        as_of_date=ref_date,
        active_window_days=active_window_days,
        exclude_brokers=exclude_brokers,
    )
    active_specs = drop_expired_broker_rules(active_specs, as_of_date=ref_date)

    existing_final_doc = load_final_spec_markdown(safe_ticker, specs_dir=specs_dir)
    existing_final_rules = existing_final_doc.rule_set.assumptions if existing_final_doc else []
    previous_compiled_rules = load_rules(safe_ticker, rules_dir=rules_dir)
    baseline_rules = previous_compiled_rules if previous_compiled_rules else existing_final_rules
    is_initial = len(baseline_rules) == 0

    fingerprint = compute_synthesis_fingerprint(
        active_specs,
        params={
            "active_window_days": active_window_days,
            "consensus_threshold": consensus_threshold,
            "retain_threshold": retain_threshold,
            "min_agreeing_brokers": min_agreeing_brokers,
            "exclude_brokers": sorted(exclude_brokers),
        },
    )
    state = load_spec_state(safe_ticker, specs_dir=specs_dir)
    has_expired_final = any(r.deadline and r.deadline < ref_date for r in existing_final_rules)
    rules_ready = (not compile_rules) or bool(previous_compiled_rules) or not existing_final_rules
    if (
        not force
        and existing_final_doc is not None
        and rules_ready
        and not has_expired_final
        and state.get("last_synthesis_fingerprint") == fingerprint
    ):
        logger.info("Stage 1B skipped (inputs unchanged): ticker=%s as_of=%s", safe_ticker, ref_date)
        return SynthesizeResult(
            ticker=safe_ticker,
            as_of_date=ref_date,
            final_spec_path=final_spec_file_path(safe_ticker, specs_dir=specs_dir),
            rules_path=(rules_dir / f"{safe_ticker}.json") if previous_compiled_rules else None,
            mode="skipped_unchanged",
            active_brokers=sorted(active_specs.keys()),
            inactive_brokers=sorted(inactive_brokers),
            final_rules=existing_final_rules,
            cluster_diagnostics=[],
            diff_items=[],
            alerts=[],
            sent_alerts=[],
            input_fingerprint=fingerprint,
        )

    company_name = ""
    if existing_final_doc and existing_final_doc.metadata.company:
        company_name = existing_final_doc.metadata.company
    else:
        for doc in active_specs.values():
            if doc.metadata.company:
                company_name = doc.metadata.company
                break

    system_prompt = _build_synthesizer_system_prompt(
        role_path,
        skill_path,
        existing_final_rules,
        as_of_date=ref_date,
    )

    mode = "custom"
    if not active_specs:
        mode = "no_active_brokers"
        cluster_set = ConsensusClusterSet(ticker=safe_ticker, clusters=[])
    elif clusterer is not None:
        cluster_set = clusterer(safe_ticker, active_specs, existing_final_rules, system_prompt)
    elif prefer_llm and get_gemini_api_key("neon"):
        mode = "gemini"
        cluster_set = _cluster_with_gemini(
            safe_ticker, active_specs, existing_final_rules, system_prompt
        )
    else:
        mode = "deterministic_fallback"
        cluster_set = _deterministic_fallback_cluster(
            safe_ticker, active_specs, existing_final_rules, system_prompt
        )

    final_rules, diagnostics, adjustments = aggregate_clusters_deterministically(
        ticker=safe_ticker,
        cluster_set=cluster_set,
        active_specs=active_specs,
        existing_final_rules=existing_final_rules,
        as_of_date=ref_date,
        consensus_threshold=consensus_threshold,
        retain_threshold=retain_threshold,
        min_agreeing_brokers=min_agreeing_brokers,
        require_registered_source=True,
    )

    existing_final_path = final_spec_file_path(safe_ticker, specs_dir=specs_dir, company=company_name)
    previous_final_text = (
        existing_final_path.read_text(encoding="utf-8") if existing_final_path.exists() else None
    )
    previous_final_date = (
        (existing_final_doc.metadata.updated_at if existing_final_doc else "") or ref_date
    ).strip()[:10]

    diff_items = compute_rule_diff(
        baseline_rules,
        final_rules,
        numeric_rel_tolerance=numeric_rel_tolerance,
    )
    removal_reasons = derive_removal_reasons(
        diff_items,
        diagnostics,
        as_of_date=ref_date,
        retain_threshold=retain_threshold,
    )

    archived_final_name = ""
    if previous_final_text is not None and bool(diff_items):
        snap_path = save_final_spec_snapshot(
            safe_ticker,
            previous_final_text,
            previous_final_date,
            specs_dir=specs_dir,
            company=company_name,
        )
        archived_final_name = snap_path.name

    final_spec_path = save_final_spec_markdown(
        ticker=safe_ticker,
        rules=final_rules,
        specs_dir=specs_dir,
        company=company_name,
        source_note=f"synthesized_from_{len(active_specs)}_active_brokers",
        updated_at=ref_date,
        active_window_days=active_window_days,
        active_broker_count=len(active_specs),
        consensus_threshold=consensus_threshold,
    )

    alerts: list[AlertPayload] = []
    sent_alerts: list[SendAlertResult] = []
    if diff_items and (not is_initial or emit_alerts_on_initial):
        alerts = build_rule_change_alerts(
            diff_items,
            as_of_date=ref_date,
            removal_reasons=removal_reasons,
        )
        if emit_alerts:
            for alert in alerts:
                sent_alerts.append(
                    send_alert(alert, history_path=history_path, notifier=notifier)
                )

    compiled_rules_path: Path | None = None
    if is_initial or bool(diff_items):
        changelog_lines: list[str] = [
            f"활성 증권사: {len(active_specs)}개사 | 최종 룰: {len(final_rules)}건 | 종합 모드: `{mode}`"
        ]
        for item in diff_items:
            if item.change_type == "RULE_ADDED":
                changelog_lines.append(
                    f"**[ADDED]** `{item.hypothesis_id}` {item.rule.name} "
                    f"({item.rule.consensus_count}/{item.rule.active_broker_count})"
                )
            elif item.change_type == "RULE_MODIFIED":
                changelog_lines.append(
                    f"**[MODIFIED]** `{item.hypothesis_id}` {item.rule.name} — {format_rule_change_detail(item)}"
                )
            else:
                reason = removal_reasons.get(item.hypothesis_id, "")
                suffix = f" ({reason})" if reason else ""
                changelog_lines.append(
                    f"**[REMOVED]** `{item.hypothesis_id}` {item.rule.name}{suffix}"
                )
        append_spec_changelog(
            safe_ticker,
            event_date=ref_date,
            title="[통합 컨센서스] 초기 명세 생성" if is_initial else f"[통합 컨센서스] 룰 변경 ({len(diff_items)}건)",
            lines=changelog_lines,
            snapshot_rel_path=archived_final_name,
            specs_dir=specs_dir,
            company=company_name,
        )

    if compile_rules:
        comp = compile_spec_to_rules(
            safe_ticker,
            specs_dir=specs_dir,
            rules_dir=rules_dir,
            require_registered_source=True,
        )
        compiled_rules_path = comp.rules_path

    state = load_spec_state(safe_ticker, specs_dir=specs_dir)
    state["last_synthesized_at"] = ref_date
    state["last_synthesis_fingerprint"] = fingerprint
    save_spec_state(safe_ticker, state, specs_dir=specs_dir)

    logger.info(
        "Stage 1B synthesis complete: ticker=%s active=%d inactive=%d final_rules=%d diffs=%d alerts=%d mode=%s",
        safe_ticker,
        len(active_specs),
        len(inactive_brokers),
        len(final_rules),
        len(diff_items),
        len(alerts),
        mode,
    )
    return SynthesizeResult(
        ticker=safe_ticker,
        as_of_date=ref_date,
        final_spec_path=final_spec_path,
        rules_path=compiled_rules_path,
        mode=mode,
        active_brokers=sorted(active_specs.keys()),
        inactive_brokers=sorted(inactive_brokers),
        final_rules=final_rules,
        cluster_diagnostics=diagnostics,
        diff_items=diff_items,
        alerts=alerts,
        sent_alerts=sent_alerts,
        quality_gate_adjustments=adjustments,
        input_fingerprint=fingerprint,
        removal_reasons=removal_reasons,
    )


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="HR-AX Monitor Stage 1B: 최근 3개월 활성 증권사 컨센서스 종합 및 룰 변경 감지 CLI"
    )
    parser.add_argument("--ticker", required=True, help="종목코드 (예: 047050)")
    parser.add_argument("--as-of-date", default=None, help="기준일 YYYY-MM-DD (기본: 오늘)")
    parser.add_argument("--active-window-days", type=int, default=90, help="활성 증권사 창 (일)")
    parser.add_argument("--consensus-threshold", type=float, default=0.35, help="신규 편입 최소 동의 비율 (기본 0.35)")
    parser.add_argument("--retain-threshold", type=float, default=0.25, help="기존 룰 유지 최소 동의 비율 (히스테리시스, 기본 0.25)")
    parser.add_argument("--min-brokers", type=int, default=3, help="신규 편입 최소 동의 증권사 수 (기본 3)")
    parser.add_argument("--specs-dir", default=str(DEFAULT_SPECS_DIR))
    parser.add_argument("--rules-dir", default=str(DEFAULT_RULES_DIR))
    parser.add_argument("--no-compile", action="store_true", help="Stage 2 JSON 컴파일 생략")
    parser.add_argument("--no-alerts", action="store_true", help="알림 발송/이력 기록 생략")
    parser.add_argument("--emit-initial-alerts", action="store_true", help="최초 생성 시에도 RULE_ADDED 알림 발송")
    parser.add_argument("--force", action="store_true", help="입력 변화가 없어도 강제 재합성")
    args = parser.parse_args(argv)

    res = synthesize_final_spec(
        args.ticker,
        as_of_date=args.as_of_date,
        active_window_days=args.active_window_days,
        consensus_threshold=args.consensus_threshold,
        retain_threshold=args.retain_threshold,
        min_agreeing_brokers=args.min_brokers,
        specs_dir=Path(args.specs_dir),
        rules_dir=Path(args.rules_dir),
        compile_rules=not args.no_compile,
        emit_alerts=not args.no_alerts,
        emit_alerts_on_initial=args.emit_initial_alerts,
        force=args.force,
    )
    print(
        f"[{res.ticker}] mode={res.mode} active={len(res.active_brokers)} inactive={len(res.inactive_brokers)} "
        f"final_rules={len(res.final_rules)} diffs={len(res.diff_items)} alerts={len(res.alerts)} -> {res.final_spec_path}"
    )
    print("\n--- Cluster Diagnostics ---")
    for d in res.cluster_diagnostics:
        mark = "PROMOTED" if d.promoted else "REJECTED"
        med = f" median={d.median_value} {d.unit}" if d.median_value is not None else ""
        print(
            f"  [{mark}] {d.canonical_hypothesis_id} ({d.consensus_count}/{d.active_broker_count} = {d.consensus_ratio:.1%}){med} | {d.name} | brokers={d.agreeing_brokers}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli_main())
