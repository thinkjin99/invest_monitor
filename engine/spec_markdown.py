from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from engine.research_loader import resolve_krx_ticker_from_filename
from engine.schemas import (
    VALID_NUMERIC_OPERATORS,
    VALID_TARGET_TYPES,
    AssumptionRule,
    AssumptionRuleSet,
)
from engine.storage import _atomic_write_text, next_versioned_path

DEFAULT_SPECS_DIR = Path("specs")
TICKER_MAP_FILENAME = "tickers.json"

_HEADING_RE = re.compile(
    r"^###\s+\[(?P<status>[A-Z_]+)\]\s+(?P<name>.+?)\s+\(`?(?P<hid>[a-zA-Z0-9_-]+)`?\)\s*$"
)
_FIELD_RE = re.compile(r"^-\s+\*\*(?P<label>[^*]+)\*\*\s*:\s*(?P<value>.*)$")
_NUMERIC_EXPR_RE = re.compile(
    r"^(?P<op><=|>=|==|<|>)\s*(?P<val>-?\d+(?:\.\d+)?)(?:\s+(?P<unit>.+))?$"
)
_SUB_METRIC_RE = re.compile(
    r"^(?P<metric>[A-Za-z0-9_]+)\s*(?P<op><=|>=|==|<|>)\s*(?P<val>-?\d+(?:\.\d+)?)(?:\s+(?P<unit>.+))?$"
)
_REPORT_CITE_RE = re.compile(
    r"^(?P<broker>.*?)\s*\((?P<date>20\d{2}-\d{2}-\d{2})\)\s*$"
)
_ONLY_DATE_RE = re.compile(r"^(20\d{2}-\d{2}-\d{2})$")
_CONSENSUS_RATIO_RE = re.compile(r"`?(?P<agree>\d+)\s*/\s*(?P<active>\d+)`?")
_VALUES_LIST_RE = re.compile(r"values\s*=\s*`?\[(?P<vals>[^\]]*)\]`?", re.IGNORECASE)


class SpecMarkdownParseError(ValueError):
    """specs/{ticker}.md 파싱 실패 시 가설 ID와 라인 번호를 담아 반환하는 예외."""

    def __init__(
        self,
        message: str,
        *,
        line_no: int | None = None,
        hypothesis_id: str | None = None,
    ) -> None:
        loc_parts: list[str] = []
        if line_no is not None:
            loc_parts.append(f"line {line_no}")
        if hypothesis_id:
            loc_parts.append(f"hypothesis_id={hypothesis_id}")
        prefix = f"[{', '.join(loc_parts)}] " if loc_parts else ""
        super().__init__(f"{prefix}{message}")
        self.line_no = line_no
        self.hypothesis_id = hypothesis_id


@dataclass(frozen=True)
class SpecMetadata:
    ticker: str
    company: str = ""
    source_note: str = ""
    updated_at: str = ""
    scope: str = ""
    broker: str = ""
    latest_report_date: str = ""
    active_window_days: int | None = None
    active_broker_count: int | None = None
    consensus_threshold: float | None = None


@dataclass(frozen=True)
class ParsedSpecDocument:
    metadata: SpecMetadata
    rule_set: AssumptionRuleSet


