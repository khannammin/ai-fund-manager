"""Phase 3: 2-Stage Hybrid Intraday Realtime Monitor (15m free rule check -> Gemini AI -> #긴급-타이밍)."""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.ai_analyst import analyze_urgent_event_with_ai  # noqa: E402
from core.database import (  # noqa: E402
    get_latest_screener_run,
    has_recent_urgent_alert,
    init_db,
    list_assets,
    log_urgent_alert,
    seed_sample_assets_if_needed,
)
from core.discord_notifier import send_urgent_monitor_report  # noqa: E402
from core.market_data import (  # noqa: E402
    fetch_intraday_quote,
    fetch_ticker_news,
    is_us_market_currently_open,
)
from core.portfolio import calculate_portfolio_summary  # noqa: E402

SPIKE_THRESHOLD_PCT = 4.0
SP500_DROP_THRESHOLD_PCT = -2.0
COOLDOWN_HOURS = 4.0

BREAKING_NEWS_KEYWORDS = (
    "earnings",
    "beats estimates",
    "misses estimates",
    "guidance",
    "acquisition",
    "merger",
    "lawsuit",
    "sec ",
    "investigation",
    "dividend cut",
    "stock split",
    "recall",
    "bankruptcy",
    "downgrade",
    "실적",
    "어닝",
    "인수",
    "소송",
    "배당",
)


def _is_breaking_news_recent(news_items: list[dict[str, str]], ref_date: date) -> dict[str, str] | None:
    recent_dates = {ref_date.isoformat(), (ref_date - timedelta(days=1)).isoformat()}
    for item in news_items:
        pub = str(item.get("published_at") or "").strip()[:10]
        if pub and pub not in recent_dates:
            continue
        haystack = f"{item.get('title', '')} {item.get('summary', '')}".lower()
        if any(kw in haystack for kw in BREAKING_NEWS_KEYWORDS):
            return item
    return None


def _is_ex_dividend_natural_drop(quote: dict[str, Any]) -> bool:
    """Detect whether an intraday drop is caused by today's ex-dividend adjustment."""
    if not quote.get("is_ex_dividend_today"):
        return False
    chg = quote.get("change_pct")
    if chg is None or chg >= 0:
        return False
    # 배당락일 당일의 하락은 배당락 자연 하락으로 판단해 오작동 급락 경보에서 제외
    return True


