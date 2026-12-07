"""NYSE open-day regular briefing runner -> Discord #정기-브리핑."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any

# Allow running directly as `python jobs/daily_briefing.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.database import (  # noqa: E402
    init_db,
    list_assets,
    save_screener_run,
    seed_sample_assets_if_needed,
    update_asset_market_snapshot,
)
from core.discord_notifier import (  # noqa: E402
    build_daily_briefing_payload,
    send_daily_briefing,
)
from core.evolution import (  # noqa: E402
    get_effective_screener_strategy,
    record_recommendations_from_screener,
)
from core.market_data import (  # noqa: E402
    fetch_macro_indicators,
    fetch_portfolio_market_data,
    is_us_market_open_day,
)
from core.portfolio import calculate_portfolio_summary  # noqa: E402
from core.regime import determine_market_regime  # noqa: E402
from core.screener import run_buffett_screener  # noqa: E402


def _sync_holding_live_prices(
    assets: list[dict[str, Any]],
    *,
    target_date: date | None = None,
    db_path: str | Path | None = None,
) -> tuple[list[dict[str, Any]], float, int, list[dict[str, Any]]]:
    """Fetch live prices & FX for all held stocks/ETFs and persist updated prices to DB."""
    market_data = fetch_portfolio_market_data(assets, reference_date=target_date)
    fx_rate = float(market_data.get("usd_krw_rate") or 1400.0)
    tickers_map: dict[str, dict[str, Any]] = market_data.get("tickers") or {}

    updated_count = 0
    holding_ex_divs: list[dict[str, Any]] = []
    refreshed: list[dict[str, Any]] = []

    for asset in assets:
        copied = dict(asset)
        if copied.get("asset_type") in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            sym = str(copied.get("ticker") or "").strip().upper()
            snap = tickers_map.get(sym) or {}
            live_price = snap.get("current_price")
            live_sector = snap.get("sector") or ""

            if live_price is not None and float(live_price) > 0:
                copied["current_price"] = float(live_price)
                if live_sector and (
                    not copied.get("sector") or copied.get("asset_type") in ("US_STOCK", "KR_STOCK")
                ):
                    copied["sector"] = live_sector
                update_asset_market_snapshot(
                    int(copied["id"]),
                    current_price=float(live_price),
                    sector=copied.get("sector") or None,
                    db_path=db_path,
                )
                updated_count += 1

            days = snap.get("days_to_ex_dividend")
            ex_date = str(snap.get("ex_dividend_date") or "").strip()
            if days is not None and ex_date and 0 <= int(days) <= 7:
                d = int(days)
                badge = f"배당락일 D-{d}" if d > 0 else "오늘 배당락일"
                holding_ex_divs.append(
                    {
                        "asset_id": copied.get("id"),
                        "name": copied["name"],
                        "ticker": sym,
                        "account_name": copied.get("account_name", ""),
                        "ex_dividend_date": ex_date,
                        "days": d,
                        "badge": badge,
                        "one_line": f"{copied['name']}({sym}) {badge} ({ex_date})",
                    }
                )
        refreshed.append(copied)

    holding_ex_divs.sort(key=lambda x: x["days"])
    return refreshed, fx_rate, updated_count, holding_ex_divs


def run_daily_briefing_job(
    *,
    target_date: date | None = None,
    force: bool = False,
    dry_run: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Check NYSE calendar, sync live holding prices, run regime + screener, and dispatch #정기-브리핑."""
    market_info = is_us_market_open_day(target_date=target_date)
    if not market_info["is_open"] and not force:
        return {
            "ok": True,
            "skipped": True,
            "market_info": market_info,
            "message": f"[스킵] {market_info['reason']}",
        }

    init_db(db_path)
    seed_sample_assets_if_needed(db_path)
    raw_assets = list_assets(db_path)

    # 보유 종목(미국주식·국내주식·ETF) 현재가 및 원/달러 환율 자동 갱신
    assets, fx_rate, price_updated_count, synced_ex_divs = _sync_holding_live_prices(
        raw_assets,
        target_date=target_date,
        db_path=db_path,
    )

    macro = fetch_macro_indicators()
    regime = determine_market_regime(macro, db_path=db_path)
    summary = calculate_portfolio_summary(
        assets,
        usd_krw_rate=fx_rate,
        regime=regime["code"],
        today=target_date,
    )
    active_version, _ = get_effective_screener_strategy(db_path=db_path)
    screener_results = run_buffett_screener(
        summary,
        regime,
        top_n=5,
        reference_date=target_date,
        db_path=db_path,
    )

    # 추천 종목 스냅샷을 recommendations 테이블에 자동 기록
    record_recommendations_from_screener(
        screener_results,
        regime,
        strategy_version=active_version,
        rec_date=target_date,
        db_path=db_path,
    )

    # 보유 종목 배당락일 D-7 이내 병합 (중복 티커 제거)
    ex_by_ticker = {h["ticker"]: h for h in synced_ex_divs}
    for h in screener_results.get("holding_ex_dividends", []):
        ex_by_ticker.setdefault(h["ticker"], h)
    merged_ex = sorted(ex_by_ticker.values(), key=lambda x: x["days"])
    screener_results["holding_ex_dividends"] = merged_ex

    saved_run = save_screener_run(
        regime,
        screener_results,
        strategy_version=active_version,
        db_path=db_path,
    )

    if dry_run:
        payload = build_daily_briefing_payload(
            market_date=market_info["market_date"],
            regime=regime,
            summary=summary,
            screener_results=screener_results,
        )
        return {
            "ok": True,
            "skipped": False,
            "dry_run": True,
            "market_info": market_info,
            "run_id": saved_run["id"],
            "price_updated_count": price_updated_count,
            "payload": payload,
            "message": (
                f"[드라이런 완료] {market_info['market_date']} 브리핑 생성 완료 "
                f"(보유 시세 {price_updated_count}건 갱신 · 후보 {len(screener_results['candidates'])}건)"
            ),
        }

    dispatch = send_daily_briefing(
        market_date=market_info["market_date"],
        regime=regime,
        summary=summary,
        screener_results=screener_results,
    )
    return {
        "ok": dispatch["ok"],
        "skipped": False,
        "dry_run": False,
        "market_info": market_info,
        "run_id": saved_run["id"],
        "price_updated_count": price_updated_count,
        "message": dispatch["message"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="미국 증시 개장일 AI 펀드매니저 정기 브리핑 발송 스크립트"
    )
    parser.add_argument(
        "--date",
        type=str,
        default="",
        help="기준 날짜 (YYYY-MM-DD, 미입력 시 미국 동부 기준 오늘)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="휴장일이어도 강제로 브리핑을 실행·발송합니다.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="디스코드로 발송하지 않고 스캔·브리핑 생성 결과만 확인합니다.",
    )
    args = parser.parse_args()

    parsed_date = date.fromisoformat(args.date) if args.date else None
    result = run_daily_briefing_job(
        target_date=parsed_date,
        force=args.force,
        dry_run=args.dry_run,
    )
    print(result["message"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
