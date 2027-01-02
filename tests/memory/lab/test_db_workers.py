"""단일 일회용 PostgreSQL 컨테이너의 다중 작업자 DB·역할 격리, 설정, 복구를 검증한다."""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

from app.runtime import checkpoint
from tests.conftest import _use_own_lab
from tools.memory_lab import db

SECRET = "a" * 48
BASE_URL = f"postgresql://hearts_lab:{SECRET}@127.0.0.1:49152/hearts_memory_lab"


@pytest.mark.parametrize(
    "url",
    [
        BASE_URL,
        f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49152/hearts_memory_lab_0",
        f"postgresql://hearts_lab_3:{SECRET}@127.0.0.1:55555/hearts_memory_lab_3",
        f"postgresql://hearts_lab_12:{SECRET}@127.0.0.1:55555/hearts_memory_lab_12",
    ],
)
def test_check_url_accepts_single_and_matching_worker_urls(monkeypatch, url):
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    db.check_url(url)


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49152/hearts_memory_lab_1",
        f"postgresql://hearts_lab:{SECRET}@127.0.0.1:49152/hearts_memory_lab_0",
        f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49152/hearts_memory_lab",
        f"postgresql://hearts_lab_00:{SECRET}@127.0.0.1:49152/hearts_memory_lab_00",
        f"postgresql://hearts_lab_01:{SECRET}@127.0.0.1:49152/hearts_memory_lab_01",
        f"postgresql://hearts_lab_evil:{SECRET}@127.0.0.1:49152/hearts_memory_lab_evil",
        f"postgresql://hearts_lab_w0:{SECRET}@127.0.0.1:49152/hearts_memory_lab_w0",
        f"postgresql://hearts_lab:{SECRET}@127.0.0.1:49152/hearts_proactivity_lab",
        f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49152/hearts_proactivity_lab_0",
        f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49152/hearts_memory_lab_0?host=192.0.2.10",
        f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49152/hearts_memory_lab_0\n",
        f"postgresql://hearts_lab_0:{'a' * 47}@127.0.0.1:49152/hearts_memory_lab_0",
    ],
)
def test_check_url_rejects_mismatched_or_bypass_worker_urls(monkeypatch, url):
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    with pytest.raises(db.LabError, match="시험 전용 DB의 주소가 아니어서") as error:
        db.check_url(url)
    assert SECRET not in str(error.value)
    assert url not in str(error.value)


def test_load_supports_legacy_db_json_and_rejects_tampered_role_or_database(tmp_path):
    legacy = {
        "project": "hearts-lab-0123456789ab",
        "admin_password": SECRET,
        "password": SECRET,
        "marker": SECRET,
    }
    (tmp_path / "db.json").write_text(json.dumps(legacy), encoding="utf-8")
    loaded = db._load(tmp_path)
    assert loaded is not None
    assert loaded.database == db.DATABASE and loaded.role == db.ROLE and loaded.container == ""

    valid_worker = legacy | {"database": "hearts_memory_lab_2", "role": "hearts_lab_2"}
    (tmp_path / "db.json").write_text(json.dumps(valid_worker), encoding="utf-8")
    loaded_worker = db._load(tmp_path)
    assert loaded_worker is not None
    assert loaded_worker.database == "hearts_memory_lab_2"
    assert loaded_worker.role == "hearts_lab_2"

    for bad in (
        {"database": "hearts_memory_lab_0", "role": "hearts_lab_1"},
        {"database": "hearts_memory_lab", "role": "hearts_lab_0"},
        {"database": "hearts_proactivity_lab", "role": "hearts_lab"},
        {"database": "agent", "role": "agent"},
        {"database": "hearts_memory_lab_0; DROP TABLE x", "role": "hearts_lab_0"},
    ):
        (tmp_path / "db.json").write_text(json.dumps(legacy | bad), encoding="utf-8")
        with pytest.raises(db.LabError, match="이 도구가 만든 DB가 아니어서"):
            db._load(tmp_path)


