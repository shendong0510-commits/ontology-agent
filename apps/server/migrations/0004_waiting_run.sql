-- 0003 的 run_outcome 继续约束等待时没有交付底稿和结束原因。待答另存原目标与输入修订。
ALTER TABLE runs
    ADD COLUMN input_revision text,
    ADD COLUMN goal_id text,
    ADD COLUMN waiting_record jsonb,
    ADD CONSTRAINT run_waiting CHECK ((
        (status <> 'waiting_input' AND input_revision IS NULL AND goal_id IS NULL AND waiting_record IS NULL)
        OR (status = 'waiting_input' AND version < 9007199254740991 AND last_event_id <= 9007199254740988
            AND waiting_record #>> '{task,access,owner,run_id}' = run_id
            AND waiting_record #>> '{task,access,owner,session_id}' = session_id
            AND waiting_record #>> '{task,access,authorization}' = authorization_ref
            AND waiting_record #>> '{task,access,revision}' = authorization_revision
            AND waiting_record #>> '{task,question}' = question
            AND waiting_record #>> '{task,revision}' = input_revision
            AND waiting_record #>> '{task,goal_id}' = goal_id
            AND waiting_record #> '{task,version}' = to_jsonb(version)
            AND waiting_record #> '{task,last_event_id}' = to_jsonb(last_event_id))
    ) IS TRUE);

-- 首问已完成本次推进。即使任务还在等待，也不能重领首问。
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
            OR (state IN ('delivered', 'insufficient_evidence', 'budget_exhausted', 'waiting_input')
                AND started AND failure IS NULL)
        ))
    ) IS TRUE);
