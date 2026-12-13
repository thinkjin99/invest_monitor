"""룰 업데이트 오케스트레이터 & 시계열 리플레이 하네스.

신규 리서치 유입 시 아래 흐름을 한 번에 수행한다.

    [Stage 1A] 신규 리포트가 들어온 증권사만 증분 추출 → specs/{ticker}/brokers/{증권사}.md 갱신
        ▼
    [Stage 1B] 최근 90일 활성 증권사 컨센서스 재종합 → specs/{ticker}/final.md
        ▼  (직전 rules/{ticker}.json 대비 구조적 Diff)
    RULE_ADDED / RULE_MODIFIED / RULE_REMOVED 알림 → alerts/history.json
        ▼
    [Stage 2] rules/{ticker}.json 컴파일 + rules/history/{ticker}_{as_of}.json 스냅샷

리플레이(`run_replay`)는 같은 흐름을 격리된 작업 디렉터리에서 기준일을 바꿔가며 순차 실행해
(예: 1~8월 베이스라인 → 9/10/11/12월 증분) 룰 변경 알림이 기대대로 동작하는지 검증한다.
"""

from __future__ import annotations

import calendar
import json
import logging
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

from engine.extract_assumptions import (
    BrokerSnapshotResult,
    ExtractorFn,
    extract_ticker_broker_snapshots,
)
from engine.research_loader import DEFAULT_RESEARCH_DIR
from engine.schemas import AlertPayload
from engine.spec_markdown import DEFAULT_SPECS_DIR, ticker_map_file_path, ticker_spec_dir
from engine.storage import DEFAULT_ALERTS_HISTORY_PATH, DEFAULT_RULES_DIR
from engine.synthesize_rules import (
    ClustererFn,
    RuleDiffItem,
    SynthesizeResult,
    format_rule_change_detail,
    synthesize_final_spec,
)

logger = logging.getLogger("hr_ax_monitor.rule_update")

DEFAULT_REPLAY_WORKDIR = Path(".replay")


# ---------------------------------------------------------------------------
# 1) 단일 룰 업데이트 (운영 경로)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SynthesisSettings:
    """Stage 1B 컨센서스 게이트 파라미터 묶음."""

    active_window_days: int = 90
    consensus_threshold: float = 0.35
    retain_threshold: float | None = 0.25
    min_agreeing_brokers: int = 3
    numeric_rel_tolerance: float = 0.03


@dataclass(frozen=True)
class RuleUpdateResult:
    ticker: str
    as_of_date: str
    research_cutoff: str
    broker_results: list[BrokerSnapshotResult]
    synthesis: SynthesizeResult

    @property
    def updated_brokers(self) -> list[str]:
        return sorted(r.broker for r in self.broker_results if r.updated)

    @property
    def new_files(self) -> list[str]:
        return [f for r in self.broker_results for f in r.processed_files]

    @property
    def diff_items(self) -> list[RuleDiffItem]:
        return self.synthesis.diff_items

    @property
    def alerts(self) -> list[AlertPayload]:
        return self.synthesis.alerts