def _fake_docker_env(monkeypatch, *, fail_up=False, fail_worker_sql=False, fail_down=False):
    """단일 컨테이너 기동·SQL·정리 호출을 기록하는 가짜 Docker 환경."""
    state = {
        "project": None,
        "running": False,
        "port": "49152",
        "up_calls": 0,
        "db_command": None,
        "down_calls": 0,
        "admin_scripts": [],
        "opened_urls": [],
        "verified_labs": [],
    }

    def docker(*args, check=True, input="", **options):
        if args[0] == "context":
            return "unix:///var/run/docker.sock"
        if args[0] == "ps":
            if state["project"] is None:
                return ""
            return "cid-1"
        if args[0] == "inspect":
            container = {
                "Id": "cid-1",
                "State": {"Running": state["running"]},
                "Config": {"Labels": {"com.docker.compose.service": "db"}},
                "Mounts": [{"Name": f"{state['project']}_pgdata"}],
                "HostConfig": {
                    "PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]}
                },
                "NetworkSettings": {"Ports": {"5432/tcp": [{"HostPort": state["port"]}]}},
            }
            return json.dumps([container])
        if args[0] == "compose":
            project = args[args.index("-p") + 1]
            if "up" in args:
                state["up_calls"] += 1
                state["project"] = project
                state["running"] = True
                if input:
                    assert args[-5:] == ("-f", "-", "up", "-d", "db")
                    state["db_command"] = json.loads(input)["services"]["db"]["command"]
                if fail_up:
                    raise db.LabError("up 실패")
                return ""
            if "restart" in args:
                pytest.fail("일회용 DB를 다시 시작했습니다.")
            if "down" in args:
                if fail_down:
                    raise db.LabError("down 실패")
                state["down_calls"] += 1
                state["project"] = None
                state["running"] = False
                return ""
            if "pg_isready" in args:
                return ""
            if "psql" in args:
                state["admin_scripts"].append(input)
                if "pg_stat_activity" in input:
                    return "0\n"
                if "shobj_description" in input:
                    return "\n"
                if fail_worker_sql and "hearts_memory_lab_0" in input:
                    raise db.LabError("worker SQL 실패")
                return ""
        return ""

    @contextmanager
    def fake_open(url):
        state["opened_urls"].append(url)
        yield object()

    def fake_verify(connection, lab):
        state["verified_labs"].append(lab)

    monkeypatch.setattr(db, "_docker", docker)
    monkeypatch.setattr(db, "_open", fake_open)
    monkeypatch.setattr(db, "_verify", fake_verify)
    return state


def test_persistent_lab_keeps_postgres_durability_defaults(monkeypatch, tmp_path):
    fake = _fake_docker_env(monkeypatch)
    db.start(tmp_path)
    assert fake["up_calls"] == 1
    assert fake["db_command"] is None
    assert "ALTER SYSTEM" not in "\n".join(fake["admin_scripts"])


def test_run_tests_workers_starts_single_container_and_provisions_isolated_dbs(monkeypatch):
    fake = _fake_docker_env(monkeypatch)
    seen = {}

    def fake_run_group(command, env):
        seen["command"] = list(command)
        seen["env"] = dict(env)
        labs = json.loads(env[db.TEST_WORKERS])
        seen["labs"] = labs
        seen["root"] = Path(labs[0][1]).parent
        # 실행 중에는 워커 상태 폴더·권한·db.json이 모두 존재해야 한다.
        seen["worker_records"] = [json.loads((Path(s) / "db.json").read_text()) for _, s in labs]
        seen["worker_modes"] = [
            {(Path(s) / name).stat().st_mode & 0o777 for name in ("db.json", "db-test")}
            for _, s in labs
        ]
        Path(command[3]).touch()
        return 0

    monkeypatch.setattr(db, "_run_group", fake_run_group)
    assert db.run_tests(["tests/sample.py"], workers=4) == 0

    assert fake["up_calls"] == 1
    assert fake["db_command"] == [
        "postgres",
        "-c",
        "fsync=off",
        "-c",
        "synchronous_commit=off",
        "-c",
        "full_page_writes=off",
        "-c",
        "max_connections=200",
    ]
    assert fake["down_calls"] == 1
    assert not seen["root"].exists()

    # 할당받은 포트가 모든 워커 URL에 반영되고 역할·DB·비밀번호·표식이 모두 다르다.
    assert len(seen["labs"]) == 4
    urls = [url for url, _ in seen["labs"]]
    assert all("@127.0.0.1:49152/" in url for url in urls)
    assert [url.rsplit("/", 1)[1] for url in urls] == [f"hearts_memory_lab_{i}" for i in range(4)]
    assert len({rec["password"] for rec in seen["worker_records"]}) == 4
    assert len({rec["marker"] for rec in seen["worker_records"]}) == 4
    assert len({rec["project"] for rec in seen["worker_records"]}) == 1
    assert seen["worker_modes"] == [{0o600}] * 4

    # xdist 옵션과 워커 권한 격리, 종료 시 전체 역할 감시 확인.
    assert ["-n", "4", "--dist", "worksteal", "--max-worker-restart=0"] == seen["command"][7:12]
    all_sql = "\n".join(fake["admin_scripts"])
    assert "ALTER SYSTEM" not in all_sql
    for i in range(4):
        assert f"REVOKE ALL ON DATABASE hearts_memory_lab_{i} FROM PUBLIC;" in all_sql
        assert (
            f"GRANT CONNECT, TEMP ON DATABASE hearts_memory_lab_{i} TO hearts_lab_{i};" in all_sql
        )
        assert f"CREATE SCHEMA runtime AUTHORIZATION hearts_lab_{i};" in all_sql
    assert any(
        "pg_stat_activity WHERE usename ~ '^hearts_lab(_(0|[1-9][0-9]*))?$'" in sql
        for sql in fake["admin_scripts"]
    )


