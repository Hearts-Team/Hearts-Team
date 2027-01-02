-- 한 DB에 둔 두 담당의 전달 기록. 다음 단계에서도 명령 재발행과 결과 통지를 구별한다.
CREATE TABLE IF NOT EXISTS runtime.rt_feature (
    command_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runtime.rt_run ON DELETE CASCADE,
    claim_id uuid NOT NULL REFERENCES runtime.rt_ticket ON DELETE CASCADE,
    branch_id uuid NOT NULL,
    model_call_id uuid UNIQUE,
    interrupt_id uuid,
    reservation_id uuid UNIQUE NOT NULL,
    envelope jsonb NOT NULL,
    deadline timestamptz NOT NULL,
    used_at timestamptz,
    cancelled boolean NOT NULL DEFAULT false,
    stopped_by uuid UNIQUE,
    conflicted boolean NOT NULL DEFAULT false,
    consumed boolean NOT NULL DEFAULT false,
    UNIQUE (run_id,branch_id),
    UNIQUE (run_id,interrupt_id),
    CHECK ((model_call_id IS NULL) = (interrupt_id IS NULL)),
    CHECK (used_at < deadline),
    CHECK (stopped_by IS NULL OR cancelled),
    CHECK (NOT consumed OR used_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS rt_feature_claim ON runtime.rt_feature(claim_id);

-- 기능 담당의 접수와 실행 진입은 별개다. 결과와 전달할 사건을 한꺼번에 확정한다.
CREATE TABLE IF NOT EXISTS runtime.rt_feature_reply (
    command_id uuid PRIMARY KEY REFERENCES runtime.rt_feature ON DELETE CASCADE,
    receipt_id uuid UNIQUE NOT NULL,
    started_at timestamptz,
    result jsonb,
    event_id uuid UNIQUE,
    CHECK ((result IS NULL) = (event_id IS NULL)),
    CHECK (result IS NULL OR started_at IS NOT NULL),
    UNIQUE (command_id,event_id)
);

-- 동일 명령의 원 결과만 가리킨다. 같은 통지를 다시 받아도 첫 수신 시각은 유지한다.
CREATE TABLE IF NOT EXISTS runtime.rt_feature_inbox (
    command_id uuid PRIMARY KEY,
    event_id uuid NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (command_id,event_id)
        REFERENCES runtime.rt_feature_reply(command_id,event_id) ON DELETE CASCADE
);
