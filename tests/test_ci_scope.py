"""PR 경로별 6개 선택 잡(DB·Chromium) 판별, Playground UI PR 상시 제외, 거짓 음성 방지, fail-safe와 격리 CLI를 검증한다."""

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
    (origin / "tools" / "real_order").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    (origin / "tools" / "real_order" / "shop_candidates.js").write_text(
        "const x = 1;\n", encoding="utf-8"
    )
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
        "app/web/playground.js",
        "tests/interaction/test_playground_ui.py",
        "tests/interaction/test_playground_socket_live.py",
    ],
)
def test_unrelated_and_playground_only_paths_skip_all_six_pr_selective_jobs(path):
    assert "playground_ui" not in SELECTIVE_KEYS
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
def test_global_infra_and_core_paths_trigger_all_six_pr_selective_jobs(path):
    selected = select_jobs([path])
    assert selected == {key: True for key in SELECTIVE_KEYS}
    assert "playground_ui" not in selected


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
    for ui_key in ("browser_agent_ui", "browser_orders_ui"):
        assert selected[ui_key] is False


@pytest.mark.parametrize(
    ("path", "required_true"),
    [
        ("app/proactivity/store.py", {"memory_db", "runtime_db", "booking_phone"}),
        (
            "app/runtime/chat_preferences.py",
            {"memory_db", "runtime_db", "booking_phone"},
        ),
        (
            "tests/runtime/run_helpers.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
                "browser_agent_ui",
            },
        ),
        ("app/deploy_check.py", {"runtime_db"}),
        ("app/runtime/queue/pool.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/test_playground_queue.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/test_booking_inquiries.py", {"runtime_db", "booking_phone"}),
        ("tests/interaction/test_phone.py", {"runtime_db", "booking_phone"}),
        ("tests/interaction/computer_use/test_read_tools.py", {"runtime_db", "browser_agent_ui"}),
        (
            "app/interaction/computer_use/transport.py",
            {"runtime_db", "browser_agent_ui", "browser_orders_ui"},
        ),
        ("app/runtime/queued_turn.py", {"runtime_db", "runtime_queue_db"}),
        ("app/runtime/resume_turn.py", {"runtime_db", "runtime_queue_db"}),
        ("app/runtime/worker_turn.py", {"runtime_db", "runtime_queue_db"}),
        ("app/websocket_v1/recovery.py", {"runtime_db", "runtime_queue_db"}),
        ("app/interaction/task_skills.py", {"runtime_db", "browser_agent_ui", "browser_orders_ui"}),
        (
            "app/runtime/graph.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
                "browser_agent_ui",
            },
        ),
        (
            "app/runtime/steps.py",
            {
                "runtime_db",
                "runtime_queue_db",
                "booking_phone",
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
                "browser_agent_ui",
                "browser_orders_ui",
            },
        ),
        (
            "app/runtime/read_hybrid.py",
            {"runtime_db", "runtime_queue_db", "browser_agent_ui"},
        ),
        ("app/runtime/playground_read.py", {"runtime_db", "runtime_queue_db"}),
        (
            "app/runtime/activity.py",
            {"runtime_db", "runtime_queue_db", "booking_phone"},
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
    # 이름 변경(관련 → 무관 경로, 비ASCII 이름 포함)도 이전 경로를 감지해 browser_orders_ui를 켠다.
    def rename_change(repo: Path):
        (repo / "tools" / "real_order" / "shop_candidates.js").rename(
            repo / "docs" / "주문 안내 (초안).md"
        )

    origin = _make_merge_repo(tmp_path, rename_change)
    depth2 = tmp_path / "depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{origin}", str(depth2)],
        check=True,
        capture_output=True,
    )
    selected, summary = resolve_scope("pull_request", depth2)
    assert selected["browser_orders_ui"] is True
    assert selected["memory_db"] is False
    assert "실행(browser_orders_ui)" in summary
    assert "playground_ui" not in summary.split(" / ")[0]

    # 관련 파일 단독 삭제(unlink)도 감지해 해당 선택 잡을 켠다.
    def delete_change(repo: Path):
        (repo / "tools" / "real_order" / "shop_candidates.js").unlink()

    del_origin = _make_merge_repo(tmp_path / "del", delete_change)
    del_depth2 = tmp_path / "del_depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{del_origin}", str(del_depth2)],
        check=True,
        capture_output=True,
    )
    del_selected, _ = resolve_scope("pull_request", del_depth2)
    assert del_selected["browser_orders_ui"] is True
    assert del_selected["memory_db"] is False

    # depth=1 얕은 클론, 비-git 디렉터리, 비-PR 이벤트, git 타임아웃·디코딩 오류는 모두 6개 전체 True.
    depth1 = tmp_path / "depth1"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{origin}", str(depth1)],
        check=True,
        capture_output=True,
    )
    shallow_selected, shallow_summary = resolve_scope("pull_request", depth1)
    assert shallow_selected == {key: True for key in SELECTIVE_KEYS}
    assert "7개" not in shallow_summary
    assert "6개 선택 잡" in shallow_summary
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
        err_selected, err_summary = resolve_scope("pull_request", depth2)
        assert err_selected == {key: True for key in SELECTIVE_KEYS}
        assert "7개" not in err_summary


