"""배포 전 검사만 실행한다. 외부 DB와 모델은 사용하지 않는다."""

import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app import deploy_check
from app.core.budget import DailyLimit, Reservation
from app.core.developer_keys import keys
from app.core.key_usage import Counts, UsageLedger, today
from app.proactivity.store import metadata, receipts


@pytest.fixture
def shared(monkeypatch, tmp_path):
    path = tmp_path / "budget.sqlite"
    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "0")
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "0")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'keys.sqlite'}")
    keys.create(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(deploy_check, "booking_database", lambda: engine)
    monkeypatch.setattr(deploy_check, "key_database", lambda: engine)
    return engine, path


def test_zero_budget_preserves_spend_holds_and_usage(shared, capsys):
    _, path = shared
    # 첫 기동도 허용하며 활성 키, 사용 가능한 예산, 기존 원장이 필요하지 않다.
    deploy_check.main()
    Reservation.reserve(
        path, uuid4(), 42, run_limit=None, background=False, daily=[DailyLimit("server", 100)]
    )
    usage = UsageLedger()
    try:
        usage.record(uuid4(), today(), "test", "example", Counts(requests=2, cost_nano=7))
    finally:
        usage.close()

    def snapshot():
        with closing(sqlite3.connect(path)) as budget, closing(sqlite3.connect(usage.path)) as db:
            return list(budget.iterdump()), list(db.iterdump())

    before = snapshot()
    deploy_check.main()
    assert snapshot() == before
    assert "DEPLOY_CHECK_OK" in capsys.readouterr().out


@pytest.mark.parametrize(
    "stage", ["key_database", "booking_database", "budget_ledger", "usage_ledger"]
)
def test_unavailable_store_fails_without_details(shared, stage):
    engine, path = shared
    if stage == "key_database":
        keys.drop(engine)
    elif stage == "booking_database":
        receipts.drop(engine)
    elif stage == "budget_ledger":
        path.mkdir()
    else:
        path.with_suffix(".sqlite.usage").write_bytes(b"not a database")
    with pytest.raises(SystemExit) as failed:
        deploy_check.main()
    assert failed.value.code == f"DEPLOY_CHECK_FAILED {stage}"


def test_report_check_failure_names_only_the_stage(shared, monkeypatch, capsys):
    def unavailable(engine):
        raise TimeoutError("private call details")

    monkeypatch.setattr(deploy_check, "_wait_for_phone_reports", unavailable)
    with pytest.raises(SystemExit) as failed:
        deploy_check.main()
    assert failed.value.code == "DEPLOY_CHECK_FAILED phone_reports"
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


@pytest.mark.parametrize(
    "values,passes",
    [
        ({}, True),
        ({"KAT_API_KEY": "", "HEARTS_KAT_CONFIRM_NUMBERS": ""}, True),
        ({"HEARTS_KAT_CONFIRM_NUMBERS": "010-0000-0000"}, True),
        ({"HEARTS_KAT_CONFIRM_NUMBERS": "010-0000-0000,"}, False),
        ({"KAT_API_KEY": "fake", "HEARTS_KAT_CONFIRM_NUMBERS": "010-0000-0000,112"}, False),
        ({"KAT_API_KEY": "fake", "KAT_RESULT_SECRET": "short-secret"}, False),
    ],
)
def test_phone_settings_are_checked_before_the_running_api_is_replaced(
    shared, monkeypatch, capfd, values, passes
):
    for name in (
        "KAT_API_KEY",
        "KAT_RESULT_URL",
        "KAT_RESULT_SECRET",
        "HEARTS_KAT_CONFIRM_NUMBERS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    if passes:
        deploy_check.main()
        assert "DEPLOY_CHECK_OK phone_config" in capfd.readouterr().out
        return
    with pytest.raises(SystemExit) as failed:
        deploy_check.main()
    assert failed.value.code == "DEPLOY_CHECK_FAILED phone_config"
    assert failed.value.__cause__ is None
    output = "".join(capfd.readouterr())
    assert not any(value and value in output for value in values.values())


def test_off_does_not_require_shared_stores(monkeypatch):
    monkeypatch.delenv("DEVELOPER_KEYS_DATABASE_URL", raising=False)
    monkeypatch.setenv("PLAYGROUND_MODE", "off")
    deploy_check.main()
    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    with pytest.raises(SystemExit, match="DEPLOY_CHECK_FAILED key_database"):
        deploy_check.main()


@pytest.mark.parametrize(
    "values,passes",
    [
        ({}, True),
        ({"HEARTS_FILES_BUCKET": "example-files"}, False),
        ({"HEARTS_FILES_BUCKET": "example-files", "RUNTIME_DATABASE_URL": "postgresql://x"}, True),
        ({"HEARTS_FILES_BUCKET": "s3://wrong", "RUNTIME_DATABASE_URL": "postgresql://x"}, False),
        ({"HEARTS_FILES_BUCKET": "example-files", "HEARTS_FILES_DIR": "/tmp/files"}, False),
        ({"HEARTS_FILES_DIR": "relative"}, False),
    ],
)
def test_file_storage_settings_are_checked_before_the_running_api_is_replaced(
    shared, monkeypatch, capfd, values, passes
):
    for name in ("HEARTS_FILES_BUCKET", "HEARTS_FILES_DIR", "RUNTIME_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    if passes:
        deploy_check.main()
        assert "DEPLOY_CHECK_OK" in capfd.readouterr().out
        return
    with pytest.raises(SystemExit) as failed:
        deploy_check.main()
    assert failed.value.code == "DEPLOY_CHECK_FAILED files_config"
    assert not any(value in "".join(capfd.readouterr()) for value in values.values())
