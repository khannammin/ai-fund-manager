"""FastAPI web server and REST API for AI Fund Manager (Phase 1)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from core.ai_analyst import generate_portfolio_prescription
from core.database import (
    create_asset,
    create_trade_log,
    delete_asset,
    delete_trade_log,
    ensure_default_strategy_version,
    get_asset,
    get_cached_meta_json,
    get_latest_portfolio_diagnosis,
    get_latest_screener_run,
    init_db,
    list_assets,
    save_portfolio_diagnosis,
    save_screener_run,
    seed_sample_assets_if_needed,
    update_asset,
    update_asset_market_snapshot,
)
from core.discord_notifier import (
    get_webhook_status,
    send_daily_briefing,
    send_diagnosis_report,
    send_test_notification,
)
from core.evolution import (
    approve_or_rollback_strategy,
    build_evolution_dashboard,
    clear_sample_recommendations,
    get_effective_screener_strategy,
    record_recommendations_from_screener,
    run_ai_self_diagnosis,
    score_all_recommendations,
    seed_sample_recommendations,
)
from core.market_data import (
    fetch_cnn_fear_greed,
    fetch_fx_thermometer,
    fetch_macro_indicators,
    fetch_portfolio_market_data,
    is_us_market_open_day,
)
from core.portfolio import calculate_portfolio_summary
from core.portfolio_analyzer import run_portfolio_analysis
from core.regime import classify_fx_thermometer, determine_market_regime
from core.screener import run_buffett_screener
from jobs.daily_briefing import run_daily_briefing_job
from jobs.realtime_monitor import run_realtime_monitor

load_dotenv()

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _format_krw(value: float | int | None) -> str:
    if value is None:
        return "0원"
    return f"{round(value):,}원"


def _format_num(value: float | int | None, decimals: int = 2) -> str:
    if value is None:
        return "0"
    num = float(value)
    if num.is_integer():
        return f"{int(num):,}"
    return f"{num:,.{decimals}f}"


templates.env.filters["krw"] = _format_krw
templates.env.filters["num"] = _format_num


class AssetPayload(BaseModel):
    asset_type: Literal["US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF", "CASH", "SAVINGS"]
    name: str = Field(..., min_length=1, max_length=100)
    ticker: str = ""
    account_name: str = ""
    currency: Literal["KRW", "USD"] | None = None
    quantity: float = 0.0
    avg_price: float = 0.0
    current_price: float = 0.0
    amount: float = 0.0
    monthly_contribution: float = 0.0
    maturity_date: str = ""
    is_defensive: bool | None = None
    sector: str = ""
    memo: str = ""


class TradeLogPayload(BaseModel):
    trade_date: str = ""
    action: Literal["BUY", "SELL"]
    ticker: str = Field(..., min_length=1, max_length=20)
    name: str = ""
    account_name: str = "토스증권"
    currency: Literal["KRW", "USD"] = "USD"
    quantity: float = Field(..., gt=0)
    price: float = Field(..., gt=0)
    memo: str = ""


def _get_db_path(app: FastAPI) -> str | Path | None:
    return getattr(app.state, "db_path", None)


def create_app(db_path: str | Path | None = None, seed_on_startup: bool = True) -> FastAPI:
    """Create and configure the FastAPI application."""

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        target_db = _get_db_path(application)
        init_db(target_db)
        ensure_default_strategy_version(target_db)
        if seed_on_startup:
            seed_sample_assets_if_needed(target_db)
        yield

    application = FastAPI(
        title="나만의 AI 펀드매니저",
        description="워렌 버핏 스타일 개인 자산관리 · 종목추천 · 자동알림 대시보드",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.db_path = db_path

    def _load_summary(
        usd_krw_rate: float | None = None,
        regime_code: str | None = None,
    ) -> dict[str, Any]:
        target_db = _get_db_path(application)
        assets = list_assets(target_db)
        effective_rate = usd_krw_rate
        if effective_rate is None:
            latest = get_latest_portfolio_diagnosis(target_db)
            if latest and latest.get("usd_krw_rate"):
                effective_rate = float(latest["usd_krw_rate"])

        effective_regime = regime_code
        if effective_regime is None:
            latest_run = get_latest_screener_run(target_db)
            if latest_run and latest_run.get("regime_code"):
                effective_regime = str(latest_run["regime_code"])

        summary = calculate_portfolio_summary(
            assets,
            usd_krw_rate=effective_rate,
            regime=effective_regime or "NEUTRAL",
        )
        active_ver, _ = get_effective_screener_strategy(target_db)
        summary["strategy_version"] = active_ver
        return summary

    def _get_cached_aux(
        latest_run: dict[str, Any] | None,
        latest_diagnosis: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]:
        target_db = _get_db_path(application)
        cnn = None
        fx_thermo = None

        if latest_run and isinstance(latest_run.get("regime"), dict):
            cnn = latest_run["regime"].get("cnn_fear_greed")
            fx_thermo = latest_run["regime"].get("fx_thermometer")

        if cnn is None and latest_diagnosis:
            cnn = (latest_diagnosis.get("analysis") or {}).get("market_context", {}).get("cnn_fear_greed")
        if fx_thermo is None and latest_diagnosis:
            fx_thermo = (latest_diagnosis.get("analysis") or {}).get("market_context", {}).get("fx_thermometer")

        if cnn is None:
            cnn = get_cached_meta_json("cache_cnn_fear_greed", max_age_seconds=3600, db_path=target_db)
        if fx_thermo is None:
            raw_fx = get_cached_meta_json("cache_fx_thermometer", max_age_seconds=3600, db_path=target_db)
            if raw_fx:
                fx_thermo = classify_fx_thermometer(raw_fx)

        ex_map: dict[str, dict[str, Any]] = {}
        if latest_diagnosis:
            for h in (latest_diagnosis.get("analysis") or {}).get("holding_ex_dividends") or []:
                ex_map[h["ticker"]] = h
        if latest_run:
            for h in (latest_run.get("results") or {}).get("holding_ex_dividends") or []:
                ex_map[h["ticker"]] = h
        holding_ex_divs = sorted(ex_map.values(), key=lambda x: x.get("days", 99))
        return cnn, fx_thermo, holding_ex_divs

    # ------------------------------------------------------------------
    # HTML Pages (4-Tab Minimal Navigation)
    # ------------------------------------------------------------------
    @application.get("/", response_class=HTMLResponse)
    def home_page(request: Request):
        target_db = _get_db_path(application)
        latest_run = get_latest_screener_run(target_db)
        latest_diagnosis = get_latest_portfolio_diagnosis(target_db)
        regime_code = latest_run["regime_code"] if latest_run else "NEUTRAL"
        summary = _load_summary(regime_code=regime_code)
        webhook_status = get_webhook_status()
        cnn_fg, fx_thermo, holding_ex_divs = _get_cached_aux(latest_run, latest_diagnosis)
        return templates.TemplateResponse(
            request=request,
            name="home.html",
            context={
                "active_tab": "home",
                "page_title": "홈",
                "summary": summary,
                "webhook_status": webhook_status,
                "latest_regime": latest_run["regime"] if latest_run else None,
                "cnn_fear_greed": cnn_fg,
                "fx_thermometer": fx_thermo,
                "holding_ex_dividends": holding_ex_divs,
            },
        )

    @application.get("/screener", response_class=HTMLResponse)
    def screener_page(request: Request):
        target_db = _get_db_path(application)
        latest_run = get_latest_screener_run(target_db)
        market_status = is_us_market_open_day()
        return templates.TemplateResponse(
            request=request,
            name="screener.html",
            context={
                "active_tab": "screener",
                "page_title": "종목 발굴",
                "latest_run": latest_run,
                "market_status": market_status,
            },
        )

    @application.get("/portfolio", response_class=HTMLResponse)
    def portfolio_page(request: Request):
        target_db = _get_db_path(application)
        latest_diagnosis = get_latest_portfolio_diagnosis(target_db)
        latest_run = get_latest_screener_run(target_db)
        fx_rate = (
            float(latest_diagnosis["usd_krw_rate"])
            if latest_diagnosis and latest_diagnosis.get("usd_krw_rate")
            else None
        )
        summary = _load_summary(usd_krw_rate=fx_rate)
        _, _, holding_ex_divs = _get_cached_aux(latest_run, latest_diagnosis)
        holding_ex_map = {h["ticker"]: h for h in holding_ex_divs}
        return templates.TemplateResponse(
            request=request,
            name="portfolio.html",
            context={
                "active_tab": "portfolio",
                "page_title": "내 자산 관리",
                "summary": summary,
                "latest_diagnosis": latest_diagnosis,
                "holding_ex_map": holding_ex_map,
            },
        )

    @application.get("/evolution", response_class=HTMLResponse)
    def evolution_page(request: Request):
        target_db = _get_db_path(application)
        dashboard = build_evolution_dashboard(target_db)
        return templates.TemplateResponse(
            request=request,
            name="evolution.html",
            context={
                "active_tab": "evolution",
                "page_title": "AI 진화 · 복기",
                "evo": dashboard,
            },
        )

    # ------------------------------------------------------------------
    # REST API — Assets & Portfolio Summary
    # ------------------------------------------------------------------
    @application.get("/api/portfolio/summary")
    def api_portfolio_summary():
        return _load_summary()

    @application.get("/api/assets")
    def api_list_assets():
        return {"assets": list_assets(_get_db_path(application))}

    @application.get("/api/assets/{asset_id}")
    def api_get_asset(asset_id: int):
        item = get_asset(asset_id, _get_db_path(application))
        if item is None:
            raise HTTPException(status_code=404, detail="자산을 찾을 수 없습니다.")
        return item

    @application.post("/api/assets", status_code=201)
    def api_create_asset(payload: AssetPayload):
        try:
            created = create_asset(payload.model_dump(), _get_db_path(application))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"asset": created, "summary": _load_summary()}

    @application.put("/api/assets/{asset_id}")
    def api_update_asset(asset_id: int, payload: AssetPayload):
        try:
            updated = update_asset(asset_id, payload.model_dump(), _get_db_path(application))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="수정할 자산을 찾을 수 없습니다.")
        return {"asset": updated, "summary": _load_summary()}

    @application.delete("/api/assets/{asset_id}")
    def api_delete_asset(asset_id: int):
        deleted = delete_asset(asset_id, _get_db_path(application))
        if not deleted:
            raise HTTPException(status_code=404, detail="삭제할 자산을 찾을 수 없습니다.")
        return {"ok": True, "summary": _load_summary()}

    # ------------------------------------------------------------------
    # REST API — Discord 2-Channel Test Notification
    # ------------------------------------------------------------------
    @application.post("/api/discord/test/{channel}")
    def api_discord_test(channel: str):
        summary = _load_summary()
        result = send_test_notification(channel, summary)
        status_code = 200 if result["ok"] else 400
        return JSONResponse(content=result, status_code=status_code)

    # ------------------------------------------------------------------
    # REST API — Phase 1.5 Portfolio Diagnosis, Dividends & AI Report
    # ------------------------------------------------------------------
    @application.get("/api/diagnosis/latest")
    def api_diagnosis_latest():
        latest = get_latest_portfolio_diagnosis(_get_db_path(application))
        return {"diagnosis": latest}

    @application.post("/api/diagnosis/run")
    def api_diagnosis_run():
        target_db = _get_db_path(application)
        assets = list_assets(target_db)
        if not assets:
            raise HTTPException(
                status_code=400,
                detail="진단할 자산이 없습니다. 먼저 자산을 1건 이상 등록해 주세요.",
            )

        market_data = fetch_portfolio_market_data(assets)
        cnn_fg = fetch_cnn_fear_greed(db_path=target_db)
        fx_thermo = classify_fx_thermometer(fetch_fx_thermometer(db_path=target_db))
        analysis, db_updates = run_portfolio_analysis(
            assets,
            market_data,
            market_context={"cnn_fear_greed": cnn_fg, "fx_thermometer": fx_thermo},
        )

        for upd in db_updates:
            update_asset_market_snapshot(
                upd["id"],
                current_price=upd.get("current_price"),
                sector=upd.get("sector"),
                db_path=target_db,
            )

        ai_report = generate_portfolio_prescription(analysis)
        saved = save_portfolio_diagnosis(analysis, ai_report, db_path=target_db)
        refreshed_summary = _load_summary(usd_krw_rate=analysis["usd_krw_rate"])
        return {"diagnosis": saved, "summary": refreshed_summary}

    @application.post("/api/discord/diagnosis")
    def api_discord_diagnosis():
        target_db = _get_db_path(application)
        latest = get_latest_portfolio_diagnosis(target_db)
        if latest is None:
            return JSONResponse(
                content={
                    "ok": False,
                    "message": "저장된 진단 결과가 없습니다. 먼저 [AI 정밀 진단 실행]을 눌러 주세요.",
                },
                status_code=400,
            )
        result = send_diagnosis_report(latest)
        status_code = 200 if result["ok"] else 400
        return JSONResponse(content=result, status_code=status_code)

    # ------------------------------------------------------------------
    # REST API — Phase 2 Market Regime, 3-Stage Buffett Screener & Briefing
    # ------------------------------------------------------------------
    @application.get("/api/screener/latest")
    def api_screener_latest():
        latest = get_latest_screener_run(_get_db_path(application))
        return {"run": latest}

    @application.get("/api/market/aux")
    def api_market_aux():
        """Fetch cached (1h TTL) CNN Fear & Greed Index and USD/KRW FX thermometer safely."""
        target_db = _get_db_path(application)
        cnn_fg = fetch_cnn_fear_greed(db_path=target_db)
        fx_thermo = classify_fx_thermometer(fetch_fx_thermometer(db_path=target_db))
        return {"cnn_fear_greed": cnn_fg, "fx_thermometer": fx_thermo}

    @application.post("/api/screener/run")
    def api_screener_run():
        target_db = _get_db_path(application)
        macro = fetch_macro_indicators()
        regime = determine_market_regime(macro, db_path=target_db)
        summary = _load_summary(regime_code=regime["code"])
        active_ver, _ = get_effective_screener_strategy(target_db)
        results = run_buffett_screener(summary, regime, top_n=5, db_path=target_db)
        record_recommendations_from_screener(
            results,
            regime,
            strategy_version=active_ver,
            db_path=target_db,
        )
        saved = save_screener_run(
            regime,
            results,
            strategy_version=active_ver,
            db_path=target_db,
        )
        return {"run": saved}

    @application.post("/api/briefing/send")
    def api_briefing_send():
        """Run the real Phase 2.5 daily_briefing pipeline (force=True for manual web trigger)."""
        target_db = _get_db_path(application)
        result = run_daily_briefing_job(force=True, dry_run=False, db_path=target_db)
        status_code = 200 if result.get("ok") else 400
        return JSONResponse(content=result, status_code=status_code)

    # ------------------------------------------------------------------
    # REST API — Phase 3 Realtime Monitor, Scoring, AI Evolution & Trades
    # ------------------------------------------------------------------
    @application.post("/api/monitor/check")
    def api_monitor_check():
        """Manually run 1 cycle of Phase 3 realtime urgent monitor (force_check=True)."""
        target_db = _get_db_path(application)
        result = run_realtime_monitor(force_check=True, dry_run=False, db_path=target_db)
        status_code = 200 if result.get("ok") else 400
        return JSONResponse(content=result, status_code=status_code)

    @application.post("/api/evolution/score")
    def api_evolution_score():
        target_db = _get_db_path(application)
        res = score_all_recommendations(db_path=target_db)
        return {"ok": True, **res, "message": f"총수익률 채점 완료 ({res['updated_count']}건 갱신)"}

    @application.post("/api/evolution/diagnose")
    def api_evolution_diagnose():
        target_db = _get_db_path(application)
        res = run_ai_self_diagnosis(db_path=target_db)
        proposed = res["proposed"]
        return {
            "ok": True,
            "proposed": proposed,
            "message": f"AI 자가진단 완료! {proposed['version']} 개선안이 제안되었습니다. 검토 후 [적용하기]를 눌러 주세요.",
        }

    @application.post("/api/evolution/samples/seed")
    def api_evolution_seed_samples():
        target_db = _get_db_path(application)
        seeded = seed_sample_recommendations(db_path=target_db)
        return {
            "ok": True,
            "count": len(seeded),
            "message": f"테스트용 샘플 성적표 {len(seeded)}건을 불러왔습니다.",
        }

    @application.delete("/api/evolution/samples")
    def api_evolution_clear_samples():
        target_db = _get_db_path(application)
        deleted = clear_sample_recommendations(db_path=target_db)
        return {
            "ok": True,
            "deleted": deleted,
            "message": f"샘플 성적표 {deleted}건을 모두 삭제했습니다.",
        }

    @application.post("/api/evolution/strategy/{version}/activate")
    def api_evolution_activate_strategy(version: str):
        target_db = _get_db_path(application)
        activated = approve_or_rollback_strategy(version, db_path=target_db)
        if activated is None:
            raise HTTPException(status_code=404, detail="전략 버전을 찾을 수 없습니다.")
        return {
            "ok": True,
            "active_strategy": activated,
            "message": f"전략 {activated['version']} 이(가) 활성화되었습니다. 다음 종목 발굴과 브리핑부터 즉시 반영됩니다.",
        }

    @application.post("/api/trades", status_code=201)
    def api_create_trade(payload: TradeLogPayload):
        try:
            created = create_trade_log(payload.model_dump(), db_path=_get_db_path(application))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "trade": created}

    @application.delete("/api/trades/{trade_id}")
    def api_delete_trade(trade_id: int):
        deleted = delete_trade_log(trade_id, db_path=_get_db_path(application))
        if not deleted:
            raise HTTPException(status_code=404, detail="매매 기록을 찾을 수 없습니다.")
        return {"ok": True}

    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("APP_HOST", "127.0.0.1")
    port = int(os.getenv("APP_PORT", "8000"))
    uvicorn.run("web.app:app", host=host, port=port, reload=True)
