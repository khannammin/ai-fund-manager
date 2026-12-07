"""Integrated portfolio valuation, allocation, guardrail & savings maturity logic."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from core.database import ASSET_TYPE_LABELS, ASSET_TYPES, DEFENSIVE_TICKERS

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STRATEGY_PATH = PROJECT_ROOT / "config" / "default_strategy.json"

FALLBACK_STRATEGY: dict[str, Any] = {
    "version": "v1.0",
    "guardrails": {
        "max_single_stock_weight": 0.15,
        "max_single_sector_weight": 0.30,
        "min_emergency_cash_weight": 0.05,
        "savings_maturity_alert_days": 30,
    },
    "target_allocations": {
        "OVERHEATED": {"core_etf": 0.50, "value_stock": 0.25, "safe_asset": 0.25},
        "NEUTRAL": {"core_etf": 0.55, "value_stock": 0.30, "safe_asset": 0.15},
        "CORRECTION": {"core_etf": 0.55, "value_stock": 0.35, "safe_asset": 0.10},
        "FEAR": {"core_etf": 0.55, "value_stock": 0.40, "safe_asset": 0.05},
    },
}

REGIME_META = {
    "OVERHEATED": {
        "code": "OVERHEATED",
        "label": "과열",
        "badge_tone": "warning",
        "summary": "시장 밸류에이션이 높아 방어·현금 비중을 넉넉히 유지하는 구간입니다.",
    },
    "NEUTRAL": {
        "code": "NEUTRAL",
        "label": "중립 (표준)",
        "badge_tone": "primary",
        "summary": "표준 코어-새틀라이트 비중(코어 ETF 55% · 가치 개별주 30% · 안전자산 15%)을 유지합니다.",
    },
    "CORRECTION": {
        "code": "CORRECTION",
        "label": "조정",
        "badge_tone": "info",
        "summary": "우량주 할인 구간 진입. 보유 예수금으로 분할 매수를 시작하기 좋습니다.",
    },
    "FEAR": {
        "code": "FEAR",
        "label": "공포",
        "badge_tone": "danger",
        "summary": "변동성이 큰 공포 구간입니다. 저평가 우량주를 천천히 모아가는 기회입니다.",
    },
}


def load_strategy_config() -> dict[str, Any]:
    """Load default strategy parameters from config/default_strategy.json."""
    try:
        with DEFAULT_STRATEGY_PATH.open("r", encoding="utf-8") as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError):
        return FALLBACK_STRATEGY


def get_usd_krw_rate() -> float:
    """Return USD to KRW conversion rate from environment (default 1400)."""
    raw = os.getenv("USD_KRW_RATE", "1400").strip()
    try:
        rate = float(raw)
        return rate if rate > 0 else 1400.0
    except ValueError:
        return 1400.0


def _is_defensive_etf(asset: dict[str, Any]) -> bool:
    if asset.get("asset_type") not in ("US_ETF", "ISA_ETF"):
        return False
    ticker = str(asset.get("ticker", "")).upper()
    return bool(asset.get("is_defensive")) or ticker in DEFENSIVE_TICKERS


def evaluate_asset(
    asset: dict[str, Any],
    usd_krw_rate: float,
    today: date | None = None,
    maturity_alert_days: int = 30,
) -> dict[str, Any]:
    """Compute KRW valuation, P&L, and savings maturity info for a single asset."""
    ref_today = today or date.today()
    asset_type = asset["asset_type"]
    currency = asset.get("currency", "KRW")
    fx = usd_krw_rate if currency == "USD" else 1.0

    valuation_native = 0.0
    cost_basis_native = 0.0
    profit_loss_native = 0.0
    return_pct: float | None = None
    days_to_maturity: int | None = None
    is_maturity_soon = False
    is_matured = False

    if asset_type in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
        qty = float(asset.get("quantity") or 0.0)
        avg_price = float(asset.get("avg_price") or 0.0)
        current_price = float(asset.get("current_price") or 0.0) or avg_price
        valuation_native = qty * current_price
        cost_basis_native = qty * avg_price
        profit_loss_native = valuation_native - cost_basis_native
        if cost_basis_native > 0:
            return_pct = round((profit_loss_native / cost_basis_native) * 100.0, 2)
        else:
            return_pct = 0.0
    elif asset_type in ("CASH", "SAVINGS"):
        valuation_native = float(asset.get("amount") or 0.0)
        cost_basis_native = valuation_native

    if asset_type == "SAVINGS":
        maturity_str = str(asset.get("maturity_date") or "").strip()
        if maturity_str:
            try:
                m_date = date.fromisoformat(maturity_str)
                days_to_maturity = (m_date - ref_today).days
                is_maturity_soon = 0 <= days_to_maturity <= maturity_alert_days
                is_matured = days_to_maturity < 0
            except ValueError:
                days_to_maturity = None

    valuation_krw = round(valuation_native * fx)
    cost_basis_krw = round(cost_basis_native * fx)
    profit_loss_krw = round(profit_loss_native * fx)

    return {
        **asset,
        "type_label": ASSET_TYPE_LABELS.get(asset_type, asset_type),
        "is_defensive_etf": _is_defensive_etf(asset),
        "valuation_native": round(valuation_native, 2),
        "cost_basis_native": round(cost_basis_native, 2),
        "profit_loss_native": round(profit_loss_native, 2),
        "valuation_krw": valuation_krw,
        "cost_basis_krw": cost_basis_krw,
        "profit_loss_krw": profit_loss_krw,
        "return_pct": return_pct,
        "days_to_maturity": days_to_maturity,
        "is_maturity_soon": is_maturity_soon,
        "is_matured": is_matured,
        "weight_pct": 0.0,
        "status_badge": "유지",
        "status_tone": "neutral",
    }


def calculate_portfolio_summary(
    assets: list[dict[str, Any]],
    usd_krw_rate: float | None = None,
    regime: str = "NEUTRAL",
    today: date | None = None,
) -> dict[str, Any]:
    """Aggregate all 5 asset types according to SPEC.md 4-1 and 4-3 rules."""
    fx_rate = usd_krw_rate if usd_krw_rate and usd_krw_rate > 0 else get_usd_krw_rate()
    strategy = load_strategy_config()
    guardrails = strategy.get("guardrails", FALLBACK_STRATEGY["guardrails"])
    target_map = strategy.get("target_allocations", FALLBACK_STRATEGY["target_allocations"])

    regime_key = regime.upper() if regime.upper() in target_map else "NEUTRAL"
    targets = target_map[regime_key]
    maturity_alert_days = int(guardrails.get("savings_maturity_alert_days", 30))
    max_single_stock_pct = float(guardrails.get("max_single_stock_weight", 0.15)) * 100.0
    min_emergency_cash_pct = float(guardrails.get("min_emergency_cash_weight", 0.05)) * 100.0

    evaluated = [
        evaluate_asset(a, fx_rate, today=today, maturity_alert_days=maturity_alert_days)
        for a in assets
    ]

    total_net_worth_krw = sum(item["valuation_krw"] for item in evaluated)

    # SPEC 4-1: 즉시 매수 가능 금액은 오직 CASH(예수금)에서만 계산 (적금 절대 제외)
    investable_cash_krw = sum(
        item["valuation_krw"] for item in evaluated if item["asset_type"] == "CASH"
    )
    savings_total_krw = sum(
        item["valuation_krw"] for item in evaluated if item["asset_type"] == "SAVINGS"
    )
    defensive_etf_krw = sum(
        item["valuation_krw"] for item in evaluated if item["is_defensive_etf"]
    )
    core_etf_krw = sum(
        item["valuation_krw"]
        for item in evaluated
        if item["asset_type"] in ("US_ETF", "ISA_ETF") and not item["is_defensive_etf"]
    )
    value_stock_krw = sum(
        item["valuation_krw"] for item in evaluated if item["asset_type"] in ("US_STOCK", "KR_STOCK")
    )
    us_stock_krw = sum(
        item["valuation_krw"] for item in evaluated if item["asset_type"] == "US_STOCK"
    )
    kr_stock_krw = sum(
        item["valuation_krw"] for item in evaluated if item["asset_type"] == "KR_STOCK"
    )

    # SPEC 4-1: 전체 안전자산 비중 = (예수금 + 적금 + 채권/금 방어 ETF) / 총 순자산
    safe_asset_krw = investable_cash_krw + savings_total_krw + defensive_etf_krw

    def pct(amount_krw: float) -> float:
        if total_net_worth_krw <= 0:
            return 0.0
        return round((amount_krw / total_net_worth_krw) * 100.0, 1)

    core_etf_pct = pct(core_etf_krw)
    value_stock_pct = pct(value_stock_krw)
    safe_asset_pct = pct(safe_asset_krw)
    cash_ratio_pct = pct(investable_cash_krw)
    savings_ratio_pct = pct(savings_total_krw)
    # 최소 비상 현금(5%) 가드레일은 안전자산(예수금 + 적금) 기준으로 체크
    emergency_reserve_krw = investable_cash_krw + savings_total_krw
    emergency_reserve_ratio_pct = pct(emergency_reserve_krw)
    emergency_cash_shortfall = (
        total_net_worth_krw > 0 and emergency_reserve_ratio_pct < min_emergency_cash_pct
    )

    target_core_pct = round(float(targets["core_etf"]) * 100.0, 1)
    target_stock_pct = round(float(targets["value_stock"]) * 100.0, 1)
    target_safe_pct = round(float(targets["safe_asset"]) * 100.0, 1)

    core_gap = round(core_etf_pct - target_core_pct, 1)
    stock_gap = round(value_stock_pct - target_stock_pct, 1)
    safe_gap = round(safe_asset_pct - target_safe_pct, 1)

    guardrail_alerts: list[str] = []
    upcoming_maturities: list[dict[str, Any]] = []

    for item in evaluated:
        weight = pct(item["valuation_krw"])
        item["weight_pct"] = weight

        # SPEC 5: 각 종목 옆에 유지 / 추가매수 / 고평가 주의 뱃지 1개만 표시
        if item["asset_type"] in ("US_STOCK", "KR_STOCK"):
            if weight > max_single_stock_pct:
                item["status_badge"] = "고평가 주의"
                item["status_tone"] = "danger"
                guardrail_alerts.append(
                    f"{item['name']}({item['ticker']}) 비중이 {weight:.1f}%로 단일 종목 상한({max_single_stock_pct:.0f}%)을 초과했습니다."
                )
            elif (item["return_pct"] or 0.0) >= 30.0:
                item["status_badge"] = "고평가 주의"
                item["status_tone"] = "danger"
            elif stock_gap <= -5.0 and investable_cash_krw > 0 and not emergency_cash_shortfall:
                item["status_badge"] = "추가매수"
                item["status_tone"] = "primary"
            else:
                item["status_badge"] = "유지"
                item["status_tone"] = "neutral"
        elif item["asset_type"] in ("US_ETF", "ISA_ETF"):
            if (
                not item["is_defensive_etf"]
                and core_gap <= -5.0
                and investable_cash_krw > 0
                and not emergency_cash_shortfall
            ):
                item["status_badge"] = "추가매수"
                item["status_tone"] = "primary"
            else:
                item["status_badge"] = "유지"
                item["status_tone"] = "neutral"
        elif item["asset_type"] == "SAVINGS":
            item["status_badge"] = "유지"
            item["status_tone"] = "neutral"
            if item["is_maturity_soon"]:
                monthly_plan = round(item["valuation_krw"] / 3)
                upcoming_maturities.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "maturity_date": item["maturity_date"],
                        "days_to_maturity": item["days_to_maturity"],
                        "amount_krw": item["valuation_krw"],
                        "monthly_split_krw": monthly_plan,
                        "message": (
                            f"{item['name']} 만기 예정(D-{item['days_to_maturity']}, "
                            f"{item['valuation_krw']:,}원) → 만기 수령 후 3개월 분할 투입 계획 제안"
                            f"(월 약 {monthly_plan:,}원)"
                        ),
                    }
                )
        else:
            item["status_badge"] = "유지"
            item["status_tone"] = "neutral"

    if emergency_cash_shortfall:
        guardrail_alerts.append(
            f"안전자산(예수금+적금) 비중이 {emergency_reserve_ratio_pct:.1f}%로 최소 비상 기준({min_emergency_cash_pct:.0f}%) 미만입니다. 신규 매수(0원)보다 현금 확보를 우선해 주세요."
        )

    # 총 투자 손익 (주식 + ETF 기준)
    invested_assets = [
        a for a in evaluated if a["asset_type"] in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF")
    ]
    total_invested_cost_krw = sum(a["cost_basis_krw"] for a in invested_assets)
    total_invested_value_krw = sum(a["valuation_krw"] for a in invested_assets)
    total_profit_loss_krw = total_invested_value_krw - total_invested_cost_krw
    total_return_pct = (
        round((total_profit_loss_krw / total_invested_cost_krw) * 100.0, 2)
        if total_invested_cost_krw > 0
        else 0.0
    )

    # 홈 화면 도넛 차트 데이터 (0원 항목 제외)
    donut_segments_raw = [
        {"label": "코어 ETF", "value": core_etf_krw, "color": "#3182F6"},
        {"label": "미국 개별주", "value": us_stock_krw, "color": "#6366F1"},
        {"label": "국내 주식", "value": kr_stock_krw, "color": "#8B5CF6"},
        {"label": "예수금", "value": investable_cash_krw, "color": "#10B981"},
        {"label": "적금", "value": savings_total_krw, "color": "#94A3B8"},
        {"label": "방어 ETF", "value": defensive_etf_krw, "color": "#F59E0B"},
    ]
    donut_segments = [
        {**seg, "pct": pct(seg["value"])} for seg in donut_segments_raw if seg["value"] > 0
    ]

    # Phase 1.5 확장: 자산군 비중 (미국개별주 / 국내주식 / 미국ETF / ISA ETF / 예수금 / 적금)
    asset_type_colors = {
        "US_STOCK": "#6366F1",
        "KR_STOCK": "#8B5CF6",
        "US_ETF": "#3182F6",
        "ISA_ETF": "#0EA5E9",
        "CASH": "#10B981",
        "SAVINGS": "#94A3B8",
    }
    asset_type_breakdown = []
    for a_type in ASSET_TYPES:
        matched = [item for item in evaluated if item["asset_type"] == a_type]
        type_krw = sum(item["valuation_krw"] for item in matched)
        asset_type_breakdown.append(
            {
                "asset_type": a_type,
                "label": ASSET_TYPE_LABELS[a_type],
                "amount_krw": type_krw,
                "pct": pct(type_krw),
                "count": len(matched),
                "color": asset_type_colors[a_type],
            }
        )

    # Phase 1.5 확장: 원화(KRW) vs 달러(USD) 통화 노출 비중
    krw_exposure_krw = sum(
        item["valuation_krw"] for item in evaluated if item.get("currency", "KRW") == "KRW"
    )
    usd_exposure_krw = sum(
        item["valuation_krw"] for item in evaluated if item.get("currency") == "USD"
    )
    currency_breakdown = [
        {
            "currency": "KRW",
            "label": "원화 (KRW)",
            "amount_krw": krw_exposure_krw,
            "pct": pct(krw_exposure_krw),
            "color": "#3182F6",
        },
        {
            "currency": "USD",
            "label": "달러 (USD)",
            "amount_krw": usd_exposure_krw,
            "pct": pct(usd_exposure_krw),
            "color": "#10B981",
        },
    ]

    # Phase 1.5 확장: 섹터별 비중 (주식/ETF 대상)
    sector_buckets: dict[str, dict[str, Any]] = {}
    for item in invested_assets:
        raw_sector = str(item.get("sector") or "").strip()
        is_etf_bucket = item["asset_type"] in ("US_ETF", "ISA_ETF")
        if not raw_sector:
            raw_sector = "Defensive ETF" if item["is_defensive_etf"] else (
                "Index ETF" if is_etf_bucket else "미분류"
            )
        bucket = sector_buckets.setdefault(
            raw_sector,
            {
                "sector": raw_sector,
                "amount_krw": 0,
                "is_etf_bucket": is_etf_bucket,
                "tickers": [],
            },
        )
        bucket["amount_krw"] += item["valuation_krw"]
        if not is_etf_bucket:
            bucket["is_etf_bucket"] = False
        label_id = item["ticker"] or item["name"]
        if label_id not in bucket["tickers"]:
            bucket["tickers"].append(label_id)

    sector_breakdown = []
    for bucket in sorted(sector_buckets.values(), key=lambda x: x["amount_krw"], reverse=True):
        invested_share = (
            round((bucket["amount_krw"] / total_invested_value_krw) * 100.0, 1)
            if total_invested_value_krw > 0
            else 0.0
        )
        sector_breakdown.append(
            {
                **bucket,
                "pct": pct(bucket["amount_krw"]),
                "invested_pct": invested_share,
            }
        )

    # 홈 화면 '오늘의 추천 액션 (최대 3줄)' — 적금 해지 매수는 절대 추천하지 않음
    today_actions: list[dict[str, str]] = []
    if upcoming_maturities:
        first_mat = upcoming_maturities[0]
        today_actions.append(
            {
                "tag": "적금 만기",
                "tone": "info",
                "text": first_mat["message"],
            }
        )

    if total_net_worth_krw == 0:
        today_actions.append(
            {
                "tag": "시작하기",
                "tone": "primary",
                "text": "[내 자산 관리] 탭에서 보유 중인 주식·ISA ETF·예수금·적금을 등록해 주세요.",
            }
        )
    else:
        if guardrail_alerts:
            today_actions.append(
                {
                    "tag": "현금 우선 확보" if emergency_cash_shortfall and "현금 확보" in guardrail_alerts[0] else "가드레일 점검",
                    "tone": "danger",
                    "text": guardrail_alerts[0],
                }
            )

        if emergency_cash_shortfall:
            if not any("현금 확보" in a["text"] for a in today_actions):
                today_actions.append(
                    {
                        "tag": "현금 우선 확보",
                        "tone": "danger",
                        "text": (
                            f"비상 안전자산(예수금+적금 {emergency_reserve_ratio_pct:.1f}%)이 최소 {min_emergency_cash_pct:.0f}% 미만입니다. "
                            "이번 회차 추천 매수액은 0원이며, 예수금 확보를 우선해 주세요."
                        ),
                    }
                )
        elif core_gap <= -5.0 and investable_cash_krw > 0:
            suggested_buy = min(
                round(investable_cash_krw * 0.4),
                max(0, round(total_net_worth_krw * (abs(core_gap) / 100.0))),
            )
            if suggested_buy > 0:
                today_actions.append(
                    {
                        "tag": "비중 보강",
                        "tone": "primary",
                        "text": (
                            f"코어 ETF가 목표보다 {abs(core_gap):.1f}%p 낮습니다. "
                            f"예수금({investable_cash_krw:,}원) 중 약 {suggested_buy:,}원 분할 매수를 검토해 보세요."
                        ),
                    }
                )
        elif stock_gap <= -5.0 and investable_cash_krw > 0:
            suggested_buy = round(investable_cash_krw * 0.3)
            today_actions.append(
                {
                    "tag": "가치주 여력",
                    "tone": "primary",
                    "text": (
                        f"가치 개별주 비중이 목표보다 {abs(stock_gap):.1f}%p 낮습니다. "
                        f"즉시 투자 가능 예수금 중 약 {suggested_buy:,}원 범위에서 저평가 우량주를 탐색해 보세요."
                    ),
                }
            )

        if len(today_actions) < 3:
            today_actions.append(
                {
                    "tag": "안전자산 원칙",
                    "tone": "neutral",
                    "text": (
                        f"즉시 매수 가능 금액은 예수금 {investable_cash_krw:,}원 기준이며, "
                        f"적금({savings_total_krw:,}원)은 안전자산으로 분리해 유지합니다."
                    ),
                }
            )

    today_actions = today_actions[:3]

    return {
        "usd_krw_rate": fx_rate,
        "strategy_version": strategy.get("version", "v1.0"),
        "regime": REGIME_META[regime_key],
        "total_net_worth_krw": total_net_worth_krw,
        "investable_cash_krw": investable_cash_krw,
        "savings_total_krw": savings_total_krw,
        "safe_asset_krw": safe_asset_krw,
        "safe_asset_ratio": safe_asset_pct,
        "cash_ratio": cash_ratio_pct,
        "savings_ratio": savings_ratio_pct,
        "emergency_reserve_krw": emergency_reserve_krw,
        "emergency_reserve_ratio": emergency_reserve_ratio_pct,
        "emergency_cash_shortfall": emergency_cash_shortfall,
        "total_invested_value_krw": total_invested_value_krw,
        "total_profit_loss_krw": total_profit_loss_krw,
        "total_return_pct": total_return_pct,
        "allocations": [
            {
                "key": "core_etf",
                "label": "코어 ETF",
                "amount_krw": core_etf_krw,
                "actual_pct": core_etf_pct,
                "target_pct": target_core_pct,
                "gap_pct": core_gap,
                "color": "#3182F6",
            },
            {
                "key": "value_stock",
                "label": "가치 개별주",
                "amount_krw": value_stock_krw,
                "actual_pct": value_stock_pct,
                "target_pct": target_stock_pct,
                "gap_pct": stock_gap,
                "color": "#6366F1",
            },
            {
                "key": "safe_asset",
                "label": "안전자산 (예수금·적금·방어)",
                "amount_krw": safe_asset_krw,
                "actual_pct": safe_asset_pct,
                "target_pct": target_safe_pct,
                "gap_pct": safe_gap,
                "color": "#10B981",
            },
        ],
        "donut_segments": donut_segments,
        "asset_type_breakdown": asset_type_breakdown,
        "currency_breakdown": currency_breakdown,
        "sector_breakdown": sector_breakdown,
        "upcoming_maturities": upcoming_maturities,
        "guardrail_alerts": guardrail_alerts,
        "today_actions": today_actions,
        "assets": evaluated,
        "asset_count": len(evaluated),
    }
