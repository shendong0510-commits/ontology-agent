-- 首问受理的五类业务记录。由受信管理端在选定的应用 schema 内一次事务执行。
CREATE TABLE sessions (
    session_id text PRIMARY KEY,
    user_id text NOT NULL,
    application text NOT NULL,
    ontology text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

CREATE TABLE runs (
    run_id text PRIMARY KEY,
    session_id text NOT NULL REFERENCES sessions,
    authorization_ref text NOT NULL,
    authorization_revision text NOT NULL,
    question text NOT NULL,
    context jsonb NOT NULL CHECK (jsonb_typeof(context) = 'object'),
    read_only boolean NOT NULL DEFAULT true CHECK (read_only),
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'waiting_input', 'ended')),
    version bigint NOT NULL DEFAULT 1 CHECK (version BETWEEN 1 AND 9007199254740991),
    last_event_id bigint NOT NULL DEFAULT 1 CHECK (last_event_id BETWEEN 1 AND 9007199254740991),
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

-- 先争取唯一键，再写会话和任务。延迟检查外键允许只给赢得该键的请求建任务。
-- 首问的目标是新会话，尚不存在的会话号和任务号都不能参与去重。
CREATE TABLE commands (
    user_id text NOT NULL,
    application text NOT NULL,
    ontology text NOT NULL,
    operation text NOT NULL,
    target text NOT NULL,
    idempotency_key varchar(128) COLLATE "C" NOT NULL CHECK (idempotency_key <> ''),
    run_id text NOT NULL REFERENCES runs DEFERRABLE INITIALLY DEFERRED,
    PRIMARY KEY (user_id, application, ontology, operation, target, idempotency_key)
);

CREATE TABLE run_events (
    run_id text NOT NULL REFERENCES runs,
    event_id bigint NOT NULL,
    version bigint NOT NULL,
    kind text NOT NULL,
    PRIMARY KEY (run_id, event_id)
);

-- 仅保留接手所需的引用。认领、执行和租约由后续运行端另行实现。
CREATE TABLE work_items (
    run_id text NOT NULL REFERENCES runs,
    version bigint NOT NULL,
    kind text NOT NULL,
    state text NOT NULL,
    PRIMARY KEY (run_id, version, kind)
);
