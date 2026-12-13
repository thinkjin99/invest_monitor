from pathlib import Path

from engine.extract_assumptions import extract_from_research_file
from engine.research_loader import (
    discover_research_files,
    extract_report_date_from_filename,
    find_research_files_for_ticker,
    parse_research_file_info,
    resolve_krx_ticker_from_filename,
)
from engine.schemas import AssumptionRule, AssumptionRuleSet

RESEARCH_DIR = Path(__file__).parent.parent / "research"


def test_resolve_krx_ticker_longest_name_first() -> None:
    sample_map = {
        "OCI": "456040",
        "OCI홀딩스": "010060",
        "신세계": "004170",
        "신세계인터내셔날": "031430",
    }
    ticker, name = resolve_krx_ticker_from_filename(
        "2026-09-15-OCI홀딩스-MIP와-LTA-실현가격.md",
        name_map=sample_map,
    )
    assert ticker == "010060"
    assert name == "OCI홀딩스"


def test_discover_research_files_resolves_all_four_krx_reports() -> None:
    files = discover_research_files(RESEARCH_DIR)
    assert len(files) >= 4

    by_ticker = {f.ticker: f for f in files if f.ticker}
    assert {"047050", "004170", "010060", "000660"}.issubset(by_ticker.keys())
    assert by_ticker["047050"].company_name == "포스코인터내셔널"
    assert by_ticker["004170"].company_name == "신세계"
    assert by_ticker["010060"].company_name == "OCI홀딩스"
    assert by_ticker["000660"].company_name == "SK하이닉스"

    posco_files = find_research_files_for_ticker("047050", research_dir=RESEARCH_DIR)
    assert len(posco_files) >= 1


def test_extract_report_date_and_broker_from_real_structure(tmp_path: Path) -> None:
    assert extract_report_date_from_filename("2026-01-22_신세계_백화점.pdf") == "2026-01-22"
    assert extract_report_date_from_filename("포스코인터내셔널-종합리포트-최종본-20261211 복사본.pdf") == "2026-12-11"

    broker_dir = tmp_path / "신세계" / "삼성증권"
    broker_dir.mkdir(parents=True)
    rep = broker_dir / "2026-01-22_신세계_백화점의 매출 회복.md"
    rep.write_text("신세계 백화점 매출 회복 리포트 본문", encoding="utf-8")

    info = parse_research_file_info(rep, research_dir=tmp_path)
    assert info.ticker == "004170"
    assert info.company_name == "신세계"
    assert info.broker == "삼성증권"
    assert info.report_date == "2026-01-22"
    assert info.citation == "삼성증권 (2026-01-22)"

    def fake_ext(_text: str, ticker: str, _imgs, _prompt: str) -> AssumptionRuleSet:
        return AssumptionRuleSet(
            ticker=ticker,
            assumptions=[
                AssumptionRule(
                    hypothesis_id="shinsegae_test_cite",
                    ticker=ticker,
                    segment="백화점",
                    type="asset",
                    name="목표가 테스트",
                    asset_name="신세계 종가",
                    monitoring_context="테스트 맥락",
                    monitoring_method="종가 >= 369000",
                    execution_mode="DETERMINISTIC",
                    polarity="GOOD",
                    severity="MEDIUM",
                    condition={"eval_mode": "NUMERIC", "operator": ">=", "target_value": 369000.0, "unit": "KRW"},
                    source={"provider": "market_mcp", "query_key": "004170_close_price"},
                    deadline="2026-12-31",
                    status="AUTO_MONITOR",
                    evidence_quote="테스트 근거 원문",
                )
            ],
        )

    res = extract_from_research_file(
        rep,
        research_dir=tmp_path,
        specs_dir=tmp_path / "specs",
        extractor=fake_ext,
        prefer_llm=False,
    )
    assert "- **근거 리포트**: 삼성증권 (2026-01-22)" in res.markdown_text
    assert res.rule_set.assumptions[0].source_broker == "삼성증권"
    assert res.rule_set.assumptions[0].source_date == "2026-01-22"


def test_discover_multiple_reports_in_company_subfolder(tmp_path: Path) -> None:
    comp_dir = tmp_path / "포스코인터내셔널"
    comp_dir.mkdir()
    (comp_dir / "in_depth_part1.md").write_text("report 1", encoding="utf-8")
    (comp_dir / "q4_update.txt").write_text("report 2", encoding="utf-8")

    files = find_research_files_for_ticker("047050", research_dir=tmp_path)
    assert len(files) == 2
