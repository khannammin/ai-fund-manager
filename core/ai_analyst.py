"""AI Fund Manager prescription generator using Google Gemini (google-genai) with safe fallback."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from dotenv import load_dotenv

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
FALLBACK_GEMINI_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
)

_RETRYABLE_MODEL_ERROR_TOKENS = (
    "404",
    "not_found",
    "no longer available",
    "503",
    "unavailable",
    "high demand",
    "overloaded",
    "429",
    "resource_exhausted",
    "500",
    "internal",
    "deadline_exceeded",
    "timed out",
)


def _call_gemini_json(
    api_key: str,
    preferred_model: str,
    system_instruction: str,
    user_prompt: str,
    temperature: float = 0.3,
) -> tuple[dict[str, Any] | None, str, str]:
    """Call Gemini with automatic fallback across active Flash models on 404/503/429 errors.

    Returns (parsed_json_or_None, model_used, error_message).
    """
    from google import genai
    from google.genai import types

    candidates: list[str] = []
    for name in (preferred_model, *FALLBACK_GEMINI_MODELS):
        clean = str(name or "").strip()
        if clean and clean not in candidates:
            candidates.append(clean)

    client = genai.Client(api_key=api_key)
    last_err = ""
    for model_name in candidates:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=temperature,
                    response_mime_type="application/json",
                ),
            )
            parsed = _parse_json_object(getattr(response, "text", "") or "")
            if parsed is not None:
                return parsed, model_name, ""
            last_err = "Gemini 응답 JSON 파싱 실패"
        except Exception as exc:
            err_line = str(exc).splitlines()[0][:140]
            last_err = err_line
            lowered = err_line.lower()
            if any(token in lowered for token in _RETRYABLE_MODEL_ERROR_TOKENS):
                continue
            return None, model_name, last_err
    return None, preferred_model, last_err


def _build_compact_prompt_payload(analysis: dict[str, Any]) -> dict[str, Any]:
    """Extract only the essential structured metrics to send to Gemini."""
    div = analysis.get("dividends", {})
    nonzero_months = [
        {
            "month": m["label"],
            "after_tax_krw": m["after_tax_krw"],
            "tickers": [it["ticker"] for it in m["items"]],
        }
        for m in div.get("monthly_schedule", [])
        if m.get("after_tax_krw", 0) > 0
    ]

    return {
        "health_score": analysis.get("health_score"),
        "health_grade": analysis.get("health_grade"),
        "total_net_worth_krw": analysis.get("total_net_worth_krw"),
        "investable_cash_krw": analysis.get("investable_cash_krw"),
        "savings_total_krw": analysis.get("savings_total_krw"),
        "safe_asset_ratio_pct": analysis.get("safe_asset_ratio"),
        "asset_type_weights": [
            {"type": x["label"], "pct": x["pct"], "krw": x["amount_krw"]}
            for x in analysis.get("asset_type_breakdown", [])
            if x["amount_krw"] > 0
        ],
        "currency_weights": [
            {"currency": x["label"], "pct": x["pct"]}
            for x in analysis.get("currency_breakdown", [])
        ],
        "sector_weights": [
            {"sector": x["sector"], "pct": x["pct"], "tickers": x["tickers"]}
            for x in analysis.get("sector_breakdown", [])
        ],
        "guardrails": [
            {"title": g["title"], "status": g["label"], "detail": g["detail"]}
            for g in analysis.get("guardrails", [])
        ],
        "stock_buffett_checks": [
            {
                "name": s["name"],
                "ticker": s["ticker"],
                "status": s["label"],
                "roe": s["roe_display"],
                "debt": s["debt_display"],
                "fcf": s["fcf_display"],
                "pe": s["pe_display"],
            }
            for s in analysis.get("stock_checks", [])
        ],
        "dividends": {
            "annual_pre_tax_krw": div.get("annual_pre_tax_krw", 0),
            "annual_after_tax_krw": div.get("annual_after_tax_krw", 0),
            "monthly_avg_after_tax_krw": div.get("monthly_avg_after_tax_krw", 0),
            "current_month_after_tax_krw": div.get("current_month_after_tax_krw", 0),
            "paying_months_count": div.get("paying_months_count", 0),
            "top3_concentration_pct": div.get("top3_concentration_pct", 0),
            "nonzero_months": nonzero_months,
        },
        "upcoming_savings_maturities": [
            m["message"] for m in analysis.get("upcoming_maturities", [])
        ],
        "holding_ex_dividends": [
            h["one_line"] for h in analysis.get("holding_ex_dividends", [])
        ],
        "market_context": {
            "cnn_fear_greed": (analysis.get("market_context") or {}).get("cnn_fear_greed"),
            "fx_thermometer": (analysis.get("market_context") or {}).get("fx_thermometer"),
        },
        "holdings": analysis.get("holdings_brief", []),
    }


def _build_rule_based_prescription(
    analysis: dict[str, Any],
    fallback_reason: str = "",
) -> dict[str, Any]:
    """Generate a beginner-friendly 3-part Korean prescription without external AI calls."""
    strengths: list[str] = []
    weaknesses: list[str] = []
    action_plan: list[str] = []

    holdings = analysis.get("holdings_brief", [])
    guardrails = analysis.get("guardrails", [])
    stock_checks = analysis.get("stock_checks", [])
    dividends = analysis.get("dividends", {})

    # 1. 잘하고 있는 점
    if any(h["asset_type"] == "ISA_ETF" for h in holdings):
        strengths.append("ISA 절세 계좌를 활용해 해외 지수 ETF를 꾸준히 모으고 있어 세금 효율이 좋습니다.")
    if analysis.get("savings_total_krw", 0) > 0:
        strengths.append(
            f"적금({analysis['savings_total_krw']:,}원)과 예수금({analysis['investable_cash_krw']:,}원)으로 "
            f"전체 안전자산 비중 {analysis.get('safe_asset_ratio', 0):.1f}%를 든든하게 지키고 있습니다."
        )
    good_stocks = [s["name"] for s in stock_checks if s["status"] == "good"]
    if good_stocks:
        strengths.append(f"보유 개별주({', '.join(good_stocks)})가 버핏 핵심 재무 기준에서 우량 등급을 기록했습니다.")
    if not strengths:
        strengths.append("자산을 한 곳에 통합해 비중과 현금흐름을 체계적으로 점검하기 시작했습니다.")

    # 2. 가장 주의할 약점 (숨은 ETF/섹터 중복 & 가드레일 & 배당 편중 포함)
    for g in guardrails:
        if g["status"] in ("danger", "warning"):
            weaknesses.append(f"[{g['label']}] {g['detail']}")

    has_sp500_etf = any(
        "S&P" in h["name"].upper() or h["ticker"] in ("VOO", "SPY", "IVV", "360750.KS")
        for h in holdings
    )
    tech_stocks = [
        h["ticker"] or h["name"]
        for h in holdings
        if h["asset_type"] == "US_STOCK" and "tech" in (h.get("sector") or "").lower()
    ]
    if has_sp500_etf and tech_stocks:
        weaknesses.append(
            f"숨은 섹터 중복 주의: S&P500 지수 ETF 안에도 빅테크 비중이 높은데, "
            f"기술주 개별 종목({', '.join(tech_stocks)})을 함께 보유해 실질 IT 노출이 커질 수 있습니다."
        )

    if dividends.get("annual_after_tax_krw", 0) == 0:
        weaknesses.append("현재 보유 자산 기준 확인되는 현금 배당 흐름이 적어 월별 배당 다변화 여지가 있습니다.")
    elif dividends.get("top3_concentration_pct", 0) >= 65.0 or dividends.get("paying_months_count", 0) <= 4:
        weaknesses.append(dividends.get("concentration_note", "배당 지급 월이 일부 분기에 집중되어 있습니다."))

    if not weaknesses:
        weaknesses.append("현재 가드레일 위반은 없으나, 시장 급등 시 단일 종목 비중이 15%를 넘지 않도록 주기적으로 점검하세요.")

    # 3. 앞으로 채워야 할 자산 및 배당 현금흐름 방향
    investable_cash = analysis.get("investable_cash_krw", 0)
    if analysis.get("upcoming_maturities"):
        action_plan.append(
            "만기가 다가오는 적금은 절대 중도해지하지 말고, 만기 수령 후 3개월 분할로 코어 ETF·배당 자산에 나눠 투입하세요."
        )
    if investable_cash > 0:
        action_plan.append(
            f"즉시 투자 가능한 예수금({investable_cash:,}원) 범위 안에서 비기술 섹터(필수소비재·헬스케어)나 "
            "분기가 다른 배당 ETF(예: SCHD)를 분할 매수해 현금흐름을 고르게 넓혀보세요."
        )
    else:
        action_plan.append("향후 저평가 기회에 대응할 수 있도록 신규 저축분 일부를 예수금(최소 5% 이상)으로 먼저 채워두세요.")

    if dividends.get("monthly_avg_after_tax_krw", 0) > 0:
        action_plan.append(
            f"현재 세후 월평균 예상 배당금은 약 {dividends['monthly_avg_after_tax_krw']:,}원입니다. "
            "ISA 계좌 내 배당·지수 ETF 비중을 늘리면 절세 효과를 키울 수 있습니다."
        )

    return {
        "strengths": strengths[:3],
        "weaknesses": weaknesses[:3],
        "action_plan": action_plan[:3],
        "is_ai_generated": False,
        "source_type": "rule_fallback",
        "source_label": "규칙 기반 분석 (폴백)",
        "model_used": "rule-engine",
        "fallback_reason": fallback_reason,
    }


def _parse_json_object(text: str) -> dict[str, Any] | None:
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _normalize_bullets(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()][:3]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def generate_portfolio_prescription(analysis: dict[str, Any]) -> dict[str, Any]:
    """Generate a 3-part beginner-friendly Korean portfolio prescription via Gemini API."""
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    if not api_key or api_key == "your_gemini_api_key_here":
        return _build_rule_based_prescription(
            analysis,
            fallback_reason="GEMINI_API_KEY 미설정 (.env에 키를 입력하면 Gemini AI 분석으로 전환됩니다)",
        )

    prompt_payload = _build_compact_prompt_payload(analysis)
    system_instruction = (
        "당신은 워렌 버핏 스타일의 친절한 개인 AI 펀드매니저입니다. "
        "주식 입문자도 쉽게 이해할 수 있는 부드럽고 명확한 한국어로 답하세요. "
        "어려운 금융 전문용어는 쉽게 풀어 설명하고, 적금 중도해지를 통한 주식 매수는 절대 추천하지 마세요. "
        "반드시 JSON 객체 하나만 출력하세요."
    )
    user_prompt = (
        "아래 포트폴리오 정밀 분석 JSON을 검토해 3단 처방전을 JSON으로 작성해 주세요.\n"
        "필수 JSON 키:\n"
        '- "strengths": 잘하고 있는 점 2~3개 (한국어 문자열 배열, 각 1문장)\n'
        '- "weaknesses": 가장 주의할 약점 2~3개 (숨은 ETF/섹터 중복, 가드레일 경고, 월별 배당 편중 포함, 한국어 문자열 배열)\n'
        '- "action_plan": 앞으로 채워야 할 자산 및 배당 현금흐름 방향 2~3개 (적금 해지 절대 금지, 예수금 기준 조언, 한국어 문자열 배열)\n\n'
        f"분석 데이터:\n{json.dumps(prompt_payload, ensure_ascii=False)}"
    )

    parsed, used_model, err = _call_gemini_json(
        api_key=api_key,
        preferred_model=model_name,
        system_instruction=system_instruction,
        user_prompt=user_prompt,
        temperature=0.3,
    )
    if not parsed:
        return _build_rule_based_prescription(
            analysis,
            fallback_reason=f"Gemini API 호출 오류로 규칙 기반 대체 ({err or '응답 파싱 실패'})",
        )

    strengths = _normalize_bullets(parsed.get("strengths"))
    weaknesses = _normalize_bullets(parsed.get("weaknesses"))
    action_plan = _normalize_bullets(parsed.get("action_plan"))
    if not (strengths and weaknesses and action_plan):
        return _build_rule_based_prescription(
            analysis,
            fallback_reason="Gemini 응답 항목 누락으로 규칙 기반 분석으로 대체됨",
        )

    return {
        "strengths": strengths,
        "weaknesses": weaknesses,
        "action_plan": action_plan,
        "is_ai_generated": True,
        "source_type": "gemini",
        "source_label": f"Gemini AI 분석 ({used_model})",
        "model_used": used_model,
        "fallback_reason": "",
    }


# ----------------------------------------------------------------------
# Phase 2 Stage 3: News Value-Trap Verification & Beginner 3-Line Summary
# ----------------------------------------------------------------------


def _build_rule_based_value_trap_check(
    candidate: dict[str, Any],
    news_items: list[dict[str, str]],
    fallback_reason: str = "",
) -> dict[str, Any]:
    """Rule-based fallback when Gemini API key is missing or unavailable."""
    name = candidate.get("name") or candidate.get("ticker", "")
    score = candidate.get("buffett_score", 0)
    roe = candidate.get("roe_pct")
    discount = candidate.get("discount_pct", 0.0)
    div_trap = candidate.get("dividend_trap_status", "SAFE")

    negative_keywords = (
        "bankruptcy",
        "fraud",
        "sec investigation",
        "accounting scandal",
        "delist",
        "default",
        "dividend cut",
    )
    combined_news = " ".join(
        f"{n.get('title', '')} {n.get('summary', '')}".lower() for n in news_items
    )
    severe_news_hit = any(kw in combined_news for kw in negative_keywords)

    if severe_news_hit:
        verdict = "VALUE_TRAP"
        verdict_label = "가치 함정 의심 (제외)"
    elif candidate.get("valuation_code") == "BUY_OPPORTUNITY" and score >= 70:
        verdict = "OPPORTUNITY"
        verdict_label = "일시적 저평가 · 매수 기회"
    else:
        verdict = "WATCH"
        verdict_label = "우량 · 적정 구간 관망"

    roe_text = f"ROE {roe:.1f}%" if roe is not None else "안정적 수익성"
    why_quality = (
        f"버핏 우량 점수 {score}점으로 {roe_text}와 흑자 잉여현금흐름(FCF)을 갖춘 우량 기업입니다."
    )
    if discount >= 8.0:
        why_cheap = f"적정 가치 대비 약 {discount:.1f}% 할인된 가격대이며 52주 고점 대비 눌림목 구간입니다."
    else:
        why_cheap = "현재 주가는 적정 가치 부근으로 급격한 저평가보다는 안정적 분할 접근 구간입니다."

    if severe_news_hit:
        caution = "최근 뉴스에서 회계·법적 리스크 또는 배당 삭감 관련 키워드가 감지되어 진입을 보류합니다."
    elif div_trap == "CAUTION":
        caution = "배당성향이 높은 편이므로 배당 유지력과 실적 발표를 함께 확인하며 소액 분할 접근하세요."
    else:
        caution = "단기 거시 변동성에 흔들리지 않도록 예수금 한도 내에서 2~3회 분할 매수 원칙을 지키세요."

    one_line = (
        f"{name}: {roe_text}·현금흐름 탄탄, 적정가 대비 {discount:+.1f}% 구간"
        if discount >= 0
        else f"{name}: 버핏 점수 {score}점 우량주 (현재 적정가 부근)"
    )

    return {
        "verdict": verdict,
        "verdict_label": verdict_label,
        "is_value_trap": verdict == "VALUE_TRAP",
        "one_line_summary": one_line,
        "why_quality": why_quality,
        "why_cheap": why_cheap,
        "caution": caution,
        "is_ai_generated": False,
        "source_type": "rule_fallback",
        "source_label": "규칙 기반 분석 (폴백)",
        "model_used": "rule-engine",
        "fallback_reason": fallback_reason,
    }


def verify_value_trap_with_ai(
    candidate: dict[str, Any],
    news_items: list[dict[str, str]],
    market_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stage 3: Verify whether a discounted stock is a temporary dip or a value trap via Gemini."""
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    if not api_key or api_key == "your_gemini_api_key_here":
        return _build_rule_based_value_trap_check(
            candidate,
            news_items,
            fallback_reason="GEMINI_API_KEY 미설정",
        )

    compact_candidate = {
        "ticker": candidate.get("ticker"),
        "name": candidate.get("name"),
        "sector": candidate.get("sector"),
        "buffett_score": candidate.get("buffett_score"),
        "roe_pct": candidate.get("roe_pct"),
        "operating_margin_pct": candidate.get("operating_margin_pct"),
        "debt_to_equity_pct": candidate.get("debt_to_equity_pct"),
        "trailing_pe": candidate.get("trailing_pe"),
        "forward_pe": candidate.get("forward_pe"),
        "discount_pct": candidate.get("discount_pct"),
        "drawdown_52w_pct": candidate.get("drawdown_52w_pct"),
        "dividend_yield_pct": candidate.get("dividend_yield_pct"),
        "dividend_trap_note": candidate.get("dividend_trap_note"),
        "account_recommendation": (candidate.get("account_recommendation") or {}).get("badge"),
        "ex_dividend_alert": (candidate.get("ex_dividend_alert") or {}).get("message"),
        "market_context": market_context or {},
        "recent_news": news_items[:5],
    }

    system_instruction = (
        "당신은 워렌 버핏 스타일의 가치투자 애널리스트입니다. "
        "최근 뉴스와 재무 지표를 바탕으로 이 기업이 '일시적 악재로 싸진 매수 기회(OPPORTUNITY)'인지, "
        "'본업 경쟁력 훼손·구조적 침체인 가치 함정(VALUE_TRAP)'인지, '관망(WATCH)'인지 판별하세요. "
        "어려운 금융 용어를 쓰지 말고 주식 입문자가 10초 만에 이해할 쉬운 한국어 JSON만 반환하세요."
    )
    user_prompt = (
        "다음 종목 데이터와 최근 뉴스를 검토해 아래 JSON 스키마로 답하세요:\n"
        '- "verdict": "OPPORTUNITY" | "VALUE_TRAP" | "WATCH" 중 하나\n'
        '- "one_line_summary": 카드에 들어갈 초보자용 1줄 요약 (40자 내외)\n'
        '- "why_quality": 왜 우량한가 (쉬운 한국어 1~2문장)\n'
        '- "why_cheap": 지금 왜 싼가 / 현재 가격대 평가 (쉬운 한국어 1~2문장)\n'
        '- "caution": 투자 전 주의할 점 (쉬운 한국어 1~2문장)\n\n'
        f"종목 정보:\n{json.dumps(compact_candidate, ensure_ascii=False)}"
    )

    parsed, used_model, err = _call_gemini_json(
        api_key=api_key,
        preferred_model=model_name,
        system_instruction=system_instruction,
        user_prompt=user_prompt,
        temperature=0.2,
    )
    if not parsed:
        return _build_rule_based_value_trap_check(
            candidate, news_items, fallback_reason=f"Gemini 호출 오류 ({err or '응답 파싱 실패'})"
        )

    verdict = str(parsed.get("verdict", "WATCH")).strip().upper()
    if verdict not in ("OPPORTUNITY", "VALUE_TRAP", "WATCH"):
        verdict = "WATCH"
    verdict_labels = {
        "OPPORTUNITY": "일시적 악재 · 매수 기회",
        "VALUE_TRAP": "가치 함정 의심 (제외)",
        "WATCH": "우량 · 적정 구간 관망",
    }
    one_line = str(parsed.get("one_line_summary") or "").strip()
    why_quality = str(parsed.get("why_quality") or "").strip()
    why_cheap = str(parsed.get("why_cheap") or "").strip()
    caution = str(parsed.get("caution") or "").strip()
    if not (one_line and why_quality and why_cheap and caution):
        return _build_rule_based_value_trap_check(
            candidate, news_items, fallback_reason="Gemini 응답 항목 누락"
        )

    return {
        "verdict": verdict,
        "verdict_label": verdict_labels[verdict],
        "is_value_trap": verdict == "VALUE_TRAP",
        "one_line_summary": one_line,
        "why_quality": why_quality,
        "why_cheap": why_cheap,
        "caution": caution,
        "is_ai_generated": True,
        "source_type": "gemini",
        "source_label": f"Gemini AI 분석 ({used_model})",
        "model_used": used_model,
        "fallback_reason": "",
    }