def run_rule_update(
    ticker: str,
    *,
    as_of_date: str | None = None,
    research_cutoff: str | None = None,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
    extractor: ExtractorFn | None = None,
    clusterer: ClustererFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    include_root_report: bool = True,
    max_workers: int = 1,
    settings: SynthesisSettings = SynthesisSettings(),
    emit_alerts: bool = True,
    emit_alerts_on_initial: bool = False,
    force_synthesis: bool = False,
    notifier: Callable[[AlertPayload], None] | None = None,
    strict: bool = False,
) -> RuleUpdateResult:
    """신규 리서치 증분 반영(Stage 1A) → 컨센서스 재종합·룰 변경 알림(Stage 1B) → JSON 컴파일(Stage 2).

    strict=True면 일부 증권사 추출 실패 시 Stage 1B를 실행하지 않고 예외를 던진다
    (불완전한 입력으로 인한 가짜 RULE_REMOVED/ADDED 방지). 실패한 증권사는 다음 실행 때 자동 재시도된다.
    """
    safe_ticker = ticker.strip()
    ref_date = as_of_date or date.today().isoformat()
    cutoff = research_cutoff or ref_date

    broker_results = extract_ticker_broker_snapshots(
        safe_ticker,
        research_dir=research_dir,
        specs_dir=specs_dir,
        as_of_date=ref_date,
        date_to=cutoff,
        include_root_report=include_root_report,
        extractor=extractor,
        prefer_llm=prefer_llm,
        fallback_on_error=fallback_on_error,
        max_workers=max_workers,
        raise_on_error=strict,
    )

    synthesis = synthesize_final_spec(
        safe_ticker,
        as_of_date=ref_date,
        active_window_days=settings.active_window_days,
        consensus_threshold=settings.consensus_threshold,
        retain_threshold=settings.retain_threshold,
        min_agreeing_brokers=settings.min_agreeing_brokers,
        numeric_rel_tolerance=settings.numeric_rel_tolerance,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
        history_path=history_path,
        clusterer=clusterer,
        prefer_llm=prefer_llm,
        emit_alerts=emit_alerts,
        emit_alerts_on_initial=emit_alerts_on_initial,
        notifier=notifier,
        force=force_synthesis,
    )

    result = RuleUpdateResult(
        ticker=safe_ticker,
        as_of_date=ref_date,
        research_cutoff=cutoff,
        broker_results=broker_results,
        synthesis=synthesis,
    )
    logger.info(
        "Rule update complete: ticker=%s as_of=%s new_files=%d updated_brokers=%d synth_mode=%s diffs=%d alerts=%d",
        safe_ticker,
        ref_date,
        len(result.new_files),
        len(result.updated_brokers),
        synthesis.mode,
        len(result.diff_items),
        len(result.alerts),
    )
    return result


def probe_resynthesis_stability(
    ticker: str,
    *,
    as_of_date: str,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    clusterer: ClustererFn | None = None,
    prefer_llm: bool = True,
    settings: SynthesisSettings = SynthesisSettings(),
) -> list[RuleDiffItem]:
    """입력 변화 없이 Stage 1B를 강제 재실행했을 때 발생하는 Diff(=재합성 오탐)를 임시 복사본에서 측정한다.

    운영 산출물(specs/, rules/, alerts/)은 절대 수정하지 않는다.
    """
    safe_ticker = ticker.strip()
    with tempfile.TemporaryDirectory(prefix="hrax_noop_probe_") as tmp:
        tmp_root = Path(tmp)
        t_specs = tmp_root / "specs"
        t_rules = tmp_root / "rules"
        src_spec_dir = ticker_spec_dir(safe_ticker, specs_dir)
        if src_spec_dir.exists():
            shutil.copytree(src_spec_dir, t_specs / src_spec_dir.name)
        src_map = ticker_map_file_path(specs_dir)
        if src_map.exists():
            t_specs.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_map, t_specs / src_map.name)
        src_rules = rules_dir / f"{safe_ticker}.json"
        if src_rules.exists():
            t_rules.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_rules, t_rules / src_rules.name)

        res = synthesize_final_spec(
            safe_ticker,
            as_of_date=as_of_date,
            active_window_days=settings.active_window_days,
            consensus_threshold=settings.consensus_threshold,
            retain_threshold=settings.retain_threshold,
            min_agreeing_brokers=settings.min_agreeing_brokers,
            numeric_rel_tolerance=settings.numeric_rel_tolerance,
            specs_dir=t_specs,
            rules_dir=t_rules,
            history_path=tmp_root / "alerts" / "history.json",
            clusterer=clusterer,
            prefer_llm=prefer_llm,
            compile_rules=False,
            emit_alerts=False,
            force=True,
        )
        return list(res.diff_items)


# ---------------------------------------------------------------------------
# 2) 시계열 리플레이 하네스 (Phase 4.5-4 검증)
# ---------------------------------------------------------------------------


def monthly_checkpoints(baseline_end: str, final_date: str) -> list[str]:
    """베이스라인 종료일 다음 달부터 매월 말일 체크포인트를 만들고 마지막에 final_date를 붙인다."""
    start = date.fromisoformat(baseline_end)
    end = date.fromisoformat(final_date)
    if end <= start:
        return []
    cps: list[str] = []
    y, m = start.year, start.month
    while True:
        m += 1
        if m > 12:
            y, m = y + 1, 1
        last = date(y, m, calendar.monthrange(y, m)[1])
        if last >= end:
            break
        cps.append(last.isoformat())
    cps.append(end.isoformat())
    return cps