def _strip_backticks(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`"):
        return s[1:-1].strip()
    return s


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", "", label.strip())


def format_condition_line(rule: AssumptionRule) -> str:
    """AssumptionRule의 execution_mode 및 condition을 1줄 표준 문자열로 직렬화한다."""
    if rule.execution_mode == "AGENT":
        return "AGENT_METHOD"

    cond = rule.condition or {}
    if not cond:
        return "NONE"

    eval_mode = str(cond.get("eval_mode", "")).strip().upper()
    if eval_mode == "NUMERIC":
        op = str(cond.get("operator", "")).strip()
        target = cond.get("target_value")
        unit = str(cond.get("unit", "")).strip()
        if not op or target is None:
            return "NONE"
        val_str = f"{float(target)}"
        core = f"{op} {val_str} {unit}".strip()
        parts = ["NUMERIC", core]
        if cond.get("lag_months") is not None:
            parts.append(f"lag_months={int(cond['lag_months'])}")
        target_type = str(cond.get("target_type", "")).strip().upper()
        if target_type == "TARGET":
            parts.append("target_type=TARGET")
        sub = cond.get("sub_metric")
        if isinstance(sub, dict) and sub.get("metric") and sub.get("operator") and sub.get("target_value") is not None:
            sub_unit = str(sub.get("unit", "")).strip()
            sub_expr = f"{sub['metric']}{sub['operator']}{float(sub['target_value'])}"
            if sub_unit:
                sub_expr = f"{sub_expr} {sub_unit}"
            parts.append(f"sub_metric={sub_expr}")
        return " | ".join(parts)

    if eval_mode == "EVENT":
        kws = [str(k).strip() for k in cond.get("keywords", []) if str(k).strip()]
        if not kws:
            return "NONE"
        return f"EVENT | keywords={', '.join(kws)}"

    return "NONE"


def parse_condition_line(
    raw_value: str,
    *,
    line_no: int | None = None,
    hypothesis_id: str | None = None,
) -> dict[str, Any]:
    """정형 조건 1줄 문자열을 JSON condition dict로 결정론적 파싱한다."""
    cleaned = _strip_backticks(raw_value)
    if not cleaned or cleaned.upper() in {"NONE", "AGENT_METHOD"}:
        return {}

    parts = [p.strip() for p in cleaned.split("|") if p.strip()]
    if not parts:
        return {}

    mode = parts[0].upper()
    if mode == "NUMERIC":
        if len(parts) < 2:
            raise SpecMarkdownParseError(
                f"NUMERIC 조건에 연산자/임계치가 누락되었습니다: '{cleaned}'",
                line_no=line_no,
                hypothesis_id=hypothesis_id,
            )
        m = _NUMERIC_EXPR_RE.match(parts[1])
        if not m or m.group("op") not in VALID_NUMERIC_OPERATORS:
            raise SpecMarkdownParseError(
                f"NUMERIC 조건 식을 해석할 수 없습니다: '{parts[1]}'",
                line_no=line_no,
                hypothesis_id=hypothesis_id,
            )
        cond: dict[str, Any] = {
            "eval_mode": "NUMERIC",
            "operator": m.group("op"),
            "target_value": float(m.group("val")),
            "unit": (m.group("unit") or "").strip(),
        }
        for extra in parts[2:]:
            if "=" not in extra:
                raise SpecMarkdownParseError(
                    f"NUMERIC 보조 옵션은 key=value 형식이어야 합니다: '{extra}'",
                    line_no=line_no,
                    hypothesis_id=hypothesis_id,
                )
            k, v = extra.split("=", 1)
            key = k.strip()
            val = v.strip()
            if key == "lag_months":
                try:
                    cond["lag_months"] = int(val)
                except ValueError as exc:
                    raise SpecMarkdownParseError(
                        f"lag_months는 정수여야 합니다: '{val}'",
                        line_no=line_no,
                        hypothesis_id=hypothesis_id,
                    ) from exc
            elif key == "target_type":
                tt = val.upper()
                if tt not in VALID_TARGET_TYPES:
                    raise SpecMarkdownParseError(
                        f"target_type은 FLOOR 또는 TARGET이어야 합니다: '{val}'",
                        line_no=line_no,
                        hypothesis_id=hypothesis_id,
                    )
                if tt == "TARGET":
                    cond["target_type"] = "TARGET"
            elif key == "sub_metric":
                sm = _SUB_METRIC_RE.match(val)
                if not sm or sm.group("op") not in VALID_NUMERIC_OPERATORS:
                    raise SpecMarkdownParseError(
                        f"sub_metric 형식을 해석할 수 없습니다: '{val}'",
                        line_no=line_no,
                        hypothesis_id=hypothesis_id,
                    )
                cond["sub_metric"] = {
                    "metric": sm.group("metric"),
                    "operator": sm.group("op"),
                    "target_value": float(sm.group("val")),
                    "unit": (sm.group("unit") or "").strip(),
                }
            else:
                raise SpecMarkdownParseError(
                    f"지원하지 않는 NUMERIC 보조 옵션입니다: '{key}'",
                    line_no=line_no,
                    hypothesis_id=hypothesis_id,
                )
        return cond

    if mode == "EVENT":
        if len(parts) < 2 or not parts[1].lower().startswith("keywords="):
            raise SpecMarkdownParseError(
                f"EVENT 조건은 'EVENT | keywords=...' 형식이어야 합니다: '{cleaned}'",
                line_no=line_no,
                hypothesis_id=hypothesis_id,
            )
        kw_raw = parts[1].split("=", 1)[1]
        keywords = [k.strip() for k in kw_raw.split(",") if k.strip()]
        return {"eval_mode": "EVENT", "keywords": keywords}

    raise SpecMarkdownParseError(
        f"지원하지 않는 정형 조건 유형입니다: '{mode}' (허용: NUMERIC, EVENT, AGENT_METHOD, NONE)",
        line_no=line_no,
        hypothesis_id=hypothesis_id,
    )


def format_consensus_line(rule: AssumptionRule) -> str | None:
    """최종 룰의 컨센서스 메타데이터를 1줄 표준 문자열로 직렬화한다."""
    parts: list[str] = []
    if rule.consensus_count is not None and rule.active_broker_count:
        pct = (rule.consensus_count / rule.active_broker_count) * 100.0
        parts.append(f"`{rule.consensus_count}/{rule.active_broker_count}` ({pct:.1f}%)")
    if rule.broker_values:
        vals_str = ", ".join(str(float(v)) for v in rule.broker_values)
        parts.append(f"values=`[{vals_str}]`")
    if rule.source_brokers:
        parts.append(", ".join(s.strip() for s in rule.source_brokers if s.strip()))
    if not parts:
        return None
    return " | ".join(parts)


def parse_consensus_line(
    raw_value: str,
) -> tuple[int | None, int | None, list[float], list[str]]:
    """컨센서스 1줄 문자열을 (consensus_count, active_broker_count, broker_values, source_brokers)로 파싱한다."""
    consensus_count: int | None = None
    active_broker_count: int | None = None
    broker_values: list[float] = []
    source_brokers: list[str] = []

    parts = [p.strip() for p in raw_value.split("|") if p.strip()]
    for part in parts:
        vm = _VALUES_LIST_RE.search(part)
        if vm:
            raw_vals = vm.group("vals").strip()
            if raw_vals:
                for token in raw_vals.split(","):
                    t = token.strip()
                    if t:
                        broker_values.append(float(t))
            continue
        rm = _CONSENSUS_RATIO_RE.search(part)
        if rm and consensus_count is None and ("/" in part) and ("(" in part or part.startswith("`") or part[0].isdigit()):
            consensus_count = int(rm.group("agree"))
            active_broker_count = int(rm.group("active"))
            continue
        source_brokers.extend([b.strip() for b in part.split(",") if b.strip()])

    return consensus_count, active_broker_count, broker_values, source_brokers


def render_spec_markdown(
    rules: list[AssumptionRule],
    *,
    ticker: str,
    company: str = "",
    source_note: str = "",
    updated_at: str | None = None,
    scope: str = "",
    broker: str = "",
    latest_report_date: str = "",
    active_window_days: int | None = None,
    active_broker_count: int | None = None,
    consensus_threshold: float | None = None,
) -> str:
    """AssumptionRule 목록을 100% 규격화된 표준 Spec Markdown 문자열로 렌더링한다."""
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")
    upd = updated_at or date.today().isoformat()

    lines: list[str] = [
        "---",
        f"ticker: {safe_ticker}",
        f"company: {company}",
    ]
    if scope:
        lines.append(f"scope: {scope}")
    if broker:
        lines.append(f"broker: {broker}")
    if latest_report_date:
        lines.append(f"latest_report_date: {latest_report_date}")
    if active_window_days is not None:
        lines.append(f"active_window_days: {active_window_days}")
    if active_broker_count is not None:
        lines.append(f"active_broker_count: {active_broker_count}")
    if consensus_threshold is not None:
        lines.append(f"consensus_threshold: {consensus_threshold}")
    lines.extend(
        [
            f"source_note: {source_note}",
            f"updated_at: {upd}",
            "---",
            "",
        ]
    )
    if scope == "broker" and broker:
        lines.append(f"# {safe_ticker} 모니터링 가정 명세 ({broker})")
    elif scope == "final":
        lines.append(f"# {safe_ticker} 모니터링 가정 명세 (최종 컨센서스)")
    else:
        lines.append(f"# {safe_ticker} 모니터링 가정 명세")

    for rule in rules:
        provider = str(rule.source.get("provider", "none")).strip() or "none"
        query_key = str(rule.source.get("query_key", "none")).strip() or "none"
        cond_str = format_condition_line(rule)
        asset_str = rule.asset_name.strip() or rule.name
        method_str = rule.monitoring_method.strip() or rule.monitoring_context

        lines.extend(
            [
                "",
                f"### [{rule.status}] {rule.name} (`{rule.hypothesis_id}`)",
                f"- **자산 / 대상**: {asset_str}",
                f"- **부문 / 종류**: {rule.segment} | `{rule.type}`",
                f"- **영향 / 중요도**: `{rule.polarity}` / `{rule.severity}`",
                f"- **실행 방식**: `{rule.execution_mode}`",
                f"- **데이터 출처**: `{provider}` : `{query_key}`",
                f"- **유효 기한**: `{rule.deadline}`",
                f"- **맥락**: {rule.monitoring_context}",
                f"- **모니터링 방법**: {method_str}",
                f"- **정형 조건**: `{cond_str}`",
            ]
        )
        if rule.source_broker.strip() or rule.source_date.strip():
            broker_s = rule.source_broker.strip()
            date_s = rule.source_date.strip()
            if broker_s and date_s:
                cite_str = f"{broker_s} ({date_s})"
            elif broker_s:
                cite_str = broker_s
            else:
                cite_str = date_s
            lines.append(f"- **근거 리포트**: {cite_str}")
        consensus_line = format_consensus_line(rule)
        if consensus_line:
            lines.append(f"- **컨센서스**: {consensus_line}")
        if rule.manual_lock or scope == "final":
            lines.append(f"- **수동 잠금**: `{'true' if rule.manual_lock else 'false'}`")
        lines.append("- **근거 원문**:")
        for qline in rule.evidence_quote.splitlines() or [""]:
            lines.append(f"  > {qline}")

    return "\n".join(lines) + "\n"


def parse_spec_markdown(markdown_text: str) -> ParsedSpecDocument:
    """표준 specs/{ticker}.md 마크다운을 결정론적으로 파싱해 ParsedSpecDocument로 반환한다."""
    lines = markdown_text.splitlines()
    idx = 0
    total = len(lines)

    # 1. YAML frontmatter 파싱
    meta_dict: dict[str, str] = {}
    while idx < total and not lines[idx].strip():
        idx += 1

    if idx < total and lines[idx].strip() == "---":
        idx += 1
        while idx < total and lines[idx].strip() != "---":
            line = lines[idx].strip()
            if line and ":" in line:
                k, v = line.split(":", 1)
                meta_dict[k.strip()] = v.strip()
            idx += 1
        if idx >= total:
            raise SpecMarkdownParseError("YAML frontmatter가 닫히지 않았습니다 ('---' 누락).", line_no=1)
        idx += 1

    ticker = meta_dict.get("ticker", "").strip()
    if not ticker:
        raise SpecMarkdownParseError("frontmatter에 'ticker' 필드가 누락되었습니다.", line_no=1)

    def _opt_int(val: str) -> int | None:
        s = val.strip()
        return int(s) if s else None

    def _opt_float(val: str) -> float | None:
        s = val.strip()
        return float(s) if s else None

    metadata = SpecMetadata(
        ticker=ticker,
        company=meta_dict.get("company", ""),
        source_note=meta_dict.get("source_note", ""),
        updated_at=meta_dict.get("updated_at", ""),
        scope=meta_dict.get("scope", ""),
        broker=meta_dict.get("broker", ""),
        latest_report_date=meta_dict.get("latest_report_date", ""),
        active_window_days=_opt_int(meta_dict.get("active_window_days", "")),
        active_broker_count=_opt_int(meta_dict.get("active_broker_count", "")),
        consensus_threshold=_opt_float(meta_dict.get("consensus_threshold", "")),
    )

    # 2. 가설 섹션(### [STATUS] Name (`hypothesis_id`)) 분리 및 파싱
    sections: list[tuple[int, str, str, str, list[tuple[int, str]]]] = []
    current_header: tuple[int, str, str, str] | None = None
    current_body: list[tuple[int, str]] = []

    for line_no_zero in range(idx, total):
        raw_line = lines[line_no_zero]
        stripped = raw_line.strip()
        if stripped.startswith("### "):
            if current_header is not None:
                sections.append((*current_header, current_body))
            m = _HEADING_RE.match(stripped)
            if not m:
                raise SpecMarkdownParseError(
                    f"가설 제목 형식이 규격과 다릅니다: '{stripped}' (기대: ### [STATUS] 명칭 (`hypothesis_id`))",
                    line_no=line_no_zero + 1,
                )
            current_header = (
                line_no_zero + 1,
                m.group("status").strip(),
                m.group("name").strip(),
                m.group("hid").strip(),
            )
            current_body = []
        elif current_header is not None:
            current_body.append((line_no_zero + 1, raw_line))

    if current_header is not None:
        sections.append((*current_header, current_body))

    rules: list[AssumptionRule] = []
    for head_line_no, status, name, hid, body in sections:
        fields: dict[str, tuple[int, str]] = {}
        evidence_lines: list[str] = []
        in_evidence = False

        for line_no, raw_line in body:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith(">"):
                evidence_lines.append(stripped[1:].strip())
                in_evidence = True
                continue
            fm = _FIELD_RE.match(stripped)
            if fm:
                in_evidence = False
                norm_label = _normalize_label(fm.group("label"))
                val = fm.group("value").strip()
                if norm_label == "근거원문":
                    in_evidence = True
                    if val:
                        evidence_lines.append(val.lstrip("> ").strip())
                else:
                    fields[norm_label] = (line_no, val)
            elif in_evidence:
                evidence_lines.append(stripped)

        def _req(label_key: str) -> tuple[int, str]:
            if label_key not in fields:
                raise SpecMarkdownParseError(
                    f"필수 항목 '{label_key}'이(가) 누락되었습니다.",
                    line_no=head_line_no,
                    hypothesis_id=hid,
                )
            return fields[label_key]

        _, asset_raw = _req("자산/대상")
        seg_line, seg_type_raw = _req("부문/종류")
        pol_line, pol_sev_raw = _req("영향/중요도")
        _, exec_raw = _req("실행방식")
        src_line, src_raw = _req("데이터출처")
        _, deadline_raw = _req("유효기한")
        _, context_raw = _req("맥락")
        _, method_raw = _req("모니터링방법")
        cond_line, cond_raw = _req("정형조건")

        # 부문 / 종류
        if "|" not in seg_type_raw:
            raise SpecMarkdownParseError(
                f"'부문 / 종류'는 '부문 | `종류`' 형식이어야 합니다: '{seg_type_raw}'",
                line_no=seg_line,
                hypothesis_id=hid,
            )
        seg_part, type_part = seg_type_raw.split("|", 1)
        segment = seg_part.strip()
        rule_type = _strip_backticks(type_part)

        # 영향 / 중요도
        if "/" not in pol_sev_raw:
            raise SpecMarkdownParseError(
                f"'영향 / 중요도'는 '`GOOD|BAD` / `HIGH|MEDIUM|LOW`' 형식이어야 합니다: '{pol_sev_raw}'",
                line_no=pol_line,
                hypothesis_id=hid,
            )
        pol_part, sev_part = pol_sev_raw.split("/", 1)
        polarity = _strip_backticks(pol_part).upper()
        severity = _strip_backticks(sev_part).upper()

        # 실행 방식
        execution_mode = _strip_backticks(exec_raw).upper()

        # 데이터 출처
        if ":" in src_raw:
            prov_part, qk_part = src_raw.split(":", 1)
            provider = _strip_backticks(prov_part)
            query_key = _strip_backticks(qk_part)
        else:
            cleaned_src = _strip_backticks(src_raw)
            if cleaned_src.lower() == "none":
                provider, query_key = "none", "none"
            else:
                raise SpecMarkdownParseError(
                    f"'데이터 출처'는 '`provider` : `query_key`' 형식이어야 합니다: '{src_raw}'",
                    line_no=src_line,
                    hypothesis_id=hid,
                )

        # 정형 조건
        condition = parse_condition_line(
            cond_raw,
            line_no=cond_line,
            hypothesis_id=hid,
        )

        # 근거 리포트 (선택: 증권사 및 발간일)
        source_broker = ""
        source_date = ""
        if "근거리포트" in fields:
            _, report_raw = fields["근거리포트"]
            cleaned_rep = _strip_backticks(report_raw)
            rm = _REPORT_CITE_RE.match(cleaned_rep)
            if rm:
                source_broker = rm.group("broker").strip()
                source_date = rm.group("date").strip()
            elif _ONLY_DATE_RE.match(cleaned_rep):
                source_date = cleaned_rep
            else:
                source_broker = cleaned_rep

        # 컨센서스 메타 (선택: 최종 컨센서스 룰)
        consensus_count: int | None = None
        active_broker_count: int | None = None
        broker_values: list[float] = []
        source_brokers: list[str] = []
        if "컨센서스" in fields:
            _, cons_raw = fields["컨센서스"]
            (
                consensus_count,
                active_broker_count,
                broker_values,
                source_brokers,
            ) = parse_consensus_line(cons_raw)

        # 수동 잠금 (선택: final.md 수동 편집 보호)
        manual_lock = False
        if "수동잠금" in fields:
            _, lock_raw = fields["수동잠금"]
            manual_lock = _strip_backticks(lock_raw).lower() in {"true", "yes", "1", "locked"}

        # 근거 원문
        evidence_quote = "\n".join(evidence_lines).strip()
        if not evidence_quote:
            raise SpecMarkdownParseError(
                "필수 항목 '근거 원문'이 비어 있습니다.",
                line_no=head_line_no,
                hypothesis_id=hid,
            )

        try:
            rule = AssumptionRule(
                hypothesis_id=hid,
                ticker=ticker,
                segment=segment,
                type=rule_type,  # type: ignore[arg-type]
                name=name,
                asset_name=asset_raw.strip(),
                monitoring_context=context_raw.strip(),
                monitoring_method=method_raw.strip(),
                execution_mode=execution_mode,  # type: ignore[arg-type]
                polarity=polarity,  # type: ignore[arg-type]
                severity=severity,  # type: ignore[arg-type]
                condition=condition,
                source={"provider": provider, "query_key": query_key},
                deadline=_strip_backticks(deadline_raw),
                status=status,  # type: ignore[arg-type]
                evidence_quote=evidence_quote,
                source_broker=source_broker,
                source_date=source_date,
                source_brokers=source_brokers,
                consensus_count=consensus_count,
                active_broker_count=active_broker_count,
                broker_values=broker_values,
                manual_lock=manual_lock,
            )
        except Exception as exc:
            raise SpecMarkdownParseError(
                f"스키마 검증 실패: {exc}",
                line_no=head_line_no,
                hypothesis_id=hid,
            ) from exc

        rules.append(rule)

    return ParsedSpecDocument(
        metadata=metadata,
        rule_set=AssumptionRuleSet(ticker=ticker, assumptions=rules),
    )


def spec_file_path(ticker: str, specs_dir: Path = DEFAULT_SPECS_DIR) -> Path:
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")
    return specs_dir / f"{safe_ticker}.md"


def _sanitize_folder_name(name: str) -> str:
    norm = unicodedata.normalize("NFC", name.strip())
    safe = re.sub(r"[\\/:*?\"<>|]+", "_", norm).strip()
    if not safe:
        raise ValueError("folder name must not be empty")
    return safe


def _sanitize_broker_filename(broker: str) -> str:
    return _sanitize_folder_name(broker)


def ticker_map_file_path(specs_dir: Path = DEFAULT_SPECS_DIR) -> Path:
    """종목코드 <-> 종목폴더명 매핑 파일 경로: specs/tickers.json"""
    return specs_dir / TICKER_MAP_FILENAME


def load_ticker_map(specs_dir: Path = DEFAULT_SPECS_DIR) -> dict[str, str]:
    """specs/tickers.json에서 {ticker: folder_name} 매핑을 로드한다."""
    path = ticker_map_file_path(specs_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip(): unicodedata.normalize("NFC", str(v).strip())
        for k, v in raw.items()
        if str(k).strip() and str(v).strip()
    }


def register_ticker_folder(
    ticker: str,
    folder_name: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> Path:
    """specs/tickers.json에 {ticker: folder_name} 매핑을 안전하게 등록·갱신한다."""
    safe_ticker = ticker.strip()
    safe_folder = _sanitize_folder_name(folder_name)
    mapping = load_ticker_map(specs_dir)
    path = ticker_map_file_path(specs_dir)
    if mapping.get(safe_ticker) == safe_folder and path.exists():
        return path
    mapping[safe_ticker] = safe_folder
    ordered = {k: mapping[k] for k in sorted(mapping.keys())}
    _atomic_write_text(path, json.dumps(ordered, ensure_ascii=False, indent=2) + "\n")
    return path


def ticker_spec_dir(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """종목명 기반 스펙 디렉터리 경로를 반환한다: specs/{종목명}/ (매핑 파일 specs/tickers.json 기준)."""
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")

    mapping = load_ticker_map(specs_dir)
    mapped_folder = mapping.get(safe_ticker)
    if mapped_folder:
        return specs_dir / mapped_folder

    resolved_company = company.strip()
    if not resolved_company:
        _, db_or_fallback_name = resolve_krx_ticker_from_filename(safe_ticker)
        resolved_company = (db_or_fallback_name or "").strip()

    folder_name = _sanitize_folder_name(resolved_company) if resolved_company else safe_ticker
    company_dir = specs_dir / folder_name
    legacy_ticker_dir = specs_dir / safe_ticker

    if not register and not company_dir.exists() and legacy_ticker_dir.exists():
        return legacy_ticker_dir

    if register:
        register_ticker_folder(safe_ticker, folder_name, specs_dir=specs_dir)
    return company_dir


def spec_history_dir(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """종목별 통합 이력 디렉터리 경로: specs/{종목명}/history/"""
    return ticker_spec_dir(ticker, specs_dir, company=company, register=register) / "history"


def spec_changelog_path(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """종목별 변경 흐름 타임라인 경로: specs/{종목명}/history/CHANGELOG.md"""
    return spec_history_dir(ticker, specs_dir, company=company, register=register) / "CHANGELOG.md"


def broker_spec_file_path(
    ticker: str,
    broker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """2계층 구조의 증권사별 최신 스냅샷 경로: specs/{종목명}/brokers/{증권사명}.md"""
    safe_broker = _sanitize_broker_filename(broker)
    return ticker_spec_dir(ticker, specs_dir, company=company, register=register) / "brokers" / f"{safe_broker}.md"


def final_spec_file_path(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """2계층 구조의 최종 컨센서스 명세 경로: specs/{종목명}/final.md"""
    return ticker_spec_dir(ticker, specs_dir, company=company, register=register) / "final.md"


def spec_state_file_path(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    *,
    company: str = "",
    register: bool = False,
) -> Path:
    """증분 처리 상태 파일 경로: specs/{종목명}/.state.json"""
    return ticker_spec_dir(ticker, specs_dir, company=company, register=register) / ".state.json"


def resolve_spec_file_path(ticker: str, specs_dir: Path = DEFAULT_SPECS_DIR) -> Path:
    """final.md가 존재하면 우선 반환하고, 없으면 기존 단일 파일 specs/{ticker}.md로 폴백한다."""
    final_path = final_spec_file_path(ticker, specs_dir)
    if final_path.exists():
        return final_path
    legacy_path = spec_file_path(ticker, specs_dir)
    if legacy_path.exists():
        return legacy_path
    return final_path


def load_broker_spec_markdown(
    ticker: str,
    broker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> ParsedSpecDocument | None:
    """specs/{ticker}/brokers/{증권사명}.md를 로드한다."""
    path = broker_spec_file_path(ticker, broker, specs_dir)
    if not path.exists():
        return None
    return parse_spec_markdown(path.read_text(encoding="utf-8"))


def append_spec_changelog(
    ticker: str,
    *,
    event_date: str,
    title: str,
    lines: list[str],
    snapshot_rel_path: str = "",
    specs_dir: Path = DEFAULT_SPECS_DIR,
    company: str = "",
) -> Path:
    """specs/{종목명}/history/CHANGELOG.md에 변경 흐름을 시간순으로 누적 기록한다."""
    safe_ticker = ticker.strip()
    changelog_path = spec_changelog_path(
        safe_ticker,
        specs_dir,
        company=company,
        register=True,
    )
    changelog_path.parent.mkdir(parents=True, exist_ok=True)
    header_label = f"{company.strip()} ({safe_ticker})" if company.strip() else safe_ticker
    if not changelog_path.exists():
        existing = f"# {header_label} 모니터링 명세 변경 이력 (CHANGELOG)\n\n"
    else:
        existing = changelog_path.read_text(encoding="utf-8")
        if not existing.endswith("\n"):
            existing += "\n"

    entry_lines = [f"## [{event_date.strip()[:10]}] {title}"]
    if snapshot_rel_path:
        entry_lines.append(f"- 이전 버전 보관: `{snapshot_rel_path}`")
    for line in lines:
        cleaned = line.strip()
        if cleaned:
            entry_lines.append(cleaned if cleaned.startswith("- ") else f"- {cleaned}")
    entry_lines.append("")
    _atomic_write_text(changelog_path, existing + "\n".join(entry_lines) + "\n")
    return changelog_path


def _extract_frontmatter_date(markdown_text: str, keys: tuple[str, ...]) -> str:
    """마크다운 YAML frontmatter에서 지정 키 중 첫 번째 YYYY-MM-DD 날짜를 추출한다."""
    if not markdown_text.startswith("---"):
        return ""
    lines = markdown_text.splitlines()
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip() in keys:
            val = v.strip().strip("'\"")
            if len(val) >= 10:
                return val[:10]
    return ""


def save_broker_spec_markdown(
    ticker: str,
    broker: str,
    rules: list[AssumptionRule],
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    company: str = "",
    latest_report_date: str = "",
    source_note: str = "",
    updated_at: str | None = None,
    archive_history: bool = True,
) -> Path:
    """specs/{종목명}/brokers/{증권사명}.md를 저장한다.

    기존 파일이 있고 내용이 변경되면 기존 파일을 specs/{종목명}/history/brokers/{증권사}_{기존발간일}[_vN].md로
    보관한 뒤 신규 파일을 생성하고 history/CHANGELOG.md에 변경 흐름을 기록한다.
    """
    path = broker_spec_file_path(
        ticker,
        broker,
        specs_dir,
        company=company,
        register=True,
    )
    previous_text = path.read_text(encoding="utf-8") if path.exists() else None
    norm_broker = unicodedata.normalize("NFC", broker.strip())
    md = render_spec_markdown(
        rules,
        ticker=ticker,
        company=company,
        source_note=source_note,
        updated_at=updated_at,
        scope="broker",
        broker=norm_broker,
        latest_report_date=latest_report_date,
    )

    date_label = (latest_report_date or updated_at or date.today().isoformat()).strip()[:10]
    if not date_label:
        date_label = date.today().isoformat()

    if previous_text is None:
        _atomic_write_text(path, md)
        if archive_history:
            note_parts = [f"가설 {len(rules)}건"]
            if source_note:
                note_parts.append(f"출처: `{source_note}`")
            append_spec_changelog(
                ticker,
                event_date=date_label,
                title=f"[증권사] {norm_broker} 초기 스냅샷 생성",
                lines=[" | ".join(note_parts)],
                specs_dir=specs_dir,
                company=company,
            )
    elif previous_text != md:
        archived_rel = ""
        if archive_history:
            prev_date = (
                _extract_frontmatter_date(previous_text, ("latest_report_date", "updated_at"))
                or date_label
            )
            hist_dir = spec_history_dir(ticker, specs_dir, company=company, register=True)
            history_path = next_versioned_path(
                hist_dir / "brokers",
                f"{path.stem}_{prev_date}",
                ".md",
            )
            _atomic_write_text(history_path, previous_text)
            archived_rel = f"brokers/{history_path.name}"

        _atomic_write_text(path, md)

        if archive_history:
            note_parts = [f"갱신 후 가설 {len(rules)}건"]
            if source_note:
                note_parts.append(f"신규 출처: `{source_note}`")
            append_spec_changelog(
                ticker,
                event_date=date_label,
                title=f"[증권사] {norm_broker} 스냅샷 업데이트",
                lines=[" | ".join(note_parts)],
                snapshot_rel_path=archived_rel,
                specs_dir=specs_dir,
                company=company,
            )

    return path


def save_final_spec_snapshot(
    ticker: str,
    markdown_text: str,
    as_of_date: str,
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    company: str = "",
) -> Path:
    """specs/{종목명}/history/final_{YYYY-MM-DD}[_vN].md에 최종 명세 변경 이력 아카이브를 저장한다."""
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")
    safe_date = (as_of_date or date.today().isoformat()).strip()[:10]
    snapshot_path = next_versioned_path(
        spec_history_dir(safe_ticker, specs_dir, company=company, register=True),
        f"final_{safe_date}",
        ".md",
    )
    content = markdown_text if markdown_text.endswith("\n") else markdown_text + "\n"
    _atomic_write_text(snapshot_path, content)
    return snapshot_path


def list_broker_specs(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> dict[str, ParsedSpecDocument]:
    """specs/{종목명}/brokers/*.md 전체를 증권사명 -> ParsedSpecDocument로 로드한다."""
    brokers_dir = ticker_spec_dir(ticker, specs_dir) / "brokers"
    if not brokers_dir.exists():
        return {}
    result: dict[str, ParsedSpecDocument] = {}
    for md_path in sorted(brokers_dir.glob("*.md")):
        doc = parse_spec_markdown(md_path.read_text(encoding="utf-8"))
        broker_name = unicodedata.normalize("NFC", doc.metadata.broker or md_path.stem)
        result[broker_name] = doc
    return result


def load_final_spec_markdown(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> ParsedSpecDocument | None:
    """specs/{종목명}/final.md를 로드한다."""
    path = final_spec_file_path(ticker, specs_dir)
    if not path.exists():
        return None
    return parse_spec_markdown(path.read_text(encoding="utf-8"))


def save_final_spec_markdown(
    ticker: str,
    rules: list[AssumptionRule],
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    company: str = "",
    source_note: str = "",
    updated_at: str | None = None,
    active_window_days: int = 90,
    active_broker_count: int | None = None,
    consensus_threshold: float = 0.5,
) -> Path:
    """specs/{종목명}/final.md를 atomic write로 저장한다."""
    path = final_spec_file_path(ticker, specs_dir, company=company, register=True)
    md = render_spec_markdown(
        rules,
        ticker=ticker,
        company=company,
        source_note=source_note,
        updated_at=updated_at,
        scope="final",
        active_window_days=active_window_days,
        active_broker_count=active_broker_count,
        consensus_threshold=consensus_threshold,
    )
    _atomic_write_text(path, md)
    return path


def load_spec_state(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> dict[str, Any]:
    """specs/{ticker}/.state.json 증분 처리 상태를 로드한다."""
    path = spec_state_file_path(ticker, specs_dir)
    if not path.exists():
        return {
            "ticker": ticker.strip(),
            "processed_files": {},
            "broker_latest_date": {},
            "last_synthesized_at": "",
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid state file format in {path}")
    data.setdefault("ticker", ticker.strip())
    data.setdefault("processed_files", {})
    data.setdefault("broker_latest_date", {})
    data.setdefault("last_synthesized_at", "")
    return data


def save_spec_state(
    ticker: str,
    state: dict[str, Any],
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> Path:
    """specs/{ticker}/.state.json 증분 처리 상태를 atomic write로 저장한다."""
    path = spec_state_file_path(ticker, specs_dir)
    _atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return path


def load_spec_markdown(
    ticker: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
) -> ParsedSpecDocument | None:
    """specs/{ticker}.md가 존재하면 파싱하여 반환하고, 없으면 None을 반환한다."""
    path = spec_file_path(ticker, specs_dir)
    if not path.exists():
        return None
    return parse_spec_markdown(path.read_text(encoding="utf-8"))


def save_spec_markdown(
    ticker: str,
    rules: list[AssumptionRule],
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    company: str = "",
    source_note: str = "",
    updated_at: str | None = None,
) -> Path:
    """규격화된 specs/{ticker}.md를 atomic write로 저장한다."""
    path = spec_file_path(ticker, specs_dir)
    md = render_spec_markdown(
        rules,
        ticker=ticker,
        company=company,
        source_note=source_note,
        updated_at=updated_at,
    )
    _atomic_write_text(path, md)
    return path


def upsert_spec_markdown(
    ticker: str,
    incoming_rules: list[AssumptionRule],
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    company: str = "",
    source_note: str = "",
    updated_at: str | None = None,
) -> tuple[Path, list[AssumptionRule], int, int]:
    """기존 specs/{ticker}.md를 로드해 hypothesis_id 기준 병합(Upsert) 후 다시 렌더링·저장한다."""
    existing_doc = load_spec_markdown(ticker, specs_dir=specs_dir)
    existing_rules = existing_doc.rule_set.assumptions if existing_doc else []
    merged_company = company or (existing_doc.metadata.company if existing_doc else "")
    merged_source = source_note or (existing_doc.metadata.source_note if existing_doc else "")

    by_id: dict[str, AssumptionRule] = {r.hypothesis_id: r for r in existing_rules}
    ordered_ids: list[str] = [r.hypothesis_id for r in existing_rules]
    inserted = 0
    updated = 0

    for rule in incoming_rules:
        if rule.ticker != ticker:
            raise ValueError(
                f"Rule ticker '{rule.ticker}' does not match target ticker '{ticker}'"
            )
        if rule.hypothesis_id in by_id:
            by_id[rule.hypothesis_id] = rule
            updated += 1
        else:
            by_id[rule.hypothesis_id] = rule
            ordered_ids.append(rule.hypothesis_id)
            inserted += 1

    merged = [by_id[hid] for hid in ordered_ids]
    path = save_spec_markdown(
        ticker,
        merged,
        specs_dir=specs_dir,
        company=merged_company,
        source_note=merged_source,
        updated_at=updated_at,
    )
    return path, merged, inserted, updated
