from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DB_CANDIDATES: tuple[Path, ...] = (
    _PROJECT_ROOT / "data" / "local" / "financial_agent.db",
    _PROJECT_ROOT.parent / "invest_wiki" / "data" / "local" / "financial_agent.db",
)


def get_db_path() -> Path | None:
    """읽기 전용 로컬 금융 DB 경로를 탐색한다 (INVEST_WIKI_DB_PATH 우선, 미존재 시 None)."""
    env_path = (os.getenv("INVEST_WIKI_DB_PATH") or "").strip()
    if env_path:
        path = Path(env_path).expanduser()
        return path if path.exists() else None
    for candidate in _DEFAULT_DB_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_ref_date(as_of_date: str | date | None) -> date:
    if isinstance(as_of_date, date):
        return as_of_date
    if isinstance(as_of_date, str) and as_of_date.strip():
        return date.fromisoformat(as_of_date.strip()[:10])
    return date.today()


def shift_months(ref_date: date, lag_months: int) -> str:
    """기준일에서 lag_months만큼 이전의 YYYY-MM 문자열을 반환한다."""
    total_months = ref_date.year * 12 + (ref_date.month - 1) - max(lag_months, 0)
    year, month_zero = divmod(total_months, 12)
    return f"{year:04d}-{month_zero + 1:02d}"


def compute_staleness_days(as_of_str: str | None, ref_date: date) -> int | None:
    if not as_of_str or len(as_of_str.strip()) < 10:
        return None
    try:
        obs_date = date.fromisoformat(as_of_str.strip()[:10])
    except ValueError:
        return None
    return max((ref_date - obs_date).days, 0)


def query_macro_indicator_from_db(
    indicator_name: str,
    lag_months: int = 0,
    as_of_date: str | date | None = None,
    max_staleness_days: int = 7,
) -> dict[str, Any] | None:
    """financial_agent.db의 macro_indicator_values에서 지표를 읽기 전용 조회한다.

    lag_months > 0인 경우 단순 행 인덱스가 아니라 YYYY-MM 월별 평균을 집계해
    기준일 기준 정확히 lag_months 이전 월을 조회한다.
    """
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)

    with _connect_readonly(db_path) as conn:
        if lag_months > 0:
            target_month = shift_months(ref_date, lag_months)
            monthly_rows = conn.execute(
                """
                SELECT
                    substr(miv.period, 1, 7) AS ym,
                    AVG(miv.value) AS avg_value,
                    MAX(miv.data_as_of) AS max_as_of,
                    COUNT(*) AS sample_count,
                    MAX(miv.unit) AS unit,
                    MAX(mi.indicator_name) AS indicator_name
                FROM macro_indicator_values miv
                JOIN macro_indicators mi ON mi.macro_indicator_id = miv.macro_indicator_id
                WHERE mi.indicator_name = ? AND miv.value IS NOT NULL
                GROUP BY substr(miv.period, 1, 7)
                ORDER BY ym DESC
                """,
                (indicator_name,),
            ).fetchall()

            if not monthly_rows:
                return None

            matched = next((r for r in monthly_rows if r["ym"] == target_month), None)
            if matched is not None:
                obs_as_of = str(matched["max_as_of"])
                return {
                    "value": round(float(matched["avg_value"]), 4),
                    "unit": str(matched["unit"] or ""),
                    "as_of": obs_as_of,
                    "reference_period": str(matched["ym"]),
                    "target_period": target_month,
                    "sample_count": int(matched["sample_count"]),
                    "indicator_name": str(matched["indicator_name"]),
                    "db_source": str(db_path.name),
                    "staleness_days": 0,
                    "is_stale": False,
                    "staleness_reason": None,
                }

            latest = monthly_rows[0]
            latest_as_of = str(latest["max_as_of"])
            staleness = compute_staleness_days(latest_as_of, ref_date)
            return {
                "value": round(float(latest["avg_value"]), 4),
                "unit": str(latest["unit"] or ""),
                "as_of": latest_as_of,
                "reference_period": str(latest["ym"]),
                "target_period": target_month,
                "sample_count": int(latest["sample_count"]),
                "indicator_name": str(latest["indicator_name"]),
                "db_source": str(db_path.name),
                "staleness_days": staleness,
                "is_stale": True,
                "staleness_reason": f"target_month_missing:{target_month} (latest_db={latest['ym']})",
            }

        row = conn.execute(
            """
            SELECT miv.data_as_of, miv.period, miv.value, miv.unit, mi.indicator_name
            FROM macro_indicator_values miv
            JOIN macro_indicators mi ON mi.macro_indicator_id = miv.macro_indicator_id
            WHERE mi.indicator_name = ?
              AND miv.value IS NOT NULL
              AND substr(miv.period, 1, 10) <= ?
            ORDER BY miv.data_as_of DESC
            LIMIT 1
            """,
            (indicator_name, ref_date.isoformat()),
        ).fetchone()

    if row is None:
        return None

    obs_as_of = str(row["data_as_of"])
    staleness = compute_staleness_days(obs_as_of, ref_date)
    is_stale = staleness is not None and staleness > max_staleness_days
    return {
        "value": float(row["value"]),
        "unit": str(row["unit"] or ""),
        "as_of": obs_as_of,
        "reference_period": str(row["period"]),
        "indicator_name": str(row["indicator_name"]),
        "db_source": str(db_path.name),
        "staleness_days": staleness,
        "is_stale": is_stale,
        "staleness_reason": f"exceeded_{max_staleness_days}d" if is_stale else None,
    }


