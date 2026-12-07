"""Dual-backend database layer (Local SQLite default / Cloud PostgreSQL via DATABASE_URL)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "fund_manager.db"

_INITIALIZED_PG_URLS: set[str] = set()

ASSET_TYPES = ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF", "CASH", "SAVINGS")
CURRENCIES = ("KRW", "USD")
DEFENSIVE_TICKERS = {"SGOV", "IEF", "GLD", "TLT", "SHV", "BIL", "IAU"}

ASSET_TYPE_LABELS = {
    "US_STOCK": "미국 개별주",
    "KR_STOCK": "국내 주식",
    "US_ETF": "미국 ETF",
    "ISA_ETF": "ISA ETF",
    "CASH": "예수금",
    "SAVINGS": "적금",
}


def is_postgres_url(value: Any) -> bool:
    """Return True if value looks like a PostgreSQL connection URI."""
    if not isinstance(value, str):
        return False
    lowered = value.strip().lower()
    return lowered.startswith(("postgres://", "postgresql://"))


def normalize_pg_url(url: str) -> str:
    """Normalize postgres:// prefix and ensure sslmode=require for remote hosts (e.g. Supabase)."""
    cleaned = url.strip()
    if cleaned.lower().startswith("postgres://"):
        cleaned = "postgresql://" + cleaned[len("postgres://") :]

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    query_pairs = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if "sslmode" not in query_pairs and host not in ("", "localhost", "127.0.0.1"):
        query_pairs["sslmode"] = "require"
    new_query = urlencode(query_pairs)
    return urlunparse(parsed._replace(query=new_query))


def mask_db_url(url: str) -> str:
    """Mask password inside a PostgreSQL URI for safe logging."""
    try:
        parsed = urlparse(url)
        if parsed.password:
            netloc = parsed.netloc.replace(f":{parsed.password}@", ":***@")
            return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        pass
    return url


def resolve_db_target(db_path: str | Path | None = None) -> tuple[str, str]:
    """Resolve active DB backend: ('postgresql', url) or ('sqlite', path_str)."""
    if db_path is not None:
        if is_postgres_url(str(db_path)):
            return "postgresql", normalize_pg_url(str(db_path))
        return "sqlite", str(Path(db_path))

    env_url = os.getenv("DATABASE_URL", "").strip()
    if is_postgres_url(env_url):
        return "postgresql", normalize_pg_url(env_url)

    return "sqlite", str(resolve_db_path(None))


def is_postgres_mode(db_path: str | Path | None = None) -> bool:
    """Return True when the resolved DB target is PostgreSQL."""
    backend, _ = resolve_db_target(db_path)
    return backend == "postgresql"


def get_db_backend_info(db_path: str | Path | None = None) -> dict[str, str]:
    """Return human-readable backend metadata with credentials masked."""
    backend, target = resolve_db_target(db_path)
    if backend == "postgresql":
        return {
            "backend": "postgresql",
            "label": "클라우드 PostgreSQL (Supabase)",
            "target": mask_db_url(target),
        }
    return {
        "backend": "sqlite",
        "label": "로컬 SQLite",
        "target": target,
    }


def translate_sql_for_postgres(sql: str) -> str:
    """Translate SQLite-flavored SQL (?, :named, AUTOINCREMENT, REAL) to psycopg3 PostgreSQL SQL."""
    out = re.sub(
        r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "SERIAL PRIMARY KEY",
        sql,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"\bREAL\b", "DOUBLE PRECISION", out)

    # Replace :named placeholders and ? placeholders outside single-quoted strings
    result_chars: list[str] = []
    in_quote = False
    i = 0
    n = len(out)
    while i < n:
        ch = out[i]
        if ch == "'":
            in_quote = not in_quote
            result_chars.append(ch)
            i += 1
            continue
        if not in_quote:
            if ch == "?":
                result_chars.append("%s")
                i += 1
                continue
            if ch == ":" and (i == 0 or out[i - 1] != ":") and (i + 1 < n and out[i + 1].isalpha()):
                j = i + 1
                while j < n and (out[j].isalnum() or out[j] == "_"):
                    j += 1
                name = out[i + 1 : j]
                result_chars.append(f"%({name})s")
                i = j
                continue
        result_chars.append(ch)
        i += 1
    return "".join(result_chars)


class _PGCursorWrapper:
    """Thin cursor wrapper exposing sqlite3-compatible fetchone/fetchall/rowcount/lastrowid."""

    def __init__(self, cursor: Any, lastrowid: int | None = None):
        self._cursor = cursor
        self.lastrowid = lastrowid
        self.rowcount = getattr(cursor, "rowcount", 0)

    def fetchone(self) -> Any:
        return self._cursor.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()


