"""시험용 Playground가 다른 DB와 실제 전화를 건드리지 않는지 확인한다. Docker를 호출하지 않는다."""

import copy
import json
import subprocess
import sys

import pytest

from tools.memory_lab import db, playground

SECRET = "a" * 48
URL = f"postgresql://hearts_lab:{SECRET}@127.0.0.1:49152/hearts_memory_lab"
PROJECT = "hearts-lab-0123456789ab"
CONTAINER = {
    "Id": "container-1",
    "State": {"Running": False},
    "Config": {"Labels": {"com.docker.compose.service": "db"}},
    "Mounts": [{"Name": f"{PROJECT}_pgdata"}],
    "HostConfig": {"PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]}},
}


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    for name in ("RUNTIME_DATABASE_URL", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(playground, "STATE", tmp_path)


@pytest.fixture
def docker(monkeypatch):
    """docker 명령을 기록하고 정해 둔 컨테이너와 엔진 주소로 답한다."""

    class Docker:
        host = "unix:///var/run/docker.sock"
        container = copy.deepcopy(CONTAINER)
        calls = []

        def __call__(self, *args, **options):
            self.calls.append(args)
            if args[0] == "context":
                return self.host
            return {"ps": "id", "inspect": json.dumps([self.container])}.get(args[0], "")

        def changed(self):
            return [args for args in self.calls if args[0] == "compose"]

    fake = Docker()
    fake.calls = []
    monkeypatch.setattr(db, "_docker", fake)
    return fake


def record(path, project=PROJECT):
    lab = db.Lab(project, SECRET, SECRET, SECRET)
    (path / "db.json").write_text(json.dumps(lab._asdict()))


@pytest.mark.parametrize("command", ["up", "reset"])
@pytest.mark.parametrize(
    "url",
    [
        "postgresql://agent:pw@127.0.0.1:5433/agent",
        "postgresql://hearts_runtime:pw@db/agent",
        URL.replace("127.0.0.1", "192.0.2.10"),
        URL.replace("hearts_memory_lab", "agent"),
        URL.replace("127.0.0.1:49152", "127.0.0.1:49152,192.0.2.10:5432"),
        URL + "?host=192.0.2.10",
        URL + "?service=shared",
    ],
)
def test_other_database_is_refused_before_anything_runs(
    monkeypatch, docker, tmp_path, command, url
):
    record(tmp_path)
    monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
    monkeypatch.setattr(db.psycopg, "connect", lambda *a, **k: pytest.fail("접속했습니다."))
    with pytest.raises(db.LabError, match="시험 전용 DB의 주소가 아니어서") as error:
        playground.run(command, 8020)
    assert url not in str(error.value)
    assert docker.calls == []


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGSERVICE"])
def test_environment_cannot_redirect_the_connection(monkeypatch, name):
    db.check_url(URL)
    monkeypatch.setenv(name, "192.0.2.10")
    with pytest.raises(db.LabError):
        db.check_url(URL)


def test_only_the_recorded_lab_is_changed(docker, tmp_path):
    record(tmp_path)
    for action in (db.start, db.stop, db.remove):
        docker.container = copy.deepcopy(CONTAINER)
        docker.container["Mounts"] = [{"Name": "hearts-team_pgdata"}]
        with pytest.raises(db.LabError):
            action(tmp_path)

        docker.container = copy.deepcopy(CONTAINER)
        docker.container["HostConfig"]["PortBindings"]["5432/tcp"][0]["HostIp"] = "0.0.0.0"
        with pytest.raises(db.LabError):
            action(tmp_path)

        docker.container = copy.deepcopy(CONTAINER)
        docker.host = "ssh://hearts-dev"
        with pytest.raises(db.LabError):
            action(tmp_path)
        docker.host = "unix:///var/run/docker.sock"

        record(tmp_path, project="hearts-team")
        with pytest.raises(db.LabError):
            action(tmp_path)
        record(tmp_path)
    assert docker.changed() == []

    db.remove(tmp_path)
    (command,) = docker.changed()
    assert command[command.index("-p") + 1] == PROJECT
    assert command[-2:] == ("down", "--volumes")


def test_reset_stops_a_running_server_first(monkeypatch, tmp_path):
    with open(tmp_path / "server.pid", "a+") as file:
        assert playground.lock(file)
        server = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=[file.fileno()]
        )
        file.write(str(server.pid))
    removed = []
    monkeypatch.setattr(db, "remove", lambda state: removed.append(server.wait(timeout=1)))
    try:
        with pytest.raises(db.LabError, match="이미 켜져"):
            playground.run("up", 8020)
        assert server.poll() is None
        playground.run("reset", 8020)
    finally:
        server.kill()
        server.wait()
    assert len(removed) == 1


def test_server_never_receives_phone_settings(monkeypatch):
    monkeypatch.setenv("KAT_API_KEY", "synthetic")
    monkeypatch.setenv("KAT_RESULT_SECRET", "synthetic")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    env = playground.server_env(URL)
    assert not [name for name in env if name.startswith("KAT_")]
    assert env["HEARTS_MAIN_MODEL"] == "nova"
    assert env["HEARTS_MEMORY"] == "1"
    assert env["RUNTIME_DATABASE_URL"] == URL
