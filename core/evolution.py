"""Recommendation snapshots, dividend-inclusive Total Return & Alpha scoring, and approval-based AI evolution."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from core.ai_analyst import generate_monthly_evolution_proposal
from core.database import (
    DEFAULT_STRATEGY_PARAMS,
    activate_strategy_version,
    create_proposed_strategy_version,
    create_recommendation,
    delete_sample_recommendations,
    ensure_default_strategy_version,
    get_active_strategy_version,
    list_recommendations,
    list_strategy_versions,
    list_trade_logs,
    update_recommendation_scores,
)
from core.market_data import fetch_period_total_return


def get_effective_screener_strategy(
    db_path: str | Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return (active_version_name, strategy_dict) from SQLite strategy_versions."""
    active = get_active_strategy_version(db_path) or ensure_default_strategy_version(db_path)
    params = active.get("params") or dict(DEFAULT_STRATEGY_PARAMS)
    return str(active["version"]), {
        "version": str(active["version"]),
        "screener": {
            "min_buffett_score": int(params.get("min_buffett_score", 70)),
            "min_discount_rate": float(params.get("min_discount_rate", 0.10)),
            "min_market_cap_usd": float(params.get("min_market_cap_usd", 10_000_000_000)),
            "max_debt_to_equity": float(params.get("max_debt_to_equity", 200.0)),
            "weights": dict(params.get("weights") or DEFAULT_STRATEGY_PARAMS["weights"]),
        },
    }


