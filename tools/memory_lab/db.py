"""기억 시험 전용 PostgreSQL. 이 도구가 만든 Compose 프로젝트의 DB만 켜고 지운다."""

import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

import psycopg

COMPOSE_FILE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
DATABASE = "hearts_memory_lab"
ROLE = "hearts_lab"
READY_SECONDS = 60
MARKER = "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = "


class LabError(RuntimeError):
    """사용자에게 그대로 보여줄 오류. 비밀번호와 접속 주소를 넣지 않는다."""


class Lab(NamedTuple):
    project: str
    admin_password: str
    password: str
    marker: str


def check_url(url: str) -> None:
    """접속하기 전에 부른다. 쿼리나 여러 호스트로 접속 대상을 바꾼 주소도 거부한다."""
    if not re.fullmatch(rf"postgresql://{ROLE}:[0-9a-f]{{48}}@127\.0\.0\.1:[0-9]+/{DATABASE}", url):
        raise LabError(
            "RUNTIME_DATABASE_URL이 시험 전용 DB의 주소가 아니어서 접속하지 않았습니다. "
            "이 값을 비우고 다시 실행하세요."
        )
    # libpq는 URL에 적힌 호스트보다 이 변수의 hostaddr를 먼저 쓴다.
    if os.getenv("PGHOSTADDR") or os.getenv("PGSERVICE"):
        raise LabError("접속 대상을 바꾸는 PGHOSTADDR, PGSERVICE를 비우고 다시 실행하세요.")


def start(state: Path) -> str:
    """DB를 켜고 이 도구가 만든 것인지 확인한 뒤 접속 주소를 반환한다. 처음이면 새로 만든다."""
    lab = _load(state) or _create(state)
    _inspect(lab)
    _compose(lab, "up", "-d", "db")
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

    ((binding,),) = _inspect(lab)["NetworkSettings"]["Ports"].values()
    url = f"postgresql://{ROLE}:{lab.password}@127.0.0.1:{binding['HostPort']}/{DATABASE}"
    check_url(url)
    try:
        with psycopg.connect(url, connect_timeout=5) as connection:
            row = connection.execute(MARKER + "current_database()").fetchone()
    except psycopg.Error as error:
        raise LabError("시험 DB에 접속하지 못했습니다.") from error
    if row != (lab.marker,):
        raise LabError("접속한 DB의 표식이 기록과 달라 시작하지 않았습니다.")
    return url


def stop(state: Path) -> None:
    """DB를 끈다. 저장한 기억은 볼륨에 남는다."""
    if (lab := _load(state)) and _inspect(lab):
        _compose(lab, "stop", "db")


def remove(state: Path) -> bool:
    """DB와 볼륨을 지운다. 다음 start는 빈 DB를 새로 만든다. 지울 DB가 없으면 False를 반환한다."""
    if not (lab := _load(state)):
        return False
    _inspect(lab)
    _compose(lab, "down", "--volumes")
    _path(state).unlink()
    return True


def _path(state: Path) -> Path:
    return state / "db.json"


def _create(state: Path) -> Lab:
    # 켜는 도중 실패해도 지울 대상을 알 수 있도록 먼저 기록한다.
    lab = Lab(f"hearts-lab-{secrets.token_hex(6)}", *(secrets.token_hex(24) for _ in range(3)))
    with open(os.open(_path(state), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        json.dump(lab._asdict(), file)
    return lab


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


def _admin(lab: Lab, sql: str) -> str:
    psql = ("psql", "-h", "127.0.0.1", "-U", "agent", "-qtA", "-v", "ON_ERROR_STOP=1")
    return _compose(lab, "exec", "-T", "db", *psql, input=sql)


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
            ["docker", *args], input=input, capture_output=True, text=True, **options
        )
    except FileNotFoundError as error:
        raise LabError("docker 명령을 찾을 수 없습니다.") from error
    if done.returncode == 0:
        return done.stdout
    if check:
        raise LabError(f"Docker 명령이 실패했습니다.\n{done.stderr.strip()}")
    return None