class _PGConnectionWrapper:
    """Thin psycopg3 connection wrapper mirroring sqlite3.Connection API."""

    def __init__(self, conn: Any):
        self._conn = conn

    def __enter__(self) -> _PGConnectionWrapper:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()

    def execute(self, sql: str, params: Any = None) -> _PGCursorWrapper:
        pg_sql = translate_sql_for_postgres(sql).strip()
        # Append RETURNING id for INSERT into tables that have an `id` PK
        wants_returning = (
            pg_sql.upper().startswith("INSERT INTO ")
            and "RETURNING" not in pg_sql.upper()
            and "INTO APP_META" not in pg_sql.upper()
            and "ON CONFLICT" not in pg_sql.upper()
        )
        if wants_returning:
            pg_sql = f"{pg_sql.rstrip(';')} RETURNING id"

        cur = self._conn.cursor()
        if params is None:
            cur.execute(pg_sql)
        else:
            cur.execute(pg_sql, params)

        lastrowid: int | None = None
        if wants_returning:
            row = cur.fetchone()
            if isinstance(row, dict) and "id" in row:
                lastrowid = int(row["id"])
            elif row:
                lastrowid = int(row[0])
        return _PGCursorWrapper(cur, lastrowid=lastrowid)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Return an absolute Path to the SQLite database file."""
    if db_path is not None:
        return Path(db_path)
    env_path = os.getenv("DATABASE_PATH", "").strip()
    if env_path:
        path = Path(env_path)
        return path if path.is_absolute() else PROJECT_ROOT / path
    return DEFAULT_DB_PATH


def get_connection(db_path: str | Path | None = None) -> Any:
    """Create a DB connection: PostgreSQL if DATABASE_URL is set, otherwise local SQLite."""
    backend, target = resolve_db_target(db_path)
    if backend == "postgresql":
        import psycopg
        from psycopg.rows import dict_row

        # prepare_threshold=None ensures full compatibility with Supabase Transaction Pooler (6543)
        raw_conn = psycopg.connect(target, row_factory=dict_row, prepare_threshold=None)
        return _PGConnectionWrapper(raw_conn)

    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str | Path | None = None) -> str | Path:
    """Initialize required tables on the active backend (SQLite or PostgreSQL)."""
    backend, target = resolve_db_target(db_path)
    if backend == "postgresql" and target in _INITIALIZED_PG_URLS:
        return target

    with get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_type TEXT NOT NULL CHECK (
                    asset_type IN ('US_STOCK', 'KR_STOCK', 'US_ETF', 'ISA_ETF', 'CASH', 'SAVINGS')
                ),
                name TEXT NOT NULL,
                ticker TEXT NOT NULL DEFAULT '',
                account_name TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'KRW' CHECK (currency IN ('KRW', 'USD')),
                quantity REAL NOT NULL DEFAULT 0,
                avg_price REAL NOT NULL DEFAULT 0,
                current_price REAL NOT NULL DEFAULT 0,
                amount REAL NOT NULL DEFAULT 0,
                monthly_contribution REAL NOT NULL DEFAULT 0,
                maturity_date TEXT NOT NULL DEFAULT '',
                is_defensive INTEGER NOT NULL DEFAULT 0,
                sector TEXT NOT NULL DEFAULT '',
                memo TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_diagnoses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                health_score INTEGER NOT NULL,
                health_grade TEXT NOT NULL,
                usd_krw_rate REAL NOT NULL,
                annual_dividend_pre_tax_krw INTEGER NOT NULL DEFAULT 0,
                annual_dividend_after_tax_krw INTEGER NOT NULL DEFAULT 0,
                monthly_avg_dividend_after_tax_krw INTEGER NOT NULL DEFAULT 0,
                current_month_dividend_after_tax_krw INTEGER NOT NULL DEFAULT 0,
                analysis_json TEXT NOT NULL,
                ai_report_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS screener_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                regime_code TEXT NOT NULL,
                regime_label TEXT NOT NULL,
                strategy_version TEXT NOT NULL DEFAULT 'v1.0',
                candidate_count INTEGER NOT NULL DEFAULT 0,
                regime_json TEXT NOT NULL,
                results_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS urgent_alert_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                condition_type TEXT NOT NULL,
                change_pct REAL,
                ex_dividend_filtered INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL,
                ai_source_label TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recommendations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                name TEXT NOT NULL,
                recommended_at TEXT NOT NULL,
                price_at_rec REAL NOT NULL,
                buffett_score INTEGER NOT NULL DEFAULT 0,
                pe_ratio REAL,
                discount_pct REAL DEFAULT 0,
                regime_code TEXT NOT NULL DEFAULT 'NEUTRAL',
                reason TEXT NOT NULL DEFAULT '',
                strategy_version TEXT NOT NULL DEFAULT 'v1.0',
                account_badge TEXT NOT NULL DEFAULT '',
                return_1w_pct REAL,
                sp500_1w_pct REAL,
                alpha_1w_pct REAL,
                dividends_1w_usd REAL DEFAULT 0,
                return_1m_pct REAL,
                sp500_1m_pct REAL,
                alpha_1m_pct REAL,
                dividends_1m_usd REAL DEFAULT 0,
                return_3m_pct REAL,
                sp500_3m_pct REAL,
                alpha_3m_pct REAL,
                dividends_3m_usd REAL DEFAULT 0,
                outcome_status TEXT NOT NULL DEFAULT 'PENDING',
                is_sample INTEGER NOT NULL DEFAULT 0,
                last_scored_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                action TEXT NOT NULL CHECK (action IN ('BUY', 'SELL')),
                ticker TEXT NOT NULL,
                name TEXT NOT NULL,
                account_name TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'USD' CHECK (currency IN ('KRW', 'USD')),
                quantity REAL NOT NULL DEFAULT 0,
                price REAL NOT NULL DEFAULT 0,
                memo TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                version TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'PROPOSED', 'ARCHIVED')),
                params_json TEXT NOT NULL,
                diagnosis_report_json TEXT NOT NULL DEFAULT '{}',
                change_summary TEXT NOT NULL DEFAULT '',
                parent_version TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                activated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        # 기존 DB에 KR_STOCK CHECK 제약이 없으면 안전하게 마이그레이션
        if backend == "postgresql":
            conn.execute("ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_asset_type_check")
            conn.execute(
                """
                ALTER TABLE assets ADD CONSTRAINT assets_asset_type_check CHECK (
                    asset_type IN ('US_STOCK', 'KR_STOCK', 'US_ETF', 'ISA_ETF', 'CASH', 'SAVINGS')
                )
                """
            )
        else:
            schema_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'assets'"
            ).fetchone()
            if schema_row and "KR_STOCK" not in (schema_row["sql"] or ""):
                conn.execute(
                    """
                    CREATE TABLE assets_migrated (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        asset_type TEXT NOT NULL CHECK (
                            asset_type IN ('US_STOCK', 'KR_STOCK', 'US_ETF', 'ISA_ETF', 'CASH', 'SAVINGS')
                        ),
                        name TEXT NOT NULL,
                        ticker TEXT NOT NULL DEFAULT '',
                        account_name TEXT NOT NULL DEFAULT '',
                        currency TEXT NOT NULL DEFAULT 'KRW' CHECK (currency IN ('KRW', 'USD')),
                        quantity REAL NOT NULL DEFAULT 0,
                        avg_price REAL NOT NULL DEFAULT 0,
                        current_price REAL NOT NULL DEFAULT 0,
                        amount REAL NOT NULL DEFAULT 0,
                        monthly_contribution REAL NOT NULL DEFAULT 0,
                        maturity_date TEXT NOT NULL DEFAULT '',
                        is_defensive INTEGER NOT NULL DEFAULT 0,
                        sector TEXT NOT NULL DEFAULT '',
                        memo TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute("INSERT INTO assets_migrated SELECT * FROM assets")
                conn.execute("DROP TABLE assets")
                conn.execute("ALTER TABLE assets_migrated RENAME TO assets")

        conn.commit()
    if backend == "postgresql":
        _INITIALIZED_PG_URLS.add(target)
        return target
    return Path(target)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
        return parsed if parsed >= 0 else 0.0
    except (TypeError, ValueError):
        return default


def _normalize_asset_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize incoming asset payload according to asset_type."""
    asset_type = str(data.get("asset_type", "")).strip().upper()
    if asset_type not in ASSET_TYPES:
        raise ValueError(f"지원하지 않는 자산 유형입니다: {asset_type}")

    name = str(data.get("name", "")).strip()
    if not name:
        raise ValueError("자산 이름(종목명 또는 계좌명)을 입력해 주세요.")

    default_currency = "USD" if asset_type in ("US_STOCK", "US_ETF") else "KRW"
    currency = str(data.get("currency") or default_currency).strip().upper()
    if currency not in CURRENCIES:
        raise ValueError(f"지원하지 않는 통화입니다: {currency}")

    ticker = str(data.get("ticker", "") or "").strip().upper()
    default_accounts = {
        "US_STOCK": "토스증권",
        "KR_STOCK": "토스증권",
        "US_ETF": "토스증권",
        "ISA_ETF": "ISA 계좌",
        "CASH": "토스증권",
        "SAVINGS": "은행 적금",
    }
    account_name = str(data.get("account_name", "") or "").strip() or default_accounts[asset_type]
    sector = str(data.get("sector", "") or "").strip()
    memo = str(data.get("memo", "") or "").strip()

    is_defensive_raw = data.get("is_defensive")
    if is_defensive_raw is None:
        is_defensive = 1 if ticker in DEFENSIVE_TICKERS else 0
    else:
        is_defensive = 1 if bool(is_defensive_raw) else 0

    quantity = 0.0
    avg_price = 0.0
    current_price = 0.0
    amount = 0.0
    monthly_contribution = 0.0
    maturity_date = ""

    if asset_type in ("US_STOCK", "KR_STOCK", "US_ETF", "ISA_ETF"):
        quantity = _to_float(data.get("quantity"), 0.0)
        avg_price = _to_float(data.get("avg_price"), 0.0)
        current_price = _to_float(data.get("current_price"), 0.0)
        if current_price == 0.0 and avg_price > 0.0:
            current_price = avg_price
        if quantity <= 0:
            raise ValueError("보유 수량은 0보다 커야 합니다.")
    elif asset_type == "CASH":
        ticker = ""
        is_defensive = 1
        amount = _to_float(data.get("amount"), 0.0)
    elif asset_type == "SAVINGS":
        ticker = ""
        is_defensive = 1
        amount = _to_float(data.get("amount"), 0.0)
        monthly_contribution = _to_float(data.get("monthly_contribution"), 0.0)
        maturity_date = str(data.get("maturity_date", "") or "").strip()
        if maturity_date:
            try:
                date.fromisoformat(maturity_date)
            except ValueError as exc:
                raise ValueError("만기일은 YYYY-MM-DD 형식으로 입력해 주세요.") from exc

    return {
        "asset_type": asset_type,
        "name": name,
        "ticker": ticker,
        "account_name": account_name,
        "currency": currency,
        "quantity": quantity,
        "avg_price": avg_price,
        "current_price": current_price,
        "amount": amount,
        "monthly_contribution": monthly_contribution,
        "maturity_date": maturity_date,
        "is_defensive": is_defensive,
        "sector": sector,
        "memo": memo,
    }


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["is_defensive"] = bool(d["is_defensive"])
    return d


def list_assets(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return all registered assets ordered by category."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM assets
            ORDER BY
                CASE asset_type
                    WHEN 'US_ETF' THEN 1
                    WHEN 'ISA_ETF' THEN 2
                    WHEN 'US_STOCK' THEN 3
                    WHEN 'KR_STOCK' THEN 4
                    WHEN 'CASH' THEN 5
                    WHEN 'SAVINGS' THEN 6
                    ELSE 9
                END,
                id ASC
            """
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_asset(asset_id: int, db_path: str | Path | None = None) -> dict[str, Any] | None:
    """Fetch a single asset by its ID."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
    return _row_to_dict(row) if row else None


def create_asset(data: dict[str, Any], db_path: str | Path | None = None) -> dict[str, Any]:
    """Insert a new asset record and return the created row."""
    init_db(db_path)
    normalized = _normalize_asset_payload(data)
    now = _now_iso()
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO assets (
                asset_type, name, ticker, account_name, currency,
                quantity, avg_price, current_price,
                amount, monthly_contribution, maturity_date,
                is_defensive, sector, memo, created_at, updated_at
            ) VALUES (
                :asset_type, :name, :ticker, :account_name, :currency,
                :quantity, :avg_price, :current_price,
                :amount, :monthly_contribution, :maturity_date,
                :is_defensive, :sector, :memo, :created_at, :updated_at
            )
            """,
            {**normalized, "created_at": now, "updated_at": now},
        )
        conn.commit()
        new_id = cursor.lastrowid
    created = get_asset(int(new_id), db_path)
    assert created is not None
    return created