def _diff_to_record(item: RuleDiffItem, removal_reasons: dict[str, str]) -> dict[str, Any]:
    r = item.rule
    rec: dict[str, Any] = {
        "change_type": item.change_type,
        "hypothesis_id": item.hypothesis_id,
        "name": r.name,
        "status": r.status,
        "condition": r.condition,
        "consensus": (
            f"{r.consensus_count}/{r.active_broker_count}"
            if r.consensus_count is not None and r.active_broker_count
            else ""
        ),
        "source_brokers": r.source_brokers,
    }
    if item.change_type == "RULE_MODIFIED":
        rec["changed_fields"] = item.changed_fields
        rec["detail"] = format_rule_change_detail(item)
    if item.change_type == "RULE_REMOVED":
        rec["removal_reason"] = removal_reasons.get(item.hypothesis_id, "")
    return rec


@dataclass
class ReplayStep:
    label: str
    as_of_date: str
    research_cutoff: str
    new_files: list[str]
    updated_brokers: list[str]
    active_brokers: list[str]
    synth_mode: str
    final_rule_ids: list[str]
    diffs: list[dict[str, Any]]
    alerts_sent: int
    alerts_dedup_blocked: int
    noop_probe_diffs: list[dict[str, Any]] | None = None
    reconciled_ids: list[dict[str, str]] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        c = {"RULE_ADDED": 0, "RULE_MODIFIED": 0, "RULE_REMOVED": 0}
        for d in self.diffs:
            c[d["change_type"]] = c.get(d["change_type"], 0) + 1
        return c

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "as_of_date": self.as_of_date,
            "research_cutoff": self.research_cutoff,
            "new_files": self.new_files,
            "updated_brokers": self.updated_brokers,
            "active_brokers": self.active_brokers,
            "synth_mode": self.synth_mode,
            "final_rule_ids": self.final_rule_ids,
            "counts": self.counts,
            "diffs": self.diffs,
            "alerts_sent": self.alerts_sent,
            "alerts_dedup_blocked": self.alerts_dedup_blocked,
            "noop_probe_diffs": self.noop_probe_diffs,
            "reconciled_ids": self.reconciled_ids,
        }


@dataclass
class ReplayReport:
    ticker: str
    workdir: Path
    steps: list[ReplayStep]

    @property
    def total_counts(self) -> dict[str, int]:
        total = {"RULE_ADDED": 0, "RULE_MODIFIED": 0, "RULE_REMOVED": 0}
        for s in self.steps[1:]:  # 베이스라인(최초 생성)은 알림 대상이 아니므로 제외
            for k, v in s.counts.items():
                total[k] = total.get(k, 0) + v
        return total

    @property
    def noop_false_positives(self) -> int | None:
        probes = [s.noop_probe_diffs for s in self.steps if s.noop_probe_diffs is not None]
        if not probes:
            return None
        return sum(len(p) for p in probes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "workdir": str(self.workdir),
            "total_counts": self.total_counts,
            "noop_false_positives": self.noop_false_positives,
            "steps": [s.to_dict() for s in self.steps],
        }


def _step_from_result(label: str, res: RuleUpdateResult) -> ReplayStep:
    syn = res.synthesis
    return ReplayStep(
        label=label,
        as_of_date=res.as_of_date,
        research_cutoff=res.research_cutoff,
        new_files=res.new_files,
        updated_brokers=res.updated_brokers,
        active_brokers=syn.active_brokers,
        synth_mode=syn.mode,
        final_rule_ids=[r.hypothesis_id for r in syn.final_rules],
        diffs=[_diff_to_record(d, syn.removal_reasons) for d in syn.diff_items],
        alerts_sent=sum(1 for s in syn.sent_alerts if s.sent),
        alerts_dedup_blocked=sum(1 for s in syn.sent_alerts if s.duplicate_blocked),
        reconciled_ids=[
            {"from": d.reconciled_from, "to": d.canonical_hypothesis_id}
            for d in syn.cluster_diagnostics
            if d.reconciled_from
        ],
    )


