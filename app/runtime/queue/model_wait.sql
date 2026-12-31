-- 인계 가능한 memory_select 한 분기. 본문과 비용 원장은 원 담당에 둔다.
-- 원 대기 행이 유실되어도 재개 Job을 일반 판단으로 실행하지 않는다.
ALTER TABLE runtime.rt_run ADD COLUMN IF NOT EXISTS resume_call_id uuid;
CREATE TABLE IF NOT EXISTS runtime.rt_model_wait (
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    claim_id uuid UNIQUE NOT NULL REFERENCES runtime.rt_ticket ON DELETE CASCADE,
    model_call_id uuid NOT NULL,
    decision_id uuid NOT NULL,
    interrupt_id uuid NOT NULL,
    receipt_id uuid NOT NULL,
    admission jsonb NOT NULL,
    deadline timestamptz NOT NULL,
    wake_at timestamptz NOT NULL,
    remaining integer NOT NULL CHECK (remaining >= 0),
    consumed text,
    received_at timestamptz,
    confirmed jsonb,
    next_job uuid UNIQUE,
    PRIMARY KEY (run_id, model_call_id),
    UNIQUE (run_id, decision_id),
    UNIQUE (run_id, interrupt_id),
    UNIQUE (run_id, receipt_id),
    CHECK ((consumed IS NOT DISTINCT FROM 'ready') = (next_job IS NOT NULL)),
    CHECK ((next_job IS NOT NULL) = (confirmed IS NOT NULL)),
    CHECK ((confirmed IS NOT NULL) = (received_at IS NOT NULL)),
    CHECK (received_at < deadline)
);
CREATE UNIQUE INDEX IF NOT EXISTS rt_one_model_wait
    ON runtime.rt_model_wait(run_id) WHERE consumed IS NULL;
CREATE INDEX IF NOT EXISTS rt_model_due
    ON runtime.rt_model_wait(wake_at,run_id) WHERE consumed IS NULL;
