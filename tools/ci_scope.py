"""PR 변경 경로를 보고 선택 실행 대상 DB·Chromium 잡(7개)의 실행 여부를 판별한다."""

import os
import subprocess
from collections.abc import Iterable
from pathlib import Path

try:
    from tools.ci_booking_phone import needs_booking_phone, pr_changed_paths
except ModuleNotFoundError:
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        "ci_booking_phone", Path(__file__).with_name("ci_booking_phone.py")
    )
    if _spec is None or _spec.loader is None:
        raise
    _module = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    needs_booking_phone = _module.needs_booking_phone
    pr_changed_paths = _module.pr_changed_paths

SELECTIVE_KEYS = (
    "memory_db",
    "runtime_db",
    "runtime_queue_db",
    "booking_phone",
    "playground_ui",
    "browser_agent_ui",
    "browser_orders_ui",
)

# 전역 공통 인프라·설정·계약·코어: 바뀌면 7개 선택 잡을 모두 실행한다.
GLOBAL_EXACT = frozenset(
    {
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "uv.lock",
        "tools/ci_scope.py",
        "tools/ci_booking_phone.py",
        "tools/ci_reuse.py",
        "tools/ci_test_report.py",
        "tests/conftest.py",
        "app/__init__.py",
    }
)
GLOBAL_PREFIXES = (
    "app/contracts/",
    "app/core/",
)

# PostgreSQL 시험 공통: 바뀌면 4개 DB 잡을 모두 실행한다.
DB_COMMON_EXACT = frozenset(
    {
        "alembic.ini",
        "docker-compose.yml",
    }
)
DB_COMMON_PREFIXES = (
    "migrations/",
    "tools/memory_lab/",
)

_MEMORY_DB_EXACT = frozenset(
    {
        "app/runtime/__init__.py",
        "app/runtime/checkpoint.py",
        "app/runtime/runs.py",
        "app/runtime/graph.py",
        "app/runtime/router.py",
        "app/runtime/state.py",
        "app/runtime/executor.py",
        "app/runtime/recovery.py",
        "app/runtime/routing.py",
        "app/runtime/chat_preferences.py",
        "app/integration/__init__.py",
        "app/integration/collect.py",
        "app/integration/gmail_mail.py",
        "app/integration/notices.py",
        "app/integration/notice_text.py",
        "app/integration/notice_times.py",
        "app/integration/agenda.py",
        "app/integration/connectors/gmail.py",
        "app/integration/connectors/google_calendar.py",
        "app/integration/connectors/calendar.py",
        "app/integration/connectors/schedule.py",
        "app/interaction/apns.py",
        "app/interaction/fcm.py",
        "app/interaction/push_failure.py",
        "tools/real_order/decision.py",
        "tools/real_order/photo.py",
        "tests/runtime/run_helpers.py",
    }
)
_MEMORY_DB_PREFIXES = (
    "app/memory/",
    "app/proactivity/",
    "examples/notifications/",
    "tests/memory/",
    "tests/proactivity/",
)

# Runtime DB 시험이 교차 import하지 않는 순수 booking 전용 테스트 6개(test_booking_inquiries.py 제외).
_BOOKING_ONLY_TESTS = frozenset(
    {
        "tests/runtime/test_booking_confirm_calls.py",
        "tests/runtime/test_booking_inbox.py",
        "tests/runtime/test_booking_registry.py",
        "tests/runtime/test_booking_reoffer.py",
        "tests/runtime/test_clinic.py",
        "tests/runtime/test_inbox_journey.py",
    }
)
_RUNTIME_DB_EXACT = frozenset(
    {
        "app/main.py",
        "app/playground.py",
        "app/developer_openapi.py",
        "app/deploy_check.py",
        "app/interaction/computer_use/agent.py",
        "app/interaction/computer_use/driver.py",
        "app/interaction/computer_use/title.py",
        "app/interaction/computer_use/transport.py",
        "tests/interaction/test_phone.py",
        "tests/interaction/computer_use/test_read_loop.py",
        "tests/interaction/computer_use/test_read_tools.py",
        "tests/runtime/queue/helpers.py",
        "tests/runtime/queue/test_recovery.py",
        "tests/runtime/queue/test_resources.py",
    }
)
_RUNTIME_DB_PREFIXES = (
    "app/runtime/",
    "app/memory/",
    "app/proactivity/",
    "app/integration/",
    "app/websocket_v1/",
)

