"""One-click migration script: Local SQLite -> Cloud PostgreSQL (Supabase DATABASE_URL)."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.database import (  # noqa: E402
    get_connection,
    init_db,
    is_postgres_url,
    mask_db_url,
    resolve_db_path,
)

MIGRATION_TABLES: tuple[str, ...] = (
    "assets",
    "trade_logs",
    "strategy_versions",
    "recommendations",
    "portfolio_diagnoses",
    "screener_runs",
    "urgent_alert_logs",
    "app_meta",
)

TABLES_WITH_ID_SEQ = {
    "assets",
    "trade_logs",
    "strategy_versions",
    "recommendations",
    "portfolio_diagnoses",
    "screener_runs",
    "urgent_alert_logs",
}


def _read_sqlite_table(sqlite_path: Path, table: str) -> tuple[list[str], list[dict[str, Any]]]:
    conn = sqlite3.connect(str(sqlite_path))
    conn.row_factory = sqlite3.Row
    try:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if not exists:
            return [], []
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        if not rows:
            return [], []
        cols = list(rows[0].keys())
        return cols, [dict(r) for r in rows]
    finally:
        conn.close()


def migrate_sqlite_to_target(
    *,
    source_sqlite: str | Path | None = None,
    target_db: str | Path | None = None,
    replace: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy all local SQLite tables (assets, trades, strategies, etc.) to target DB."""
    load_dotenv(override=True)
    src_path = resolve_db_path(source_sqlite)
    if not src_path.exists():
        return {
            "ok": False,
            "message": f"원본 로컬 SQLite 파일을 찾을 수 없습니다: {src_path}",
            "counts": {},
        }

    tgt = target_db if target_db is not None else os.getenv("DATABASE_URL", "").strip()
    if not tgt:
        return {
            "ok": False,
            "message": (
                "대상 클라우드 DB 주소(DATABASE_URL)가 설정되지 않았습니다. "
                ".env 파일에 Supabase DATABASE_URL을 입력하거나 --target 옵션을 지정해 주세요."
            ),
            "counts": {},
        }

    target_is_pg = is_postgres_url(str(tgt))
    source_counts: dict[str, int] = {}
    table_data: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}

    for table in MIGRATION_TABLES:
        cols, rows = _read_sqlite_table(src_path, table)
        source_counts[table] = len(rows)
        table_data[table] = (cols, rows)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "source": str(src_path),
            "target": mask_db_url(str(tgt)),
            "counts": source_counts,
            "message": f"[드라이런] 이관 대상 총 {sum(source_counts.values())}건 확인 완료",
        }

    init_db(tgt)
    migrated_counts: dict[str, int] = {}
    skipped_tables: list[str] = []

    with get_connection(tgt) as conn:
        for table in MIGRATION_TABLES:
            cols, rows = table_data[table]
            if not rows:
                migrated_counts[table] = 0
                continue

            existing_cnt = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()["cnt"]
            if existing_cnt > 0 and not replace:
                # strategy_versions는 기본 v1.0 1건만 있고 원본에 더 있으면 replace 허용
                if not (table == "strategy_versions" and existing_cnt == 1 and len(rows) >= 1):
                    skipped_tables.append(f"{table}({existing_cnt}건 존재)")
                    migrated_counts[table] = 0
                    continue

            conn.execute(f"DELETE FROM {table}")
            col_list = ", ".join(cols)
            placeholders = ", ".join("?" for _ in cols)
            insert_sql = f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})"

            for row in rows:
                vals = [row[c] for c in cols]
                conn.execute(insert_sql, vals)
            migrated_counts[table] = len(rows)

            if target_is_pg and table in TABLES_WITH_ID_SEQ:
                conn.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table}), 1), true)"
                )

        conn.commit()

    total_moved = sum(migrated_counts.values())
    skip_note = f" (이미 데이터가 있어 스킵: {', '.join(skipped_tables)} — 덮어쓰려면 --replace 사용)" if skipped_tables else ""
    return {
        "ok": True,
        "dry_run": False,
        "source": str(src_path),
        "target": mask_db_url(str(tgt)),
        "counts": migrated_counts,
        "skipped_tables": skipped_tables,
        "message": f"클라우드 DB 마이그레이션 완료: 총 {total_moved}건 이관{skip_note}",
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="로컬 SQLite 데이터를 클라우드 PostgreSQL(Supabase)로 일괄 이관합니다."
    )
    parser.add_argument("--source", type=str, default="", help="원본 SQLite 파일 경로 (기본: data/fund_manager.db)")
    parser.add_argument("--target", type=str, default="", help="대상 DATABASE_URL (기본: .env의 DATABASE_URL)")
    parser.add_argument("--dry-run", action="store_true", help="실제 쓰기 없이 이관 건수만 미리 확인")
    parser.add_argument("--replace", action="store_true", help="클라우드 DB 기존 데이터를 지우고 로컬 데이터로 덮어쓰기")
    args = parser.parse_args()

    res = migrate_sqlite_to_target(
        source_sqlite=args.source or None,
        target_db=args.target or None,
        replace=args.replace,
        dry_run=args.dry_run,
    )
    print(res["message"])
    for tbl, cnt in res.get("counts", {}).items():
        print(f"  - {tbl}: {cnt}건")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
