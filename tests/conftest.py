"""모듈별 테스트에서 공통 실행 로그만 읽는다."""

import json
import logging

import pytest


@pytest.fixture
def run_logs(caplog):
    name = "uvicorn.error.hearts.events"
    caplog.set_level(logging.INFO, logger=name)

    def read():
        return [json.loads(r.getMessage()) for r in caplog.records if r.name == name]

    return read
