"""예약·전화 PostgreSQL 통합 시험의 PR 경로 판별, fail-safe와 배포 게이트 정합성을 확인한다."""

import ast
import os
import re
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest
import yaml

from tools.ci_booking_phone import needs_booking_phone, pr_changed_paths, should_run
from tools.ci_reuse import BOOKING_PHONE, CHECKS, SELECTIVE_CHECKS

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


def _eval_selective_job(event_name: str, selected: str, run_id: str, passed: str) -> bool:
    return (event_name == "pull_request" and selected != "false") or (
        event_name != "pull_request" and (run_id == "" or passed != "true")
    )


def _eval_check_gate(
    *,
    event_name: str,
    run_id: str,
    plan_result: str,
    core_result: str,
    runtime_result: str,
) -> str:
    should_run_gate = (event_name == "pull_request" or plan_result == "success") and run_id == ""
    if not should_run_gate:
        return "skipped"
    if plan_result == "success" and core_result == "success" and runtime_result == "success":
        return "success"
    return "failure"


CORE_ALWAYS_ON_JOBS = (
    "check",
    "check-core",
    "check-runtime",
)
PR_SELECTIVE_JOBS = (
    ("memory-db", "memory_db"),
    ("runtime-db", "runtime_db"),
    ("runtime-queue-db", "runtime_queue_db"),
    ("browser-agent-ui", "browser_agent_ui"),
)
DEV_ONLY_SELECTIVE_JOBS = (
    ("booking-phone-db", "booking_phone"),
    ("playground-ui", "playground_ui"),
    ("browser-orders-ui", "browser_orders_ui"),
)
SELECTIVE_JOBS = (*PR_SELECTIVE_JOBS, *DEV_ONLY_SELECTIVE_JOBS)


def _eval_merge_only_job(event_name: str, run_id: str, passed: str) -> bool:
    return event_name != "pull_request" and (run_id == "" or passed != "true")


