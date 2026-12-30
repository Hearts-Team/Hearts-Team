"""공용 API 교체 직전에 한 번 실행한다. 서버를 띄우거나 실행을 복원하지 않는다."""

import os
from time import monotonic, sleep

import sqlalchemy as sa

from app.core.budget import check_budget_ledger
from app.core.database import booking_database, key_database
from app.core.developer_keys import keys
from app.core.key_usage import UsageLedger
from app.core.quota import QuotaSettings
from app.integration import gmail_connection, gmail_mail
from app.integration.connectors.kat import KatSettings
from app.integration.files import open_blobs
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


# SSM의 전체 제한은 360초다. 대기가 길어지면 다음 배포로 미루고 기존 API를 유지한다.
_REPORT_WAIT_SECONDS = 60


def _wait_for_phone_reports(engine: sa.Engine) -> None:
    if not sa.inspect(engine).has_table("store", schema="runtime"):
        return  # 최초 기동 전에는 Runtime이 아직 표를 만들지 않았다.

    from app.interaction.phone import CALL_WAIT_SECONDS, CALLS, FINAL, RESULT_GRACE_SECONDS

    # 발신 직전부터 접수 응답 유실까지 포함한다. 번호, 통화 ID, 보고 본문은 가져오지 않는다.
    pending = sa.text("""
        SELECT bool_or(coalesce(value->'receipt'->>'status', '') <> 'COMPLETED')
        FROM runtime.store
        WHERE prefix = :prefix
          AND (expires_at IS NULL OR expires_at > statement_timestamp())
          AND updated_at > statement_timestamp() - make_interval(secs => :seconds)
          AND value->'approval'->>'status' = 'consumed'
          AND nullif(value->'report', 'null'::jsonb) IS NULL
          AND (value->>'agent' IS NOT NULL OR value->>'error' IS NULL)
          AND (
              coalesce(value->'receipt'->>'status', '') <> ALL(:final)
              OR (value->'receipt'->>'status' = 'COMPLETED'
                  AND updated_at > statement_timestamp() - make_interval(secs => :grace))
          )
    """)
    params = {
        "prefix": CALLS[0],
        "seconds": CALL_WAIT_SECONDS,
        "final": list(FINAL),
        "grace": RESULT_GRACE_SECONDS,
    }
    deadline = grace_until = None
    while True:
        with engine.connect() as conn:
            active = conn.scalar(pending, params)
        now = monotonic()
        if deadline is not None and now > deadline:
            raise TimeoutError
        if active is None:  # 대기할 통화가 없다.
            return
        if deadline is None:
            deadline = now + _REPORT_WAIT_SECONDS
        remaining = deadline - now
        if active:
            grace_until = None
        else:
            # 종료된 예약 문의만 남았다면 재조회로 updated_at이 갱신돼도 한 번만 기다린다.
            if grace_until is None:
                grace_until = now + RESULT_GRACE_SECONDS
            if now >= grace_until:
                return
            remaining = min(remaining, grace_until - now)
        if remaining <= 0:
            raise TimeoutError
        sleep(min(2, remaining))


def main() -> None:
    mode = os.getenv("PLAYGROUND_MODE", "off")
    if mode == "off":
        return
    if mode != "shared":
        raise SystemExit("DEPLOY_CHECK_FAILED playground_mode")

    # SSM 출력에 DB 주소, SQL, 키, 전화번호, 로컬 경로 또는 예외 원문을 남기지 않는다.
    stage = "mail_trial"
    try:
        gmail_mail.trial_settings()
        stage = "phone_config"
        # 잘못된 값이면 새 API가 시작하지 못하고, 같은 .env를 쓰는 직전 API로도 되돌릴 수 없다.
        # 전화를 쓰지 않아 값이 하나도 없으면 통과한다.
        KatSettings.from_env()
        # 첨부 저장소도 같다. 버킷에 접속하지 않고 설정의 형식만 확인한다.
        stage = "files_config"
        open_blobs(durable=bool(os.getenv("RUNTIME_DATABASE_URL", "").strip()))
        stage = "key_database"
        check_key_database()
        stage = "gmail_connection"
        # 설정하지 않았으면 통과한다. AWS와 Google에는 연결하지 않는다.
        if gmail := gmail_connection.from_env():
            try:
                gmail.store.check_setup()
            finally:
                gmail.close()
        if gmail_mail.settings() and not gmail:
            raise RuntimeError("Gmail 연결 설정이 필요합니다.")
        stage = "booking_database"
        engine = booking_database()
        try:
            BookingStore(engine).check_setup()
            stage = "budget_config"
            settings = QuotaSettings.load(require_path=True)
            stage = "budget_ledger"
            check_budget_ledger(settings.path)
            stage = "usage_ledger"
            UsageLedger().check_writable()
            stage = "phone_reports"
            _wait_for_phone_reports(engine)
        finally:
            engine.dispose()
    except Exception:
        raise SystemExit(f"DEPLOY_CHECK_FAILED {stage}") from None
    print("DEPLOY_CHECK_OK phone_config key_database booking_database budget_ledger usage_ledger")


if __name__ == "__main__":
    main()