# ----------------------------------------------------------------------
# Phase 3: Urgent Intraday Event Cause Analysis & Monthly Self-Diagnosis
# ----------------------------------------------------------------------


def _build_rule_based_urgent_analysis(
    event: dict[str, Any],
    news_items: list[dict[str, str]],
    fallback_reason: str = "",
) -> dict[str, Any]:
    cond = event.get("condition_type", "")
    name = event.get("name") or event.get("ticker", "")
    chg = event.get("change_pct")

    if cond == "SP500_DROP":
        headline = f"S&P500 지수가 장중 {chg:+.2f}% 하락하며 시장 전반의 변동성이 확대되었습니다."
        classification = "거시 급락 · 현금 투입 기회"
        guide = "적금은 건드리지 말고, 보유 예수금 범위에서 코어 ETF·저평가 우량주 분할 매수를 검토하세요."
    elif cond == "TARGET_PRICE":
        headline = f"{name} 주가가 사전에 설정한 저평가 매수 목표 구간에 도달했습니다."
        classification = "목표가 도달 · 분할 매수 검토"
        guide = "예수금 한도와 단일 종목 15% 가드레일 내에서 2~3회 나누어 매수하는 것을 권장합니다."
    elif cond == "BREAKING_NEWS":
        top_title = news_items[0]["title"] if news_items else "주요 실적·속보 감지"
        headline = f"보유 종목 관련 주요 뉴스가 포착되었습니다: {top_title}"
        classification = "주요 속보 · 본업 영향 확인"
        guide = "단기 주가 반응에 즉흥 매매하지 말고, 실적·현금흐름 훼손 여부를 먼저 점검하세요."
    else:
        direction = "급락" if (chg or 0) < 0 else "급등"
        chg_str = f"{chg:+.2f}%" if chg is not None else "변동성 확대"
        headline = f"{name} 주가가 일중 {chg_str} {direction}했습니다."
        classification = "일시적 변동 · 분할 대응" if (chg or 0) < 0 else "단기 급등 · 비중 점검"
        guide = (
            "본업 악재가 없다면 예수금 범위에서 분할 매수 기회를 살피되, 추격·패닉 매매는 피하세요."
            if (chg or 0) < 0
            else "단일 종목 비중이 15%를 넘지 않았는지 확인하고 과열 시 분할 익절을 검토하세요."
        )

    return {
        "headline_cause": headline,
        "classification": classification,
        "action_guide": guide,
        "is_ai_generated": False,
        "source_type": "rule_fallback",
        "source_label": "규칙 기반 분석 (폴백)",
        "model_used": "rule-engine",
        "fallback_reason": fallback_reason,
    }


