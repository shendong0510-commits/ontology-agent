"""在 PostgreSQL 短事务内认领首问、消费启动资格、发布待答或终态。外部核权和回调留给运行服务。"""

from secrets import token_urlsafe
from typing import TYPE_CHECKING

import psycopg
from psycopg.types.json import Jsonb

from ontology_agent.application.event_delivery import DeliveryAccess, DeliveryOwner
from ontology_agent.application.run_creation import FirstQuestion
from ontology_agent.application.run_reads import ReadUnavailable
from ontology_agent.application.start_dispatch import StartClaim

from .run_creation import _PostgresStore

if TYPE_CHECKING:
    from ontology_agent.application.event_result import EventResult
    from ontology_agent.application.waiting_event import WaitingTask


# 所有路径先用同一连接顺序锁住待办、任务及原登记。后续版本即使仍在运行也不属于首问启动。
_START = """
    SELECT s.user_id, s.application, s.ontology, s.session_id, r.run_id,
           r.authorization_ref, r.authorization_revision, r.created_at
    FROM work_items w
    JOIN runs r ON r.run_id = w.run_id
    JOIN sessions s ON s.session_id = r.session_id
    JOIN commands c ON c.run_id = r.run_id AND c.operation = 'createRun' AND c.target = 'newSession'
        AND (c.user_id, c.application, c.ontology) = (s.user_id, s.application, s.ontology)
    JOIN run_events e ON e.run_id = r.run_id AND e.event_id = 1 AND e.version = 1 AND e.kind = 'progress'
    WHERE w.kind = 'start' AND w.version = 1 AND r.version = 1 AND r.last_event_id = 1
        AND r.read_only AND r.status = 'running'
"""
_NEXT = " ORDER BY r.created_at, w.run_id LIMIT 1 FOR UPDATE SKIP LOCKED"
_ITEM = "run_id = %s AND version = 1 AND kind = 'start'"
_AVAILABLE = "(state = 'pending' OR (state = 'claimed' AND lease_until <= clock_timestamp()))"
_EXPIRED = "state = 'dispatched' AND lease_until <= clock_timestamp()"


def _access(row: tuple) -> DeliveryAccess:
    return DeliveryAccess(DeliveryOwner(*row[:5]), *row[5:7])


def _held(db: psycopg.Connection, claim: StartClaim, question: FirstQuestion | None = None) -> bool:
    """先锁定同一次领取及原授权，后续条件更新再取实时时钟，避免锁等待耗尽期限。"""
    query = _START + " AND w.run_id = %s AND w.attempt = %s AND w.holder = %s"
    params = (claim.access.owner.run_id, claim.attempt, claim.holder)
    if question is not None:
        query += " AND r.question = %s AND r.context = %s"
        params += (question.question, Jsonb(question.context))
    row = db.execute(query + " FOR UPDATE", params).fetchone()
    return row is not None and _access(row) == claim.access


def _end(
    db: psycopg.Connection, run_id: str, condition: str, reason: str, failure: str | None, record: dict | None = None,
    waiting: WaitingTask | None = None,
) -> bool:
    """调用方已锁住首问。按当前阶段和期限裁决，任务、底稿、待办与唯一进度事件一起提交。"""
    changed = db.execute(
        f"""UPDATE work_items SET state = %s, failure = %s, holder = NULL, lease_until = NULL
            WHERE {_ITEM} AND {condition}""",
        (reason, failure, run_id),
    )
    if changed.rowcount != 1:
        return False
    payload = Jsonb(record) if record is not None else None
    if waiting is not None:
        values = ("waiting_input", None, None, payload, waiting.revision, waiting.goal_id)
    else:
        values = ("ended", reason, payload, None, None, None)
    updated = db.execute(
        """UPDATE runs SET status = %s, end_reason = %s, event_record = %s, waiting_record = %s,
               input_revision = %s, goal_id = %s, last_event_id = last_event_id + 1
           WHERE run_id = %s AND status = 'running' AND version = 1 AND last_event_id = 1
           RETURNING last_event_id, version""",
        (*values, run_id),
    ).fetchone()
    if updated is None:
        raise ReadUnavailable
    event = db.execute(
        "INSERT INTO run_events (run_id, event_id, version, kind) VALUES (%s, %s, %s, %s)",
        (run_id, *updated, "input_required" if waiting is not None else "ended"),
    )
    if event.rowcount != 1:
        raise ReadUnavailable
    return True


