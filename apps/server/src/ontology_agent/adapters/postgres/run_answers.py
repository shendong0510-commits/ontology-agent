"""短事务收取原题答复、裁决有限次重核与读前派发。外部核权和平台访问均在事务外。"""

from dataclasses import replace
from secrets import token_urlsafe

import psycopg
from psycopg.types.json import Jsonb

from ontology_agent.application.answer_dispatch import AnswerClaim, answer_consumed
from ontology_agent.application.event_result import EventResult
from ontology_agent.application.run_creation import RunPrincipal, StoredRun
from ontology_agent.application.run_reads import ReadUnavailable

from .run_creation import _COLUMNS, _PostgresStore, _record


_RUN = f"""{_COLUMNS}, r.question, r.context, r.event_record::text, r.waiting_record::text, r.input_revision, r.goal_id"""
_WORK = f"""
    SELECT {_RUN}, split_part(c.target, '/', 2), c.answer, w.state
    FROM work_items w
    JOIN runs r ON w.run_id = r.run_id
    JOIN sessions s ON r.session_id = s.session_id
    JOIN commands c ON c.run_id = r.run_id AND c.operation = 'answerQuestion' AND c.answer_version = w.version
        AND (c.user_id, c.application, c.ontology) = (s.user_id, s.application, s.ontology)
    JOIN run_events e ON e.run_id = r.run_id AND e.event_id = r.last_event_id
        AND e.version = r.version AND e.kind = 'progress'
    WHERE w.kind = 'answer' AND r.status = 'running' AND r.read_only
        AND ((NOT w.started AND w.version = r.version AND r.waiting_record IS NOT NULL)
            OR (w.started AND w.version + 1 = r.version AND r.waiting_record IS NULL))
"""
_NEXT = " ORDER BY r.created_at, w.run_id LIMIT 1 FOR UPDATE SKIP LOCKED"
_ITEM = "run_id = %s AND version = %s AND kind = 'answer'"
_AVAILABLE = "(state = 'pending' OR (state = 'claimed' AND attempt < 2 AND lease_until <= clock_timestamp()))"
_EXPIRED = "(state = 'dispatched' OR (state = 'claimed' AND attempt = 2)) AND lease_until <= clock_timestamp()"


def _lookup(
    db: psycopg.Connection, subject: tuple, run_id: str, question_id: str, key: str,
) -> tuple[StoredRun, dict | None] | None:
    """题号和任务号都不含斜线。原键只关联本主体本题，查证不要求旧题仍在展示。"""
    row = db.execute(
        f"""SELECT {_RUN}, c.answer
            FROM runs r JOIN sessions s USING (session_id)
            LEFT JOIN commands c ON c.run_id = r.run_id AND c.operation = 'answerQuestion'
                AND (c.user_id, c.application, c.ontology) = (s.user_id, s.application, s.ontology)
                AND c.target = %s AND c.idempotency_key = %s
            WHERE (s.user_id, s.application, s.ontology) = (%s, %s, %s) AND r.run_id = %s""",
        (f"{run_id}/{question_id}", key, *subject, run_id),
    ).fetchone()
    return (_record(row[:-1]), row[-1]) if row else None


def _event(db: psycopg.Connection, run_id: str, position: tuple | None, kind: str) -> None:
    """任务更新与其唯一公开事件必须成对成功。"""
    if position is None or db.execute(
        "INSERT INTO run_events (run_id, event_id, version, kind) VALUES (%s, %s, %s, %s)",
        (run_id, *position, kind),
    ).rowcount != 1:
        raise ReadUnavailable


def _held(db: psycopg.Connection, claim: AnswerClaim, dispatched: bool) -> bool:
    """在同一锁下核对任务、命令和持有人。期限留到锁后更新时按数据库时钟检查。"""
    run = claim.run
    row = db.execute(
        _WORK + " AND w.run_id = %s AND w.version = %s AND w.attempt = %s AND w.holder = %s FOR UPDATE",
        (run.access.owner.run_id, run.version, claim.attempt, claim.holder),
    ).fetchone()
    if row is None or row[-3:] != (claim.question_id, claim.answer, "dispatched" if dispatched else "claimed"):
        return False
    return _record(row[:-3]) == replace(
        run, status="running", version=run.version + int(dispatched), last_event_id=run.last_event_id + 1 + int(dispatched),
        waiting_record=None if dispatched else run.waiting_record,
    )


def _publish(
    db: psycopg.Connection, run_id: str, version: int, result: EventResult, *,
    consumed: bool, dispatched: bool, expired: bool = False,
) -> bool:
    """调用方已锁住原工作项。派发决定已经推进过版本，只有直接消费才随结果一起推进。"""
    condition = _EXPIRED if expired else "lease_until > clock_timestamp()"
    if db.execute(
        f"""UPDATE work_items SET state = %s, started = %s, failure = %s, holder = NULL, lease_until = NULL
            WHERE {_ITEM} AND {condition}""",
        (result.reason, consumed, result.failure, run_id, version),
    ).rowcount != 1:
        return False
    waiting = result.waiting
    payload = Jsonb(result.record) if result.record is not None else None
    if waiting:
        values = ("waiting_input", None, None, payload, waiting.revision, waiting.goal_id)
    else:
        values = ("ended", result.reason, payload, None, None, None)
    position = db.execute(
        """UPDATE runs SET status = %s, end_reason = %s, event_record = %s, waiting_record = %s,
               input_revision = %s, goal_id = %s, version = version + %s, last_event_id = last_event_id + 1
           WHERE run_id = %s RETURNING last_event_id, version""",
        (*values, int(consumed and not dispatched), run_id),
    ).fetchone()
    _event(db, run_id, position, "input_required" if waiting else "ended")
    return True


