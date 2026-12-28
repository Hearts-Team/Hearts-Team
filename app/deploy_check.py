"""공용 API 교체 직전에 한 번 실행한다. 서버를 띄우거나 실행을 복원하지 않는다."""

import os

import sqlalchemy as sa

from app.core.budget import check_budget_ledger
from app.core.database import booking_database, key_database
from app.core.developer_keys import keys
from app.core.key_usage import UsageLedger
from app.core.quota import QuotaSettings
from app.proactivity.booking_store import BookingStore


def check_key_database() -> None:
    engine = key_database()
    if engine is None:
        raise RuntimeError("key database required")
    try:
        with engine.connect() as conn:
            # 실제 키를 읽거나 사용 시각을 바꾸지 않고 인증에 필요한 열과 권한을 검사한다.
            conn.execute(sa.select(keys).limit(0))
            conn.execute(keys.update().where(sa.false()).values(last_used_at=sa.func.now()))
    finally:
        engine.dispose()


def main() -> None:
    mode = os.getenv("PLAYGROUND_MODE", "off")
    if mode == "off":
        return
    if mode != "shared":
        raise SystemExit("DEPLOY_CHECK_FAILED playground_mode")

    # SSM 출력에 DB 주소, SQL, 키, 로컬 경로 또는 예외 원문을 남기지 않는다.
    stage = "key_database"
    try:
        check_key_database()
        stage = "booking_database"
        engine = booking_database()
        try:
            BookingStore(engine).check_setup()
        finally:
            engine.dispose()
        stage = "budget_config"
        settings = QuotaSettings.load(require_path=True)
        stage = "budget_ledger"
        check_budget_ledger(settings.path)
        stage = "usage_ledger"
        UsageLedger().check_writable()
    except Exception:
        raise SystemExit(f"DEPLOY_CHECK_FAILED {stage}") from None
    print("DEPLOY_CHECK_OK key_database booking_database budget_ledger usage_ledger")


if __name__ == "__main__":
    main()