@pytest.mark.parametrize(
    ("failure_flag", "match"),
    [("fail_up", "up 실패"), ("fail_worker_sql", "worker SQL 실패")],
)
def test_partial_worker_provisioning_failure_cleans_up_container_and_dirs(
    monkeypatch, failure_flag, match
):
    fake = _fake_docker_env(monkeypatch, **{failure_flag: True})
    created_roots = []
    orig_mkdtemp = db.tempfile.mkdtemp

    def track_mkdtemp(**kwargs):
        path = orig_mkdtemp(**kwargs)
        created_roots.append(Path(path))
        return path

    monkeypatch.setattr(db.tempfile, "mkdtemp", track_mkdtemp)
    with pytest.raises(db.LabError, match=match):
        db.run_tests(["tests/sample.py"], workers=4)

    assert fake["up_calls"] == 1
    assert fake["down_calls"] == 1
    assert len(created_roots) == 1 and not created_roots[0].exists()


def test_cleanup_failure_preserves_root_state_and_allows_idempotent_db_down(monkeypatch, capsys):
    fake = _fake_docker_env(monkeypatch, fail_down=True)
    monkeypatch.setattr(db, "_run_group", lambda cmd, env: (Path(cmd[3]).touch(), 0)[1])

    with pytest.raises(db.LabError, match="down 실패"):
        db.run_tests(["tests/sample.py"], workers=2)
    assert fake["up_calls"] == 1 and fake["down_calls"] == 0

    stderr = capsys.readouterr().err
    match = re.search(r"db down --state (\S+)로 다시 지우세요", stderr)
    assert match is not None
    root = Path(match.group(1))
    assert (root / "db.json").is_file()
    record = json.loads((root / "db.json").read_text())
    assert record["password"] not in stderr and record["admin_password"] not in stderr

    # 장애 해소 후 안내된 db down --state <root>로 정리하면 컨테이너·워커 폴더가 정리되고 2회차는 멱등하다.
    fake_recover = _fake_docker_env(monkeypatch, fail_down=False)
    fake_recover["project"] = record["project"]
    fake_recover["running"] = True
    assert db.remove(root) is True
    assert fake_recover["down_calls"] == 1
    assert not (root / "db.json").exists()
    assert not (root / "w0").exists() and not (root / "w1").exists()
    assert db.remove(root) is False
    root.rmdir()


def test_proactivity_url_serializes_creation_and_isolates_worker_database(monkeypatch, tmp_path):
    wlab = db.Lab(
        "hearts-lab-0123456789ab",
        SECRET,
        SECRET,
        SECRET,
        "cid-1",
        "hearts_memory_lab_2",
        "hearts_lab_2",
    )
    (tmp_path / "db.json").write_text(json.dumps(wlab._asdict()), encoding="utf-8")
    (tmp_path / "db-test").touch(mode=0o600)
    monkeypatch.setenv(db.TEST_STATE, str(tmp_path))

    scripts = []

    @contextmanager
    def fake_connect(state, url):
        assert state == tmp_path
        yield object()

    monkeypatch.setattr(db, "connect", fake_connect)
    monkeypatch.setattr(db, "_admin", lambda lab, script, **kw: scripts.append(script) or "")

    worker_url = f"postgresql://hearts_lab_2:{SECRET}@127.0.0.1:49200/hearts_memory_lab_2"
    result = db.proactivity_url(worker_url)
    assert result == f"postgresql://hearts_lab_2:{SECRET}@127.0.0.1:49200/hearts_proactivity_lab_2"
    assert len(scripts) == 1
    assert f"pg_advisory_lock({db.PROACTIVITY_LOCK})" in scripts[0]
    assert "hearts_proactivity_lab_2" in scripts[0]
    assert "\\gexec" in scripts[0]
    assert "REVOKE ALL ON DATABASE hearts_proactivity_lab_2 FROM PUBLIC;" in scripts[0]
    assert (
        "GRANT CONNECT, TEMP, CREATE ON DATABASE hearts_proactivity_lab_2 TO hearts_lab_2;"
        in scripts[0]
    )