def query_latest_wti_from_db(
    lag_months: int = 0,
    as_of_date: str | date | None = None,
) -> dict[str, Any] | None:
    """financial_agent.db의 macro_indicator_values에서 WTI 시계열을 읽기 전용으로 조회한다."""
    res = query_macro_indicator_from_db(
        indicator_name="WTI Crude Oil Futures",
        lag_months=lag_months,
        as_of_date=as_of_date,
        max_staleness_days=45 if lag_months > 0 else 7,
    )
    if res is not None:
        res["unit"] = "USD/bbl"
    return res


def query_stock_info_from_db(ticker: str) -> dict[str, Any] | None:
    """financial_agent.db의 stocks 테이블에서 종목 기본 정보를 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    with _connect_readonly(db_path) as conn:
        row = conn.execute(
            "SELECT code, name, market, l1_industry, market_cap_krw FROM stocks WHERE code = ?",
            (ticker,),
        ).fetchone()

    if row is None:
        return None

    return {
        "code": str(row["code"]),
        "name": str(row["name"]),
        "market": str(row["market"]),
        "l1_industry": str(row["l1_industry"]),
        "market_cap_krw": float(row["market_cap_krw"]) if row["market_cap_krw"] is not None else None,
    }


def query_stock_price_from_db(
    ticker: str,
    as_of_date: str | date | None = None,
    max_staleness_days: int = 7,
) -> dict[str, Any] | None:
    """financial_agent.db의 stock_daily_ohlcv에서 최신 종가를 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)
    with _connect_readonly(db_path) as conn:
        row = conn.execute(
            """
            SELECT code, trade_date, close
            FROM stock_daily_ohlcv
            WHERE code = ? AND close IS NOT NULL AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 1
            """,
            (ticker, ref_date.isoformat()),
        ).fetchone()

    if row is None:
        return None

    trade_date = str(row["trade_date"])
    staleness = compute_staleness_days(trade_date, ref_date)
    is_stale = staleness is not None and staleness > max_staleness_days
    return {
        "value": float(row["close"]),
        "unit": "KRW",
        "as_of": trade_date,
        "db_source": str(db_path.name),
        "staleness_days": staleness,
        "is_stale": is_stale,
        "staleness_reason": f"exceeded_{max_staleness_days}d" if is_stale else None,
    }