def render_replay_report_markdown(report: ReplayReport) -> str:
    lines: list[str] = [
        f"# {report.ticker} 룰 변경 리플레이 리포트",
        "",
        f"- 작업 디렉터리: `{report.workdir}`",
        f"- 증분 구간 누적 변경: ADDED {report.total_counts['RULE_ADDED']} / "
        f"MODIFIED {report.total_counts['RULE_MODIFIED']} / REMOVED {report.total_counts['RULE_REMOVED']}",
    ]
    if report.noop_false_positives is not None:
        lines.append(f"- 강제 재합성 오탐(no-op probe) 합계: {report.noop_false_positives}건")
    lines += [
        "",
        "| 단계 | 기준일 | 신규 파일 | 갱신 증권사 | 활성 증권사 | 종합 모드 | 최종 룰 수 | ADDED | MODIFIED | REMOVED |",
        "|---|---|---:|---:|---:|---|---:|---:|---:|---:|",
    ]
    for s in report.steps:
        c = s.counts
        lines.append(
            f"| {s.label} | {s.as_of_date} | {len(s.new_files)} | {len(s.updated_brokers)} | {len(s.active_brokers)} "
            f"| `{s.synth_mode}` | {len(s.final_rule_ids)} | {c['RULE_ADDED']} | {c['RULE_MODIFIED']} | {c['RULE_REMOVED']} |"
        )

    for s in report.steps:
        lines += ["", f"## {s.label} ({s.as_of_date})", ""]
        if s.updated_brokers:
            lines.append(f"- 갱신 증권사: {', '.join(s.updated_brokers)}")
        lines.append(f"- 활성 증권사({len(s.active_brokers)}): {', '.join(s.active_brokers) or '-'}")
        lines.append(f"- 최종 룰: {', '.join(f'`{h}`' for h in s.final_rule_ids) or '-'}")
        if s.reconciled_ids:
            lines.append(
                "- ID Drift 복원: "
                + ", ".join(f"`{r['from']}` → `{r['to']}`" for r in s.reconciled_ids)
            )
        if not s.diffs:
            lines.append("- 변경 없음")
        for d in s.diffs:
            if d["change_type"] == "RULE_ADDED":
                lines.append(f"- **[ADDED]** `{d['hypothesis_id']}` {d['name']} | {d['consensus']} | {d['condition']}")
            elif d["change_type"] == "RULE_MODIFIED":
                lines.append(f"- **[MODIFIED]** `{d['hypothesis_id']}` {d['name']} | {d.get('detail', '')}")
            else:
                lines.append(f"- **[REMOVED]** `{d['hypothesis_id']}` {d['name']} | {d.get('removal_reason', '')}")
        if s.noop_probe_diffs is not None:
            lines.append(f"- no-op 강제 재합성 Diff: {len(s.noop_probe_diffs)}건")
            for d in s.noop_probe_diffs:
                lines.append(f"  - {d['change_type']} `{d['hypothesis_id']}` {d.get('detail', '')}")
    return "\n".join(lines) + "\n"