def update_asset(
    asset_id: int, data: dict[str, Any], db_path: str | Path | None = None
) -> dict[str, Any] | None:
    """Update an existing asset record and return the updated row."""
    existing = get_asset(asset_id, db_path)
    if existing is None:
        return None

    merged = {**existing, **data}
    normalized = _normalize_asset_payload(merged)
    now = _now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE assets
            SET asset_type = :asset_type,
                name = :name,
                ticker = :ticker,
                account_name = :account_name,
                currency = :currency,
                quantity = :quantity,
                avg_price = :avg_price,
                current_price = :current_price,
                amount = :amount,
                monthly_contribution = :monthly_contribution,
                maturity_date = :maturity_date,
                is_defensive = :is_defensive,
                sector = :sector,
                memo = :memo,
                updated_at = :updated_at
            WHERE id = :id
            """,
            {**normalized, "updated_at": now, "id": asset_id},
        )
        conn.commit()
    return get_asset(asset_id, db_path)


def delete_asset(asset_id: int, db_path: str | Path | None = None) -> bool:
    """Delete an asset by ID. Returns True if a row was deleted."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
        conn.commit()
        return cursor.rowcount > 0


def seed_sample_assets_if_needed(db_path: str | Path | None = None) -> bool:
    """Seed 4 sample assets once when the DB is first initialized."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        seeded = conn.execute(
            "SELECT value FROM app_meta WHERE key = 'sample_seeded'"
        ).fetchone()
        if seeded is not None:
            return False

        count_row = conn.execute("SELECT COUNT(*) AS cnt FROM assets").fetchone()
        if count_row and count_row["cnt"] > 0:
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('sample_seeded', '1')
                ON CONFLICT (key) DO UPDATE SET value = excluded.value
                """
            )
            conn.commit()
            return False

    maturity_soon = (date.today() + timedelta(days=20)).isoformat()
    samples = [
        {
            "asset_type": "US_STOCK",
            "name": "애플",
            "ticker": "AAPL",
            "account_name": "토스증권",
            "currency": "USD",
            "quantity": 5,
            "avg_price": 215.0,
            "current_price": 230.0,
            "sector": "Technology",
            "memo": "장기 보유 핵심 우량주",
        },
        {
            "asset_type": "ISA_ETF",
            "name": "TIGER 미국S&P500",
            "ticker": "360750.KS",
            "account_name": "ISA 계좌",
            "currency": "KRW",
            "quantity": 250,
            "avg_price": 18500.0,
            "current_price": 20400.0,
            "sector": "Index ETF",
            "memo": "절세 계좌 코어 지수 적립식",
        },
        {
            "asset_type": "CASH",
            "name": "토스증권 예수금",
            "account_name": "토스증권",
            "currency": "KRW",
            "amount": 1500000.0,
            "memo": "저평가 우량주 분할 매수 대기 자금",
        },
        {
            "asset_type": "SAVINGS",
            "name": "청년 자유적금",
            "account_name": "은행 적금",
            "currency": "KRW",
            "amount": 3000000.0,
            "monthly_contribution": 300000.0,
            "maturity_date": maturity_soon,
            "memo": "만기까지 안전하게 유지 (중도해지 금지)",
        },
    ]

    for item in samples:
        create_asset(item, db_path=db_path)

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES ('sample_seeded', '1')
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
            """
        )
        conn.commit()
    return True


def update_asset_market_snapshot(
    asset_id: int,
    *,
    current_price: float | None = None,
    sector: str | None = None,
    db_path: str | Path | None = None,
) -> bool:
    """Update only live price and/or sector for an existing asset without touching user inputs."""
    init_db(db_path)
    fields: list[str] = []
    params: list[Any] = []
    if current_price is not None and current_price > 0:
        fields.append("current_price = ?")
        params.append(float(current_price))
    if sector:
        fields.append("sector = ?")
        params.append(str(sector).strip())
    if not fields:
        return False

    fields.append("updated_at = ?")
    params.append(_now_iso())
    params.append(asset_id)

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE assets SET {', '.join(fields)} WHERE id = ?",
            params,
        )
        conn.commit()
        return cursor.rowcount > 0


def save_portfolio_diagnosis(
    analysis: dict[str, Any],
    ai_report: dict[str, Any],
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Persist a full portfolio diagnosis + AI prescription snapshot into SQLite."""
    init_db(db_path)
    now = _now_iso()
    dividends = analysis.get("dividends", {})

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO portfolio_diagnoses (
                health_score,
                health_grade,
                usd_krw_rate,
                annual_dividend_pre_tax_krw,
                annual_dividend_after_tax_krw,
                monthly_avg_dividend_after_tax_krw,
                current_month_dividend_after_tax_krw,
                analysis_json,
                ai_report_json,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(analysis.get("health_score", 0)),
                str(analysis.get("health_grade", "보통")),
                float(analysis.get("usd_krw_rate", 1400.0)),
                int(round(dividends.get("annual_pre_tax_krw", 0))),
                int(round(dividends.get("annual_after_tax_krw", 0))),
                int(round(dividends.get("monthly_avg_after_tax_krw", 0))),
                int(round(dividends.get("current_month_after_tax_krw", 0))),
                json.dumps(analysis, ensure_ascii=False),
                json.dumps(ai_report, ensure_ascii=False),
                now,
            ),
        )
        conn.commit()
        diagnosis_id = int(cursor.lastrowid)

    saved = get_latest_portfolio_diagnosis(db_path=db_path)
    assert saved is not None and saved["id"] == diagnosis_id
    return saved


