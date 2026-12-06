"""Phase 4 tests: SQLite/PostgreSQL dual adapter, cloud migration, weekly/monthly schedule & GitHub Actions."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.database import (
    activate_strategy_version,
    create_asset,
    create_proposed_strategy_version,
    create_trade_log,
    get_active_strategy_version,
    get_db_backend_info,
    init_db,
    is_postgres_mode,
    list_assets,
    list_trade_logs,
    mask_db_url,
    normalize_pg_url,
    translate_sql_for_postgres,
)
from core.discord_notifier import build_evolution_review_payload
from jobs.migrate_to_cloud import migrate_sqlite_to_target
from jobs.monthly_review import is_first_sunday_kst, run_monthly_review_job

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_dual_db_mode_detection_and_sql_translation(monkeypatch):
    # 1. DATABASE_URL 비어 있으면 로컬 SQLite 모드
    monkeypatch.setenv("DATABASE_URL", "")
    assert is_postgres_mode() is False
    assert get_db_backend_info()["backend"] == "sqlite"

    # 2. DATABASE_URL 설정 시 PostgreSQL 모드 + sslmode=require + 비밀번호 마스킹
    raw_url = "postgres://postgres.abc:MySecret99@aws-0-ap-northeast-2.pooler.supabase.com:6543/postgres"
    monkeypatch.setenv("DATABASE_URL", raw_url)
    assert is_postgres_mode() is True
    norm = normalize_pg_url(raw_url)
    assert norm.startswith("postgresql://")
    assert "sslmode=require" in norm
    masked = mask_db_url(norm)
    assert "MySecret99" not in masked
    assert "***" in masked

    # 명시적 로컬 경로 전달 시에는 env와 무관하게 SQLite 유지 (테스트/마이그레이션 안전)
    assert is_postgres_mode("local_test.db") is False

    # 3. SQLite -> PostgreSQL SQL 변환 검증
    ddl = "CREATE TABLE x (id INTEGER PRIMARY KEY AUTOINCREMENT, price REAL, note TEXT DEFAULT '?')"
    pg_ddl = translate_sql_for_postgres(ddl)
    assert "SERIAL PRIMARY KEY" in pg_ddl
    assert "DOUBLE PRECISION" in pg_ddl
    assert "DEFAULT '?'" in pg_ddl  # 문자열 내부 '?'는 유지!

    dml = "UPDATE assets SET name = :name, price = ? WHERE id = :id"
    pg_dml = translate_sql_for_postgres(dml)
    assert "%(name)s" in pg_dml
    assert "%s" in pg_dml
    assert "%(id)s" in pg_dml


def test_migrate_sqlite_to_target_preserves_assets_trades_and_strategies(tmp_path):
    src_db = tmp_path / "source.db"
    tgt_db = tmp_path / "target.db"
    init_db(src_db)

    create_asset(
        {
            "asset_type": "US_STOCK",
            "name": "애플",
            "ticker": "AAPL",
            "currency": "USD",
            "quantity": 3,
            "avg_price": 220.0,
            "current_price": 240.0,
        },
        db_path=src_db,
    )
    create_trade_log(
        {
            "action": "BUY",
            "trade_date": "2026-12-06",
            "ticker": "AAPL",
            "name": "애플",
            "quantity": 3,
            "price": 220.0,
            "currency": "USD",
            "memo": "분할 진입",
        },
        db_path=src_db,
    )
    create_proposed_strategy_version(
        version="v1.1",
        params={"min_buffett_score": 73, "min_discount_rate": 0.12, "weights": {"roe": 30, "fcf": 25, "operating_margin": 20, "growth": 10, "debt": 15}},
        diagnosis_report={"is_ai_generated": False, "source_label": "규칙 기반 분석 (폴백)"},
        change_summary="FCF 강화",
        parent_version="v1.0",
        db_path=src_db,
    )
    activate_strategy_version("v1.1", db_path=src_db)

    # 드라이런 확인
    dry = migrate_sqlite_to_target(source_sqlite=src_db, target_db=tgt_db, dry_run=True)
    assert dry["ok"] is True
    assert dry["counts"]["assets"] == 1
    assert dry["counts"]["trade_logs"] == 1
    assert not tgt_db.exists()

    # 실제 이관 확인
    moved = migrate_sqlite_to_target(source_sqlite=src_db, target_db=tgt_db, replace=True)
    assert moved["ok"] is True
    assert len(list_assets(tgt_db)) == 1
    assert len(list_trade_logs(db_path=tgt_db)) == 1
    assert get_active_strategy_version(tgt_db)["version"] == "v1.1"


def test_weekly_schedule_first_sunday_and_evolution_discord_embed(tmp_path, monkeypatch):
    # 2026-12-06은 12월 첫째 주 일요일 -> True, 12-13은 둘째 주 일요일 -> False
    assert is_first_sunday_kst(date(2026, 12, 6)) is True
    assert is_first_sunday_kst(date(2026, 12, 13)) is False
    assert is_first_sunday_kst(date(2026, 12, 7)) is False

    db_file = tmp_path / "rev.db"
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_DAILY", "https://discord.com/api/webhooks/123/abc")

    # 둘째 주 일요일 주간 스케줄: 월간 자가진단 스킵
    res_week2 = run_monthly_review_job(
        weekly_schedule=True,
        force_diagnosis=False,
        notify=False,
        today=date(2026, 12, 13),
        db_path=db_file,
    )
    assert res_week2["ok"] is True
    assert res_week2["ran_diagnosis"] is False

    # 첫째 주 일요일 주간 스케줄: 월간 자가진단 실행 + #정기-브리핑 발송
    mock_resp = MagicMock(status_code=204, text="")
    with patch("core.ai_analyst.load_dotenv"), patch(
        "core.discord_notifier.load_dotenv"
    ), patch("core.discord_notifier.requests.post", return_value=mock_resp) as mock_post:
        res_week1 = run_monthly_review_job(
            weekly_schedule=True,
            force_diagnosis=False,
            notify=True,
            today=date(2026, 12, 6),
            db_path=db_file,
        )
    assert res_week1["ok"] is True
    assert res_week1["ran_diagnosis"] is True
    assert res_week1["proposed_version"] == "v1.1"
    assert res_week1["notified"] is True
    assert mock_post.called

    # 임베드 페이로드 출처 표기 확인
    payload = build_evolution_review_payload(
        score_result={"updated_count": 2},
        scorecard={"win_rate_pct": 75.0, "scored_count": 4, "avg_total_return_pct": 6.5, "avg_alpha_pct": 3.2},
        active_version="v1.0",
        proposed={
            "version": "v1.1",
            "change_summary": "FCF 가중치 강화",
            "diagnosis_report": {
                "is_ai_generated": False,
                "source_label": "규칙 기반 분석 (폴백)",
                "diagnosis": {"what_worked": ["A"], "what_failed": ["B"], "next_month_focus": ["C"]},
            },
        },
        diff_rows=[{"label": "최소 버핏 점수", "before": "70점", "after": "72점", "changed": True}],
    )
    embed = payload["embeds"][0]
    assert "v1.1" in embed["title"]
    assert "규칙 기반" in embed["footer"]["text"]


def test_github_workflows_gitignore_and_deploy_guide():
    workflows_dir = PROJECT_ROOT / ".github" / "workflows"
    expected_specs = {
        "daily_briefing.yml": ("0 13 * * 1-5", "jobs/daily_briefing.py"),
        "realtime_monitor.yml": ("*/20 13-21 * * 1-5", "jobs/realtime_monitor.py"),
        "evolution_review.yml": ("0 11 * * 0", "jobs/monthly_review.py"),
    }
    required_secrets = (
        "secrets.GEMINI_API_KEY",
        "secrets.DISCORD_WEBHOOK_DAILY",
        "secrets.DISCORD_WEBHOOK_URGENT",
        "secrets.DATABASE_URL",
    )

    for fname, (cron_expr, script_path) in expected_specs.items():
        wf_path = workflows_dir / fname
        assert wf_path.exists(), f"Missing workflow: {fname}"
        text = wf_path.read_text(encoding="utf-8")
        assert cron_expr in text
        assert "workflow_dispatch" in text
        assert "cache: 'pip'" in text
        assert script_path in text
        for secret in required_secrets:
            assert secret in text

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    for entry in (".env", "*.db", "__pycache__/"):
        assert entry in gitignore

    deploy_guide = (PROJECT_ROOT / "DEPLOY_GUIDE.md").read_text(encoding="utf-8")
    for section in ("1단계", "2단계", "3단계", "4단계", "DATABASE_URL", "migrate_to_cloud.py"):
        assert section in deploy_guide
