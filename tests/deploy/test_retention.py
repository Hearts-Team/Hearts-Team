"""Run the actual deployment scripts against a disposable Docker CLI double."""

import fcntl
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from deploy.wait_for_deploy import SERVER_STAGES

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
REPO = "registry.example/hearts-dev"
OLD, ACTIVE, NEW, USED, TAGGED = [f"{REPO}@sha256:{c * 64}" for c in "abcde"]
COMPOSE = "services:\n  api: {}\n"

# Keep the real file lock for owner discovery, but don't spend 60s in CI.
FLOCK = r"""#!/bin/bash
echo "$*" >> attempts
if [[ $* == "-n -E 75 9" ]]; then exit "${LOCK_NOW:-0}"; fi
[[ $1 == -w && $2 -gt 0 && $2 -le 60 && $3 == -E && $4 == 75 && $5 == 9 ]] || exit 64
exit "${LOCK_WAIT:-0}"
"""

DOCKER = r"""#!/bin/bash
set -eu
echo "$* ${API_IMAGE:-}" >> calls
case "$*" in
  "compose ps -a -q api") echo api-id ;;
  "inspect api-id") echo '[{"Config":{"Image":"'$ACTIVE'"},"State":{"Health":{"Status":"healthy"}}}]' ;;
  "image inspect "*)
    [[ $3 != "$NEW" || -e pulled ]] || exit 1
    echo '[{"RepoDigests":["'$3'"],"RepoTags":["'$3'"]}]' ;;
  "pull "*) touch pulled ;;
  "compose "*" config --format json")
    echo '{"services":{"api":{"image":"'$API_IMAGE'"},"db":{}}}' ;;
  "compose --profile db up "*) ;;
  "compose run --rm -T --no-deps --pull never api /service/.venv/bin/python -m app.deploy_check")
    [[ $API_IMAGE == "$NEW" || $API_IMAGE == "$ACTIVE" ]]
    [[ ${FAIL_CHECK:-} != "$API_IMAGE" ]] ;;
  "compose --profile browser up "*) [[ ${FAIL:-} != "$API_IMAGE" ]] ;;
  "image ls "*) cat inventory ;;
  "ps -aq --filter ancestor="*) if [[ $4 == "ancestor=$USED" ]]; then echo stopped; fi ;;
  "image rm --no-prune "*) echo "$4" >> removed; exit "${RM_STATUS:-0}" ;;
  *) echo "Unexpected docker command $*" >&2; exit 2 ;;
esac
"""


@pytest.fixture
def deploy(tmp_path):
    for name, script in {
        "docker": DOCKER,
        "flock": FLOCK,
        "df": "#!/bin/sh\nprintf 'headers\\nfs 6000 5500 500\\n'",
    }.items():
        binary = tmp_path / name
        binary.write_text(script)
        binary.chmod(0o700)
    (tmp_path / "docker-compose.yml").write_text(COMPOSE)
    (tmp_path / "removed").touch()
    inventory = []
    for ref in [OLD, ACTIVE, NEW, USED, TAGGED, "postgres@sha256:" + "f" * 64]:
        repo, digest = ref.split("@")
        tag = "manual" if ref == TAGGED else "<none>"
        inventory.append(json.dumps({"Repository": repo, "Digest": digest, "Tag": tag}))
    (tmp_path / "inventory").write_text("\n".join(inventory))

    def run(image=NEW, compose=COMPOSE, **flags):
        stage = tmp_path / "stage"
        stage.mkdir(exist_ok=True)
        incoming = stage / "docker-compose.yml"
        incoming.write_text(compose)
        return subprocess.run(
            ["bash", DEPLOY / "rollout.sh", image, incoming, DEPLOY / "retention.sh"],
            cwd=tmp_path,
            env=dict(
                PATH=f"{tmp_path}:{os.environ['PATH']}", ACTIVE=ACTIVE, NEW=NEW, USED=USED, **flags
            ),
            capture_output=True,
            text=True,
        )

    return run


def test_keep_active_and_previous_and_skip_other_images(tmp_path, deploy):
    result = deploy()
    assert result.returncode == 0, result.stderr
    assert re.findall(r"(?m)^DEPLOY_AT (\w+) [0-9.]+$", result.stdout) == ["start", *SERVER_STAGES]
    marks = dict(re.findall(r"(?m)^DEPLOY_AT (\w+) ([0-9.]+)$", result.stdout))
    assert (tmp_path / "stage/services.time").read_text().split() == [
        marks["stores"],
        marks["services"],
    ]
    assert (tmp_path / "attempts").read_text().splitlines() == ["-n -E 75 9"]
    assert "DEPLOY_LOCK acquired wait_s=" in result.stderr
    assert (tmp_path / "removed").read_text().splitlines() == [OLD]
    assert json.loads((tmp_path / ".hearts-releases.json").read_text()) == {
        "current": NEW,
        "previous": ACTIVE,
        "previous_compose": COMPOSE,
    }