def analyze_urgent_event_with_ai(
    event: dict[str, Any],
    news_items: list[dict[str, str]],
) -> dict[str, Any]:
    """Stage 2 (Realtime Monitor): Diagnose urgent intraday move using Gemini + recent news."""
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    if not api_key or api_key == "your_gemini_api_key_here":
        return _build_rule_based_urgent_analysis(
            event, news_items, fallback_reason="GEMINI_API_KEY 미설정"
        )

    system_instruction = (
        "당신은 워렌 버핏 스타일의 AI 펀드매니저입니다. "
        "장중 긴급 이벤트의 원인을 뉴스 기반으로 초보자가 5초 만에 이해할 쉬운 한국어 JSON으로 요약하세요. "
        "절대 적금 해지 매수나 패닉 매도를 권하지 마세요."
    )
    user_prompt = (
        "아래 장중 긴급 감지 이벤트와 뉴스를 분석해 JSON으로 답하세요:\n"
        '- "headline_cause": 핵심 원인 1줄 요약 (쉬운 한국어)\n'
        '- "classification": "일시적 변동" | "본업 이슈 점검" | "거시 급락 기회" | "단기 급등 주의" 중 하나\n'
        '- "action_guide": 주식 입문자를 위한 대응 행동 1~2문장 (예수금 분할 원칙, 적금 해지 금지)\n\n'
        f"이벤트:\n{json.dumps(event, ensure_ascii=False)}\n"
        f"최근 뉴스:\n{json.dumps(news_items[:5], ensure_ascii=False)}"
    )

    parsed, used_model, err = _call_gemini_json(
        api_key=api_key,
        preferred_model=model_name,
        system_instruction=system_instruction,
        user_prompt=user_prompt,
        temperature=0.2,
    )
    if not parsed:
        return _build_rule_based_urgent_analysis(
            event, news_items, fallback_reason=f"Gemini 호출 오류 ({err})"
        )

    cause = str(parsed.get("headline_cause") or "").strip()
    cls = str(parsed.get("classification") or "").strip()
    guide = str(parsed.get("action_guide") or "").strip()
    if not (cause and cls and guide):
        return _build_rule_based_urgent_analysis(
            event, news_items, fallback_reason="Gemini 응답 항목 누락"
        )

    return {
        "headline_cause": cause,
        "classification": cls,
        "action_guide": guide,
        "is_ai_generated": True,
        "source_type": "gemini",
        "source_label": f"Gemini AI 분석 ({used_model})",
        "model_used": used_model,
        "fallback_reason": "",
    }


