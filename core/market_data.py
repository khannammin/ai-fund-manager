"""Live market prices, USD/KRW FX rate, dividends, and stock fundamentals via yfinance."""

from __future__ import annotations

import math
import os
import shutil
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import certifi
import requests


def _ensure_ascii_ca_bundle() -> None:
    """Work around curl_cffi (Windows) failing when certifi CA path contains non-ASCII chars."""
    if os.name != "nt":
        return
    ca_path = certifi.where()
    try:
        ca_path.encode("ascii")
        return
    except UnicodeEncodeError:
        pass

    public_dir = os.environ.get("PUBLIC") or r"C:\Users\Public"
    target = Path(public_dir) / "ai_fund_manager_cacert.pem"
    try:
        if not target.exists() or target.stat().st_size != Path(ca_path).stat().st_size:
            shutil.copyfile(ca_path, target)
        os.environ.setdefault("CURL_CA_BUNDLE", str(target))
        os.environ.setdefault("SSL_CERT_FILE", str(target))
    except OSError:
        pass


_ensure_ascii_ca_bundle()

import yfinance as yf  # noqa: E402

from core.database import get_cached_meta_json, set_cached_meta_json  # noqa: E402
from core.portfolio import get_usd_krw_rate  # noqa: E402

CNN_FEAR_GREED_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
_MEM_CACHE: dict[str, tuple[float, Any]] = {}


def _safe_float(value: Any) -> float | None:
    """Convert numeric value to finite float, or return None on missing/NaN/inf."""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _extract_last_close_from_history(ticker_obj: Any, period: str = "5d") -> float | None:
    try:
        hist = ticker_obj.history(period=period)
        if hist is None or getattr(hist, "empty", True):
            return None
        close_series = hist["Close"].dropna()
        if close_series.empty:
            return None
        return _safe_float(close_series.iloc[-1])
    except Exception:
        return None


def fetch_usd_krw_rate(fallback: float | None = None) -> tuple[float, bool]:
    """Fetch live USD/KRW exchange rate (USDKRW=X) with safe fallback."""
    default_rate = fallback if fallback and fallback > 0 else get_usd_krw_rate()
    try:
        fx_ticker = yf.Ticker("USDKRW=X")
        price: float | None = None
        try:
            fast_info = getattr(fx_ticker, "fast_info", None)
            if fast_info:
                price = _safe_float(fast_info.get("lastPrice")) or _safe_float(
                    fast_info.get("previousClose")
                )
        except Exception:
            price = None

        if price is None or price <= 0:
            price = _extract_last_close_from_history(fx_ticker, period="5d")

        if price is not None and 500.0 <= price <= 5000.0:
            return round(price, 2), True
    except Exception:
        pass

    return round(float(default_rate), 2), False


def extract_recent_year_dividends(
    dividends_series: Any,
    reference_date: date | None = None,
) -> dict[int, float]:
    """Group dividend payouts over the last 365 days by calendar month (1..12)."""
    if dividends_series is None:
        return {}
    try:
        if getattr(dividends_series, "empty", False):
            return {}
    except Exception:
        return {}

    ref = reference_date or date.today()
    cutoff = ref - timedelta(days=365)
    monthly_totals: dict[int, float] = {}

    try:
        items = dividends_series.items()
    except Exception:
        return {}

    for ts, amount in items:
        val = _safe_float(amount)
        if val is None or val <= 0:
            continue
        try:
            if hasattr(ts, "date"):
                pay_date = ts.date()
            else:
                pay_date = date.fromisoformat(str(ts)[:10])
        except Exception:
            continue

        if cutoff < pay_date <= ref:
            month = int(pay_date.month)
            monthly_totals[month] = round(monthly_totals.get(month, 0.0) + val, 6)

    return monthly_totals