def get_latest_portfolio_diagnosis(
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return the most recent saved portfolio diagnosis, or None if none exists."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM portfolio_diagnoses ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None

    try:
        analysis = json.loads(row["analysis_json"])
    except (TypeError, json.JSONDecodeError):
        analysis = {}
    try:
        ai_report = json.loads(row["ai_report_json"])
    except (TypeError, json.JSONDecodeError):
        ai_report = {}

    return {
        "id": row["id"],
        "health_score": row["health_score"],
        "health_grade": row["health_grade"],
        "usd_krw_rate": row["usd_krw_rate"],
        "annual_dividend_pre_tax_krw": row["annual_dividend_pre_tax_krw"],
        "annual_dividend_after_tax_krw": row["annual_dividend_after_tax_krw"],
        "monthly_avg_dividend_after_tax_krw": row["monthly_avg_dividend_after_tax_krw"],
        "current_month_dividend_after_tax_krw": row["current_month_dividend_after_tax_krw"],
        "analysis": analysis,
        "ai_report": ai_report,
        "created_at": row["created_at"],
    }


def save_screener_run(
    regime: dict[str, Any],
    results: dict[str, Any],
    strategy_version: str = "v1.0",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Persist the latest market regime and 3-stage screener output to SQLite."""
    init_db(db_path)
    now = _now_iso()
    candidates = results.get("candidates") or []

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO screener_runs (
                regime_code,
                regime_label,
                strategy_version,
                candidate_count,
                regime_json,
                results_json,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(regime.get("code", "NEUTRAL")),
                str(regime.get("label", "중립 (표준)")),
                str(strategy_version),
                len(candidates),
                json.dumps(regime, ensure_ascii=False),
                json.dumps(results, ensure_ascii=False),
                now,
            ),
        )
        conn.commit()
        run_id = int(cursor.lastrowid)

    saved = get_latest_screener_run(db_path=db_path)
    assert saved is not None and saved["id"] == run_id
    return saved


def get_latest_screener_run(
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return the most recent saved screener + regime run, or None."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM screener_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None

    try:
        regime = json.loads(row["regime_json"])
    except (TypeError, json.JSONDecodeError):
        regime = {}
    try:
        results = json.loads(row["results_json"])
    except (TypeError, json.JSONDecodeError):
        results = {}

    return {
        "id": row["id"],
        "regime_code": row["regime_code"],
        "regime_label": row["regime_label"],
        "strategy_version": row["strategy_version"],
        "candidate_count": row["candidate_count"],
        "regime": regime,
        "results": results,
        "created_at": row["created_at"],
    }


def get_cached_meta_json(
    key: str,
    max_age_seconds: int = 3600,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Read a JSON cache entry from app_meta if fresher than max_age_seconds."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        envelope = json.loads(row["value"])
        saved_at = datetime.fromisoformat(envelope["saved_at"])
        age = (datetime.now() - saved_at).total_seconds()
        if age <= max_age_seconds:
            return envelope.get("data")
    except Exception:
        return None
    return None


def set_cached_meta_json(
    key: str,
    data: dict[str, Any],
    db_path: str | Path | None = None,
) -> None:
    """Persist a timestamped JSON cache entry in app_meta."""
    init_db(db_path)
    envelope = {"saved_at": _now_iso(), "data": data}
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
            """,
            (key, json.dumps(envelope, ensure_ascii=False)),
        )
        conn.commit()


# ----------------------------------------------------------------------
# Phase 3: Urgent Alert Cooldown Logs, Recommendations, Trade Logs, Strategy Versions
# ----------------------------------------------------------------------


DEFAULT_STRATEGY_PARAMS: dict[str, Any] = {
    "min_buffett_score": 70,
    "min_discount_rate": 0.10,
    "min_market_cap_usd": 10_000_000_000,
    "max_debt_to_equity": 200.0,
    "weights": {
        "roe": 30,
        "fcf": 20,
        "operating_margin": 20,
        "growth": 15,
        "debt": 15,
    },
}


def has_recent_urgent_alert(
    ticker: str,
    cooldown_hours: float = 4.0,
    db_path: str | Path | None = None,
) -> bool:
    """Return True if an actual urgent alert for `ticker` was sent within `cooldown_hours`."""
    init_db(db_path)
    sym = str(ticker or "").strip().upper()
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT created_at FROM urgent_alert_logs
            WHERE ticker = ? AND ex_dividend_filtered = 0 AND condition_type != 'MANUAL_OK'
            ORDER BY id DESC LIMIT 1
            """,
            (sym,),
        ).fetchone()
    if row is None:
        return False
    try:
        sent_at = datetime.fromisoformat(row["created_at"])
        return (datetime.now() - sent_at).total_seconds() < cooldown_hours * 3600.0
    except Exception:
        return False


def log_urgent_alert(
    *,
    ticker: str,
    condition_type: str,
    change_pct: float | None = None,
    ex_dividend_filtered: bool = False,
    message: str = "",
    ai_source_label: str = "",
    db_path: str | Path | None = None,
) -> int:
    """Record an urgent alert dispatch or ex-dividend filter event."""
    init_db(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO urgent_alert_logs (
                ticker, condition_type, change_pct, ex_dividend_filtered,
                message, ai_source_label, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(ticker or "").strip().upper(),
                str(condition_type or "").strip().upper(),
                change_pct,
                1 if ex_dividend_filtered else 0,
                str(message or ""),
                str(ai_source_label or ""),
                now,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def list_recent_urgent_alerts(
    limit: int = 20,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM urgent_alert_logs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {**dict(r), "ex_dividend_filtered": bool(r["ex_dividend_filtered"])}
        for r in rows
    ]


def ensure_default_strategy_version(db_path: str | Path | None = None) -> dict[str, Any]:
    """Ensure strategy_versions has v1.0 seeded as ACTIVE if empty."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) AS cnt FROM strategy_versions").fetchone()["cnt"]
        if count == 0:
            cfg_path = PROJECT_ROOT / "config" / "default_strategy.json"
            params = dict(DEFAULT_STRATEGY_PARAMS)
            try:
                with cfg_path.open("r", encoding="utf-8") as fp:
                    cfg = json.load(fp)
                    sc = cfg.get("screener", {})
                    params["min_buffett_score"] = int(sc.get("min_buffett_score", 70))
                    params["min_discount_rate"] = float(sc.get("min_discount_rate", 0.10))
                    params["min_market_cap_usd"] = float(sc.get("min_market_cap_usd", 10_000_000_000))
                    params["max_debt_to_equity"] = float(sc.get("max_debt_to_equity", 200.0))
            except Exception:
                pass
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO strategy_versions (
                    version, status, params_json, diagnosis_report_json,
                    change_summary, parent_version, created_at, activated_at
                ) VALUES (?, 'ACTIVE', ?, '{}', ?, '', ?, ?)
                """,
                (
                    "v1.0",
                    json.dumps(params, ensure_ascii=False),
                    "초기 워렌 버핏 기본 전략 파라미터",
                    now,
                    now,
                ),
            )
            conn.commit()
    active = get_active_strategy_version(db_path)
    assert active is not None
    return active


def _strategy_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["params"] = json.loads(d.pop("params_json"))
    except Exception:
        d["params"] = dict(DEFAULT_STRATEGY_PARAMS)
    try:
        d["diagnosis_report"] = json.loads(d.pop("diagnosis_report_json"))
    except Exception:
        d["diagnosis_report"] = {}
    return d


def get_active_strategy_version(db_path: str | Path | None = None) -> dict[str, Any] | None:
    """Return the currently ACTIVE strategy version from SQLite."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM strategy_versions WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return ensure_default_strategy_version(db_path)
    return _strategy_row_to_dict(row)