_RUNTIME_QUEUE_EXACT = frozenset(
    {
        "app/main.py",
        "app/playground.py",
        "app/developer_openapi.py",
        "app/runtime/__init__.py",
        "app/runtime/activity.py",
        "app/runtime/queued_turn.py",
        "app/runtime/resume_turn.py",
        "app/runtime/playground_read.py",
        "app/runtime/planner.py",
        "app/runtime/grants.py",
        "app/runtime/checkpoint.py",
        "app/runtime/router.py",
        "app/runtime/runs.py",
        "app/runtime/demo.py",
        "app/runtime/clarification.py",
        "app/runtime/events.py",
        "app/runtime/graph.py",
        "app/runtime/executor.py",
        "app/runtime/recovery.py",
        "app/runtime/routing.py",
        "app/runtime/state.py",
        "app/runtime/trace.py",
        "app/runtime/run_records.py",
        "app/runtime/completion.py",
        "app/runtime/steps.py",
        "app/runtime/previews.py",
        "app/memory/conversation.py",
        "app/memory/idempotency.py",
        "app/interaction/account.py",
        "tests/runtime/__init__.py",
        "tests/runtime/conftest.py",
        "tests/runtime/run_helpers.py",
        "tests/runtime/api_helpers.py",
        "tests/runtime/openai_helpers.py",
        "tests/runtime/test_playground_queue.py",
        "tests/runtime/test_playground_websocket.py",
        "tests/runtime/test_task_progress.py",
    }
)
_RUNTIME_QUEUE_PREFIXES = (
    "app/runtime/queue/",
    "app/runtime/read_",
    "app/websocket_v1/",
    "tests/runtime/queue/",
)

_PLAYGROUND_UI_EXACT = frozenset(
    {
        "app/main.py",
        "app/playground.py",
        "app/developer_openapi.py",
        "app/interaction/account.py",
        "app/interaction/router.py",
        "app/interaction/widgets.py",
        "app/interaction/widget_provider.py",
        "app/interaction/booking.py",
        "app/interaction/booking_inbox.py",
        "app/interaction/inbox.py",
        "app/integration/google_login.py",
        "app/integration/social_login.py",
        "app/integration/files.py",
        "tests/runtime/api_helpers.py",
        "tests/runtime/run_helpers.py",
        "tests/runtime/openai_helpers.py",
        "tests/runtime/test_playground_websocket.py",
    }
)
_PLAYGROUND_UI_PREFIXES = (
    "app/web/",
    "app/websocket_v1/",
)

_BROWSER_AGENT_EXACT = frozenset(
    {
        "app/main.py",
        "app/playground.py",
        "app/interaction/task_skills.py",
        "app/interaction/web_search.py",
        "app/interaction/shopping.py",
        "app/runtime/__init__.py",
        "app/runtime/checkpoint.py",
        "app/runtime/runs.py",
        "app/runtime/graph.py",
        "app/runtime/steps.py",
        "app/runtime/demo.py",
        "app/runtime/previews.py",
        "app/runtime/routing.py",
        "app/runtime/state.py",
        "app/runtime/trace.py",
        "app/integration/connectors/schedule.py",
        "app/integration/connectors/search.py",
        "tools/browser_guide_sources.py",
        "tools/browser_guide_sources.tsv",
        "tests/interaction/__init__.py",
        "tests/interaction/conftest.py",
        "tests/runtime/run_helpers.py",
        "tests/runtime/openai_helpers.py",
    }
)
_BROWSER_AGENT_PREFIXES = (
    "app/interaction/computer_use/",
    "app/runtime/read_",
    "tests/interaction/computer_use/",
    "tools/browser_lab/",
)

_BROWSER_ORDERS_EXACT = frozenset(
    {
        "app/interaction/shopping.py",
        "app/interaction/web_search.py",
        "app/interaction/mobile_cart.py",
        "app/interaction/task_skills.py",
        "app/runtime/read_order.py",
        "app/runtime/read_loop.py",
        "app/runtime/read_plan.py",
        "app/runtime/runs.py",
        "tools/browser_guide_sources.py",
        "tools/browser_guide_sources.tsv",
    }
)
_BROWSER_ORDERS_PREFIXES = (
    "tools/real_order/",
    "app/interaction/computer_use/",
    "tests/integration/",
)


def _normalize(raw: str) -> str:
    path = raw.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _is_global(path: str) -> bool:
    return path in GLOBAL_EXACT or path.startswith(GLOBAL_PREFIXES)


def _is_db_common(path: str) -> bool:
    return path in DB_COMMON_EXACT or path.startswith(DB_COMMON_PREFIXES)