def _eval_deploy_gate(
    *,
    event_name: str,
    ref: str,
    run_id: str,
    same_range: str,
    selective_passed: dict[str, str],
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
    core_ok = all(results[k] == "success" for k in CORE_ALWAYS_ON_JOBS) or (
        run_id != "" and all(results[k] == "skipped" for k in CORE_ALWAYS_ON_JOBS)
    )
    selective_ok = all(
        results[job_id] == "success"
        or (results[job_id] == "skipped" and run_id != "" and selective_passed.get(key) == "true")
        for job_id, key in SELECTIVE_JOBS
    )
    return docker_ok and gitleaks_ok and core_ok and selective_ok


def test_workflow_wiring_and_deploy_gate_never_bypass_selective_jobs():
    concurrency = WORKFLOW["concurrency"]
    assert " ".join(concurrency["group"].split()) == (
        "backend-ci-${{ github.event_name == 'pull_request' && "
        "format('pr-{0}', github.event.pull_request.number) || github.run_id }}"
    )
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert JOBS["deploy"]["concurrency"] == "hearts-dev"
    assert JOBS["deploy-rebuilt"]["concurrency"] == "hearts-dev"

    # 동시성 그룹·취소 분리 평가: PR은 번호별 자동 취소, push·workflow_dispatch는 run_id별 독립 비취소.
    def eval_concurrency(event_name: str, pr_number: int | None, run_id: int) -> tuple[str, bool]:
        if event_name == "pull_request":
            return f"backend-ci-pr-{pr_number}", True
        return f"backend-ci-{run_id}", False

    assert eval_concurrency("pull_request", 42, 101) == ("backend-ci-pr-42", True)
    assert eval_concurrency("pull_request", 42, 102) == ("backend-ci-pr-42", True)
    assert eval_concurrency("pull_request", 43, 103) == ("backend-ci-pr-43", True)
    non_pr_groups = [
        eval_concurrency(ev, None, rid)
        for ev, rid in (
            ("push", 201),
            ("push", 202),
            ("push", 203),
            ("workflow_dispatch", 204),
            ("workflow_dispatch", 205),
        )
    ]
    assert all(cancel is False and grp != "hearts-dev" for grp, cancel in non_pr_groups)
    assert len({grp for grp, _ in non_pr_groups}) == 5

    plan = JOBS["plan"]
    checkout = next(
        step for step in plan["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 2
    scope_step = next(step for step in plan["steps"] if step.get("id") == "scope")
    assert scope_step["run"] == "python3 -I tools/ci_scope.py"
    for _, key in DEV_ONLY_SELECTIVE_JOBS:
        assert key not in plan["outputs"]
    for _, key in PR_SELECTIVE_JOBS:
        assert plan["outputs"][key] == f"${{{{ steps.scope.outputs.{key} }}}}"
    for _, key in SELECTIVE_JOBS:
        assert plan["outputs"][f"{key}_passed"] == f"${{{{ steps.reuse.outputs.{key}_passed }}}}"

    # plan.outputs의 모든 키와 워크플로 내 needs.plan.outputs.* 참조가 정확히 일치해야 한다.
    workflow_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    referenced_plan_outputs = set(re.findall(r"needs\.plan\.outputs\.([a-z0-9_]+)", workflow_text))
    assert referenced_plan_outputs == set(plan["outputs"])

    assert JOBS["plan"]["name"] == "CI plan"
    assert JOBS["booking-phone-db"]["name"] == BOOKING_PHONE
    assert {
        JOBS[job_id].get("name", job_id) for job_id in (*CORE_ALWAYS_ON_JOBS, "gitleaks", "docker")
    } == CHECKS
    assert {
        key: JOBS[job_id].get("name", job_id) for job_id, key in SELECTIVE_JOBS
    } == SELECTIVE_CHECKS

    for job_id, key in PR_SELECTIVE_JOBS:
        job = JOBS[job_id]
        assert job["needs"] == "plan"
        assert " ".join(job["if"].split()) == (
            f"(github.event_name == 'pull_request' && needs.plan.outputs.{key} != 'false') || "
            "(github.event_name != 'pull_request' && "
            f"(needs.plan.outputs.run_id == '' || needs.plan.outputs.{key}_passed != 'true'))"
        )

    for job_id, key in DEV_ONLY_SELECTIVE_JOBS:
        job = JOBS[job_id]
        assert job["needs"] == "plan"
        assert " ".join(job["if"].split()) == (
            "github.event_name != 'pull_request' && "
            f"(needs.plan.outputs.run_id == '' || needs.plan.outputs.{key}_passed != 'true')"
        )

    memory_job = JOBS["memory-db"]
    assert memory_job["name"] == "Memory DB"
    memory_run = memory_job["steps"][-1]["run"]
    assert "python -m tools.memory_lab db test --workers 4 --" in memory_run
    assert "-m 'memory_db or proactivity_db' tests/memory tests/proactivity" in memory_run
    assert "tests.memory tests.proactivity" in memory_run

    booking = JOBS["booking-phone-db"]
    booking_run = booking["steps"][-1]["run"]
    assert "python -m tools.memory_lab db test --workers 4 --" in booking_run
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

    runtime_job = JOBS["runtime-db"]
    assert runtime_job["name"] == "Runtime DB"
    runtime_run = runtime_job["steps"][-1]["run"]
    assert "python -m tools.memory_lab db test --workers 4 --" in runtime_run
    assert "-m 'runtime_db and not booking_phone_db' tests/runtime" in runtime_run
    assert "--ignore=tests/runtime/queue" in runtime_run
    assert "--ignore=tests/runtime/test_playground_queue.py" in runtime_run
    assert "tests.runtime.test_notice_proposals" in runtime_run

    queue_job = JOBS["runtime-queue-db"]
    assert queue_job["name"] == "Runtime Queue DB"
    queue_run = queue_job["steps"][-1]["run"]
    assert "python -m tools.memory_lab db test --workers 4 --" in queue_run
    assert "-m 'runtime_db and not booking_phone_db'" in queue_run
    assert "tests/runtime/queue tests/runtime/test_playground_queue.py" in queue_run
    assert "tests.runtime.queue tests.runtime.test_playground_queue" in queue_run
    report = queue_run.replace("\\\n", " ").strip().splitlines()[-1].split()
    assert report[:3] == ["python", "tools/ci_test_report.py", '"$report"']
    for module in (
        "test_api_failover",
        "test_dispatch_failover",
        "test_cluster",
        "test_pool",
        "test_peer_exit",
        "test_recovery",
        "test_drain",
        "test_process",
    ):
        assert f"tests.runtime.queue.{module}" in report[3:]

    check_core = JOBS["check-core"]
    assert check_core["name"] == "Check core"
    assert check_core["needs"] == "plan"
    assert check_core["if"] == "needs.plan.outputs.run_id == ''"
    check_core_runs = [step.get("run", "") for step in check_core["steps"]]
    assert "uv run --locked ruff check ." in check_core_runs
    assert "uv run --locked ruff format --check ." in check_core_runs
    assert "tests/deploy/postgres-backup.sh" in check_core["steps"][-1]["run"]
    assert "--ignore=tests/runtime" in check_core["steps"][-1]["run"]
    check_rt = JOBS["check-runtime"]
    assert check_rt["name"] == "Check runtime"
    assert check_rt["needs"] == "plan"
    assert check_rt["if"] == "needs.plan.outputs.run_id == ''"
    assert "tests/runtime" in check_rt["steps"][-1]["run"]
    check_gate = JOBS["check"]
    assert check_gate["needs"] == ["plan", "check-core", "check-runtime"]
    assert " ".join(check_gate["if"].split()) == (
        "always() && (github.event_name == 'pull_request' || needs.plan.result == 'success') && "
        "needs.plan.outputs.run_id == ''"
    )
    assert check_gate["steps"][0]["if"] == "always()"
    assert 'test "$PLAN_RESULT" = "success"' in check_gate["steps"][0]["run"]
    assert 'test "$CORE_RESULT" = "success"' in check_gate["steps"][0]["run"]
    assert 'test "$RUNTIME_RESULT" = "success"' in check_gate["steps"][0]["run"]

    chromium_expected = {
        "playground-ui": (
            "Playground UI",
            "--ignore=tests/interaction/computer_use --ignore=tests/integration",
            [
                "tests.interaction.test_playground_ui",
                "tests.interaction.test_playground_socket_live",
            ],
        ),
        "browser-agent-ui": (
            "Browser Agent UI",
            "tests/interaction/computer_use",
            [
                "tests.interaction.computer_use",
                "tests.interaction.computer_use.test_automatic",
                "tests.interaction.computer_use.test_chromium",
                "tests.interaction.computer_use.test_masking",
                "tests.interaction.computer_use.test_plans",
                "tests.interaction.computer_use.test_public_search",
                "tests.interaction.computer_use.test_widgets",
            ],
        ),
        "browser-orders-ui": (
            "Browser Orders UI",
            "tests/integration",
            [
                "tests.integration",
                "tests.integration.test_real_order_browser",
                "tests.integration.test_real_order_shop_browser",
                "tests.integration.test_real_order_shop_candidates",
            ],
        ),
    }
    for job_id, (display_name, pytest_args, report_groups) in chromium_expected.items():
        job = JOBS[job_id]
        assert job["name"] == display_name
        assert "\n" not in job["env"]["CHROMIUM_PYTEST_ARGS"]
        assert "\n" not in job["env"]["CHROMIUM_REPORT_GROUPS"]
        assert job["env"]["CHROMIUM_PYTEST_ARGS"] == pytest_args
        assert job["env"]["CHROMIUM_REPORT_GROUPS"].split() == report_groups
    assert JOBS["playground-ui"]["steps"] == JOBS["browser-agent-ui"]["steps"]
    assert JOBS["playground-ui"]["steps"] == JOBS["browser-orders-ui"]["steps"]
    chromium_step_text = "\n".join(str(step) for step in JOBS["playground-ui"]["steps"])
    for token in (
        "apparmor_parser",
        "hearts-ci-chromium",
        "HEARTS_CHROMIUM_TESTS",
        "python tools/ci_test_report.py",
    ):
        assert token in chromium_step_text

    build_step = next(
        step
        for step in JOBS["docker"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    )
    assert "hearts-dev-dependencies" in build_step["with"]["cache-from"]
    assert "hearts-dev" in build_step["with"]["cache-from"]
    assert build_step["with"]["cache-to"].strip() == (
        "${{ github.event_name != 'pull_request' && 'type=gha,mode=max,scope=hearts-dev' || '' }}"
    )
    pr_upload_step = next(
        step
        for step in JOBS["docker"]["steps"]
        if step.get("name")
        == "PR image ${{ steps.pr_image.outputs.sha }} OpenAPI ${{ steps.swagger.outputs.sha }}"
    )
    assert pr_upload_step["uses"].startswith("actions/upload-artifact@")
    assert pr_upload_step["with"]["name"] == "pr-api-${{ github.run_attempt }}"
    assert JOBS["rebuild"]["steps"] == JOBS["docker"]["steps"]
    assert JOBS["rebuild"]["needs"] == "deploy"
    assert "needs.deploy.outputs.rebuild == 'true'" in JOBS["rebuild"]["if"]
    assert JOBS["deploy-rebuilt"]["needs"] == ["plan", "rebuild"]
    assert "needs.rebuild.result == 'success'" in JOBS["deploy-rebuilt"]["if"]

    deploy = JOBS["deploy"]
    for required_job in (
        *CORE_ALWAYS_ON_JOBS,
        *(job_id for job_id, _ in SELECTIVE_JOBS),
        "gitleaks",
        "docker",
        "plan",
    ):
        assert required_job in deploy["needs"]
    deploy_if = " ".join(deploy["if"].split())
    assert (
        "!cancelled() && !failure() && github.event_name != 'pull_request' && "
        "github.ref == 'refs/heads/dev'"
    ) in deploy_if
    all_core_success = " && ".join(
        f"needs.{job_id}.result == 'success'" for job_id in CORE_ALWAYS_ON_JOBS
    )
    all_core_skipped = " && ".join(
        f"needs.{job_id}.result == 'skipped'" for job_id in CORE_ALWAYS_ON_JOBS
    )
    assert (
        f"(({all_core_success}) || (needs.plan.outputs.run_id != '' && {all_core_skipped}))"
    ) in deploy_if
    for job_id, key in SELECTIVE_JOBS:
        assert (
            f"(needs.{job_id}.result == 'success' || "
            f"(needs.{job_id}.result == 'skipped' && needs.plan.outputs.run_id != '' && "
            f"needs.plan.outputs.{key}_passed == 'true'))"
        ) in deploy_if

    # check 집계 잡 진리표: PR에서는 실패·취소 시 반드시 failure가 되어 브랜치 보호를 우회할 수 없다.
    for plan_res, core_res, rt_res in product(
        ("success", "failure", "cancelled"),
        ("success", "failure", "cancelled", "skipped"),
        ("success", "failure", "cancelled", "skipped"),
    ):
        expected_pr = (
            "success"
            if (plan_res, core_res, rt_res) == ("success", "success", "success")
            else "failure"
        )
        assert (
            _eval_check_gate(
                event_name="pull_request",
                run_id="",
                plan_result=plan_res,
                core_result=core_res,
                runtime_result=rt_res,
            )
            == expected_pr
        )
    for event_name in ("push", "workflow_dispatch"):
        assert (
            _eval_check_gate(
                event_name=event_name,
                run_id="12",
                plan_result="success",
                core_result="skipped",
                runtime_result="skipped",
            )
            == "skipped"
        )
        assert (
            _eval_check_gate(
                event_name=event_name,
                run_id="",
                plan_result="failure",
                core_result="skipped",
                runtime_result="skipped",
            )
            == "skipped"
        )
        assert (
            _eval_check_gate(
                event_name=event_name,
                run_id="",
                plan_result="success",
                core_result="cancelled",
                runtime_result="success",
            )
            == "failure"
        )

    # 머지 후 실행 3개 잡 진리표: 모든 PR에서 항상 건너뛰고, push·workflow_dispatch는 미증명 시 반드시 실행한다.
    for run_id, passed in product(("", "12"), ("", "false", "true")):
        assert _eval_merge_only_job("pull_request", run_id, passed) is False
    for event_name in ("push", "workflow_dispatch"):
        assert _eval_merge_only_job(event_name, "", "") is True
        assert _eval_merge_only_job(event_name, "", "true") is True
        assert _eval_merge_only_job(event_name, "12", "") is True
        assert _eval_merge_only_job(event_name, "12", "false") is True
        assert _eval_merge_only_job(event_name, "12", "true") is False
        # 3개 잡 각각의 실행 조건과 Deploy dev 게이트 간 데드락 없음·무우회·main 비배포 보장.
        for target_job, target_key in DEV_ONLY_SELECTIVE_JOBS:
            for run_id, passed in product(("", "12"), ("", "false", "true")):
                ran = _eval_merge_only_job(event_name, run_id, passed)
                results = {
                    "plan": "success",
                    **{k: "skipped" if run_id else "success" for k in CORE_ALWAYS_ON_JOBS},
                    "gitleaks": "skipped" if run_id else "success",
                    "docker": "skipped" if run_id else "success",
                    **{jid: "skipped" if run_id else "success" for jid, _ in SELECTIVE_JOBS},
                    target_job: "success" if ran else "skipped",
                }
                passed_map = {
                    **{k: "true" for _, k in SELECTIVE_JOBS},
                    target_key: passed,
                }
                assert (
                    _eval_deploy_gate(
                        event_name=event_name,
                        ref="refs/heads/dev",
                        run_id=run_id,
                        same_range="true",
                        selective_passed=passed_map,
                        image_ok=True,
                        results=results,
                    )
                    is True
                )
                assert (
                    _eval_deploy_gate(
                        event_name=event_name,
                        ref="refs/heads/main",
                        run_id=run_id,
                        same_range="true",
                        selective_passed=passed_map,
                        image_ok=True,
                        results=results,
                    )
                    is False
                )
                assert (
                    _eval_deploy_gate(
                        event_name="pull_request",
                        ref="refs/heads/dev",
                        run_id=run_id,
                        same_range="true",
                        selective_passed=passed_map,
                        image_ok=True,
                        results=results,
                    )
                    is False
                )

    # PR: 4개 경로별 선택 잡은 무관한 PR은 건너뛰고, 관련 PR·누락(빈 값)은 실행한다.
    assert _eval_selective_job("pull_request", "false", "", "") is False
    assert _eval_selective_job("pull_request", "true", "", "") is True
    assert _eval_selective_job("pull_request", "", "", "") is True

    # push/workflow_dispatch: PR에서 해당 선택 잡까지 통과한 동일 트리만 재사용한다.
    for event_name in ("push", "workflow_dispatch"):
        assert _eval_selective_job(event_name, "", "12", "true") is False
        assert _eval_selective_job(event_name, "", "12", "false") is True
        assert _eval_selective_job(event_name, "", "12", "") is True
        assert _eval_selective_job(event_name, "", "", "") is True

    # Deploy dev 진리표: 7개 선택 잡 각각의 통과 증명 없이는 절대 배포할 수 없다.
    for target_job, target_key in SELECTIVE_JOBS:
        for event_name, res, run_id, passed_val in product(
            ("push", "workflow_dispatch"),
            ("success", "skipped", "failure", "cancelled"),
            ("", "12"),
            ("", "false", "true"),
        ):
            passed_map = {key: "true" for _, key in SELECTIVE_JOBS}
            passed_map[target_key] = passed_val
            results = {
                "plan": "success",
                **{k: "skipped" if run_id else "success" for k in CORE_ALWAYS_ON_JOBS},
                "gitleaks": "skipped" if run_id else "success",
                "docker": "skipped" if run_id else "success",
                **{jid: "skipped" if run_id else "success" for jid, _ in SELECTIVE_JOBS},
                target_job: res,
            }
            allowed = _eval_deploy_gate(
                event_name=event_name,
                ref="refs/heads/dev",
                run_id=run_id,
                same_range="true",
                selective_passed=passed_map,
                image_ok=True,
                results=results,
            )
            expected = res == "success" or (
                res == "skipped" and run_id != "" and passed_val == "true"
            )
            assert allowed is expected

    # 부분 재사용(2^7): push·workflow_dispatch 모두 PR 통과 잡만 skipped, 나머지는 dev 실행 후 배포 허용.
    for event_name in ("push", "workflow_dispatch"):
        for bits in product((False, True), repeat=len(SELECTIVE_JOBS)):
            passed_map = {
                key: "true" if passed else "false"
                for (_, key), passed in zip(SELECTIVE_JOBS, bits, strict=True)
            }
            results = {
                "plan": "success",
                **{k: "skipped" for k in CORE_ALWAYS_ON_JOBS},
                "gitleaks": "skipped",
                "docker": "skipped",
                **{
                    jid: "skipped" if passed else "success"
                    for (jid, _), passed in zip(SELECTIVE_JOBS, bits, strict=True)
                },
            }
            assert (
                _eval_deploy_gate(
                    event_name=event_name,
                    ref="refs/heads/dev",
                    run_id="12",
                    same_range="true",
                    selective_passed=passed_map,
                    image_ok=True,
                    results=results,
                )
                is True
            )

    # 핵심 상시 잡 중 하나만 누락·실패·혼합 스킵되면 배포할 수 없다.
    for job_id in CORE_ALWAYS_ON_JOBS:
        mixed = {
            "plan": "success",
            **{k: "success" for k in CORE_ALWAYS_ON_JOBS},
            **{jid: "success" for jid, _ in SELECTIVE_JOBS},
            "gitleaks": "success",
            "docker": "success",
        }
        for bad in ("skipped", "failure", "cancelled"):
            mixed[job_id] = bad
            assert (
                _eval_deploy_gate(
                    event_name="push",
                    ref="refs/heads/dev",
                    run_id="12" if bad == "skipped" else "",
                    same_range="true",
                    selective_passed={key: "true" for _, key in SELECTIVE_JOBS},
                    image_ok=True,
                    results=mixed,
                )
                is False
            )