def _sanitize_proposed_params(
    raw_params: dict[str, Any] | None,
    current_params: dict[str, Any],
) -> dict[str, Any]:
    """Clamp AI-proposed strategy parameters to safe bounds without touching fixed guardrails."""
    cur_weights = dict(
        current_params.get(
            "weights",
            {"roe": 30, "fcf": 20, "operating_margin": 20, "growth": 15, "debt": 15},
        )
    )
    raw = raw_params if isinstance(raw_params, dict) else {}

    try:
        min_score = int(round(float(raw.get("min_buffett_score", current_params.get("min_buffett_score", 70)))))
    except (TypeError, ValueError):
        min_score = int(current_params.get("min_buffett_score", 70))
    min_score = max(60, min(85, min_score))

    try:
        min_disc = float(raw.get("min_discount_rate", current_params.get("min_discount_rate", 0.10)))
        if min_disc > 1.0:
            min_disc = min_disc / 100.0
    except (TypeError, ValueError):
        min_disc = float(current_params.get("min_discount_rate", 0.10))
    min_disc = round(max(0.05, min(0.20, min_disc)), 3)

    raw_w = raw.get("weights") if isinstance(raw.get("weights"), dict) else {}
    keys = ("roe", "fcf", "operating_margin", "growth", "debt")
    cleaned_w: dict[str, float] = {}
    for k in keys:
        try:
            v = float(raw_w.get(k, cur_weights.get(k, 20)))
        except (TypeError, ValueError):
            v = float(cur_weights.get(k, 20))
        cleaned_w[k] = max(5.0, min(40.0, v))

    total_w = sum(cleaned_w.values())
    norm_w: dict[str, int] = {}
    running = 0
    for idx, k in enumerate(keys):
        if idx == len(keys) - 1:
            norm_w[k] = max(5, 100 - running)
        else:
            val = int(round((cleaned_w[k] / total_w) * 100.0))
            norm_w[k] = val
            running += val

    return {
        "min_buffett_score": min_score,
        "min_discount_rate": min_disc,
        "min_market_cap_usd": float(current_params.get("min_market_cap_usd", 10_000_000_000)),
        "max_debt_to_equity": float(current_params.get("max_debt_to_equity", 200.0)),
        "weights": norm_w,
    }