def run_realtime_monitor(
    *,
    force_check: bool = False,
    dry_run: bool = False,
    cooldown_hours: float = COOLDOWN_HOURS,
    reference_date: date | None = None,
    db_path: str | Path | None = None,
    market_open_checker: Callable[[], dict[str, Any]] | None = None,
    quote_fetcher: Callable[..., dict[str, Any]] | None = None,
    news_fetcher: Callable[..., list[dict[str, str]]] | None = None,
    ai_analyzer: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run 1 cycle of 2-stage hybrid intraday urgent timing detection."""
    check_open = market_open_checker or is_us_market_currently_open
    get_quote = quote_fetcher or fetch_intraday_quote
    get_news = news_fetcher or fetch_ticker_news
    analyze_ai = ai_analyzer or analyze_urgent_event_with_ai

    market_status = check_open()
    if not market_status.get("is_open_now") and not force_check:
        return {
            "ok": True,
            "skipped": True,
            "events": [],
            "filtered_ex_div": [],
            "message": f"[스킵] {market_status.get('reason', '미국 정규장 장외 시간')}",
        }

    ref_date = reference_date or date.fromisoformat(market_status["market_date"])
    init_db(db_path)
    seed_sample_assets_if_needed(db_path)

    assets = list_assets(db_path)
    summary = calculate_portfolio_summary(assets)
    latest_run = get_latest_screener_run(db_path)

    # 감시 리스트 구성: 보유 종목 + 최근 1차 통과 관심 우량주
    watch_map: dict[str, dict[str, Any]] = {}
    for a in assets:
        if a.get("asset_type") not in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            continue
        sym = str(a.get("ticker") or "").strip().upper()
        if not sym:
            continue
        watch_map[sym] = {
            "ticker": sym,
            "name": a["name"],
            "is_held": True,
            "target_buy_price": None,
        }

    if latest_run:
        for cand in (latest_run.get("results") or {}).get("candidates") or []:
            sym = str(cand.get("ticker") or "").strip().upper()
            if not sym:
                continue
            target_high = cand.get("buy_zone_high")
            if sym in watch_map:
                watch_map[sym]["target_buy_price"] = target_high
            else:
                watch_map[sym] = {
                    "ticker": sym,
                    "name": cand.get("name") or sym,
                    "is_held": False,
                    "target_buy_price": target_high,
                }

    triggered_events: list[dict[str, Any]] = []
    filtered_ex_div: list[dict[str, Any]] = []
    cooldown_skipped: list[str] = []

    # 1. S&P500 지수 -2% 이상 급락 체크
    sp_quote = get_quote("^GSPC", reference_date=ref_date)
    sp_chg = sp_quote.get("change_pct")
    if sp_chg is not None and sp_chg <= SP500_DROP_THRESHOLD_PCT:
        if has_recent_urgent_alert("^GSPC", cooldown_hours=cooldown_hours, db_path=db_path):
            cooldown_skipped.append("^GSPC")
        else:
            ev = {
                "ticker": "^GSPC",
                "name": "S&P500 지수",
                "condition_type": "SP500_DROP",
                "condition_label": "S&P500 지수 -2% 이상 급락 (현금 투입 기회)",
                "current_price": sp_quote.get("current_price"),
                "change_pct": sp_chg,
                "is_held": False,
            }
            ev["ai_analysis"] = analyze_ai(ev, [])
            triggered_events.append(ev)

    # 2. 보유 및 관심 종목 체크
    for sym, meta in watch_map.items():
        quote = get_quote(sym, reference_date=ref_date)
        if not quote.get("fetch_ok"):
            continue
        chg = quote.get("change_pct")
        price = quote.get("current_price")

        # 배당락일 자연 하락 오작동 방지
        if chg is not None and chg <= -SPIKE_THRESHOLD_PCT and _is_ex_dividend_natural_drop(quote):
            item = {
                "ticker": sym,
                "name": meta["name"],
                "change_pct": chg,
                "ex_dividend_date": quote.get("ex_dividend_date") or ref_date.isoformat(),
            }
            filtered_ex_div.append(item)
            log_urgent_alert(
                ticker=sym,
                condition_type="INTRADAY_SPIKE",
                change_pct=chg,
                ex_dividend_filtered=True,
                message=f"배당락일({item['ex_dividend_date']}) 자연 하락으로 긴급 급락 알림 제외",
                db_path=db_path,
            )
            continue

        # 동일 종목 4시간 쿨타임 체크
        if has_recent_urgent_alert(sym, cooldown_hours=cooldown_hours, db_path=db_path):
            cooldown_skipped.append(sym)
            continue

        event_obj: dict[str, Any] | None = None
        news_cache: list[dict[str, str]] | None = None

        # 조건 A: 일중 ±4% 이상 급등락
        if chg is not None and abs(chg) >= SPIKE_THRESHOLD_PCT:
            event_obj = {
                "ticker": sym,
                "name": meta["name"],
                "condition_type": "INTRADAY_SPIKE",
                "condition_label": "일중 ±4% 이상 급락" if chg < 0 else "일중 ±4% 이상 급등",
                "current_price": price,
                "change_pct": chg,
                "is_held": meta["is_held"],
            }
        # 조건 B: 저평가 매수 목표가 도달
        elif (
            meta.get("target_buy_price")
            and price is not None
            and price <= float(meta["target_buy_price"])
        ):
            event_obj = {
                "ticker": sym,
                "name": meta["name"],
                "condition_type": "TARGET_PRICE",
                "condition_label": f"저평가 매수 목표가(${float(meta['target_buy_price']):,.2f}) 도달",
                "current_price": price,
                "change_pct": chg,
                "is_held": meta["is_held"],
            }
        # 조건 C: 보유 종목 중요 속보/실적 뉴스 발생
        elif meta["is_held"]:
            news_cache = get_news(sym, 5)
            breaking = _is_breaking_news_recent(news_cache, ref_date)
            if breaking:
                event_obj = {
                    "ticker": sym,
                    "name": meta["name"],
                    "condition_type": "BREAKING_NEWS",
                    "condition_label": f"보유 종목 주요 속보: {breaking['title'][:55]}",
                    "current_price": price,
                    "change_pct": chg,
                    "is_held": True,
                }

        if event_obj is not None:
            news_items = news_cache if news_cache is not None else get_news(sym, 5)
            event_obj["ai_analysis"] = analyze_ai(event_obj, news_items)
            triggered_events.append(event_obj)

    # 자동 실행에서 긴급 이벤트가 0건이면 디스코드 무발송 (조용히 종료)
    if not triggered_events and not force_check:
        return {
            "ok": True,
            "skipped": False,
            "sent": False,
            "events": [],
            "filtered_ex_div": filtered_ex_div,
            "cooldown_skipped": cooldown_skipped,
            "checked_count": len(watch_map),
            "message": f"점검 완료 ({len(watch_map)}종): 긴급 조건 없음",
        }

    if dry_run:
        return {
            "ok": True,
            "skipped": False,
            "sent": False,
            "dry_run": True,
            "events": triggered_events,
            "filtered_ex_div": filtered_ex_div,
            "cooldown_skipped": cooldown_skipped,
            "checked_count": len(watch_map),
            "message": f"[드라이런] 감시 {len(watch_map)}종 중 긴급 {len(triggered_events)}건 감지",
        }

    dispatch = send_urgent_monitor_report(
        events=triggered_events,
        filtered_ex_div=filtered_ex_div,
        summary=summary,
        checked_count=len(watch_map),
        sp500_change_pct=sp_chg,
        is_manual=force_check,
    )

    if dispatch.get("ok"):
        for ev in triggered_events:
            ai = ev.get("ai_analysis") or {}
            log_urgent_alert(
                ticker=ev["ticker"],
                condition_type=ev["condition_type"],
                change_pct=ev.get("change_pct"),
                ex_dividend_filtered=False,
                message=ai.get("headline_cause") or ev.get("condition_label", ""),
                ai_source_label=ai.get("source_label", ""),
                db_path=db_path,
            )

    return {
        "ok": bool(dispatch.get("ok")),
        "skipped": False,
        "sent": bool(dispatch.get("ok")),
        "events": triggered_events,
        "filtered_ex_div": filtered_ex_div,
        "cooldown_skipped": cooldown_skipped,
        "checked_count": len(watch_map),
        "message": dispatch.get("message", ""),
    }


def start_daemon_scheduler(interval_minutes: int = 15) -> None:
    """Run realtime monitor every 15 minutes via APScheduler."""
    from apscheduler.schedulers.blocking import BlockingScheduler

    scheduler = BlockingScheduler()
    scheduler.add_job(
        run_realtime_monitor,
        "interval",
        minutes=interval_minutes,
        id="intraday_urgent_monitor",
        max_instances=1,
    )
    print(f"[실시간 감시 시작] {interval_minutes}분 간격으로 장중 긴급 타이밍을 감시합니다. (Ctrl+C로 종료)")
    try:
        run_realtime_monitor(force_check=False)
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        print("[실시간 감시 종료]")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="장중 2단계 하이브리드 긴급 타이밍 감시 스크립트"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="장외/휴장 시간에도 즉시 1회 수동 점검 후 #긴급-타이밍으로 발송합니다.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="디스코드 발송 없이 감지 결과만 출력합니다.",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="APScheduler로 15분 간격 상시 감시를 실행합니다.",
    )
    args = parser.parse_args()

    if args.daemon:
        start_daemon_scheduler(interval_minutes=15)
        return 0

    result = run_realtime_monitor(force_check=args.force, dry_run=args.dry_run)
    print(result["message"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
