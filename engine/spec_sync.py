"""2계층 Spec MD(final.md) ↔ 실행 JSON(rules/{ticker}.json) 동기화 및 종목 탐색 헬퍼.

UI(app.py)와 일괄 실행 CLI(engine/run_daily.py)가 공통으로 사용하는
종목 탐색, 수동 보완 양방향 동기화, 인라인 마크다운 저장·컴파일 기능을 제공한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from engine.extract_assumptions import CompileSpecResult, compile_spec_to_rules
from engine.research_loader import (
    DEFAULT_RESEARCH_DIR,
    discover_research_files,
    resolve_krx_ticker_from_filename,
)
from engine.schemas import AssumptionRule, enforce_quality_gate
from engine.spec_markdown import (
    DEFAULT_SPECS_DIR,
    SpecMarkdownParseError,
    append_spec_changelog,
    final_spec_file_path,
    load_final_spec_markdown,
    load_ticker_map,
    parse_spec_markdown,
    save_final_spec_markdown,
    save_final_spec_snapshot,
)
from engine.storage import DEFAULT_RULES_DIR, _atomic_write_text, load_rules
from engine.synthesize_rules import RuleDiffItem, compute_rule_diff, format_rule_change_detail


@dataclass(frozen=True)
class RegisteredTicker:
    ticker: str
    company: str
    has_research: bool
    has_final_spec: bool
    has_rules_json: bool
    broker_count: int = 0

    @property
    def label(self) -> str:
        if self.company:
            return f"{self.ticker} · {self.company}"
        return self.ticker


@dataclass(frozen=True)
class ManualSyncResult:
    ticker: str
    final_spec_path: Path
    compile_result: CompileSpecResult
    diff_items: list[RuleDiffItem] = field(default_factory=list)
    updated_rule: AssumptionRule | None = None


def discover_registered_tickers(
    *,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
) -> list[RegisteredTicker]:
    """research/, specs/, rules/ 전체에서 등록된 종목 코드와 메타데이터를 수집한다."""
    companies: dict[str, str] = {}
    has_research: set[str] = set()
    has_final_spec: set[str] = set()
    has_rules_json: set[str] = set()
    broker_counts: dict[str, int] = {}

    # 1) research/ 스캔
    for info in discover_research_files(research_dir=research_dir):
        if not info.ticker:
            continue
        has_research.add(info.ticker)
        if info.company_name and info.ticker not in companies:
            companies[info.ticker] = info.company_name

    # 2) specs/ 스캔 (specs/tickers.json 및 종목명/코드 기반 폴더 모두 지원)
    if specs_dir.exists():
        ticker_map = load_ticker_map(specs_dir)
        folder_to_ticker = {folder: tk for tk, folder in ticker_map.items()}
        for entry in sorted(specs_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                folder_name = entry.name.strip()
                if not folder_name:
                    continue
                tk = folder_to_ticker.get(folder_name, "")
                resolved_comp = ""
                final_path = entry / "final.md"
                if final_path.exists():
                    try:
                        doc = parse_spec_markdown(final_path.read_text(encoding="utf-8"))
                        if not tk and doc.rule_set.ticker:
                            tk = doc.rule_set.ticker.strip()
                        if doc.metadata.company:
                            resolved_comp = doc.metadata.company.strip()
                    except Exception:
                        pass
                if not tk:
                    mapped_tk, mapped_name = resolve_krx_ticker_from_filename(folder_name)
                    if mapped_tk:
                        tk = mapped_tk
                        resolved_comp = resolved_comp or (mapped_name or "")
                    elif folder_name.isdigit() and len(folder_name) == 6:
                        tk = folder_name
                if not tk:
                    continue
                if resolved_comp:
                    companies[tk] = resolved_comp
                elif not folder_name.isdigit():
                    companies.setdefault(tk, folder_name)
                brokers_dir = entry / "brokers"
                if brokers_dir.exists():
                    broker_counts[tk] = len(list(brokers_dir.glob("*.md")))
                if final_path.exists():
                    has_final_spec.add(tk)
            elif entry.is_file() and entry.suffix.lower() == ".md":
                tk = entry.stem.strip()
                if tk:
                    has_final_spec.add(tk)

    # 3) rules/ 스캔
    if rules_dir.exists():
        for r_path in sorted(rules_dir.glob("*.json")):
            tk = r_path.stem.strip()
            if tk:
                has_rules_json.add(tk)

    all_tickers = sorted(has_research | has_final_spec | has_rules_json | set(broker_counts.keys()))
    results: list[RegisteredTicker] = []
    for tk in all_tickers:
        comp = companies.get(tk, "")
        if not comp:
            _, resolved_name = resolve_krx_ticker_from_filename(tk)
            comp = resolved_name or ""
        results.append(
            RegisteredTicker(
                ticker=tk,
                company=comp,
                has_research=tk in has_research,
                has_final_spec=tk in has_final_spec,
                has_rules_json=tk in has_rules_json,
                broker_count=broker_counts.get(tk, 0),
            )
        )
    return results


def preview_markdown_diff(
    ticker: str,
    markdown_text: str,
    *,
    rules_dir: Path = DEFAULT_RULES_DIR,
) -> tuple[list[AssumptionRule], list[RuleDiffItem]]:
    """편집 중인 final.md 텍스트를 파싱하고 직전 rules/{ticker}.json 대비 구조적 Diff를 미리본다."""
    parsed = parse_spec_markdown(markdown_text)
    if parsed.rule_set.ticker != ticker.strip():
        raise SpecMarkdownParseError(
            f"frontmatter ticker({parsed.rule_set.ticker})가 대상 종목({ticker.strip()})과 일치하지 않습니다."
        )
    gated_rules: list[AssumptionRule] = []
    for raw_rule in parsed.rule_set.assumptions:
        gated, _ = enforce_quality_gate(raw_rule)
        gated_rules.append(gated)
    previous_rules = load_rules(ticker, rules_dir=rules_dir)
    diff_items = compute_rule_diff(previous_rules, gated_rules)
    return gated_rules, diff_items


def save_and_compile_final_markdown(
    ticker: str,
    markdown_text: str,
    *,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    require_registered_source: bool = False,
) -> ManualSyncResult:
    """인라인 편집한 final.md를 검증·저장한 뒤 rules/{ticker}.json으로 즉시 컴파일한다."""
    safe_ticker = ticker.strip()
    parsed = parse_spec_markdown(markdown_text)
    if parsed.rule_set.ticker != safe_ticker:
        raise SpecMarkdownParseError(
            f"frontmatter ticker({parsed.rule_set.ticker})가 대상 종목({safe_ticker})과 일치하지 않습니다."
        )

    previous_rules = load_rules(safe_ticker, rules_dir=rules_dir)
    company_name = parsed.metadata.company or ""
    final_path = final_spec_file_path(
        safe_ticker,
        specs_dir=specs_dir,
        company=company_name,
        register=True,
    )
    previous_md = final_path.read_text(encoding="utf-8") if final_path.exists() else None
    previous_doc = load_final_spec_markdown(safe_ticker, specs_dir=specs_dir)
    content = markdown_text if markdown_text.endswith("\n") else markdown_text + "\n"
    snap_date = parsed.metadata.updated_at or date.today().isoformat()

    archived_name = ""
    if previous_md is not None and previous_md != content:
        prev_date = (
            (previous_doc.metadata.updated_at if previous_doc else "") or snap_date
        ).strip()[:10]
        snap_path = save_final_spec_snapshot(
            safe_ticker,
            previous_md,
            prev_date,
            specs_dir=specs_dir,
            company=company_name,
        )
        archived_name = snap_path.name

    _atomic_write_text(final_path, content)

    compile_res = compile_spec_to_rules(
        safe_ticker,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        require_registered_source=require_registered_source,
    )
    diff_items = compute_rule_diff(previous_rules, compile_res.rule_set.assumptions)
    if (previous_md is None) or (previous_md != content) or bool(diff_items):
        lines = [
            f"**[{d.change_type}]** `{d.hypothesis_id}` {d.rule.name} — {format_rule_change_detail(d)}"
            if d.change_type == "RULE_MODIFIED"
            else f"**[{d.change_type}]** `{d.hypothesis_id}` {d.rule.name}"
            for d in diff_items
        ] or ["마크다운 인라인 수동 편집 반영"]
        append_spec_changelog(
            safe_ticker,
            event_date=snap_date,
            title="[수동 편집] final.md 인라인 수정",
            lines=lines,
            snapshot_rel_path=archived_name,
            specs_dir=specs_dir,
            company=company_name,
        )
    return ManualSyncResult(
        ticker=safe_ticker,
        final_spec_path=final_path,
        compile_result=compile_res,
        diff_items=diff_items,
    )


def update_rule_and_sync_spec(
    ticker: str,
    hypothesis_id: str,
    updates: dict[str, Any],
    *,
    lock_manual: bool = True,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    as_of_date: str | None = None,
    require_registered_source: bool = False,
) -> ManualSyncResult:
    """특정 가설을 보완·수정하여 specs/{ticker}/final.md(manual_lock=true)와 rules/{ticker}.json을 양쪽 동기화한다."""
    safe_ticker = ticker.strip()
    previous_rules = load_rules(safe_ticker, rules_dir=rules_dir)

    final_doc = load_final_spec_markdown(safe_ticker, specs_dir=specs_dir)
    if final_doc is not None:
        base_rules = list(final_doc.rule_set.assumptions)
        meta = final_doc.metadata
        company = meta.company
        source_note = meta.source_note or "manual_edit"
        active_window_days = meta.active_window_days or 90
        active_broker_count = meta.active_broker_count
        consensus_threshold = meta.consensus_threshold if meta.consensus_threshold is not None else 0.35
    else:
        base_rules = list(previous_rules)
        _, resolved_name = resolve_krx_ticker_from_filename(safe_ticker)
        company = resolved_name or ""
        source_note = "manual_edit"
        active_window_days = 90
        active_broker_count = None
        consensus_threshold = 0.35

    if not base_rules:
        raise ValueError(f"종목 {safe_ticker}에 수정할 가설이 없습니다.")

    updated_rules: list[AssumptionRule] = []
    target_updated: AssumptionRule | None = None
    for rule in base_rules:
        if rule.hypothesis_id == hypothesis_id:
            merged_updates = dict(updates)
            if lock_manual:
                merged_updates["manual_lock"] = True
            candidate = rule.model_copy(update=merged_updates)
            gated, _ = enforce_quality_gate(
                candidate,
                require_registered_source=require_registered_source,
            )
            target_updated = gated
            updated_rules.append(gated)
        else:
            updated_rules.append(rule)

    if target_updated is None:
        raise KeyError(f"종목 {safe_ticker}에서 가설 '{hypothesis_id}'를 찾을 수 없습니다.")

    snap_date = as_of_date or date.today().isoformat()
    existing_final_path = final_spec_file_path(safe_ticker, specs_dir=specs_dir, company=company)
    previous_final_md = (
        existing_final_path.read_text(encoding="utf-8") if existing_final_path.exists() else None
    )
    archived_name = ""
    if previous_final_md is not None:
        prev_date = ((final_doc.metadata.updated_at if final_doc else "") or snap_date).strip()[:10]
        snap_path = save_final_spec_snapshot(
            safe_ticker,
            previous_final_md,
            prev_date,
            specs_dir=specs_dir,
            company=company,
        )
        archived_name = snap_path.name

    final_path = save_final_spec_markdown(
        safe_ticker,
        updated_rules,
        specs_dir=specs_dir,
        company=company,
        source_note=source_note,
        updated_at=snap_date,
        active_window_days=active_window_days,
        active_broker_count=active_broker_count,
        consensus_threshold=consensus_threshold,
    )
    compile_res = compile_spec_to_rules(
        safe_ticker,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        require_registered_source=require_registered_source,
    )
    diff_items = compute_rule_diff(previous_rules, compile_res.rule_set.assumptions)
    changelog_lines = [
        f"대상 가설: `{hypothesis_id}` (`manual_lock={target_updated.manual_lock}`, 상태: `{target_updated.status}`)"
    ]
    for d in diff_items:
        if d.change_type == "RULE_MODIFIED":
            changelog_lines.append(
                f"**[MODIFIED]** `{d.hypothesis_id}` — {format_rule_change_detail(d)}"
            )
    append_spec_changelog(
        safe_ticker,
        event_date=snap_date,
        title=f"[수동 보완] `{hypothesis_id}` 갱신",
        lines=changelog_lines,
        snapshot_rel_path=archived_name,
        specs_dir=specs_dir,
        company=company,
    )
    return ManualSyncResult(
        ticker=safe_ticker,
        final_spec_path=final_path,
        compile_result=compile_res,
        diff_items=diff_items,
        updated_rule=target_updated,
    )