def fetch_ticker_snapshot(
    ticker: str,
    asset_type: str,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Fetch live price, sector, last-12m dividends by month, and Buffett metrics safely."""
    symbol = str(ticker or "").strip().upper()
    empty_snapshot: dict[str, Any] = {
        "ticker": symbol,
        "current_price": None,
        "price_live": False,
        "sector": "",
        "dividends_by_month": {},
        "annual_dividend_per_share": 0.0,
        "fundamentals": {
            "roe_pct": None,
            "debt_to_equity_pct": None,
            "free_cashflow": None,
            "pe_ratio": None,
            "forward_pe": None,
            "sector": "",
            "industry": "",
        },
    }
    if not symbol:
        return empty_snapshot

    # 국내주식 6자리 코드만 입력한 경우 (.KS / .KQ 미기재) 코스피(.KS) → 코스닥(.KQ) 자동 탐색
    if asset_type == "KR_STOCK" and symbol.isdigit() and len(symbol) == 6:
        for suffix in (".KS", ".KQ"):
            cand = fetch_ticker_snapshot(f"{symbol}{suffix}", asset_type="KR_STOCK", reference_date=reference_date)
            if cand.get("price_live"):
                return {**cand, "ticker": symbol}
        return empty_snapshot

    try:
        yf_ticker = yf.Ticker(symbol)
    except Exception:
        return empty_snapshot

    # 1. Live price (fast_info -> history -> info)
    price: float | None = None
    try:
        fast_info = getattr(yf_ticker, "fast_info", None)
        if fast_info:
            price = _safe_float(fast_info.get("lastPrice")) or _safe_float(
                fast_info.get("previousClose")
            )
    except Exception:
        price = None

    if price is None or price <= 0:
        price = _extract_last_close_from_history(yf_ticker, period="5d")

    info: dict[str, Any] = {}
    try:
        raw_info = yf_ticker.info
        if isinstance(raw_info, dict):
            info = raw_info
    except Exception:
        info = {}

    if price is None or price <= 0:
        price = (
            _safe_float(info.get("currentPrice"))
            or _safe_float(info.get("regularMarketPrice"))
            or _safe_float(info.get("navPrice"))
            or _safe_float(info.get("previousClose"))
        )

    # 2. Sector & Fundamentals
    sector = str(info.get("sector") or "").strip()
    if not sector and asset_type in ("US_ETF", "ISA_ETF"):
        category = str(info.get("category") or "").strip()
        sector = category if category else "Index ETF"

    roe_raw = _safe_float(info.get("returnOnEquity"))
    roe_pct = round(roe_raw * 100.0, 2) if roe_raw is not None else None

    dte_raw = _safe_float(info.get("debtToEquity"))
    debt_to_equity_pct = round(dte_raw, 2) if dte_raw is not None else None

    fcf = _safe_float(info.get("freeCashflow"))
    trailing_pe = _safe_float(info.get("trailingPE"))
    forward_pe = _safe_float(info.get("forwardPE"))
    pe_ratio = round(trailing_pe, 2) if trailing_pe is not None else (
        round(forward_pe, 2) if forward_pe is not None else None
    )

    # 3. Last 12 months dividends by calendar month
    dividends_by_month: dict[int, float] = {}
    try:
        div_series = yf_ticker.dividends
        dividends_by_month = extract_recent_year_dividends(
            div_series, reference_date=reference_date
        )
    except Exception:
        dividends_by_month = {}

    annual_div_ps = round(sum(dividends_by_month.values()), 6)
    ex_div_date = _parse_ex_dividend_date(info)
    ref_date = reference_date or date.today()
    days_to_ex_div: int | None = None
    if ex_div_date:
        try:
            days_to_ex_div = (date.fromisoformat(ex_div_date) - ref_date).days
        except ValueError:
            days_to_ex_div = None

    return {
        "ticker": symbol,
        "current_price": round(price, 4) if price is not None and price > 0 else None,
        "price_live": bool(price is not None and price > 0),
        "sector": sector,
        "dividends_by_month": dividends_by_month,
        "annual_dividend_per_share": annual_div_ps,
        "ex_dividend_date": ex_div_date,
        "days_to_ex_dividend": days_to_ex_div,
        "fundamentals": {
            "roe_pct": roe_pct,
            "debt_to_equity_pct": debt_to_equity_pct,
            "free_cashflow": fcf,
            "pe_ratio": pe_ratio,
            "forward_pe": round(forward_pe, 2) if forward_pe is not None else None,
            "sector": sector,
            "industry": str(info.get("industry") or "").strip(),
        },
    }


def fetch_portfolio_market_data(
    assets: list[dict[str, Any]],
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Fetch USD/KRW FX rate and live market snapshots for all ticker-bearing holdings."""
    fx_rate, fx_is_live = fetch_usd_krw_rate()
    snapshots: dict[str, dict[str, Any]] = {}

    for asset in assets:
        asset_type = asset.get("asset_type", "")
        ticker = str(asset.get("ticker") or "").strip().upper()
        if asset_type not in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF") or not ticker:
            continue
        if ticker in snapshots:
            continue
        snapshots[ticker] = fetch_ticker_snapshot(
            ticker, asset_type=asset_type, reference_date=reference_date
        )

    return {
        "usd_krw_rate": fx_rate,
        "fx_is_live": fx_is_live,
        "tickers": snapshots,
    }


# ----------------------------------------------------------------------
# Phase 2: US Market Calendar (NYSE/DST), Macro Indicators, Screener & News
# ----------------------------------------------------------------------


def is_us_market_open_day(target_date: date | None = None) -> dict[str, Any]:
    """Check whether target_date (US/Eastern by default) is a NYSE trading session."""
    eastern = ZoneInfo("America/New_York")
    kst = ZoneInfo("Asia/Seoul")
    ref_date = target_date or datetime.now(eastern).date()
    date_str = ref_date.isoformat()

    try:
        import exchange_calendars as xcals
        import pandas as pd

        xnys = xcals.get_calendar("XNYS")
        ts = pd.Timestamp(date_str)
        is_open = bool(xnys.is_session(ts))

        session_open_kst = ""
        session_close_kst = ""
        if is_open:
            open_utc = xnys.session_open(ts).to_pydatetime()
            close_utc = xnys.session_close(ts).to_pydatetime()
            session_open_kst = open_utc.astimezone(kst).strftime("%Y-%m-%d %H:%M KST")
            session_close_kst = close_utc.astimezone(kst).strftime("%Y-%m-%d %H:%M KST")

        next_session = xnys.next_session(ts) if is_open else xnys.date_to_session(ts, direction="next")
        next_open_str = next_session.strftime("%Y-%m-%d")
        reason = (
            f"미국 NYSE 정규 개장일입니다 ({session_open_kst} ~ {session_close_kst})"
            if is_open
            else f"미국 증시 휴장일(주말/공휴일)입니다. 다음 개장일: {next_open_str}"
        )
        return {
            "is_open": is_open,
            "market_date": date_str,
            "session_open_kst": session_open_kst,
            "session_close_kst": session_close_kst,
            "next_open_date": next_open_str,
            "reason": reason,
        }
    except Exception:
        is_weekday = ref_date.weekday() < 5
        return {
            "is_open": is_weekday,
            "market_date": date_str,
            "session_open_kst": "",
            "session_close_kst": "",
            "next_open_date": "",
            "reason": "평일 기준 개장 추정" if is_weekday else "주말 휴장",
        }


def fetch_macro_indicators() -> dict[str, Any]:
    """Fetch VIX, S&P500 vs 200-day SMA & 52W drawdown, and US 10Y Treasury Yield (^TNX)."""
    vix: float | None = None
    sp500_price: float | None = None
    sp500_ma200: float | None = None
    sp500_52w_high: float | None = None
    sp500_vs_ma200_pct: float | None = None
    sp500_drawdown_pct: float | None = None
    us10y_yield: float | None = None

    try:
        vix = _extract_last_close_from_history(yf.Ticker("^VIX"), period="5d")
    except Exception:
        vix = None

    try:
        sp_hist = yf.Ticker("^GSPC").history(period="1y")
        if sp_hist is not None and not getattr(sp_hist, "empty", True):
            closes = sp_hist["Close"].dropna()
            if not closes.empty:
                sp500_price = _safe_float(closes.iloc[-1])
                sp500_52w_high = _safe_float(closes.max())
                window = closes.tail(200) if len(closes) >= 200 else closes
                sp500_ma200 = _safe_float(window.mean())
                if sp500_price and sp500_ma200 and sp500_ma200 > 0:
                    sp500_vs_ma200_pct = round(((sp500_price - sp500_ma200) / sp500_ma200) * 100.0, 2)
                if sp500_price and sp500_52w_high and sp500_52w_high > 0:
                    sp500_drawdown_pct = round(
                        ((sp500_price - sp500_52w_high) / sp500_52w_high) * 100.0, 2
                    )
    except Exception:
        pass

    try:
        tnx = _extract_last_close_from_history(yf.Ticker("^TNX"), period="5d")
        if tnx is not None:
            # Yahoo Finance ^TNX quotes 10Y yield directly as e.g. 4.35 (occasionally 43.5)
            us10y_yield = round(tnx / 10.0 if tnx > 20.0 else tnx, 2)
    except Exception:
        us10y_yield = None

    is_live = any(x is not None for x in (vix, sp500_price, us10y_yield))
    return {
        "is_live": is_live,
        "vix": round(vix, 2) if vix is not None else None,
        "sp500_price": round(sp500_price, 2) if sp500_price is not None else None,
        "sp500_ma200": round(sp500_ma200, 2) if sp500_ma200 is not None else None,
        "sp500_52w_high": round(sp500_52w_high, 2) if sp500_52w_high is not None else None,
        "sp500_vs_ma200_pct": sp500_vs_ma200_pct,
        "sp500_drawdown_pct": sp500_drawdown_pct,
        "us10y_yield": us10y_yield,
    }


def _parse_ex_dividend_date(info: dict[str, Any]) -> str:
    raw = info.get("exDividendDate")
    if raw is None:
        return ""
    try:
        if isinstance(raw, (int, float)) and raw > 0:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc).date().isoformat()
        if hasattr(raw, "date"):
            return raw.date().isoformat()
        text = str(raw).strip()[:10]
        date.fromisoformat(text)
        return text
    except Exception:
        return ""


