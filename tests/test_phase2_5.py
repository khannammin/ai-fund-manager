"""Phase 2.5 tests: CNN Fear & Greed (cached & safe skip), FX thermometer, holding ex-div D-7 & briefing."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from core.ai_analyst import _build_compact_prompt_payload
from core.database import save_screener_run
from core.discord_notifier import build_daily_briefing_payload
from core.market_data import clear_market_aux_cache, fetch_cnn_fear_greed
from core.portfolio import calculate_portfolio_summary
from core.portfolio_analyzer import evaluate_guardrails, run_portfolio_analysis
from core.regime import classify_fx_thermometer, determine_market_regime
from core.screener import calculate_recommended_buy_krw
from web.app import create_app


def test_cnn_fear_greed_parsing_cache_and_safe_failure(tmp_path):
    db_file = tmp_path / "cnn.db"
    clear_market_aux_cache()

    # 1. 차단(403) / 네트워크 오류 시 예외 없이 None 반환
    mock_403 = MagicMock(status_code=403)
    with patch("core.market_data.requests.get", return_value=mock_403):
        assert fetch_cnn_fear_greed(db_path=db_file) is None

    with patch("core.market_data.requests.get", side_effect=RuntimeError("blocked")):
        assert fetch_cnn_fear_greed(db_path=db_file) is None

    # 2. 정상 수신 + 1시간 캐시(2번째 호출 시 네트워크 재요청 없음)
    mock_ok = MagicMock(
        status_code=200,
        json=lambda: {
            "fear_and_greed": {
                "score": 34.2,
                "rating": "fear",
                "previous_close": 38.0,
                "timestamp": "2026-12-06T00:00:00Z",
            }
        },
    )
    with patch("core.market_data.requests.get", return_value=mock_ok) as mock_get:
        first = fetch_cnn_fear_greed(cache_ttl_seconds=3600, db_path=db_file)
        second = fetch_cnn_fear_greed(cache_ttl_seconds=3600, db_path=db_file)

    assert first is not None
    assert first["score"] == 34.2
    assert first["rating_ko"] == "공포"
    assert "34점" in first["one_line"]
    assert second == first
    assert mock_get.call_count == 1

    # 메모리 캐시 비워도 SQLite 캐시에서 복원
    clear_market_aux_cache()
    with patch("core.market_data.requests.get", side_effect=AssertionError("should use DB cache")):
        third = fetch_cnn_fear_greed(cache_ttl_seconds=3600, db_path=db_file)
    assert third is not None and third["rating_ko"] == "공포"


def test_fx_thermometer_low_normal_high():
    low = classify_fx_thermometer(
        {"current_rate": 1310.0, "avg_1y": 1380.0, "min_1y": 1290.0, "max_1y": 1460.0, "vs_avg_pct": -5.07, "percentile_1y": 11.8}
    )
    assert low is not None and low["level"] == "LOW"
    assert "환전 유리" in low["label"]

    normal = classify_fx_thermometer(
        {"current_rate": 1385.0, "avg_1y": 1380.0, "min_1y": 1290.0, "max_1y": 1460.0, "vs_avg_pct": 0.36, "percentile_1y": 55.9}
    )
    assert normal is not None and normal["level"] == "NORMAL"
    assert normal["label"] == "보통"

    high = classify_fx_thermometer(
        {"current_rate": 1445.0, "avg_1y": 1380.0, "min_1y": 1290.0, "max_1y": 1460.0, "vs_avg_pct": 4.71, "percentile_1y": 91.2}
    )
    assert high is not None and high["level"] == "HIGH"
    assert "ISA 원화 ETF 유리" in high["label"]


def test_holding_ex_dividend_d7_and_ai_prompt_context():
    assets = [
        {
            "id": 1,
            "asset_type": "US_STOCK",
            "name": "애플",
            "ticker": "AAPL",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 5,
            "avg_price": 215.0,
            "current_price": 230.0,
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
            "sector": "Technology",
        }
    ]
    market_data = {
        "usd_krw_rate": 1330.0,
        "fx_is_live": True,
        "tickers": {
            "AAPL": {
                "current_price": 235.0,
                "price_live": True,
                "sector": "Technology",
                "dividends_by_month": {2: 0.25},
                "ex_dividend_date": "2026-12-09",
                "days_to_ex_dividend": 3,
                "fundamentals": {"roe_pct": 140.0, "debt_to_equity_pct": 120.0, "free_cashflow": 90e9, "pe_ratio": 30.0, "sector": "Technology"},
            }
        },
    }
    cnn = {"score": 28.0, "rating_ko": "공포", "one_line": "CNN 공포·탐욕 28점 (공포)"}
    fx = classify_fx_thermometer({"current_rate": 1330.0, "avg_1y": 1390.0, "min_1y": 1300.0, "max_1y": 1460.0, "vs_avg_pct": -4.32, "percentile_1y": 18.8})

    analysis, _ = run_portfolio_analysis(
        assets,
        market_data,
        today=date(2026, 12, 6),
        market_context={"cnn_fear_greed": cnn, "fx_thermometer": fx},
    )
    assert len(analysis["holding_ex_dividends"]) == 1
    assert analysis["holding_ex_dividends"][0]["badge"] == "배당락일 D-3"

    prompt_payload = _build_compact_prompt_payload(analysis)
    assert prompt_payload["market_context"]["cnn_fear_greed"]["score"] == 28.0
    assert prompt_payload["market_context"]["fx_thermometer"]["level"] == "LOW"
    assert any("배당락일 D-3" in line for line in prompt_payload["holding_ex_dividends"])


def test_briefing_and_web_home_include_cnn_fx_and_holding_ex_div(tmp_path):
    db_file = tmp_path / "p25_web.db"
    cnn = {"score": 68.0, "rating_ko": "탐욕", "tone": "primary", "one_line": "CNN 공포·탐욕 68점 (탐욕)"}
    fx = classify_fx_thermometer(
        {"current_rate": 1440.0, "avg_1y": 1380.0, "min_1y": 1300.0, "max_1y": 1460.0, "vs_avg_pct": 4.35, "percentile_1y": 87.5}
    )
    regime = determine_market_regime(
        {"is_live": True, "vix": 15.2, "sp500_vs_ma200_pct": 5.1, "sp500_drawdown_pct": -1.0, "us10y_yield": 4.2},
        cnn_fear_greed=cnn,
        fx_thermometer=fx,
    )
    screener_results = {
        "candidates": [],
        "etf_picks": [],
        "holding_signals": [],
        "holding_ex_dividends": [
            {
                "asset_id": 1,
                "name": "애플",
                "ticker": "AAPL",
                "ex_dividend_date": "2026-12-10",
                "days": 4,
                "badge": "배당락일 D-4",
                "one_line": "애플(AAPL) 배당락일 D-4 (2026-12-10)",
            }
        ],
        "excluded": [],
        "is_ai_generated": False,
        "source_label": "규칙 기반 분석 (폴백)",
    }

    # 1. 디스코드 #정기-브리핑 임베드에 CNN, 환율 온도계, 보유 종목 배당락일 D-7 모두 포함 확인
    summary = calculate_portfolio_summary([], usd_krw_rate=1440.0)
    payload = build_daily_briefing_payload(
        market_date="2026-12-07",
        regime=regime,
        summary=summary,
        screener_results=screener_results,
    )
    fields_text = "\n".join(f["value"] for f in payload["embeds"][0]["fields"])
    assert "CNN 공포·탐욕" in fields_text
    assert "68점 (탐욕)" in fields_text
    assert "환율 온도계" in fields_text
    assert "ISA 원화 ETF 유리" in fields_text
    assert "보유 종목 배당락일(D-7 이내)" in fields_text
    assert "애플(AAPL) 배당락일 D-4" in fields_text

    # CNN이 None일 때는 에러 없이 생략되는지 확인
    regime_no_cnn = determine_market_regime(
        {"is_live": True, "vix": 15.2, "sp500_vs_ma200_pct": 5.1, "sp500_drawdown_pct": -1.0, "us10y_yield": 4.2},
        cnn_fear_greed=None,
        fx_thermometer=fx,
    )
    payload_no_cnn = build_daily_briefing_payload(
        market_date="2026-12-07",
        regime=regime_no_cnn,
        summary=summary,
        screener_results=screener_results,
    )
    fields_no_cnn = "\n".join(f["value"] for f in payload_no_cnn["embeds"][0]["fields"])
    assert "CNN 공포·탐욕" not in fields_no_cnn
    assert "환율 온도계" in fields_no_cnn

    # 2. 웹 [홈] 및 [내 자산 관리] 렌더링 검증
    application = create_app(db_path=db_file, seed_on_startup=True)
    save_screener_run(regime, screener_results, db_path=db_file)
    with TestClient(application) as client:
        home_html = client.get("/").text
        assert "CNN 공포·탐욕 68점 (탐욕)" in home_html
        assert "환율 온도계" in home_html
        assert "보유 종목 배당락일 임박" in home_html
        assert "애플(AAPL) 배당락일 D-4" in home_html

        portfolio_html = client.get("/portfolio").text
        assert "배당락일 D-4" in portfolio_html


def test_emergency_cash_guardrail_uses_cash_plus_savings_and_avoids_contradiction():
    # 케이스 A: 예수금 4.7%(20만원)이지만 적금 160만원으로 안전자산(예수금+적금) 42.9% -> 경고 없음 + 정상 매수 추천
    assets_with_savings = [
        {
            "id": 1,
            "asset_type": "ISA_ETF",
            "name": "TIGER 미국S&P500",
            "ticker": "360750.KS",
            "account_name": "ISA 계좌",
            "currency": "KRW",
            "quantity": 120,
            "avg_price": 20000,
            "current_price": 20000,  # 2,400,000
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
        },
        {
            "id": 2,
            "asset_type": "CASH",
            "name": "예수금",
            "ticker": "",
            "account_name": "토스증권",
            "currency": "KRW",
            "amount": 200_000,  # 4.76%
            "is_defensive": True,
        },
        {
            "id": 3,
            "asset_type": "SAVINGS",
            "name": "적금",
            "ticker": "",
            "account_name": "은행 적금",
            "currency": "KRW",
            "amount": 1_600_000,  # 38.1% -> 예수금+적금 = 42.9%
            "monthly_contribution": 200_000,
            "maturity_date": "2027-06-01",
            "is_defensive": True,
        },
    ]
    sum_ok = calculate_portfolio_summary(assets_with_savings, usd_krw_rate=1400.0)
    assert sum_ok["emergency_cash_shortfall"] is False
    assert not any("최소 비상" in a for a in sum_ok["guardrail_alerts"])
    g_ok = {g["key"]: g for g in evaluate_guardrails(sum_ok)}
    assert g_ok["emergency_cash"]["status"] == "good"
    assert calculate_recommended_buy_krw(sum_ok, "NEUTRAL", "MSFT") > 0

    # 케이스 B: 적금 없고 예수금만 3%(10만원) -> 비상 현금 부족 경고 + 추천 매수액 0원(모순 없음!)
    assets_shortfall = [
        {
            "id": 1,
            "asset_type": "ISA_ETF",
            "name": "TIGER 미국S&P500",
            "ticker": "360750.KS",
            "account_name": "ISA 계좌",
            "currency": "KRW",
            "quantity": 160,
            "avg_price": 20000,
            "current_price": 20000,  # 3,200,000
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
        },
        {
            "id": 2,
            "asset_type": "CASH",
            "name": "예수금",
            "ticker": "",
            "account_name": "토스증권",
            "currency": "KRW",
            "amount": 100_000,  # 3.0% < 5%
            "is_defensive": True,
        },
    ]
    sum_low = calculate_portfolio_summary(assets_shortfall, usd_krw_rate=1400.0)
    assert sum_low["emergency_cash_shortfall"] is True
    assert any("현금 확보" in a for a in sum_low["guardrail_alerts"])
    assert not any(a["tag"] in ("비중 보강", "가치주 여력") for a in sum_low["today_actions"])
    assert calculate_recommended_buy_krw(sum_low, "NEUTRAL", "MSFT") == 0
    g_low = {g["key"]: g for g in evaluate_guardrails(sum_low)}
    assert g_low["emergency_cash"]["status"] == "danger"