def query_latest_dart_filing_from_db(
    ticker: str,
    keyword: str | None = None,
    as_of_date: str | date | None = None,
    max_staleness_days: int = 90,
) -> dict[str, Any] | None:
    """financial_agent.db의 dart_filings에서 최신 공시 내역을 읽기 전용으로 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)

    ref_iso = ref_date.isoformat()

    with _connect_readonly(db_path) as conn:
        if keyword:
            row = conn.execute(
                """
                SELECT receipt_no, report_name, filing_type, disclosure_datetime, period_end, source_url
                FROM dart_filings
                WHERE code = ? AND report_name LIKE ? AND substr(disclosure_datetime, 1, 10) <= ?
                ORDER BY disclosure_datetime DESC
                LIMIT 1
                """,
                (ticker, f"%{keyword}%", ref_iso),
            ).fetchone()
        else:
            row = None

        if row is None:
            row = conn.execute(
                """
                SELECT receipt_no, report_name, filing_type, disclosure_datetime, period_end, source_url
                FROM dart_filings
                WHERE code = ? AND substr(disclosure_datetime, 1, 10) <= ?
                ORDER BY disclosure_datetime DESC
                LIMIT 1
                """,
                (ticker, ref_iso),
            ).fetchone()

    if row is None:
        return None

    disc_dt = str(row["disclosure_datetime"] or "")
    staleness = compute_staleness_days(disc_dt, ref_date)
    is_stale = staleness is not None and staleness > max_staleness_days
    return {
        "receipt_no": str(row["receipt_no"]),
        "report_name": str(row["report_name"]),
        "filing_type": str(row["filing_type"] or ""),
        "disclosure_datetime": disc_dt,
        "period_end": str(row["period_end"] or ""),
        "source_url": str(row["source_url"] or ""),
        "staleness_days": staleness,
        "is_stale": is_stale,
        "db_source": str(db_path.name),
    }


def query_recent_dart_filings_from_db(
    ticker: str,
    as_of_date: str | date | None = None,
    max_staleness_days: int = 90,
    limit: int = 15,
) -> dict[str, Any] | None:
    """financial_agent.db의 dart_filings에서 특정 종목의 최근 공시 목록을 읽기 전용으로 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)
    ref_iso = ref_date.isoformat()
    with _connect_readonly(db_path) as conn:
        rows = conn.execute(
            """
            SELECT receipt_no, report_name, filing_type, disclosure_datetime, period_end, source_url
            FROM dart_filings
            WHERE code = ? AND substr(disclosure_datetime, 1, 10) <= ?
            ORDER BY disclosure_datetime DESC
            LIMIT ?
            """,
            (ticker, ref_iso, max(1, int(limit))),
        ).fetchall()

    if not rows:
        return None

    latest_dt = str(rows[0]["disclosure_datetime"] or "")
    staleness = compute_staleness_days(latest_dt, ref_date)
    is_stale = staleness is not None and staleness > max_staleness_days

    filings: list[dict[str, Any]] = []
    for row in rows:
        disc_dt = str(row["disclosure_datetime"] or "")
        filing_type = str(row["filing_type"] or "")
        period_end = str(row["period_end"] or "")
        snippet_parts = [p for p in (filing_type, f"기준기간:{period_end}" if period_end else "") if p]
        filings.append(
            {
                "article_id": str(row["receipt_no"]),
                "title": str(row["report_name"]),
                "published_at": disc_dt,
                "url": str(row["source_url"] or ""),
                "snippet": " | ".join(snippet_parts),
                "filing_type": filing_type,
                "period_end": period_end,
            }
        )

    return {
        "filings": filings,
        "latest_disclosure_datetime": latest_dt,
        "staleness_days": staleness,
        "is_stale": is_stale,
        "db_source": str(db_path.name),
    }


def query_articles_from_db(
    keywords: list[str],
    as_of_date: str | date | None = None,
    max_staleness_days: int = 14,
    limit: int = 10,
) -> dict[str, Any] | None:
    """financial_agent.db의 external_articles에서 키워드 기반 뉴스 기사를 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)
    ref_iso = ref_date.isoformat()
    clean_kws = [k.strip() for k in keywords if k and k.strip()]

    with _connect_readonly(db_path) as conn:
        latest_row = conn.execute(
            """
            SELECT MAX(published_at) AS latest_pub
            FROM external_articles
            WHERE published_at LIKE '20__-%' AND substr(published_at, 1, 10) <= ?
            """,
            (ref_iso,),
        ).fetchone()
        db_latest = str(latest_row["latest_pub"]) if latest_row and latest_row["latest_pub"] else None

        articles: list[dict[str, Any]] = []
        if clean_kws:
            clauses = " OR ".join(
                "(title LIKE ? OR body_excerpt LIKE ? OR body_text LIKE ?)"
                for _ in clean_kws
            )
            params: list[Any] = []
            for kw in clean_kws:
                like = f"%{kw}%"
                params.extend([like, like, like])
            params.extend([ref_iso, limit])
            rows = conn.execute(
                f"""
                SELECT article_id, title, url, publisher, published_at, body_excerpt
                FROM external_articles
                WHERE ({clauses}) AND substr(published_at, 1, 10) <= ?
                ORDER BY published_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            for r in rows:
                articles.append(
                    {
                        "article_id": str(r["article_id"]),
                        "title": str(r["title"] or ""),
                        "url": str(r["url"] or ""),
                        "publisher": str(r["publisher"] or ""),
                        "published_at": str(r["published_at"] or ""),
                        "snippet": str(r["body_excerpt"] or "")[:240],
                    }
                )

    staleness = compute_staleness_days(db_latest, ref_date)
    is_stale = staleness is None or staleness > max_staleness_days
    return {
        "articles": articles,
        "db_latest_published_at": db_latest,
        "staleness_days": staleness,
        "is_stale": is_stale,
        "staleness_reason": f"exceeded_{max_staleness_days}d" if is_stale else None,
        "db_source": str(db_path.name),
    }


