"""Phase 1.5 tests: market data, monthly dividends, health checkup, Gemini/fallback AI & web API."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
from fastapi.testclient import TestClient

from core.ai_analyst import generate_portfolio_prescription
from core.database import (
    get_latest_portfolio_diagnosis,
    save_portfolio_diagnosis,
)
from core.discord_notifier import build_diagnosis_report_payload
from core.market_data import extract_recent_year_dividends
from core.portfolio_analyzer import (
    calculate_dividend_calendar,
    evaluate_guardrails,
    evaluate_stock_buffett_checks,
    run_portfolio_analysis,
)
from web.app import create_app


def test_extract_recent_year_dividends_handles_tz_and_empty():
    ref = date(2026, 12, 6)
    idx = pd.to_datetime(
        [
            "2025-11-01",  # > 365 days ago -> excluded
            "2026-02-15",
            "2026-05-15",
            "2026-08-15",
            "2026-11-15",
        ]
    ).tz_localize("America/New_York")
    series = pd.Series([0.24, 0.25, 0.25, 0.26, 0.26], index=idx)

    monthly = extract_recent_year_dividends(series, reference_date=ref)
    assert monthly == {2: 0.25, 5: 0.25, 8: 0.26, 11: 0.26}
    assert extract_recent_year_dividends(pd.Series(dtype=float), reference_date=ref) == {}
    assert extract_recent_year_dividends(None, reference_date=ref) == {}


def test_dividend_calendar_us_15pct_tax_vs_isa_and_zero_div():
    assets = [
        {
            "id": 1,
            "asset_type": "US_STOCK",
            "name": "애플",
            "ticker": "AAPL",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 10,
        },
        {
            "id": 2,
            "asset_type": "ISA_ETF",
            "name": "TIGER 미국S&P500",
            "ticker": "360750.KS",
            "account_name": "ISA 계좌",
            "currency": "KRW",
            "quantity": 100,
        },
        {
            "id": 3,
            "asset_type": "US_STOCK",
            "name": "버크셔",
            "ticker": "BRK-B",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 2,
        },
    ]
    market_tickers = {
        "AAPL": {"dividends_by_month": {2: 0.25, 5: 0.25, 8: 0.25, 11: 0.25}},
        "360750.KS": {"dividends_by_month": {12: 200.0}},  # 100주 * 200원 = 20,000원
        "BRK-B": {"dividends_by_month": {}},  # 무배당
    }

    div = calculate_dividend_calendar(
        assets, market_tickers, usd_krw_rate=1400.0, today=date(2026, 12, 6)
    )

    # AAPL: 10주 * $0.25 * 1400 = 3,500원/분기 * 4 = 14,000원 세전 -> 세후 85% = 11,900원 (2,975원 * 4)
    # ISA: 12월 20,000원 세전 -> 세후 20,000원 (ISA 비과세 한도 내)
    assert div["annual_pre_tax_krw"] == 34_000
    assert div["annual_after_tax_krw"] == 31_900
    assert div["current_month"] == 12
    assert div["current_month_after_tax_krw"] == 20_000
    assert div["monthly_avg_after_tax_krw"] == round(31_900 / 12)
    assert div["tax_summary"]["us_pre_tax_krw"] == 14_000
    assert div["tax_summary"]["us_after_tax_krw"] == 11_900
    assert div["tax_summary"]["isa_after_tax_krw"] == 20_000

    dec_entry = div["monthly_schedule"][11]
    assert dec_entry["month"] == 12
    assert len(dec_entry["items"]) == 1
    assert dec_entry["items"][0]["ticker"] == "360750.KS"


def test_guardrails_buffett_quick_check_and_missing_data_safety():
    sample_assets = [
        {
            "id": 1,
            "asset_type": "US_STOCK",
            "name": "애플",
            "ticker": "AAPL",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 10,
            "avg_price": 200.0,
            "current_price": 230.0,
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
            "sector": "Technology",
        },
        {
            "id": 2,
            "asset_type": "US_STOCK",
            "name": "데이터누락주",
            "ticker": "MISS",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 1,
            "avg_price": 100.0,
            "current_price": 100.0,
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
            "sector": "",
        },
        {
            "id": 3,
            "asset_type": "CASH",
            "name": "토스 예수금",
            "ticker": "",
            "account_name": "토스증권",
            "currency": "KRW",
            "quantity": 0,
            "avg_price": 0,
            "current_price": 0,
            "amount": 100_000,  # ~2.9% < 5% -> danger
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": True,
            "sector": "",
        },
    ]
    market_data = {
        "usd_krw_rate": 1400.0,
        "fx_is_live": True,
        "tickers": {
            "AAPL": {
                "current_price": 240.0,
                "price_live": True,
                "sector": "Technology",
                "dividends_by_month": {2: 0.25},
                "fundamentals": {
                    "roe_pct": 145.0,
                    "debt_to_equity_pct": 140.0,
                    "free_cashflow": 95_000_000_000.0,
                    "pe_ratio": 31.2,
                    "sector": "Technology",
                },
            },
            "MISS": {
                "current_price": None,
                "price_live": False,
                "sector": "",
                "dividends_by_month": {},
                "fundamentals": {
                    "roe_pct": None,
                    "debt_to_equity_pct": None,
                    "free_cashflow": None,
                    "pe_ratio": None,
                    "sector": "",
                },
            },
        },
    }

    analysis, db_updates = run_portfolio_analysis(
        sample_assets, market_data, today=date(2026, 12, 6)
    )
    assert analysis["fx_is_live"] is True
    assert analysis["live_price_count"] == 1
    assert len(db_updates) == 1 and db_updates[0]["current_price"] == 240.0

    # 비중 분석(6종 자산군, 통화, 섹터) 존재 확인
    assert len(analysis["asset_type_breakdown"]) == 6
    assert len(analysis["currency_breakdown"]) == 2
    assert any(s["sector"] == "Technology" for s in analysis["sector_breakdown"])

    # 가드레일 신호등: AAPL > 15% 위험, Technology > 30% 위험, 비상 현금 < 5% 위험
    g_map = {g["key"]: g for g in analysis["guardrails"]}
    assert g_map["single_stock"]["status"] == "danger"
    assert g_map["single_sector"]["status"] == "danger"
    assert g_map["emergency_cash"]["status"] == "danger"

    # 버핏 간이 점검: AAPL 우량, MISS는 누락 데이터여도 안전하게 '보통' 처리
    s_map = {s["ticker"]: s for s in analysis["stock_checks"]}
    assert s_map["AAPL"]["label"] == "우량"
    assert s_map["MISS"]["label"] == "보통"
    assert s_map["MISS"]["roe_display"] == "-"
    assert 0 <= analysis["health_score"] <= 100


def test_ai_prescription_fallback_and_discord_source_tag(monkeypatch, tmp_path):
    db_file = tmp_path / "diag.db"
    analysis = {
        "health_score": 82,
        "health_grade": "건강",
        "usd_krw_rate": 1410.5,
        "total_net_worth_krw": 10_000_000,
        "investable_cash_krw": 1_500_000,
        "savings_total_krw": 3_000_000,
        "safe_asset_ratio": 45.0,
        "asset_type_breakdown": [],
        "currency_breakdown": [],
        "sector_breakdown": [],
        "guardrails": [
            {"key": "single_stock", "title": "단일 종목 비중 (상한 15%)", "status": "good", "label": "양호", "value_text": "11.0%", "detail": "양호"}
        ],
        "stock_checks": [],
        "dividends": {
            "current_month": 12,
            "annual_pre_tax_krw": 120_000,
            "annual_after_tax_krw": 108_000,
            "monthly_avg_after_tax_krw": 9_000,
            "current_month_after_tax_krw": 20_000,
            "monthly_schedule": [],
        },
        "upcoming_maturities": [],
        "holdings_brief": [],
    }

    # 1. API 키 미설정 시 규칙 기반 폴백 + 출처 라벨 확인
    monkeypatch.setenv("GEMINI_API_KEY", "")
    with patch("core.ai_analyst.load_dotenv"):
        report = generate_portfolio_prescription(analysis)

    assert report["is_ai_generated"] is False
    assert "규칙 기반" in report["source_label"]
    assert len(report["strengths"]) >= 1
    assert len(report["weaknesses"]) >= 1
    assert len(report["action_plan"]) >= 1

    # 2. DB 저장 및 재조회 확인
    saved = save_portfolio_diagnosis(analysis, report, db_path=db_file)
    fetched = get_latest_portfolio_diagnosis(db_path=db_file)
    assert fetched is not None
    assert fetched["id"] == saved["id"]
    assert fetched["health_score"] == 82
    assert fetched["monthly_avg_dividend_after_tax_krw"] == 9_000

    # 3. 디스코드 진단서 임베드에 생성 방식(규칙 기반 폴백) 작게 표기 확인
    payload = build_diagnosis_report_payload(fetched)
    embed = payload["embeds"][0]
    assert "규칙 기반" in embed["description"]
    assert "규칙 기반" in embed["footer"]["text"]


def test_web_diagnosis_endpoints(tmp_path, monkeypatch):
    db_file = tmp_path / "web_diag.db"
    application = create_app(db_path=db_file, seed_on_startup=True)

    mock_market_data = {
        "usd_krw_rate": 1420.0,
        "fx_is_live": True,
        "tickers": {
            "AAPL": {
                "current_price": 235.0,
                "price_live": True,
                "sector": "Technology",
                "dividends_by_month": {2: 0.25, 5: 0.25, 8: 0.25, 11: 0.25},
                "fundamentals": {
                    "roe_pct": 140.0,
                    "debt_to_equity_pct": 150.0,
                    "free_cashflow": 90_000_000_000.0,
                    "pe_ratio": 30.0,
                    "sector": "Technology",
                },
            },
            "360750.KS": {
                "current_price": 21000.0,
                "price_live": True,
                "sector": "Index ETF",
                "dividends_by_month": {1: 50.0, 4: 50.0, 7: 50.0, 10: 50.0},
                "fundamentals": {"roe_pct": None, "debt_to_equity_pct": None, "free_cashflow": None, "pe_ratio": None, "sector": "Index ETF"},
            },
        },
    }

    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_DAILY", "https://discord.com/api/webhooks/123/abc")

    with TestClient(application) as client:
        # 진단 실행 전에는 latest가 None
        assert client.get("/api/diagnosis/latest").json()["diagnosis"] is None

        with patch("web.app.fetch_portfolio_market_data", return_value=mock_market_data), patch(
            "core.ai_analyst.load_dotenv"
        ):
            run_res = client.post("/api/diagnosis/run")
        assert run_res.status_code == 200
        body = run_res.json()
        assert body["diagnosis"]["usd_krw_rate"] == 1420.0
        assert body["diagnosis"]["annual_dividend_after_tax_krw"] > 0

        # DB 캐싱 재조회 확인 (API 재호출 없이 조회)
        latest_res = client.get("/api/diagnosis/latest").json()["diagnosis"]
        assert latest_res is not None
        assert latest_res["id"] == body["diagnosis"]["id"]

        # /portfolio HTML에 진단 요약과 생성 출처 라벨 반영 확인
        html = client.get("/portfolio").text
        assert "AI 정밀 진단 실행" in html
        assert "디스코드로 진단서 받기" in html
        assert "규칙 기반 분석" in html

        # 디스코드 진단서 발송 API 확인
        mock_resp = MagicMock(status_code=204, text="")
        with patch("core.discord_notifier.load_dotenv"), patch(
            "core.discord_notifier.requests.post", return_value=mock_resp
        ) as mock_post:
            disc_res = client.post("/api/discord/diagnosis")
        assert disc_res.status_code == 200
        assert disc_res.json()["ok"] is True
        assert mock_post.called
