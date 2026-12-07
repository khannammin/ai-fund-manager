"""Phase 2 tests: universe, NYSE calendar, market regime, 3-stage Buffett screener, dividend trap & briefing."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from core.market_data import is_us_market_open_day
from core.portfolio import calculate_portfolio_summary
from core.regime import determine_market_regime
from core.screener import (
    build_account_recommendation,
    build_ex_dividend_alert,
    calculate_buffett_score,
    check_hard_rules,
    evaluate_dividend_trap,
    is_blocked_leverage_or_inverse,
    load_universe,
    run_buffett_screener,
)
from jobs.daily_briefing import run_daily_briefing_job
from web.app import create_app


def test_universe_counts_and_hard_block_rules():
    universe = load_universe()
    total_etfs = len(universe["core_etfs"]) + len(universe["defensive_etfs"])
    assert total_etfs == 10
    assert len(universe["quality_stocks"]) == 60

    blocked, _ = is_blocked_leverage_or_inverse("SQQQ", "ProShares UltraPro Short QQQ")
    assert blocked is True
    blocked2, _ = is_blocked_leverage_or_inverse("XYZ", "Daily 3x Bull Semiconductor ETF")
    assert blocked2 is True
    blocked3, _ = is_blocked_leverage_or_inverse("VOO", "Vanguard S&P 500 ETF")
    assert blocked3 is False


def test_nyse_calendar_holiday_and_open_day():
    # 2026-12-25 (Christmas Day, Friday) -> US market closed
    christmas = is_us_market_open_day(date(2026, 12, 25))
    assert christmas["is_open"] is False

    # 2026-12-06 (Sunday) -> closed
    sunday = is_us_market_open_day(date(2026, 12, 6))
    assert sunday["is_open"] is False

    # 2026-12-07 (Monday) -> open
    monday = is_us_market_open_day(date(2026, 12, 7))
    assert monday["is_open"] is True
    assert "KST" in monday["session_open_kst"]


def test_market_regime_four_states_and_dynamic_targets():
    fear = determine_market_regime(
        {"is_live": True, "vix": 31.5, "sp500_vs_ma200_pct": -8.0, "sp500_drawdown_pct": -16.2, "us10y_yield": 4.1}
    )
    assert fear["code"] == "FEAR"
    assert fear["target_allocations"] == {"core_etf": 55.0, "value_stock": 40.0, "safe_asset": 5.0}

    correction = determine_market_regime(
        {"is_live": True, "vix": 23.0, "sp500_vs_ma200_pct": -1.5, "sp500_drawdown_pct": -9.2, "us10y_yield": 4.3}
    )
    assert correction["code"] == "CORRECTION"
    assert correction["target_allocations"] == {"core_etf": 55.0, "value_stock": 35.0, "safe_asset": 10.0}

    overheated = determine_market_regime(
        {"is_live": True, "vix": 13.5, "sp500_vs_ma200_pct": 12.8, "sp500_drawdown_pct": -0.5, "us10y_yield": 4.2}
    )
    assert overheated["code"] == "OVERHEATED"
    assert overheated["target_allocations"]["safe_asset"] == 25.0

    neutral = determine_market_regime(
        {"is_live": True, "vix": 16.5, "sp500_vs_ma200_pct": 4.2, "sp500_drawdown_pct": -2.1, "us10y_yield": 4.1}
    )
    assert neutral["code"] == "NEUTRAL"
    assert neutral["target_allocations"] == {"core_etf": 55.0, "value_stock": 30.0, "safe_asset": 15.0}


def test_dividend_trap_filter_and_zero_dividend_quality_no_penalty():
    # 1. 무배당 우량주 (BRK-B / AMZN 성격): 감점 없음!
    zero_div_stock = {
        "ticker": "BRK-B",
        "name": "Berkshire Hathaway",
        "is_etf": False,
        "fetch_ok": True,
        "current_price": 460.0,
        "market_cap_usd": 900_000_000_000,
        "net_income": 50_000_000_000,
        "free_cashflow": 35_000_000_000,
        "roe_pct": 22.0,
        "operating_margin_pct": 24.0,
        "revenue_growth_pct": 10.0,
        "earnings_growth_pct": 12.0,
        "debt_to_equity_pct": 25.0,
        "sector": "Financial Services",
        "dividend_yield_pct": 0.0,
        "payout_ratio_pct": None,
        "fcf_payout_ratio_pct": None,
    }
    trap_zero = evaluate_dividend_trap(zero_div_stock)
    assert trap_zero["status"] == "NO_DIVIDEND"
    assert trap_zero["is_excluded"] is False
    assert trap_zero["is_caution"] is False

    score_zero, _ = calculate_buffett_score(zero_div_stock)
    assert score_zero >= 85  # 무배당이어도 감점 없이 높은 버핏 점수!

    # 2. 비정상 고배당 함정 (배당성향 > 100% 또는 FCF 대비 배당 > 120%) -> 제외
    trap_stock = {
        **zero_div_stock,
        "ticker": "TRAP",
        "sector": "Industrials",
        "dividend_yield_pct": 8.5,
        "payout_ratio_pct": 115.0,
        "fcf_payout_ratio_pct": 140.0,
    }
    passed, reason, trap_info = check_hard_rules(trap_stock, {"screener": {}})
    assert passed is False
    assert "배당 함정" in reason
    assert trap_info["is_excluded"] is True

    # 3. 배당성향 95% (90% 초과 ~ 100% 이하) -> 주의 표시
    caution_stock = {
        **zero_div_stock,
        "ticker": "HIGH",
        "sector": "Consumer Defensive",
        "dividend_yield_pct": 5.2,
        "payout_ratio_pct": 95.0,
        "fcf_payout_ratio_pct": 96.0,
    }
    passed_c, _, trap_c = check_hard_rules(caution_stock, {"screener": {}})
    assert passed_c is True
    assert trap_c["status"] == "CAUTION"
    assert trap_c["is_caution"] is True


def test_account_tax_placement_and_ex_dividend_d7():
    # 고배당 ETF -> ISA 계좌 우선
    schd_rec = build_account_recommendation(
        {"ticker": "SCHD", "is_etf": True, "dividend_yield_pct": 3.6},
        {"category": "HIGH_DIVIDEND", "is_high_dividend": True},
    )
    assert schd_rec["account"] == "ISA 계좌"
    assert "ISA" in schd_rec["badge"]

    # 미국 우량 개별주 -> 토스증권 추천
    msft_rec = build_account_recommendation(
        {"ticker": "MSFT", "is_etf": False, "dividend_yield_pct": 0.7}
    )
    assert msft_rec["account"] == "토스증권"
    assert "토스증권" in msft_rec["badge"]

    # 예정 배당락일 D-7 이내 안내
    imminent = build_ex_dividend_alert({"ex_dividend_date": "2026-12-10", "days_to_ex_dividend": 4})
    assert imminent is not None
    assert imminent["badge"] == "배당락일 D-4"

    far = build_ex_dividend_alert({"ex_dividend_date": "2027-01-15", "days_to_ex_dividend": 40})
    assert far is None


def test_three_stage_screener_excludes_value_trap_and_respects_cash_only(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("DATABASE_URL", "")
    portfolio_summary = calculate_portfolio_summary(
        [
            {
                "id": 1,
                "asset_type": "CASH",
                "name": "토스 예수금",
                "ticker": "",
                "account_name": "토스증권",
                "currency": "KRW",
                "amount": 2_000_000,
                "is_defensive": True,
            },
            {
                "id": 2,
                "asset_type": "SAVINGS",
                "name": "적금",
                "ticker": "",
                "account_name": "은행 적금",
                "currency": "KRW",
                "amount": 10_000_000,
                "monthly_contribution": 500_000,
                "maturity_date": "2027-06-01",
                "is_defensive": True,
            },
        ],
        usd_krw_rate=1400.0,
    )
    regime = determine_market_regime(
        {"is_live": True, "vix": 16.0, "sp500_vs_ma200_pct": 3.0, "sp500_drawdown_pct": -2.0, "us10y_yield": 4.0}
    )

    mock_metrics = {
        "MSFT": {
            "ticker": "MSFT",
            "name": "Microsoft",
            "is_etf": False,
            "fetch_ok": True,
            "sector": "Technology",
            "currency": "USD",
            "current_price": 390.0,
            "market_cap_usd": 2_900_000_000_000,
            "net_income": 88_000_000_000,
            "free_cashflow": 74_000_000_000,
            "roe_pct": 36.0,
            "operating_margin_pct": 44.0,
            "revenue_growth_pct": 15.0,
            "earnings_growth_pct": 14.0,
            "debt_to_equity_pct": 32.0,
            "trailing_pe": 28.0,
            "forward_pe": 21.0,
            "fifty_two_week_high": 468.0,
            "ma200": 420.0,
            "dividend_yield_pct": 0.8,
            "payout_ratio_pct": 25.0,
            "fcf_payout_ratio_pct": 30.0,
            "ex_dividend_date": "2026-12-09",
            "days_to_ex_dividend": 3,
        },
        "SCAM": {
            "ticker": "SCAM",
            "name": "Value Trap Corp",
            "is_etf": False,
            "fetch_ok": True,
            "sector": "Industrials",
            "currency": "USD",
            "current_price": 50.0,
            "market_cap_usd": 30_000_000_000,
            "net_income": 2_000_000_000,
            "free_cashflow": 2_500_000_000,
            "roe_pct": 22.0,
            "operating_margin_pct": 20.0,
            "revenue_growth_pct": 8.0,
            "earnings_growth_pct": 6.0,
            "debt_to_equity_pct": 40.0,
            "trailing_pe": 12.0,
            "forward_pe": 11.0,
            "fifty_two_week_high": 80.0,
            "ma200": 65.0,
            "dividend_yield_pct": 2.0,
            "payout_ratio_pct": 40.0,
            "fcf_payout_ratio_pct": 35.0,
            "ex_dividend_date": "",
            "days_to_ex_dividend": None,
        },
        "SCHD": {
            "ticker": "SCHD",
            "name": "Schwab U.S. Dividend Equity ETF",
            "is_etf": True,
            "fetch_ok": True,
            "sector": "ETF",
            "currency": "USD",
            "current_price": 28.0,
            "fifty_two_week_high": 30.0,
            "ma200": 27.5,
            "dividend_yield_pct": 3.6,
            "ex_dividend_date": "2026-12-11",
            "days_to_ex_dividend": 5,
        },
    }

    def fake_fetch(ticker, is_etf=False, reference_date=None):
        return mock_metrics.get(
            ticker.upper(),
            {"ticker": ticker.upper(), "is_etf": is_etf, "fetch_ok": False, "current_price": None},
        )

    def fake_news(ticker, limit=5):
        if ticker == "SCAM":
            return [{"title": "SEC investigation into accounting scandal", "summary": "major fraud", "publisher": "News", "published_at": "2026-12-05"}]
        return [{"title": "Microsoft cloud growth steady", "summary": "solid quarter", "publisher": "News", "published_at": "2026-12-05"}]

    with patch("core.ai_analyst.load_dotenv"):
        results = run_buffett_screener(
            portfolio_summary,
            regime,
            top_n=5,
            max_workers=2,
            metrics_fetcher=fake_fetch,
            news_fetcher=fake_news,
            stock_tickers_override=["MSFT", "SCAM"],
        )

    # SCAM은 3단계 가치함정으로 제외되고 MSFT만 추천 통과
    tickers = [c["ticker"] for c in results["candidates"]]
    assert tickers == ["MSFT"]
    assert any(ex["ticker"] == "SCAM" for ex in results["excluded"])

    msft = results["candidates"][0]
    assert msft["account_recommendation"]["account"] == "토스증권"
    assert msft["ex_dividend_alert"]["badge"] == "배당락일 D-3"
    # 추천 매수액은 오직 예수금(2,000,000) 기준 18% = 360,000원 (적금 1천만원 미포함!)
    assert msft["recommended_buy_krw"] == 360_000

    # ETF SCHD는 ISA 계좌 우선 추천 + 배당락일 D-5
    schd = next(e for e in results["etf_picks"] if e["ticker"] == "SCHD")
    assert schd["account_recommendation"]["account"] == "ISA 계좌"
    assert schd["ex_dividend_alert"]["badge"] == "배당락일 D-5"


def test_daily_briefing_skips_holiday_and_web_screener_api(tmp_path, monkeypatch):
    # 1. 미국 휴장일(크리스마스) 자동 스킵 확인
    skip_res = run_daily_briefing_job(target_date=date(2026, 12, 25), force=False, dry_run=True, db_path=tmp_path / "b.db")
    assert skip_res["ok"] is True
    assert skip_res["skipped"] is True

    # 2. 웹 /screener 및 /api/screener/run + /api/briefing/send 확인
    db_file = tmp_path / "web_p2.db"
    application = create_app(db_path=db_file, seed_on_startup=True)
    mock_macro = {
        "is_live": True,
        "vix": 24.5,
        "sp500_price": 5500.0,
        "sp500_ma200": 5650.0,
        "sp500_vs_ma200_pct": -2.65,
        "sp500_drawdown_pct": -8.5,
        "us10y_yield": 4.25,
    }
    mock_screener_out = {
        "scanned_stock_count": 60,
        "scanned_etf_count": 10,
        "stage2_passed_count": 1,
        "candidates": [
            {
                "ticker": "MSFT",
                "name": "Microsoft",
                "sector": "Technology",
                "current_price": 395.0,
                "buffett_score": 89,
                "discount_pct": 14.5,
                "effective_pe": 22.0,
                "sector_fair_pe": 26.0,
                "roe_pct": 35.0,
                "debt_to_equity_pct": 30.0,
                "buy_zone_low": 371.3,
                "buy_zone_high": 402.9,
                "dividend_yield_pct": 0.8,
                "dividend_trap_status": "SAFE",
                "dividend_trap_caution": False,
                "dividend_trap_note": "지속 가능한 배당 구조",
                "account_recommendation": {"account": "토스증권", "badge": "토스증권 추천", "tone": "blue", "reason": "미국 개별주"},
                "ex_dividend_alert": {"is_imminent": True, "days": 2, "ex_dividend_date": "2026-12-08", "badge": "배당락일 D-2", "message": "배당락일 D-2"},
                "recommended_buy_krw": 380_000,
                "recent_news": [],
                "ai_check": {
                    "verdict": "OPPORTUNITY",
                    "verdict_label": "일시적 악재 · 매수 기회",
                    "is_value_trap": False,
                    "one_line_summary": "탄탄한 클라우드 현금흐름과 합리적 조정 구간",
                    "why_quality": "ROE와 FCF가 매우 우수합니다.",
                    "why_cheap": "단기 조정으로 14% 할인 구간입니다.",
                    "caution": "분할 매수를 권장합니다.",
                    "is_ai_generated": False,
                    "source_label": "규칙 기반 분석 (폴백)",
                },
            }
        ],
        "etf_picks": [],
        "holding_signals": [],
        "excluded": [],
        "is_ai_generated": False,
        "source_label": "규칙 기반 분석 (폴백)",
    }

    monkeypatch.setenv("DISCORD_WEBHOOK_DAILY", "https://discord.com/api/webhooks/123/abc")

    with TestClient(application) as client:
        with patch("web.app.fetch_macro_indicators", return_value=mock_macro), patch(
            "web.app.run_buffett_screener", return_value=mock_screener_out
        ):
            run_res = client.post("/api/screener/run")
        assert run_res.status_code == 200
        assert run_res.json()["run"]["regime_code"] == "CORRECTION"

        # /screener 페이지에 추천 카드, 계좌 뱃지, 배당락일 D-2 표시 확인
        screener_html = client.get("/screener").text
        assert "Microsoft" in screener_html
        assert "토스증권 추천" in screener_html
        assert "배당락일 D-2" in screener_html
        assert "규칙 기반 분석 (폴백)" in screener_html

        # / 홈 화면에 조정(CORRECTION) 국면 자동 반영 확인
        home_html = client.get("/").text
        assert "조정" in home_html
        assert "24.5" in home_html

        # #정기-브리핑 발송 API가 jobs/daily_briefing.py의 run_daily_briefing_job(force=True)을 호출하는지 검증
        with patch(
            "web.app.run_daily_briefing_job",
            return_value={"ok": True, "skipped": False, "message": "발송 완료"},
        ) as mock_job:
            send_res = client.post("/api/briefing/send")
        assert send_res.status_code == 200
        assert send_res.json()["ok"] is True
        mock_job.assert_called_once()
        assert mock_job.call_args.kwargs["force"] is True


def test_daily_briefing_auto_updates_holding_live_prices(tmp_path):
    from core.database import list_assets

    db_file = tmp_path / "briefing_sync.db"
    mock_market_data = {
        "usd_krw_rate": 1350.0,
        "fx_is_live": True,
        "tickers": {
            "AAPL": {"current_price": 255.5, "price_live": True, "sector": "Technology", "ex_dividend_date": "", "days_to_ex_dividend": None},
            "360750.KS": {"current_price": 24500.0, "price_live": True, "sector": "Index ETF", "ex_dividend_date": "", "days_to_ex_dividend": None},
        },
    }
    mock_macro = {
        "is_live": True,
        "vix": 16.0,
        "sp500_price": 5900.0,
        "sp500_ma200": 5700.0,
        "sp500_vs_ma200_pct": 3.5,
        "sp500_drawdown_pct": -1.2,
        "us10y_yield": 4.2,
    }
    mock_screener = {
        "strategy_version": "v1.0",
        "candidates": [],
        "etf_picks": [],
        "holding_signals": [],
        "holding_ex_dividends": [],
        "excluded": [],
        "is_ai_generated": False,
        "source_label": "규칙 기반 분석 (폴백)",
    }

    with patch("jobs.daily_briefing.fetch_portfolio_market_data", return_value=mock_market_data), patch(
        "jobs.daily_briefing.fetch_macro_indicators", return_value=mock_macro
    ), patch(
        "jobs.daily_briefing.determine_market_regime",
        return_value=determine_market_regime(mock_macro, include_aux=False),
    ), patch(
        "jobs.daily_briefing.run_buffett_screener", return_value=mock_screener
    ):
        res = run_daily_briefing_job(
            target_date=date(2026, 12, 7),
            force=True,
            dry_run=True,
            db_path=db_file,
        )

    assert res["ok"] is True
    assert res["price_updated_count"] == 2
    refreshed = {a["ticker"]: a["current_price"] for a in list_assets(db_file) if a["ticker"]}
    assert refreshed["AAPL"] == 255.5
    assert refreshed["360750.KS"] == 24500.0
