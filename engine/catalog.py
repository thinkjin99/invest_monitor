from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ProviderName = Literal[
    "market_mcp",
    "dart_mcp",
    "news_mcp",
    "public_data_mcp",
    "collector_agent",
]
CadenceType = Literal["daily", "periodic", "event"]


@dataclass(frozen=True)
class SourceSpec:
    """모니터링 데이터 출처 카탈로그의 단일 항목 정의."""

    provider: ProviderName
    query_key: str
    description: str
    unit: str = ""
    db_indicator_name: str | None = None
    db_table: str | None = None
    yahoo_symbol: str | None = None
    fred_series_id: str | None = None
    max_staleness_days: int = 7
    supports_lag_months: bool = False
    cadence: CadenceType = "daily"
    refresh_cycle: str = "daily"
    demo_only: bool = False
    is_prefix_pattern: bool = False


LIVE_SOURCE_CATALOG: tuple[SourceSpec, ...] = (
    # --- market_mcp: 실DB + 외부 Fallback 지원 범용 시장/원자재/환율 지표 ---
    SourceSpec(
        provider="market_mcp",
        query_key="eia_wti_monthly_avg",
        description="WTI 원유 월평균/현물 가격 (lag_months 시차 지원)",
        unit="USD/bbl",
        db_indicator_name="WTI Crude Oil Futures",
        db_table="macro_indicator_values",
        yahoo_symbol="CL=F",
        max_staleness_days=45,
        supports_lag_months=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="brent_crude_futures",
        description="브렌트유 선물 가격",
        unit="USD/bbl",
        db_indicator_name="Brent Crude Oil Futures",
        db_table="macro_indicator_values",
        yahoo_symbol="BZ=F",
        max_staleness_days=7,
        supports_lag_months=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="natural_gas_futures",
        description="천연가스 선물 가격",
        unit="USD/MMBtu",
        db_indicator_name="Natural Gas Futures",
        db_table="macro_indicator_values",
        yahoo_symbol="NG=F",
        max_staleness_days=7,
        supports_lag_months=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="fx_usd_krw",
        description="USD/KRW 환율",
        unit="KRW",
        db_indicator_name="USD/KRW",
        db_table="macro_indicator_values",
        yahoo_symbol="KRW=X",
        max_staleness_days=7,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="fx_aud_krw",
        description="AUD/KRW 환율 (DB 미보유 시 Yahoo Finance 외부 조회)",
        unit="KRW",
        db_indicator_name=None,
        db_table=None,
        yahoo_symbol="AUDKRW=X",
        max_staleness_days=7,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="dram_spot_index",
        description="DRAM 현물 지수",
        unit="index",
        db_indicator_name="DRAM",
        db_table="macro_indicator_values",
        yahoo_symbol=None,
        max_staleness_days=14,
        cadence="periodic",
        refresh_cycle="weekly",
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="cpo_palm_oil_price",
        description="국제 팜유(CPO) 월평균 가격 (IMF/FRED PPOILUSDM)",
        unit="USD/ton",
        db_indicator_name=None,
        db_table=None,
        yahoo_symbol=None,
        fred_series_id="PPOILUSDM",
        max_staleness_days=75,
        cadence="periodic",
        refresh_cycle="monthly",
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="stock_close_price",
        description="국내 주식 종가 (query_key 형식: {ticker}_close_price 또는 stock_close_price)",
        unit="KRW",
        db_table="stock_daily_ohlcv",
        max_staleness_days=7,
        is_prefix_pattern=True,
    ),
    # --- public_data_mcp: 한국 공공 OpenAPI / 통계 ---
    SourceSpec(
        provider="public_data_mcp",
        query_key="kpx_smp_land",
        description="한국전력거래소(KPX) 육지 계통한계가격(SMP) 평균 (공공데이터 OpenAPI / EPSIS)",
        unit="원/kWh",
        max_staleness_days=14,
    ),
    # --- news_mcp: 범용 뉴스/정책 이벤트 검색 ---
    SourceSpec(
        provider="news_mcp",
        query_key="policy_news_search",
        description="키워드 기반 일반 정책/시장 뉴스 검색 (DB external_articles + Google News RSS)",
        db_table="external_articles",
        max_staleness_days=14,
        cadence="event",
        refresh_cycle="event",
        is_prefix_pattern=True,
    ),
)

