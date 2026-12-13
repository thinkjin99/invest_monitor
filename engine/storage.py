from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from engine.schemas import AlertPayload, AssumptionRule

DEFAULT_RULES_DIR = Path("rules")
DEFAULT_ALERTS_HISTORY_PATH = Path("alerts/history.json")


def _atomic_write_text(path: Path, content: str) -> None:
    """임시 파일 작성 후 atomic rename으로 파일 손상을 방지한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _rules_file_path(ticker: str, rules_dir: Path = DEFAULT_RULES_DIR) -> Path:
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")
    return rules_dir / f"{safe_ticker}.json"


def load_rules(ticker: str, rules_dir: Path = DEFAULT_RULES_DIR) -> list[AssumptionRule]:
    """종목별 JSON 파일(rules/{ticker}.json)에서 가설 목록을 로드한다."""
    path = _rules_file_path(ticker, rules_dir)
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Invalid rules file format in {path}: expected JSON array")
    return [AssumptionRule.model_validate(item) for item in raw]


def save_rules(
    ticker: str,
    rules: list[AssumptionRule],
    rules_dir: Path = DEFAULT_RULES_DIR,
) -> Path:
    """종목별 JSON 파일에 가설 목록을 안전하게 저장한다."""
    path = _rules_file_path(ticker, rules_dir)
    serialized = [rule.model_dump(mode="json") for rule in rules]
    _atomic_write_text(path, json.dumps(serialized, ensure_ascii=False, indent=2) + "\n")
    return path


def next_versioned_path(directory: Path, stem: str, suffix: str) -> Path:
    """동일 날짜에 여러 번 변경되어도 덮어쓰지 않고 _v2, _v3 순번으로 새 경로를 반환한다."""
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    version = 2
    while True:
        candidate = directory / f"{stem}_v{version}{suffix}"
        if not candidate.exists():
            return candidate
        version += 1


def save_rules_snapshot(
    ticker: str,
    rules: list[AssumptionRule],
    as_of_date: str,
    rules_dir: Path = DEFAULT_RULES_DIR,
) -> Path:
    """구조적 Diff 및 감사 추적용으로 rules/history/{ticker}_{as_of_date}[_vN].json 스냅샷을 저장한다."""
    safe_ticker = ticker.strip()
    if not safe_ticker:
        raise ValueError("ticker must not be empty")
    safe_date = as_of_date.strip()[:10]
    snapshot_path = next_versioned_path(
        rules_dir / "history",
        f"{safe_ticker}_{safe_date}",
        ".json",
    )
    serialized = [rule.model_dump(mode="json") for rule in rules]
    _atomic_write_text(snapshot_path, json.dumps(serialized, ensure_ascii=False, indent=2) + "\n")
    return snapshot_path


@dataclass(frozen=True)
class UpsertResult:
    ticker: str
    path: Path
    inserted: int
    updated: int
    total: int


def upsert_rules(
    ticker: str,
    incoming_rules: list[AssumptionRule],
    rules_dir: Path = DEFAULT_RULES_DIR,
) -> UpsertResult:
    """hypothesis_id 기준으로 기존 가설을 갱신(Update)하고 신규 가설을 추가(Insert)한다."""
    existing_rules = load_rules(ticker, rules_dir)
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
    path = save_rules(ticker, merged, rules_dir)
    return UpsertResult(
        ticker=ticker,
        path=path,
        inserted=inserted,
        updated=updated,
        total=len(merged),
    )


def compute_alert_hash(alert: AlertPayload) -> str:
    """동일 조건·동일 날짜의 반복 알람을 차단하기 위한 결정론적 해시를 생성한다.

    수치형 알람은 장중 미세 관측치 변동으로 인한 당일 중복 발송을 막기 위해
    summary 전체 대신 조건(operator, target) 기준으로 해시를 고정한다.
    룰 변경 알림(RULE_ADDED / RULE_MODIFIED / RULE_REMOVED)은 변경 유형과 핵심 변경 필드 기준으로 해시를 고정한다.
    """
    checked_date = alert.checked_at[:10]
    details = alert.details or {}

    if alert.alert_state in {"RULE_ADDED", "RULE_MODIFIED", "RULE_REMOVED"}:
        change_type = str(details.get("change_type") or alert.alert_state)
        changed_fields = sorted(str(f) for f in details.get("changed_fields", []))
        after_repr = json.dumps(details.get("after", {}), ensure_ascii=False, sort_keys=True)
        dedup_scope = f"rule_change:{change_type}:{','.join(changed_fields)}:{after_repr}"
    elif "matched_articles" in details and isinstance(details["matched_articles"], list) and details["matched_articles"]:
        first_art = details["matched_articles"][0]
        dedup_scope = f"event:{first_art.get('article_id') or first_art.get('title') or alert.summary}"
    elif "target" in details or "operator" in details:
        dedup_scope = f"numeric:{details.get('operator', '')}:{details.get('target', '')}"
    else:
        dedup_scope = alert.summary

    canonical_payload = {
        "hypothesis_id": alert.hypothesis_id,
        "ticker": alert.ticker,
        "alert_state": alert.alert_state,
        "checked_date": checked_date,
        "dedup_scope": dedup_scope,
    }
    raw = json.dumps(canonical_payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_alert_history(
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
) -> list[dict]:
    """alerts/history.json에서 발송된 알람 이력을 로드한다."""
    if not history_path.exists():
        return []
    raw = json.loads(history_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Invalid alert history format in {history_path}")
    return raw


def is_duplicate_alert(
    alert: AlertPayload,
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
) -> bool:
    """동일 alert_hash가 이미 history.json에 존재하는지 확인한다."""
    alert_hash = compute_alert_hash(alert)
    history = load_alert_history(history_path)
    return any(entry.get("alert_hash") == alert_hash for entry in history)


@dataclass(frozen=True)
class SendAlertResult:
    sent: bool
    duplicate_blocked: bool
    alert_hash: str
    history_path: Path


def send_alert(
    alert: AlertPayload,
    history_path: Path = DEFAULT_ALERTS_HISTORY_PATH,
    notifier: Callable[[AlertPayload], None] | None = None,
) -> SendAlertResult:
    """중복 여부를 검증하고 미발송 건에 한해 알림을 전달 및 이력에 기록한다."""
    alert_hash = compute_alert_hash(alert)
    history = load_alert_history(history_path)

    if any(entry.get("alert_hash") == alert_hash for entry in history):
        return SendAlertResult(
            sent=False,
            duplicate_blocked=True,
            alert_hash=alert_hash,
            history_path=history_path,
        )

    if notifier is not None:
        notifier(alert)

    record = {
        "alert_hash": alert_hash,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "payload": alert.model_dump(mode="json"),
    }
    history.append(record)
    _atomic_write_text(
        history_path,
        json.dumps(history, ensure_ascii=False, indent=2) + "\n",
    )

    return SendAlertResult(
        sent=True,
        duplicate_blocked=False,
        alert_hash=alert_hash,
        history_path=history_path,
    )
