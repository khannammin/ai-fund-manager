"""Phase 3 & 4: Weekly Total-Return Scoring + First-Sunday Monthly AI Self-Diagnosis & Discord Report."""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.discord_notifier import send_evolution_review_report  # noqa: E402
from core.evolution import (  # noqa: E402
    build_evolution_dashboard,
    run_ai_self_diagnosis,
    score_all_recommendations,
)


def is_first_sunday_kst(ref_date: date | None = None) -> bool:
    """Return True if ref_date (KST today by default) is the first Sunday of the month (day 1..7)."""
    d = ref_date or datetime.now(ZoneInfo("Asia/Seoul")).date()
    return d.weekday() == 6 and 1 <= d.day <= 7


def run_monthly_review_job(
    *,
    weekly_schedule: bool = False,
    force_diagnosis: bool = False,
    notify: bool = False,
    today: date | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Score 1W/1M/3M Total Return + S&P500 Alpha; run monthly AI self-diagnosis on 1st Sunday or when forced."""
    score_result = score_all_recommendations(db_path=db_path, today=today)
    should_diagnose = force_diagnosis or (not weekly_schedule) or is_first_sunday_kst(today)

    proposed: dict[str, Any] | None = None
    diff_rows: list[dict[str, Any]] = []
    source_label = ""

    if should_diagnose:
        diag_result = run_ai_self_diagnosis(db_path=db_path)
        proposed = diag_result["proposed"]
        diff_rows = diag_result["diff"]
        report = proposed.get("diagnosis_report") or {}
        source_label = report.get("source_label", "규칙 기반 분석 (폴백)")

    dashboard = build_evolution_dashboard(db_path=db_path)
    active_version = dashboard["active_strategy"]["version"]
    scorecard = dashboard["scorecard"]

    notified = False
    notify_msg = ""
    if notify and (proposed is not None or score_result["updated_count"] > 0):
        dispatch = send_evolution_review_report(
            score_result=score_result,
            scorecard=scorecard,
            active_version=active_version,
            proposed=proposed,
            diff_rows=diff_rows,
        )
        notified = bool(dispatch.get("ok"))
        notify_msg = dispatch.get("message", "")

    if proposed is not None:
        msg = (
            f"총수익률 채점({score_result['updated_count']}건 갱신) 및 "
            f"월간 AI 자가진단 {proposed['version']} 제안 완료 (승인 대기)"
        )
    else:
        msg = (
            f"주간 총수익률 채점 완료 ({score_result['updated_count']}건 갱신) · "
            "첫째 주 일요일이 아니므로 월간 AI 자가진단은 스킵했습니다."
        )

    return {
        "ok": True,
        "updated_scores": score_result["updated_count"],
        "ran_diagnosis": proposed is not None,
        "proposed_version": proposed["version"] if proposed else None,
        "change_summary": proposed["change_summary"] if proposed else "",
        "source_label": source_label,
        "notified": notified,
        "notify_message": notify_msg,
        "message": msg,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="주간 총수익률 자동 채점 및 매월 첫째 주 일요일 AI 월간 자가진단 실행"
    )
    parser.add_argument(
        "--weekly-schedule",
        action="store_true",
        help="주간 스케줄 모드: 매주 채점하고 매월 첫째 주 일요일에만 월간 AI 자가진단을 실행합니다.",
    )
    parser.add_argument(
        "--force-diagnosis",
        action="store_true",
        help="날짜와 무관하게 AI 월간 자가진단까지 강제 실행합니다.",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="결과 요약을 디스코드 #정기-브리핑 채널로 발송합니다.",
    )
    args = parser.parse_args()

    res = run_monthly_review_job(
        weekly_schedule=args.weekly_schedule,
        force_diagnosis=args.force_diagnosis,
        notify=args.notify,
    )
    print(res["message"])
    if res["ran_diagnosis"]:
        print(f"변경 요약: {res['change_summary']} ({res['source_label']})")
    if res["notify_message"]:
        print(res["notify_message"])
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
