"""기억 시험 전용 PostgreSQL. 이 도구가 만든 Compose 프로젝트의 DB만 켜고 지운다."""

import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "docker-compose.yml"
DATABASE = "hearts_memory_lab"
ROLE = "hearts_lab"
TEST_URL = "HEARTS_TEST_DATABASE_URL"
TEST_STATE = "HEARTS_LAB_STATE"
READY_SECONDS = 60
# 처음에는 이미지를 내려받는다.
DOCKER_SECONDS = 300
CLOSE_SECONDS = 5
STOP_SECONDS = 30
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LOCK = 0x48454152  # 한 DB에서 재생을 하나만 실행하게 하는 잠금 번호
MARKER = "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = "


class LabError(RuntimeError):
    """사용자에게 그대로 보여줄 오류. 비밀번호와 접속 주소를 넣지 않는다."""


class Lab(NamedTuple):
    project: str
    admin_password: str
    password: str
    marker: str
    # 마지막으로 켠 컨테이너. 처음 켜기 전에는 비어 있다.
    container: str = ""


def check_url(url: str, name: str = "RUNTIME_DATABASE_URL") -> None:
    """접속하기 전에 부른다. 쿼리나 여러 호스트로 접속 대상을 바꾼 주소도 거부한다."""
    if not re.fullmatch(rf"postgresql://{ROLE}:[0-9a-f]{{48}}@127\.0\.0\.1:[0-9]+/{DATABASE}", url):
        raise LabError(
            f"{name}이 시험 전용 DB의 주소가 아니어서 접속하지 않았습니다. "
            "이 값을 비우고 다시 실행하세요."
        )
    # libpq는 URL에 적힌 호스트보다 이 변수의 hostaddr를 먼저 쓴다.
    if os.getenv("PGHOSTADDR") or os.getenv("PGSERVICE"):
        raise LabError("접속 대상을 바꾸는 PGHOSTADDR, PGSERVICE를 비우고 다시 실행하세요.")


def start(state: Path) -> str:
    """DB를 켜고 이 도구가 만든 것인지 확인한 뒤 접속 주소를 반환한다. 처음이면 새로 만든다."""
    lab = _load(state) or _create(state)
    _inspect(lab)
    # Compose는 설정이 바뀌면 컨테이너를 새로 만든다. 그사이 중단돼도 지울 수 있게 이전 ID를 먼저 비운다.
    lab = lab._replace(container="")
    _save(state, lab)
    _compose(lab, "up", "-d", "db")
    lab = lab._replace(container=_inspect(lab)["Id"])
    _save(state, lab)
    # 처음 초기화하는 동안 잠시 뜨는 서버는 TCP를 받지 않으므로 TCP로 확인한다.
    deadline = time.monotonic() + READY_SECONDS
    while _compose(lab, "exec", "-T", "db", "pg_isready", "-qh", "127.0.0.1", check=False) is None:
        if time.monotonic() > deadline:
            raise LabError("시험 DB가 제한 시간 안에 준비되지 않았습니다.")
        time.sleep(0.3)
    marker = _admin(lab, f"{MARKER}'{DATABASE}';").strip()
    if not marker:
        _provision(lab)
    elif marker != lab.marker:
        raise LabError("DB의 표식이 기록과 달라 시작하지 않았습니다.")

    url = _url(lab, _inspect(lab))
    check_url(url)
    with _open(url) as connection:
        _verify(connection, lab)
    return url


@contextmanager
def connect(state: Path, url: str) -> Iterator[psycopg.Connection]:
    """state에 기록한 DB인지 확인한 읽기 전용 연결. 닫을 때까지 다른 재생을 막는다."""
    check_url(url, TEST_URL)
    if not (lab := _load(state)) or not (container := _inspect(lab)):
        raise LabError("켜진 시험 DB의 기록이 없습니다. db up을 먼저 실행하세요.")
    if url != _url(lab, container):
        raise LabError(f"{TEST_URL}이 기록한 시험 DB와 달라 접속하지 않았습니다.")
    with _open(url) as connection:
        _verify(connection, lab)
        if connection.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,)).fetchone() != (True,):
            raise LabError("다른 재생이 이 시험 DB를 쓰고 있습니다.")
        yield connection


