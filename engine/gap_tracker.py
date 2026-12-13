from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger("hr_ax_monitor.gap_tracker")

DEFAULT_DB_GAPS_PATH = Path("logs/db_gaps.jsonl")

GapType = Literal[
    "DB_MISSING",
    "DB_STALE",
    "DB_VALUE_UNEXTRACTED",
    "UNSUPPORTED_QUERY",
    "NO_EXTERNAL_FALLBACK",
]


class DbGapRecord(BaseModel):
    """DB 미보유·노후화·수치 미추출로 외부 조회가 필요했거나 실패한 개선 백로그 항목."""

    model_config = ConfigDict(extra="forbid")

    recorded_at: str = Field(..., description="기록 시각 (ISO-8601)")
    gap_type: GapType = Field(..., description="DB 개선 유형")
    ticker: str = Field(..., description="종목 코드")
    hypothesis_id: str = Field(..., description="대상 가설 ID")
    provider: str = Field(..., description="MCP provider")
    query_key: str = Field(..., description="조회 query_key")
    db_as_of: str | None = Field(default=None, description="DB 내 최신 데이터 기준일")
    staleness_days: int | None = Field(default=None, description="기준일 대비 경과 일수")
    external_source: str | None = Field(default=None, description="보충 조회한 외부 출처")
    external_success: bool = Field(default=False, description="외부 직접 조회 성공 여부")
    improvement_note: str = Field(..., description="DB 수집기/스키마 개선 필요 내용")


def record_db_gap(
    gap: DbGapRecord,
    gaps_path: Path = DEFAULT_DB_GAPS_PATH,
) -> Path:
    """DB 개선 필요 내역을 JSONL 파일에 누적 기록한다."""
    gaps_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(gap.model_dump(mode="json"), ensure_ascii=False)
    with gaps_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    logger.warning(
        "DB gap recorded: type=%s ticker=%s hid=%s key=%s ext_ok=%s note=%s",
        gap.gap_type,
        gap.ticker,
        gap.hypothesis_id,
        gap.query_key,
        gap.external_success,
        gap.improvement_note,
    )
    return gaps_path


def build_db_gap_record(
    *,
    gap_type: GapType,
    ticker: str,
    hypothesis_id: str,
    provider: str,
    query_key: str,
    improvement_note: str,
    db_as_of: str | None = None,
    staleness_days: int | None = None,
    external_source: str | None = None,
    external_success: bool = False,
) -> DbGapRecord:
    return DbGapRecord(
        recorded_at=datetime.now(timezone.utc).isoformat(),
        gap_type=gap_type,
        ticker=ticker,
        hypothesis_id=hypothesis_id,
        provider=provider,
        query_key=query_key,
        db_as_of=db_as_of,
        staleness_days=staleness_days,
        external_source=external_source,
        external_success=external_success,
        improvement_note=improvement_note,
    )


def load_db_gaps(gaps_path: Path = DEFAULT_DB_GAPS_PATH) -> list[DbGapRecord]:
    """기록된 DB 개선 백로그 JSONL을 로드한다."""
    if not gaps_path.exists():
        return []
    records: list[DbGapRecord] = []
    for line in gaps_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        records.append(DbGapRecord.model_validate_json(line))
    return records
