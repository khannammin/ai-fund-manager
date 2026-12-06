"""Phase 3 tests: intraday monitor (ex-div filter & 4h cooldown), Total Return & Alpha, approval evolution & UI."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from core.database import (
    create_asset,
    create_recommendation,
    get_active_strategy_version,
    init_db,
    list_recommendations,
)
from core.evolution import (
    approve_or_rollback_strategy,
    clear_sample_recommendations,
    get_effective_screener_strategy,
    run_ai_self_diagnosis,
    score_all_recommendations,
    seed_sample_recommendations,
)
from core.portfolio import calculate_portfolio_summary
from core.regime import determine_market_regime
from core.screener import run_buffett_screener
from jobs.realtime_monitor import run_realtime_monitor
from web.app import create_app


def test_realtime_monitor_ex_dividend_filter_and_4h_cooldown(tmp_path, monkeypatch):
    db_file = tmp_path / "monitor.db"
    init_db(db_file)
    create_asset(
        {
            "asset_type": "US_STOCK",
            "name": "배당락종목",
            "ticker": "EXDV",
            "currency": "USD",
            "quantity": 10,
            "avg_price": 100.0,
            "current_price": 100.0,
        },
        db_path=db_file,
    )
    create_asset(
        {
            "asset_type": "US_STOCK",
            "name": "급락종목",
            "ticker": "DROP",
            "currency": "USD",
            "quantity": 5,
            "avg_price": 200.0,
            "current_price": 200.0,
        },
        db_path=db_file,
    )

    quotes = {
        "^GSPC": {"ticker": "^GSPC", "current_price": 5800.0, "change_pct": -0.5, "is_ex_dividend_today": False, "fetch_ok": True},
        "EXDV": {
            "ticker": "EXDV",
            "current_price": 95.0,
            "change_pct": -5.0,
            "ex_dividend_date": "2026-12-07",
            "is_ex_dividend_today": True,  # 배당락일 자연 하락 -> 알림 제외!
            "fetch_ok": True,
        },
        "DROP": {
            "ticker": "DROP",
            "current_price": 188.0,
            "change_pct": -6.0,
            "ex_dividend_date": "",
            "is_ex_dividend_today": False,  # 진짜 급락 -> 알림 발생!
            "fetch_ok": True,
        },
    }

    monkeypatch.setenv("DISCORD_WEBHOOK_URGENT", "https://discord.com/api/webhooks/123/abc")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    mock_resp = MagicMock(status_code=204, text="")

    with patch("core.discord_notifier.load_dotenv"), patch(
        "core.ai_analyst.load_dotenv"
    ), patch("core.discord_notifier.requests.post", return_value=mock_resp) as mock_post:
        first = run_realtime_monitor(
            force_check=False,
            reference_date=date(2026, 12, 7),
            db_path=db_file,
            market_open_checker=lambda: {"is_open_now": True, "market_date": "2026-12-07", "reason": "개장 중"},
            quote_fetcher=lambda sym, reference_date=None: quotes[sym],
            news_fetcher=lambda sym, limit=5: [],
        )
        # 1회차: EXDV는 배당락 필터링 제외, DROP만 알림 발송
        assert first["ok"] is True
        assert [e["ticker"] for e in first["events"]] == ["DROP"]
        assert [f["ticker"] for f in first["filtered_ex_div"]] == ["EXDV"]
        assert mock_post.call_count == 1

        # 2회차(즉시 재실행): DROP은 4시간 쿨타임으로 스킵되어야 함!
        second = run_realtime_monitor(
            force_check=False,
            reference_date=date(2026, 12, 7),
            db_path=db_file,
            market_open_checker=lambda: {"is_open_now": True, "market_date": "2026-12-07", "reason": "개장 중"},
            quote_fetcher=lambda sym, reference_date=None: quotes[sym],
            news_fetcher=lambda sym, limit=5: [],
        )
        assert second["events"] == []
        assert "DROP" in second["cooldown_skipped"]
        assert mock_post.call_count == 1  # 중복 발송 없음


def test_total_return_scoring_includes_dividends_and_alpha(tmp_path):
    db_file = tmp_path / "score.db"
    today = date(2026, 12, 6)
    rec = create_recommendation(
        {
            "ticker": "MSFT",
            "name": "Microsoft",
            "recommended_at": (today - timedelta(days=35)).isoformat(),
            "price_at_rec": 400.0,
            "buffett_score": 88,
            "strategy_version": "v1.0",
            "is_sample": False,
        },
        db_path=db_file,
    )

    def fake_return(ticker, start_d, end_d, price_at_start=None):
        days = (end_d - start_d).days
        if ticker == "^GSPC":
            return {"total_return_pct": 1.0 if days == 7 else 3.0, "dividends_sum": 0.0}
        # MSFT: 주가 +4% + 배당 $2(+0.5%) = 총수익률 +4.5% (1w), +9.5% (1m)
        return {
            "total_return_pct": 4.5 if days == 7 else 9.5,
            "dividends_sum": 0.0 if days == 7 else 2.0,
        }

    res = score_all_recommendations(db_path=db_file, today=today, return_fetcher=fake_return)
    assert res["updated_count"] == 1

    updated = list_recommendations(db_path=db_file)[0]
    assert updated["id"] == rec["id"]
    assert updated["return_1w_pct"] == 4.5
    assert updated["alpha_1w_pct"] == 3.5
    assert updated["return_1m_pct"] == 9.5
    assert updated["alpha_1m_pct"] == 6.5
    assert updated["dividends_1m_usd"] == 2.0
    assert updated["return_3m_pct"] is None  # 35일 경과이므로 3개월은 아직 미도래
    assert updated["outcome_status"] == "WIN"


def test_approval_evolution_and_active_strategy_propagates_to_screener(tmp_path, monkeypatch):
    db_file = tmp_path / "evo.db"
    monkeypatch.setenv("GEMINI_API_KEY", "")

    # 1. 샘플 시드 4건 -> 자가진단 실행 -> v1.1은 PROPOSED(자동 덮어쓰기 안 됨!)
    seeded = seed_sample_recommendations(db_path=db_file)
    assert len(seeded) == 4
    assert get_active_strategy_version(db_file)["version"] == "v1.0"

    with patch("core.ai_analyst.load_dotenv"):
        diag = run_ai_self_diagnosis(db_path=db_file)
    assert diag["proposed"]["version"] == "v1.1"
    assert diag["proposed"]["status"] == "PROPOSED"
    assert get_active_strategy_version(db_file)["version"] == "v1.0"  # 아직 v1.0 유지!

    # 2. 사용자가 [적용하기] 승인 -> v1.1 활성화 + 스크리너에 즉시 반영 확인
    approve_or_rollback_strategy("v1.1", db_path=db_file)
    active_ver, eff_strategy = get_effective_screener_strategy(db_path=db_file)
    assert active_ver == "v1.1"
    assert eff_strategy["screener"]["min_buffett_score"] == diag["proposed"]["params"]["min_buffett_score"]

    # 스크리너가 실제로 DB 활성 전략 v1.1을 읽어서 실행하는지 검증
    summary = calculate_portfolio_summary([], usd_krw_rate=1400.0)
    regime = determine_market_regime(
        {"is_live": True, "vix": 16.0, "sp500_vs_ma200_pct": 2.0, "sp500_drawdown_pct": -1.0, "us10y_yield": 4.0},
        include_aux=False,
    )
    sc_out = run_buffett_screener(
        summary,
        regime,
        db_path=db_file,
        stock_tickers_override=[],
        metrics_fetcher=lambda *a, **k: {"ticker": "", "is_etf": True, "fetch_ok": False, "current_price": None},
    )
    assert sc_out["strategy_version"] == "v1.1"

    # 3. [되돌리기]로 v1.0 복구 확인
    approve_or_rollback_strategy("v1.0", db_path=db_file)
    assert get_active_strategy_version(db_file)["version"] == "v1.0"

    # 4. [샘플 전체 삭제] 시 실전 데이터는 유지되고 샘플만 삭제되는지 확인
    create_recommendation(
        {"ticker": "AAPL", "name": "Apple", "price_at_rec": 230.0, "buffett_score": 85, "is_sample": False},
        db_path=db_file,
    )
    deleted_cnt = clear_sample_recommendations(db_path=db_file)
    assert deleted_cnt == 4
    remaining = list_recommendations(db_path=db_file)
    assert len(remaining) == 1 and remaining[0]["ticker"] == "AAPL"


def test_web_evolution_tab_trades_samples_and_monitor_endpoint(tmp_path, monkeypatch):
    db_file = tmp_path / "web_p3.db"
    monkeypatch.setenv("GEMINI_API_KEY", "")
    application = create_app(db_path=db_file, seed_on_startup=True)

    with TestClient(application) as client:
        # 1. /evolution 렌더링 및 샘플 시드 -> 자가진단 -> 승인 -> 샘플 삭제
        assert client.get("/evolution").status_code == 200
        assert client.post("/api/evolution/samples/seed").status_code == 200

        with patch("core.ai_analyst.load_dotenv"):
            d_res = client.post("/api/evolution/diagnose")
        assert d_res.status_code == 200
        assert d_res.json()["proposed"]["version"] == "v1.1"

        evo_html = client.get("/evolution").text
        assert "v1.1 적용하기" in evo_html
        assert "샘플 전체 삭제" in evo_html

        act_res = client.post("/api/evolution/strategy/v1.1/activate")
        assert act_res.status_code == 200
        assert act_res.json()["active_strategy"]["version"] == "v1.1"

        del_samples = client.delete("/api/evolution/samples")
        assert del_samples.status_code == 200
        assert del_samples.json()["deleted"] == 4

        # 2. 매매일지 등록 및 삭제
        tr_res = client.post(
            "/api/trades",
            json={
                "action": "BUY",
                "trade_date": "2026-12-06",
                "ticker": "MSFT",
                "name": "마이크로소프트",
                "quantity": 2,
                "price": 410.0,
                "currency": "USD",
                "account_name": "토스증권",
                "memo": "조정 구간 1차 분할 매수",
            },
        )
        assert tr_res.status_code == 201
        tr_id = tr_res.json()["trade"]["id"]
        assert "조정 구간 1차 분할 매수" in client.get("/evolution").text
        assert client.delete(f"/api/trades/{tr_id}").status_code == 200

        # 3. /api/monitor/check가 force_check=True로 realtime_monitor 호출 확인
        with patch(
            "web.app.run_realtime_monitor",
            return_value={"ok": True, "message": "점검 완료"},
        ) as mock_mon:
            mon_res = client.post("/api/monitor/check")
        assert mon_res.status_code == 200
        mock_mon.assert_called_once()
        assert mock_mon.call_args.kwargs["force_check"] is True
