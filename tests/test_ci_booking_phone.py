"""예약·전화 PostgreSQL 통합 시험의 PR 경로 판별, fail-safe와 배포 게이트 정합성을 확인한다."""

import ast
import os
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest
import yaml

from tools.ci_booking_phone import needs_booking_phone, pr_changed_paths, should_run

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
JOBS = WORKFLOW["jobs"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def _make_merge_repo(tmp_path: Path, commit_setup) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "dev")
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "user.email", "test@example.invalid")
    (origin / "docs").mkdir()
    (origin / "app" / "interaction").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    (origin / "app" / "interaction" / "phone.py").write_text("POLL = 2.5\n", encoding="utf-8")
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
        "tests/runtime/test_booking_confirm_calls.py",
        "tests/runtime/test_booking_reoffer.py",
        "tests/runtime/test_clinic.py",
        "tests/runtime/test_booking_inquiries.py",
        "tests/runtime/test_booking_inbox.py",
        "tests/runtime/test_booking_registry.py",
        "tests/runtime/test_inbox_journey.py",
        "tests/runtime/test_notice_proposals.py",
        "tests/runtime/conftest.py",
        "tests/interaction/test_phone.py",
        "app/integration/connectors/_api.py",
        "app/interaction/phone.py",
        "app/interaction/booking.py",
        "app/interaction/booking_phone.py",
        "app/interaction/inquiry.py",
        "app/interaction/mobile_cart.py",
        "app/interaction/mobile_route.py",
        "app/interaction/mobile_use.py",
        "app/runtime/chat_decision.py",
        "app/runtime/check_execution.py",
        "app/runtime/check_delivery.py",
        "app/runtime/demo.py",
        "app/runtime/demo_conflict.py",
        "app/runtime/planner.py",
        "app/runtime/widget_work.py",
        "app/contracts/operations.py",
        "app/proactivity/booking_store.py",
        "app/memory/idempotency.py",
        "tools/phone_lab/fakes.py",
        "tools/memory_lab/db.py",
        ".github/workflows/ci.yml",
        "./.github/workflows/ci.yml",
        "pyproject.toml",
        "uv.lock",
        "docker-compose.yml",
        "migrations/versions/0005_device_claims.py",
    ],
)
def test_related_paths_require_booking_phone_db(path):
    assert needs_booking_phone([path]) is True
    assert needs_booking_phone(["docs/development.md", path]) is True


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/development.md",
        "docs/spec/SPEC-live-voice.md",
        "deploy/runtime_logs.py",
        "deploy/postgres-backup.sh",
        "app/interaction/computer_use/driver.py",
        "app/runtime/queue/pool.py",
        "app/websocket_v1/commands.py",
        "app/web/playground.js",
        "tests/deploy/test_image_download.py",
        "tests/interaction/test_playground_ui.py",
        "tests/runtime/queue/test_pool.py",
        "tests/memory/test_conversation.py",
    ],
)
def test_unrelated_paths_skip_booking_phone_db_on_pr(path):
    assert needs_booking_phone([path]) is False


def test_git_diff_handles_renames_deletes_and_non_ascii_paths(tmp_path):
    def change(repo: Path):
        # 관련 파일을 무관 경로로 이름 변경해도 이전 경로를 놓치지 않아야 한다.
        (repo / "app" / "interaction" / "phone.py").rename(repo / "docs" / "전화 안내 (초안).md")

    origin = _make_merge_repo(tmp_path, change)
    clone = tmp_path / "depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{origin}", str(clone)],
        check=True,
        capture_output=True,
    )
    paths = pr_changed_paths(clone)
    assert "app/interaction/phone.py" in paths
    assert "docs/전화 안내 (초안).md" in paths
    run, _ = should_run("pull_request", clone)
    assert run is True


def test_unrelated_depth2_pr_skips_and_depth1_shallow_clone_fails_safe(tmp_path):
    def change(repo: Path):
        (repo / "docs" / "한글 공백 (문서).md").write_text("hi\n", encoding="utf-8")

    origin = _make_merge_repo(tmp_path, change)

    depth2 = tmp_path / "depth2"
    subprocess.run(
        ["git", "clone", "--depth=2", f"file://{origin}", str(depth2)],
        check=True,
        capture_output=True,
    )
    run, _ = should_run("pull_request", depth2)
    assert run is False

    depth1 = tmp_path / "depth1"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{origin}", str(depth1)],
        check=True,
        capture_output=True,
    )
    run_shallow, _ = should_run("pull_request", depth1)
    assert run_shallow is True