def run_replay(
    ticker: str,
    *,
    baseline_end: str = "2026-08-31",
    final_date: str = "2026-12-11",
    checkpoints: list[str] | None = None,
    workdir: Path = DEFAULT_REPLAY_WORKDIR,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    extractor: ExtractorFn | None = None,
    clusterer: ClustererFn | None = None,
    prefer_llm: bool = True,
    fallback_on_error: bool = False,
    include_root_report: bool = False,
    max_workers: int = 1,
    settings: SynthesisSettings = SynthesisSettings(),
    verify_noop: bool = False,
    reset: bool = True,
    on_step: Callable[[ReplayStep], None] | None = None,
) -> ReplayReport:
    """격리 디렉터리에서 베이스라인 → 체크포인트 순으로 룰 업데이트를 재생하고 리포트를 남긴다."""
    safe_ticker = ticker.strip()
    run_dir = workdir / safe_ticker
    if reset and run_dir.exists():
        shutil.rmtree(run_dir)
    specs_dir = run_dir / "specs"
    rules_dir = run_dir / "rules"
    history_path = run_dir / "alerts" / "history.json"

    plan: list[tuple[str, str]] = [("baseline", baseline_end)]
    cps = checkpoints if checkpoints is not None else monthly_checkpoints(baseline_end, final_date)
    plan += [(f"step{i}", cp) for i, cp in enumerate(cps, start=1)]

    # 이어하기(reset=False): 이미 완료된 단계는 재실행하지 않는다
    # (과거 기준일로 재종합하면 최신 final 대비 가짜 Diff가 발생하기 때문)
    steps: list[ReplayStep] = [] if reset else _load_completed_steps(run_dir)
    completed = {(s.label, s.as_of_date) for s in steps}
    for i, (label, as_of) in enumerate(plan):
        if (label, as_of) in completed:
            continue
        if len(steps) != i:
            raise RuntimeError(
                f"Replay plan mismatch in {run_dir}: completed={sorted(completed)} next={label}@{as_of}. "
                "동일한 baseline/checkpoints로 이어하거나 --keep 없이 처음부터 실행하세요."
            )
        logger.info("Replay %s: as_of=%s", label, as_of)
        res = run_rule_update(
            safe_ticker,
            as_of_date=as_of,
            research_cutoff=as_of,
            research_dir=research_dir,
            specs_dir=specs_dir,
            rules_dir=rules_dir,
            history_path=history_path,
            extractor=extractor,
            clusterer=clusterer,
            prefer_llm=prefer_llm,
            fallback_on_error=fallback_on_error,
            include_root_report=include_root_report,
            max_workers=max_workers,
            settings=settings,
            emit_alerts=True,
            emit_alerts_on_initial=False,
            strict=True,
        )
        step = _step_from_result(label, res)
        if verify_noop:
            probe = probe_resynthesis_stability(
                safe_ticker,
                as_of_date=as_of,
                specs_dir=specs_dir,
                rules_dir=rules_dir,
                clusterer=clusterer,
                prefer_llm=prefer_llm,
                settings=settings,
            )
            step.noop_probe_diffs = [_diff_to_record(d, {}) for d in probe]
        steps.append(step)
        if on_step is not None:
            on_step(step)

        # 단계별 중간 결과 저장 (장시간 LLM 실행 중단 대비)
        report = ReplayReport(ticker=safe_ticker, workdir=run_dir, steps=steps)
        _write_report(report, run_dir)

    report = ReplayReport(ticker=safe_ticker, workdir=run_dir, steps=steps)
    _write_report(report, run_dir)
    return report


def _load_completed_steps(run_dir: Path) -> list[ReplayStep]:
    path = run_dir / "replay_report.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    steps: list[ReplayStep] = []
    for s in data.get("steps", []):
        steps.append(
            ReplayStep(
                label=s["label"],
                as_of_date=s["as_of_date"],
                research_cutoff=s.get("research_cutoff", s["as_of_date"]),
                new_files=s.get("new_files", []),
                updated_brokers=s.get("updated_brokers", []),
                active_brokers=s.get("active_brokers", []),
                synth_mode=s.get("synth_mode", ""),
                final_rule_ids=s.get("final_rule_ids", []),
                diffs=s.get("diffs", []),
                alerts_sent=s.get("alerts_sent", 0),
                alerts_dedup_blocked=s.get("alerts_dedup_blocked", 0),
                noop_probe_diffs=s.get("noop_probe_diffs"),
                reconciled_ids=s.get("reconciled_ids", []),
            )
        )
    return steps


