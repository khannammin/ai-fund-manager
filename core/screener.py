"""3-Stage Buffett Stock Screener: Hard Rules + Dividend Trap Filter + Valuation + Stage 3 AI Check."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any, Callable

from core.ai_analyst import verify_value_trap_with_ai
from core.evolution import get_effective_screener_strategy
from core.market_data import fetch_screener_metrics, fetch_ticker_news
from core.portfolio import load_strategy_config

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UNIVERSE_PATH = PROJECT_ROOT / "config" / "universe.json"

FINANCIAL_KEYWORDS = ("financial", "bank", "insurance")

SECTOR_FAIR_PE: dict[str, float] = {
    "Technology": 26.0,
    "Communication Services": 22.0,
    "Healthcare": 21.0,
    "Consumer Defensive": 22.0,
    "Consumer Cyclical": 22.0,
    "Industrials": 20.0,
    "Financial Services": 15.0,
    "Energy": 13.0,
    "Utilities": 18.0,
    "Basic Materials": 18.0,
}

REGIME_CASH_DEPLOY_RATE: dict[str, float] = {
    "OVERHEATED": 0.10,
    "NEUTRAL": 0.18,
    "CORRECTION": 0.25,
    "FEAR": 0.35,
}


def load_universe() -> dict[str, Any]:
    """Load ETF & quality stock universe + hard-block rules from config/universe.json."""
    with UNIVERSE_PATH.open("r", encoding="utf-8") as fp:
        return json.load(fp)


def is_blocked_leverage_or_inverse(
    ticker: str,
    name: str = "",
    blocked_rules: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """SPEC 4-2 Hard Rule: Block leveraged (2x/3x) and inverse/short ETFs unconditionally."""
    rules = blocked_rules or load_universe().get("blocked_rules", {})
    blocked_tickers = {str(t).upper() for t in rules.get("blocked_tickers", [])}
    blocked_keywords = [str(k).lower() for k in rules.get("blocked_keywords", [])]

    sym = str(ticker or "").strip().upper()
    if sym in blocked_tickers:
        return True, f"원천 차단: 레버리지·인버스 금지 종목 ({sym})"

    haystack = f" {sym} {name} ".lower()
    for kw in blocked_keywords:
        if kw and kw in haystack:
            return True, f"원천 차단: 레버리지·인버스 키워드 감지 ('{kw.strip()}')"

    return False, ""


def evaluate_dividend_trap(metric: dict[str, Any]) -> dict[str, Any]:
    """Check dividend sustainability without penalizing zero-dividend quality stocks."""
    div_yield = float(metric.get("dividend_yield_pct") or 0.0)
    payout = metric.get("payout_ratio_pct")
    fcf_payout = metric.get("fcf_payout_ratio_pct")

    # 무배당 우량주(ROE·FCF 우수)는 절대 감점하지 않고 그대로 통과
    if div_yield <= 0.0 and (payout is None or payout <= 0.0):
        return {
            "status": "NO_DIVIDEND",
            "is_excluded": False,
            "is_caution": False,
            "note": "무배당 성장·재투자 기업 (배당 미지급 감점 없음)",
        }

    # 비정상 고배당 함정 제외: 배당성향 100% 초과 또는 FCF 대비 배당 지급액 120% 초과
    if (payout is not None and payout > 100.0) or (
        fcf_payout is not None and fcf_payout > 120.0
    ):
        reasons = []
        if payout is not None and payout > 100.0:
            reasons.append(f"배당성향 {payout:.0f}% (>100%)")
        if fcf_payout is not None and fcf_payout > 120.0:
            reasons.append(f"FCF 대비 배당 지급률 {fcf_payout:.0f}% (>120%)")
        return {
            "status": "EXCLUDED",
            "is_excluded": True,
            "is_caution": True,
            "note": f"배당 함정 제외: {', '.join(reasons)}",
        }

    # 배당 함정 주의: 배당성향 90% 초과 또는 FCF 대비 배당 지급액 90% 초과
    if (payout is not None and payout > 90.0) or (
        fcf_payout is not None and fcf_payout > 90.0
    ):
        reasons = []
        if payout is not None and payout > 90.0:
            reasons.append(f"배당성향 {payout:.0f}% (>90%)")
        if fcf_payout is not None and fcf_payout > 90.0:
            reasons.append(f"FCF 대비 배당 지급률 {fcf_payout:.0f}% (>90%)")
        return {
            "status": "CAUTION",
            "is_excluded": False,
            "is_caution": True,
            "note": f"배당 함정 주의: {', '.join(reasons)}",
        }

    return {
        "status": "SAFE",
        "is_excluded": False,
        "is_caution": False,
        "note": f"지속 가능한 배당 구조 (배당률 {div_yield:.2f}%)",
    }


def check_hard_rules(
    metric: dict[str, Any],
    strategy: dict[str, Any],
    blocked_rules: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Apply SPEC 4-2 Hard Rules + Dividend Trap Filter. Returns (passed, reason, div_trap_info)."""
    ticker = metric.get("ticker", "")
    name = metric.get("name", "")
    is_etf = bool(metric.get("is_etf", False))

    blocked, block_reason = is_blocked_leverage_or_inverse(ticker, name, blocked_rules)
    if blocked:
        return False, block_reason, {"status": "BLOCKED", "is_excluded": True, "is_caution": False, "note": block_reason}

    if not metric.get("fetch_ok") or not metric.get("current_price"):
        return False, "시세 데이터 미수신", {"status": "UNKNOWN", "is_excluded": False, "is_caution": False, "note": ""}

    if is_etf:
        return True, "", {"status": "ETF", "is_excluded": False, "is_caution": False, "note": "ETF 분산 상품"}

    screener_cfg = strategy.get("screener", {})
    min_cap = float(screener_cfg.get("min_market_cap_usd", 10_000_000_000))
    max_dte = float(screener_cfg.get("max_debt_to_equity", 200.0))

    mcap = metric.get("market_cap_usd")
    if mcap is not None and mcap < min_cap:
        return False, f"시가총액 100억 달러 미만 소형주 제외 (${mcap / 1e9:.1f}B)", {}

    net_income = metric.get("net_income")
    if net_income is not None and net_income <= 0:
        return False, "최근 연간 순이익 적자 기업 제외", {}

    fcf = metric.get("free_cashflow")
    if fcf is not None and fcf <= 0:
        return False, "잉여현금흐름(FCF) 적자 기업 제외", {}

    sector = str(metric.get("sector") or "").lower()
    is_financial = any(kw in sector for kw in FINANCIAL_KEYWORDS)
    dte = metric.get("debt_to_equity_pct")
    if dte is not None and not is_financial and dte > max_dte:
        return False, f"부채비율 과다 제외 (Debt/Equity {dte:.0f}% > {max_dte:.0f}%)", {}

    div_trap = evaluate_dividend_trap(metric)
    if div_trap["is_excluded"]:
        return False, div_trap["note"], div_trap

    return True, "", div_trap


