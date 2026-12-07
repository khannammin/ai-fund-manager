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
    fetch_holding_ex_dividends,
    fetch_macro_indicators,
    fetch_usd_krw_rate,
    is_us_market_open_day,
)
from core.portfolio import calculate_portfolio_summary  # noqa: E402
from core.regime import determine_market_regime  # noqa: E402
from core.screener import run_buffett_screener  # noqa: E402


def run_daily_briefing_job(
    *,
    target_date: date | None = None,
    force: bool = False,
    dry_run: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Check NYSE calendar, run regime + 3-stage screener, and dispatch #정기-브리핑."""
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
    assets = list_assets(db_path)

    fx_rate, _ = fetch_usd_krw_rate()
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

    # 유니버스 외 보유 종목까지 배당락일 D-7 이내 보강 체크
    existing_ex_tickers = {
        h["ticker"] for h in screener_results.get("holding_ex_dividends", [])
    }
    remaining_assets = [
        a
        for a in assets
        if a.get("asset_type") in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF")
        and str(a.get("ticker") or "").upper() not in existing_ex_tickers
    ]
    if remaining_assets:
        extra_ex = fetch_holding_ex_dividends(remaining_assets, reference_date=target_date)
        merged_ex = list(screener_results.get("holding_ex_dividends", [])) + extra_ex
        merged_ex.sort(key=lambda x: x["days"])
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
            "payload": payload,
            "message": f"[드라이런 완료] {market_info['market_date']} 브리핑 생성 완료 (후보 {len(screener_results['candidates'])}건)",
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