def _build_rule_based_evolution_proposal(
    scorecard: dict[str, Any],
    active_strategy: dict[str, Any],
    fallback_reason: str = "",
) -> dict[str, Any]:
    cur_params = active_strategy.get("params") or {}
    win_rate = float(scorecard.get("win_rate_pct") or 0.0)
    avg_alpha = float(scorecard.get("avg_alpha_pct") or 0.0)
    scored_count = int(scorecard.get("scored_count") or 0)

    cur_score = int(cur_params.get("min_buffett_score", 70))
    cur_disc = float(cur_params.get("min_discount_rate", 0.10))
    cur_w = dict(
        cur_params.get(
            "weights",
            {"roe": 30, "fcf": 20, "operating_margin": 20, "growth": 15, "debt": 15},
        )
    )

    if scored_count == 0:
        prop_raw = cur_params
        what_worked = ["아직 채점이 완료된 추천 이력이 쌓이는 단계입니다."]
        what_failed = ["성과 표본이 부족해 급격한 전략 변경은 보류합니다."]
        next_focus = ["1주~1개월 채점 이력이 3건 이상 쌓이면 자가진단을 다시 실행해 보세요."]
        change_summary = "표본 축적 단계로 기존 파라미터를 유지하되 보수적 안전마진을 점검합니다."
    elif win_rate < 60.0 or avg_alpha < 0.0:
        prop_raw = {
            "min_buffett_score": min(80, cur_score + 3),
            "min_discount_rate": min(0.16, round(cur_disc + 0.02, 2)),
            "weights": {
                "roe": cur_w.get("roe", 30),
                "fcf": min(30, cur_w.get("fcf", 20) + 5),
                "operating_margin": cur_w.get("operating_margin", 20),
                "growth": max(10, cur_w.get("growth", 15) - 5),
                "debt": cur_w.get("debt", 15),
            },
        }
        what_worked = ["ROE와 잉여현금흐름(FCF)이 탄탄한 대형 우량주 중심으로 하방 방어가 작동했습니다."]
        what_failed = [
            f"최근 누적 승률 {win_rate:.1f}% · 평균 Alpha {avg_alpha:+.1f}%p로 할인율 안전마진이 다소 부족한 종목에서 부진이 발생했습니다."
        ]
        next_focus = [
            "최소 버핏 통과 점수와 저평가 할인율 기준을 소폭 상향하고, FCF 가중치를 높여 가치함정 방어를 강화합니다."
        ]
        change_summary = (
            f"최소 버핏 점수 {cur_score}→{min(80, cur_score + 3)}점, "
            f"할인율 {cur_disc * 100:.0f}%→{min(16, round((cur_disc + 0.02) * 100)):.0f}% 상향 및 FCF 가중치 강화"
        )
    else:
        prop_raw = {
            "min_buffett_score": min(78, cur_score + 2),
            "min_discount_rate": round(cur_disc + 0.01, 2),
            "weights": {
                "roe": cur_w.get("roe", 30),
                "fcf": min(25, cur_w.get("fcf", 20) + 3),
                "operating_margin": cur_w.get("operating_margin", 20),
                "growth": max(10, cur_w.get("growth", 15) - 3),
                "debt": cur_w.get("debt", 15),
            },
        }
        what_worked = [
            f"누적 승률 {win_rate:.1f}% · S&P500 대비 평균 초과수익률(배당 포함) {avg_alpha:+.1f}%p로 버핏 우량주 필터가 유효했습니다."
        ]
        what_failed = [
            "일부 단기 조정 종목은 진입 할인율이 더 넉넉할 때 분할 매수했다면 변동성을 더 줄일 수 있었습니다."
        ]
        next_focus = [
            "현금흐름(FCF) 비중과 진입 안전마진을 미세 상향해 승률 일관성을 높이세요. (고정 가드레일 15%/30%/5% 유지)"
        ]
        change_summary = (
            f"양호한 성과({win_rate:.0f}% 승률) 기반 FCF 가중치 +3p 및 진입 안전마진 미세 보강"
        )

    proposed_params = _sanitize_proposed_params(prop_raw, cur_params)
    return {
        "diagnosis": {
            "what_worked": what_worked,
            "what_failed": what_failed,
            "next_month_focus": next_focus,
        },
        "proposed_params": proposed_params,
        "change_summary": change_summary,
        "is_ai_generated": False,
        "source_type": "rule_fallback",
        "source_label": "규칙 기반 분석 (폴백)",
        "model_used": "rule-engine",
        "fallback_reason": fallback_reason,
    }


