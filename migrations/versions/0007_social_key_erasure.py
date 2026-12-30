"""본인이 인증한 공개 가입 계정의 모든 키를 한 트랜잭션에서 지운다."""

from alembic import op

revision = "0007_social_key_erasure"
down_revision = "0006_oauth_connections"


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    # Runtime에는 키 테이블 조회/삭제 권한이 없다. 매개변수는 인증을 마친 앱이
    # 제시한 키의 다이제스트다. 소유자 이름만 아는 호출자는 삭제할 수 없다.
    op.execute("""
        CREATE FUNCTION public.erase_iris_keys(subject text, proof text)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp AS $body$
        BEGIN
            IF subject IS NULL OR subject !~ '^(apple|kakao|google):[0-9a-f]{64}$' THEN
                RETURN FALSE;
            END IF;
            PERFORM pg_advisory_xact_lock(hashtext(subject));
            PERFORM 1 FROM public.developer_keys
             WHERE owner = subject AND digest = proof AND revoked_at IS NULL
               AND expires_at > clock_timestamp() FOR UPDATE;
            IF NOT FOUND THEN
                RETURN FALSE;
            END IF;
            DELETE FROM public.developer_keys WHERE owner = subject;
            RETURN FOUND;
        END
        $body$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.erase_iris_keys(text,text) FROM PUBLIC")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'hearts_runtime') THEN
                GRANT EXECUTE ON FUNCTION public.erase_iris_keys(text,text) TO hearts_runtime;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION public.erase_iris_keys(text,text)")
