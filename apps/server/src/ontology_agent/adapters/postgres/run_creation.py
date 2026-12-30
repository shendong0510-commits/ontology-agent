"""用 PostgreSQL 唯一约束裁决首问重发。会话、任务、命令、首事件和待办共同提交。"""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from secrets import token_urlsafe

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from ontology_agent.application.event_delivery import DeliveryAccess, DeliveryOwner
from ontology_agent.application.run_creation import FirstQuestion, RunPrincipal, StoredRun
from ontology_agent.application.run_reads import ReadUnavailable


_COLUMNS = """
    s.user_id, s.application, s.ontology, s.session_id, r.run_id,
    r.authorization_ref, r.authorization_revision,
    r.version, r.last_event_id, r.status, r.read_only, r.end_reason
"""


def _record(row: tuple) -> StoredRun:
    """查重只取原始输入，按任务读取时仅待答底稿须与原话交叉核对。"""
    owner = DeliveryOwner(*row[:5])
    access = DeliveryAccess(owner, *row[5:7])
    original = FirstQuestion(*row[12:14]) if row[12] is not None else None
    return StoredRun(access, *row[7:11], original, row[11], *row[14:])


@dataclass(frozen=True, repr=False)
class _PostgresStore:
    """接入方提供新的空闲连接，预先限定可信业务 schema。每次调用在提交或回滚后关闭连接。"""

    connect: Callable[[], psycopg.Connection]

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        """必须拥有顶层事务，否则退出保存点时无法保证受理记录已经提交。"""
        try:
            with closing(self.connect()) as connection:
                if connection.info.transaction_status != TransactionStatus.IDLE:
                    raise ReadUnavailable
                connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                with connection.transaction():
                    yield connection
        except psycopg.Error as exc:
            # 包括提交结果不明。首问只能查原键，派发不能因失联进入回调。
            raise ReadUnavailable from exc


class PostgresRunStore(_PostgresStore):
    """负责首问登记、原键查证与最新授权快照所需的业务记录。"""

    def create_or_find(self, principal: RunPrincipal, key: str, question: FirstQuestion) -> StoredRun:
        """首次登记和同键回查均返回当前进度。内容是否一致由运行服务在重核可见性后判断。"""
        scope = (*principal.subject, "createRun", "newSession", key)
        with self._transaction() as db:
            run_id = token_urlsafe(18)
            inserted = db.execute(
                """INSERT INTO commands
                    (user_id, application, ontology, operation, target, idempotency_key, run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (user_id, application, ontology, operation, target, idempotency_key)
                   DO NOTHING RETURNING run_id""",
                (*scope, run_id),
            ).fetchone()
            if inserted is None:
                # 唯一约束可能等过另一事务。READ COMMITTED 需要下一条语句才能看到刚提交的记录。
                row = db.execute(
                    f"""SELECT {_COLUMNS}, r.question, r.context
                        FROM commands c JOIN runs r USING (run_id) JOIN sessions s USING (session_id)
                        WHERE c.user_id = %s AND c.application = %s AND c.ontology = %s
                        AND c.operation = %s AND c.target = %s AND c.idempotency_key = %s""",
                    scope,
                ).fetchone()
                if row is None:
                    raise ReadUnavailable
                return _record(row)

            session_id = token_urlsafe(18)
            db.execute(
                "INSERT INTO sessions (session_id, user_id, application, ontology) VALUES (%s, %s, %s, %s)",
                (session_id, *principal.subject),
            )
            progress = db.execute(
                """INSERT INTO runs
                    (run_id, session_id, authorization_ref, authorization_revision, question, context)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   RETURNING version, last_event_id, status, read_only""",
                (run_id, session_id, principal.authorization, principal.revision,
                 question.question, Jsonb(question.context)),
            ).fetchone()
            version, event_id, _, _ = progress
            db.execute(
                "INSERT INTO run_events (run_id, event_id, version, kind) VALUES (%s, %s, %s, 'progress')",
                (run_id, event_id, version),
            )
            db.execute(
                "INSERT INTO work_items (run_id, version, kind, state) VALUES (%s, %s, 'start', 'pending')",
                (run_id, version),
            )
            owner = DeliveryOwner(*principal.subject, session_id, run_id)
            return StoredRun(DeliveryAccess(owner, principal.authorization, principal.revision), *progress, question)

    def find(self, principal: RunPrincipal, run_id: str) -> StoredRun | None:
        """同一语句取进度和底稿文本。先结束事务，由运行端核实任务可见性后才能解析。"""
        with self._transaction() as db:
            row = db.execute(
                f"""SELECT {_COLUMNS},
                           CASE WHEN r.status = 'waiting_input' THEN r.question END,
                           CASE WHEN r.status = 'waiting_input' THEN r.context END,
                           r.event_record::text, r.waiting_record::text, r.input_revision, r.goal_id
                    FROM runs r JOIN sessions s USING (session_id)
                    WHERE s.user_id = %s AND s.application = %s AND s.ontology = %s AND r.run_id = %s""",
                (*principal.subject, run_id),
            ).fetchone()
            return _record(row) if row is not None else None