def list_strategy_versions(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """List all strategy versions newest first."""
    ensure_default_strategy_version(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM strategy_versions ORDER BY id DESC"
        ).fetchall()
    return [_strategy_row_to_dict(r) for r in rows]


def create_proposed_strategy_version(
    *,
    version: str,
    params: dict[str, Any],
    diagnosis_report: dict[str, Any],
    change_summary: str,
    parent_version: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Save an AI-proposed strategy version strictly as PROPOSED (never auto-activated)."""
    ensure_default_strategy_version(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO strategy_versions (
                version, status, params_json, diagnosis_report_json,
                change_summary, parent_version, created_at, activated_at
            ) VALUES (?, 'PROPOSED', ?, ?, ?, ?, ?, '')
            """,
            (
                version,
                json.dumps(params, ensure_ascii=False),
                json.dumps(diagnosis_report, ensure_ascii=False),
                change_summary,
                parent_version,
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM strategy_versions WHERE version = ?", (version,)
        ).fetchone()
    assert row is not None
    return _strategy_row_to_dict(row)


def activate_strategy_version(
    version: str,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Promote a PROPOSED or ARCHIVED strategy version to ACTIVE (approve or rollback)."""
    ensure_default_strategy_version(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        target = conn.execute(
            "SELECT * FROM strategy_versions WHERE version = ?", (version,)
        ).fetchone()
        if target is None:
            return None
        conn.execute(
            "UPDATE strategy_versions SET status = 'ARCHIVED' WHERE status = 'ACTIVE'"
        )
        conn.execute(
            "UPDATE strategy_versions SET status = 'ACTIVE', activated_at = ? WHERE version = ?",
            (now, version),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM strategy_versions WHERE version = ?", (version,)
        ).fetchone()
    return _strategy_row_to_dict(updated) if updated else None


def create_recommendation(
    data: dict[str, Any],
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Insert a recommendation snapshot (avoids duplicate same-day same-ticker real snapshots)."""
    init_db(db_path)
    ticker = str(data.get("ticker") or "").strip().upper()
    rec_at = str(data.get("recommended_at") or date.today().isoformat())[:10]
    is_sample = 1 if data.get("is_sample") else 0

    with get_connection(db_path) as conn:
        if not is_sample:
            dup = conn.execute(
                """
                SELECT * FROM recommendations
                WHERE ticker = ? AND recommended_at = ? AND is_sample = 0
                LIMIT 1
                """,
                (ticker, rec_at),
            ).fetchone()
            if dup is not None:
                d = dict(dup)
                d["is_sample"] = bool(d["is_sample"])
                return d

        cursor = conn.execute(
            """
            INSERT INTO recommendations (
                ticker, name, recommended_at, price_at_rec, buffett_score,
                pe_ratio, discount_pct, regime_code, reason, strategy_version,
                account_badge,
                return_1w_pct, sp500_1w_pct, alpha_1w_pct, dividends_1w_usd,
                return_1m_pct, sp500_1m_pct, alpha_1m_pct, dividends_1m_usd,
                return_3m_pct, sp500_3m_pct, alpha_3m_pct, dividends_3m_usd,
                outcome_status, is_sample, last_scored_at
            ) VALUES (
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                ticker,
                str(data.get("name") or ticker),
                rec_at,
                float(data.get("price_at_rec") or 0.0),
                int(data.get("buffett_score") or 0),
                data.get("pe_ratio"),
                float(data.get("discount_pct") or 0.0),
                str(data.get("regime_code") or "NEUTRAL"),
                str(data.get("reason") or ""),
                str(data.get("strategy_version") or "v1.0"),
                str(data.get("account_badge") or ""),
                data.get("return_1w_pct"),
                data.get("sp500_1w_pct"),
                data.get("alpha_1w_pct"),
                float(data.get("dividends_1w_usd") or 0.0),
                data.get("return_1m_pct"),
                data.get("sp500_1m_pct"),
                data.get("alpha_1m_pct"),
                float(data.get("dividends_1m_usd") or 0.0),
                data.get("return_3m_pct"),
                data.get("sp500_3m_pct"),
                data.get("alpha_3m_pct"),
                float(data.get("dividends_3m_usd") or 0.0),
                str(data.get("outcome_status") or "PENDING"),
                is_sample,
                str(data.get("last_scored_at") or ""),
            ),
        )
        conn.commit()
        new_id = int(cursor.lastrowid)
        row = conn.execute("SELECT * FROM recommendations WHERE id = ?", (new_id,)).fetchone()
    d = dict(row)
    d["is_sample"] = bool(d["is_sample"])
    return d


def list_recommendations(
    limit: int = 50,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM recommendations ORDER BY recommended_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{**dict(r), "is_sample": bool(r["is_sample"])} for r in rows]


def update_recommendation_scores(
    rec_id: int,
    scores: dict[str, Any],
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    init_db(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE recommendations
            SET return_1w_pct = ?, sp500_1w_pct = ?, alpha_1w_pct = ?, dividends_1w_usd = ?,
                return_1m_pct = ?, sp500_1m_pct = ?, alpha_1m_pct = ?, dividends_1m_usd = ?,
                return_3m_pct = ?, sp500_3m_pct = ?, alpha_3m_pct = ?, dividends_3m_usd = ?,
                outcome_status = ?, last_scored_at = ?
            WHERE id = ?
            """,
            (
                scores.get("return_1w_pct"),
                scores.get("sp500_1w_pct"),
                scores.get("alpha_1w_pct"),
                float(scores.get("dividends_1w_usd") or 0.0),
                scores.get("return_1m_pct"),
                scores.get("sp500_1m_pct"),
                scores.get("alpha_1m_pct"),
                float(scores.get("dividends_1m_usd") or 0.0),
                scores.get("return_3m_pct"),
                scores.get("sp500_3m_pct"),
                scores.get("alpha_3m_pct"),
                float(scores.get("dividends_3m_usd") or 0.0),
                str(scores.get("outcome_status") or "PENDING"),
                now,
                rec_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM recommendations WHERE id = ?", (rec_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["is_sample"] = bool(d["is_sample"])
    return d


def delete_sample_recommendations(db_path: str | Path | None = None) -> int:
    """Delete all sample recommendation records so real data never mixes with test data."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM recommendations WHERE is_sample = 1")
        conn.commit()
        return int(cursor.rowcount)


def create_trade_log(
    data: dict[str, Any],
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    init_db(db_path)
    action = str(data.get("action") or "").strip().upper()
    if action not in ("BUY", "SELL"):
        raise ValueError("매매 구분은 BUY(매수) 또는 SELL(매도)만 가능합니다.")
    ticker = str(data.get("ticker") or "").strip().upper()
    name = str(data.get("name") or ticker).strip()
    if not name:
        raise ValueError("종목명 또는 티커를 입력해 주세요.")
    currency = str(data.get("currency") or "USD").strip().upper()
    if currency not in CURRENCIES:
        raise ValueError(f"지원하지 않는 통화입니다: {currency}")
    quantity = _to_float(data.get("quantity"), 0.0)
    price = _to_float(data.get("price"), 0.0)
    if quantity <= 0 or price <= 0:
        raise ValueError("수량과 가격은 0보다 커야 합니다.")
    trade_date = str(data.get("trade_date") or date.today().isoformat()).strip()[:10]
    date.fromisoformat(trade_date)
    now = _now_iso()

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO trade_logs (
                trade_date, action, ticker, name, account_name,
                currency, quantity, price, memo, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_date,
                action,
                ticker,
                name,
                str(data.get("account_name") or "토스증권").strip(),
                currency,
                quantity,
                price,
                str(data.get("memo") or "").strip(),
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM trade_logs WHERE id = ?", (int(cursor.lastrowid),)
        ).fetchone()
    return dict(row)


def list_trade_logs(
    limit: int = 50,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM trade_logs ORDER BY trade_date DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_trade_log(trade_id: int, db_path: str | Path | None = None) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM trade_logs WHERE id = ?", (trade_id,))
        conn.commit()
        return cursor.rowcount > 0
