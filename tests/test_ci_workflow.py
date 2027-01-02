"""Backend CI 워크플로 배선, booking_phone_db 마커 정합성, 배포 게이트 무우회를 검증한다."""

import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from itertools import product
from pathlib import Path

import pytest
import yaml

from tools.ci_reuse import CHECKS, SELECTIVE_CHECKS

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
JOBS = WORKFLOW["jobs"]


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


def test_bedrock_marker_matches_exact_six_memory_modules_without_cross_marks():
    """유료 Bedrock 시험 6개 파일은 모두 bedrock 마커만 갖고 DB·Chromium 마커와 섞이지 않아야 한다."""
    expected = {
        "tests/memory/test_known_answers.py",
        "tests/memory/test_offered_calls.py",
        "tests/memory/test_related_memories.py",
        "tests/memory/test_request_facts.py",
        "tests/memory/test_scenes.py",
        "tests/memory/test_sensitive_scenes.py",
    }
    forbidden = {"memory_db", "proactivity_db", "runtime_db", "booking_phone_db", "chromium"}
    found_bedrock_files = set()
    for path in sorted((ROOT / "tests").rglob("test_*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_marks = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "pytestmark":
                        module_marks |= _marker_names(node.value)
        if "bedrock" in module_marks:
            found_bedrock_files.add(rel)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                marks = set(module_marks)
                for dec in node.decorator_list:
                    marks |= _marker_names(dec)
                if "bedrock" in marks:
                    found_bedrock_files.add(rel)
                    assert not (marks & forbidden), f"{rel}::{node.name} has cross marks {marks}"
                if rel in expected:
                    assert "bedrock" in marks, f"{rel}::{node.name} missing bedrock marker"
    assert found_bedrock_files == expected

    pytest_cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "pytest"
    ]["ini_options"]
    assert any(entry.startswith("bedrock:") for entry in pytest_cfg["markers"])
    assert "bedrock" not in pytest_cfg.get("addopts", "")
    assert 'engine.dialect.name == "sqlite"' not in (
        ROOT / "tests/proactivity/test_dispatcher.py"
    ).read_text(encoding="utf-8")


def test_conftest_bedrock_and_chromium_guards(monkeypatch):
    """단독 실행 시 환경 변수 미설정·빈 값이면 유료 Bedrock·Chromium 시험을 안전하게 skip한다."""
    from tests.conftest import pytest_runtest_setup

    class FakeItem:
        def __init__(self, marker):
            self._marker = marker

        def get_closest_marker(self, name):
            return object() if name == self._marker else None

    for env_name, marker in (
        ("HEARTS_BEDROCK_TESTS", "bedrock"),
        ("HEARTS_CHROMIUM_TESTS", "chromium"),
    ):
        item = FakeItem(marker)
        monkeypatch.delenv(env_name, raising=False)
        with pytest.raises(pytest.skip.Exception):
            pytest_runtest_setup(item)
        monkeypatch.setenv(env_name, "")
        with pytest.raises(pytest.skip.Exception):
            pytest_runtest_setup(item)
        monkeypatch.setenv(env_name, "1")
        pytest_runtest_setup(item)


def _eval_selective_job(event_name: str, selected: str, run_id: str, passed: str) -> bool:
    return (event_name == "pull_request" and selected != "false") or (
        event_name != "pull_request" and (run_id == "" or passed != "true")
    )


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


def test_check_requires_every_pr_job_except_explicit_scope_skips():
    gate = JOBS["check"]
    mandatory = {"plan", "check-core", "check-runtime", "docker", "gitleaks"}
    assert set(gate["needs"]) == mandatory | {job for job, _ in PR_SELECTIVE_JOBS}
    assert " ".join(gate["if"].split()) == (
        "always() && (github.event_name == 'pull_request' || "
        "(needs.plan.result == 'success' && needs.plan.outputs.run_id == ''))"
    )
    step = gate["steps"][0]
    assert step["if"] == "always()"
    assert step["shell"] == "python"
    assert step["env"]["NEEDS"] == "${{ toJSON(needs) }}"

    scope = {key: "true" for _, key in PR_SELECTIVE_JOBS}
    needs = {job: {"result": "success"} for job in gate["needs"]}
    needs["plan"]["outputs"] = scope

    def passed(event="pull_request"):
        result = subprocess.run(
            [sys.executable, "-I", "-c", step["run"]],
            env=os.environ | {"NEEDS": json.dumps(needs), "GITHUB_EVENT_NAME": event},
            capture_output=True,
        )
        return result.returncode == 0

    assert passed()
    for job in needs:
        for outcome in ("failure", "cancelled", "skipped"):
            needs[job]["result"] = outcome
            assert not passed(), (job, outcome)
        needs[job]["result"] = "success"
    for job, key in PR_SELECTIVE_JOBS:
        del scope[key]
        needs[job]["result"] = "skipped"
        assert not passed(), job
        scope[key] = "false"
        assert passed(), job
        needs[job]["result"] = "failure"
        assert not passed(), job
        needs[job]["result"] = "skipped"
    for event in ("push", "workflow_dispatch"):
        assert not passed(event)
    scope.clear()
    for job, _ in PR_SELECTIVE_JOBS:
        needs[job]["result"] = "success"
    assert passed("push")
    assert passed("workflow_dispatch")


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
    assert JOBS["booking-phone-db"]["name"] == SELECTIVE_CHECKS["booking_phone"]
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
    assert (
        "-m 'not memory_db and not proactivity_db and not runtime_db "
        "and not chromium and not bedrock'" in check_core["steps"][-1]["run"]
    )
    check_rt = JOBS["check-runtime"]
    assert check_rt["name"] == "Check runtime"
    assert check_rt["needs"] == "plan"
    assert check_rt["if"] == "needs.plan.outputs.run_id == ''"
    assert "tests/runtime" in check_rt["steps"][-1]["run"]
    assert (
        "-m 'not memory_db and not proactivity_db and not runtime_db "
        "and not chromium and not bedrock'" in check_rt["steps"][-1]["run"]
    )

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
