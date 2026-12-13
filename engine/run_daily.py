"""전체 종목 일괄 실행 CLI (`python -m engine.run_daily`).

등록된 모든 종목(research/, specs/, rules/ 통합 탐색 또는 --tickers 지정)에 대해:
  1) 신규 리서치 증분 반영(Stage 1A → Stage 1B 컨센서스 재종합·룰 변경 알림 → Stage 2 JSON 컴파일)
  2) 데일리 실데이터 모니터링(Stage 3: DB-First + 외부 Fallback + 2-Track 판정)
  3) 실행 요약 로그 누적 저장(`logs/runs.jsonl`)

단일 종목에서 오류가 발생해도 나머지 종목 처리를 계속하며(장애 격리),
최종 요약에 실패 내역을 기록하고 비정상 종료 코드(1)를 반환한다.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from engine.daily_briefing import (
    DEFAULT_DAILY_REPORTS_DIR,
    NarrativeFn,
    TickerBriefingInput,
    build_briefing_report,
    extract_previous_seen_event_ids,
    load_previous_briefing,
    save_daily_briefing,
)
from engine.extract_assumptions import ExtractorFn
from engine.gap_tracker import DEFAULT_DB_GAPS_PATH
from engine.monitor_and_compare import AgentRunnerFn, monitor_and_compare
from engine.research_loader import DEFAULT_RESEARCH_DIR
from engine.rule_update import SynthesisSettings, run_rule_update
from engine.schemas import AlertPayload
from engine.spec_markdown import DEFAULT_SPECS_DIR
from engine.spec_sync import discover_registered_tickers
from engine.storage import DEFAULT_ALERTS_HISTORY_PATH, DEFAULT_RULES_DIR
from engine.synthesize_rules import ClustererFn

logger = logging.getLogger("hr_ax_monitor.run_daily")

DEFAULT_RUNS_LOG_PATH = Path("logs/runs.jsonl")


class TickerDailyResult(BaseModel):
    """단일 종목의 일괄 실행 결과 요약."""

    model_config = ConfigDict(extra="forbid")

    ticker: str
    company: str = ""
    status: Literal["OK", "ERROR", "SKIPPED"] = "OK"
    duration_sec: float = 0.0

    # Stage 1A -> 1B -> 2
    rule_update_executed: bool = False
    new_files_count: int = 0
    updated_brokers: list[str] = Field(default_factory=list)
    synth_mode: str = ""
    rule_diffs_count: int = 0
    rule_alerts_sent: int = 0
    rule_alerts_blocked: int = 0

    # Stage 3
    monitor_executed: bool = False
    monitor_mode: str = ""
    evaluated_rules: int = 0
    skipped_rules: int = 0
    data_alerts_triggered: int = 0
    data_alerts_sent: int = 0
    data_alerts_blocked: int = 0
    db_gaps_count: int = 0

    error: str | None = None


class DailyRunSummary(BaseModel):
    """전체 종목 일괄 실행 1회분 요약 (logs/runs.jsonl 레코드)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    started_at: str
    finished_at: str
    as_of_date: str
    duration_sec: float
    total_tickers: int
    succeeded_tickers: int
    failed_tickers: int
    total_new_files: int
    total_rule_diffs: int
    total_rule_alerts_sent: int
    total_evaluated_rules: int
    total_data_alerts_sent: int
    total_db_gaps: int
    briefing_html_path: str | None = None
    briefing_json_path: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    results: list[TickerDailyResult] = Field(default_factory=list)


def record_daily_run(
    summary: DailyRunSummary,
    runs_log_path: Path = DEFAULT_RUNS_LOG_PATH,
) -> Path:
    """일괄 실행 요약을 logs/runs.jsonl에 누적 기록한다."""
    runs_log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(summary.model_dump(mode="json"), ensure_ascii=False)
    with runs_log_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return runs_log_path


