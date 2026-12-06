"""Discord 2-channel Webhook notifier (#정기-브리핑, #긴급-타이밍) with rich Embed cards."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import requests
from dotenv import load_dotenv

CHANNEL_ENV_KEYS = {
    "daily": "DISCORD_WEBHOOK_DAILY",
    "urgent": "DISCORD_WEBHOOK_URGENT",
}

CHANNEL_DISPLAY_NAMES = {
    "daily": "#정기-브리핑",
    "urgent": "#긴급-타이밍",
}

COLOR_TOSS_BLUE = 0x3182F6
COLOR_URGENT_CORAL = 0xF04452


def get_webhook_status() -> dict[str, bool]:
    """Return whether each Discord channel webhook URL is configured in .env."""
    load_dotenv(override=True)
    return {
        channel: bool(os.getenv(env_key, "").strip())
        for channel, env_key in CHANNEL_ENV_KEYS.items()
    }


def _get_webhook_url(channel: str) -> tuple[str, str]:
    load_dotenv(override=True)
    if channel not in CHANNEL_ENV_KEYS:
        raise ValueError(f"알 수 없는 디스코드 채널입니다: {channel}")
    env_key = CHANNEL_ENV_KEYS[channel]
    url = os.getenv(env_key, "").strip()
    return env_key, url


def _format_krw(value: float | int) -> str:
    return f"₩{round(value):,}"


def build_daily_test_payload(summary: dict[str, Any]) -> dict[str, Any]:
    """Build a polished Discord Embed payload for #정기-브리핑 test."""
    net_worth = _format_krw(summary.get("total_net_worth_krw", 0))
    investable_cash = _format_krw(summary.get("investable_cash_krw", 0))
    savings_total = _format_krw(summary.get("savings_total_krw", 0))
    safe_ratio = summary.get("safe_asset_ratio", 0.0)
    regime_label = summary.get("regime", {}).get("label", "중립 (표준)")

    alloc_lines = []
    for alloc in summary.get("allocations", []):
        gap = alloc.get("gap_pct", 0.0)
        gap_sign = "+" if gap > 0 else ""
        alloc_lines.append(
            f"• **{alloc['label']}**: {alloc['actual_pct']:.1f}% "
            f"(목표 {alloc['target_pct']:.0f}%, {gap_sign}{gap:.1f}%p)"
        )
    alloc_text = "\n".join(alloc_lines) if alloc_lines else "등록된 자산이 없습니다."

    action_lines = [
        f"{idx}. [{act['tag']}] {act['text']}"
        for idx, act in enumerate(summary.get("today_actions", []), start=1)
    ]
    actions_text = "\n".join(action_lines) if action_lines else "현재 특이사항이 없습니다."

    fields: list[dict[str, Any]] = [
        {"name": "총 순자산", "value": f"**{net_worth}**", "inline": True},
        {"name": "즉시 투자 가능 (예수금)", "value": f"**{investable_cash}**", "inline": True},
        {"name": "전체 안전자산 비중", "value": f"**{safe_ratio:.1f}%** (적금 {savings_total})", "inline": True},
        {"name": "현재 시장 국면", "value": f"`{regime_label}` (Phase 1 테스트)", "inline": False},
        {"name": "자산 비중 vs 목표 비중", "value": alloc_text, "inline": False},
        {"name": "오늘의 추천 액션", "value": actions_text, "inline": False},
    ]

    maturities = summary.get("upcoming_maturities", [])
    if maturities:
        mat_text = "\n".join(f"• {m['message']}" for m in maturities)
        fields.append({"name": "🔔 적금 만기 예정 알림", "value": mat_text, "inline": False})

    return {
        "username": "AI 펀드매니저 · 정기 브리핑",
        "embeds": [
            {
                "title": "📊 [연결 테스트] 오늘의 AI 펀드매니저 정기 브리핑",
                "description": (
                    "디스코드 `#정기-브리핑` 채널이 정상적으로 연결되었습니다.\n"
                    "실제 운영 시 미국 증시(NYSE) 개장일에 맞춰 매일 자동 발송됩니다."
                ),
                "color": COLOR_TOSS_BLUE,
                "fields": fields,
                "footer": {
                    "text": "Buffett-Style AI Fund Manager · Phase 1 테스트 | 자동 주문 없음 · 투자 참고용"
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def build_urgent_test_payload(summary: dict[str, Any]) -> dict[str, Any]:
    """Build a polished Discord Embed payload for #긴급-타이밍 test."""
    investable_cash = summary.get("investable_cash_krw", 0)
    sample_buy_krw = round(investable_cash * 0.25) if investable_cash > 0 else 0
    sample_buy_str = (
        f"예수금 기준 약 **{_format_krw(sample_buy_krw)}** (예수금의 25%)"
        if sample_buy_krw > 0
        else "예수금 등록 후 자동 계산"
    )

    return {
        "username": "AI 펀드매니저 · 긴급 타이밍",
        "embeds": [
            {
                "title": "🚨 [연결 테스트] 우량주 급락 · 매수 타이밍 감지 예시",
                "description": (
                    "디스코드 `#긴급-타이밍` 채널이 정상적으로 연결되었습니다.\n"
                    "장중 ±4% 이상 급등락, 목표가 도달, S&P500 -2% 급락 시에만 선별 발송됩니다."
                ),
                "color": COLOR_URGENT_CORAL,
                "fields": [
                    {"name": "예시 포착 종목", "value": "**MSFT (마이크로소프트)**", "inline": True},
                    {"name": "감지 조건", "value": "일중 **-4.3%** 하락 · 목표가 근접", "inline": True},
                    {"name": "버핏 우량 점수", "value": "**86 / 100점** (예시)", "inline": True},
                    {
                        "name": "AI 가치함정 3줄 검증 (샘플)",
                        "value": (
                            "• **왜 우량한가:** 클라우드·기업용 소프트웨어 기반의 안정적 현금흐름\n"
                            "• **지금 왜 싼가:** 거시 금리 변동에 따른 단기 기술주 동반 조정\n"
                            "• **주의할 점:** 단기 변동성 지속 가능성 → 분할 매수 원칙 준수"
                        ),
                        "inline": False,
                    },
                    {
                        "name": "내 예수금 기준 참고 매수액",
                        "value": f"{sample_buy_str}\n*(적금은 중도해지 추천 대상에서 원천 제외됩니다)*",
                        "inline": False,
                    },
                ],
                "footer": {
                    "text": "동일 종목 최소 4시간 중복 쿨타임 적용 | 자동 매매 없음 · 투자 최종 판단은 본인 책임"
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def send_webhook(url: str, payload: dict[str, Any], timeout: int = 10) -> tuple[bool, str]:
    """Post a JSON payload to a Discord Webhook URL with safe error handling."""
    if not url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
        return (
            False,
            "올바른 Discord Webhook URL 형식이 아닙니다. (https://discord.com/api/webhooks/... 형태인지 확인해 주세요.)",
        )

    try:
        response = requests.post(url, json=payload, timeout=timeout)
    except requests.Timeout:
        return False, "디스코드 서버 응답 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요."
    except requests.RequestException as exc:
        return False, f"네트워크 오류로 전송에 실패했습니다: {exc}"

    if 200 <= response.status_code < 300:
        return True, "전송 성공"

    detail = response.text[:160].strip() if response.text else f"HTTP {response.status_code}"
    return False, f"디스코드 웹훅 오류 (HTTP {response.status_code}): {detail}"


def send_test_notification(channel: str, summary: dict[str, Any]) -> dict[str, Any]:
    """Send a formatted test Embed to either 'daily' or 'urgent' Discord channel."""
    if channel not in CHANNEL_ENV_KEYS:
        return {
            "ok": False,
            "channel": channel,
            "message": "지원하지 않는 채널입니다. ('daily' 또는 'urgent'만 가능)",
        }

    env_key, url = _get_webhook_url(channel)
    display_name = CHANNEL_DISPLAY_NAMES[channel]

    if not url:
        return {
            "ok": False,
            "channel": channel,
            "message": (
                f"{display_name} 웹훅이 아직 설정되지 않았습니다. "
                f"프로젝트 루트의 .env 파일에 {env_key} 값을 입력한 뒤 다시 눌러 주세요."
            ),
        }

    payload = (
        build_daily_test_payload(summary)
        if channel == "daily"
        else build_urgent_test_payload(summary)
    )
    ok, detail = send_webhook(url, payload)
    if ok:
        return {
            "ok": True,
            "channel": channel,
            "message": f"{display_name} 채널로 테스트 임베드 카드를 발송했습니다! 디스코드를 확인해 보세요.",
        }
    return {
        "ok": False,
        "channel": channel,
        "message": f"{display_name} 발송 실패: {detail}",
    }


def _truncate(text: str, max_len: int = 980) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def build_diagnosis_report_payload(diagnosis: dict[str, Any]) -> dict[str, Any]:
    """Build a Discord Embed payload for Phase 1.5 portfolio diagnosis + dividend summary."""
    analysis = diagnosis.get("analysis") or {}
    ai_report = diagnosis.get("ai_report") or {}
    dividends = analysis.get("dividends") or {}

    score = diagnosis.get("health_score", analysis.get("health_score", 0))
    grade = diagnosis.get("health_grade", analysis.get("health_grade", "보통"))
    fx_rate = diagnosis.get("usd_krw_rate", analysis.get("usd_krw_rate", 1400.0))

    cur_month = dividends.get("current_month", "")
    cur_month_after = _format_krw(dividends.get("current_month_after_tax_krw", 0))
    monthly_avg_after = _format_krw(dividends.get("monthly_avg_after_tax_krw", 0))
    annual_pre = _format_krw(dividends.get("annual_pre_tax_krw", 0))
    annual_after = _format_krw(dividends.get("annual_after_tax_krw", 0))

    status_emoji = {"good": "🟢", "warning": "🟡", "danger": "🔴"}
    guardrail_lines = [
        f"{status_emoji.get(g.get('status', 'warning'), '⚪')} **{g['title']}**: {g['label']} ({g['value_text']})"
        for g in analysis.get("guardrails", [])
    ]
    guardrail_text = "\n".join(guardrail_lines) if guardrail_lines else "가드레일 데이터 없음"

    def _bullets(items: list[str]) -> str:
        if not items:
            return "• 내용 없음"
        return _truncate("\n".join(f"• {line}" for line in items), 950)

    is_ai = bool(ai_report.get("is_ai_generated", False))
    source_label = ai_report.get("source_label") or (
        "Gemini AI 분석" if is_ai else "규칙 기반 분석 (폴백)"
    )
    source_tag = f"✨ {source_label}" if is_ai else f"⚙️ {source_label}"

    embed_color = COLOR_TOSS_BLUE if score >= 60 else COLOR_URGENT_CORAL

    fields: list[dict[str, Any]] = [
        {"name": "종합 건강 점수", "value": f"**{score} / 100점** (`{grade}`)", "inline": True},
        {
            "name": f"{cur_month}월 예상 배당금 (세후)" if cur_month else "이번 달 예상 배당금 (세후)",
            "value": f"**{cur_month_after}**",
            "inline": True,
        },
        {"name": "월평균 예상 배당금 (세후)", "value": f"**{monthly_avg_after}**", "inline": True},
        {
            "name": "연간 예상 배당금 (세전 / 세후)",
            "value": f"세전 {annual_pre} → **세후 {annual_after}** *(미국 15% 차감 · ISA 절세 구분)*",
            "inline": False,
        },
        {"name": "가드레일 신호등", "value": guardrail_text, "inline": False},
        {"name": "① 잘하고 있는 점", "value": _bullets(ai_report.get("strengths", [])), "inline": False},
        {"name": "② 가장 주의할 약점", "value": _bullets(ai_report.get("weaknesses", [])), "inline": False},
        {"name": "③ 앞으로의 자산·배당 방향", "value": _bullets(ai_report.get("action_plan", [])), "inline": False},
    ]

    return {
        "username": "AI 펀드매니저 · 포트폴리오 진단서",
        "embeds": [
            {
                "title": "🩺 내 포트폴리오 정밀 진단서 & 배당 요약",
                "description": (
                    f"총 순자산 **{_format_krw(analysis.get('total_net_worth_krw', 0))}** · "
                    f"적용 환율 `1 USD = {fx_rate:,.2f}원`\n"
                    f"*{source_tag}*"
                ),
                "color": embed_color,
                "fields": fields,
                "footer": {
                    "text": f"생성 방식: {source_label} | 적금 중도해지 추천 금지 · 투자 참고용"
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def send_diagnosis_report(diagnosis: dict[str, Any]) -> dict[str, Any]:
    """Send the portfolio diagnosis summary Embed to #정기-브리핑 (DISCORD_WEBHOOK_DAILY)."""
    env_key, url = _get_webhook_url("daily")
    display_name = CHANNEL_DISPLAY_NAMES["daily"]
    if not url:
        return {
            "ok": False,
            "channel": "daily",
            "message": (
                f"{display_name} 웹훅이 아직 설정되지 않았습니다. "
                f".env 파일에 {env_key} 값을 입력한 뒤 다시 눌러 주세요."
            ),
        }

    payload = build_diagnosis_report_payload(diagnosis)
    ok, detail = send_webhook(url, payload)
    if ok:
        return {
            "ok": True,
            "channel": "daily",
            "message": f"{display_name} 채널로 포트폴리오 진단서와 배당 요약을 발송했습니다!",
        }
    return {
        "ok": False,
        "channel": "daily",
        "message": f"{display_name} 발송 실패: {detail}",
    }


def build_daily_briefing_payload(
    *,
    market_date: str,
    regime: dict[str, Any],
    summary: dict[str, Any],
    screener_results: dict[str, Any],
) -> dict[str, Any]:
    """Build the full Phase 2 NYSE open-day #정기-브리핑 Discord Embed payload."""
    macro = regime.get("macro") or {}
    vix = macro.get("vix")
    vs_ma200 = macro.get("sp500_vs_ma200_pct")
    us10y = macro.get("us10y_yield")

    macro_parts = []
    if vix is not None:
        macro_parts.append(f"VIX `{vix:.1f}`")
    if vs_ma200 is not None:
        macro_parts.append(f"S&P500 200일선 `{vs_ma200:+.1f}%`")
    if us10y is not None:
        macro_parts.append(f"미10년물 `{us10y:.2f}%`")
    macro_line = " · ".join(macro_parts) if macro_parts else "거시 지표 기본값 적용"

    regime_lines = [f"**{regime.get('label', '중립 (표준)')}**", macro_line]
    cnn = regime.get("cnn_fear_greed")
    if isinstance(cnn, dict) and cnn.get("score") is not None:
        regime_lines.append(
            f"🧭 CNN 공포·탐욕: **{round(float(cnn['score']))}점 ({cnn.get('rating_ko', '')})**"
        )
    fx_thermo = regime.get("fx_thermometer")
    if isinstance(fx_thermo, dict) and fx_thermo.get("one_line"):
        regime_lines.append(f"🌡️ 환율 온도계: {fx_thermo['one_line']}")
    regime_field_value = "\n".join(regime_lines)

    alloc_lines = []
    for alloc in summary.get("allocations", []):
        gap = alloc.get("gap_pct", 0.0)
        alloc_lines.append(
            f"• **{alloc['label']}**: {alloc['actual_pct']:.1f}% "
            f"(목표 {alloc['target_pct']:.0f}%, {gap:+.1f}%p)"
        )
    alloc_text = "\n".join(alloc_lines) if alloc_lines else "등록된 자산 없음"

    # 보유 종목 주의/익절 신호 + 보유 종목 배당락일 D-7 이내 한 줄 요약
    signals = screener_results.get("holding_signals") or []
    holding_ex_divs = screener_results.get("holding_ex_dividends") or []
    signal_lines = [
        f"• **{s['name']}({s['ticker']})** — {s['signal']} ({s['detail']})" for s in signals[:4]
    ]
    if not signal_lines:
        signal_lines.append("• 현재 과열·익절 주의 신호가 발생한 보유 종목이 없습니다.")
    if holding_ex_divs:
        ex_summary = " · ".join(h["one_line"] for h in holding_ex_divs[:4])
        signal_lines.append(f"🔔 **보유 종목 배당락일(D-7 이내):** {ex_summary}")
    else:
        signal_lines.append("• 보유 종목 중 D-7 이내 예정된 배당락일이 없습니다.")
    signal_text = "\n".join(signal_lines)

    # 오늘의 저평가 우량주 Top 3 (계좌 절세 배치 + D-7 배당락일 + 예수금 기준 매수액)
    candidates = screener_results.get("candidates") or []
    is_cash_shortfall = bool(summary.get("emergency_cash_shortfall", False))
    top3_lines = []
    for idx, c in enumerate(candidates[:3], start=1):
        acct_badge = (c.get("account_recommendation") or {}).get("badge", "토스증권 추천")
        rec_buy = 0 if is_cash_shortfall else int(c.get("recommended_buy_krw") or 0)
        if is_cash_shortfall:
            buy_str = "추천 매수액 **0원 (비상 현금 우선 확보)**"
        elif rec_buy > 0:
            buy_str = f"추천 매수액 **{_format_krw(rec_buy)}**"
        else:
            buy_str = "예수금 등록 시 산출"
        ex_alert = c.get("ex_dividend_alert")
        ex_str = f" | 🔔 {ex_alert['badge']} ({ex_alert['ex_dividend_date']})" if ex_alert else ""
        one_line = (c.get("ai_check") or {}).get("one_line_summary") or ""
        top3_lines.append(
            f"**{idx}. {c['name']} ({c['ticker']})** — 버핏 `{c['buffett_score']}점` · "
            f"할인 `{c['discount_pct']:+.1f}%` · `{acct_badge}`{ex_str}\n"
            f"   ↳ {buy_str} · {one_line}"
        )
    top3_text = (
        _truncate("\n".join(top3_lines), 980)
        if top3_lines
        else "오늘은 3단계 기준을 통과한 저평가 우량주 후보가 없습니다. 코어 ETF 적립 원칙을 유지하세요."
    )

    # 고배당/코어 ETF 절세 배치 1줄 팁
    etf_picks = screener_results.get("etf_picks") or []
    isa_etfs = [
        f"{e['ticker']}({e['account_recommendation']['badge']})"
        for e in etf_picks[:3]
    ]
    etf_tip = " · ".join(isa_etfs) if isa_etfs else "VOO · SCHD(ISA) · SGOV"

    is_ai = bool(screener_results.get("is_ai_generated", False))
    source_label = screener_results.get("source_label") or (
        "Gemini AI 분석" if is_ai else "규칙 기반 분석 (폴백)"
    )
    source_tag = f"✨ {source_label}" if is_ai else f"⚙️ {source_label}"

    fields: list[dict[str, Any]] = [
        {
            "name": "오늘의 시장 국면 & 목표비중",
            "value": regime_field_value,
            "inline": False,
        },
        {
            "name": "총 순자산",
            "value": f"**{_format_krw(summary.get('total_net_worth_krw', 0))}**",
            "inline": True,
        },
        {
            "name": "즉시 투자 가능 (예수금)",
            "value": f"**{_format_krw(summary.get('investable_cash_krw', 0))}**",
            "inline": True,
        },
        {
            "name": "전체 안전자산 비중",
            "value": f"**{summary.get('safe_asset_ratio', 0.0):.1f}%**",
            "inline": True,
        },
        {"name": "내 자산 비중 vs 목표 비중", "value": alloc_text, "inline": False},
        {"name": "보유 종목 주의 · 익절 신호", "value": signal_text, "inline": False},
        {"name": "🎯 오늘의 저평가 우량주 Top 3 (예수금 기준)", "value": top3_text, "inline": False},
        {"name": "🏦 코어 · 방어 ETF 계좌 배치 참고", "value": etf_tip, "inline": False},
    ]

    maturities = summary.get("upcoming_maturities") or []
    if maturities:
        mat_text = "\n".join(f"• {m['message']}" for m in maturities)
        fields.append({"name": "🔔 적금 만기 예정 알림", "value": mat_text, "inline": False})

    strategy_ver = screener_results.get("strategy_version") or summary.get("strategy_version") or "v1.0"
    return {
        "username": "AI 펀드매니저 · 개장일 정기 브리핑",
        "embeds": [
            {
                "title": f"📈 [{market_date}] 미국 증시 개장일 AI 정기 브리핑",
                "description": (
                    f"{regime.get('summary', '')}\n"
                    f"*전략 {strategy_ver} · {source_tag}*"
                ),
                "color": COLOR_TOSS_BLUE,
                "fields": fields,
                "footer": {
                    "text": f"활성 전략: {strategy_ver} | 생성 방식: {source_label} | 적금 중도해지 추천 금지"
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def send_daily_briefing(
    *,
    market_date: str,
    regime: dict[str, Any],
    summary: dict[str, Any],
    screener_results: dict[str, Any],
) -> dict[str, Any]:
    """Send the NYSE open-day regular briefing Embed to #정기-브리핑."""
    env_key, url = _get_webhook_url("daily")
    display_name = CHANNEL_DISPLAY_NAMES["daily"]
    if not url:
        return {
            "ok": False,
            "channel": "daily",
            "message": (
                f"{display_name} 웹훅이 아직 설정되지 않았습니다. "
                f".env 파일에 {env_key} 값을 입력해 주세요."
            ),
        }

    payload = build_daily_briefing_payload(
        market_date=market_date,
        regime=regime,
        summary=summary,
        screener_results=screener_results,
    )
    ok, detail = send_webhook(url, payload)
    if ok:
        return {
            "ok": True,
            "channel": "daily",
            "message": f"{display_name} 채널로 {market_date} 정기 브리핑을 발송했습니다!",
        }
    return {
        "ok": False,
        "channel": "daily",
        "message": f"{display_name} 발송 실패: {detail}",
    }


def build_urgent_monitor_payload(
    *,
    events: list[dict[str, Any]],
    filtered_ex_div: list[dict[str, Any]],
    summary: dict[str, Any],
    checked_count: int,
    sp500_change_pct: float | None = None,
    is_manual: bool = False,
) -> dict[str, Any]:
    """Build real Phase 3 #긴급-타이밍 Discord Embed payload (no Phase 1 test text)."""
    investable_cash = _format_krw(summary.get("investable_cash_krw", 0))
    sp_text = f"{sp500_change_pct:+.2f}%" if sp500_change_pct is not None else "데이터 없음"

    if not events:
        fields: list[dict[str, Any]] = [
            {"name": "점검 대상", "value": f"보유·관심 종목 **{checked_count}종** + S&P500", "inline": True},
            {"name": "S&P500 일중 변동", "value": f"**{sp_text}**", "inline": True},
            {"name": "즉시 투자 가능 (예수금)", "value": f"**{investable_cash}**", "inline": True},
        ]
        if filtered_ex_div:
            ex_lines = "\n".join(
                f"• **{f['name']}({f['ticker']})** {f['change_pct']:+.2f}% — 배당락일({f['ex_dividend_date']}) 자연 하락으로 긴급 알림 제외"
                for f in filtered_ex_div[:5]
            )
            fields.append({"name": "🔔 배당락일 오작동 방지 필터링", "value": ex_lines, "inline": False})

        return {
            "username": "AI 펀드매니저 · 긴급 타이밍 감시",
            "embeds": [
                {
                    "title": "✅ [실시간 감시 점검] 현재 장중 긴급 특이사항 없음",
                    "description": (
                        "보유 종목과 관심 우량주에 ±4% 급등락, 목표가 도달, S&P500 -2% 급락, "
                        "주요 속보 등 긴급 조건이 감지되지 않았습니다.\n"
                        "*1차 무료 파이썬 규칙 점검 완료 (AI 불필요 호출 절감)*"
                    ),
                    "color": COLOR_TOSS_BLUE,
                    "fields": fields,
                    "footer": {
                        "text": "2단계 하이브리드 감시 · 동일 종목 4시간 쿨타임 적용 | 자동 주문 없음"
                    },
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ],
        }

    # 긴급 이벤트 발생 시
    any_ai = any((ev.get("ai_analysis") or {}).get("is_ai_generated") for ev in events)
    source_label = next(
        (
            ev["ai_analysis"]["source_label"]
            for ev in events
            if (ev.get("ai_analysis") or {}).get("source_label")
        ),
        "규칙 기반 분석 (폴백)",
    )
    source_tag = f"✨ {source_label}" if any_ai else f"⚙️ {source_label}"

    fields = []
    for ev in events[:5]:
        ai = ev.get("ai_analysis") or {}
        chg_str = f" ({ev['change_pct']:+.2f}%)" if ev.get("change_pct") is not None else ""
        price_str = f" · 현재가 ${ev['current_price']:,.2f}" if ev.get("current_price") else ""
        val = (
            f"**감지:** {ev.get('condition_label', ev.get('condition_type'))}{chg_str}{price_str}\n"
            f"**원인:** {ai.get('headline_cause', '')}\n"
            f"**판단:** `{ai.get('classification', '')}`\n"
            f"**대응:** {ai.get('action_guide', '')}"
        )
        fields.append(
            {
                "name": f"🚨 {ev.get('name', ev['ticker'])} ({ev['ticker']})",
                "value": _truncate(val, 950),
                "inline": False,
            }
        )

    if filtered_ex_div:
        ex_lines = "\n".join(
            f"• {f['name']}({f['ticker']}) {f['change_pct']:+.2f}% (배당락일 자연 하락 참고)"
            for f in filtered_ex_div[:3]
        )
        fields.append({"name": "🔔 배당락일 자연 하락 제외", "value": ex_lines, "inline": False})

    cash_note = (
        f"**0원 (비상 안전자산 5% 미만 — 현금 우선 확보)**"
        if summary.get("emergency_cash_shortfall")
        else f"**{investable_cash}** *(적금 중도해지 추천 금지)*"
    )
    fields.append({"name": "내 즉시 매수 가능 예수금", "value": cash_note, "inline": False})

    prefix = "[수동 감시] " if is_manual else ""
    return {
        "username": "AI 펀드매니저 · 긴급 타이밍 감시",
        "embeds": [
            {
                "title": f"🚨 {prefix}장중 긴급 타이밍 {len(events)}건 감지",
                "description": (
                    f"S&P500 `{sp_text}` · 감시 대상 {checked_count}종 중 긴급 조건 포착\n"
                    f"*{source_tag}*"
                ),
                "color": COLOR_URGENT_CORAL,
                "fields": fields,
                "footer": {
                    "text": f"생성 방식: {source_label} | 동일 종목 4시간 쿨타임 적용 · 자동 주문 없음"
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def send_urgent_monitor_report(
    *,
    events: list[dict[str, Any]],
    filtered_ex_div: list[dict[str, Any]],
    summary: dict[str, Any],
    checked_count: int,
    sp500_change_pct: float | None = None,
    is_manual: bool = False,
) -> dict[str, Any]:
    """Dispatch real Phase 3 urgent monitor Embed to #긴급-타이밍 (DISCORD_WEBHOOK_URGENT)."""
    env_key, url = _get_webhook_url("urgent")
    display_name = CHANNEL_DISPLAY_NAMES["urgent"]
    if not url:
        return {
            "ok": False,
            "channel": "urgent",
            "message": (
                f"{display_name} 웹훅이 아직 설정되지 않았습니다. "
                f".env 파일에 {env_key} 값을 입력해 주세요."
            ),
        }

    payload = build_urgent_monitor_payload(
        events=events,
        filtered_ex_div=filtered_ex_div,
        summary=summary,
        checked_count=checked_count,
        sp500_change_pct=sp500_change_pct,
        is_manual=is_manual,
    )
    ok, detail = send_webhook(url, payload)
    if ok:
        if events:
            msg = f"{display_name} 채널로 긴급 타이밍 {len(events)}건을 발송했습니다!"
        else:
            msg = f"{display_name} 채널로 실시간 점검 완료(특이사항 없음) 리포트를 발송했습니다!"
        return {"ok": True, "channel": "urgent", "message": msg}
    return {"ok": False, "channel": "urgent", "message": f"{display_name} 발송 실패: {detail}"}


def build_evolution_review_payload(
    *,
    score_result: dict[str, Any],
    scorecard: dict[str, Any],
    active_version: str,
    proposed: dict[str, Any] | None = None,
    diff_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build Discord #정기-브리핑 Embed for weekly scoring & monthly AI self-diagnosis."""
    win_rate = scorecard.get("win_rate_pct", 0.0)
    scored_count = scorecard.get("scored_count", 0)
    avg_ret = scorecard.get("avg_total_return_pct", 0.0)
    avg_alpha = scorecard.get("avg_alpha_pct", 0.0)
    updated_cnt = score_result.get("updated_count", 0)

    fields: list[dict[str, Any]] = [
        {"name": "누적 추천 승률", "value": f"**{win_rate:.1f}%** ({scored_count}건 채점)", "inline": True},
        {"name": "평균 총수익률 (배당 포함)", "value": f"**{avg_ret:+.2f}%**", "inline": True},
        {"name": "S&P500 대비 평균 Alpha", "value": f"**{avg_alpha:+.2f}%p**", "inline": True},
    ]

    if proposed is not None:
        rep = proposed.get("diagnosis_report") or {}
        diag = rep.get("diagnosis") or {}
        is_ai = bool(rep.get("is_ai_generated", False))
        source_label = rep.get("source_label") or (
            "Gemini AI 분석" if is_ai else "규칙 기반 분석 (폴백)"
        )
        source_tag = f"✨ {source_label}" if is_ai else f"⚙️ {source_label}"

        def _fmt_lines(items: list[str]) -> str:
            return _truncate("\n".join(f"• {x}" for x in items), 900) if items else "• 내용 없음"

        fields.append(
            {
                "name": f"🧬 전략 개선안 제안 ({active_version} → {proposed['version']})",
                "value": (
                    f"{proposed.get('change_summary', '')}\n"
                    "*자동 적용되지 않으며, 웹 `[AI 진화 · 복기]` 탭에서 `[적용하기]`를 눌러야 활성화됩니다.*"
                ),
                "inline": False,
            }
        )
        changed_rows = [r for r in (diff_rows or []) if r.get("changed")]
        if changed_rows:
            diff_text = "\n".join(f"• **{r['label']}**: {r['before']} → {r['after']}" for r in changed_rows)
            fields.append({"name": "파라미터 변경 전/후", "value": diff_text, "inline": False})

        fields.append({"name": "① 잘 맞춘 기준", "value": _fmt_lines(diag.get("what_worked", [])), "inline": False})
        fields.append({"name": "② 아쉬웠던 원인", "value": _fmt_lines(diag.get("what_failed", [])), "inline": False})
        fields.append({"name": "③ 다음 달 개선 방향", "value": _fmt_lines(diag.get("next_month_focus", [])), "inline": False})

        title = f"🧠 [월간 AI 자가진단] 추천 성적표 복기 & {proposed['version']} 제안"
        desc = f"이번 주 총수익률 채점 **{updated_cnt}건** 갱신 · 현재 활성 전략 `{active_version}`\n*{source_tag}*"
        footer = f"생성 방식: {source_label} | 고정 가드레일(15%/30%/5%) 잠금 유지"
    else:
        title = "📋 [주간 성적표 채점] 추천 종목 총수익률 업데이트 완료"
        desc = f"이번 주 배당 포함 총수익률 채점 **{updated_cnt}건** 갱신 · 현재 활성 전략 `{active_version}`"
        footer = "매월 첫째 주 일요일에 AI 월간 자가진단과 전략 개선안이 자동 생성됩니다."

    return {
        "username": "AI 펀드매니저 · AI 진화 · 복기",
        "embeds": [
            {
                "title": title,
                "description": desc,
                "color": COLOR_TOSS_BLUE,
                "fields": fields,
                "footer": {"text": footer},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def send_evolution_review_report(
    *,
    score_result: dict[str, Any],
    scorecard: dict[str, Any],
    active_version: str,
    proposed: dict[str, Any] | None = None,
    diff_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Send weekly scoring / monthly AI self-diagnosis summary to #정기-브리핑."""
    env_key, url = _get_webhook_url("daily")
    display_name = CHANNEL_DISPLAY_NAMES["daily"]
    if not url:
        return {
            "ok": False,
            "channel": "daily",
            "message": f"{display_name} 웹훅({env_key})이 설정되지 않았습니다.",
        }

    payload = build_evolution_review_payload(
        score_result=score_result,
        scorecard=scorecard,
        active_version=active_version,
        proposed=proposed,
        diff_rows=diff_rows,
    )
    ok, detail = send_webhook(url, payload)
    if ok:
        return {"ok": True, "channel": "daily", "message": f"{display_name} 채널로 AI 복기 요약을 발송했습니다!"}
    return {"ok": False, "channel": "daily", "message": f"{display_name} 발송 실패: {detail}"}