def calculate_buffett_score(
    metric: dict[str, Any],
    weights: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Stage 1: Calculate 0..100 Buffett Quality Score using active strategy weights (no zero-dividend penalty)."""
    w = weights or {"roe": 30, "fcf": 20, "operating_margin": 20, "growth": 15, "debt": 15}
    w_roe = float(w.get("roe", 30))
    w_fcf = float(w.get("fcf", 20))
    w_op = float(w.get("operating_margin", 20))
    w_growth = float(w.get("growth", 15))
    w_debt = float(w.get("debt", 15))

    roe = metric.get("roe_pct")
    fcf = metric.get("free_cashflow")
    mcap = metric.get("market_cap_usd")
    op_margin = metric.get("operating_margin_pct")
    rev_growth = metric.get("revenue_growth_pct")
    earn_growth = metric.get("earnings_growth_pct")
    dte = metric.get("debt_to_equity_pct")
    sector = str(metric.get("sector") or "").lower()
    is_financial = any(kw in sector for kw in FINANCIAL_KEYWORDS)

    earned = 0.0
    possible = 0.0
    breakdown: dict[str, Any] = {}

    # 1. ROE
    if roe is not None:
        possible += w_roe
        if roe >= 25.0:
            ratio = 1.0
        elif roe >= 18.0:
            ratio = 0.87
        elif roe >= 15.0:
            ratio = 0.77
        elif roe >= 10.0:
            ratio = 0.53
        elif roe >= 5.0:
            ratio = 0.33
        else:
            ratio = 0.13
        pts = w_roe * ratio
        earned += pts
        breakdown["roe"] = round(pts, 1)

    # 2. 잉여현금흐름 FCF
    if fcf is not None:
        possible += w_fcf
        if fcf > 0:
            fcf_yield = (fcf / mcap * 100.0) if (mcap and mcap > 0) else 0.0
            if fcf_yield >= 4.0:
                ratio = 1.0
            elif fcf_yield >= 2.0:
                ratio = 0.90
            else:
                ratio = 0.80
        else:
            ratio = 0.0
        pts = w_fcf * ratio
        earned += pts
        breakdown["fcf"] = round(pts, 1)

    # 3. 영업이익률
    if op_margin is not None:
        possible += w_op
        if op_margin >= 25.0:
            ratio = 1.0
        elif op_margin >= 15.0:
            ratio = 0.85
        elif op_margin >= 10.0:
            ratio = 0.65
        elif op_margin >= 5.0:
            ratio = 0.40
        else:
            ratio = 0.20
        pts = w_op * ratio
        earned += pts
        breakdown["operating_margin"] = round(pts, 1)

    # 4. 매출·이익 성장률
    growth_vals = [g for g in (rev_growth, earn_growth) if g is not None]
    if growth_vals:
        possible += w_growth
        avg_g = sum(growth_vals) / len(growth_vals)
        if avg_g >= 12.0:
            ratio = 1.0
        elif avg_g >= 6.0:
            ratio = 0.80
        elif avg_g >= 0.0:
            ratio = 0.60
        else:
            ratio = 0.27
        pts = w_growth * ratio
        earned += pts
        breakdown["growth"] = round(pts, 1)

    # 5. 부채 안정성 (금융주 예외 우대)
    if is_financial:
        possible += w_debt
        pts = w_debt * 0.80
        earned += pts
        breakdown["debt"] = round(pts, 1)
    elif dte is not None:
        possible += w_debt
        if dte <= 50.0:
            ratio = 1.0
        elif dte <= 100.0:
            ratio = 0.80
        elif dte <= 150.0:
            ratio = 0.60
        elif dte <= 200.0:
            ratio = 0.40
        else:
            ratio = 0.0
        pts = w_debt * ratio
        earned += pts
        breakdown["debt"] = round(pts, 1)

    if possible <= 0:
        return 0, breakdown

    normalized = int(round((earned / possible) * 100.0))
    return max(0, min(100, normalized)), breakdown


def evaluate_valuation_and_timing(
    metric: dict[str, Any],
    strategy: dict[str, Any],
) -> dict[str, Any]:
    """Stage 2: Determine undervaluation/overvaluation discount & split-buy price zone."""
    price = float(metric.get("current_price") or 0.0)
    sector = str(metric.get("sector") or "")
    fair_pe = SECTOR_FAIR_PE.get(sector, 20.0)

    t_pe = metric.get("trailing_pe")
    f_pe = metric.get("forward_pe")
    effective_pe: float | None = None
    if f_pe and f_pe > 0 and t_pe and t_pe > 0:
        effective_pe = round(f_pe * 0.6 + t_pe * 0.4, 2)
    elif f_pe and f_pe > 0:
        effective_pe = round(f_pe, 2)
    elif t_pe and t_pe > 0:
        effective_pe = round(t_pe, 2)

    pe_discount_pct: float | None = None
    if effective_pe and effective_pe > 0:
        pe_discount_pct = round(((fair_pe - effective_pe) / fair_pe) * 100.0, 1)

    high_52w = metric.get("fifty_two_week_high")
    drawdown_52w_pct = (
        round(((price - high_52w) / high_52w) * 100.0, 1)
        if (price > 0 and high_52w and high_52w > 0)
        else 0.0
    )

    ma200 = metric.get("ma200")
    ma200_gap_pct = (
        round(((price - ma200) / ma200) * 100.0, 1)
        if (price > 0 and ma200 and ma200 > 0)
        else 0.0
    )

    # 종합 할인율 추정 (양수 = 저평가, 음수 = 고평가)
    if pe_discount_pct is not None:
        discount_pct = round(
            pe_discount_pct * 0.65 + (-drawdown_52w_pct) * 0.25 + (-ma200_gap_pct) * 0.10,
            1,
        )
    else:
        discount_pct = round((-drawdown_52w_pct) * 0.6 + (-ma200_gap_pct) * 0.4, 1)
    discount_pct = max(-50.0, min(50.0, discount_pct))

    min_discount = float(strategy.get("screener", {}).get("min_discount_rate", 0.10)) * 100.0
    buy_threshold = max(8.0, min_discount - 2.0)

    if discount_pct >= buy_threshold or (
        drawdown_52w_pct <= -12.0 and (effective_pe is None or effective_pe <= fair_pe * 1.15)
    ):
        val_code = "BUY_OPPORTUNITY"
        val_label = "저평가 매수 기회"
        val_tone = "primary"
        buy_low = round(price * 0.94, 2)
        buy_high = round(price * 1.02, 2)
    elif discount_pct <= -20.0 or ma200_gap_pct >= 25.0:
        val_code = "OVERVALUED"
        val_label = "고평가 (분할 익절 검토)"
        val_tone = "danger"
        target_mid = price * (1.0 + discount_pct / 100.0) if discount_pct > -45 else price * 0.8
        buy_low = round(target_mid * 0.92, 2)
        buy_high = round(target_mid, 2)
    else:
        val_code = "HOLD"
        val_label = "적정 (보유)"
        val_tone = "neutral"
        buy_low = round(price * 0.92, 2)
        buy_high = round(price * 0.98, 2)

    return {
        "effective_pe": effective_pe,
        "sector_fair_pe": fair_pe,
        "discount_pct": discount_pct,
        "drawdown_52w_pct": drawdown_52w_pct,
        "ma200_gap_pct": ma200_gap_pct,
        "valuation_code": val_code,
        "valuation_label": val_label,
        "valuation_tone": val_tone,
        "buy_zone_low": buy_low,
        "buy_zone_high": buy_high,
    }


def build_account_recommendation(
    metric: dict[str, Any],
    etf_meta: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Recommend tax-advantaged account placement (High-dividend ETF -> ISA, US Stock -> Toss)."""
    is_etf = bool(metric.get("is_etf", False))
    div_yield = float(metric.get("dividend_yield_pct") or 0.0)
    ticker = str(metric.get("ticker") or "").upper()

    if not is_etf:
        return {
            "account": "토스증권",
            "badge": "토스증권 추천",
            "tone": "blue",
            "reason": "미국 개별주는 ISA 편입이 불가하므로 토스증권에서 분할 매수·장기 보유하세요.",
        }

    category = (etf_meta or {}).get("category", "")
    is_high_div = bool((etf_meta or {}).get("is_high_dividend", False)) or div_yield >= 2.5

    if category == "DEFENSIVE":
        return {
            "account": "토스증권",
            "badge": "토스증권 (달러 방어)",
            "tone": "neutral",
            "reason": (etf_meta or {}).get("account_hint")
            or "하락장 달러 방어 슬롯으로 토스증권에서 운용하세요.",
        }

    if is_high_div:
        if ticker.endswith((".KS", ".KQ")):
            reason = "고배당 ETF는 ISA 계좌에 담으면 배당소득 비과세·9.9% 분리과세 절세 효과가 가장 큽니다."
        else:
            reason = (
                f"{ticker} 같은 고배당 ETF는 국내 상장 ISA 대응 ETF(예: TIGER 미국배당다우존스)로 "
                "ISA 계좌에 우선 배치하면 배당세(15%) 절세에 유리합니다."
            )
        return {
            "account": "ISA 계좌",
            "badge": "ISA 계좌 우선",
            "tone": "emerald",
            "reason": reason,
        }

    return {
        "account": "ISA 계좌",
        "badge": "ISA 계좌 우선",
        "tone": "emerald",
        "reason": (etf_meta or {}).get("account_hint")
        or "코어 지수 ETF는 ISA 계좌 절세 한도를 우선 활용하고 초과분은 토스증권에서 모으세요.",
    }


def build_ex_dividend_alert(metric: dict[str, Any]) -> dict[str, Any] | None:
    """Return an alert object if the upcoming ex-dividend date is within 0..7 days."""
    days = metric.get("days_to_ex_dividend")
    ex_date = str(metric.get("ex_dividend_date") or "").strip()
    if days is None or not ex_date:
        return None
    try:
        d = int(days)
    except (TypeError, ValueError):
        return None
    if 0 <= d <= 7:
        return {
            "is_imminent": True,
            "days": d,
            "ex_dividend_date": ex_date,
            "badge": f"배당락일 D-{d}" if d > 0 else "오늘 배당락일",
            "message": (
                f"예정 배당락일 {ex_date} (D-{d}) — 이번 배당을 받으려면 배당락일 전 영업일까지 매수가 필요합니다."
                if d > 0
                else f"오늘({ex_date})이 배당락일입니다. 금일 매수분은 다음 배당부터 적용됩니다."
            ),
        }
    return None


def calculate_recommended_buy_krw(
    portfolio_summary: dict[str, Any],
    regime_code: str,
    ticker: str,
) -> int:
    """Compute recommended buy amount strictly from CASH (never SAVINGS), respecting guardrails.

    Returns 0 when emergency safety reserve (CASH + SAVINGS) is below the 5% minimum.
    """
    if portfolio_summary.get("emergency_cash_shortfall"):
        return 0
    investable_cash = int(portfolio_summary.get("investable_cash_krw") or 0)
    total_nw = int(portfolio_summary.get("total_net_worth_krw") or 0)
    if investable_cash <= 0:
        return 0
    if total_nw > 0:
        reserve_ratio = float(
            portfolio_summary.get(
                "emergency_reserve_ratio",
                portfolio_summary.get("cash_ratio", 0.0)
                + portfolio_summary.get("savings_ratio", 0.0),
            )
        )
        if reserve_ratio < 5.0:
            return 0

    deploy_ratio = REGIME_CASH_DEPLOY_RATE.get(regime_code.upper(), 0.18)
    base_budget = round(investable_cash * deploy_ratio)

    # 단일 종목 15% 가드레일 여유분 계산
    if total_nw > 0:
        existing_krw = sum(
            int(a.get("valuation_krw") or 0)
            for a in portfolio_summary.get("assets", [])
            if str(a.get("ticker") or "").upper() == ticker.upper()
        )
        max_single_krw = round(total_nw * 0.15)
        room_krw = max(0, max_single_krw - existing_krw)
        recommended = min(base_budget, room_krw)
    else:
        recommended = base_budget

    # 1만원 단위 반올림 (최소 1만원 이상일 때)
    if recommended >= 10_000:
        return int(round(recommended / 10_000) * 10_000)
    return int(max(0, recommended))


def run_buffett_screener(
    portfolio_summary: dict[str, Any],
    regime: dict[str, Any],
    *,
    top_n: int = 5,
    max_workers: int = 8,
    reference_date: date | None = None,
    metrics_fetcher: Callable[..., dict[str, Any]] | None = None,
    news_fetcher: Callable[..., list[dict[str, str]]] | None = None,
    ai_verifier: Callable[..., dict[str, Any]] | None = None,
    stock_tickers_override: list[str] | None = None,
    db_path: str | Path | None = None,
    strategy_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute full 3-stage Buffett Screener using the ACTIVE strategy version from SQLite."""
    universe = load_universe()
    if strategy_override is not None:
        strategy = strategy_override
        active_version = str(strategy.get("version") or "v1.0")
    else:
        try:
            active_version, strategy = get_effective_screener_strategy(db_path=db_path)
        except Exception:
            strategy = load_strategy_config()
            active_version = str(strategy.get("version") or "v1.0")

    blocked_rules = universe.get("blocked_rules", {})
    screener_cfg = strategy.get("screener", {})
    min_score = int(screener_cfg.get("min_buffett_score", 70))
    active_weights = screener_cfg.get("weights")

    fetcher = metrics_fetcher or fetch_screener_metrics
    get_news = news_fetcher or fetch_ticker_news
    run_ai = ai_verifier or verify_value_trap_with_ai

    stock_tickers = (
        stock_tickers_override
        if stock_tickers_override is not None
        else list(universe.get("quality_stocks", []))
    )
    etf_defs = list(universe.get("core_etfs", [])) + list(universe.get("defensive_etfs", []))
    etf_meta_map = {str(e["ticker"]).upper(): e for e in etf_defs}

    # 병렬 데이터 수집
    stock_metrics: dict[str, dict[str, Any]] = {}
    etf_metrics: dict[str, dict[str, Any]] = {}

    tasks: list[tuple[str, bool]] = [(t, False) for t in stock_tickers] + [
        (e["ticker"], True) for e in etf_defs
    ]

    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        future_map = {
            pool.submit(fetcher, ticker, is_etf, reference_date): (ticker.upper(), is_etf)
            for ticker, is_etf in tasks
        }
        for future in as_completed(future_map):
            sym, is_etf = future_map[future]
            try:
                res = future.result()
            except Exception:
                continue
            if is_etf:
                etf_metrics[sym] = res
            else:
                stock_metrics[sym] = res

    # 1~2단계: 개별주 필터링 & 스코어링
    stage2_passed: list[dict[str, Any]] = []
    excluded_items: list[dict[str, Any]] = []
    all_evaluated_stocks: dict[str, dict[str, Any]] = {}

    for sym in stock_tickers:
        key = sym.upper()
        metric = stock_metrics.get(key)
        if not metric:
            continue

        passed_hard, hard_reason, div_trap = check_hard_rules(metric, strategy, blocked_rules)
        if not passed_hard:
            if hard_reason != "시세 데이터 미수신":
                excluded_items.append(
                    {
                        "ticker": key,
                        "name": metric.get("name") or key,
                        "stage": "원천 차단 / 배당 함정",
                        "reason": hard_reason,
                    }
                )
            continue

        buffett_score, score_breakdown = calculate_buffett_score(metric, weights=active_weights)
        val = evaluate_valuation_and_timing(metric, strategy)
        acct_rec = build_account_recommendation(metric)
        ex_div_alert = build_ex_dividend_alert(metric)
        rec_buy_krw = calculate_recommended_buy_krw(
            portfolio_summary, regime.get("code", "NEUTRAL"), key
        )

        record = {
            **metric,
            "buffett_score": buffett_score,
            "score_breakdown": score_breakdown,
            "dividend_trap_status": div_trap.get("status", "SAFE"),
            "dividend_trap_caution": bool(div_trap.get("is_caution", False)),
            "dividend_trap_note": div_trap.get("note", ""),
            **val,
            "account_recommendation": acct_rec,
            "ex_dividend_alert": ex_div_alert,
            "recommended_buy_krw": rec_buy_krw,
        }
        all_evaluated_stocks[key] = record

        if buffett_score >= min_score and val["valuation_code"] != "OVERVALUED":
            stage2_passed.append(record)

    # 저평가 기회 우선 + 버핏 점수 + 할인율 순 정렬
    def _rank_key(item: dict[str, Any]) -> tuple[int, float, int]:
        priority = 2 if item["valuation_code"] == "BUY_OPPORTUNITY" else 1
        caution_penalty = -5.0 if item.get("dividend_trap_caution") else 0.0
        return (priority, item["discount_pct"] + caution_penalty, item["buffett_score"])

    stage2_passed.sort(key=_rank_key, reverse=True)

    # 3단계: 상위 3~5개 후보 뉴스 수집 + Gemini 가치함정 검증 & 초보자 3줄 요약
    top_candidates = stage2_passed[: max(1, top_n)]
    verified_candidates: list[dict[str, Any]] = []
    value_traps: list[dict[str, Any]] = []
    market_context = {
        "cnn_fear_greed": regime.get("cnn_fear_greed"),
        "fx_thermometer": regime.get("fx_thermometer"),
    }

    for cand in top_candidates:
        news_items = get_news(cand["ticker"], 5)
        if ai_verifier is None:
            ai_check = verify_value_trap_with_ai(cand, news_items, market_context=market_context)
        else:
            ai_check = run_ai(cand, news_items)
        enriched = {
            **cand,
            "recent_news": news_items,
            "ai_check": ai_check,
        }
        if ai_check.get("is_value_trap"):
            value_traps.append(
                {
                    "ticker": cand["ticker"],
                    "name": cand["name"],
                    "stage": "3단계 AI 가치함정 검증",
                    "reason": ai_check.get("caution") or "본업 경쟁력 훼손 우려로 제외",
                }
            )
        else:
            verified_candidates.append(enriched)

    # ETF 10종 요약 (국면에 맞춰 추천 ETF 선별 + 계좌별 절세 배치 + 배당락일 D-7 안내)
    regime_code = regime.get("code", "NEUTRAL")
    etf_cards: list[dict[str, Any]] = []
    for edef in etf_defs:
        sym = str(edef["ticker"]).upper()
        metric = etf_metrics.get(sym)
        if not metric or not metric.get("fetch_ok"):
            continue
        blocked, _ = is_blocked_leverage_or_inverse(sym, metric.get("name", ""), blocked_rules)
        if blocked:
            continue
        val = evaluate_valuation_and_timing(metric, strategy)
        acct_rec = build_account_recommendation(metric, etf_meta_map.get(sym))
        ex_div_alert = build_ex_dividend_alert(metric)
        etf_cards.append(
            {
                "ticker": sym,
                "name": edef.get("name") or metric.get("name") or sym,
                "category": edef.get("category", "CORE"),
                "currency": metric.get("currency", "USD"),
                "current_price": metric.get("current_price"),
                "dividend_yield_pct": metric.get("dividend_yield_pct", 0.0),
                "drawdown_52w_pct": val["drawdown_52w_pct"],
                "ma200_gap_pct": val["ma200_gap_pct"],
                "account_recommendation": acct_rec,
                "ex_dividend_alert": ex_div_alert,
                "is_defensive": edef.get("category") == "DEFENSIVE",
            }
        )

    # 과열 국면이면 방어 ETF 우선, 그 외에는 코어·고배당 ETF 우선 노출
    if regime_code == "OVERHEATED":
        etf_cards.sort(key=lambda e: (0 if e["is_defensive"] else 1, -e["dividend_yield_pct"]))
    else:
        etf_cards.sort(key=lambda e: (1 if e["is_defensive"] else 0, -e["dividend_yield_pct"]))

    # 보유 종목 주의/익절 신호 및 배당락일 D-7 이내 점검
    holding_signals: list[dict[str, Any]] = []
    holding_ex_dividends: list[dict[str, Any]] = []
    for held in portfolio_summary.get("assets", []):
        if held.get("asset_type") not in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            continue
        sym = str(held.get("ticker") or "").upper()
        ev = all_evaluated_stocks.get(sym)
        raw_metric = stock_metrics.get(sym) or etf_metrics.get(sym)
        if raw_metric:
            ex_alert = build_ex_dividend_alert(raw_metric)
            if ex_alert:
                holding_ex_dividends.append(
                    {
                        "asset_id": held.get("id"),
                        "name": held["name"],
                        "ticker": sym,
                        "account_name": held.get("account_name", ""),
                        "ex_dividend_date": ex_alert["ex_dividend_date"],
                        "days": ex_alert["days"],
                        "badge": ex_alert["badge"],
                        "one_line": f"{held['name']}({sym}) {ex_alert['badge']} ({ex_alert['ex_dividend_date']})",
                    }
                )
        if held.get("asset_type") not in ("US_STOCK", "KR_STOCK"):
            continue
        if held.get("status_badge") == "고평가 주의":
            holding_signals.append(
                {
                    "ticker": sym,
                    "name": held["name"],
                    "signal": "비중 초과 / 분할 익절 검토",
                    "detail": f"포트폴리오 비중 {held['weight_pct']:.1f}% (수익률 {held.get('return_pct') or 0:+.1f}%)",
                }
            )
        elif ev and ev["valuation_code"] == "OVERVALUED":
            holding_signals.append(
                {
                    "ticker": sym,
                    "name": held["name"],
                    "signal": "고평가 (분할 익절 검토)",
                    "detail": f"적정가 대비 {abs(ev['discount_pct']):.1f}% 고평가 구간 (200일선 이격 {ev['ma200_gap_pct']:+.1f}%)",
                }
            )
    holding_ex_dividends.sort(key=lambda x: x["days"])

    any_ai = any(c.get("ai_check", {}).get("is_ai_generated") for c in verified_candidates)
    source_label = (
        verified_candidates[0]["ai_check"]["source_label"]
        if verified_candidates and any_ai
        else "규칙 기반 분석 (폴백)"
    )

    return {
        "strategy_version": active_version,
        "strategy_params": screener_cfg,
        "scanned_stock_count": len(stock_tickers),
        "scanned_etf_count": len(etf_defs),
        "stage2_passed_count": len(stage2_passed),
        "candidates": verified_candidates,
        "etf_picks": etf_cards[:6],
        "holding_signals": holding_signals,
        "holding_ex_dividends": holding_ex_dividends,
        "excluded": (value_traps + excluded_items)[:12],
        "is_ai_generated": any_ai,
        "source_label": source_label,
    }
