-- 원 발신의 call_id가 대기와 수신함의 공통 키다. 조회용 티켓은 새 발신을 만들지 않는다.
CREATE TABLE IF NOT EXISTS runtime.rt_external (
    call_id uuid PRIMARY KEY REFERENCES runtime.rt_resource ON DELETE CASCADE,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    operation_id uuid NOT NULL UNIQUE,
    dispatch_generation bigint NOT NULL,
    deadline timestamptz NOT NULL,
    retain_until timestamptz NOT NULL,
    wake_at timestamptz NOT NULL,
    receipt_id uuid UNIQUE,
    bound_generation bigint,
    consumed text,
    next_job uuid UNIQUE,
    conflict boolean NOT NULL DEFAULT false,
    CHECK (bound_generation IS NULL OR receipt_id IS NOT NULL),
    CHECK (next_job IS NULL OR consumed='verify'),
    UNIQUE(run_id,dispatch_generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS rt_one_external ON runtime.rt_external(run_id)
    WHERE consumed IS NULL;
CREATE INDEX IF NOT EXISTS rt_wake ON runtime.rt_external(wake_at,call_id)
    WHERE consumed IS NULL;

CREATE TABLE IF NOT EXISTS runtime.rt_signal (
    event_id uuid PRIMARY KEY,
    call_id uuid NOT NULL REFERENCES runtime.rt_external ON DELETE CASCADE,
    receipt_id uuid NOT NULL,
    value text NOT NULL CHECK (value IN (
        'COMPLETED','NO_ANSWER','BUSY','REJECTED','CANCELED','FAILED','NOT_DIALED',
        'CONFIRMED','ANSWERED','DECLINED','ALTERNATIVE','NEEDS_USER','UNKNOWN'
    )),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    conflict boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS rt_call_signal ON runtime.rt_signal(call_id,receipt_id,received_at);
