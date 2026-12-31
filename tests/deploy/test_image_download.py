"""PR에서는 실행하지 않는 dev 배포의 다운로드 제한과 재빌드 조건을 검사한다."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def test_only_the_first_deploy_can_recover_from_download_timeout():
    deploy = JOBS["deploy"]
    steps = {step["id"]: step for step in deploy["steps"] if "id" in step}
    assert JOBS["deploy-rebuilt"]["steps"] == deploy["steps"]
    for key in ("download", "fresh"):
        assert steps[key]["uses"].startswith("actions/download-artifact@")
        assert steps[key]["timeout-minutes"] == 3
        assert steps[key]["with"]["digest-mismatch"] == "error"
    assert steps["download"]["continue-on-error"] is True
    assert steps["fresh"]["continue-on-error"] == "${{ github.job == 'deploy' }}"

    # continue-on-error는 실패해도 conclusion이 success이므로 원래 결과로만 로드한다.
    assert steps["image"]["if"] == (
        "steps.download.outcome == 'success' || steps.fresh.outcome == 'success'"
    )
    assert steps["aws"]["if"] == "steps.image.outcome == 'success'"
    assert steps["fallback"]["if"] == "github.job == 'deploy' && steps.image.outcome != 'success'"
    assert 'echo "rebuild=true" >> "$GITHUB_OUTPUT"' in steps["fallback"]["run"]
    assert deploy["outputs"]["rebuild"] == "${{ steps.fallback.outputs.rebuild }}"
    assert "!cancelled()" in JOBS["rebuild"]["if"]
    assert "needs.deploy.outputs.rebuild == 'true'" in JOBS["rebuild"]["if"]


def test_rebuilt_deploy_allows_both_push_and_manual_dev_runs():
    assert " ".join(JOBS["deploy-rebuilt"]["if"].split()) == (
        "!cancelled() && needs.rebuild.result == 'success' && "
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') && "
        "github.ref == 'refs/heads/dev' && vars.AWS_DEPLOY_ROLE_ARN != ''"
    )


def test_rebuilt_image_uses_its_own_archive_and_schema():
    assert JOBS["docker"]["steps"] == JOBS["rebuild"]["steps"]
    rebuilt = JOBS["deploy-rebuilt"]
    assert rebuilt["env"]["PR_RUN"] == ""
    assert rebuilt["env"]["DEV_BUILD"] == "${{ needs.rebuild.outputs.dev_build }}"
    assert rebuilt["env"]["OPENAPI_SHA"] == "${{ needs.rebuild.outputs.openapi_sha }}"
    assert JOBS["deploy"]["env"]["DEV_BUILD"] == "${{ needs.docker.outputs.dev_build }}"
    build = JOBS["rebuild"]
    save = next(step for step in build["steps"] if step.get("id") == "dev_image")
    assert "build=$GITHUB_JOB-$GITHUB_RUN_ATTEMPT" in save["run"]
    assert build["outputs"]["dev_build"] == "${{ steps.dev_image.outputs.build }}"
    assert any(
        step.get("with", {}).get("name") == "dev-api-${{ steps.dev_image.outputs.build }}"
        for step in build["steps"]
    )
    fresh = next(step for step in rebuilt["steps"] if step.get("id") == "fresh")
    assert fresh["with"]["name"] == "dev-api-${{ env.DEV_BUILD }}"