def test_conftest_worker_assignment_and_child_env_isolation(monkeypatch):
    labs = [
        [f"postgresql://hearts_lab_0:{SECRET}@127.0.0.1:49200/hearts_memory_lab_0", "/tmp/w0"],
        [f"postgresql://hearts_lab_1:{SECRET}@127.0.0.1:49200/hearts_memory_lab_1", "/tmp/w1"],
    ]
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    monkeypatch.setenv(db.TEST_WORKERS, json.dumps(labs))
    _use_own_lab()
    assert os.environ[db.TEST_URL] == labs[1][0]
    assert os.environ[db.TEST_STATE] == labs[1][1]
    assert db.TEST_WORKERS not in os.environ

    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    monkeypatch.setenv(db.TEST_WORKERS, json.dumps(labs))
    with pytest.raises(RuntimeError, match="gw2"):
        _use_own_lab()

    monkeypatch.setenv("RUNTIME_DATABASE_URL", "postgresql://other")
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.10")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k foo")
    clean = db.child_env()
    for forbidden in (
        "RUNTIME_DATABASE_URL",
        db.TEST_URL,
        db.TEST_STATE,
        db.TEST_WORKERS,
        "PYTEST_ADDOPTS",
        "PGHOSTADDR",
        "PYTEST_XDIST_WORKER",
    ):
        assert forbidden not in clean


def test_workers_mode_fails_on_skip(monkeypatch, tmp_path):
    fake = _fake_docker_env(monkeypatch)
    sample = tmp_path / "test_skip.py"
    sample.write_text("import pytest\ndef test_s(): pytest.skip('no')\n", encoding="utf-8")
    assert db.run_tests([str(sample)], workers=2) == 1
    assert fake["up_calls"] == 1 and fake["down_calls"] == 1


def _assert_pid_exited(pid: int) -> None:
    proc_stat = Path("/proc") / str(pid) / "stat"
    if proc_stat.exists():
        assert proc_stat.read_text().split()[2] == "Z"
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"자식 프로세스({pid})가 종료되지 않았습니다.")


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_workers_mode_signal_interruption_cleans_up_container_and_children(tmp_path, number):
    slow = tmp_path / "test_slow.py"
    slow.write_text(
        "import pathlib, subprocess, time\n"
        "def test_wait():\n"
        "    child = subprocess.Popen(['sleep', '60'])\n"
        f"    pathlib.Path({str(tmp_path / 'started')!r}).write_text(str(child.pid))\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    script = (
        "import pathlib, signal\nfrom tools.memory_lab import db\n"
        "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
        f"db._start_workers = lambda root, n: [[{BASE_URL!r}, str(root)] for _ in range(n)]\n"
        f"db.remove = lambda state: pathlib.Path({str(tmp_path / 'removed')!r}).touch()\n"
        f"db.run_tests([{str(slow)!r}], workers=2)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script], cwd=db.ROOT)
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "started").exists() or not (tmp_path / "started").read_text():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        child_pid = int((tmp_path / "started").read_text())
        proc.send_signal(number)
        proc.send_signal(number)
        assert proc.wait(30) == 128 + number
    finally:
        proc.kill()
        proc.wait()
    assert (tmp_path / "removed").exists()
    _assert_pid_exited(child_pid)


def test_signal_during_provisioning_call_terminates_docker_and_removes_root(tmp_path):
    # 프로비저닝 단계(_call 실행 중)에서 SIGTERM을 받아도 실행 중인 자식 명령을 종료하고 remove를 호출한다.
    script = (
        "import pathlib, sys\nfrom tools.memory_lab import db\n"
        "def slow_workers(root, n):\n"
        "    cmd = [sys.executable, '-c', "
        f'"import os, pathlib, time; pathlib.Path({str(tmp_path / "docker_pid")!r}).write_text(str(os.getpid())); time.sleep(60)"]\n'
        "    db._call(cmd, '')\n"
        "db._start_workers = slow_workers\n"
        f"db.remove = lambda state: pathlib.Path({str(tmp_path / 'removed')!r}).touch()\n"
        "db.run_tests(['tests/sample.py'], workers=2)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script], cwd=db.ROOT)
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "docker_pid").exists() or not (tmp_path / "docker_pid").read_text():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        docker_pid = int((tmp_path / "docker_pid").read_text())
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(30) == 128 + signal.SIGTERM
    finally:
        proc.kill()
        proc.wait()
    assert (tmp_path / "removed").exists()
    _assert_pid_exited(docker_pid)


