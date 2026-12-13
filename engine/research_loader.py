from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from mcp_servers.db_readonly import get_db_path

DEFAULT_RESEARCH_DIR = Path("research")
SUPPORTED_RESEARCH_SUFFIXES = frozenset({".md", ".pdf", ".txt"})

_TICKER_IN_NAME_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2})[-._](0[1-9]|1[0-2])[-._](0[1-9]|[12]\d|3[01])(?!\d)")
_COMPACT_DATE_RE = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")

# DB 미연결/오프라인 환경용 기본 국장(KRX) 종목명 -> 6자리 종목코드 매핑
_FALLBACK_KRX_NAME_TO_TICKER: dict[str, str] = {
    "포스코인터내셔널": "047050",
    "신세계": "004170",
    "OCI홀딩스": "010060",
    "SK하이닉스": "000660",
    "삼성전자": "005930",
    "현대차": "005380",
    "기아": "000270",
    "LG에너지솔루션": "373220",
    "NAVER": "035420",
    "카카오": "035720",
    "HD한국조선해양": "009540",
    "한화에어로스페이스": "012450",
}


@dataclass(frozen=True)
class ResearchFileInfo:
    path: Path
    filename: str
    ticker: str | None
    company_name: str | None
    broker: str | None = None
    report_date: str | None = None

    @property
    def citation(self) -> str:
        if self.broker and self.report_date:
            return f"{self.broker} ({self.report_date})"
        if self.broker:
            return self.broker
        if self.report_date:
            return f"자체리포트 ({self.report_date})"
        return self.filename


def extract_report_date_from_filename(filename: str) -> str | None:
    """파일명에서 YYYY-MM-DD 또는 YYYYMMDD 일자를 추출해 YYYY-MM-DD 형식으로 반환한다."""
    norm = _normalize_text(filename)
    m = _ISO_DATE_RE.search(norm)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = _COMPACT_DATE_RE.search(norm)
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return None


def _normalize_text(text: str) -> str:
    # macOS 파일시스템(NFD)과 일반 UTF-8(NFC) 한글 정규화 통일
    return unicodedata.normalize("NFC", text)


def _load_krx_name_map_from_db(db_path: Path | None = None) -> dict[str, str]:
    target_db = db_path or get_db_path()
    if target_db is None or not target_db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT code, name FROM stocks WHERE length(code) = 6 AND name IS NOT NULL"
            ).fetchall()
            return {_normalize_text(str(name).strip()): str(code).strip() for code, name in rows if str(name).strip()}
        finally:
            conn.close()
    except Exception:
        return {}


def resolve_krx_ticker_from_filename(
    filename: str,
    *,
    db_path: Path | None = None,
    name_map: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """파일명에 포함된 국장 종목명(또는 6자리 종목코드)으로 (ticker, company_name)을 판별한다.

    종목명 매칭은 긴 이름 우선(예: 'OCI홀딩스' > 'OCI', '신세계인터내셔날' > '신세계')으로 수행한다.
    """
    norm_name = _normalize_text(Path(filename).stem)
    norm_lower = norm_name.lower()

    merged_map: dict[str, str] = dict(_FALLBACK_KRX_NAME_TO_TICKER)
    if name_map is not None:
        merged_map.update({_normalize_text(k): v for k, v in name_map.items()})
    else:
        merged_map.update(_load_krx_name_map_from_db(db_path=db_path))

    # 1) 종목명 매칭 (가장 긴 종목명 우선)
    for comp_name in sorted(merged_map.keys(), key=len, reverse=True):
        if len(comp_name) < 2:
            continue
        if comp_name.lower() in norm_lower:
            return merged_map[comp_name], comp_name

    # 2) 파일명에 6자리 종목코드가 직접 포함된 경우
    m = _TICKER_IN_NAME_RE.search(norm_name)
    if m:
        ticker = m.group(1)
        code_to_name = {v: k for k, v in merged_map.items()}
        return ticker, code_to_name.get(ticker)

    return None, None


def parse_research_file_info(
    path: Path,
    *,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    name_map: dict[str, str] | None = None,
    db_path: Path | None = None,
) -> ResearchFileInfo:
    """단일 리서치 파일 경로에서 종목코드·종목명·증권사·발간일을 추출한다.

    지원 구조:
    - research/{종목명}/{증권사명}/{파일명} -> broker=증권사명
    - research/{종목명}/{파일명} -> broker=None (자체/종합 리포트)
    """
    cached_map = name_map
    if cached_map is None:
        cached_map = dict(_FALLBACK_KRX_NAME_TO_TICKER)
        cached_map.update(_load_krx_name_map_from_db(db_path=db_path))

    ticker: str | None = None
    company: str | None = None
    broker: str | None = None

    try:
        rel_parts = path.resolve().relative_to(research_dir.resolve()).parts
    except ValueError:
        rel_parts = (path.name,)

    if len(rel_parts) >= 2:
        ticker, company = resolve_krx_ticker_from_filename(rel_parts[0], name_map=cached_map)
    if len(rel_parts) >= 3:
        broker = _normalize_text(rel_parts[1]).strip() or None
    if ticker is None:
        ticker, company = resolve_krx_ticker_from_filename(path.name, name_map=cached_map)

    report_date = extract_report_date_from_filename(path.name)
    return ResearchFileInfo(
        path=path,
        filename=_normalize_text(path.name),
        ticker=ticker,
        company_name=company,
        broker=broker,
        report_date=report_date,
    )


def discover_research_files(
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    *,
    db_path: Path | None = None,
) -> list[ResearchFileInfo]:
    """research/{종목명}/{증권사명}/ 하위 폴더를 재귀 스캔해 리서치 파일과 메타데이터를 매핑한다."""
    if not research_dir.exists():
        return []

    cached_map = dict(_FALLBACK_KRX_NAME_TO_TICKER)
    cached_map.update(_load_krx_name_map_from_db(db_path=db_path))

    results: list[ResearchFileInfo] = []
    for path in sorted(research_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name.startswith("."):
            continue
        if path.suffix.lower() not in SUPPORTED_RESEARCH_SUFFIXES:
            continue
        results.append(
            parse_research_file_info(path, research_dir=research_dir, name_map=cached_map)
        )
    return results


def find_research_files_for_ticker(
    ticker: str,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
) -> list[Path]:
    """research/ 폴더에서 특정 국장 종목코드에 해당하는 리서치 파일 목록을 반환한다."""
    target = ticker.strip()
    return [
        info.path
        for info in discover_research_files(research_dir=research_dir)
        if info.ticker == target
    ]
