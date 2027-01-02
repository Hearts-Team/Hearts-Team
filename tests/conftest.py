"""병렬 작업자에게 자기 시험 DB만 알려주고, 모듈별 테스트에서 공통 실행 로그를 읽는다."""

import json
import logging
import os

import pytest


def _use_own_lab():
    """`db test --workers`가 켠 DB 중 이 xdist 작업자의 것만 환경 변수에 남긴다."""
    worker, labs = os.getenv("PYTEST_XDIST_WORKER"), os.getenv("HEARTS_LAB_WORKERS")
    if not worker or labs is None:
        return
    labs, number = json.loads(labs), int(worker.removeprefix("gw"))
    # 다른 작업자의 DB를 대신 쓰면 서로의 기록을 지우므로 여기서 멈춘다.
    if number >= len(labs):
        raise RuntimeError(f"{worker}에 맡긴 시험 DB가 없습니다. 켠 DB는 {len(labs)}개입니다.")
    os.environ["HEARTS_TEST_DATABASE_URL"], os.environ["HEARTS_LAB_STATE"] = labs[number]
    del os.environ["HEARTS_LAB_WORKERS"]


# 시험 모듈은 import할 때 DB 주소를 읽으므로 그보다 먼저 정한다.
_use_own_lab()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if item.get_closest_marker("chromium") and not os.getenv("HEARTS_CHROMIUM_TESTS"):
        pytest.skip("needs Chromium")
    if item.get_closest_marker("bedrock") and not os.getenv("HEARTS_BEDROCK_TESTS"):
        pytest.skip("needs Bedrock (paid)")


@pytest.fixture(scope="session")
def proactivity_url():
    """시험용 DB를 한 번만 만들어 여러 폴더의 `proactivity_db` 시험이 함께 쓴다."""
    from tools.memory_lab import db

    address = os.getenv(db.TEST_URL)
    if not address:
        pytest.skip("HEARTS_TEST_DATABASE_URL이 없음")
    return db.proactivity_url(address)


@pytest.fixture
def run_logs(caplog):
    name = "uvicorn.error.hearts.events"
    caplog.set_level(logging.INFO, logger=name)

    def read():
        return [json.loads(r.getMessage()) for r in caplog.records if r.name == name]

    return read