def load_daily_runs(
    runs_log_path: Path = DEFAULT_RUNS_LOG_PATH,
) -> list[DailyRunSummary]:
    """logs/runs.jsonl에서 이전 일괄 실행 요약 이력을 로드한다."""
    if not runs_log_path.exists():
        return []
    records: list[DailyRunSummary] = []
    for line in runs_log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        records.append(DailyRunSummary.model_validate_json(line))
    return records


def run_daily(
    *,
    tickers: list[str] | None = None,
    as_of_date: str | None = None,
    research_dir: Path = DEFAULT_RESEARCH_DIR,
    specs_dir: Path = DEFAULT_SPECS_DIR,
    rules_dir: Path = DEFAULT_RULES_DIR,
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
    gaps_path: Path = DEFAULT_DB_GAPS_PATH,
    runs_log_path: Path = DEFAULT_RUNS_LOG_PATH,
    reports_dir: Path = DEFAULT_DAILY_REPORTS_DIR,
    skip_rule_update: bool = False,
    skip_monitor: bool = False,
    skip_briefing: bool = False,
    prefer_llm_extract: bool = True,
    prefer_llm_monitor: bool = False,
    use_llm_briefing: bool = True,
    use_live_db: bool = True,
    demo_trigger: bool = False,
    enable_external_fallback: bool = True,
    news_lookback_days: int = 7,
    strict_rule_update: bool = False,
    force_synthesis: bool = False,
    max_workers: int = 1,
    settings: SynthesisSettings = SynthesisSettings(),
    extractor: ExtractorFn | None = None,
    clusterer: ClustererFn | None = None,
    agent_runner: AgentRunnerFn | None = None,
    narrative_fn: NarrativeFn | None = None,
    notifier: Callable[[AlertPayload], None] | None = None,
    write_log: bool = True,
) -> DailyRunSummary:
    """전체 종목에 대해 Stage 1A→1B→2 룰 업데이트와 Stage 3 데일리 모니터링을 일괄 실행한다."""
    started_dt = datetime.now(timezone.utc)
    t0 = time.monotonic()
    ref_date_str = as_of_date or date.today().isoformat()
    ref_date_obj = date.fromisoformat(ref_date_str)
    run_id = started_dt.strftime("%Y%m%dT%H%M%SZ")

    discovered = discover_registered_tickers(
        research_dir=research_dir,
        specs_dir=specs_dir,
        rules_dir=rules_dir,
    )
    discovered_map = {item.ticker: item for item in discovered}

    if tickers:
        target_tickers = [tk.strip() for tk in tickers if tk.strip()]
    else:
        target_tickers = [item.ticker for item in discovered]

    previous_briefing = (
        load_previous_briefing(reports_dir, before_date=ref_date_str)
        if (not skip_monitor or not skip_briefing)
        else None
    )
    prev_seen_event_ids = extract_previous_seen_event_ids(
        previous_briefing,
        as_of_date=ref_date_str,
    )

    ticker_results: list[TickerDailyResult] = []
    briefing_inputs: list[TickerBriefingInput] = []
    for tk in target_tickers:
        meta = discovered_map.get(tk)
        company = meta.company if meta else ""
        tk_t0 = time.monotonic()

        has_rule_update_sources = (
            meta is None
            or meta.has_research
            or meta.broker_count > 0
        )

        rec_kwargs: dict[str, Any] = {
            "ticker": tk,
            "company": company,
            "status": "OK",
        }
        tk_rule_alerts: list[AlertPayload] = []
        tk_rule_records: list[Any] = []
        try:
            # 1) Stage 1A -> 1B -> 2 (신규 리서치 증분 반영 & 컨센서스 재종합)
            if not skip_rule_update and has_rule_update_sources:
                upd = run_rule_update(
                    tk,
                    as_of_date=ref_date_str,
                    research_cutoff=ref_date_str,
                    research_dir=research_dir,
                    specs_dir=specs_dir,
                    rules_dir=rules_dir,
                    history_path=history_path,
                    extractor=extractor,
                    clusterer=clusterer,
                    prefer_llm=prefer_llm_extract,
                    max_workers=max_workers,
                    settings=settings,
                    emit_alerts=True,
                    force_synthesis=force_synthesis,
                    notifier=notifier,
                    strict=strict_rule_update,
                )
                tk_rule_alerts = list(upd.synthesis.alerts)
                rec_kwargs.update(
                    rule_update_executed=True,
                    new_files_count=len(upd.new_files),
                    updated_brokers=upd.updated_brokers,
                    synth_mode=upd.synthesis.mode,
                    rule_diffs_count=len(upd.diff_items),
                    rule_alerts_sent=sum(1 for s in upd.synthesis.sent_alerts if s.sent),
                    rule_alerts_blocked=sum(
                        1 for s in upd.synthesis.sent_alerts if s.duplicate_blocked
                    ),
                )

            # 2) Stage 3 (데일리 실데이터 모니터링)
            if not skip_monitor:
                mon = monitor_and_compare(
                    ticker=tk,
                    rules_dir=rules_dir,
                    history_path=history_path,
                    demo_trigger=demo_trigger,
                    use_live_db=use_live_db,
                    enable_external_fallback=enable_external_fallback,
                    gaps_path=gaps_path,
                    as_of_date=ref_date_obj,
                    notifier=notifier,
                    agent_runner=agent_runner,
                    prefer_llm=prefer_llm_monitor,
                    use_llm=use_llm_briefing,
                    news_lookback_days=news_lookback_days,
                    seen_event_ids=prev_seen_event_ids,
                )
                tk_rule_records = list(mon.rule_records)
                rec_kwargs.update(
                    monitor_executed=True,
                    monitor_mode=mon.mode,
                    evaluated_rules=mon.evaluated_rules,
                    skipped_rules=mon.skipped_rules,
                    data_alerts_triggered=len(mon.triggered_alerts),
                    data_alerts_sent=sum(1 for s in mon.send_results if s.sent),
                    data_alerts_blocked=sum(
                        1 for s in mon.send_results if s.duplicate_blocked
                    ),
                    db_gaps_count=len(mon.db_gaps),
                )
        except Exception as exc:
            logger.exception("Daily run failed for ticker=%s: %s", tk, exc)
            rec_kwargs["status"] = "ERROR"
            rec_kwargs["error"] = f"{type(exc).__name__}: {exc}"

        rec_kwargs["duration_sec"] = round(time.monotonic() - tk_t0, 3)
        ticker_results.append(TickerDailyResult(**rec_kwargs))
        if rec_kwargs["status"] == "OK" and (tk_rule_alerts or tk_rule_records):
            briefing_inputs.append(
                TickerBriefingInput(
                    ticker=tk,
                    company=company,
                    rule_change_alerts=tk_rule_alerts,
                    rule_records=tk_rule_records,
                    spec_path=f"specs/{company or tk}/final.md",
                )
            )

    briefing_html_path: str | None = None
    briefing_json_path: str | None = None
    if not skip_briefing and briefing_inputs:
        try:
            report = build_briefing_report(
                briefing_inputs,
                as_of_date=ref_date_str,
                use_llm=use_llm_briefing,
                narrative_fn=narrative_fn,
                previous_report=previous_briefing,
            )
            paths = save_daily_briefing(report, output_dir=reports_dir)
            briefing_html_path = str(paths.html_path)
            briefing_json_path = str(paths.json_path)
        except Exception as exc:
            logger.exception("Stage 4 daily briefing generation failed: %s", exc)

    finished_dt = datetime.now(timezone.utc)
    summary = DailyRunSummary(
        run_id=run_id,
        started_at=started_dt.isoformat(),
        finished_at=finished_dt.isoformat(),
        as_of_date=ref_date_str,
        duration_sec=round(time.monotonic() - t0, 3),
        total_tickers=len(ticker_results),
        succeeded_tickers=sum(1 for r in ticker_results if r.status == "OK"),
        failed_tickers=sum(1 for r in ticker_results if r.status == "ERROR"),
        total_new_files=sum(r.new_files_count for r in ticker_results),
        total_rule_diffs=sum(r.rule_diffs_count for r in ticker_results),
        total_rule_alerts_sent=sum(r.rule_alerts_sent for r in ticker_results),
        total_evaluated_rules=sum(r.evaluated_rules for r in ticker_results),
        total_data_alerts_sent=sum(r.data_alerts_sent for r in ticker_results),
        total_db_gaps=sum(r.db_gaps_count for r in ticker_results),
        briefing_html_path=briefing_html_path,
        briefing_json_path=briefing_json_path,
        options={
            "skip_rule_update": skip_rule_update,
            "skip_monitor": skip_monitor,
            "skip_briefing": skip_briefing,
            "prefer_llm_extract": prefer_llm_extract,
            "prefer_llm_monitor": prefer_llm_monitor,
            "use_llm_briefing": use_llm_briefing,
            "use_live_db": use_live_db,
            "demo_trigger": demo_trigger,
            "enable_external_fallback": enable_external_fallback,
            "strict_rule_update": strict_rule_update,
            "force_synthesis": force_synthesis,
        },
        results=ticker_results,
    )

    if write_log:
        record_daily_run(summary, runs_log_path=runs_log_path)

    return summary


