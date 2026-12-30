-- 先执行 0001、0002。底稿与公开进度同存一行，读取无须在两个快照间拼接结果。
-- runs_check 是 0002 为 status 与 end_reason 生成的联合约束。
ALTER TABLE runs
    DROP CONSTRAINT runs_check,
    ADD COLUMN event_record jsonb,
    ADD CONSTRAINT run_outcome CHECK ((
        (status <> 'ended' AND end_reason IS NULL AND event_record IS NULL)
        OR (status = 'ended' AND end_reason IN ('failed', 'rejected') AND event_record IS NULL)
        OR (status = 'ended' AND end_reason IN ('delivered', 'insufficient_evidence', 'budget_exhausted')
            AND version = 1 AND last_event_id = 2
            AND event_record ->> 'end_reason' = end_reason
            AND event_record #>> '{owner,run_id}' = run_id
            AND event_record #>> '{owner,session_id}' = session_id
            AND event_record ->> 'authorization' = authorization_ref
            AND jsonb_array_length(event_record -> 'entries') = CASE WHEN end_reason = 'delivered' THEN 1 ELSE 0 END)
    ) IS TRUE);

-- 既有已派发、已拒绝与已失败行保留原凭据规则。完成的业务结果必须已经消费过启动资格。
ALTER TABLE work_items
    DROP CONSTRAINT start_state,
    ADD CONSTRAINT start_state CHECK (kind <> 'start' OR (
        (state = 'pending' AND attempt = 0 AND NOT started
            AND holder IS NULL AND lease_until IS NULL AND failure IS NULL)
        OR (state IN ('claimed', 'dispatched') AND attempt > 0 AND (NOT started OR state = 'dispatched')
            AND holder IS NOT NULL AND lease_until IS NOT NULL AND failure IS NULL)
        OR (attempt > 0 AND holder IS NULL AND lease_until IS NULL AND (
            (state = 'failed' AND failure IN ('dispatch_expired', 'execution_error', 'invalid_registration', 'unsupported_wait'))
            OR (state = 'rejected' AND failure = 'permission_denied')
            OR (state IN ('delivered', 'insufficient_evidence', 'budget_exhausted') AND started AND failure IS NULL)
        ))
    ) IS TRUE);