def test_lock_wait_continues_once_when_available(tmp_path, deploy):
    result = deploy(LOCK_NOW="75")
    assert result.returncode == 0, result.stderr
    assert "DEPLOY_LOCK waiting pid=unknown comm=unknown" in result.stderr
    assert "DEPLOY_LOCK acquired wait_s=" in result.stderr
    assert len((tmp_path / "attempts").read_text().splitlines()) == 2
    assert (tmp_path / "calls").read_text().count("app.deploy_check") == 1


def test_lock_timeout_reports_holder_before_touching_docker(tmp_path, deploy):
    with (tmp_path / ".deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = deploy(LOCK_NOW="75", LOCK_WAIT="75")
        if Path("/proc/self/fdinfo").is_dir():
            assert f"DEPLOY_LOCK waiting pid={os.getpid()} comm=" in result.stderr
    assert result.returncode == 75
    assert re.search(r"DEPLOY_LOCK timeout wait_s=\d+ rc=75", result.stderr)
    assert not (tmp_path / "calls").exists()
    assert not (tmp_path / "stage/previous.yml").exists()


def test_lock_error_fails_immediately(tmp_path, deploy):
    result = deploy(LOCK_NOW="66")
    assert result.returncode == 66
    assert "DEPLOY_LOCK error wait_s=" in result.stderr
    assert "DEPLOY_LOCK waiting" not in result.stderr
    assert len((tmp_path / "attempts").read_text().splitlines()) == 1
    assert not (tmp_path / "calls").exists()


def test_repeat_preserves_rollback_even_if_cleanup_fails(tmp_path, deploy):
    history = tmp_path / ".hearts-releases.json"
    history.write_text(json.dumps({"current": ACTIVE, "previous": OLD}))
    result = deploy(ACTIVE, RM_STATUS="1")
    assert result.returncode == 0 and "Warning" in result.stderr
    assert json.loads(history.read_text())["previous"] == OLD
    assert OLD not in (tmp_path / "removed").read_text()


def test_rollback_before_discarding_failed_image(tmp_path, deploy):
    result = deploy(FAIL=NEW)
    assert result.returncode != 0
    assert not (tmp_path / "stage/services.time").exists()
    calls = (tmp_path / "calls").read_text()
    assert calls.index("api " + ACTIVE) < calls.index("image rm")
    assert (tmp_path / "removed").read_text().splitlines() == [NEW]
    assert not (tmp_path / ".hearts-releases.json").exists()


def test_failed_store_check_does_not_replace_running_api(tmp_path, deploy):
    result = deploy(compose=COMPOSE + "# candidate\n", FAIL_CHECK=NEW)
    assert result.returncode != 0
    calls = (tmp_path / "calls").read_text()
    assert calls.index("compose --profile db up") < calls.index("app.deploy_check " + NEW)
    assert "compose --profile browser up" not in calls
    assert (tmp_path / "docker-compose.yml").read_text() == COMPOSE
    assert (tmp_path / "removed").read_text().splitlines() == [NEW]
    assert not (tmp_path / ".hearts-releases.json").exists()


def test_insufficient_space_preserves_both_releases(tmp_path, deploy):
    (tmp_path / ".hearts-releases.json").write_text(
        json.dumps({"current": ACTIVE, "previous": OLD})
    )
    result = deploy(compose=COMPOSE + "  browser:\n")
    assert result.returncode != 0 and "2200 MiB" in result.stderr
    assert not (tmp_path / "pulled").exists()
    assert not (tmp_path / "removed").read_text()


def test_cloudformation_retention_inputs():
    template = (DEPLOY / "dev.yml").read_text()
    policy, _ = json.JSONDecoder().raw_decode(template[template.index('{"rules":') :])
    releases, untagged = policy["rules"]
    assert releases["selection"] == {
        "tagStatus": "tagged",
        "tagPatternList": ["*"],
        "countType": "imageCountMoreThan",
        "countNumber": 5,
    }
    assert untagged["selection"] == {
        "tagStatus": "untagged",
        "countType": "sinceImagePushed",
        "countUnit": "days",
        "countNumber": 1,
    }
    for name, script in (
        ("Rollout", "rollout.sh"),
        ("Retention", "retention.sh"),
        ("ServiceTiming", "service-timing.sh"),
    ):
        assert f"${{{name}Script}}" in template
        assert (DEPLOY / script).stat().st_size <= 4096
