"""PR에서 예약·전화 PostgreSQL 통합 시험(Booking Phone DB)이 필요한지 판별한다."""

import os
import subprocess
from collections.abc import Iterable
from pathlib import Path

EXACT_PATHS = frozenset(
    {
        ".github/workflows/ci.yml",
        "alembic.ini",
        "docker-compose.yml",
        "pyproject.toml",
        "uv.lock",
        "app/__init__.py",
        "app/developer_openapi.py",
        "app/main.py",
        "app/playground.py",
        "app/integration/__init__.py",
        "app/integration/agenda.py",
        "app/integration/google_login.py",
        "app/integration/notice_text.py",
        "app/integration/notice_times.py",
        "app/integration/notices.py",
        "app/integration/oauth.py",
        "app/integration/social_login.py",
        "app/integration/widget_store.py",
        "app/integration/connectors/__init__.py",
        "app/integration/connectors/_api.py",
        "app/integration/connectors/google_calendar.py",
        "app/integration/connectors/kat.py",
        "app/integration/connectors/schedule.py",
        "app/integration/connectors/widget_calendar.py",
        "app/interaction/__init__.py",
        "app/interaction/account.py",
        "app/interaction/agenda.py",
        "app/interaction/answer_reports.py",
        "app/interaction/apns.py",
        "app/interaction/booking.py",
        "app/interaction/booking_inbox.py",
        "app/interaction/booking_outbox.py",
        "app/interaction/booking_partner.py",
        "app/interaction/booking_phone.py",
        "app/interaction/clinic.py",
        "app/interaction/fcm.py",
        "app/interaction/inbox.py",
        "app/interaction/inquiry.py",
        "app/interaction/mobile_cart.py",
        "app/interaction/mobile_route.py",
        "app/interaction/mobile_use.py",
        "app/interaction/phone.py",
        "app/interaction/push_failure.py",
        "app/interaction/router.py",
        "app/interaction/widget_provider.py",
        "app/interaction/widgets.py",
        "app/runtime/__init__.py",
        "app/runtime/activity.py",
        "app/runtime/chat_decision.py",
        "app/runtime/chat_preferences.py",
        "app/runtime/chat_reply.py",
        "app/runtime/chat_transport.py",
        "app/runtime/checkpoint.py",
        "app/runtime/checks.py",
        "app/runtime/clarification.py",
        "app/runtime/completion.py",
        "app/runtime/demo.py",
        "app/runtime/demo_conflict.py",
        "app/runtime/events.py",
        "app/runtime/executor.py",
        "app/runtime/grants.py",
        "app/runtime/graph.py",
        "app/runtime/planner.py",
        "app/runtime/previews.py",
        "app/runtime/proposal_source.py",
        "app/runtime/recovery.py",
        "app/runtime/router.py",
        "app/runtime/routing.py",
        "app/runtime/run_records.py",
        "app/runtime/runs.py",
        "app/runtime/state.py",
        "app/runtime/steps.py",
        "app/runtime/trace.py",
        "app/runtime/widget_work.py",
        "tools/ci_booking_phone.py",
        "tools/ci_reuse.py",
        "tools/ci_scope.py",
        "tools/ci_test_report.py",
        "tests/conftest.py",
        "tests/interaction/test_phone.py",
        "tests/runtime/__init__.py",
        "tests/runtime/api_helpers.py",
        "tests/runtime/conftest.py",
        "tests/runtime/openai_helpers.py",
        "tests/runtime/run_helpers.py",
        "tests/runtime/test_bedrock.py",
        "tests/runtime/test_booking_confirm_calls.py",
        "tests/runtime/test_booking_inbox.py",
        "tests/runtime/test_booking_inquiries.py",
        "tests/runtime/test_booking_registry.py",
        "tests/runtime/test_booking_reoffer.py",
        "tests/runtime/test_clinic.py",
        "tests/runtime/test_google_login.py",
        "tests/runtime/test_inbox_journey.py",
        "tests/runtime/test_notice_proposals.py",
    }
)

PREFIXES = (
    "app/contracts/",
    "app/core/",
    "app/memory/",
    "app/proactivity/",
    "app/runtime/check_",
    "migrations/",
    "tools/memory_lab/",
    "tools/phone_lab/",
)


def needs_booking_phone(paths: Iterable[str]) -> bool:
    """변경 경로 중 예약·전화 통합 시험과 연결된 파일이 하나라도 있으면 True."""
    for raw in paths:
        path = raw.replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        path = path.lstrip("/")
        if path in EXACT_PATHS or path.startswith(PREFIXES):
            return True
    return False


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        timeout=15,
    )
    return result.stdout


def pr_changed_paths(repo: Path) -> list[str]:
    """PR 임시 머지 커밋(HEAD^1..HEAD)의 변경 파일 목록을 읽는다.

    이름 변경 시 이전·새 경로를 모두 검사하고, 공백·비ASCII 경로를 이스케이프 없이 읽는다.
    """
    _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^1")
    _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^2")
    raw = _git(repo, "diff", "--name-only", "-z", "--no-renames", "HEAD^1", "HEAD")
    return [entry.decode("utf-8") for entry in raw.split(b"\0") if entry]


def should_run(event_name: str, repo: Path = Path(".")) -> tuple[bool, str]:
    """판별할 수 없거나 PR이 아니면 안전하게 실행(True)한다."""
    if event_name != "pull_request":
        return True, f"이벤트({event_name})는 예약·전화 DB 검사를 항상 대상으로 둡니다."
    try:
        paths = pr_changed_paths(repo)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        print(
            f"::warning::PR 변경 경로 판별 실패 ({type(exc).__name__}). "
            "Booking Phone DB 검사를 실행합니다."
        )
        return True, "변경 경로를 확인할 수 없어 안전하게 Booking Phone DB를 실행합니다."
    if needs_booking_phone(paths):
        return True, "예약·전화 또는 공통 Runtime 경로가 바뀌어 Booking Phone DB를 실행합니다."
    return False, "예약·전화 경로 변경이 없어 PR에서는 Booking Phone DB를 건너뜁니다."


def main() -> None:
    env = os.environ
    run, summary = should_run(
        env.get("GITHUB_EVENT_NAME", ""), Path(env.get("GITHUB_WORKSPACE", "."))
    )
    value = "true" if run else "false"
    if output := env.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as out:
            print(f"booking_phone={value}", file=out)
    if step_summary := env.get("GITHUB_STEP_SUMMARY"):
        with open(step_summary, "a", encoding="utf-8") as out:
            print(summary, file=out)
    print(summary)


if __name__ == "__main__":
    main()