def format_daily_summary(summary: DailyRunSummary) -> str:
    """콘솔 출력용 일괄 실행 요약 텍스트를 생성한다."""
    lines = [
        f"=== HR-AX Daily Run ({summary.run_id}) | as_of={summary.as_of_date} | {summary.duration_sec:.2f}s ===",
        f"종목: {summary.succeeded_tickers}/{summary.total_tickers} 성공 (실패 {summary.failed_tickers})",
        f"룰 업데이트: 신규 파일 {summary.total_new_files}건 | Diff {summary.total_rule_diffs}건 | 룰 알림 {summary.total_rule_alerts_sent}건",
        f"모니터링: 평가 {summary.total_evaluated_rules}건 | 데이터 알림 {summary.total_data_alerts_sent}건 | DB Gap {summary.total_db_gaps}건",
        *(
            [f"데일리 브리핑: {summary.briefing_html_path}"]
            if summary.briefing_html_path
            else []
        ),
        "",
    ]
    for r in summary.results:
        label = f"{r.ticker} ({r.company})" if r.company else r.ticker
        if r.status == "ERROR":
            lines.append(f"  [ERROR] {label} ({r.duration_sec:.2f}s) -> {r.error}")
            continue
        upd_part = (
            f"1A-2: files={r.new_files_count}, diffs={r.rule_diffs_count}, "
            f"rule_alerts={r.rule_alerts_sent} ({r.synth_mode or '-'})"
            if r.rule_update_executed
            else "1A-2: skipped"
        )
        mon_part = (
            f"Stage3: eval={r.evaluated_rules}, skip={r.skipped_rules}, "
            f"alerts={r.data_alerts_sent}/{r.data_alerts_triggered}, gaps={r.db_gaps_count}"
            if r.monitor_executed
            else "Stage3: skipped"
        )
        lines.append(f"  [OK] {label} ({r.duration_sec:.2f}s) | {upd_part} | {mon_part}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m engine.run_daily",
        description="HR-AX Monitor 전체 종목 일괄 실행 CLI (Stage 1A→1B→2 증분 반영 + Stage 3 데일리 모니터링)",
    )
    parser.add_argument(
        "--tickers",
        nargs="+",
        default=None,
        help="실행할 종목 코드 목록 (미지정 시 research/, specs/, rules/ 전체 자동 탐색)",
    )
    parser.add_argument(
        "--as-of-date",
        default=None,
        help="기준일 YYYY-MM-DD (기본값: 오늘)",
    )
    parser.add_argument("--research-dir", type=Path, default=DEFAULT_RESEARCH_DIR)
    parser.add_argument("--specs-dir", type=Path, default=DEFAULT_SPECS_DIR)
    parser.add_argument("--rules-dir", type=Path, default=DEFAULT_RULES_DIR)
    parser.add_argument("--history-path", type=Path, default=DEFAULT_ALERTS_HISTORY_PATH)
    parser.add_argument("--gaps-path", type=Path, default=DEFAULT_DB_GAPS_PATH)
    parser.add_argument("--runs-log-path", type=Path, default=DEFAULT_RUNS_LOG_PATH)
    parser.add_argument("--reports-dir", type=Path, default=DEFAULT_DAILY_REPORTS_DIR)

    parser.add_argument(
        "--skip-briefing",
        action="store_true",
        help="Stage 4 데일리 브리핑 파일 생성 생략",
    )

    parser.add_argument(
        "--monitor-only",
        action="store_true",
        help="Stage 1A→1B→2 룰 업데이트를 생략하고 Stage 3 모니터링만 실행",
    )
    parser.add_argument(
        "--update-only",
        action="store_true",
        help="Stage 3 모니터링을 생략하고 Stage 1A→1B→2 룰 업데이트만 실행",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Stage 1A/1B에서 LLM 대신 오프라인 폴백 사용",
    )
    parser.add_argument(
        "--prefer-llm-monitor",
        action="store_true",
        help="Stage 3 Track A에도 LLM 모니터링 에이전트 우선 사용",
    )
    parser.add_argument(
        "--no-live-db",
        action="store_true",
        help="invest_wiki 실DB 대신 시연/모의 데이터 모드 사용",
    )
    parser.add_argument(
        "--demo-trigger",
        action="store_true",
        help="시연용 트리거 활성화",
    )
    parser.add_argument(
        "--no-external-fallback",
        action="store_true",
        help="DB 미보유/노후화 시 외부(Yahoo/RSS/OpenDART) 보충 조회 비활성화",
    )
    parser.add_argument(
        "--news-lookback-days",
        type=int,
        default=7,
        help="Google News RSS 최근 기사 조회 기간(일, 기본값: 7, 0 이하이면 제한 없음)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="일부 증권사 추출 실패 시 해당 종목 Stage 1B 중단",
    )
    parser.add_argument(
        "--force-synthesis",
        action="store_true",
        help="입력 지문이 동일해도 Stage 1B 강제 재종합",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=1,
        help="Stage 1A 증권사 병렬 추출 워커 수 (기본값: 1)",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="logs/runs.jsonl 기록 생략",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="콘솔 출력을 JSON 형식으로 출력",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = _build_parser().parse_args(argv)

    summary = run_daily(
        tickers=args.tickers,
        as_of_date=args.as_of_date,
        research_dir=args.research_dir,
        specs_dir=args.specs_dir,
        rules_dir=args.rules_dir,
        history_path=args.history_path,
        gaps_path=args.gaps_path,
        runs_log_path=args.runs_log_path,
        reports_dir=args.reports_dir,
        skip_rule_update=args.monitor_only,
        skip_monitor=args.update_only,
        skip_briefing=args.skip_briefing,
        prefer_llm_extract=not args.no_llm,
        prefer_llm_monitor=args.prefer_llm_monitor,
        use_llm_briefing=not args.no_llm,
        use_live_db=not args.no_live_db,
        demo_trigger=args.demo_trigger,
        enable_external_fallback=not args.no_external_fallback,
        news_lookback_days=args.news_lookback_days,
        strict_rule_update=args.strict,
        force_synthesis=args.force_synthesis,
        max_workers=max(1, args.max_workers),
        write_log=not args.no_log,
    )

    if args.json_output:
        print(json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        print(format_daily_summary(summary))

    return 1 if summary.failed_tickers > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