def generate_monthly_evolution_proposal(
    scorecard: dict[str, Any],
    active_strategy: dict[str, Any],
) -> dict[str, Any]:
    """Analyze win/loss recommendation history via Gemini and propose a next strategy version."""
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    cur_params = active_strategy.get("params") or {}

    if not api_key or api_key == "your_gemini_api_key_here":
        return _build_rule_based_evolution_proposal(
            scorecard, active_strategy, fallback_reason="GEMINI_API_KEY 미설정"
        )

    system_instruction = (
        "당신은 워렌 버핏 스타일 AI 펀드매니저의 전략 진화 담당 애널리스트입니다. "
        "추천 성적표(배당 포함 총수익률 및 S&P500 대비 Alpha)의 성공·실패 원인을 초보자가 이해하기 쉬운 한국어로 진단하고, "
        "전략 파라미터 개선안을 JSON으로 제안하세요. "
        "고정 안전 가드레일(단일 종목 15%, 단일 섹터 30%, 비상 현금 5%)은 절대 변경 대상이 아닙니다."
    )
    user_prompt = (
        "아래 성적표와 현재 활성 전략 파라미터를 검토해 다음 JSON 스키마로 답하세요:\n"
        '- "what_worked": 잘 맞춘 기준·패턴 2개 (문자열 배열)\n'
        '- "what_failed": 아쉬웠던 점·실패 원인 2개 (문자열 배열)\n'
        '- "next_month_focus": 다음 달 전략 운용 포인트 2개 (문자열 배열)\n'
        '- "change_summary": 파라미터 변경 이유 1줄 요약\n'
        '- "proposed_params": {\n'
        '    "min_buffett_score": 60~85 정수,\n'
        '    "min_discount_rate": 0.05~0.20 소수 (예: 0.12 = 12%),\n'
        '    "weights": {"roe": 정수, "fcf": 정수, "operating_margin": 정수, "growth": 정수, "debt": 정수} (합계 100)\n'
        "  }\n\n"
        f"현재 전략 ({active_strategy.get('version')}):\n{json.dumps(cur_params, ensure_ascii=False)}\n"
        f"추천 성적표:\n{json.dumps(scorecard, ensure_ascii=False)}"
    )

    parsed, used_model, err = _call_gemini_json(
        api_key=api_key,
        preferred_model=model_name,
        system_instruction=system_instruction,
        user_prompt=user_prompt,
        temperature=0.3,
    )
    if not parsed:
        return _build_rule_based_evolution_proposal(
            scorecard, active_strategy, fallback_reason=f"Gemini 호출 오류 ({err})"
        )

    what_worked = _normalize_bullets(parsed.get("what_worked"))
    what_failed = _normalize_bullets(parsed.get("what_failed"))
    next_focus = _normalize_bullets(parsed.get("next_month_focus"))
    change_summary = str(parsed.get("change_summary") or "").strip()
    if not (what_worked and what_failed and next_focus and change_summary):
        return _build_rule_based_evolution_proposal(
            scorecard, active_strategy, fallback_reason="Gemini 응답 항목 누락"
        )

    proposed_params = _sanitize_proposed_params(parsed.get("proposed_params"), cur_params)
    return {
        "diagnosis": {
            "what_worked": what_worked,
            "what_failed": what_failed,
            "next_month_focus": next_focus,
        },
        "proposed_params": proposed_params,
        "change_summary": change_summary,
        "is_ai_generated": True,
        "source_type": "gemini",
        "source_label": f"Gemini AI 분석 ({used_model})",
        "model_used": used_model,
        "fallback_reason": "",
    }
