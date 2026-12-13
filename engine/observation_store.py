"""단일 관측 캐시(data/observations/{ticker}.jsonl) 및 수집 실행 로그(logs/collector_runs.jsonl).

- 종목별·지표별 단편 데이터를 개별 DB 테이블로 쪼개지 않고, 모니터링 판정에 필요한
  관측 결과(Observation)만 단일 범용 포맷으로 기록·조회한다.
- refresh_cycle 기반 Cache-First 갱신 여부 판정 및 Tier 2 → Tier 1 승격 후보 집계를 제공한다.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from engine.collection_guides import (
    DEFAULT_STALENESS_BY_CYCLE,
    RefreshCycle,
    SourceChannel,
    ValueType,
)

DEFAULT_OBSERVATIONS_DIR = Path("data/observations")
DEFAULT_COLLECTOR_RUNS_PATH = Path("logs/collector_runs.jsonl")

REFRESH_INTERVAL_DAYS: dict[RefreshCycle, int] = {
    "daily": 1,
    "weekly": 7,
    "monthly": 30,
    "quarterly": 90,
}


def _parse_iso_date(value: str | date | None) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        return date.fromisoformat(value.strip()[:10])
    return date.today()


def compute_next_refresh_at(
    as_of: str | date,
    refresh_cycle: RefreshCycle,
) -> str:
    """기준일(as_of)과 갱신 주기(refresh_cycle)로 다음 권장 수집일(YYYY-MM-DD)을 계산한다."""
    ref = _parse_iso_date(as_of)
    delta = REFRESH_INTERVAL_DAYS.get(refresh_cycle, 90)
    return (ref + timedelta(days=delta)).isoformat()


def extract_source_domain(source_ref: str) -> str:
    """source_ref에서 URL 도메인 또는 문서 출처 식별자를 추출한다."""
    raw = source_ref.strip()
    if not raw:
        return "unknown"
    if raw.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(raw)
        return (parsed.netloc or raw).lower()
    if ":" in raw:
        return raw.split(":", 1)[0].strip().lower()
    return raw.split("/", 1)[0].strip().lower()


class MetricObservation(BaseModel):
    """단일 커스텀 지표 관측 결과 (정량 value 또는 비정형 payload 모두 수용)."""

    model_config = ConfigDict(extra="forbid")

    metric_key: str = Field(..., min_length=1, description="수집 지침의 query_key")
    ticker: str = Field(..., min_length=1, description="6자리 종목코드")
    period: str = Field(default="", description="관측 대상 기간 (예: 2026-Q3, 2026-11, 2026-12-13)")
    as_of: str = Field(..., min_length=10, description="관측 기준일 또는 발표일 (YYYY-MM-DD)")
    value: float | None = Field(default=None, description="정량 관측 수치 (비정형 지표는 None 허용)")
    unit: str = Field(default="", description="수치 단위")
    value_type: ValueType = Field(default="actual", description="actual | guidance | estimate | proxy")
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description="정량 외 복합/비정형 관측 결과(요약, 보조 지표 등)",
    )
    source_type: SourceChannel = Field(default="broker_report", description="수집 원천 유형")
    source_ref: str = Field(..., min_length=1, description="출처 파일명, 공시번호, 또는 URL")
    evidence_quote: str = Field(..., min_length=1, description="환각 방지용 원문 발췌 근거")
    refresh_cycle: RefreshCycle = Field(default="quarterly", description="갱신 주기")
    next_refresh_at: str = Field(default="", description="다음 권장 수집일 (YYYY-MM-DD)")
    recorded_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        description="캐시 기록 시각 (ISO-8601)",
    )


class CollectorRunRecord(BaseModel):
    """Tier 2 수집 에이전트 실행 이력 (Tier 1 MCP 승격 판단 근거)."""

    model_config = ConfigDict(extra="forbid")

    recorded_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        description="실행 시각 (ISO-8601)",
    )
    ticker: str = Field(..., min_length=1)
    metric_key: str = Field(..., min_length=1)
    source_domain: str = Field(default="unknown", description="수집 도메인 또는 채널 식별자")
    source_ref: str = Field(default="", description="구체적 URL 또는 문서명")
    found: bool = Field(default=False)
    success: bool = Field(default=True)
    error: str | None = Field(default=None)


@dataclass(frozen=True)
class ObservationLookupResult:
    observation: MetricObservation
    staleness_days: int
    is_stale: bool
    is_refresh_due: bool
    previous_observation: MetricObservation | None = None


@dataclass(frozen=True)
class PromotionCandidate:
    source_domain: str
    run_count: int
    success_count: int
    ticker_count: int
    tickers: tuple[str, ...]
    metric_keys: tuple[str, ...]


def observations_file_path(
    ticker: str,
    observations_dir: Path = DEFAULT_OBSERVATIONS_DIR,
) -> Path:
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")
    return observations_dir / f"{safe_ticker}.jsonl"


def record_observation(
    observation: MetricObservation,
    observations_dir: Path = DEFAULT_OBSERVATIONS_DIR,
) -> Path:
    """관측 결과를 종목별 JSONL 캐시에 append 기록한다."""
    if not observation.next_refresh_at:
        observation = observation.model_copy(
            update={
                "next_refresh_at": compute_next_refresh_at(
                    observation.as_of,
                    observation.refresh_cycle,
                )
            }
        )
    path = observations_file_path(observation.ticker, observations_dir=observations_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(observation.model_dump(mode="json"), ensure_ascii=False)
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return path


def load_observations(
    ticker: str,
    *,
    metric_key: str | None = None,
    observations_dir: Path = DEFAULT_OBSERVATIONS_DIR,
) -> list[MetricObservation]:
    """종목별 관측 캐시에서 기록 목록을 로드한다."""
    path = observations_file_path(ticker, observations_dir=observations_dir)
    if not path.exists():
        return []
    records: list[MetricObservation] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        obs = MetricObservation.model_validate_json(line)
        if metric_key and obs.metric_key != metric_key:
            continue
        records.append(obs)
    return records


def get_latest_observation(
    ticker: str,
    metric_key: str,
    *,
    as_of_date: str | date | None = None,
    max_staleness_days: int | None = None,
    observations_dir: Path = DEFAULT_OBSERVATIONS_DIR,
) -> ObservationLookupResult | None:
    """특정 (ticker, metric_key)의 최신 관측치와 신선도/갱신 필요 여부를 반환한다."""
    records = load_observations(ticker, metric_key=metric_key, observations_dir=observations_dir)
    if not records:
        return None

    # as_of 기준 최신(동일 as_of이면 가장 마지막에 기록된 항목) 선택
    latest = max(records, key=lambda r: (r.as_of[:10], r.recorded_at))
    latest_key = (latest.as_of[:10], latest.period.strip())
    prior_candidates = [
        r
        for r in records
        if (r.as_of[:10], r.period.strip()) != latest_key and r.as_of[:10] <= latest.as_of[:10]
    ]
    previous_obs = (
        max(prior_candidates, key=lambda r: (r.as_of[:10], r.recorded_at))
        if prior_candidates
        else None
    )
    ref = _parse_iso_date(as_of_date)
    obs_date = _parse_iso_date(latest.as_of)
    staleness_days = max((ref - obs_date).days, 0)

    limit_days = (
        max_staleness_days
        if max_staleness_days is not None
        else DEFAULT_STALENESS_BY_CYCLE[latest.refresh_cycle]
    )
    is_stale = staleness_days > limit_days

    next_refresh_str = latest.next_refresh_at or compute_next_refresh_at(
        latest.as_of, latest.refresh_cycle
    )
    next_refresh_date = _parse_iso_date(next_refresh_str)
    is_refresh_due = ref >= next_refresh_date or is_stale

    return ObservationLookupResult(
        observation=latest,
        staleness_days=staleness_days,
        is_stale=is_stale,
        is_refresh_due=is_refresh_due,
        previous_observation=previous_obs,
    )


def record_collector_run(
    record: CollectorRunRecord,
    runs_path: Path = DEFAULT_COLLECTOR_RUNS_PATH,
) -> Path:
    """Tier 2 수집 에이전트 실행 이력을 JSONL에 누적 기록한다."""
    runs_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record.model_dump(mode="json"), ensure_ascii=False)
    with runs_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return runs_path


def load_collector_runs(
    runs_path: Path = DEFAULT_COLLECTOR_RUNS_PATH,
) -> list[CollectorRunRecord]:
    if not runs_path.exists():
        return []
    records: list[CollectorRunRecord] = []
    for raw_line in runs_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        records.append(CollectorRunRecord.model_validate_json(line))
    return records


def summarize_promotion_candidates(
    runs_path: Path = DEFAULT_COLLECTOR_RUNS_PATH,
    *,
    min_tickers: int = 2,
    min_runs: int = 5,
) -> list[PromotionCandidate]:
    """Tier 2 수집 로그에서 Tier 1 정식 MCP 승격 후보 도메인을 집계한다."""
    runs = load_collector_runs(runs_path=runs_path)
    grouped: dict[str, dict[str, Any]] = {}
    for rec in runs:
        domain = (rec.source_domain or "unknown").strip().lower()
        if domain in {"", "unknown", "broker_report", "manual"}:
            continue
        bucket = grouped.setdefault(
            domain,
            {"runs": 0, "success": 0, "tickers": set(), "metrics": set()},
        )
        bucket["runs"] += 1
        if rec.success and rec.found:
            bucket["success"] += 1
        bucket["tickers"].add(rec.ticker)
        bucket["metrics"].add(rec.metric_key)

    candidates: list[PromotionCandidate] = []
    for domain, info in grouped.items():
        if len(info["tickers"]) >= min_tickers or info["runs"] >= min_runs:
            candidates.append(
                PromotionCandidate(
                    source_domain=domain,
                    run_count=int(info["runs"]),
                    success_count=int(info["success"]),
                    ticker_count=len(info["tickers"]),
                    tickers=tuple(sorted(info["tickers"])),
                    metric_keys=tuple(sorted(info["metrics"])),
                )
            )
    candidates.sort(key=lambda c: (-c.ticker_count, -c.run_count, c.source_domain))
    return candidates