# 오프라인 시연·회귀 테스트 전용 픽스처 키 (운영 추출 프롬프트에는 노출하지 않음)
DEMO_SOURCE_CATALOG: tuple[SourceSpec, ...] = (
    SourceSpec(
        provider="market_mcp",
        query_key="senex_quarterly_production",
        description="세넥스 분기 판매량 및 일평균 생산량",
        unit="억cf",
        demo_only=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="senex_cost_per_volume",
        description="세넥스 원화 단위비용",
        unit="억원/억cf",
        demo_only=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="004170_monthly_gmv_yoy",
        description="신세계 월간 백화점 총거래액 YoY",
        unit="%",
        demo_only=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="004170_foreign_sales_share",
        description="신세계 외국인 거래액 비중",
        unit="%",
        demo_only=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="oci_us_polysilicon_asp",
        description="미국향 폴리실리콘 실현 ASP",
        unit="USD/kg",
        demo_only=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="us_wafer_mip",
        description="미국 웨이퍼 MIP 기준가",
        unit="USD/kg",
        demo_only=True,
    ),
    SourceSpec(
        provider="market_mcp",
        query_key="000660_lta_capa_ratio",
        description="SK하이닉스 CAPA 대비 LTA 확보 비중",
        unit="%",
        demo_only=True,
    ),
    SourceSpec(
        provider="news_mcp",
        query_key="australia_gas_policy",
        description="호주 동부 가스 시장·ADGSM·가격 상한 규제 뉴스 (레거시 별칭)",
        db_table="external_articles",
        max_staleness_days=14,
        cadence="event",
        refresh_cycle="event",
        demo_only=True,
    ),
    SourceSpec(
        provider="news_mcp",
        query_key="us_section_232_policy",
        description="미국 Section 232·CBP·MIP 관세 뉴스 (레거시 별칭)",
        db_table="external_articles",
        max_staleness_days=14,
        cadence="event",
        refresh_cycle="event",
        demo_only=True,
    ),
    SourceSpec(
        provider="news_mcp",
        query_key="semiconductor_bonus_payout",
        description="반도체 성과급 지급 및 내수 소비 전이 뉴스 (레거시 별칭)",
        db_table="external_articles",
        max_staleness_days=14,
        cadence="event",
        refresh_cycle="event",
        demo_only=True,
    ),
    SourceSpec(
        provider="news_mcp",
        query_key="000660_lta_terms",
        description="SK하이닉스 LTA 계약 조건/재협상 뉴스 (레거시 별칭)",
        db_table="external_articles",
        max_staleness_days=14,
        cadence="event",
        refresh_cycle="event",
        demo_only=True,
    ),
)

SOURCE_CATALOG: tuple[SourceSpec, ...] = LIVE_SOURCE_CATALOG + DEMO_SOURCE_CATALOG

_BY_PROVIDER_KEY: dict[tuple[str, str], SourceSpec] = {
    (spec.provider, spec.query_key): spec for spec in SOURCE_CATALOG
}


def lookup_source_spec(provider: str, query_key: str) -> SourceSpec | None:
    """등록된 카탈로그에서 (provider, query_key) 스펙을 조회한다."""
    if not provider or not query_key:
        return None
    exact = _BY_PROVIDER_KEY.get((provider, query_key))
    if exact is not None:
        return exact

    if provider == "market_mcp" and query_key.endswith("_close_price"):
        prefix = query_key.removesuffix("_close_price")
        if prefix.isdigit() and len(prefix) == 6:
            return _BY_PROVIDER_KEY[("market_mcp", "stock_close_price")]

    if provider == "dart_mcp":
        prefix = query_key.split("_")[0]
        if prefix.isdigit() and len(prefix) == 6:
            return SourceSpec(
                provider="dart_mcp",
                query_key=query_key,
                description=f"{prefix} DART 공시 조회",
                unit="억원",
                db_table="dart_filings",
                max_staleness_days=90,
                cadence="periodic",
                refresh_cycle="quarterly",
                is_prefix_pattern=True,
            )

    if provider == "news_mcp" and query_key.endswith("_news"):
        return _BY_PROVIDER_KEY[("news_mcp", "policy_news_search")]

    if provider == "collector_agent" and query_key.strip().lower() != "none":
        return SourceSpec(
            provider="collector_agent",
            query_key=query_key,
            description=f"종목별 수집 지침서(sources.md) 기반 Tier 2 커스텀 지표 ({query_key})",
            unit="",
            max_staleness_days=120,
            cadence="periodic",
            refresh_cycle="quarterly",
            is_prefix_pattern=True,
        )

    return None


def resolve_cadence(
    provider: str,
    query_key: str,
    *,
    eval_mode: str = "",
    refresh_cycle: str | None = None,
) -> tuple[CadenceType, str]:
    """(provider, query_key, eval_mode, refresh_cycle)로부터 (cadence, refresh_cycle)을 결정론적으로 판별한다."""
    em = (eval_mode or "").strip().upper()
    if em == "EVENT" or provider == "news_mcp":
        return "event", "event"

    rc = (refresh_cycle or "").strip().lower()
    if rc in {"daily", "weekly", "monthly", "quarterly"}:
        return ("daily" if rc == "daily" else "periodic"), rc

    spec = lookup_source_spec(provider, query_key)
    if spec is not None:
        return spec.cadence, spec.refresh_cycle

    if provider == "collector_agent":
        return "periodic", "quarterly"
    if provider == "dart_mcp":
        return "periodic", "quarterly"
    return "daily", "daily"


def is_registered_source(provider: str, query_key: str) -> bool:
    return lookup_source_spec(provider, query_key) is not None


def format_catalog_for_prompt(*, include_demo_only: bool = False) -> str:
    """추출 에이전트 프롬프트에 삽입할 지원 데이터 소스 카탈로그 문자열을 생성한다."""
    lines = ["지원 데이터 출처 카탈로그 (AUTO_MONITOR로 분류하려면 반드시 아래 실제 수집 가능 목록에 매핑 가능해야 함):"]
    for spec in SOURCE_CATALOG:
        if spec.demo_only and not include_demo_only:
            continue
        unit_str = f" | 단위: {spec.unit}" if spec.unit else ""
        lag_str = " | 시차(lag_months) 지원" if spec.supports_lag_months else ""
        lines.append(
            f"- provider={spec.provider}, query_key={spec.query_key}{unit_str}{lag_str} — {spec.description}"
        )
    lines.append(
        "- 위 카탈로그나 일반 종목 공시({ticker}_quarterly_report 등)·종가({ticker}_close_price)·뉴스({ticker}_news)에 매핑되지 않는 회사 내부/세부 지표(단위비용, 회사별 실현 ASP, 월간 백화점 거래액, LTA CAPA 비중 등)는 반드시 source={'provider':'none','query_key':'none'}, status='NO_SOURCE'로 분류하라."
    )
    return "\n".join(lines)
