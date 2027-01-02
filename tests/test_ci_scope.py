"""PR 경로별 4개 선택 잡(DB·Chromium) 판별, 3개 머지 후 실행 잡 PR 상시 제외, 거짓 음성 방지, fail-safe와 격리 CLI를 검증한다."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools import ci_scope
from tools.ci_scope import (
    SELECTIVE_KEYS,
    pr_changed_paths,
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
    (origin / "tests" / "interaction" / "computer_use").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    (origin / "tests" / "interaction" / "computer_use" / "test_masking.py").write_text(
        "assert True\n", encoding="utf-8"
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
        "tests/runtime/test_booking_confirm_calls.py",
        "tools/real_order/shop_candidates.js",
        "tools/real_order/shop_read.js",
        "tools/real_order/shop_browser.js",
        "tools/real_order/navigation.py",
        "tests/integration/test_real_order_browser.py",
    ],
)
def test_unrelated_and_merge_only_paths_skip_all_four_pr_selective_jobs(path):
    for merge_only_key in ("booking_phone", "playground_ui", "browser_orders_ui"):
        assert merge_only_key not in SELECTIVE_KEYS
    assert select_jobs([path]) == {key: False for key in SELECTIVE_KEYS}
    assert select_jobs([]) == {key: False for key in SELECTIVE_KEYS}


@pytest.mark.parametrize(
    ("path", "expected_true"),
    [
        ("tests/interaction/computer_use/test_masking.py", {"browser_agent_ui"}),
        ("tests/memory/test_conversation.py", {"memory_db"}),
        ("tests/proactivity/test_worker.py", {"memory_db"}),
        ("tests/runtime/queue/test_pool.py", {"runtime_queue_db"}),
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
        "tools/ci_reuse.py",
        "tools/ci_test_report.py",
        "app/__init__.py",
        "app/contracts/operations.py",
        "app/core/gateway.py",
        "./app/core/config.py",
        "app\\core\\config.py",
    ],
)
def test_global_infra_and_core_paths_trigger_all_four_pr_selective_jobs(path):
    selected = select_jobs([path])
    assert selected == {key: True for key in SELECTIVE_KEYS}
    for merge_only_key in ("booking_phone", "playground_ui", "browser_orders_ui"):
        assert merge_only_key not in selected


@pytest.mark.parametrize(
    "path",
    [
        "docker-compose.yml",
        "alembic.ini",
        "migrations/versions/0005_device_claims.py",
        "tools/memory_lab/db.py",
    ],
)
def test_db_common_paths_trigger_all_three_pr_db_jobs(path):
    selected = select_jobs([path])
    for db_key in ("memory_db", "runtime_db", "runtime_queue_db"):
        assert selected[db_key] is True
    assert selected["browser_agent_ui"] is False


@pytest.mark.parametrize(
    ("path", "required_true"),
    [
        ("app/proactivity/store.py", {"memory_db", "runtime_db"}),
        ("app/runtime/chat_preferences.py", {"memory_db", "runtime_db"}),
        (
            "tests/runtime/run_helpers.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "browser_agent_ui",
            },
        ),
        ("app/deploy_check.py", {"runtime_db"}),
        ("app/runtime/queue/pool.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/test_playground_queue.py", {"runtime_db", "runtime_queue_db"}),
        ("tests/runtime/test_booking_inquiries.py", {"runtime_db"}),
        ("app/interaction/phone.py", {"runtime_db"}),
        ("tests/interaction/test_phone.py", {"runtime_db"}),
        ("tools/real_order/decision.py", {"memory_db"}),
        ("tools/real_order/photo.py", {"memory_db"}),
        ("tests/interaction/computer_use/test_read_tools.py", {"runtime_db", "browser_agent_ui"}),
        (
            "app/interaction/computer_use/transport.py",
            {"runtime_db", "browser_agent_ui"},
        ),
        ("app/runtime/queued_turn.py", {"runtime_db", "runtime_queue_db"}),
        ("app/runtime/resume_turn.py", {"runtime_db", "runtime_queue_db"}),
        ("app/runtime/worker_turn.py", {"runtime_db", "runtime_queue_db"}),
        ("app/websocket_v1/recovery.py", {"runtime_db", "runtime_queue_db"}),
        ("app/interaction/task_skills.py", {"runtime_db", "browser_agent_ui"}),
        (
            "app/runtime/graph.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "browser_agent_ui",
            },
        ),
        (
            "app/runtime/steps.py",
            {
                "runtime_db",
                "runtime_queue_db",
                "browser_agent_ui",
            },
        ),
        ("app/interaction/answer_reports.py", {"runtime_db"}),
        (
            "app/integration/connectors/schedule.py",
            {"memory_db", "runtime_db", "browser_agent_ui"},
        ),
        (
            "app/runtime/read_loop.py",
            {
                "runtime_db",
                "runtime_queue_db",
                "browser_agent_ui",
            },
        ),
        (
            "app/runtime/read_hybrid.py",
            {"runtime_db", "runtime_queue_db", "browser_agent_ui"},
        ),
        ("app/runtime/playground_read.py", {"runtime_db", "runtime_queue_db"}),
        (
            "app/runtime/activity.py",
            {"runtime_db", "runtime_queue_db"},
        ),
        (
            "app/memory/conversation.py",
            {"memory_db", "runtime_db", "runtime_queue_db"},
        ),
        ("examples/notifications/dental.json", {"memory_db"}),
        (
            "app/runtime/routing.py",
            {
                "memory_db",
                "runtime_db",
                "runtime_queue_db",
                "browser_agent_ui",
            },
        ),
        (
            "app/interaction/computer_use/title.py",
            {"runtime_db", "browser_agent_ui"},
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
    # 이름 변경(관련 → 무관 경로, 비ASCII 이름 포함)도 이전 경로를 감지해 browser_agent_ui를 켠다.
    def rename_change(repo: Path):
        (repo / "tests" / "interaction" / "computer_use" / "test_masking.py").rename(
            repo / "docs" / "화면 마스킹 (초안).md"
        )

    origin = _make_merge_repo(tmp_path, rename_change)
    depth2 = tmp_path / "depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{origin}", str(depth2)],
        check=True,
        capture_output=True,
    )
    changed = pr_changed_paths(depth2)
    assert "tests/interaction/computer_use/test_masking.py" in changed
    assert "docs/화면 마스킹 (초안).md" in changed
    selected, summary = resolve_scope("pull_request", depth2)
    assert selected["browser_agent_ui"] is True
    assert selected["memory_db"] is False
    assert "실행(browser_agent_ui)" in summary
    active_part = summary.split(" / ")[0]
    for merge_only_key in ("booking_phone", "playground_ui", "browser_orders_ui"):
        assert merge_only_key not in active_part

    # 관련 파일 단독 삭제(unlink)도 감지해 해당 선택 잡을 켠다.
    def delete_change(repo: Path):
        (repo / "tests" / "interaction" / "computer_use" / "test_masking.py").unlink()

    del_origin = _make_merge_repo(tmp_path / "del", delete_change)
    del_depth2 = tmp_path / "del_depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{del_origin}", str(del_depth2)],
        check=True,
        capture_output=True,
    )
    del_selected, _ = resolve_scope("pull_request", del_depth2)
    assert del_selected["browser_agent_ui"] is True
    assert del_selected["memory_db"] is False

    # depth=1 얕은 클론, 비-git 디렉터리, 비-PR 이벤트, git 타임아웃·디코딩 오류는 모두 4개 전체 True.
    depth1 = tmp_path / "depth1"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{origin}", str(depth1)],
        check=True,
        capture_output=True,
    )
    shallow_selected, shallow_summary = resolve_scope("pull_request", depth1)
    assert shallow_selected == {key: True for key in SELECTIVE_KEYS}
    assert "4개 선택 잡" in shallow_summary
    assert "6개" not in shallow_summary and "7개" not in shallow_summary
    assert resolve_scope("pull_request", tmp_path)[0] == {key: True for key in SELECTIVE_KEYS}
    for event in ("push", "workflow_dispatch", ""):
        ev_selected, ev_summary = resolve_scope(event, depth2)
        assert ev_selected == {key: True for key in SELECTIVE_KEYS}
        assert "6개" not in ev_summary and "7개" not in ev_summary
    for exc in (
        FileNotFoundError("git"),
        subprocess.TimeoutExpired(["git"], 15),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
    ):
        monkeypatch.setattr(
            ci_scope, "pr_changed_paths", lambda _repo, err=exc: (_ for _ in ()).throw(err)
        )
        err_selected, err_summary = resolve_scope("pull_request", depth2)
        assert err_selected == {key: True for key in SELECTIVE_KEYS}
        assert "4개 선택 잡" in err_summary
        assert "6개" not in err_summary and "7개" not in err_summary


def _run_isolated_cli(repo: Path, tmp_path: Path, name: str) -> tuple[dict[str, str], str, str]:
    output_file = tmp_path / f"{name}_output.txt"
    summary_file = tmp_path / f"{name}_summary.txt"
    env = os.environ | {
        "PYTHONPATH": "/nonexistent",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_WORKSPACE": str(repo),
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_STEP_SUMMARY": str(summary_file),
    }
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "tools/ci_scope.py")],
        cwd=tmp_path,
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


def test_isolated_cli_writes_four_outputs_and_never_schedules_merge_only_jobs_on_pr(tmp_path):
    merge_only_keys = ("booking_phone", "playground_ui", "browser_orders_ui")

    # (a) 머지 후 실행 3개 잡 전용 경로만 변경한 PR: 4개 모두 false, 3개 키 미출력.
    def merge_only_files(repo: Path):
        (repo / "app" / "web").mkdir(parents=True, exist_ok=True)
        (repo / "app" / "web" / "playground.js").write_text("// updated\n", encoding="utf-8")
        (repo / "tools" / "real_order").mkdir(parents=True, exist_ok=True)
        (repo / "tools" / "real_order" / "shop_candidates.js").write_text(
            "// js\n", encoding="utf-8"
        )
        (repo / "tests" / "runtime").mkdir(parents=True, exist_ok=True)
        (repo / "tests" / "runtime" / "test_booking_confirm_calls.py").write_text(
            "# booking\n", encoding="utf-8"
        )

    skip_origin = _make_merge_repo(tmp_path / "skip", merge_only_files)
    skip_clone = tmp_path / "skip_clone"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{skip_origin}", str(skip_clone)],
        check=True,
        capture_output=True,
    )
    skip_out, skip_summary, _ = _run_isolated_cli(skip_clone, tmp_path, "skip")
    assert skip_out == {key: "false" for key in SELECTIVE_KEYS}
    for key in merge_only_keys:
        assert key not in skip_out
    assert "건너뜁니다" in skip_summary and "6개" not in skip_summary and "7개" not in skip_summary

    # (b) DB 공통 경로(migrations/...) 변경 PR: DB 3개만 true, browser_agent_ui false.
    def db_common_change(repo: Path):
        (repo / "migrations" / "versions").mkdir(parents=True, exist_ok=True)
        (repo / "migrations" / "versions" / "0099_test.py").write_text(
            "# migration\n", encoding="utf-8"
        )

    db_origin = _make_merge_repo(tmp_path / "db", db_common_change)
    db_clone = tmp_path / "db_clone"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{db_origin}", str(db_clone)],
        check=True,
        capture_output=True,
    )
    db_out, db_summary, _ = _run_isolated_cli(db_clone, tmp_path, "db")
    assert db_out == {
        "memory_db": "true",
        "runtime_db": "true",
        "runtime_queue_db": "true",
        "browser_agent_ui": "false",
    }
    for key in merge_only_keys:
        assert key not in db_summary.split(" / ")[0]

    # (c) 전역 공통 경로(pyproject.toml) 변경 PR: 4개 모두 true, 3개 키 미출력·6/7개 미표기.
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
    for key in merge_only_keys:
        assert key not in global_out
    assert (
        "4개 선택 잡" in global_summary
        and "6개" not in global_summary
        and "7개" not in global_summary
    )

    # (d) depth=1 얕은 클론 fail-safe: 4개 모두 true, 3개 키 미출력·경고 문구도 4개 기준.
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
    for key in merge_only_keys:
        assert key not in shallow_out
    assert (
        "4개 선택 잡" in shallow_summary
        and "6개" not in shallow_stdout
        and "7개" not in shallow_stdout
    )

    # (e) 다중 커밋 PR(첫 커밋 queue test, 둘째 커밋 docs): runtime_queue_db만 true.
    origin = tmp_path / "origin_cli"
    origin.mkdir()
    _git(origin, "init", "-b", "dev")
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "user.email", "test@example.invalid")
    (origin / "docs").mkdir()
    (origin / "tests" / "runtime" / "queue").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "base")

    # 비-머지 일반 커밋은 안전하게 4개 전체 True.
    assert resolve_scope("pull_request", origin)[0] == {key: True for key in SELECTIVE_KEYS}

    _git(origin, "checkout", "-b", "multi-commit")
    (origin / "tests" / "runtime" / "queue" / "test_pool.py").write_text(
        "# pool\n", encoding="utf-8"
    )
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "first commit touches queue test")
    (origin / "docs" / "readme.md").write_text("updated\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "second commit touches docs only")
    # 선형 비-머지 커밋(HEAD^1은 있지만 HEAD^2는 없음)도 안전하게 4개 전체 True.
    with pytest.raises(subprocess.CalledProcessError):
        pr_changed_paths(origin)
    assert resolve_scope("pull_request", origin)[0] == {key: True for key in SELECTIVE_KEYS}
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
        "runtime_queue_db": "true",
        "browser_agent_ui": "false",
    }
    assert "실행(runtime_queue_db)" in summary
    for key in merge_only_keys:
        assert key not in summary.split(" / ")[0]
