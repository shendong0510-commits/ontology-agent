-- 图外行动的独立账本。可与 0001–0005 共用 schema，不授权普通任务切换到行动。
CREATE TABLE action_controls (
    application text NOT NULL,
    ontology text NOT NULL,
    enabled boolean NOT NULL,
    generation bigint NOT NULL CHECK (generation >= 0),
    seal bytea NOT NULL,
    PRIMARY KEY (application, ontology)
);

-- 会话号只接受同一成员和授权代次。只读父任务的归属由运行服务在首次登记前另验。
CREATE TABLE action_sessions (
    session_id text PRIMARY KEY,
    user_id text NOT NULL,
    application text NOT NULL,
    ontology text NOT NULL,
    authorization_ref text NOT NULL,
    authorization_revision text NOT NULL,
    seal bytea NOT NULL,
    FOREIGN KEY (application, ontology) REFERENCES action_controls
);
CREATE INDEX action_session_owner ON action_sessions (application, ontology, user_id);

-- 每次状态变更产生一个事件。只保留当前底稿和可单独撤销的确认凭据，不在事件中复制。
CREATE TABLE action_runs (
    run_id text PRIMARY KEY,
    session_id text NOT NULL REFERENCES action_sessions,
    version bigint NOT NULL CHECK (version BETWEEN 1 AND 9007199254740991),
    last_event_id bigint NOT NULL CHECK (last_event_id = version),
    generation bigint NOT NULL CHECK (generation >= 0),
    due_at timestamptz,
    document bytea NOT NULL,
    secret bytea
);
CREATE INDEX action_run_session ON action_runs (session_id);
CREATE INDEX action_run_due ON action_runs (due_at) WHERE due_at IS NOT NULL;

CREATE TABLE action_events (
    run_id text NOT NULL REFERENCES action_runs,
    event_id bigint NOT NULL,
    status text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, event_id)
);
ALTER TABLE action_runs ADD FOREIGN KEY (run_id, last_event_id)
    REFERENCES action_events DEFERRABLE INITIALLY DEFERRED;

-- 键按主体、命令和目标做带密钥的摘要。回放只返回该事件的原受理引用。
CREATE TABLE action_commands (
    command_key bytea PRIMARY KEY,
    run_id text NOT NULL,
    event_id bigint NOT NULL,
    receipt bytea NOT NULL,
    FOREIGN KEY (run_id, event_id) REFERENCES action_events
);
