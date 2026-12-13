"""종목별 커스텀 데이터 수집 지침서(specs/{종목명}/sources.md) 파서·렌더러·저장소.

NO_SOURCE로 분류된 투자 가설에 대해 유저와 모델이 리서치로 확정한 수집 방법(지침서)을
종목 스펙 폴더 하단 `specs/{종목명}/sources.md`에 사람이 읽기/편집하기 쉬운 표준 마크다운으로 관리한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.spec_markdown import DEFAULT_SPECS_DIR, ticker_spec_dir
from engine.storage import _atomic_write_text

GuideStatus = Literal["ACTIVE", "INACTIVE"]
GuideTier = Literal["collector_agent", "mcp"]
RefreshCycle = Literal["daily", "weekly", "monthly", "quarterly"]
ValueType = Literal["actual", "guidance", "estimate", "proxy"]
SourceChannel = Literal["broker_report", "dart", "ir_pdf", "web", "mcp_api", "manual"]

SOURCES_FILENAME = "sources.md"

DEFAULT_STALENESS_BY_CYCLE: dict[RefreshCycle, int] = {
    "daily": 7,
    "weekly": 14,
    "monthly": 45,
    "quarterly": 120,
}

_HEADING_RE = re.compile(
    r"^###\s+\[(?P<status>[A-Z_]+)\]\s+(?P<name>.+?)\s+\(`?(?P<qkey>[a-zA-Z0-9_:-]+)`?\)\s*$"
)
_FIELD_RE = re.compile(r"^-\s+\*\*(?P<label>[^*]+)\*\*\s*:\s*(?P<value>.*)$")
_REFRESH_RE = re.compile(
    r"^`?(?P<cycle>daily|weekly|monthly|quarterly)`?(?:\s*\([^0-9]*(?P<days>\d+)[^)]*\))?$",
    re.IGNORECASE,
)


class CollectionGuideParseError(ValueError):
    """specs/{종목명}/sources.md 파싱 실패 시 query_key와 라인 번호를 담아 반환하는 예외."""

    def __init__(
        self,
        message: str,
        *,
        line_no: int | None = None,
        query_key: str | None = None,
    ) -> None:
        loc_parts: list[str] = []
        if line_no is not None:
            loc_parts.append(f"line {line_no}")
        if query_key:
            loc_parts.append(f"query_key={query_key}")
        prefix = f"[{', '.join(loc_parts)}] " if loc_parts else ""
        super().__init__(f"{prefix}{message}")
        self.line_no = line_no
        self.query_key = query_key


class CollectionGuide(BaseModel):
    """단일 커스텀 지표의 수집 지침 정의."""

    model_config = ConfigDict(extra="forbid")

    query_key: str = Field(..., min_length=1, description="룰 source.query_key와 매핑되는 고유 키")
    ticker: str = Field(..., min_length=1, description="6자리 종목코드")
    name: str = Field(..., min_length=1, description="사람이 읽는 지표 명칭")
    hypothesis_id: str = Field(default="", description="연결된 가설 ID (참고용)")
    tier: GuideTier = Field(default="collector_agent", description="수집 계층 (collector_agent | mcp)")
    status: GuideStatus = Field(default="ACTIVE", description="활성 여부 (ACTIVE | INACTIVE)")
    refresh_cycle: RefreshCycle = Field(default="quarterly", description="수집 갱신 주기")
    max_staleness_days: int = Field(default=120, ge=1, description="캐시 최대 허용 신선도(일)")
    unit: str = Field(default="", description="관측 수치 단위 (예: %, USD/ton, 원/kWh)")
    value_type: ValueType = Field(default="actual", description="수집 대상 값 성격 (actual | guidance | estimate | proxy)")
    preferred_sources: list[SourceChannel] = Field(
        default_factory=lambda: ["broker_report", "dart"],
        description="우선 탐색할 출처 채널 순서",
    )
    search_keywords: list[str] = Field(
        default_factory=list,
        description="문서/웹 탐색 시 활용할 핵심 키워드",
    )
    reference_urls: list[str] = Field(
        default_factory=list,
        description="참고할 공식 IR·통계 사이트 URL 또는 도메인",
    )
    instructions: str = Field(..., min_length=1, description="수집 에이전트가 따를 구체적 추출 지침")

    @field_validator("query_key", "ticker", "name", "instructions")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("must not be empty")
        return s

    @field_validator("search_keywords", "reference_urls", mode="before")
    @classmethod
    def _clean_str_list(cls, v: object) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [item.strip() for item in v.split(",") if item.strip()]
        if isinstance(v, list):
            return [str(item).strip() for item in v if str(item).strip()]
        return []


@dataclass(frozen=True)
class CollectionGuideMetadata:
    ticker: str
    company: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class ParsedCollectionGuidesDocument:
    metadata: CollectionGuideMetadata
    guides: list[CollectionGuide]


def _strip_backticks(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`"):
        return s[1:-1].strip()
    return s


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", "", label.strip())


def _parse_csv_backticks(raw: str) -> list[str]:
    text = raw.strip()
    if not text or text.lower() in {"none", "없음", "-"}:
        return []
    return [_strip_backticks(part) for part in text.split(",") if _strip_backticks(part)]


def collection_guides_file_path(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """종목별 수집 지침서 파일 경로: specs/{종목명}/sources.md"""
    return (
        ticker_spec_dir(ticker, specs_dir=specs_dir, company=company, register=register)
        / SOURCES_FILENAME
    )


def render_collection_guides_markdown(
    ticker: str,
    guides: list[CollectionGuide],
    *,
    company: str = "",
    updated_at: str | None = None,
) -> str:
    """CollectionGuide 목록을 표준 마크다운(specs/{종목명}/sources.md)으로 렌더링한다."""
    safe_ticker = ticker.strip()
    updated = (updated_at or date.today().isoformat()).strip()

    lines: list[str] = [
        "---",
        f"ticker: {safe_ticker}",
    ]
    if company.strip():
        lines.append(f"company: {company.strip()}")
    lines.extend(
        [
            f"updated_at: {updated}",
            "---",
            "",
            f"# {safe_ticker} 커스텀 데이터 수집 지침서",
            "",
        ]
    )

    if not guides:
        lines.append("_등록된 커스텀 수집 지침이 없습니다._")
        lines.append("")
        return "\n".join(lines)

    for guide in guides:
        sources_str = ", ".join(f"`{s}`" for s in guide.preferred_sources) or "`broker_report`"
        keywords_str = ", ".join(f"`{k}`" for k in guide.search_keywords) if guide.search_keywords else "없음"
        urls_str = ", ".join(f"`{u}`" for u in guide.reference_urls) if guide.reference_urls else "없음"
        unit_display = f"`{guide.unit}`" if guide.unit else "`none`"

        lines.append(f"### [{guide.status}] {guide.name} (`{guide.query_key}`)")
        if guide.hypothesis_id:
            lines.append(f"- **연결 가설**: `{guide.hypothesis_id}`")
        lines.append(f"- **수집 계층**: `{guide.tier}`")
        lines.append(
            f"- **갱신 주기**: `{guide.refresh_cycle}` (허용 신선도: `{guide.max_staleness_days}`일)"
        )
        lines.append(f"- **단위 / 값 유형**: {unit_display} | `{guide.value_type}`")
        lines.append(f"- **우선 출처**: {sources_str}")
        lines.append(f"- **탐색 키워드**: {keywords_str}")
        lines.append(f"- **참고 URL**: {urls_str}")
        lines.append("- **수집 지침**:")
        for inst_line in guide.instructions.splitlines():
            lines.append(f"  > {inst_line}" if inst_line.strip() else "  >")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _parse_frontmatter(lines: list[str]) -> tuple[dict[str, str], int]:
    if not lines or lines[0].strip() != "---":
        return {}, 0
    meta: dict[str, str] = {}
    for idx in range(1, len(lines)):
        line = lines[idx].strip()
        if line == "---":
            return meta, idx + 1
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    raise CollectionGuideParseError("YAML frontmatter가 닫히지 않았습니다('---' 누락).", line_no=1)


def parse_collection_guides_markdown(markdown_text: str) -> ParsedCollectionGuidesDocument:
    """specs/{종목명}/sources.md 문자열을 파싱해 CollectionGuide 목록으로 변환한다."""
    raw_lines = markdown_text.splitlines()
    fm, start_idx = _parse_frontmatter(raw_lines)

    ticker = fm.get("ticker", "").strip()
    if not ticker:
        for line in raw_lines[start_idx:]:
            m = re.match(r"^#\s+([0-9A-Za-z_-]+)\s+", line.strip())
            if m:
                ticker = m.group(1).strip()
                break
    if not ticker:
        raise CollectionGuideParseError("문서에서 종목코드(ticker)를 찾을 수 없습니다.", line_no=1)

    metadata = CollectionGuideMetadata(
        ticker=ticker,
        company=fm.get("company", "").strip(),
        updated_at=fm.get("updated_at", "").strip(),
    )

    sections: list[tuple[int, str, str, str, list[tuple[int, str]]]] = []
    current: tuple[int, str, str, str, list[tuple[int, str]]] | None = None

    for idx in range(start_idx, len(raw_lines)):
        line_no = idx + 1
        line = raw_lines[idx]
        m = _HEADING_RE.match(line.strip())
        if m:
            if current is not None:
                sections.append(current)
            current = (
                line_no,
                m.group("status").strip(),
                m.group("name").strip(),
                m.group("qkey").strip(),
                [],
            )
            continue
        if current is not None:
            current[4].append((line_no, line))

    if current is not None:
        sections.append(current)

    guides: list[CollectionGuide] = []
    seen_keys: set[str] = set()

    for head_line_no, status_raw, name, query_key, body_lines in sections:
        if query_key in seen_keys:
            raise CollectionGuideParseError(
                f"중복된 query_key가 발견되었습니다: '{query_key}'",
                line_no=head_line_no,
                query_key=query_key,
            )
        seen_keys.add(query_key)

        if status_raw not in {"ACTIVE", "INACTIVE"}:
            raise CollectionGuideParseError(
                f"지원하지 않는 지침 상태입니다: '{status_raw}' (ACTIVE | INACTIVE)",
                line_no=head_line_no,
                query_key=query_key,
            )

        fields: dict[str, tuple[int, str]] = {}
        instruction_lines: list[str] = []
        in_instructions = False

        for line_no, raw_line in body_lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            fm_match = _FIELD_RE.match(stripped)
            if fm_match:
                label = _normalize_label(fm_match.group("label"))
                val = fm_match.group("value").strip()
                in_instructions = label == "수집지침"
                if in_instructions and val:
                    instruction_lines.append(val)
                else:
                    fields[label] = (line_no, val)
                continue
            if in_instructions and stripped.startswith(">"):
                instruction_lines.append(stripped[1:].strip())

        hypothesis_id = _strip_backticks(fields.get("연결가설", (head_line_no, ""))[1])
        tier_raw = _strip_backticks(fields.get("수집계층", (head_line_no, "collector_agent"))[1]) or "collector_agent"

        refresh_line_no, refresh_raw = fields.get("갱신주기", (head_line_no, "quarterly"))
        rm = _REFRESH_RE.match(refresh_raw.strip())
        if not rm:
            raise CollectionGuideParseError(
                f"갱신 주기 형식이 올바르지 않습니다: '{refresh_raw}'",
                line_no=refresh_line_no,
                query_key=query_key,
            )
        refresh_cycle: RefreshCycle = rm.group("cycle").lower()  # type: ignore[assignment]
        max_staleness = (
            int(rm.group("days"))
            if rm.group("days")
            else DEFAULT_STALENESS_BY_CYCLE[refresh_cycle]
        )

        unit_type_raw = fields.get("단위/값유형", (head_line_no, "none | actual"))[1]
        if "|" in unit_type_raw:
            u_part, vt_part = [p.strip() for p in unit_type_raw.split("|", 1)]
        else:
            u_part, vt_part = unit_type_raw.strip(), "actual"
        unit = _strip_backticks(u_part)
        if unit.lower() == "none":
            unit = ""
        value_type = _strip_backticks(vt_part) or "actual"

        preferred_sources = _parse_csv_backticks(fields.get("우선출처", (head_line_no, "broker_report, dart"))[1])
        if not preferred_sources:
            preferred_sources = ["broker_report", "dart"]
        search_keywords = _parse_csv_backticks(fields.get("탐색키워드", (head_line_no, ""))[1])
        reference_urls = _parse_csv_backticks(fields.get("참고URL", (head_line_no, ""))[1])

        instructions = "\n".join(instruction_lines).strip()
        if not instructions:
            raise CollectionGuideParseError(
                "'수집 지침' 본문이 비어 있습니다.",
                line_no=head_line_no,
                query_key=query_key,
            )

        try:
            guide = CollectionGuide(
                query_key=query_key,
                ticker=ticker,
                name=name,
                hypothesis_id=hypothesis_id,
                tier=tier_raw,  # type: ignore[arg-type]
                status=status_raw,  # type: ignore[arg-type]
                refresh_cycle=refresh_cycle,
                max_staleness_days=max_staleness,
                unit=unit,
                value_type=value_type,  # type: ignore[arg-type]
                preferred_sources=preferred_sources,  # type: ignore[arg-type]
                search_keywords=search_keywords,
                reference_urls=reference_urls,
                instructions=instructions,
            )
        except Exception as exc:
            raise CollectionGuideParseError(
                f"수집 지침 스키마 검증 실패: {exc}",
                line_no=head_line_no,
                query_key=query_key,
            ) from exc

        guides.append(guide)

    return ParsedCollectionGuidesDocument(metadata=metadata, guides=guides)


def load_collection_guides(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
) -> list[CollectionGuide]:
    """specs/{종목명}/sources.md에서 종목의 수집 지침 목록을 로드한다. 파일이 없으면 빈 리스트."""
    path = collection_guides_file_path(ticker, specs_dir=specs_dir, company=company, register=False)
    if not path.exists():
        return []
    parsed = parse_collection_guides_markdown(path.read_text(encoding="utf-8"))
    return parsed.guides


def get_collection_guide(
    ticker: str,
    query_key: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
) -> CollectionGuide | None:
    """특정 종목의 query_key에 해당하는 수집 지침을 조회한다."""
    safe_key = query_key.strip()
    if not safe_key:
        return None
    for guide in load_collection_guides(ticker, specs_dir=specs_dir, company=company):
        if guide.query_key == safe_key:
            return guide
    return None


def save_collection_guides(
    ticker: str,
    guides: list[CollectionGuide],
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    updated_at: str | None = None,
) -> Path:
    """specs/{종목명}/sources.md에 수집 지침 목록을 atomic write로 저장한다."""
    path = collection_guides_file_path(ticker, specs_dir=specs_dir, company=company, register=True)
    rendered = render_collection_guides_markdown(
        ticker,
        guides,
        company=company,
        updated_at=updated_at,
    )
    _atomic_write_text(path, rendered)
    return path


def upsert_collection_guide(
    ticker: str,
    guide: CollectionGuide,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    updated_at: str | None = None,
) -> Path:
    """query_key 기준으로 기존 수집 지침을 갱신하거나 신규 추가한다."""
    existing = load_collection_guides(ticker, specs_dir=specs_dir, company=company)
    replaced = False
    updated_list: list[CollectionGuide] = []
    for item in existing:
        if item.query_key == guide.query_key:
            updated_list.append(guide)
            replaced = True
        else:
            updated_list.append(item)
    if not replaced:
        updated_list.append(guide)
    return save_collection_guides(
        ticker,
        updated_list,
        specs_dir=specs_dir,
        company=company,
        updated_at=updated_at,
    )