def clear(url: str) -> None:
    """시험 역할이 가진 runtime 스키마의 테이블만 지운다. connect로 확인한 주소에만 쓴다."""
    with psycopg.connect(url, autocommit=True, connect_timeout=5) as connection:
        connection.execute("SET lock_timeout = '10s'")
        names = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'runtime'")
        for (name,) in names.fetchall():
            table = sql.Identifier("runtime", name)
            connection.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(table))
        left = connection.execute(
            "SELECT count(*) FROM pg_class WHERE relnamespace = 'runtime'::regnamespace"
        ).fetchone()
    if left != (0,):
        raise LabError("runtime 스키마를 비우지 못했습니다.")


def up(state: Path) -> str:
    """시험 DB를 켜고 접속 정보를 파일에 적는다. 화면에는 비밀번호를 보이지 않는다."""
    state = state.resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    url = start(state)
    lines = [f"export {TEST_URL}={url}", f"export {TEST_STATE}={shlex.quote(str(state))}"]
    _write(state / "lab.env", "\n".join(lines) + "\n")
    return f"켰습니다. 접속 정보: source {shlex.quote(str(state / 'lab.env'))}"


def run_tests(args: Sequence[str]) -> int:
    """새 DB를 켜고 pytest를 실행한 뒤 지운다. 건너뛴 시험이 있으면 실패로 끝낸다."""
    state = Path(tempfile.mkdtemp(prefix="hearts-lab-"))
    previous = {number: signal.getsignal(number) for number in STOP_SIGNALS}

    def stop_once(number: int, frame: object) -> None:
        # 정리하는 동안 다시 받은 신호가 정리를 멈추지 않게 한다.
        for each in STOP_SIGNALS:
            signal.signal(each, signal.SIG_IGN)
        sys.exit(128 + number)

    # SIGTERM과 SIGHUP은 기본 동작이 finally를 거치지 않고 끝난다. nohup처럼 이미 무시하면 그대로 둔다.
    for number, handler in previous.items():
        if handler != signal.SIG_IGN:
            signal.signal(number, stop_once)
    try:
        env = child_env() | {TEST_URL: start(state), TEST_STATE: str(state)}
        report = state / "tests.xml"
        # pyproject.toml은 DB가 필요한 시험을 제외한다. 여기서는 그 조건을 푼다.
        command = [sys.executable, "-m", "pytest", "-q", "-m", "", f"--junitxml={report}", *args]
        code = _run_group(command, env)
        skipped = code == 0 and len(ET.parse(report).findall(".//skipped"))
        if skipped:
            print(f"실행하지 않은 시험이 {skipped}개 있어 실패로 처리합니다.", file=sys.stderr)
            return 1
        return code
    finally:
        # 지우지 못하면 기록을 남겨 db down으로 다시 지울 수 있게 한다.
        try:
            remove(state)
        except BaseException:
            print(
                f"시험 DB가 남아 있을 수 있습니다. db down --state {state}로 다시 지우세요.",
                file=sys.stderr,
            )
            raise
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        shutil.rmtree(state)


def _run_group(command: Sequence[str], env: dict[str, str]) -> int:
    """중단되면 시험이 띄운 프로세스까지 끝낸 뒤 돌아간다. 남아 있으면 DB를 지울 수 없다."""
    process = subprocess.Popen(command, cwd=ROOT, env=env, start_new_session=True)
    try:
        return process.wait()
    except BaseException:
        with suppress(ProcessLookupError, subprocess.TimeoutExpired):
            os.killpg(process.pid, signal.SIGINT)
            process.wait(STOP_SECONDS)
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise


