"""Run the actual deployment scripts against a disposable Docker CLI double."""

import json
import os
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
REPO = "registry.example/hearts-dev"
OLD, ACTIVE, NEW, USED, TAGGED = [f"{REPO}@sha256:{c * 64}" for c in "abcde"]
COMPOSE = "services:\n  api: {}\n"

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
        "flock": "#!/bin/sh\nexit 0",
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
    assert (tmp_path / "removed").read_text().splitlines() == [OLD]
    assert json.loads((tmp_path / ".hearts-releases.json").read_text()) == {
        "current": NEW,
        "previous": ACTIVE,
        "previous_compose": COMPOSE,
    }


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
    for name in ("Rollout", "Retention"):
        assert f"${{{name}Script}}" in template
        assert (DEPLOY / f"{name.lower()}.sh").stat().st_size <= 4096
