from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from typing import Any, Callable

from mcp_servers.db_readonly import shift_months

logger = logging.getLogger("hr_ax_monitor.external_fetcher")

HttpGetFn = Callable[[str], bytes]


def _default_http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 hr-ax-monitor/0.1",
            "Accept": "application/json,application/xml,text/xml,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_ref_date(as_of_date: str | date | None) -> date:
    if isinstance(as_of_date, date):
        return as_of_date
    if isinstance(as_of_date, str) and as_of_date.strip():
        return date.fromisoformat(as_of_date.strip()[:10])
    return date.today()


def fetch_yahoo_macro(
    symbol: str,
    *,
    lag_months: int = 0,
    as_of_date: str | date | None = None,
    unit: str = "",
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """Yahoo Finance Chart API에서 거시/환율/원자재 지표를 직접 조회한다."""
    getter = http_get or _default_http_get
    ref_date = _parse_ref_date(as_of_date)
    encoded = urllib.parse.quote(symbol, safe="")
    range_param = "2y" if lag_months > 0 else "5d"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={range_param}&interval=1d"

    raw_bytes = getter(url)
    payload = json.loads(raw_bytes.decode("utf-8"))
    result = payload["chart"]["result"][0]
    meta = result.get("meta", {})
    timestamps = result.get("timestamp") or []
    closes = (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []

    points: list[tuple[date, float]] = []
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        obs_dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
        points.append((obs_dt, float(close)))

    if lag_months > 0:
        target_month = shift_months(ref_date, lag_months)
        month_vals = [val for dt, val in points if dt.strftime("%Y-%m") == target_month]
        if not month_vals:
            raise ValueError(
                f"Yahoo Finance returned no data points for {symbol} in target month {target_month}"
            )
        avg_val = round(sum(month_vals) / len(month_vals), 4)
        return {
            "value": avg_val,
            "unit": unit,
            "as_of": ref_date.isoformat(),
            "reference_period": target_month,
            "sample_count": len(month_vals),
            "external_source": f"yahoo_finance:{symbol}",
        }

    if points:
        latest_dt, latest_val = points[-1]
        return {
            "value": round(latest_val, 4),
            "unit": unit,
            "as_of": latest_dt.isoformat(),
            "reference_period": latest_dt.isoformat(),
            "external_source": f"yahoo_finance:{symbol}",
        }

    market_price = meta.get("regularMarketPrice")
    if market_price is not None:
        return {
            "value": round(float(market_price), 4),
            "unit": unit,
            "as_of": ref_date.isoformat(),
            "reference_period": ref_date.isoformat(),
            "external_source": f"yahoo_finance:{symbol}",
        }

    raise ValueError(f"Yahoo Finance returned empty price series for {symbol}")


def fetch_yahoo_kr_stock(
    ticker: str,
    *,
    as_of_date: str | date | None = None,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """국내 상장 종목(.KS / .KQ)의 최신 종가를 Yahoo Finance에서 직접 조회한다."""
    last_err: Exception | None = None
    for suffix in (".KS", ".KQ"):
        try:
            res = fetch_yahoo_macro(
                f"{ticker}{suffix}",
                lag_months=0,
                as_of_date=as_of_date,
                unit="KRW",
                http_get=http_get,
            )
            return res
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Failed to fetch KR stock {ticker} from Yahoo Finance: {last_err}")


def fetch_yahoo_macro_series(
    symbol: str,
    *,
    months: int = 12,
    as_of_date: str | date | None = None,
    unit: str = "",
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """Yahoo Finance Chart API에서 최근 N개월 월평균 시계열을 조회한다."""
    getter = http_get or _default_http_get
    ref_date = _parse_ref_date(as_of_date)
    n_months = max(int(months), 1)
    range_param = "5y" if n_months > 20 else "2y"
    encoded = urllib.parse.quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={range_param}&interval=1d"

    raw_bytes = getter(url)
    payload = json.loads(raw_bytes.decode("utf-8"))
    result = payload["chart"]["result"][0]
    timestamps = result.get("timestamp") or []
    closes = (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []

    by_month: dict[str, list[float]] = {}
    latest_dt: date | None = None
    ref_ym = ref_date.strftime("%Y-%m")
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        obs_dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
        ym = obs_dt.strftime("%Y-%m")
        if ym > ref_ym:
            continue
        by_month.setdefault(ym, []).append(float(close))
        if latest_dt is None or obs_dt > latest_dt:
            latest_dt = obs_dt

    if not by_month:
        raise ValueError(f"Yahoo Finance returned empty monthly series for {symbol}")

    sorted_yms = sorted(by_month.keys())[-n_months:]
    series = [
        {
            "period": ym,
            "value": round(sum(by_month[ym]) / len(by_month[ym]), 4),
            "sample_count": len(by_month[ym]),
        }
        for ym in sorted_yms
    ]
    vals = [p["value"] for p in series]
    recent4 = vals[-4:] if len(vals) >= 4 else vals
    return {
        "unit": unit,
        "months_requested": n_months,
        "series": series,
        "summary": {
            "count": len(vals),
            "avg_all": round(sum(vals) / len(vals), 4),
            "avg_recent_4m": round(sum(recent4) / len(recent4), 4),
            "min_value": round(min(vals), 4),
            "max_value": round(max(vals), 4),
            "latest_period": series[-1]["period"],
            "latest_value": vals[-1],
        },
        "as_of": latest_dt.isoformat() if latest_dt else ref_date.isoformat(),
        "external_source": f"yahoo_finance:{symbol}",
    }


def fetch_yahoo_kr_stock_series(
    ticker: str,
    *,
    days: int = 30,
    as_of_date: str | date | None = None,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """국내 상장 종목(.KS / .KQ)의 최근 N거래일 종가 시계열을 Yahoo Finance에서 조회한다."""
    getter = http_get or _default_http_get
    ref_date = _parse_ref_date(as_of_date)
    n_days = max(int(days), 1)
    range_param = "1y" if n_days > 60 else "3mo"
    last_err: Exception | None = None

    for suffix in (".KS", ".KQ"):
        symbol = f"{ticker}{suffix}"
        try:
            encoded = urllib.parse.quote(symbol, safe="")
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={range_param}&interval=1d"
            payload = json.loads(getter(url).decode("utf-8"))
            result = payload["chart"]["result"][0]
            timestamps = result.get("timestamp") or []
            closes = (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            pts: list[dict[str, Any]] = []
            for ts, close in zip(timestamps, closes):
                if close is None:
                    continue
                obs_dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
                if obs_dt <= ref_date:
                    pts.append({"date": obs_dt.isoformat(), "close": round(float(close), 2)})
            if not pts:
                raise ValueError(f"Empty price series for {symbol}")
            series = pts[-n_days:]
            close_vals = [p["close"] for p in series]
            return {
                "ticker": ticker,
                "unit": "KRW",
                "days_requested": n_days,
                "series": series,
                "summary": {
                    "count": len(close_vals),
                    "avg_close": round(sum(close_vals) / len(close_vals), 2),
                    "min_close": min(close_vals),
                    "max_close": max(close_vals),
                    "latest_date": series[-1]["date"],
                    "latest_close": close_vals[-1],
                },
                "as_of": series[-1]["date"],
                "external_source": f"yahoo_finance:{symbol}",
            }
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Failed to fetch KR stock series {ticker} from Yahoo Finance: {last_err}")


_GENERIC_NEWS_STOPWORDS = frozenset(
    {
        "클로징",
        "선적",
        "영업이익",
        "매출",
        "실적",
        "가동률",
        "판매량",
        "출하량",
        "발전소",
        "준공",
        "종결",
        "인수",
        "탈중국",
        "upstream",
        "closing",
    }
)


def _fetch_rss_articles(
    query_str: str,
    *,
    max_items: int,
    getter: HttpGetFn,
) -> list[dict[str, Any]]:
    encoded_q = urllib.parse.quote(query_str)
    url = f"https://news.google.com/rss/search?q={encoded_q}&hl=ko&gl=KR&ceid=KR:ko"
    raw_xml = getter(url)
    root = ET.fromstring(raw_xml)
    articles: list[dict[str, Any]] = []
    for item in root.findall("./channel/item")[:max_items]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        articles.append(
            {
                "article_id": link or title,
                "title": title,
                "url": link,
                "published_at": pub_date,
                "snippet": desc[:240],
            }
        )
    return articles


def _format_rss_or_clause(keywords: list[str]) -> str:
    return " OR ".join(f'"{k}"' if " " in k else k for k in keywords[:4])


def fetch_google_news_rss(
    keywords: list[str],
    *,
    company_name: str | None = None,
    max_items: int = 10,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """Google News RSS에서 키워드(및 종목명 앵커) 관련 최신 뉴스를 직접 조회한다."""
    getter = http_get or _default_http_get
    clean_kws = [k.strip() for k in keywords if k and k.strip()]
    if not clean_kws:
        return {"articles": [], "external_source": "google_news_rss"}

    specific_kws = [k for k in clean_kws if k.lower() not in _GENERIC_NEWS_STOPWORDS]
    anchor = (company_name or "").strip()

    articles: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _merge(items: list[dict[str, Any]]) -> None:
        for art in items:
            key = str(art.get("article_id") or art.get("title") or "")
            if key and key not in seen_ids:
                seen_ids.add(key)
                articles.append(art)

    if anchor:
        anchored_clause = _format_rss_or_clause(specific_kws or clean_kws)
        anchored_query = f'"{anchor}" ({anchored_clause})'
        _merge(_fetch_rss_articles(anchored_query, max_items=max_items, getter=getter))
        # 종목명 결합 검색 결과가 적고 정책/고유명사 키워드가 있으면 보조 검색 병합
        if len(articles) < 3 and specific_kws:
            macro_query = _format_rss_or_clause(specific_kws)
            _merge(_fetch_rss_articles(macro_query, max_items=max_items, getter=getter))
    else:
        query_str = _format_rss_or_clause(specific_kws or clean_kws)
        _merge(_fetch_rss_articles(query_str, max_items=max_items, getter=getter))

    return {
        "articles": articles[:max_items],
        "external_source": "google_news_rss",
    }


def fetch_opendart_disclosures(
    corp_code: str | None = None,
    *,
    bgn_de: str | None = None,
    end_de: str | None = None,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """OpenDART 공시 목록 API를 조회한다 (DART_API_KEY 필요)."""
    api_key = os.getenv("DART_API_KEY", "").strip()
    if not api_key:
        return {
            "available": False,
            "reason": "DART_API_KEY_NOT_SET",
            "filings": [],
        }

    getter = http_get or _default_http_get
    params: dict[str, str] = {"crtfc_key": api_key, "page_count": "10"}
    if corp_code:
        params["corp_code"] = corp_code
    if bgn_de:
        params["bgn_de"] = bgn_de
    if end_de:
        params["end_de"] = end_de

    url = f"https://opendart.fss.or.kr/api/list.json?{urllib.parse.urlencode(params)}"
    payload = json.loads(getter(url).decode("utf-8"))
    if payload.get("status") != "000":
        return {
            "available": False,
            "reason": f"opendart_status_{payload.get('status')}:{payload.get('message')}",
            "filings": [],
        }

    return {
        "available": True,
        "filings": payload.get("list", []),
        "external_source": "opendart_api",
    }


def fetch_fred_series(
    series_id: str,
    *,
    as_of_date: str | date | None = None,
    unit: str = "",
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """FRED 공개 CSV 엔드포인트에서 거시/원자재 시계열 최신값을 조회한다 (API 키 불필요)."""
    import csv
    import io

    getter = http_get or _default_http_get
    ref_date = _parse_ref_date(as_of_date)
    safe_id = urllib.parse.quote(series_id.strip(), safe="")
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={safe_id}"

    raw_text = getter(url).decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(raw_text))
    header = next(reader, None)
    if not header or len(header) < 2:
        raise ValueError(f"FRED returned invalid CSV for {series_id}")

    points: list[tuple[date, float]] = []
    for row in reader:
        if len(row) < 2:
            continue
        raw_dt, raw_val = row[0].strip(), row[1].strip()
        if not raw_dt or not raw_val or raw_val == ".":
            continue
        try:
            obs_dt = date.fromisoformat(raw_dt[:10])
            val = float(raw_val)
        except ValueError:
            continue
        if obs_dt <= ref_date:
            points.append((obs_dt, val))

    if not points:
        raise ValueError(f"FRED returned no valid observations for {series_id} up to {ref_date.isoformat()}")

    latest_dt, latest_val = points[-1]
    return {
        "value": round(latest_val, 4),
        "unit": unit,
        "as_of": latest_dt.isoformat(),
        "reference_period": latest_dt.strftime("%Y-%m"),
        "sample_count": len(points),
        "external_source": f"fred:{series_id}",
    }


def fetch_kpx_smp_land(
    *,
    as_of_date: str | date | None = None,
    api_key: str | None = None,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """한국전력거래소(KPX) 육지 계통한계가격(SMP) 평균을 조회한다.

    1순위: 공공데이터포털 OpenAPI (DATA_GO_KR_API_KEY 설정 시)
    2순위: 전력통계정보시스템(EPSIS) 공개 시간별 SMP 차트 페이지 평균 (API 키 불필요)
    """
    import re

    getter = http_get or _default_http_get
    ref_date = _parse_ref_date(as_of_date)
    resolved_key = (api_key if api_key is not None else os.getenv("DATA_GO_KR_API_KEY", "")).strip()

    if resolved_key:
        params = {
            "serviceKey": resolved_key,
            "pageNo": "1",
            "numOfRows": "24",
            "dataType": "JSON",
            "date": ref_date.strftime("%Y%m%d"),
        }
        url = (
            "https://apis.data.go.kr/B552115/SmpWithForecastDemand/getSmpWithForecastDemand"
            f"?{urllib.parse.urlencode(params)}"
        )
        try:
            payload = json.loads(getter(url).decode("utf-8"))
            items = (
                payload.get("response", {})
                .get("body", {})
                .get("items", {})
                .get("item", [])
            )
            if isinstance(items, dict):
                items = [items]
            land_vals: list[float] = []
            for item in items:
                area = str(item.get("areaName", "")).strip()
                if area and "육지" not in area:
                    continue
                raw_smp = item.get("smp")
                if raw_smp is not None:
                    try:
                        land_vals.append(float(raw_smp))
                    except (TypeError, ValueError):
                        pass
            if land_vals:
                avg_val = round(sum(land_vals) / len(land_vals), 2)
                return {
                    "value": avg_val,
                    "unit": "원/kWh",
                    "as_of": ref_date.isoformat(),
                    "reference_period": ref_date.isoformat(),
                    "sample_count": len(land_vals),
                    "external_source": "data_go_kr:kpx_smp_land",
                }
        except Exception as exc:
            logger.warning("DATA_GO_KR KPX SMP API failed, falling back to EPSIS: %s", exc)

    # Fallback: KPX EPSIS 공개 페이지의 chartData.push({"Date":"...","Value":"120.9",...}) 파싱
    epsis_url = "https://epsis.kpx.or.kr/epsisnew/selectEkmaSmpShdChart.do?menuId=040202"
    html = getter(epsis_url).decode("utf-8", errors="replace")
    matches = re.findall(
        r'chartData\.push\(\s*\{\s*"Date"\s*:\s*"([^"]+)"\s*,\s*"Value"\s*:\s*"([0-9.]+)"',
        html,
    )
    if not matches:
        raise ValueError("KPX EPSIS 페이지에서 육지 SMP 데이터를 파싱할 수 없습니다.")

    vals: list[float] = []
    for _, raw_val in matches:
        try:
            vals.append(float(raw_val))
        except ValueError:
            continue
    if not vals:
        raise ValueError("KPX EPSIS 페이지에서 유효한 숫자 SMP 값을 찾지 못했습니다.")

    avg_val = round(sum(vals) / len(vals), 2)
    return {
        "value": avg_val,
        "unit": "원/kWh",
        "as_of": ref_date.isoformat(),
        "reference_period": ref_date.strftime("%Y-%m"),
        "sample_count": len(vals),
        "latest_hourly_label": matches[-1][0],
        "external_source": "kpx_epsis:smp_land",
    }