def child_env() -> dict[str, str]:
    """다른 DB의 주소와 pytest 조건을 물려주지 않는다."""
    dropped = {"RUNTIME_DATABASE_URL", TEST_URL, TEST_STATE, "PYTEST_ADDOPTS"}
    return {k: v for k, v in os.environ.items() if k not in dropped and not k.startswith("PG")}


def stop(state: Path) -> None:
    """DB를 끈다. 저장한 기억은 볼륨에 남는다."""
    if (lab := _load(state)) and _inspect(lab):
        _compose(lab, "stop", "db")


def remove(state: Path) -> bool:
    """DB와 볼륨을 지운다. 다음 start는 빈 DB를 새로 만든다. 지울 DB가 없으면 False를 반환한다."""
    if not (lab := _load(state)):
        return False
    container = _inspect(lab)
    if container and container["State"]["Running"]:
        _wait_unused(lab)
    _compose(lab, "down", "--volumes")
    (state / "lab.env").unlink(missing_ok=True)
    _path(state).unlink()
    return True


def _path(state: Path) -> Path:
    return state / "db.json"


def _create(state: Path) -> Lab:
    # 켜는 도중 실패해도 지울 대상을 알 수 있도록 먼저 기록한다.
    lab = Lab(f"hearts-lab-{secrets.token_hex(6)}", *(secrets.token_hex(24) for _ in range(3)))
    try:
        with open(os.open(_path(state), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump(lab._asdict(), file)
    except FileExistsError as error:
        raise LabError("다른 명령이 같은 위치에 시험 DB를 만들고 있습니다.") from error
    return lab


def _save(state: Path, lab: Lab) -> None:
    _write(_path(state), json.dumps(lab._asdict()))


def _write(path: Path, text: str) -> None:
    """소유자만 읽는 파일로 바꿔 쓴다. 도중에 중단돼도 이전 내용이 남는다."""
    draft = path.with_name(path.name + ".tmp")
    draft.unlink(missing_ok=True)
    with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(text)
    draft.replace(path)


def _url(lab: Lab, container: dict) -> str:
    ports = container["NetworkSettings"]["Ports"].get("5432/tcp")
    if not ports:
        raise LabError("시험 DB가 꺼져 있습니다.")
    return f"postgresql://{ROLE}:{lab.password}@127.0.0.1:{ports[0]['HostPort']}/{DATABASE}"


@contextmanager
def _open(url: str) -> Iterator[psycopg.Connection]:
    try:
        connection = psycopg.connect(
            url,
            autocommit=True,
            connect_timeout=5,
            options="-c default_transaction_read_only=on",
        )
    except psycopg.Error as error:
        raise LabError("시험 DB에 접속하지 못했습니다.") from error
    with connection:
        yield connection


def _verify(connection: psycopg.Connection, lab: Lab) -> None:
    row = connection.execute(
        f"""
        SELECT current_database(), current_user, ({MARKER}current_database()),
               rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                   OR has_database_privilege(current_database(), 'CREATE')
                   OR has_schema_privilege('public', 'CREATE'),
               (SELECT nspowner = pg_roles.oid FROM pg_namespace WHERE nspname = 'runtime')
        FROM pg_roles WHERE rolname = current_user
        """
    ).fetchone()
    if row != (DATABASE, ROLE, lab.marker, False, True):
        raise LabError("접속한 DB의 표식이나 권한이 기록과 달라 중단했습니다.")


def _wait_unused(lab: Lab) -> None:
    # 방금 끝난 프로세스의 연결은 잠시 남는다. 응답하지 않는 DB는 쓰는 곳이 없다.
    count = f"SELECT count(*) FROM pg_stat_activity WHERE usename = '{ROLE}';"
    deadline = time.monotonic() + CLOSE_SECONDS
    while (_admin(lab, count, check=False) or "0").strip() != "0":
        if time.monotonic() > deadline:
            raise LabError("시험 DB를 쓰는 프로그램이 있어 지우지 않았습니다.")
        time.sleep(0.1)


def _load(state: Path) -> Lab | None:
    try:
        lab = Lab(**json.loads(_path(state).read_text()))
    except FileNotFoundError:
        return None
    except (ValueError, TypeError) as error:
        raise LabError(f"시험 DB 기록을 읽을 수 없습니다: {_path(state)}") from error
    if not re.fullmatch(r"hearts-lab-[0-9a-f]{12}", str(lab.project)):
        raise LabError("이 도구가 만든 DB가 아니어서 중단했습니다.")
    return lab


def _inspect(lab: Lab) -> dict | None:
    """프로젝트의 컨테이너. 이 도구가 만든 모습과 다르면 아무것도 바꾸지 않고 중단한다."""
    host = _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not host.startswith("unix://"):
        raise LabError("내 컴퓨터의 Docker에서만 실행할 수 있습니다.")
    label = f"label=com.docker.compose.project={lab.project}"
    ids = _docker("ps", "-aq", "--filter", label).split()
    if not ids:
        return None
    first, *others = json.loads(_docker("inspect", *ids))
    bindings = first["HostConfig"]["PortBindings"].values()
    if (
        others
        or first["Config"]["Labels"].get("com.docker.compose.service") != "db"
        or [mount.get("Name") for mount in first["Mounts"]] != [f"{lab.project}_pgdata"]
        or [b["HostIp"] for binding in bindings for b in binding] != ["127.0.0.1"]
        or lab.container not in ("", first["Id"])
    ):
        raise LabError("컨테이너 구성이 시험 DB와 달라 중단했습니다.")
    return first


def _provision(lab: Lab) -> None:
    # 표식을 마지막에 남긴다. 표식이 없으면 만들다 중단된 것이므로 처음부터 다시 만든다.
    _admin(
        lab,
        f"""
        DROP DATABASE IF EXISTS {DATABASE};
        DROP ROLE IF EXISTS {ROLE};
        CREATE ROLE {ROLE} LOGIN PASSWORD '{lab.password}';
        CREATE DATABASE {DATABASE};
        \\connect {DATABASE}
        CREATE SCHEMA runtime AUTHORIZATION {ROLE};
        COMMENT ON DATABASE {DATABASE} IS '{lab.marker}';
        """,
    )


def _admin(lab: Lab, script: str, **options) -> str | None:
    psql = ("psql", "-h", "127.0.0.1", "-U", "agent", "-qtA", "-v", "ON_ERROR_STOP=1")
    return _compose(lab, "exec", "-T", "db", *psql, input=script, **options)


def _compose(lab: Lab, *args: str, **options) -> str | None:
    # 사용자의 .env와 COMPOSE_* 설정이 대상 프로젝트를 바꾸지 못하게 한다.
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    env |= {"POSTGRES_PASSWORD": lab.admin_password, "POSTGRES_PORT": "0", "RESTART_POLICY": "no"}
    command = ("compose", "--env-file", os.devnull, "-f", str(COMPOSE_FILE), "-p", lab.project)
    return _docker(*command, "--profile", "db", *args, env=env, **options)


def _docker(*args: str, check: bool = True, input: str = "", **options) -> str | None:
    """표준 출력을 반환한다. check가 False이면 실패를 None으로 알린다."""
    try:
        done = subprocess.run(
            ["docker", *args],
            input=input,
            capture_output=True,
            text=True,
            timeout=DOCKER_SECONDS,
            **options,
        )
    except subprocess.TimeoutExpired as error:
        raise LabError("Docker 명령이 제한 시간 안에 끝나지 않았습니다.") from error
    except FileNotFoundError as error:
        raise LabError("docker 명령을 찾을 수 없습니다.") from error
    if done.returncode == 0:
        return done.stdout
    if check:
        raise LabError(f"Docker 명령이 실패했습니다.\n{done.stderr.strip()}")
    return None
