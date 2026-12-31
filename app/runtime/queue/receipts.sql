-- 발급 이력은 원 Run이 먼저 지워져도 남아 있어야 한다.
-- 원문과 값 해시는 저장하지 않는다. evidence_id는 제출 근거 소유자가 발급한 참조다.
CREATE TABLE IF NOT EXISTS runtime.rt_receipt (
    owner jsonb NOT NULL,
    kind text NOT NULL CHECK(kind IN ('request','command')),
    key_id uuid NOT NULL,
    evidence_id uuid,
    run_id uuid,
    state text NOT NULL CHECK(state IN ('issued','accepted','rejected')),
    reason text,
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY(owner,kind,key_id),
    UNIQUE(owner,kind,evidence_id),
    CHECK(state='accepted' OR evidence_id IS NOT NULL),
    CHECK((kind='command' OR state='accepted') = (run_id IS NOT NULL)),
    CHECK((state='rejected') = (reason IS NOT NULL)),
    CHECK(expires_at<=issued_at+interval '2 hours')
);
CREATE INDEX IF NOT EXISTS rt_receipt_expiry ON runtime.rt_receipt(expires_at);

-- 자유 답변의 재조회 권한은 이후 Job에서 바뀌는 Run의 현재 체크포인트로 검사하지 않는다.
ALTER TABLE runtime.rt_client_command ADD COLUMN IF NOT EXISTS checkpoint_id uuid;
