-- 0006 尚未发起操作，旧草稿和待确认卡均无占用。确认时与加密意图同一行写入摘要。
ALTER TABLE action_runs ADD COLUMN in_flight bytea CHECK (octet_length(in_flight) = 32);

-- 摘要已绑定应用、本体、行动和核查起点。不能再按成员、授权代次或版本拆分唯一性。
CREATE UNIQUE INDEX action_run_in_flight ON action_runs (in_flight) WHERE in_flight IS NOT NULL;