def _compute_dividend_yield_pct(info: dict[str, Any], current_price: float | None) -> float:
    div_rate = _safe_float(info.get("dividendRate")) or _safe_float(
        info.get("trailingAnnualDividendRate")
    )
    if div_rate is not None and div_rate > 0 and current_price and current_price > 0:
        return round((div_rate / current_price) * 100.0, 2)

    trailing_y = _safe_float(info.get("trailingAnnualDividendYield"))
    if trailing_y is not None and trailing_y > 0:
        return round(trailing_y * 100.0 if trailing_y < 1.0 else trailing_y, 2)

    raw_y = _safe_float(info.get("dividendYield"))
    if raw_y is not None and raw_y > 0:
        # yfinance 1.x sometimes returns dividendYield already in % (e.g., 3.45)
        return round(raw_y * 100.0 if raw_y < 0.5 else raw_y, 2)
    return 0.0


def fetch_screener_metrics(
    ticker: str,
    is_etf: bool = False,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Fetch complete Buffett screening, valuation, and dividend-trap metrics safely."""
    symbol = str(ticker or "").strip().upper()
    ref_date = reference_date or date.today()

    base: dict[str, Any] = {
        "ticker": symbol,
        "name": symbol,
        "is_etf": is_etf,
        "quote_type": "ETF" if is_etf else "EQUITY",
        "sector": "",
        "industry": "",
        "currency": "KRW" if symbol.endswith((".KS", ".KQ")) else "USD",
        "current_price": None,
        "market_cap_usd": None,
        "net_income": None,
        "free_cashflow": None,
        "roe_pct": None,
        "operating_margin_pct": None,
        "revenue_growth_pct": None,
        "earnings_growth_pct": None,
        "debt_to_equity_pct": None,
        "trailing_pe": None,
        "forward_pe": None,
        "fifty_two_week_high": None,
        "fifty_two_week_low": None,
        "ma200": None,
        "ma50": None,
        "dividend_yield_pct": 0.0,
        "payout_ratio_pct": None,
        "fcf_payout_ratio_pct": None,
        "ex_dividend_date": "",
        "days_to_ex_dividend": None,
        "fetch_ok": False,
    }
    if not symbol:
        return base

    try:
        yf_ticker = yf.Ticker(symbol)
        raw_info = yf_ticker.info
        info = raw_info if isinstance(raw_info, dict) else {}
    except Exception:
        return base

    price = (
        _safe_float(info.get("currentPrice"))
        or _safe_float(info.get("regularMarketPrice"))
        or _safe_float(info.get("navPrice"))
        or _safe_float(info.get("previousClose"))
    )
    if price is None or price <= 0:
        try:
            price = _extract_last_close_from_history(yf.Ticker(symbol), period="5d")
        except Exception:
            price = None

    quote_type = str(info.get("quoteType") or ("ETF" if is_etf else "EQUITY")).upper()
    detected_etf = is_etf or quote_type == "ETF"

    roe_raw = _safe_float(info.get("returnOnEquity"))
    op_margin_raw = _safe_float(info.get("operatingMargins"))
    rev_growth_raw = _safe_float(info.get("revenueGrowth"))
    earn_growth_raw = _safe_float(info.get("earningsGrowth"))
    payout_raw = _safe_float(info.get("payoutRatio"))

    div_yield_pct = _compute_dividend_yield_pct(info, price)
    fcf = _safe_float(info.get("freeCashflow"))
    div_rate = _safe_float(info.get("dividendRate")) or _safe_float(
        info.get("trailingAnnualDividendRate")
    )
    shares_out = _safe_float(info.get("sharesOutstanding"))
    fcf_payout_pct: float | None = None
    if div_rate and div_rate > 0 and shares_out and shares_out > 0 and fcf is not None:
        total_div_paid = div_rate * shares_out
        if fcf > 0:
            fcf_payout_pct = round((total_div_paid / fcf) * 100.0, 1)
        else:
            fcf_payout_pct = 999.0

    ex_div_date = _parse_ex_dividend_date(info)
    days_to_ex_div: int | None = None
    if ex_div_date:
        try:
            days_to_ex_div = (date.fromisoformat(ex_div_date) - ref_date).days
        except ValueError:
            days_to_ex_div = None

    return {
        **base,
        "name": str(info.get("shortName") or info.get("longName") or symbol).strip(),
        "is_etf": detected_etf,
        "quote_type": quote_type,
        "sector": str(info.get("sector") or info.get("category") or ("ETF" if detected_etf else "")).strip(),
        "industry": str(info.get("industry") or "").strip(),
        "currency": str(info.get("currency") or base["currency"]).upper(),
        "current_price": round(price, 4) if price and price > 0 else None,
        "market_cap_usd": _safe_float(info.get("marketCap")),
        "net_income": _safe_float(info.get("netIncomeToCommon")),
        "free_cashflow": fcf,
        "roe_pct": round(roe_raw * 100.0, 2) if roe_raw is not None else None,
        "operating_margin_pct": round(op_margin_raw * 100.0, 2) if op_margin_raw is not None else None,
        "revenue_growth_pct": round(rev_growth_raw * 100.0, 2) if rev_growth_raw is not None else None,
        "earnings_growth_pct": round(earn_growth_raw * 100.0, 2) if earn_growth_raw is not None else None,
        "debt_to_equity_pct": round(dte, 2)
        if (dte := _safe_float(info.get("debtToEquity"))) is not None
        else None,
        "trailing_pe": round(tpe, 2)
        if (tpe := _safe_float(info.get("trailingPE"))) is not None
        else None,
        "forward_pe": round(fpe, 2)
        if (fpe := _safe_float(info.get("forwardPE"))) is not None
        else None,
        "fifty_two_week_high": _safe_float(info.get("fiftyTwoWeekHigh")),
        "fifty_two_week_low": _safe_float(info.get("fiftyTwoWeekLow")),
        "ma200": _safe_float(info.get("twoHundredDayAverage")),
        "ma50": _safe_float(info.get("fiftyDayAverage")),
        "dividend_yield_pct": div_yield_pct,
        "payout_ratio_pct": round(payout_raw * 100.0, 1) if payout_raw is not None else None,
        "fcf_payout_ratio_pct": fcf_payout_pct,
        "ex_dividend_date": ex_div_date,
        "days_to_ex_dividend": days_to_ex_div,
        "fetch_ok": bool(price is not None and price > 0),
    }


def fetch_ticker_news(ticker: str, limit: int = 5) -> list[dict[str, str]]:
    """Fetch recent news headlines & summaries from yfinance safely."""
    symbol = str(ticker or "").strip().upper()
    if not symbol:
        return []
    try:
        raw_news = yf.Ticker(symbol).news or []
    except Exception:
        return []

    items: list[dict[str, str]] = []
    for entry in raw_news[:limit]:
        if not isinstance(entry, dict):
            continue
        content = entry.get("content") if isinstance(entry.get("content"), dict) else entry
        title = str(content.get("title") or entry.get("title") or "").strip()
        summary = str(content.get("summary") or content.get("description") or "").strip()
        provider = ""
        if isinstance(content.get("provider"), dict):
            provider = str(content["provider"].get("displayName") or "").strip()
        else:
            provider = str(entry.get("publisher") or "").strip()
        pub_date = str(content.get("pubDate") or "").strip()[:10]
        if title:
            items.append(
                {
                    "title": title,
                    "summary": summary[:280],
                    "publisher": provider,
                    "published_at": pub_date,
                }
            )
    return items


# ----------------------------------------------------------------------
# Phase 2.5: CNN Fear & Greed Index (1h Cache) & USD/KRW FX Thermometer
# ----------------------------------------------------------------------


def _map_cnn_rating_ko(score: float, raw_rating: str = "") -> tuple[str, str]:
    """Map CNN 0..100 score (or rating text) to Korean label and UI tone."""
    r = raw_rating.strip().lower()
    if "extreme fear" in r or score < 25:
        return "극단적 공포", "danger"
    if "fear" in r or score < 45:
        return "공포", "warning"
    if "neutral" in r or score <= 55:
        return "중립", "neutral"
    if "extreme greed" in r or score >= 75:
        return "극단적 탐욕", "danger"
    return "탐욕", "primary"


def clear_market_aux_cache() -> None:
    """Clear in-memory auxiliary indicator cache (used in tests)."""
    _MEM_CACHE.clear()


def fetch_cnn_fear_greed(
    cache_ttl_seconds: int = 3600,
    force_refresh: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Fetch CNN Fear & Greed Index (0..100) with 1h cache. Returns None safely on block/error."""
    cache_key = "cache_cnn_fear_greed"
    now_mono = time.monotonic()

    if not force_refresh:
        mem_hit = _MEM_CACHE.get(cache_key)
        if mem_hit and (now_mono - mem_hit[0]) <= cache_ttl_seconds:
            return mem_hit[1]
        db_hit = get_cached_meta_json(cache_key, max_age_seconds=cache_ttl_seconds, db_path=db_path)
        if db_hit:
            _MEM_CACHE[cache_key] = (now_mono, db_hit)
            return db_hit

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://edition.cnn.com/markets/fear-and-greed",
        "Origin": "https://edition.cnn.com",
    }

    try:
        resp = requests.get(CNN_FEAR_GREED_URL, headers=headers, timeout=6)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        fg = payload.get("fear_and_greed") if isinstance(payload, dict) else None
        if not isinstance(fg, dict):
            return None

        score = _safe_float(fg.get("score"))
        if score is None or not (0.0 <= score <= 100.0):
            return None

        raw_rating = str(fg.get("rating") or "").strip()
        rating_ko, tone = _map_cnn_rating_ko(score, raw_rating)
        prev_close = _safe_float(fg.get("previous_close"))

        result = {
            "score": round(score, 1),
            "rating": raw_rating or rating_ko,
            "rating_ko": rating_ko,
            "tone": tone,
            "previous_close": round(prev_close, 1) if prev_close is not None else None,
            "updated_at": str(fg.get("timestamp") or datetime.now().isoformat(timespec="seconds")),
            "one_line": f"CNN 공포·탐욕 {round(score)}점 ({rating_ko})",
        }
        _MEM_CACHE[cache_key] = (now_mono, result)
        try:
            set_cached_meta_json(cache_key, result, db_path=db_path)
        except Exception:
            pass
        return result
    except Exception:
        return None