def _run_isolated_cli(repo: Path, tmp_path: Path, name: str) -> tuple[dict[str, str], str, str]:
    output_file = tmp_path / f"{name}_output.txt"
    summary_file = tmp_path / f"{name}_summary.txt"
    env = os.environ | {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_WORKSPACE": str(repo),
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
    summary = summary_file.read_text(encoding="utf-8").strip()
    assert summary in done.stdout
    return outputs, summary, done.stdout


def test_isolated_cli_writes_six_outputs_and_never_schedules_playground_ui_on_pr(tmp_path):
    # (a) Playground 화면 파일만 변경한 PR: 6개 모두 false, playground_ui 미출력.
    def web_only(repo: Path):
        (repo / "app" / "web").mkdir(parents=True, exist_ok=True)
        (repo / "app" / "web" / "playground.js").write_text("// updated\n", encoding="utf-8")

    web_origin = _make_merge_repo(tmp_path / "web", web_only)
    web_clone = tmp_path / "web_clone"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{web_origin}", str(web_clone)],
        check=True,
        capture_output=True,
    )
    web_out, web_summary, _ = _run_isolated_cli(web_clone, tmp_path, "web")
    assert web_out == {key: "false" for key in SELECTIVE_KEYS}
    assert "playground_ui" not in web_out
    assert "건너뜁니다" in web_summary and "7개" not in web_summary

    # (b) 전역 공통 경로(pyproject.toml) 변경 PR: 6개 모두 true, playground_ui 미출력·7개 미표기.
    def global_change(repo: Path):
        (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")

    global_origin = _make_merge_repo(tmp_path / "global", global_change)
    global_clone = tmp_path / "global_clone"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{global_origin}", str(global_clone)],
        check=True,
        capture_output=True,
    )
    global_out, global_summary, _ = _run_isolated_cli(global_clone, tmp_path, "global")
    assert global_out == {key: "true" for key in SELECTIVE_KEYS}
    assert "playground_ui" not in global_out
    assert "6개 선택 잡" in global_summary and "7개" not in global_summary

    # (c) depth=1 얕은 클론 fail-safe: 6개 모두 true, playground_ui 미출력·경고 문구도 6개 기준.
    shallow_clone = tmp_path / "shallow_clone"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{global_origin}", str(shallow_clone)],
        check=True,
        capture_output=True,
    )
    shallow_out, shallow_summary, shallow_stdout = _run_isolated_cli(
        shallow_clone, tmp_path, "shallow"
    )
    assert shallow_out == {key: "true" for key in SELECTIVE_KEYS}
    assert "playground_ui" not in shallow_out
    assert "6개 선택 잡" in shallow_summary and "7개" not in shallow_stdout

    # (d) 다중 커밋 PR(첫 커밋 real_order js, 둘째 커밋 docs): browser_orders_ui만 true.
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

    # 비-머지 일반 커밋은 안전하게 6개 전체 True.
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
    outputs, summary, _ = _run_isolated_cli(clone, tmp_path, "multi")
    assert outputs == {
        "memory_db": "false",
        "runtime_db": "false",
        "runtime_queue_db": "false",
        "booking_phone": "false",
        "browser_agent_ui": "false",
        "browser_orders_ui": "true",
    }
    assert "실행(browser_orders_ui)" in summary
    assert "playground_ui" not in summary.split(" / ")[0]
