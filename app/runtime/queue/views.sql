-- 원 사건의 기존 키와 큐 순번을 보존한다. 그래프 사건에는 큐 순번을 부여하지 않는다.
CREATE UNIQUE INDEX IF NOT EXISTS rt_queue_position ON runtime.rt_event(run_id,seq);
ALTER TABLE runtime.rt_event DROP CONSTRAINT IF EXISTS rt_event_pkey;
ALTER TABLE runtime.rt_event ALTER COLUMN seq DROP NOT NULL;
ALTER TABLE runtime.rt_event ADD COLUMN IF NOT EXISTS internal_seq bigint;
ALTER TABLE runtime.rt_event ADD COLUMN IF NOT EXISTS sse_id bigint;
ALTER TABLE runtime.rt_event ADD COLUMN IF NOT EXISTS agent_sequence bigint;
ALTER TABLE runtime.rt_event ADD COLUMN IF NOT EXISTS commit_revision bigint;
CREATE UNIQUE INDEX IF NOT EXISTS rt_internal_position ON runtime.rt_event(run_id,internal_seq);
CREATE UNIQUE INDEX IF NOT EXISTS rt_sse_position ON runtime.rt_event(run_id,sse_id);
CREATE UNIQUE INDEX IF NOT EXISTS rt_agent_position ON runtime.rt_event(run_id,agent_sequence);

CREATE TABLE IF NOT EXISTS runtime.rt_view (
    run_id uuid REFERENCES runtime.rt_run ON DELETE CASCADE,
    view_id uuid NOT NULL,
    recipient uuid NOT NULL,
    policy uuid NOT NULL,
    interactive boolean NOT NULL,
    expires_at timestamptz NOT NULL,
    last_seq bigint NOT NULL DEFAULT 0 CHECK(last_seq >= 0),
    PRIMARY KEY(run_id,view_id),
    UNIQUE(run_id,recipient)
);
CREATE TABLE IF NOT EXISTS runtime.rt_view_event (
    run_id uuid NOT NULL,
    view_id uuid NOT NULL,
    seq bigint NOT NULL CHECK(seq > 0),
    event_key text NOT NULL,
    PRIMARY KEY(run_id,view_id,seq),
    UNIQUE(run_id,view_id,event_key),
    FOREIGN KEY(run_id,view_id) REFERENCES runtime.rt_view ON DELETE CASCADE,
    FOREIGN KEY(run_id,event_key) REFERENCES runtime.rt_event(run_id,event_key) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS rt_view_expiry ON runtime.rt_view(expires_at);