class PostgresAnswerStore(_PostgresStore):
    """受理和执行共用的持久化入口。一个方法一次提交，不在访问平台时占有连接。"""

    def lookup(self, principal: RunPrincipal, run_id: str, question_id: str, key: str):
        """先按当前主体取任务及查证参数。"""
        with self._transaction() as db:
            return _lookup(db, principal.subject, run_id, question_id, key)

    def receive(self, expected: StoredRun, question_id: str, key: str, answer: dict):
        """先锁原任务，下一条语句才可见竞争者刚提交的命令。原题任何变化都不采用旧核验。"""
        owner = expected.access.owner
        subject = owner.user, owner.application, owner.ontology
        run_id = owner.run_id
        with self._transaction() as db:
            db.execute("SELECT run_id FROM runs WHERE run_id = %s FOR UPDATE", (run_id,))
            found = _lookup(db, subject, run_id, question_id, key)
            if found != (expected, None) or expected.status != "waiting_input":
                return found
            version = expected.version
            if db.execute(
                """INSERT INTO commands
                   (user_id, application, ontology, operation, target, idempotency_key, run_id, answer_version, answer)
                   VALUES (%s, %s, %s, 'answerQuestion', %s, %s, %s, %s, %s)""",
                (*subject, f"{run_id}/{question_id}", key, run_id, version, Jsonb(answer)),
            ).rowcount != 1 or db.execute(
                "INSERT INTO work_items (run_id, version, kind, state) VALUES (%s, %s, 'answer', 'pending')",
                (run_id, version),
            ).rowcount != 1:
                raise ReadUnavailable
            position = db.execute(
                """UPDATE runs SET status = 'running', last_event_id = last_event_id + 1
                   WHERE run_id = %s AND waiting_record #>> '{choices,item,identity}' = %s
                   RETURNING last_event_id, version""",
                (run_id, question_id),
            ).fetchone()
            _event(db, run_id, position, "progress")
            return replace(expected, status="running", last_event_id=position[0]), answer

    def claim(self) -> AnswerClaim | None:
        """按数据库时钟给本次重核和可能的读取共 60 秒。只允许未决定派发的领取到期后再试一次。"""
        with self._transaction() as db:
            row = db.execute(_WORK + " AND " + _AVAILABLE + _NEXT).fetchone()
            if row is None:
                return None
            current = _record(row[:-3])
            holder = token_urlsafe(32)
            changed = db.execute(
                f"""UPDATE work_items SET state = 'claimed', holder = %s, attempt = attempt + 1,
                       lease_until = clock_timestamp() + interval '60 seconds'
                    WHERE {_ITEM} AND {_AVAILABLE} RETURNING attempt""",
                (holder, current.access.owner.run_id, current.version),
            ).fetchone()
            # 由行上独立进度还原原题预期，不能从待核底稿倒推它自己的版本。
            waiting = replace(current, status="waiting_input", last_event_id=current.last_event_id - 1)
            return AnswerClaim(waiting, row[-3], row[-2], changed[0], holder) if changed else None

    def dispatch(self, claim: AnswerClaim) -> bool:
        """只允许当前持有人正式消费一次。提交回执丢失也不可再次进入读取。"""
        run = claim.run
        run_id = run.access.owner.run_id
        with self._transaction() as db:
            if not _held(db, claim, False) or db.execute(
                f"""UPDATE work_items SET state = 'dispatched', started = true
                    WHERE {_ITEM} AND lease_until > clock_timestamp()""",
                (run_id, run.version),
            ).rowcount != 1:
                return False
            position = db.execute(
                """UPDATE runs SET waiting_record = NULL, version = version + 1, last_event_id = last_event_id + 1
                   WHERE run_id = %s RETURNING last_event_id, version""",
                (run_id,),
            ).fetchone()
            _event(db, run_id, position, "progress")
            return True

    def finish(self, claim: AnswerClaim, result: EventResult, *, dispatched: bool, consumed: bool) -> bool:
        """等待转移、交付或停因均只发布给本次未过期的实际持有者。"""
        run = claim.run
        if consumed is not answer_consumed(result, dispatched=dispatched):
            return False
        if not consumed and result.reason not in ("failed", "rejected"):
            return False
        if (result.waiting is not None) != (result.reason == "waiting_input"):
            return False
        if result.waiting and (
            dispatched or result.waiting != replace(
                run.waiting_task(), version=run.version + 1, last_event_id=run.last_event_id + 2,
            )
        ):
            return False
        with self._transaction() as db:
            return _held(db, claim, dispatched) and _publish(
                db, run.access.owner.run_id, run.version, result, consumed=consumed, dispatched=dispatched,
            )

    def expire_one(self) -> bool:
        """清理一次已派发失联或两次重核到期。未核实的选择不推进版本。"""
        with self._transaction() as db:
            row = db.execute(_WORK + " AND " + _EXPIRED + _NEXT).fetchone()
            if row is None:
                return False
            current = _record(row[:-3])
            dispatched = row[-1] == "dispatched"
            failure = "dispatch_expired" if dispatched else "review_expired"
            return _publish(
                db, current.access.owner.run_id, current.version - int(dispatched),
                EventResult("failed", failure=failure), consumed=dispatched, dispatched=dispatched, expired=True,
            )
