"""PR 경로별 7개 선택 잡(DB·Chromium) 판별, 거짓 음성 방지, fail-safe와 격리 CLI를 검증한다."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools import ci_booking_phone, ci_scope
from tools.ci_scope import (
    DB_COMMON_EXACT,
    DB_COMMON_PREFIXES,
    GLOBAL_EXACT,
    GLOBAL_PREFIXES,
    SELECTIVE_KEYS,
    resolve_scope,
    select_jobs,
)

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def _make_merge_repo(tmp_path: Path, commit_setup) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir(parents=True)
    _git(origin, "init", "-b", "dev")
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "user.email", "test@example.invalid")
    (origin / "docs").mkdir()
    (origin / "app" / "web").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    (origin / "app" / "web" / "playground.js").write_text("const x = 1;\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "base")

    _git(origin, "checkout", "-b", "pr-branch")
    commit_setup(origin)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "pr change")

    _git(origin, "checkout", "dev")
    _git(origin, "merge", "--no-ff", "pr-branch", "-m", "merge pr")
    return origin


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/development.md",
        "docs/spec/SPEC-live-voice.md",
        "deploy/runtime_logs.py",
        "deploy/postgres-backup.sh",
        "tools/work_log/report.py",
        "tests/deploy/test_image_download.py",
        "tests/test_work_report.py",
    ],
)
def test_unrelated_paths_and_empty_diff_skip_all_seven_selective_jobs_on_pr(path):
    assert select_jobs([path]) == {key: False for key in SELECTIVE_KEYS}
    assert select_jobs([]) == {key: False for key in SELECTIVE_KEYS}


def test_global_and_db_common_constants_stay_in_sync_with_booking_phone():
    assert GLOBAL_EXACT | DB_COMMON_EXACT <= ci_booking_phone.EXACT_PATHS
    assert set(GLOBAL_PREFIXES) | set(DB_COMMON_PREFIXES) <= set(ci_booking_phone.PREFIXES)


@pytest.mark.parametrize(
    ("path", "expected_true"),
    [
        ("tools/real_order/shop_candidates.js", {"browser_orders_ui"}),
        ("tools/real_order/shop_read.js", {"browser_orders_ui"}),
        ("tools/real_order/shop_browser.js", {"browser_orders_ui"}),
        ("tools/real_order/navigation.py", {"browser_orders_ui"}),
        ("app/web/playground.js", {"playground_ui"}),
        ("tests/interaction/test_playground_ui.py", {"playground_ui"}),
        ("tests/interaction/computer_use/test_masking.py", {"browser_agent_ui"}),
        ("tests/memory/test_conversation.py", {"memory_db"}),
        ("tests/proactivity/test_worker.py", {"memory_db"}),
        ("tests/runtime/queue/test_pool.py", {"runtime_queue_db"}),
        ("tests/runtime/test_booking_confirm_calls.py", {"booking_phone"}),
        ("tests/runtime/test_retention.py", {"runtime_db"}),
    ],
)
def test_isolated_domain_changes_trigger_only_matching_selective_jobs(path, expected_true):
    selected = select_jobs([path])
    assert {key for key, run in selected.items() if run} == expected_true


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "uv.lock",
        "tests/conftest.py",
        "tools/ci_scope.py",
        "tools/ci_booking_phone.py",
        "tools/ci_reuse.py",
        "tools/ci_test_report.py",
        "app/__init__.py",
        "app/contracts/operations.py",
        "app/core/gateway.py",
        "./app/core/config.py",
        "app\\core\\config.py",
    ],
)
def test_global_infra_and_core_paths_trigger_all_seven_selective_jobs(path):
    assert select_jobs([path]) == {key: True for key in SELECTIVE_KEYS}


@pytest.mark.parametrize(
    "path",
    [
        "docker-compose.yml",
        "alembic.ini",
        "migrations/versions/0005_device_claims.py",
        "tools/memory_lab/db.py",
    ],
)
def test_db_common_paths_trigger_all_four_db_jobs(path):
    selected = select_jobs([path])
    for db_key in ("memory_db", "runtime_db", "runtime_queue_db", "booking_phone"):
        assert selected[db_key] is True
    for ui_key in ("playground_ui", "browser_agent_ui", "browser_orders_ui"):
        assert selected[ui_key] is False


@pytest.mark.parametrize(
    ("path", "required_true"),
    [
        ("app/proactivity/store.py", {"memory_db", "runtime_db", "booking_phone"}),
        (
            "app/runtime/chat_preferences.py",
            {"memory_db", "runtime_db", "booking_phone", "playground_ui"},
        ),
        (
            "tests/runtime/run_helpers.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
                "playground_ui",
                "browser_agent_ui",
            },
        ),
        ("app/deploy_check.py", {"runtime_db"}),
        ("app/runtime/queue/pool.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/test_playground_queue.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/test_booking_inquiries.py", {"runtime_db", "booking_phone"}),
        ("tests/interaction/test_phone.py", {"runtime_db", "booking_phone", "playground_ui"}),
        ("tests/interaction/computer_use/test_read_tools.py", {"runtime_db", "browser_agent_ui"}),
        (
            "app/interaction/computer_use/transport.py",
            {"runtime_db", "browser_agent_ui", "browser_orders_ui"},
        ),
        ("app/runtime/queued_turn.py", {"runtime_db", "runtime_queue_db", "playground_ui"}),
        ("app/runtime/resume_turn.py", {"runtime_db", "runtime_queue_db", "playground_ui"}),
        ("app/runtime/worker_turn.py", {"runtime_db", "runtime_queue_db", "playground_ui"}),
        ("app/websocket_v1/recovery.py", {"runtime_db", "runtime_queue_db", "playground_ui"}),
        ("app/interaction/task_skills.py", {"runtime_db", "browser_agent_ui", "browser_orders_ui"}),
        (
            "app/runtime/graph.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
                "playground_ui",
                "browser_agent_ui",
            },
        ),
        (
            "app/runtime/steps.py",
            {
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
                "playground_ui",
                "browser_agent_ui",
            },
        ),
        ("app/interaction/answer_reports.py", {"runtime_db", "booking_phone"}),
        (
            "app/integration/connectors/schedule.py",
            {"memory_db", "runtime_db", "booking_phone", "browser_agent_ui"},
        ),
        (
            "app/runtime/read_loop.py",
            {
                "runtime_db",
                "runtime_queue_db",
                "playground_ui",
                "browser_agent_ui",
                "browser_orders_ui",
            },
        ),
        (
            "app/runtime/read_hybrid.py",
            {"runtime_db", "runtime_queue_db", "playground_ui", "browser_agent_ui"},
        ),
        ("app/runtime/playground_read.py", {"runtime_db", "runtime_queue_db", "playground_ui"}),
        (
            "app/runtime/activity.py",
            {"runtime_db", "runtime_queue_db", "booking_phone", "playground_ui"},
        ),
        (
            "app/memory/conversation.py",
            {"memory_db", "runtime_db", "runtime_queue_db", "booking_phone"},
        ),
        ("examples/notifications/dental.json", {"memory_db"}),
        (
            "app/runtime/routing.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
                "playground_ui",
                "browser_agent_ui",
            },
        ),
        (
            "app/interaction/computer_use/title.py",
            {"runtime_db", "browser_agent_ui", "browser_orders_ui"},
        ),
        ("tests/interaction/computer_use/test_read_loop.py", {"runtime_db", "browser_agent_ui"}),
        ("tests/runtime/queue/helpers.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/queue/test_recovery.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/queue/test_resources.py", {"runtime_db", "runtime_queue_db"}),
    ],
)
def test_hidden_cross_module_dependencies_never_false_negative(path, required_true):
    selected = select_jobs([path])
    for key in required_true:
        assert selected[key] is True, f"{path} failed to trigger {key}"


def test_rename_delete_non_ascii_multi_commit_and_fail_safe_behaviors(tmp_path, monkeypatch):
    # 이름 변경(관련 → 무관 경로, 비ASCII 이름 포함)도 이전 경로를 감지해 playground_ui를 켠다.
    def rename_change(repo: Path):
        (repo / "app" / "web" / "playground.js").rename(repo / "docs" / "화면 안내 (초안).md")

    origin = _make_merge_repo(tmp_path, rename_change)
    depth2 = tmp_path / "depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{origin}", str(depth2)],
        check=True,
        capture_output=True,
    )
    selected, _ = resolve_scope("pull_request", depth2)
    assert selected["playground_ui"] is True
    assert selected["memory_db"] is False

    # 관련 파일 단독 삭제(unlink)도 감지해 해당 선택 잡을 켠다.
    def delete_change(repo: Path):
        (repo / "app" / "web" / "playground.js").unlink()

    del_origin = _make_merge_repo(tmp_path / "del", delete_change)
    del_depth2 = tmp_path / "del_depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{del_origin}", str(del_depth2)],
        check=True,
        capture_output=True,
    )
    del_selected, _ = resolve_scope("pull_request", del_depth2)
    assert del_selected["playground_ui"] is True
    assert del_selected["memory_db"] is False

    # depth=1 얕은 클론, 비-git 디렉터리, 비-PR 이벤트, git 타임아웃·디코딩 오류는 모두 7개 전체 True.
    depth1 = tmp_path / "depth1"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{origin}", str(depth1)],
        check=True,
        capture_output=True,
    )
    assert resolve_scope("pull_request", depth1)[0] == {key: True for key in SELECTIVE_KEYS}
    assert resolve_scope("pull_request", tmp_path)[0] == {key: True for key in SELECTIVE_KEYS}
    for event in ("push", "workflow_dispatch", ""):
        assert resolve_scope(event, depth2)[0] == {key: True for key in SELECTIVE_KEYS}
    for exc in (
        subprocess.TimeoutExpired(["git"], 15),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
    ):
        monkeypatch.setattr(
            ci_scope, "pr_changed_paths", lambda _repo, err=exc: (_ for _ in ()).throw(err)
        )
        assert resolve_scope("pull_request", depth2)[0] == {key: True for key in SELECTIVE_KEYS}


def test_isolated_cli_writes_all_seven_outputs_and_handles_multi_commit_pr(tmp_path):
    origin = tmp_path / "origin_cli"
    origin.mkdir()
    _git(origin, "init", "-b", "dev")
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "user.email", "test@example.invalid")
    (origin / "docs").mkdir()
    (origin / "tools" / "real_order").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "base")

    # 비-머지 일반 커밋은 안전하게 7개 전체 True.
    assert resolve_scope("pull_request", origin)[0] == {key: True for key in SELECTIVE_KEYS}

    _git(origin, "checkout", "-b", "multi-commit")
    (origin / "tools" / "real_order" / "shop_candidates.js").write_text("// js\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "first commit touches real_order js")
    (origin / "docs" / "readme.md").write_text("updated\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "second commit touches docs only")
    _git(origin, "checkout", "dev")
    _git(origin, "merge", "--no-ff", "multi-commit", "-m", "merge multi-commit")

    clone = tmp_path / "clone_cli"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{origin}", str(clone)],
        check=True,
        capture_output=True,
    )
    output_file = tmp_path / "github_output.txt"
    summary_file = tmp_path / "github_summary.txt"
    env = os.environ | {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_WORKSPACE": str(clone),
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_STEP_SUMMARY": str(summary_file),
    }
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "tools/ci_scope.py")],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    outputs = dict(
        line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines()
    )
    assert outputs == {
        "memory_db": "false",
        "runtime_db": "false",
        "runtime_queue_db": "false",
        "booking_phone": "false",
        "playground_ui": "false",
        "browser_agent_ui": "false",
        "browser_orders_ui": "true",
    }
    assert summary_file.read_text(encoding="utf-8").strip() == done.stdout.strip()
