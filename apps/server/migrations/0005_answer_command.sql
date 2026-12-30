-- 首问表与待答底稿原地升级。补答按用户、应用、本体、任务及问题隔离，保留原参数用于查证。
ALTER TABLE commands
    ADD COLUMN answer jsonb,
    ADD COLUMN answer_version bigint,
    ADD CONSTRAINT answer_parameters CHECK ((
        (operation <> 'answerQuestion' AND answer IS NULL AND answer_version IS NULL)
        OR (operation = 'answerQuestion' AND answer_version BETWEEN 1 AND 9007199254740990
            AND target ~ '^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$' AND split_part(target, '/', 1) = run_id
            AND answer -> 'expectedVersion' = to_jsonb(answer_version)
            AND (answer ? 'text') <> (answer ? 'choiceId'))
    ) IS TRUE);
CREATE UNIQUE INDEX one_answer_per_version ON commands (run_id, answer_version)
    WHERE operation = 'answerQuestion';

-- 受理后留存的原题位置比公开位置早一步。派发后可以释放底稿，原目标与输入修订保留至公布结果。
ALTER TABLE runs
    DROP CONSTRAINT run_waiting,
    ADD CONSTRAINT run_waiting CHECK ((
        (status <> 'waiting_input' AND input_revision IS NULL AND goal_id IS NULL AND waiting_record IS NULL)
        OR (status = 'running' AND last_event_id >= 4 AND version > 1 AND waiting_record IS NULL
            AND input_revision IS NOT NULL AND goal_id IS NOT NULL)
        OR (version < 9007199254740991 AND (
                (status = 'waiting_input' AND last_event_id <= 9007199254740988
                    AND waiting_record #> '{task,last_event_id}' = to_jsonb(last_event_id))
                OR (status = 'running' AND last_event_id BETWEEN 3 AND 9007199254740989
                    AND waiting_record #> '{task,last_event_id}' = to_jsonb(last_event_id - 1))
            )
            AND waiting_record #>> '{task,access,owner,run_id}' = run_id
            AND waiting_record #>> '{task,access,owner,session_id}' = session_id
            AND waiting_record #>> '{task,access,authorization}' = authorization_ref
            AND waiting_record #>> '{task,access,revision}' = authorization_revision
            AND waiting_record #>> '{task,question}' = question
            AND waiting_record #>> '{task,revision}' = input_revision
            AND waiting_record #>> '{task,goal_id}' = goal_id
            AND waiting_record #> '{task,version}' = to_jsonb(version))
    ) IS TRUE),
    DROP CONSTRAINT run_outcome,
    ADD CONSTRAINT run_outcome CHECK ((
        (status <> 'ended' AND end_reason IS NULL AND event_record IS NULL)
        OR (status = 'ended' AND end_reason IN ('failed', 'rejected') AND event_record IS NULL)
        OR (status = 'ended' AND end_reason IN ('delivered', 'insufficient_evidence', 'budget_exhausted')
            AND ((version = 1 AND last_event_id = 2) OR (version > 1 AND last_event_id >= 4))
            AND event_record ->> 'end_reason' = end_reason
            AND event_record #>> '{owner,run_id}' = run_id
            AND event_record #>> '{owner,session_id}' = session_id
            AND event_record ->> 'authorization' = authorization_ref
            AND jsonb_array_length(event_record -> 'entries') = CASE WHEN end_reason = 'delivered' THEN 1 ELSE 0 END)
    ) IS TRUE);

-- 补答的 started 表示选择已经正式消费。派发前最多两次领取，已派发不能重新领取。
ALTER TABLE work_items ADD CONSTRAINT answer_state CHECK (kind <> 'answer' OR (
    (state = 'pending' AND attempt = 0 AND NOT started AND holder IS NULL AND lease_until IS NULL AND failure IS NULL)
    OR (attempt BETWEEN 1 AND 2 AND (
        (state IN ('claimed', 'dispatched') AND started = (state = 'dispatched')
            AND holder IS NOT NULL AND lease_until IS NOT NULL AND failure IS NULL)
        OR (holder IS NULL AND lease_until IS NULL AND (
            (state = 'failed' AND failure IN ('dispatch_expired', 'review_expired', 'execution_error', 'invalid_registration'))
            OR (state = 'rejected' AND failure = 'permission_denied')
            OR (state IN ('delivered', 'insufficient_evidence', 'budget_exhausted', 'waiting_input')
                AND started AND failure IS NULL)
        ))
    ))
) IS TRUE);
