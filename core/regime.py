"""Market regime classification (Overheated / Neutral / Correction / Fear), CNN Fear & Greed, and FX thermometer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.market_data import (
    fetch_cnn_fear_greed,
    fetch_fx_thermometer,
    fetch_macro_indicators,
)
from core.portfolio import REGIME_META, load_strategy_config

_UNSET = object()


def classify_fx_thermometer(fx_data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Classify USD/KRW FX level vs 1-year average & range into LOW / NORMAL / HIGH."""
    if not fx_data or not fx_data.get("current_rate") or not fx_data.get("avg_1y"):
        return None

    rate = float(fx_data["current_rate"])
    avg_1y = float(fx_data["avg_1y"])
    min_1y = float(fx_data.get("min_1y", avg_1y))
    max_1y = float(fx_data.get("max_1y", avg_1y))
    vs_avg = float(fx_data.get("vs_avg_pct", round(((rate - avg_1y) / avg_1y) * 100.0, 2)))
    pct_1y = float(fx_data.get("percentile_1y", 50.0))

    if vs_avg <= -2.0 or pct_1y <= 30.0:
        level = "LOW"
        label = "낮음 (환전 유리)"
        tone = "good"
        advice = "최근 1년 평균 대비 낮아 달러 환전·미국 직접 투자에 유리합니다."
    elif vs_avg >= 2.0 or pct_1y >= 70.0:
        level = "HIGH"
        label = "높음 (분할 환전·ISA 원화 ETF 유리)"
        tone = "warning"
        advice = "최근 1년 평균 대비 높아 분할 환전이나 ISA 국내상장 원화 ETF 적립이 유리합니다."
    else:
        level = "NORMAL"
        label = "보통"
        tone = "neutral"
        advice = "최근 1년 평균 부근의 보통 구간입니다."

    return {
        "level": level,
        "label": label,
        "tone": tone,
        "current_rate": round(rate, 2),
        "avg_1y": round(avg_1y, 2),
        "min_1y": round(min_1y, 2),
        "max_1y": round(max_1y, 2),
        "vs_avg_pct": round(vs_avg, 2),
        "percentile_1y": round(pct_1y, 1),
        "advice": advice,
        "one_line": (
            f"원/달러 {rate:,.1f}원 · {label} "
            f"(1년 평균 {avg_1y:,.0f}원 대비 {vs_avg:+.1f}%)"
        ),
    }


