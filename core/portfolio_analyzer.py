"""Portfolio deep analysis: monthly dividend calendar, guardrails, Buffett quick check & health score."""

from __future__ import annotations

from datetime import date
from typing import Any

from core.portfolio import calculate_portfolio_summary

US_DIVIDEND_TAX_RATE = 0.15
KR_DIVIDEND_TAX_RATE = 0.154
ISA_TAX_FREE_RATE = 0.0

FINANCIAL_SECTOR_KEYWORDS = ("financial", "bank", "insurance")


def _format_fcf(fcf: float | None) -> str:
    if fcf is None:
        return "-"
    abs_val = abs(fcf)
    sign = "-" if fcf < 0 else ""
    if abs_val >= 1_000_000_000:
        return f"{sign}${abs_val / 1_000_000_000:.1f}B"
    if abs_val >= 1_000_000:
        return f"{sign}${abs_val / 1_000_000:.1f}M"
    return f"{sign}${abs_val:,.0f}"


def calculate_dividend_calendar(
    evaluated_assets: list[dict[str, Any]],
    market_tickers: dict[str, dict[str, Any]],
    usd_krw_rate: float,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute 1~12 monthly expected dividends (pre-tax & after-tax KRW) from trailing 1Y payouts."""
    ref_today = today or date.today()
    current_month = ref_today.month

    schedule: list[dict[str, Any]] = [
        {
            "month": m,
            "label": f"{m}월",
            "pre_tax_krw": 0,
            "after_tax_krw": 0,
            "items": [],
        }
        for m in range(1, 13)
    ]

    us_pre_tax_total = 0
    us_after_tax_total = 0
    isa_pre_tax_total = 0
    isa_after_tax_total = 0

    for asset in evaluated_assets:
        asset_type = asset.get("asset_type", "")
        if asset_type not in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            continue
        ticker = str(asset.get("ticker") or "").strip().upper()
        qty = float(asset.get("quantity") or 0.0)
        if not ticker or qty <= 0:
            continue

        snap = market_tickers.get(ticker, {})
        div_by_month: dict[int, float] = snap.get("dividends_by_month") or {}
        if not div_by_month:
            continue

        currency = asset.get("currency", "KRW")
        fx = usd_krw_rate if currency == "USD" else 1.0

        if asset_type in ("US_STOCK", "US_ETF"):
            tax_rate = US_DIVIDEND_TAX_RATE
            tax_note = "미국 배당세 15% 차감"
        elif asset_type == "KR_STOCK":
            if "ISA" in str(asset.get("account_name") or "").upper():
                tax_rate = ISA_TAX_FREE_RATE
                tax_note = "ISA 계좌 국내주식 (비과세 한도 내)"
            else:
                tax_rate = KR_DIVIDEND_TAX_RATE
                tax_note = "국내 배당소득세 15.4% 차감"
        else:
            tax_rate = ISA_TAX_FREE_RATE
            tax_note = "ISA 절세 계좌 (비과세 한도 내)"

        for raw_month, div_per_share in div_by_month.items():
            try:
                month_idx = int(raw_month)
                dps = float(div_per_share)
            except (TypeError, ValueError):
                continue
            if not (1 <= month_idx <= 12) or dps <= 0:
                continue

            pre_tax_krw = round(dps * qty * fx)
            after_tax_krw = round(pre_tax_krw * (1.0 - tax_rate))
            if pre_tax_krw <= 0:
                continue

            month_entry = schedule[month_idx - 1]
            month_entry["pre_tax_krw"] += pre_tax_krw
            month_entry["after_tax_krw"] += after_tax_krw
            month_entry["items"].append(
                {
                    "name": asset["name"],
                    "ticker": ticker,
                    "asset_type": asset_type,
                    "account_name": asset.get("account_name", ""),
                    "pre_tax_krw": pre_tax_krw,
                    "after_tax_krw": after_tax_krw,
                    "tax_note": tax_note,
                }
            )

            if asset_type in ("US_STOCK", "US_ETF"):
                us_pre_tax_total += pre_tax_krw
                us_after_tax_total += after_tax_krw
            else:
                isa_pre_tax_total += pre_tax_krw
                isa_after_tax_total += after_tax_krw

    for entry in schedule:
        entry["items"].sort(key=lambda x: x["after_tax_krw"], reverse=True)

    annual_pre_tax_krw = sum(m["pre_tax_krw"] for m in schedule)
    annual_after_tax_krw = sum(m["after_tax_krw"] for m in schedule)
    monthly_avg_pre_tax_krw = round(annual_pre_tax_krw / 12)
    monthly_avg_after_tax_krw = round(annual_after_tax_krw / 12)

    cur_entry = schedule[current_month - 1]
    current_month_pre_tax_krw = cur_entry["pre_tax_krw"]
    current_month_after_tax_krw = cur_entry["after_tax_krw"]

    paying_months = [m for m in schedule if m["after_tax_krw"] > 0]
    sorted_months = sorted(schedule, key=lambda m: m["after_tax_krw"], reverse=True)
    top3_sum = sum(m["after_tax_krw"] for m in sorted_months[:3])
    concentration_pct = (
        round((top3_sum / annual_after_tax_krw) * 100.0, 1)
        if annual_after_tax_krw > 0
        else 0.0
    )

    if annual_after_tax_krw == 0:
        concentration_note = "최근 1년 기준 배당 지급 내역이 확인된 종목이 없습니다."
    elif len(paying_months) <= 4 or concentration_pct >= 65.0:
        top_labels = ", ".join(m["label"] for m in sorted_months[:3] if m["after_tax_krw"] > 0)
        concentration_note = (
            f"배당이 특정 월({top_labels})에 {concentration_pct:.0f}% 집중되어 있습니다. "
            "월배당 또는 다른 분기 배당 ETF를 섞으면 현금흐름이 고르게 분산됩니다."
        )
    else:
        concentration_note = f"연중 {len(paying_months)}개월에 걸쳐 비교적 고르게 배당이 유입됩니다."

    return {
        "current_month": current_month,
        "annual_pre_tax_krw": annual_pre_tax_krw,
        "annual_after_tax_krw": annual_after_tax_krw,
        "monthly_avg_pre_tax_krw": monthly_avg_pre_tax_krw,
        "monthly_avg_after_tax_krw": monthly_avg_after_tax_krw,
        "current_month_pre_tax_krw": current_month_pre_tax_krw,
        "current_month_after_tax_krw": current_month_after_tax_krw,
        "paying_months_count": len(paying_months),
        "top3_concentration_pct": concentration_pct,
        "concentration_note": concentration_note,
        "tax_summary": {
            "us_pre_tax_krw": us_pre_tax_total,
            "us_after_tax_krw": us_after_tax_total,
            "us_tax_note": "미국 주식·ETF는 미국 배당소득세 15% 차감(×0.85) 기준",
            "isa_pre_tax_krw": isa_pre_tax_total,
            "isa_after_tax_krw": isa_after_tax_total,
            "isa_tax_note": "ISA ETF는 비과세 한도 내 절세 기준 (초과분 9.9% 분리과세)",
        },
        "monthly_schedule": schedule,
    }


def evaluate_guardrails(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Evaluate 3 core SPEC guardrails as traffic lights (good / warning / danger)."""
    evaluated_assets = summary.get("assets", [])
    us_stocks = [a for a in evaluated_assets if a["asset_type"] in ("US_STOCK", "KR_STOCK")]

    # 1. 단일 종목 15% 상한
    if us_stocks:
        top_stock = max(us_stocks, key=lambda a: a["weight_pct"])
        top_stock_pct = float(top_stock["weight_pct"])
        if top_stock_pct > 15.0:
            stock_status, stock_label = "danger", "위험"
            stock_detail = f"{top_stock['name']}({top_stock['ticker']})이 {top_stock_pct:.1f}%로 상한(15%)을 초과했습니다."
        elif top_stock_pct >= 12.0:
            stock_status, stock_label = "warning", "주의"
            stock_detail = f"{top_stock['name']}({top_stock['ticker']})이 {top_stock_pct:.1f}%로 상한(15%)에 근접했습니다."
        else:
            stock_status, stock_label = "good", "양호"
            stock_detail = f"최대 개별주 {top_stock['name']} {top_stock_pct:.1f}% (상한 15% 이내)"
    else:
        top_stock_pct = 0.0
        stock_status, stock_label = "good", "양호"
        stock_detail = "개별주 집중 리스크 없음 (ETF·안전자산 중심)"

    # 2. 단일 섹터 30% 상한 (개별주 섹터 기준, 광역 지수 ETF는 분산 자산으로 별도 표시)
    non_etf_sectors = [
        s for s in summary.get("sector_breakdown", []) if not s.get("is_etf_bucket")
    ]
    if non_etf_sectors:
        top_sector = non_etf_sectors[0]
        top_sector_pct = float(top_sector["pct"])
        if top_sector_pct > 30.0:
            sec_status, sec_label = "danger", "위험"
            sec_detail = f"{top_sector['sector']} 섹터가 {top_sector_pct:.1f}%로 상한(30%)을 초과했습니다."
        elif top_sector_pct >= 25.0:
            sec_status, sec_label = "warning", "주의"
            sec_detail = f"{top_sector['sector']} 섹터가 {top_sector_pct:.1f}%로 상한(30%)에 근접했습니다."
        else:
            sec_status, sec_label = "good", "양호"
            sec_detail = f"최대 개별주 섹터 {top_sector['sector']} {top_sector_pct:.1f}% (상한 30% 이내)"
    else:
        top_sector_pct = 0.0
        sec_status, sec_label = "good", "양호"
        sec_detail = "단일 섹터 쏠림 없음 (지수 ETF 및 안전자산 구성)"

    # 3. 비상 현금 5% 하한 (안전자산: 예수금 + 적금 기준 — 불필요한 경고 방지)
    cash_ratio = float(summary.get("cash_ratio", 0.0))
    reserve_ratio = float(
        summary.get(
            "emergency_reserve_ratio",
            cash_ratio + float(summary.get("savings_ratio", 0.0)),
        )
    )
    total_nw = summary.get("total_net_worth_krw", 0)
    if total_nw == 0:
        cash_status, cash_label = "warning", "주의"
        cash_detail = "등록된 자산이 없습니다."
    elif reserve_ratio < 5.0:
        cash_status, cash_label = "danger", "위험"
        cash_detail = (
            f"안전자산(예수금+적금)이 {reserve_ratio:.1f}%로 최소 기준(5%) 미만입니다. "
            "신규 매수(0원)보다 현금 확보를 우선하세요."
        )
    elif reserve_ratio < 8.0:
        cash_status, cash_label = "warning", "주의"
        cash_detail = (
            f"안전자산(예수금+적금) {reserve_ratio:.1f}% (예수금 {cash_ratio:.1f}%). "
            "8% 이상이면 더 여유롭습니다."
        )
    else:
        cash_status, cash_label = "good", "양호"
        cash_detail = (
            f"안전자산(예수금+적금) {reserve_ratio:.1f}% 충족 "
            f"(즉시 매수 가능 예수금 {cash_ratio:.1f}%)"
        )

    return [
        {
            "key": "single_stock",
            "title": "단일 종목 비중 (상한 15%)",
            "value_text": f"{top_stock_pct:.1f}%",
            "status": stock_status,
            "label": stock_label,
            "detail": stock_detail,
        },
        {
            "key": "single_sector",
            "title": "단일 섹터 비중 (상한 30%)",
            "value_text": f"{top_sector_pct:.1f}%",
            "status": sec_status,
            "label": sec_label,
            "detail": sec_detail,
        },
        {
            "key": "emergency_cash",
            "title": "비상 안전자산 (예수금+적금 5%)",
            "value_text": f"{reserve_ratio:.1f}%",
            "status": cash_status,
            "label": cash_label,
            "detail": cash_detail,
        },
    ]


def evaluate_stock_buffett_checks(
    evaluated_assets: list[dict[str, Any]],
    market_tickers: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Run simplified Buffett quality check (ROE, Debt/Equity, FCF, PER) on held US stocks."""
    results: list[dict[str, Any]] = []

    for asset in evaluated_assets:
        if asset.get("asset_type") not in ("US_STOCK", "KR_STOCK"):
            continue
        ticker = str(asset.get("ticker") or "").strip().upper()
        snap = market_tickers.get(ticker, {})
        fund = snap.get("fundamentals") or {}

        roe = fund.get("roe_pct")
        dte = fund.get("debt_to_equity_pct")
        fcf = fund.get("free_cashflow")
        pe = fund.get("pe_ratio")
        sector = str(fund.get("sector") or asset.get("sector") or "").strip()
        is_financial = any(k in sector.lower() for k in FINANCIAL_SECTOR_KEYWORDS)

        checks_passed = 0
        checks_total = 0
        red_flags: list[str] = []
        notes: list[str] = []

        if roe is not None:
            checks_total += 1
            if roe >= 15.0:
                checks_passed += 1
            elif roe < 8.0:
                notes.append(f"ROE {roe:.1f}% 낮음")

        if fcf is not None:
            checks_total += 1
            if fcf > 0:
                checks_passed += 1
            else:
                red_flags.append("잉여현금흐름(FCF) 적자")

        if dte is not None and not is_financial:
            checks_total += 1
            if dte <= 200.0:
                checks_passed += 1
            else:
                red_flags.append(f"부채비율 {dte:.0f}% 과다")

        if pe is not None:
            checks_total += 1
            if 0 < pe <= 35.0:
                checks_passed += 1
            elif pe > 35.0:
                notes.append(f"PER {pe:.1f}배 고평가 부담")
            elif pe <= 0:
                red_flags.append("PER 음수(적자)")

        if red_flags:
            health_status, health_label = "danger", "점검필요"
            summary_note = ", ".join(red_flags)
        elif checks_total == 0:
            health_status, health_label = "warning", "보통"
            summary_note = "일부 재무 지표가 제공되지 않아 기본 평가로 표시됩니다."
        else:
            ratio = checks_passed / checks_total
            if ratio >= 0.75:
                health_status, health_label = "good", "우량"
                summary_note = "버핏 핵심 재무 기준을 안정적으로 충족합니다."
            elif ratio >= 0.5:
                health_status, health_label = "warning", "보통"
                summary_note = ", ".join(notes) if notes else "핵심 지표 일부를 주기적으로 점검해 주세요."
            else:
                health_status, health_label = "danger", "점검필요"
                summary_note = ", ".join(notes) if notes else "수익성·밸류에이션 점검이 필요합니다."

        results.append(
            {
                "id": asset["id"],
                "name": asset["name"],
                "ticker": ticker,
                "sector": sector or "미분류",
                "weight_pct": asset["weight_pct"],
                "roe_pct": roe,
                "debt_to_equity_pct": dte,
                "free_cashflow": fcf,
                "pe_ratio": pe,
                "roe_display": f"{roe:.1f}%" if roe is not None else "-",
                "debt_display": f"{dte:.0f}%" if dte is not None else "-",
                "fcf_display": _format_fcf(fcf),
                "pe_display": f"{pe:.1f}배" if pe is not None else "-",
                "status": health_status,
                "label": health_label,
                "note": summary_note,
            }
        )

    return results


def calculate_health_score(
    summary: dict[str, Any],
    guardrails: list[dict[str, Any]],
    stock_checks: list[dict[str, Any]],
    dividends: dict[str, Any],
) -> tuple[int, str, str]:
    """Compute a transparent 0..100 portfolio health score and grade."""
    if summary.get("total_net_worth_krw", 0) <= 0:
        return 0, "자산 미등록", "warning"

    # 1. 가드레일 준수 (최대 40점)
    guardrail_pts_map = {"good": 13.34, "warning": 8.0, "danger": 2.0}
    guardrail_score = min(
        40.0, sum(guardrail_pts_map.get(g["status"], 8.0) for g in guardrails)
    )

    # 2. 목표 비중 균형 (최대 25점)
    total_abs_gap = sum(abs(float(a.get("gap_pct", 0.0))) for a in summary.get("allocations", []))
    allocation_score = max(5.0, min(25.0, 25.0 - total_abs_gap * 0.22))

    # 3. 개별주 버핏 품질 (최대 20점)
    if stock_checks:
        stock_pts_map = {"good": 20.0, "warning": 14.0, "danger": 6.0}
        stock_score = sum(stock_pts_map.get(s["status"], 12.0) for s in stock_checks) / len(
            stock_checks
        )
    else:
        stock_score = 18.0  # 코어 ETF 중심 포트폴리오

    # 4. 현금흐름 · 다변화 (최대 15점)
    diversification_score = 0.0
    currencies = summary.get("currency_breakdown", [])
    has_krw = any(c["currency"] == "KRW" and c["amount_krw"] > 0 for c in currencies)
    has_usd = any(c["currency"] == "USD" and c["amount_krw"] > 0 for c in currencies)
    if has_krw and has_usd:
        diversification_score += 5.0
    elif has_krw or has_usd:
        diversification_score += 2.5

    if float(summary.get("safe_asset_ratio", 0.0)) >= 10.0:
        diversification_score += 5.0
    elif float(summary.get("safe_asset_ratio", 0.0)) >= 5.0:
        diversification_score += 3.0

    if dividends.get("annual_after_tax_krw", 0) > 0:
        diversification_score += 5.0 if dividends.get("paying_months_count", 0) >= 6 else 3.5
    elif summary.get("savings_total_krw", 0) > 0:
        diversification_score += 2.5

    total_score = int(round(max(0.0, min(100.0, guardrail_score + allocation_score + stock_score + diversification_score))))

    if total_score >= 80:
        return total_score, "건강", "good"
    if total_score >= 60:
        return total_score, "보통", "warning"
    return total_score, "점검 필요", "danger"


def run_portfolio_analysis(
    assets: list[dict[str, Any]],
    market_data: dict[str, Any],
    today: date | None = None,
    market_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Combine live market data with portfolio holdings to produce full Phase 1.5 diagnosis."""
    fx_rate = float(market_data.get("usd_krw_rate") or 1400.0)
    fx_is_live = bool(market_data.get("fx_is_live", False))
    tickers_map: dict[str, dict[str, Any]] = market_data.get("tickers") or {}

    merged_assets: list[dict[str, Any]] = []
    db_updates: list[dict[str, Any]] = []
    live_price_count = 0

    for asset in assets:
        copied = dict(asset)
        ticker = str(copied.get("ticker") or "").strip().upper()
        snap = tickers_map.get(ticker)
        if snap and copied.get("asset_type") in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            live_price = snap.get("current_price")
            live_sector = snap.get("sector")
            update_entry: dict[str, Any] = {"id": copied["id"]}
            if live_price is not None and live_price > 0:
                copied["current_price"] = live_price
                update_entry["current_price"] = live_price
                live_price_count += 1
            if live_sector and not copied.get("sector"):
                copied["sector"] = live_sector
                update_entry["sector"] = live_sector
            elif live_sector and copied.get("asset_type") in ("US_STOCK", "KR_STOCK"):
                copied["sector"] = live_sector
                update_entry["sector"] = live_sector
            if len(update_entry) > 1:
                db_updates.append(update_entry)
        merged_assets.append(copied)

    summary = calculate_portfolio_summary(
        merged_assets, usd_krw_rate=fx_rate, today=today
    )
    dividends = calculate_dividend_calendar(
        summary["assets"], tickers_map, usd_krw_rate=fx_rate, today=today
    )
    guardrails = evaluate_guardrails(summary)
    stock_checks = evaluate_stock_buffett_checks(summary["assets"], tickers_map)
    health_score, health_grade, health_tone = calculate_health_score(
        summary, guardrails, stock_checks, dividends
    )

    # Phase 2.5: 보유 종목 배당락일 D-7 이내 감지
    holding_ex_dividends: list[dict[str, Any]] = []
    ex_div_by_ticker: dict[str, dict[str, Any]] = {}
    for a in summary["assets"]:
        if a.get("asset_type") not in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            continue
        sym = str(a.get("ticker") or "").strip().upper()
        snap = tickers_map.get(sym) or {}
        days = snap.get("days_to_ex_dividend")
        ex_date = str(snap.get("ex_dividend_date") or "").strip()
        if days is not None and ex_date and 0 <= int(days) <= 7:
            d = int(days)
            badge = f"배당락일 D-{d}" if d > 0 else "오늘 배당락일"
            alert = {
                "asset_id": a["id"],
                "name": a["name"],
                "ticker": sym,
                "account_name": a.get("account_name", ""),
                "ex_dividend_date": ex_date,
                "days": d,
                "badge": badge,
                "one_line": f"{a['name']}({sym}) {badge} ({ex_date})",
            }
            holding_ex_dividends.append(alert)
            ex_div_by_ticker[sym] = alert
    holding_ex_dividends.sort(key=lambda x: x["days"])

    analysis = {
        "health_score": health_score,
        "health_grade": health_grade,
        "health_tone": health_tone,
        "usd_krw_rate": fx_rate,
        "fx_is_live": fx_is_live,
        "live_price_count": live_price_count,
        "total_net_worth_krw": summary["total_net_worth_krw"],
        "total_invested_value_krw": summary["total_invested_value_krw"],
        "total_profit_loss_krw": summary["total_profit_loss_krw"],
        "total_return_pct": summary["total_return_pct"],
        "investable_cash_krw": summary["investable_cash_krw"],
        "savings_total_krw": summary["savings_total_krw"],
        "safe_asset_ratio": summary["safe_asset_ratio"],
        "allocations": summary["allocations"],
        "asset_type_breakdown": summary["asset_type_breakdown"],
        "currency_breakdown": summary["currency_breakdown"],
        "sector_breakdown": summary["sector_breakdown"],
        "upcoming_maturities": summary["upcoming_maturities"],
        "holding_ex_dividends": holding_ex_dividends,
        "market_context": market_context or {},
        "guardrails": guardrails,
        "stock_checks": stock_checks,
        "dividends": dividends,
        "holdings_brief": [
            {
                "id": a["id"],
                "name": a["name"],
                "ticker": a["ticker"],
                "asset_type": a["asset_type"],
                "account_name": a["account_name"],
                "currency": a["currency"],
                "sector": a.get("sector") or "",
                "valuation_krw": a["valuation_krw"],
                "weight_pct": a["weight_pct"],
                "return_pct": a["return_pct"],
                "ex_dividend_alert": ex_div_by_ticker.get(str(a.get("ticker") or "").upper()),
            }
            for a in summary["assets"]
        ],
    }
    return analysis, db_updates