def _summarize_monthly_series(series: list[dict[str, Any]]) -> dict[str, Any]:
    if not series:
        return {"count": 0, "avg_all": None, "avg_recent_4m": None, "latest_period": None, "latest_value": None}
    vals = [float(p["value"]) for p in series]
    recent4 = vals[-4:] if len(vals) >= 4 else vals
    return {
        "count": len(vals),
        "avg_all": round(sum(vals) / len(vals), 4),
        "avg_recent_4m": round(sum(recent4) / len(recent4), 4),
        "min_value": round(min(vals), 4),
        "max_value": round(max(vals), 4),
        "latest_period": series[-1]["period"],
        "latest_value": vals[-1],
    }


def query_macro_series_from_db(
    indicator_name: str,
    months: int = 12,
    as_of_date: str | date | None = None,
    max_staleness_days: int = 45,
) -> dict[str, Any] | None:
    """financial_agent.db의 macro_indicator_values에서 최근 N개월 월평균 시계열을 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)
    ref_ym = ref_date.strftime("%Y-%m")
    n_months = max(int(months), 1)

    with _connect_readonly(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                substr(miv.period, 1, 7) AS ym,
                AVG(miv.value) AS avg_value,
                MAX(miv.data_as_of) AS max_as_of,
                COUNT(*) AS sample_count,
                MAX(miv.unit) AS unit
            FROM macro_indicator_values miv
            JOIN macro_indicators mi ON mi.macro_indicator_id = miv.macro_indicator_id
            WHERE mi.indicator_name = ?
              AND miv.value IS NOT NULL
              AND substr(miv.period, 1, 7) <= ?
            GROUP BY substr(miv.period, 1, 7)
            ORDER BY ym DESC
            LIMIT ?
            """,
            (indicator_name, ref_ym, n_months),
        ).fetchall()

    if not rows:
        return None

    ordered = list(reversed(rows))
    series = [
        {
            "period": str(r["ym"]),
            "value": round(float(r["avg_value"]), 4),
            "sample_count": int(r["sample_count"]),
        }
        for r in ordered
    ]
    latest_as_of = str(ordered[-1]["max_as_of"])
    staleness = compute_staleness_days(latest_as_of, ref_date)
    is_stale = (
        (staleness is not None and staleness > max_staleness_days)
        or len(series) < min(n_months, 4)
    )
    return {
        "indicator_name": indicator_name,
        "unit": str(ordered[-1]["unit"] or ""),
        "months_requested": n_months,
        "series": series,
        "summary": _summarize_monthly_series(series),
        "as_of": latest_as_of,
        "staleness_days": staleness,
        "is_stale": is_stale,
        "staleness_reason": (
            f"insufficient_months:{len(series)}/{n_months}"
            if len(series) < min(n_months, 4)
            else (f"exceeded_{max_staleness_days}d" if is_stale else None)
        ),
        "db_source": str(db_path.name),
    }


def query_stock_series_from_db(
    ticker: str,
    days: int = 30,
    as_of_date: str | date | None = None,
    max_staleness_days: int = 7,
) -> dict[str, Any] | None:
    """financial_agent.db의 stock_daily_ohlcv에서 최근 N거래일 종가 시계열을 조회한다."""
    db_path = get_db_path()
    if db_path is None:
        return None

    ref_date = _parse_ref_date(as_of_date)
    n_days = max(int(days), 1)

    with _connect_readonly(db_path) as conn:
        rows = conn.execute(
            """
            SELECT trade_date, close
            FROM stock_daily_ohlcv
            WHERE code = ? AND close IS NOT NULL AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            (ticker, ref_date.isoformat(), n_days),
        ).fetchall()

    if not rows:
        return None

    ordered = list(reversed(rows))
    series = [{"date": str(r["trade_date"]), "close": float(r["close"])} for r in ordered]
    closes = [p["close"] for p in series]
    latest_date = series[-1]["date"]
    staleness = compute_staleness_days(latest_date, ref_date)
    is_stale = staleness is not None and staleness > max_staleness_days
    return {
        "ticker": ticker,
        "unit": "KRW",
        "days_requested": n_days,
        "series": series,
        "summary": {
            "count": len(closes),
            "avg_close": round(sum(closes) / len(closes), 2),
            "min_close": min(closes),
            "max_close": max(closes),
            "latest_date": latest_date,
            "latest_close": closes[-1],
        },
        "as_of": latest_date,
        "staleness_days": staleness,
        "is_stale": is_stale,
        "staleness_reason": f"exceeded_{max_staleness_days}d" if is_stale else None,
        "db_source": str(db_path.name),
    }