class PostgresStartStore(_PostgresStore):
    """每个方法独立提交。一次领取有 60 秒的固定有效期，派发或启动都不延长。"""

    def claim(self) -> StartClaim | None:
        """取一条未派发待办。锁后再次判断是否到期，重领时同时换凭据并递增代次。"""
        with self._transaction() as db:
            row = db.execute(_START + " AND " + _AVAILABLE + _NEXT).fetchone()
            if row is None:
                return None
            access = _access(row)
            holder = token_urlsafe(32)
            changed = db.execute(
                f"""UPDATE work_items SET state = 'claimed', attempt = attempt + 1, holder = %s,
                       lease_until = clock_timestamp() + interval '60 seconds'
                    WHERE {_ITEM} AND {_AVAILABLE} RETURNING attempt""",
                (holder, access.owner.run_id),
            ).fetchone()
            # 受理时点只交给执行端，原命令和持有资格仍按各自的字段核对。
            return StartClaim(access, changed[0], holder, row[7]) if changed is not None else None

    def dispatch(self, claim: StartClaim) -> bool:
        """确认提交后才能继续。只接受尚未派发的这次领取，不把重复请求视为成功。"""
        with self._transaction() as db:
            return _held(db, claim) and db.execute(
                f"""UPDATE work_items SET state = 'dispatched'
                    WHERE {_ITEM} AND state = 'claimed' AND lease_until > clock_timestamp()""",
                (claim.access.owner.run_id,),
            ).rowcount == 1

    def consume(self, claim: StartClaim) -> FirstQuestion | None:
        """第二次核权后在库内消费一次。仅凭相同的领取副本不能再次取出执行输入。"""
        with self._transaction() as db:
            if not _held(db, claim):
                return None
            run_id = claim.access.owner.run_id
            changed = db.execute(
                f"""UPDATE work_items SET started = true
                    WHERE {_ITEM} AND state = 'dispatched' AND NOT started AND lease_until > clock_timestamp()""",
                (run_id,),
            )
            if changed.rowcount != 1:
                return None
            row = db.execute("SELECT question, context FROM runs WHERE run_id = %s", (run_id,)).fetchone()
            return FirstQuestion(*row)

    def reject(self, claim: StartClaim, *, dispatched: bool) -> bool:
        """授权变化只终止尚未启动且状态与本次核权一致的尝试。"""
        state = "dispatched" if dispatched else "claimed"
        with self._transaction() as db:
            return _held(db, claim) and _end(
                db, claim.access.owner.run_id,
                f"state = '{state}' AND NOT started AND lease_until > clock_timestamp()",
                "rejected", "permission_denied",
            )

    def fail(self, claim: StartClaim) -> bool:
        """过期后的执行异常同样是迟到结果，不得抢先替清理程序结束任务。"""
        with self._transaction() as db:
            return _held(db, claim) and _end(
                db, claim.access.owner.run_id,
                "state = 'dispatched' AND started AND lease_until > clock_timestamp()",
                "failed", "execution_error",
            )

    def finish(self, claim: StartClaim, question: FirstQuestion, result: EventResult) -> bool:
        """消费后才可发布等待或结束。迟到的登记、拒绝或失败都不能覆盖清理结果。"""
        if result.waiting is not None and (
            result.reason != "waiting_input" or result.waiting.access != claim.access
            or result.waiting.question != question.question
        ):
            return False
        with self._transaction() as db:
            return _held(db, claim, question) and _end(
                db, claim.access.owner.run_id,
                "state = 'dispatched' AND started AND lease_until > clock_timestamp()",
                result.reason, result.failure, result.record, result.waiting,
            )

    def expire_one(self) -> bool:
        """显式结束至多一个派发后失联的任务。未派发的过期领取留给 claim 接手。"""
        with self._transaction() as db:
            row = db.execute(_START + " AND " + _EXPIRED + _NEXT).fetchone()
            return row is not None and _end(db, row[4], _EXPIRED, "failed", "dispatch_expired")