def fetch_fx_thermometer(
    cache_ttl_seconds: int = 3600,
    force_refresh: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Fetch USDKRW=X 1-year history to evaluate current FX level vs 1Y average & range."""
    cache_key = "cache_fx_thermometer"
    now_mono = time.monotonic()

    if not force_refresh:
        mem_hit = _MEM_CACHE.get(cache_key)
        if mem_hit and (now_mono - mem_hit[0]) <= cache_ttl_seconds:
            return mem_hit[1]
        db_hit = get_cached_meta_json(cache_key, max_age_seconds=cache_ttl_seconds, db_path=db_path)
        if db_hit:
            _MEM_CACHE[cache_key] = (now_mono, db_hit)
            return db_hit

    try:
        hist = yf.Ticker("USDKRW=X").history(period="1y")
        if hist is None or getattr(hist, "empty", True):
            return None
        closes = hist["Close"].dropna()
        if closes.empty:
            return None

        current_rate = _safe_float(closes.iloc[-1])
        avg_1y = _safe_float(closes.mean())
        min_1y = _safe_float(closes.min())
        max_1y = _safe_float(closes.max())
        if not current_rate or not avg_1y or min_1y is None or max_1y is None:
            return None

        vs_avg_pct = round(((current_rate - avg_1y) / avg_1y) * 100.0, 2)
        span = max_1y - min_1y
        percentile_1y = round(((current_rate - min_1y) / span) * 100.0, 1) if span > 0 else 50.0

        result = {
            "current_rate": round(current_rate, 2),
            "avg_1y": round(avg_1y, 2),
            "min_1y": round(min_1y, 2),
            "max_1y": round(max_1y, 2),
            "vs_avg_pct": vs_avg_pct,
            "percentile_1y": max(0.0, min(100.0, percentile_1y)),
        }
        _MEM_CACHE[cache_key] = (now_mono, result)
        try:
            set_cached_meta_json(cache_key, result, db_path=db_path)
        except Exception:
            pass
        return result
    except Exception:
        return None


def fetch_holding_ex_dividends(
    assets: list[dict[str, Any]],
    reference_date: date | None = None,
) -> list[dict[str, Any]]:
    """Return held stock/ETF assets whose upcoming ex-dividend date is within 0..7 days."""
    ref_date = reference_date or date.today()
    alerts: list[dict[str, Any]] = []
    seen_tickers: dict[str, dict[str, Any]] = {}

    for asset in assets:
        if asset.get("asset_type") not in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
            continue
        ticker = str(asset.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        if ticker not in seen_tickers:
            seen_tickers[ticker] = fetch_ticker_snapshot(
                ticker, asset_type=asset["asset_type"], reference_date=ref_date
            )
        snap = seen_tickers[ticker]
        days = snap.get("days_to_ex_dividend")
        ex_date = snap.get("ex_dividend_date") or ""
        if days is not None and ex_date and 0 <= int(days) <= 7:
            d = int(days)
            badge = f"배당락일 D-{d}" if d > 0 else "오늘 배당락일"
            alerts.append(
                {
                    "asset_id": asset.get("id"),
                    "name": asset["name"],
                    "ticker": ticker,
                    "account_name": asset.get("account_name", ""),
                    "ex_dividend_date": ex_date,
                    "days": d,
                    "badge": badge,
                    "one_line": f"{asset['name']}({ticker}) {badge} ({ex_date})",
                }
            )
    alerts.sort(key=lambda x: x["days"])
    return alerts


# ----------------------------------------------------------------------
# Phase 3: Intraday Realtime Check, Ex-Dividend Detection & Total Return
# ----------------------------------------------------------------------


def is_us_market_currently_open(now_utc: datetime | None = None) -> dict[str, Any]:
    """Return whether NYSE is actively open right now (DST & holiday aware)."""
    ref_utc = now_utc or datetime.now(timezone.utc)
    eastern = ZoneInfo("America/New_York")
    ref_et = ref_utc.astimezone(eastern)

    try:
        import exchange_calendars as xcals
        import pandas as pd

        xnys = xcals.get_calendar("XNYS")
        ts = pd.Timestamp(ref_utc).floor("min")
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        is_open_now = bool(xnys.is_open_on_minute(ts))
        return {
            "is_open_now": is_open_now,
            "market_date": ref_et.date().isoformat(),
            "et_time": ref_et.strftime("%Y-%m-%d %H:%M ET"),
            "reason": "미국 정규장 개장 중" if is_open_now else "미국 정규장 장외/휴장 시간",
        }
    except Exception:
        is_wd = ref_et.weekday() < 5
        in_hours = (9, 30) <= (ref_et.hour, ref_et.minute) < (16, 0)
        is_open_now = is_wd and in_hours
        return {
            "is_open_now": is_open_now,
            "market_date": ref_et.date().isoformat(),
            "et_time": ref_et.strftime("%Y-%m-%d %H:%M ET"),
            "reason": "미국 정규장 개장 중 (추정)" if is_open_now else "미국 정규장 장외/휴장 시간 (추정)",
        }


def fetch_intraday_quote(
    ticker: str,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Fetch intraday price, daily % change, and ex-dividend-today flag safely."""
    symbol = str(ticker or "").strip().upper()
    eastern = ZoneInfo("America/New_York")
    ref_date = reference_date or datetime.now(eastern).date()

    empty = {
        "ticker": symbol,
        "current_price": None,
        "previous_close": None,
        "change_pct": None,
        "ex_dividend_date": "",
        "is_ex_dividend_today": False,
        "ex_dividend_amount": 0.0,
        "fetch_ok": False,
    }
    if not symbol:
        return empty

    if symbol.isdigit() and len(symbol) == 6:
        for suffix in (".KS", ".KQ"):
            cand = fetch_intraday_quote(f"{symbol}{suffix}", reference_date=reference_date)
            if cand.get("fetch_ok"):
                return {**cand, "ticker": symbol}
        return empty

    try:
        yf_ticker = yf.Ticker(symbol)
    except Exception:
        return empty

    current_price: float | None = None
    prev_close: float | None = None

    try:
        fi = getattr(yf_ticker, "fast_info", None)
        if fi:
            current_price = _safe_float(fi.get("lastPrice"))
            prev_close = _safe_float(fi.get("previousClose")) or _safe_float(
                fi.get("regularMarketPreviousClose")
            )
    except Exception:
        pass

    if current_price is None or prev_close is None:
        try:
            hist = yf_ticker.history(period="5d")
            if hist is not None and not getattr(hist, "empty", True):
                closes = hist["Close"].dropna()
                if len(closes) >= 2:
                    current_price = current_price or _safe_float(closes.iloc[-1])
                    prev_close = prev_close or _safe_float(closes.iloc[-2])
                elif len(closes) == 1:
                    current_price = current_price or _safe_float(closes.iloc[-1])
        except Exception:
            pass

    change_pct: float | None = None
    if current_price and prev_close and prev_close > 0:
        change_pct = round(((current_price - prev_close) / prev_close) * 100.0, 2)

    ex_div_date = ""
    ex_div_amount = 0.0
    is_ex_div_today = False
    try:
        raw_info = yf_ticker.info
        if isinstance(raw_info, dict):
            ex_div_date = _parse_ex_dividend_date(raw_info)
            last_div = _safe_float(raw_info.get("lastDividendValue"))
            if last_div and last_div > 0:
                ex_div_amount = last_div
            if ex_div_date == ref_date.isoformat():
                is_ex_div_today = True
    except Exception:
        pass

    # Fallback check against dividends series index for ex-dividend date today
    if not is_ex_div_today:
        try:
            divs = yf_ticker.dividends
            if divs is not None and not getattr(divs, "empty", True):
                for ts, val in divs.tail(4).items():
                    d = ts.date() if hasattr(ts, "date") else date.fromisoformat(str(ts)[:10])
                    if d == ref_date:
                        is_ex_div_today = True
                        ex_div_date = d.isoformat()
                        amt = _safe_float(val)
                        if amt and amt > 0:
                            ex_div_amount = amt
                        break
        except Exception:
            pass

    return {
        "ticker": symbol,
        "current_price": round(current_price, 4) if current_price else None,
        "previous_close": round(prev_close, 4) if prev_close else None,
        "change_pct": change_pct,
        "ex_dividend_date": ex_div_date,
        "is_ex_dividend_today": is_ex_div_today,
        "ex_dividend_amount": round(ex_div_amount, 4),
        "fetch_ok": bool(current_price and current_price > 0),
    }


def fetch_period_total_return(
    ticker: str,
    start_date: date,
    end_date: date,
    price_at_start: float | None = None,
) -> dict[str, Any] | None:
    """Calculate dividend-inclusive Total Return (%) between start_date and end_date."""
    symbol = str(ticker or "").strip().upper()
    if not symbol or end_date < start_date:
        return None

    try:
        hist = yf.Ticker(symbol).history(
            start=(start_date - timedelta(days=5)).isoformat(),
            end=(end_date + timedelta(days=2)).isoformat(),
            actions=True,
            auto_adjust=False,
        )
        if hist is None or getattr(hist, "empty", True):
            return None
    except Exception:
        return None

    closes: list[tuple[date, float]] = []
    dividends_sum = 0.0

    for ts, row in hist.iterrows():
        d = ts.date() if hasattr(ts, "date") else date.fromisoformat(str(ts)[:10])
        c = _safe_float(row.get("Close"))
        if c is not None and c > 0:
            closes.append((d, c))
        div = _safe_float(row.get("Dividends"))
        if div is not None and div > 0 and start_date < d <= end_date:
            dividends_sum += div

    if not closes:
        return None

    # Starting price: use stored recommendation price if supplied, else closest trading day >= start_date
    base_price = price_at_start if (price_at_start and price_at_start > 0) else None
    if base_price is None:
        after_start = [p for d, p in closes if d >= start_date]
        before_start = [p for d, p in closes if d <= start_date]
        base_price = after_start[0] if after_start else (before_start[-1] if before_start else None)

    on_or_before_end = [p for d, p in closes if d <= end_date]
    end_price = on_or_before_end[-1] if on_or_before_end else closes[-1][1]

    if not base_price or base_price <= 0 or not end_price or end_price <= 0:
        return None

    total_ret = round(((end_price + dividends_sum - base_price) / base_price) * 100.0, 2)
    return {
        "ticker": symbol,
        "start_price": round(base_price, 4),
        "end_price": round(end_price, 4),
        "dividends_sum": round(dividends_sum, 4),
        "total_return_pct": total_ret,
    }