def record_recommendations_from_screener(
    screener_results: dict[str, Any],
    regime: dict[str, Any],
    *,
    strategy_version: str | None = None,
    rec_date: date | None = None,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Save 3-stage passed screener candidates into `recommendations` table as snapshots."""
    active_ver = strategy_version
    if not active_ver:
        active_ver, _ = get_effective_screener_strategy(db_path)
    ref_date_str = (rec_date or date.today()).isoformat()
    regime_code = str(regime.get("code") or "NEUTRAL")

    saved: list[dict[str, Any]] = []
    for cand in screener_results.get("candidates") or []:
        price = float(cand.get("current_price") or 0.0)
        if price <= 0:
            continue
        ai_check = cand.get("ai_check") or {}
        acct = cand.get("account_recommendation") or {}
        row = create_recommendation(
            {
                "ticker": cand["ticker"],
                "name": cand.get("name") or cand["ticker"],
                "recommended_at": ref_date_str,
                "price_at_rec": price,
                "buffett_score": int(cand.get("buffett_score") or 0),
                "pe_ratio": cand.get("effective_pe") or cand.get("trailing_pe"),
                "discount_pct": float(cand.get("discount_pct") or 0.0),
                "regime_code": regime_code,
                "reason": ai_check.get("one_line_summary") or cand.get("valuation_label") or "",
                "strategy_version": active_ver,
                "account_badge": acct.get("badge") or "",
                "outcome_status": "PENDING",
                "is_sample": False,
            },
            db_path=db_path,
        )
        saved.append(row)
    return saved


def seed_sample_recommendations(
    db_path: str | Path | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Insert 4 realistic sample recommendations (with Total Return & S&P500 Alpha) for UI testing."""
    ref = today or date.today()
    existing = list_recommendations(limit=100, db_path=db_path)
    if any(r["is_sample"] for r in existing):
        return [r for r in existing if r["is_sample"]]

    samples = [
        {
            "ticker": "MSFT",
            "name": "Microsoft",
            "recommended_at": (ref - timedelta(days=95)).isoformat(),
            "price_at_rec": 405.0,
            "buffett_score": 89,
            "pe_ratio": 28.5,
            "discount_pct": 13.4,
            "regime_code": "CORRECTION",
            "reason": "[샘플] 클라우드 FCF 탄탄 + 단기 금리 조정으로 13% 저평가",
            "strategy_version": "v1.0",
            "account_badge": "토스증권 추천",
            "return_1w_pct": 2.4,
            "sp500_1w_pct": 1.1,
            "alpha_1w_pct": 1.3,
            "dividends_1w_usd": 0.0,
            "return_1m_pct": 6.8,
            "sp500_1m_pct": 2.9,
            "alpha_1m_pct": 3.9,
            "dividends_1m_usd": 0.83,
            "return_3m_pct": 14.2,
            "sp500_3m_pct": 6.1,
            "alpha_3m_pct": 8.1,
            "dividends_3m_usd": 0.83,
            "outcome_status": "WIN",
            "is_sample": True,
            "last_scored_at": ref.isoformat(),
        },
        {
            "ticker": "JNJ",
            "name": "Johnson & Johnson",
            "recommended_at": (ref - timedelta(days=65)).isoformat(),
            "price_at_rec": 152.0,
            "buffett_score": 82,
            "pe_ratio": 15.2,
            "discount_pct": 16.0,
            "regime_code": "NEUTRAL",
            "reason": "[샘플] 헬스케어 방어력 + 안정적 배당(배당 포함 총수익률 반영)",
            "strategy_version": "v1.0",
            "account_badge": "토스증권 추천",
            "return_1w_pct": 1.5,
            "sp500_1w_pct": 0.4,
            "alpha_1w_pct": 1.1,
            "dividends_1w_usd": 0.0,
            "return_1m_pct": 5.9,
            "sp500_1m_pct": 2.1,
            "alpha_1m_pct": 3.8,
            "dividends_1m_usd": 1.24,
            "outcome_status": "WIN",
            "is_sample": True,
            "last_scored_at": ref.isoformat(),
        },
        {
            "ticker": "V",
            "name": "Visa",
            "recommended_at": (ref - timedelta(days=38)).isoformat(),
            "price_at_rec": 278.0,
            "buffett_score": 91,
            "pe_ratio": 24.0,
            "discount_pct": 11.2,
            "regime_code": "NEUTRAL",
            "reason": "[샘플] 높은 영업이익률(60%+) 및 결제망 경제적 해자",
            "strategy_version": "v1.0",
            "account_badge": "토스증권 추천",
            "return_1w_pct": 1.9,
            "sp500_1w_pct": 0.8,
            "alpha_1w_pct": 1.1,
            "dividends_1w_usd": 0.0,
            "return_1m_pct": 7.4,
            "sp500_1m_pct": 3.0,
            "alpha_1m_pct": 4.4,
            "dividends_1m_usd": 0.59,
            "outcome_status": "WIN",
            "is_sample": True,
            "last_scored_at": ref.isoformat(),
        },
        {
            "ticker": "NKE",
            "name": "Nike",
            "recommended_at": (ref - timedelta(days=45)).isoformat(),
            "price_at_rec": 84.0,
            "buffett_score": 71,
            "pe_ratio": 22.8,
            "discount_pct": 8.5,
            "regime_code": "NEUTRAL",
            "reason": "[샘플] 52주 낙폭 과대 반등 기대 (할인율 마진 좁아 부진 사례)",
            "strategy_version": "v1.0",
            "account_badge": "토스증권 추천",
            "return_1w_pct": -2.1,
            "sp500_1w_pct": 0.9,
            "alpha_1w_pct": -3.0,
            "dividends_1w_usd": 0.0,
            "return_1m_pct": -6.3,
            "sp500_1m_pct": 2.4,
            "alpha_1m_pct": -8.7,
            "dividends_1m_usd": 0.37,
            "outcome_status": "LOSS",
            "is_sample": True,
            "last_scored_at": ref.isoformat(),
        },
    ]
    return [create_recommendation(item, db_path=db_path) for item in samples]


def clear_sample_recommendations(db_path: str | Path | None = None) -> int:
    """Remove all sample test recommendation records cleanly."""
    return delete_sample_recommendations(db_path=db_path)


def _classify_outcome(
    total_return: float | None,
    alpha: float | None,
) -> str:
    if total_return is None:
        return "PENDING"
    if total_return > 0 and (alpha is None or alpha >= -0.5):
        return "WIN"
    if total_return >= 3.0:
        return "WIN"
    if total_return < 0:
        return "LOSS"
    return "FLAT"


def score_all_recommendations(
    db_path: str | Path | None = None,
    today: date | None = None,
    return_fetcher: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Score 1W / 1M / 3M dividend-inclusive Total Return and S&P500 Alpha for recommendations."""
    ref_today = today or date.today()
    fetcher = return_fetcher or fetch_period_total_return
    recs = list_recommendations(limit=200, db_path=db_path)

    updated_count = 0
    horizons = (
        ("1w", 7),
        ("1m", 30),
        ("3m", 90),
    )

    for rec in recs:
        if rec.get("is_sample"):
            continue
        try:
            rec_date = date.fromisoformat(str(rec["recommended_at"])[:10])
        except ValueError:
            continue

        elapsed = (ref_today - rec_date).days
        if elapsed < 7:
            continue

        scores: dict[str, Any] = {
            "return_1w_pct": rec.get("return_1w_pct"),
            "sp500_1w_pct": rec.get("sp500_1w_pct"),
            "alpha_1w_pct": rec.get("alpha_1w_pct"),
            "dividends_1w_usd": rec.get("dividends_1w_usd") or 0.0,
            "return_1m_pct": rec.get("return_1m_pct"),
            "sp500_1m_pct": rec.get("sp500_1m_pct"),
            "alpha_1m_pct": rec.get("alpha_1m_pct"),
            "dividends_1m_usd": rec.get("dividends_1m_usd") or 0.0,
            "return_3m_pct": rec.get("return_3m_pct"),
            "sp500_3m_pct": rec.get("sp500_3m_pct"),
            "alpha_3m_pct": rec.get("alpha_3m_pct"),
            "dividends_3m_usd": rec.get("dividends_3m_usd") or 0.0,
            "outcome_status": rec.get("outcome_status") or "PENDING",
        }
        changed = False

        for key, days in horizons:
            if elapsed < days:
                continue
            if scores[f"return_{key}_pct"] is not None:
                continue
            target_end = rec_date + timedelta(days=days)
            stock_ret = fetcher(
                rec["ticker"],
                rec_date,
                target_end,
                price_at_start=float(rec["price_at_rec"]),
            )
            sp_ret = fetcher("^GSPC", rec_date, target_end)
            if stock_ret is None:
                continue

            tot_ret = stock_ret["total_return_pct"]
            sp_pct = sp_ret["total_return_pct"] if sp_ret else None
            alpha = round(tot_ret - sp_pct, 2) if sp_pct is not None else None

            scores[f"return_{key}_pct"] = tot_ret
            scores[f"sp500_{key}_pct"] = sp_pct
            scores[f"alpha_{key}_pct"] = alpha
            scores[f"dividends_{key}_usd"] = stock_ret.get("dividends_sum", 0.0)
            changed = True

        # 대표 성과 판정은 가장 긴 채점 기간(3M > 1M > 1W) 기준
        best_ret = (
            scores["return_3m_pct"]
            if scores["return_3m_pct"] is not None
            else (
                scores["return_1m_pct"]
                if scores["return_1m_pct"] is not None
                else scores["return_1w_pct"]
            )
        )
        best_alpha = (
            scores["alpha_3m_pct"]
            if scores["alpha_3m_pct"] is not None
            else (
                scores["alpha_1m_pct"]
                if scores["alpha_1m_pct"] is not None
                else scores["alpha_1w_pct"]
            )
        )
        new_status = _classify_outcome(best_ret, best_alpha)
        if new_status != scores["outcome_status"]:
            scores["outcome_status"] = new_status
            changed = True

        if changed:
            update_recommendation_scores(rec["id"], scores, db_path=db_path)
            updated_count += 1

    return {"updated_count": updated_count, "total_checked": len(recs)}


def _pick_representative_metrics(rec: dict[str, Any]) -> tuple[float | None, float | None, str]:
    for key, label in (("3m", "3개월"), ("1m", "1개월"), ("1w", "1주")):
        if rec.get(f"return_{key}_pct") is not None:
            return rec.get(f"return_{key}_pct"), rec.get(f"alpha_{key}_pct"), label
    return None, None, "대기"


def _compute_scorecard(recs: list[dict[str, Any]]) -> dict[str, Any]:
    scored_rows = []
    wins = 0
    losses = 0
    total_returns: list[float] = []
    alphas: list[float] = []

    for r in recs:
        ret, alpha, horizon_label = _pick_representative_metrics(r)
        if ret is None:
            continue
        total_returns.append(float(ret))
        if alpha is not None:
            alphas.append(float(alpha))
        if r.get("outcome_status") == "WIN":
            wins += 1
        elif r.get("outcome_status") == "LOSS":
            losses += 1
        scored_rows.append(
            {
                "ticker": r["ticker"],
                "name": r["name"],
                "recommended_at": r["recommended_at"],
                "buffett_score": r["buffett_score"],
                "discount_pct": r["discount_pct"],
                "regime_code": r["regime_code"],
                "strategy_version": r["strategy_version"],
                "horizon": horizon_label,
                "total_return_pct": ret,
                "alpha_pct": alpha,
                "outcome": r["outcome_status"],
            }
        )

    scored_count = len(scored_rows)
    win_rate = round((wins / scored_count) * 100.0, 1) if scored_count > 0 else 0.0
    avg_ret = round(sum(total_returns) / len(total_returns), 2) if total_returns else 0.0
    avg_alpha = round(sum(alphas) / len(alphas), 2) if alphas else 0.0

    return {
        "total_recommendations": len(recs),
        "scored_count": scored_count,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "avg_total_return_pct": avg_ret,
        "avg_alpha_pct": avg_alpha,
        "records": scored_rows[:20],
    }


def _next_strategy_version_name(versions: list[dict[str, Any]]) -> str:
    max_major, max_minor = 1, 0
    for v in versions:
        m = re.match(r"^v(\d+)\.(\d+)$", str(v.get("version") or "").strip())
        if m:
            maj, min_v = int(m.group(1)), int(m.group(2))
            if (maj, min_v) > (max_major, max_minor):
                max_major, max_minor = maj, min_v
    return f"v{max_major}.{max_minor + 1}"


def build_param_diff(
    current_params: dict[str, Any],
    proposed_params: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build a human-readable before/after table for the approval UI."""
    cur_w = current_params.get("weights") or DEFAULT_STRATEGY_PARAMS["weights"]
    prop_w = proposed_params.get("weights") or DEFAULT_STRATEGY_PARAMS["weights"]

    rows = [
        {
            "label": "최소 버핏 통과 점수",
            "before": f"{int(current_params.get('min_buffett_score', 70))}점",
            "after": f"{int(proposed_params.get('min_buffett_score', 70))}점",
            "changed": int(current_params.get("min_buffett_score", 70))
            != int(proposed_params.get("min_buffett_score", 70)),
        },
        {
            "label": "저평가 최소 할인율",
            "before": f"{float(current_params.get('min_discount_rate', 0.10)) * 100:.1f}%",
            "after": f"{float(proposed_params.get('min_discount_rate', 0.10)) * 100:.1f}%",
            "changed": round(float(current_params.get("min_discount_rate", 0.10)), 3)
            != round(float(proposed_params.get("min_discount_rate", 0.10)), 3),
        },
    ]
    weight_labels = (
        ("roe", "가중치 · ROE"),
        ("fcf", "가중치 · 잉여현금흐름(FCF)"),
        ("operating_margin", "가중치 · 영업이익률"),
        ("growth", "가중치 · 매출/이익 성장률"),
        ("debt", "가중치 · 부채 안정성"),
    )
    for key, label in weight_labels:
        b = int(cur_w.get(key, 0))
        a = int(prop_w.get(key, 0))
        rows.append(
            {
                "label": label,
                "before": f"{b}점",
                "after": f"{a}점",
                "changed": b != a,
            }
        )
    return rows


def run_ai_self_diagnosis(
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run Gemini self-diagnosis on recommendation history and save a PROPOSED strategy version."""
    active = ensure_default_strategy_version(db_path)
    versions = list_strategy_versions(db_path)
    recs = list_recommendations(limit=100, db_path=db_path)
    scorecard = _compute_scorecard(recs)

    proposal = generate_monthly_evolution_proposal(scorecard, active)
    next_ver = _next_strategy_version_name(versions)

    created = create_proposed_strategy_version(
        version=next_ver,
        params=proposal["proposed_params"],
        diagnosis_report=proposal,
        change_summary=proposal["change_summary"],
        parent_version=active["version"],
        db_path=db_path,
    )
    return {
        "proposed": created,
        "active": active,
        "diff": build_param_diff(active["params"], created["params"]),
        "scorecard": scorecard,
    }


def approve_or_rollback_strategy(
    version: str,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Activate a PROPOSED strategy (approve) or an ARCHIVED strategy (rollback)."""
    return activate_strategy_version(version, db_path=db_path)


def build_evolution_dashboard(db_path: str | Path | None = None) -> dict[str, Any]:
    """Assemble all data required for the [AI 진화 · 복기] minimal dashboard tab."""
    active = ensure_default_strategy_version(db_path)
    versions = list_strategy_versions(db_path)
    recs = list_recommendations(limit=100, db_path=db_path)
    trades = list_trade_logs(limit=50, db_path=db_path)
    scorecard = _compute_scorecard(recs)

    proposed = next((v for v in versions if v["status"] == "PROPOSED"), None)
    proposed_diff = (
        build_param_diff(active["params"], proposed["params"]) if proposed else []
    )
    latest_with_report = next(
        (v for v in versions if v.get("diagnosis_report") and v["diagnosis_report"].get("diagnosis")),
        None,
    )
    rollback_candidates = [v for v in versions if v["status"] == "ARCHIVED"]

    sample_count = sum(1 for r in recs if r.get("is_sample"))
    real_count = len(recs) - sample_count

    return {
        "active_strategy": active,
        "proposed_strategy": proposed,
        "proposed_diff": proposed_diff,
        "latest_report_version": latest_with_report,
        "versions": versions,
        "rollback_candidates": rollback_candidates,
        "scorecard": scorecard,
        "recommendations": recs,
        "sample_count": sample_count,
        "real_count": real_count,
        "trade_logs": trades,
    }
