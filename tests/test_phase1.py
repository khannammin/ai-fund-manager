"""Phase 1 unit & integration tests for DB, portfolio rules, Discord notifier, and FastAPI web."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from core.database import (
    create_asset,
    delete_asset,
    get_asset,
    init_db,
    list_assets,
    seed_sample_assets_if_needed,
    update_asset,
)
from core.discord_notifier import (
    build_daily_test_payload,
    build_urgent_test_payload,
    send_test_notification,
)
from core.portfolio import calculate_portfolio_summary
from web.app import create_app


def test_database_crud_all_five_asset_types(tmp_path):
    db_file = tmp_path / "test.db"
    init_db(db_file)

    us_stock = create_asset(
        {
            "asset_type": "US_STOCK",
            "name": "마이크로소프트",
            "ticker": "MSFT",
            "currency": "USD",
            "quantity": 2,
            "avg_price": 400.0,
            "current_price": 420.0,
        },
        db_path=db_file,
    )
    us_etf = create_asset(
        {
            "asset_type": "US_ETF",
            "name": "미국 초단기 국채",
            "ticker": "SGOV",
            "currency": "USD",
            "quantity": 10,
            "avg_price": 100.0,
            "current_price": 100.5,
        },
        db_path=db_file,
    )
    isa_etf = create_asset(
        {
            "asset_type": "ISA_ETF",
            "name": "TIGER 미국S&P500",
            "ticker": "360750.KS",
            "currency": "KRW",
            "quantity": 100,
            "avg_price": 19000,
            "current_price": 20000,
        },
        db_path=db_file,
    )
    cash = create_asset(
        {
            "asset_type": "CASH",
            "name": "토스 예수금",
            "currency": "KRW",
            "amount": 1000000,
        },
        db_path=db_file,
    )
    savings = create_asset(
        {
            "asset_type": "SAVINGS",
            "name": "비상 적금",
            "currency": "KRW",
            "amount": 2500000,
            "monthly_contribution": 250000,
            "maturity_date": "2027-01-15",
        },
        db_path=db_file,
    )

    assert us_etf["is_defensive"] is True
    assert len(list_assets(db_file)) == 5

    updated = update_asset(
        savings["id"],
        {"amount": 2750000, "monthly_contribution": 300000},
        db_path=db_file,
    )
    assert updated is not None
    assert updated["amount"] == 2750000.0
    assert updated["monthly_contribution"] == 300000.0

    assert delete_asset(cash["id"], db_path=db_file) is True
    assert get_asset(cash["id"], db_path=db_file) is None
    assert len(list_assets(db_file)) == 4
    assert us_stock["ticker"] == "MSFT"
    assert isa_etf["account_name"] == "ISA 계좌"


def test_sample_seed_runs_only_once(tmp_path):
    db_file = tmp_path / "seed.db"
    assert seed_sample_assets_if_needed(db_file) is True
    seeded_assets = list_assets(db_file)
    assert len(seeded_assets) == 4

    # 사용자가 모든 자산을 삭제해도 다시 시드되지 않아야 함
    for item in seeded_assets:
        delete_asset(item["id"], db_path=db_file)
    assert list_assets(db_file) == []
    assert seed_sample_assets_if_needed(db_file) is False
    assert list_assets(db_file) == []


def test_portfolio_rules_cash_only_and_savings_maturity_and_guardrail(tmp_path):
    today = date(2026, 12, 6)
    assets = [
        {
            "id": 1,
            "asset_type": "US_STOCK",
            "name": "애플",
            "ticker": "AAPL",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 10,
            "avg_price": 200.0,
            "current_price": 200.0,  # 2,000 USD * 1400 = 2,800,000 KRW (28% > 15% guardrail)
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
        },
        {
            "id": 2,
            "asset_type": "ISA_ETF",
            "name": "TIGER S&P500",
            "ticker": "360750.KS",
            "account_name": "ISA 계좌",
            "currency": "KRW",
            "quantity": 100,
            "avg_price": 20000,
            "current_price": 22000,  # 2,200,000 KRW
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": False,
        },
        {
            "id": 3,
            "asset_type": "US_ETF",
            "name": "초단기 국채",
            "ticker": "SGOV",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 5,
            "avg_price": 100.0,
            "current_price": 100.0,  # 700,000 KRW (defensive)
            "amount": 0,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": True,
        },
        {
            "id": 4,
            "asset_type": "CASH",
            "name": "토스 예수금",
            "ticker": "",
            "account_name": "토스증권",
            "currency": "KRW",
            "quantity": 0,
            "avg_price": 0,
            "current_price": 0,
            "amount": 1300000,
            "monthly_contribution": 0,
            "maturity_date": "",
            "is_defensive": True,
        },
        {
            "id": 5,
            "asset_type": "SAVINGS",
            "name": "청년 자유적금",
            "ticker": "",
            "account_name": "은행 적금",
            "currency": "KRW",
            "quantity": 0,
            "avg_price": 0,
            "current_price": 0,
            "amount": 3000000,
            "monthly_contribution": 300000,
            "maturity_date": (today + timedelta(days=15)).isoformat(),
            "is_defensive": True,
        },
    ]

    summary = calculate_portfolio_summary(assets, usd_krw_rate=1400.0, today=today)

    # 총 순자산 = 2,800,000 + 2,200,000 + 700,000 + 1,300,000 + 3,000,000 = 10,000,000
    assert summary["total_net_worth_krw"] == 10_000_000
    # 즉시 투자 가능 금액은 오직 CASH (1,300,000) — 적금 절대 제외!
    assert summary["investable_cash_krw"] == 1_300_000
    # 전체 안전자산 = CASH(1.3M) + SAVINGS(3.0M) + SGOV(0.7M) = 5.0M -> 50.0%
    assert summary["safe_asset_krw"] == 5_000_000
    assert summary["safe_asset_ratio"] == 50.0

    # 적금 만기 D-15 알림 확인
    assert len(summary["upcoming_maturities"]) == 1
    assert summary["upcoming_maturities"][0]["days_to_maturity"] == 15

    # 단일 개별주 15% 가드레일 초과 -> 고평가 주의 뱃지
    aapl = next(a for a in summary["assets"] if a["ticker"] == "AAPL")
    assert aapl["status_badge"] == "고평가 주의"
    assert any("15%" in alert for alert in summary["guardrail_alerts"])


def test_discord_payloads_and_send(monkeypatch):
    summary = calculate_portfolio_summary([], usd_krw_rate=1400.0)
    daily_payload = build_daily_test_payload(summary)
    urgent_payload = build_urgent_test_payload(summary)

    assert daily_payload["embeds"][0]["title"].startswith("📊")
    assert urgent_payload["embeds"][0]["title"].startswith("🚨")

    # 웹훅 미설정 시 안전하게 안내 반환
    monkeypatch.setenv("DISCORD_WEBHOOK_DAILY", "")
    with patch("core.discord_notifier.load_dotenv"):
        res_missing = send_test_notification("daily", summary)
    assert res_missing["ok"] is False
    assert "DISCORD_WEBHOOK_DAILY" in res_missing["message"]

    # 웹훅 설정 + 정상 응답 모킹
    monkeypatch.setenv("DISCORD_WEBHOOK_DAILY", "https://discord.com/api/webhooks/123/abc")
    mock_resp = MagicMock(status_code=204, text="")
    with patch("core.discord_notifier.load_dotenv"), patch(
        "core.discord_notifier.requests.post", return_value=mock_resp
    ) as mock_post:
        res_ok = send_test_notification("daily", summary)
    assert res_ok["ok"] is True
    assert mock_post.called


def test_web_app_pages_and_api(tmp_path):
    db_file = tmp_path / "web_test.db"
    application = create_app(db_path=db_file, seed_on_startup=True)

    with TestClient(application) as client:
        # 4개 탭 페이지 모두 정상 응답
        for route in ("/", "/screener", "/portfolio", "/evolution"):
            resp = client.get(route)
            assert resp.status_code == 200

        home_html = client.get("/").text
        assert "총 순자산" in home_html
        assert "#정기-브리핑 지금 발송" in home_html
        assert "#긴급-타이밍 지금 점검" in home_html
        assert "적금 만기 예정" in home_html

        # 초기 시드 4건 확인
        assets_res = client.get("/api/assets").json()
        assert len(assets_res["assets"]) == 4

        # API로 신규 US_ETF 등록 -> 수정 -> 삭제
        create_res = client.post(
            "/api/assets",
            json={
                "asset_type": "US_ETF",
                "name": "VOO S&P500",
                "ticker": "VOO",
                "currency": "USD",
                "quantity": 3,
                "avg_price": 500,
                "current_price": 520,
            },
        )
        assert create_res.status_code == 201
        new_id = create_res.json()["asset"]["id"]

        update_res = client.put(
            f"/api/assets/{new_id}",
            json={
                "asset_type": "US_ETF",
                "name": "VOO S&P500",
                "ticker": "VOO",
                "currency": "USD",
                "quantity": 4,
                "avg_price": 505,
                "current_price": 530,
            },
        )
        assert update_res.status_code == 200
        assert update_res.json()["asset"]["quantity"] == 4.0

        del_res = client.delete(f"/api/assets/{new_id}")
        assert del_res.status_code == 200
        assert len(client.get("/api/assets").json()["assets"]) == 4

        # 국내 주식 (KR_STOCK) 등록·수정·삭제 확인
        kr_res = client.post(
            "/api/assets",
            json={
                "asset_type": "KR_STOCK",
                "name": "삼성전자",
                "ticker": "005930",
                "currency": "KRW",
                "quantity": 10,
                "avg_price": 60000,
                "current_price": 65000,
            },
        )
        assert kr_res.status_code == 201
        kr_asset = kr_res.json()["asset"]
        assert kr_asset["asset_type"] == "KR_STOCK"
        assert kr_asset["currency"] == "KRW"
        assert "국내 주식" in client.get("/portfolio").text
        assert client.delete(f"/api/assets/{kr_asset['id']}").status_code == 200
