CREATE TABLE IF NOT EXISTS runtime.rt_policy (
    name text PRIMARY KEY,
    turn integer NOT NULL DEFAULT 0,
    dispatch bigint NOT NULL DEFAULT 0
);
INSERT INTO runtime.rt_policy(name) VALUES ('submit'), ('claim') ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS runtime.rt_task (
    task_id uuid PRIMARY KEY,
    ordinal bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    owner jsonb NOT NULL,
    user_id text GENERATED ALWAYS AS (owner->>'user_id') STORED NOT NULL,
    producer text NOT NULL CHECK (producer IN ('direct','schedule','read')),
    source_key text NOT NULL,
    request jsonb NOT NULL,
    handler text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(owner,producer,source_key)
);
CREATE TABLE IF NOT EXISTS runtime.rt_dependency (
    task_id uuid REFERENCES runtime.rt_task ON DELETE CASCADE,
    parent uuid REFERENCES runtime.rt_task,
    PRIMARY KEY(task_id, parent),
    CHECK(task_id <> parent)
);
CREATE INDEX IF NOT EXISTS rt_parent ON runtime.rt_dependency(parent);

CREATE TABLE IF NOT EXISTS runtime.rt_run (
    run_id uuid PRIMARY KEY,
    task_id uuid UNIQUE NOT NULL REFERENCES runtime.rt_task ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('ready','busy','waiting','ended')),
    revision bigint NOT NULL DEFAULT 0,
    generation bigint NOT NULL DEFAULT 0,
    job_id uuid UNIQUE,
    kind text CHECK(kind IN ('think','read','change','verify')),
    lane text CHECK(lane IN ('user','background')),
    ready_at timestamptz,
    start_before timestamptz,
    tool text CHECK(tool IN ('phone','browser','search')),
    checkpoint_id uuid,
    value_id uuid,
    operation_id uuid,
    result_id uuid,
    outcome text,
    ended_at timestamptz,
    CHECK ((state IN ('ready','busy')) = (job_id IS NOT NULL)),
    CHECK ((state IN ('ready','busy')) = (kind IS NOT NULL)),
    CHECK ((state IN ('ready','busy')) = (lane IS NOT NULL)),
    CHECK ((state IN ('ready','busy')) = (ready_at IS NOT NULL)),
    CHECK ((state='ended') = (outcome IS NOT NULL)),
    CHECK ((state='ended') = (ended_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS rt_ready ON runtime.rt_run(lane, ready_at, job_id) WHERE state='ready';
CREATE INDEX IF NOT EXISTS rt_active ON runtime.rt_run(task_id) WHERE state <> 'ended';
CREATE TABLE IF NOT EXISTS runtime.rt_event (
    run_id uuid REFERENCES runtime.rt_run ON DELETE CASCADE,
    seq bigint,
    event text NOT NULL,
    event_key text NOT NULL,
    UNIQUE(run_id,event_key),
    PRIMARY KEY(run_id,seq)
);
CREATE TABLE IF NOT EXISTS runtime.rt_wait (
    wait_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    reason text NOT NULL CHECK(reason IN ('question','approval')),
    choices uuid[] NOT NULL,
    tool text,
    expires_at timestamptz NOT NULL,
    consumed text,
    next_job uuid UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS rt_one_wait ON runtime.rt_wait(run_id) WHERE consumed IS NULL;
CREATE TABLE IF NOT EXISTS runtime.rt_client_command (
    owner jsonb NOT NULL,
    command_id uuid NOT NULL,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    decision jsonb NOT NULL,
    seq bigint NOT NULL,
    PRIMARY KEY(owner,command_id)
);
CREATE TABLE IF NOT EXISTS runtime.rt_read (
    owner jsonb NOT NULL,
    name text NOT NULL,
    event_id uuid NOT NULL,
    run_id uuid UNIQUE NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    input_id uuid NOT NULL,
    cursor_id uuid NOT NULL,
    result_id uuid NOT NULL,
    PRIMARY KEY(owner,name,event_id),
    UNIQUE(owner,name,input_id)
);
CREATE TABLE IF NOT EXISTS runtime.rt_instance (
    instance_id uuid PRIMARY KEY,
    status text NOT NULL CHECK(status IN ('starting','active','draining','stopped')),
    handlers text[] NOT NULL,
    seen_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS runtime.rt_turn (
    lane text NOT NULL,
    user_id text NOT NULL,
    last_dispatch timestamptz NOT NULL,
    PRIMARY KEY(lane,user_id)
);
CREATE TABLE IF NOT EXISTS runtime.rt_ticket (
    claim_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    job_id uuid NOT NULL,
    generation bigint NOT NULL,
    kind text NOT NULL,
    instance_id uuid NOT NULL REFERENCES runtime.rt_instance,
    worker_id integer NOT NULL CHECK(worker_id BETWEEN 0 AND 7),
    user_id text NOT NULL,
    lane text NOT NULL,
    dispatch bigint NOT NULL UNIQUE,
    lease_until timestamptz NOT NULL,
    entry_id uuid,
    settled boolean NOT NULL DEFAULT false,
    released boolean NOT NULL DEFAULT false,
    UNIQUE(run_id,generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS rt_slot ON runtime.rt_ticket(instance_id,worker_id) WHERE NOT released;
CREATE UNIQUE INDEX IF NOT EXISTS rt_exclusive ON runtime.rt_ticket(run_id) WHERE NOT released;
CREATE TABLE IF NOT EXISTS runtime.rt_resource (
    call_id uuid PRIMARY KEY,
    claim_id uuid UNIQUE REFERENCES runtime.rt_ticket ON DELETE CASCADE,
    owner jsonb NOT NULL,
    tool text NOT NULL CHECK(tool IN ('browser','phone','search')),
    started boolean NOT NULL DEFAULT false,
    proof_id uuid,
    operation_id uuid UNIQUE,
    closed_at timestamptz
);
-- 모의 회선만 서버 시계로 끝난다. 실전화의 종료 증거를 시간으로 추정하지 않는다.
CREATE TABLE IF NOT EXISTS runtime.rt_mock_line (
    call_id uuid PRIMARY KEY REFERENCES runtime.rt_resource ON DELETE CASCADE,
    receipt_id uuid UNIQUE NOT NULL,
    report_at timestamptz NOT NULL,
    end_at timestamptz NOT NULL,
    cancelled boolean NOT NULL DEFAULT false
);
-- 실제 회선은 모의 시계와 분리한다. 승인 기한과 최초 발신 진입만 기록한다.
CREATE TABLE IF NOT EXISTS runtime.rt_kat_line (
    call_id uuid PRIMARY KEY REFERENCES runtime.rt_resource ON DELETE CASCADE,
    reservation uuid NOT NULL UNIQUE,
    allowed_until timestamptz NOT NULL,
    entered_at timestamptz
);
CREATE INDEX IF NOT EXISTS rt_tools ON runtime.rt_resource(tool) WHERE closed_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS rt_proof ON runtime.rt_resource(proof_id) WHERE proof_id IS NOT NULL;

-- 기존 설치의 대기·미반납 티켓을 그대로 둔다. 시작 증거를 소급 생성하지 않는다.
ALTER TABLE runtime.rt_instance ADD COLUMN IF NOT EXISTS exit_proof uuid;
CREATE UNIQUE INDEX IF NOT EXISTS rt_exit_proof ON runtime.rt_instance(exit_proof)
    WHERE exit_proof IS NOT NULL;
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS approved_at timestamptz;
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS operation_id uuid;
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS action_digest bytea;
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS approved_targets uuid[];
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS started_by uuid;
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS started_at timestamptz;
ALTER TABLE runtime.rt_wait ADD COLUMN IF NOT EXISTS allowed_until timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS rt_approval_operation ON runtime.rt_wait(operation_id)
    WHERE operation_id IS NOT NULL;
ALTER TABLE runtime.rt_run ADD COLUMN IF NOT EXISTS goal_version integer NOT NULL DEFAULT 1;
ALTER TABLE runtime.rt_run ADD COLUMN IF NOT EXISTS origin uuid;
ALTER TABLE runtime.rt_run ADD COLUMN IF NOT EXISTS retried boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS runtime.rt_follow (
    parent uuid PRIMARY KEY REFERENCES runtime.rt_run,
    child uuid UNIQUE NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    kind text NOT NULL CHECK(kind IN ('revision','retry')),
    owner jsonb NOT NULL,
    request_id uuid NOT NULL,
    reference uuid NOT NULL,
    UNIQUE(owner, request_id)
);
CREATE TABLE IF NOT EXISTS runtime.rt_cancel (
    owner jsonb NOT NULL,
    request_id uuid NOT NULL,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    goal_version integer NOT NULL,
    total integer NOT NULL,
    stopped boolean NOT NULL,
    seq bigint NOT NULL,
    PRIMARY KEY(owner,request_id,run_id)
);
CREATE TABLE IF NOT EXISTS runtime.rt_effect (
    operation_id uuid NOT NULL,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    target uuid NOT NULL,
    proof uuid NOT NULL UNIQUE,
    state text NOT NULL CHECK(state IN ('applied','not_sent','failed','unknown')),
    PRIMARY KEY(operation_id,target)
);