@pytest.mark.memory_db
def test_real_single_container_worker_isolation_settings_and_proactivity(monkeypatch):
    state = Path(os.environ[db.TEST_STATE])
    url = os.environ[db.TEST_URL]
    lab = db._load(state)
    assert lab is not None

    with psycopg.connect(url, autocommit=True) as conn:
        assert conn.execute("SHOW fsync").fetchone() == ("off",)
        assert conn.execute("SHOW synchronous_commit").fetchone() == ("off",)
        assert conn.execute("SHOW full_page_writes").fetchone() == ("off",)
        max_conn = int(conn.execute("SHOW max_connections").fetchone()[0])
        if lab.database != db.DATABASE:
            assert max_conn >= 200
        assert conn.execute(
            "SELECT current_database(), current_user, "
            "has_database_privilege(current_database(), 'CREATE'), "
            "has_schema_privilege('public', 'CREATE')"
        ).fetchone() == (lab.database, lab.role, False, False)
        # TEMP 권한은 유지되고, runtime 스키마 생성·clear 격리가 정상 동작한다.
        conn.execute("CREATE TEMP TABLE tmp_check (id int)")
        conn.execute("CREATE TABLE IF NOT EXISTS runtime.clear_probe (id int)")
    db.clear(url)
    with psycopg.connect(url, autocommit=True) as conn:
        assert conn.execute("SELECT to_regclass('runtime.clear_probe')").fetchone() == (None,)

    # 같은 워커 내 runtime_owner 중첩 기동은 차단되며, 타 워커와는 dbname이 달라 충돌하지 않는다.
    monkeypatch.setenv("RUNTIME_DATABASE_URL", url)

    async def check_runtime_owner():
        async with checkpoint.runtime_owner():
            with pytest.raises(RuntimeError, match="Runtime DB"):
                async with checkpoint.runtime_owner():
                    pass

    asyncio.run(check_runtime_owner())

    # proactivity_url은 같은 워커에서 여러 번 호출해도 멱등하게 자기 전용 DB를 돌려준다.
    first_pro = db.proactivity_url(url)
    second_pro = db.proactivity_url(url)
    assert first_pro == second_pro
    expected_pro = db._proactivity_database(lab.database)
    assert first_pro.endswith(f"/{expected_pro}")
    with psycopg.connect(first_pro, autocommit=True) as pconn:
        schema = f"check_iso_{os.getpid()}"
        pconn.execute(f"CREATE SCHEMA {schema}")
        pconn.execute(f"DROP SCHEMA {schema}")

    if lab.database != db.DATABASE:
        # 현재 워커 역할은 형제 워커의 기억 DB·Proactivity DB 어디에도 CONNECT 권한이 없어야 한다.
        with psycopg.connect(url, autocommit=True) as conn:
            leaked = conn.execute(
                """
                SELECT datname FROM pg_database
                WHERE (datname LIKE %s OR datname LIKE %s)
                  AND datname NOT IN (%s, %s)
                  AND has_database_privilege(current_user, datname, 'CONNECT')
                """,
                (
                    f"{db.DATABASE}_%",
                    f"{db.PROACTIVITY_DATABASE}_%",
                    lab.database,
                    expected_pro,
                ),
            ).fetchall()
            assert leaked == []

        slot = int(lab.database.removeprefix(f"{db.DATABASE}_"))
        sibling_slot = 1 if slot == 0 else 0
        sibling_url = url.removesuffix(f"/{lab.database}") + f"/{db.DATABASE}_{sibling_slot}"
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(sibling_url, connect_timeout=5).close()

        sibling_state = state.parent / f"w{sibling_slot}"
        if sibling_state.is_dir():
            with (
                pytest.raises(db.LabError, match="기록한 시험 DB와 달라"),
                db.connect(sibling_state, url),
            ):
                pass

        # 워커 역할의 활성 연결이 남아 있으면 루트 상태 디렉터리의 remove도 거부된다.
        with db.connect(state, url):
            monkeypatch.setattr(db, "CLOSE_SECONDS", 0)
            with pytest.raises(db.LabError, match="쓰는 프로그램"):
                db.remove(state.parent)