def _write_report(report: ReplayReport, run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "replay_report.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    (run_dir / "replay_report.md").write_text(render_replay_report_markdown(report), encoding="utf-8")


# ---------------------------------------------------------------------------
# 3) CLI
# ---------------------------------------------------------------------------


def _print_update_result(res: RuleUpdateResult) -> None:
    syn = res.synthesis
    print(
        f"[{res.ticker}] as_of={res.as_of_date} new_files={len(res.new_files)} "
        f"updated_brokers={res.updated_brokers or '-'} synth={syn.mode} "
        f"final_rules={len(syn.final_rules)} diffs={len(syn.diff_items)} alerts={len(syn.alerts)}"
    )
    for a in syn.alerts:
        print(f"  - {a.alert_state}: {a.summary}")
    if syn.diff_items and not syn.alerts:
        for d in syn.diff_items:
            print(f"  - (알림 미발송) {d.change_type}: {d.hypothesis_id}")


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="HR-AX Monitor 룰 업데이트 / 리플레이 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ticker", required=True, help="종목코드 (예: 047050)")
        p.add_argument("--research-dir", default=str(DEFAULT_RESEARCH_DIR))
        p.add_argument("--workers", type=int, default=1, help="증권사별 Stage 1A 병렬 처리 수")
        p.add_argument("--consensus-threshold", type=float, default=0.35)
        p.add_argument("--retain-threshold", type=float, default=0.25)
        p.add_argument("--min-brokers", type=int, default=3)
        p.add_argument("--offline", action="store_true", help="LLM 없이 결정론적 폴백으로 실행")
        p.add_argument("--fallback-on-error", action="store_true", help="LLM 오류 시 결정론적 폴백")

    up = sub.add_parser("update", help="신규 리서치 증분 반영 + 룰 변경 알림 (운영)")
    _add_common(up)
    up.add_argument("--as-of-date", default=None)
    up.add_argument("--research-cutoff", default=None, help="이 날짜 이후 발간 리포트는 무시 (기본: as_of)")
    up.add_argument("--specs-dir", default=str(DEFAULT_SPECS_DIR))
    up.add_argument("--rules-dir", default=str(DEFAULT_RULES_DIR))
    up.add_argument("--history-path", default=str(DEFAULT_ALERTS_HISTORY_PATH))
    up.add_argument("--no-alerts", action="store_true")
    up.add_argument("--force-synthesis", action="store_true")
    up.add_argument("--exclude-root-report", action="store_true", help="종목 루트의 자체리포트 제외")
    up.add_argument("--strict", action="store_true", help="일부 증권사 추출 실패 시 종합 중단")

    rp = sub.add_parser("replay", help="격리 디렉터리 시계열 리플레이 (검증)")
    _add_common(rp)
    rp.add_argument("--baseline-end", default="2026-08-31")
    rp.add_argument("--final-date", default="2026-12-11")
    rp.add_argument("--checkpoints", default=None, help="쉼표 구분 기준일 목록 (기본: 월말 + final-date)")
    rp.add_argument("--workdir", default=str(DEFAULT_REPLAY_WORKDIR))
    rp.add_argument("--verify-noop", action="store_true", help="단계별 강제 재합성 오탐 측정 (LLM 추가 호출)")
    rp.add_argument("--keep", action="store_true", help="기존 리플레이 작업 디렉터리 유지(이어하기)")

    args = parser.parse_args(argv)
    settings = SynthesisSettings(
        consensus_threshold=args.consensus_threshold,
        retain_threshold=args.retain_threshold,
        min_agreeing_brokers=args.min_brokers,
    )

    if args.command == "update":
        res = run_rule_update(
            args.ticker,
            as_of_date=args.as_of_date,
            research_cutoff=args.research_cutoff,
            research_dir=Path(args.research_dir),
            specs_dir=Path(args.specs_dir),
            rules_dir=Path(args.rules_dir),
            history_path=Path(args.history_path),
            prefer_llm=not args.offline,
            fallback_on_error=args.fallback_on_error,
            include_root_report=not args.exclude_root_report,
            max_workers=args.workers,
            settings=settings,
            emit_alerts=not args.no_alerts,
            force_synthesis=args.force_synthesis,
            strict=args.strict,
        )
        _print_update_result(res)
        return 0

    checkpoints = [c.strip() for c in args.checkpoints.split(",")] if args.checkpoints else None

    def _on_step(step: ReplayStep) -> None:
        c = step.counts
        print(
            f"[{step.label} {step.as_of_date}] new_files={len(step.new_files)} updated={len(step.updated_brokers)} "
            f"active={len(step.active_brokers)} synth={step.synth_mode} rules={len(step.final_rule_ids)} "
            f"+{c['RULE_ADDED']} ~{c['RULE_MODIFIED']} -{c['RULE_REMOVED']}"
            + (f" noop_fp={len(step.noop_probe_diffs)}" if step.noop_probe_diffs is not None else ""),
            flush=True,
        )

    try:
        report = run_replay(
            args.ticker,
            baseline_end=args.baseline_end,
            final_date=args.final_date,
            checkpoints=checkpoints,
            workdir=Path(args.workdir),
            research_dir=Path(args.research_dir),
            prefer_llm=not args.offline,
            fallback_on_error=args.fallback_on_error,
            max_workers=args.workers,
            settings=settings,
            verify_noop=args.verify_noop,
            reset=not args.keep,
            on_step=_on_step,
        )
    except RuntimeError as exc:
        print(f"\n[REPLAY ABORTED] {exc}")
        print("완료된 단계와 성공한 증권사 추출분은 보존되었습니다. 동일 옵션에 --keep을 붙여 이어서 실행하세요.")
        return 2
    print(f"\nReport: {report.workdir / 'replay_report.md'}")
    print(f"Total (incremental): {report.total_counts} | noop_fp={report.noop_false_positives}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(_cli_main())