def needs_memory_db(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = _normalize(raw)
        if (
            _is_global(path)
            or _is_db_common(path)
            or path in _MEMORY_DB_EXACT
            or path.startswith(_MEMORY_DB_PREFIXES)
        ):
            return True
    return False


def needs_runtime_db(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = _normalize(raw)
        if _is_global(path) or _is_db_common(path) or path in _RUNTIME_DB_EXACT:
            return True
        if path.startswith(_RUNTIME_DB_PREFIXES):
            return True
        if path.startswith("app/interaction/") and not path.startswith(
            "app/interaction/computer_use/"
        ):
            return True
        if (
            path.startswith("tests/runtime/")
            and not path.startswith("tests/runtime/queue/")
            and path not in _BOOKING_ONLY_TESTS
        ):
            return True
    return False


def needs_runtime_queue_db(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = _normalize(raw)
        if (
            _is_global(path)
            or _is_db_common(path)
            or path in _RUNTIME_QUEUE_EXACT
            or path.startswith(_RUNTIME_QUEUE_PREFIXES)
        ):
            return True
    return False


def needs_playground_ui(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = _normalize(raw)
        if _is_global(path) or path in _PLAYGROUND_UI_EXACT:
            return True
        if path.startswith(_PLAYGROUND_UI_PREFIXES):
            return True
        if path.startswith("app/runtime/") and not path.startswith("app/runtime/queue/"):
            return True
        if path.startswith("tests/interaction/") and not path.startswith(
            "tests/interaction/computer_use/"
        ):
            return True
    return False


def needs_browser_agent_ui(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = _normalize(raw)
        if (
            _is_global(path)
            or path in _BROWSER_AGENT_EXACT
            or path.startswith(_BROWSER_AGENT_PREFIXES)
        ):
            return True
    return False


def needs_browser_orders_ui(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = _normalize(raw)
        if (
            _is_global(path)
            or path in _BROWSER_ORDERS_EXACT
            or path.startswith(_BROWSER_ORDERS_PREFIXES)
        ):
            return True
    return False


def select_jobs(paths: Iterable[str]) -> dict[str, bool]:
    """변경 경로 목록에 따라 7개 선택 잡의 실행 여부를 반환한다."""
    normalized = [_normalize(raw) for raw in paths]
    common_db = any(_is_global(path) or _is_db_common(path) for path in normalized)
    return {
        "memory_db": needs_memory_db(normalized),
        "runtime_db": needs_runtime_db(normalized),
        "runtime_queue_db": needs_runtime_queue_db(normalized),
        "booking_phone": common_db or needs_booking_phone(normalized),
        "playground_ui": needs_playground_ui(normalized),
        "browser_agent_ui": needs_browser_agent_ui(normalized),
        "browser_orders_ui": needs_browser_orders_ui(normalized),
    }


def _all_true() -> dict[str, bool]:
    return {key: True for key in SELECTIVE_KEYS}


def resolve_scope(event_name: str, repo: Path = Path(".")) -> tuple[dict[str, bool], str]:
    """판별할 수 없거나 PR이 아니면 7개 선택 잡을 모두 안전하게 실행(True)한다."""
    if event_name != "pull_request":
        return _all_true(), f"이벤트({event_name})는 7개 선택 잡을 모두 대상으로 둡니다."
    try:
        paths = pr_changed_paths(repo)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        print(
            f"::warning::PR 변경 경로 판별 실패 ({type(exc).__name__}). "
            "7개 선택 잡을 모두 실행합니다."
        )
        return _all_true(), "변경 경로를 확인할 수 없어 안전하게 7개 선택 잡을 모두 실행합니다."
    selected = select_jobs(paths)
    active = [key for key in SELECTIVE_KEYS if selected[key]]
    skipped = [key for key in SELECTIVE_KEYS if not selected[key]]
    if not active:
        return selected, "선택 실행 대상 경로 변경이 없어 PR에서는 DB·Chromium 7개 잡을 건너뜁니다."
    if not skipped:
        return selected, "공통 경로 또는 전체 영역이 바뀌어 PR에서 7개 선택 잡을 모두 실행합니다."
    return (
        selected,
        f"PR 선택 실행: 실행({', '.join(active)}) / 건너뜀({', '.join(skipped)})",
    )


def main() -> None:
    env = os.environ
    selected, summary = resolve_scope(
        env.get("GITHUB_EVENT_NAME", ""), Path(env.get("GITHUB_WORKSPACE", "."))
    )
    if output := env.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as out:
            for key in SELECTIVE_KEYS:
                print(f"{key}={'true' if selected[key] else 'false'}", file=out)
    if step_summary := env.get("GITHUB_STEP_SUMMARY"):
        with open(step_summary, "a", encoding="utf-8") as out:
            print(summary, file=out)
    print(summary)


if __name__ == "__main__":
    main()