def determine_market_regime(
    macro: dict[str, Any] | None = None,
    strategy: dict[str, Any] | None = None,
    *,
    include_aux: bool = True,
    cnn_fear_greed: Any = _UNSET,
    fx_thermometer: Any = _UNSET,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Classify market regime from VIX, S&P500 vs 200-day SMA, drawdown, and US 10Y yield.

    Main 4-regime decision stays strictly based on VIX / S&P500 / 10Y yield;
    CNN Fear & Greed Index and USD/KRW FX thermometer are attached as safe auxiliary indicators.
    """
    data = macro if macro is not None else fetch_macro_indicators()
    cfg = strategy if strategy is not None else load_strategy_config()
    target_map = cfg.get("target_allocations", {})
    guardrails = cfg.get("guardrails", {})

    vix = data.get("vix")
    vs_ma200 = data.get("sp500_vs_ma200_pct")
    drawdown = data.get("sp500_drawdown_pct")
    us10y = data.get("us10y_yield")

    # SPEC 4-3 메인 국면 판별 규칙 (유지)
    code = "NEUTRAL"
    reasons: list[str] = []

    if (vix is not None and vix >= 28.0) or (drawdown is not None and drawdown <= -15.0):
        code = "FEAR"
        if vix is not None and vix >= 28.0:
            reasons.append(f"VIX 공포지수 {vix:.1f} (28 이상 공포 구간)")
        if drawdown is not None and drawdown <= -15.0:
            reasons.append(f"S&P500 52주 고점 대비 {drawdown:.1f}% 급락")
    elif (
        (drawdown is not None and drawdown <= -7.0)
        or (vs_ma200 is not None and vs_ma200 <= -2.0)
        or (vix is not None and vix >= 22.0)
    ):
        code = "CORRECTION"
        if drawdown is not None and drawdown <= -7.0:
            reasons.append(f"S&P500 52주 고점 대비 {drawdown:.1f}% 조정 구간")
        if vs_ma200 is not None and vs_ma200 <= -2.0:
            reasons.append(f"S&P500이 200일 이동평균선을 {abs(vs_ma200):.1f}% 하회")
        if vix is not None and vix >= 22.0:
            reasons.append(f"VIX {vix:.1f}로 변동성 확대")
    elif (vs_ma200 is not None and vs_ma200 >= 10.0) and (vix is None or vix <= 16.0):
        code = "OVERHEATED"
        reasons.append(f"S&P500이 200일선 대비 +{vs_ma200:.1f}% 크게 상회")
        if vix is not None:
            reasons.append(f"VIX {vix:.1f}로 시장 낙관·과열 신호")
    else:
        code = "NEUTRAL"
        if vs_ma200 is not None:
            sign = "+" if vs_ma200 >= 0 else ""
            reasons.append(f"S&P500 200일선 대비 {sign}{vs_ma200:.1f}% (안정 범위)")
        if vix is not None:
            reasons.append(f"VIX 공포지수 {vix:.1f} (평온~보통)")

    if us10y is not None:
        if us10y >= 4.75:
            reasons.append(
                f"미국 10년물 국채금리 {us10y:.2f}%로 고금리 부담이 커 가치주 밸류에이션 안전마진을 엄격히 적용합니다."
            )
        elif us10y <= 3.5:
            reasons.append(f"미국 10년물 국채금리 {us10y:.2f}%로 완화적 금리 환경입니다.")
        else:
            reasons.append(f"미국 10년물 국채금리 {us10y:.2f}% (중립 금리 범위).")

    if not reasons:
        reasons.append("거시 지표 일시 미수신으로 표준 중립 국면을 기본 적용했습니다.")

    # Phase 2.5 보조 지표 (실패 시 None으로 안전 생략)
    if cnn_fear_greed is _UNSET:
        resolved_cnn = fetch_cnn_fear_greed(db_path=db_path) if include_aux else None
    else:
        resolved_cnn = cnn_fear_greed

    if fx_thermometer is _UNSET:
        raw_fx = fetch_fx_thermometer(db_path=db_path) if include_aux else None
        resolved_fx = classify_fx_thermometer(raw_fx)
    else:
        resolved_fx = (
            fx_thermometer
            if (fx_thermometer is None or "level" in fx_thermometer)
            else classify_fx_thermometer(fx_thermometer)
        )

    targets = target_map.get(
        code,
        {"core_etf": 0.55, "value_stock": 0.30, "safe_asset": 0.15},
    )
    meta = REGIME_META.get(code, REGIME_META["NEUTRAL"])

    return {
        "code": code,
        "label": meta["label"],
        "badge_tone": meta["badge_tone"],
        "summary": meta["summary"],
        "reasons": reasons,
        "target_allocations": {
            "core_etf": round(float(targets["core_etf"]) * 100.0, 1),
            "value_stock": round(float(targets["value_stock"]) * 100.0, 1),
            "safe_asset": round(float(targets["safe_asset"]) * 100.0, 1),
        },
        "guardrails": {
            "max_single_stock_pct": round(float(guardrails.get("max_single_stock_weight", 0.15)) * 100.0, 1),
            "max_single_sector_pct": round(float(guardrails.get("max_single_sector_weight", 0.30)) * 100.0, 1),
            "min_emergency_cash_pct": round(float(guardrails.get("min_emergency_cash_weight", 0.05)) * 100.0, 1),
        },
        "macro": {
            "is_live": bool(data.get("is_live", False)),
            "vix": vix,
            "sp500_price": data.get("sp500_price"),
            "sp500_ma200": data.get("sp500_ma200"),
            "sp500_vs_ma200_pct": vs_ma200,
            "sp500_drawdown_pct": drawdown,
            "us10y_yield": us10y,
        },
        "cnn_fear_greed": resolved_cnn,
        "fx_thermometer": resolved_fx,
    }