def test_non_pr_events_and_errors_always_fail_safe(tmp_path):
    for event in ("push", "workflow_dispatch", ""):
        assert should_run(event, tmp_path)[0] is True
    # git 저장소가 아닌 경로에서는 오류로 크래시하지 않고 실행(True)한다.
    assert should_run("pull_request", tmp_path)[0] is True


def test_multi_commit_pr_non_merge_fail_safe_and_isolated_cli_output(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "dev")
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "user.email", "test@example.invalid")
    (origin / "docs").mkdir()
    (origin / "app" / "interaction").mkdir(parents=True)
    (origin / "docs" / "readme.md").write_text("base\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "base")

    # 비-머지 커밋(HEAD^2 부재)은 안전하게 실행(True)한다.
    assert should_run("pull_request", origin)[0] is True

    # 여러 커밋이 쌓인 PR에서도 첫 커밋의 관련 변경을 놓치지 않는다.
    _git(origin, "checkout", "-b", "multi-commit-pr")
    (origin / "app" / "interaction" / "mobile_cart.py").write_text("X = 1\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "first commit touches related path")
    (origin / "docs" / "readme.md").write_text("updated\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "second commit touches docs only")
    _git(origin, "checkout", "dev")
    _git(origin, "merge", "--no-ff", "multi-commit-pr", "-m", "merge multi-commit pr")

    clone = tmp_path / "depth2"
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
        [sys.executable, "-I", str(ROOT / "tools/ci_booking_phone.py")],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert output_file.read_text(encoding="utf-8").strip() == "booking_phone=true"
    assert summary_file.read_text(encoding="utf-8").strip() == done.stdout.strip()


def _marker_names(expr: ast.expr) -> set[str]:
    names = set()
    for node in ast.walk(expr):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "mark"
        ):
            names.add(node.attr)
    return names


def test_booking_phone_marker_matches_exact_seven_runtime_modules():
    """대상 7개 파일의 runtime_db 시험은 모두 booking_phone_db를 갖고, 그 밖에는 없어야 한다."""
    expected = {
        "tests/runtime/test_booking_confirm_calls.py",
        "tests/runtime/test_booking_inbox.py",
        "tests/runtime/test_booking_inquiries.py",
        "tests/runtime/test_booking_registry.py",
        "tests/runtime/test_booking_reoffer.py",
        "tests/runtime/test_clinic.py",
        "tests/runtime/test_inbox_journey.py",
    }
    found_booking_files = set()
    for path in sorted((ROOT / "tests" / "runtime").rglob("test_*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_marks = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "pytestmark":
                        module_marks |= _marker_names(node.value)
        if "booking_phone_db" in module_marks:
            found_booking_files.add(rel)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                marks = set(module_marks)
                for dec in node.decorator_list:
                    marks |= _marker_names(dec)
                if "booking_phone_db" in marks:
                    found_booking_files.add(rel)
                    assert "runtime_db" in marks, f"{rel}::{node.name} missing runtime_db"
                if rel in expected and "runtime_db" in marks:
                    assert "booking_phone_db" in marks, (
                        f"{rel}::{node.name} missing booking_phone_db"
                    )
                if rel not in expected:
                    assert "booking_phone_db" not in marks, (
                        f"{rel}::{node.name} unexpectedly marked booking_phone_db"
                    )
    assert found_booking_files == expected


def _eval_booking_phone_job(event_name: str, booking_phone: str, run_id: str, passed: str) -> bool:
    return (event_name == "pull_request" and booking_phone != "false") or (
        event_name != "pull_request" and (run_id == "" or passed != "true")
    )


def _eval_deploy_gate(
    *,
    event_name: str,
    ref: str,
    run_id: str,
    same_range: str,
    booking_phone_passed: str,
    image_ok: bool,
    results: dict[str, str],
) -> bool:
    if any(r in ("failure", "cancelled") for r in results.values()):
        return False
    if event_name == "pull_request" or ref != "refs/heads/dev":
        return False
    if results["plan"] != "success":
        return False
    docker_ok = results["docker"] == "success" or (
        results["docker"] == "skipped" and run_id != "" and image_ok
    )
    gitleaks_ok = results["gitleaks"] == "success" or (
        results["gitleaks"] == "skipped" and run_id != "" and same_range == "true"
    )
    booking_ok = results["booking-phone-db"] == "success" or (
        results["booking-phone-db"] == "skipped" and run_id != "" and booking_phone_passed == "true"
    )
    core_ok = all(
        results[k] == "success" for k in ("check", "memory-db", "runtime-db", "playground-ui")
    ) or (
        run_id != ""
        and all(
            results[k] == "skipped" for k in ("check", "memory-db", "runtime-db", "playground-ui")
        )
    )
    return docker_ok and gitleaks_ok and booking_ok and core_ok


def test_workflow_wiring_and_deploy_gate_never_bypass_booking_phone_db():
    plan = JOBS["plan"]
    checkout = next(
        step for step in plan["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 2
    assert plan["outputs"]["booking_phone"] == "${{ steps.scope.outputs.booking_phone }}"
    assert plan["outputs"]["booking_phone_passed"] == (
        "${{ steps.reuse.outputs.booking_phone_passed }}"
    )

    booking = JOBS["booking-phone-db"]
    assert booking["name"] == "Booking Phone DB"
    assert booking["needs"] == "plan"
    assert " ".join(booking["if"].split()) == (
        "(github.event_name == 'pull_request' && needs.plan.outputs.booking_phone != 'false') || "
        "(github.event_name != 'pull_request' && "
        "(needs.plan.outputs.run_id == '' || needs.plan.outputs.booking_phone_passed != 'true'))"
    )
    booking_run = booking["steps"][-1]["run"]
    assert "-m 'runtime_db and booking_phone_db' tests/runtime" in booking_run
    for module in (
        "tests.runtime.test_booking_confirm_calls",
        "tests.runtime.test_booking_reoffer",
        "tests.runtime.test_clinic",
        "tests.runtime.test_booking_inquiries",
        "tests.runtime.test_booking_inbox",
        "tests.runtime.test_booking_registry",
        "tests.runtime.test_inbox_journey",
    ):
        assert module in booking_run

    runtime_run = JOBS["runtime-db"]["steps"][-1]["run"]
    assert "-m 'runtime_db and not booking_phone_db' tests/runtime" in runtime_run
    assert "tests.runtime.test_notice_proposals" in runtime_run

    deploy = JOBS["deploy"]
    assert "booking-phone-db" in deploy["needs"]
    deploy_if = " ".join(deploy["if"].split())
    assert (
        "(needs.booking-phone-db.result == 'success' || "
        "(needs.booking-phone-db.result == 'skipped' && needs.plan.outputs.run_id != '' && "
        "needs.plan.outputs.booking_phone_passed == 'true'))"
    ) in deploy_if

    # PR: 무관한 PR은 건너뛰고, 관련 PR·누락(빈 값)은 실행한다.
    assert _eval_booking_phone_job("pull_request", "false", "", "") is False
    assert _eval_booking_phone_job("pull_request", "true", "", "") is True
    assert _eval_booking_phone_job("pull_request", "", "", "") is True

    # push/workflow_dispatch: PR에서 Booking Phone DB까지 통과한 동일 트리만 재사용한다.
    assert _eval_booking_phone_job("push", "", "12", "true") is False
    assert _eval_booking_phone_job("push", "", "12", "false") is True
    assert _eval_booking_phone_job("push", "", "", "") is True
    assert _eval_booking_phone_job("workflow_dispatch", "", "12", "true") is False
    assert _eval_booking_phone_job("workflow_dispatch", "", "12", "false") is True
    assert _eval_booking_phone_job("workflow_dispatch", "", "", "") is True

    # Deploy dev 진리표: booking-phone-db 통과 증명 없이 절대 배포할 수 없다.
    for bp_res, run_id, bp_passed in product(
        ("success", "skipped", "failure", "cancelled"),
        ("", "12"),
        ("", "false", "true"),
    ):
        results = {
            "plan": "success",
            "check": "skipped" if run_id else "success",
            "memory-db": "skipped" if run_id else "success",
            "runtime-db": "skipped" if run_id else "success",
            "playground-ui": "skipped" if run_id else "success",
            "gitleaks": "skipped" if run_id else "success",
            "docker": "skipped" if run_id else "success",
            "booking-phone-db": bp_res,
        }
        allowed = _eval_deploy_gate(
            event_name="push",
            ref="refs/heads/dev",
            run_id=run_id,
            same_range="true",
            booking_phone_passed=bp_passed,
            image_ok=True,
            results=results,
        )
        expected = bp_res == "success" or (
            bp_res == "skipped" and run_id != "" and bp_passed == "true"
        )
        assert allowed is expected
