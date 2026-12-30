-- 在 0001 的同一 schema 内显式执行。已有首问待办保留原键，按第零次尝试开始领取。
ALTER TABLE runs ADD COLUMN end_reason text
    CHECK (end_reason IS NULL OR (status = 'ended' AND end_reason IN ('failed', 'rejected')));

-- 只认一条原始首问命令。后续的补答等命令不在此约束内。
CREATE UNIQUE INDEX one_first_question ON commands (run_id)
    WHERE operation = 'createRun' AND target = 'newSession';

ALTER TABLE work_items
    ADD COLUMN attempt bigint NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    ADD COLUMN holder text,
    ADD COLUMN lease_until timestamptz,
    ADD COLUMN started boolean NOT NULL DEFAULT false,
    ADD COLUMN failure text,
    ADD CONSTRAINT start_state CHECK (kind <> 'start' OR (
        (state = 'pending' AND attempt = 0 AND NOT started
            AND holder IS NULL AND lease_until IS NULL AND failure IS NULL)
        OR (state IN ('claimed', 'dispatched') AND attempt > 0 AND (NOT started OR state = 'dispatched')
            AND holder IS NOT NULL AND lease_until IS NOT NULL AND failure IS NULL)
        OR (state IN ('failed', 'rejected') AND attempt > 0
            AND holder IS NULL AND lease_until IS NULL AND failure IS NOT NULL)
    ));
