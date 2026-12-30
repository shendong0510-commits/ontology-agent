"""图外行动的 PostgreSQL 短事务。命令遵循同一加锁顺序，技术排查只读已存在的同版快照。"""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid7

import psycopg
from psycopg.pq import TransactionStatus

from ontology_agent.adapters.platform.action_results import freeze_attempt
from ontology_agent.adapters.platform.actions import ActionFailure, ActionIdentity
from ontology_agent.application.action_session import public_ref
from ontology_agent.application.action_state import active, advance, bump

from .action_protection import LedgerError, Protection, encode

__all__ = ("ActionLedger", "ActionTransaction", "LedgerError")

_OWNER = """(user_id, application, ontology, authorization_ref, authorization_revision)
            = (%s, %s, %s, %s, %s)"""
_CURRENT = """action_runs r JOIN action_sessions USING (session_id)
              JOIN action_events e ON e.run_id = r.run_id AND e.event_id = r.last_event_id"""
_INTENT_STEPS = {
    "confirmed": {"submitting", "expired", "cancelled"},
    "submitting": {"submitting", "unknown", "applied", "invalid", "expired"},
    "unknown": {"unknown", "applied", "invalid", "expired"},
}


def _check(condition: object, code: str = "unavailable") -> None:
    if not condition:
        raise LedgerError(code)


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def _deadline(state: dict) -> datetime | None:
    """待确认与未派发项按凭据时限，预检与已派发项按租约。不能用凭据过期释放未决占用。"""
    try:
        if state["ref"]["status"] in ("waiting_confirmation", "confirmed"):
            raw = state["proposal"]["expiresAt"]
        elif state.get("leaseUntil") is not None:
            raw = state["leaseUntil"]
        else:
            return None
        deadline = datetime.fromisoformat(raw)
        _check(deadline.tzinfo is not None)
        return deadline
    except (KeyError, ValueError, TypeError):
        raise LedgerError() from None


def _binding(state: dict) -> tuple:
    """确认会推进任务版本，保留凭据时仍须是同一会话、开关代次与逐项冻结提议。"""
    ref, proposal = state["ref"], state.get("proposal")
    _check(ref["status"] in ("waiting_confirmation", "confirmed") and type(proposal) is dict
           and all(_text(proposal.get(k)) for k in ("itemRef", "proposalId", "expiresAt"))
           and type(proposal.get("proposalVersion")) is int and proposal["proposalVersion"] >= 0)
    matches = [i for i in state["items"] if type(i) is dict and i.get("itemRef") == proposal["itemRef"]]
    expected = "confirmed" if ref["status"] == "confirmed" else "validated"
    _check(len(matches) == 1 and matches[0].get("state") == expected)
    item = matches[0]
    _check(item.get("proposalId", proposal["proposalId"]) == proposal["proposalId"]
           and item.get("confirmationExpiresAt", proposal["expiresAt"]) == proposal["expiresAt"])
    # 只允许追加同意与意图等过程信息，不能在提议引用不变时替换已核参数或原预检。
    return ref["runId"], ref["sessionId"], state["generation"], proposal, item.get("checked"), item.get("preview")


def _fingerprint(secret: bytes | None) -> str | None:
    # 只在受认证的底稿内保存密文摘要，读取和登记同意无须解封确认值。
    return sha256(secret).hexdigest() if secret is not None else None


def _preserve_intent(current: dict | None, state: dict, secret: bytes | None) -> None:
    """后续查证、取消或收口只能在原意图上追加结果。派发后不能以取消代替平台终态。"""
    prior = current["ref"]["status"] if current else None
    if state["ref"]["status"] == "reconciling":
        # dispatch 先在本事务消费凭据。普通 save 不可直接跳过领取步骤。
        _check(prior in ("confirmed", "reconciling") and secret is None, "conflict")
    if prior not in ("confirmed", "reconciling"):
        return
    before = active(current)
    item = next((i for i in state["items"] if i.get("intentRef") == before["intentRef"]), None)
    _check(item and item["state"] in _INTENT_STEPS[before["state"]], "conflict")
    fields = ("itemRef", "proposalId", "confirmationExpiresAt", "checked", "preview", "agreement", "attempt")
    if prior == "reconciling":
        fields += ("dispatchedAt", "rechecked")
    _check(all(encode(before.get(k)) == encode(item.get(k)) for k in fields), "conflict")
    if item["state"] in _INTENT_STEPS:
        _check(active(state) is item, "conflict")


class ActionLedger:
    """连接工厂须返回指向受信 schema 的新空闲连接。装配和请求均不执行迁移。"""

    def __init__(self, connect: Callable[[], psycopg.Connection], key: bytes):
        _check(callable(connect))
        self._connect = connect
        self._protection = Protection(key)

    @contextmanager
    def _scope(
        self, application: str, ontology: str, *, snapshot: bool = False,
    ) -> Iterator[tuple[psycopg.Connection, bool, int]]:
        """命令先锁控制行。排查在同一只读快照核对控制行和原件，不能初始化或争抢任何写锁。"""
        scope = (application, ontology)
        _check(all(map(_text, scope)))
        try:
            connection = self._connect()
        except Exception:
            raise LedgerError() from None
        try:
            with closing(connection) as db:
                _check(db.info.transaction_status == TransactionStatus.IDLE)
                db.isolation_level = (
                    psycopg.IsolationLevel.REPEATABLE_READ if snapshot else psycopg.IsolationLevel.READ_COMMITTED
                )
                if snapshot:
                    db.read_only = True
                with db.transaction():
                    db.execute("SET LOCAL lock_timeout = '5s'")
                    db.execute("SET LOCAL transaction_timeout = '20s'")
                    if not snapshot:
                        db.execute(
                            """INSERT INTO action_controls (application, ontology, enabled, generation, seal)
                               VALUES (%s, %s, false, 0, %s) ON CONFLICT DO NOTHING""",
                            (*scope, self._protection.digest("control", scope, False, 0)),
                        )
                    query = "SELECT enabled, generation, seal FROM action_controls WHERE application = %s AND ontology = %s"
                    control = db.execute(query if snapshot else query + " FOR UPDATE", scope).fetchone()
                    _check(control is not None)
                    enabled, generation, seal = control
                    self._protection.verify(seal, "control", scope, enabled, generation)
                    yield db, enabled, generation
                    # 调用方即使截获 SQL 错误，也不能把已中止事务的隐式回滚当成提交成功。
                    _check(db.info.transaction_status == TransactionStatus.INTRANS)
        except psycopg.errors.UniqueViolation:
            raise LedgerError("conflict") from None
        except psycopg.Error:
            # 包括提交结果未知。绝不在这里重开事务或调用外部平台。
            raise LedgerError() from None

    def set_writes(self, application: str, ontology: str, enabled: bool) -> int:
        """只有开关切换才升代。停写同时撤销本范围所有未用凭据，重开不恢复旧提议。"""
        _check(type(enabled) is bool)
        scope = (application, ontology)
        with self._scope(*scope) as (db, current, generation):
            if current == enabled:
                return generation
            if not enabled:
                # 升代和批量擦除之前，逐项按原成员、原代次核验底稿与凭据，同锁下释放未派发占用。
                rows = db.execute(
                    f"""SELECT r.run_id, user_id, authorization_ref, authorization_revision
                        FROM {_CURRENT} WHERE application = %s AND ontology = %s AND e.status = 'confirmed'""",
                    scope,
                )
                for run_id, user, authorization, revision in rows:
                    owner = (user, *scope, authorization, revision)
                    tx = ActionTransaction(db, current, generation, owner, self._protection)
                    state = tx.read(run_id)
                    _check(state is not None and state["ref"]["status"] == "confirmed")
                    active(state).update(state="expired", message="已暂停写入，本项未提交。")
                    advance(state, end_reason="expired")
                    tx.save(state)
                # 旧待确认卡仍可查看或拒绝。重开后的新代次不能再用这批凭据。
                db.execute(
                    """UPDATE action_runs r SET secret = NULL FROM action_sessions s
                       WHERE s.application = %s AND s.ontology = %s
                         AND s.session_id = r.session_id AND r.secret IS NOT NULL""", scope,
                )
            generation += 1
            seal = self._protection.digest("control", scope, enabled, generation)
            changed = db.execute(
                """UPDATE action_controls SET enabled = %s, generation = %s, seal = %s
                   WHERE application = %s AND ontology = %s""", (enabled, generation, seal, *scope),
            )
            _check(changed.rowcount == 1)
        return generation

    @contextmanager
    def transaction(self, identity: ActionIdentity) -> Iterator[ActionTransaction]:
        """仅供本地事务操作。平台重核、预检和派发必须在事务外完成。"""
        with self._transaction(identity, snapshot=False) as tx:
            yield tx

    def inspect(self, identity: ActionIdentity, run_id: str) -> dict | None:
        """仅供受信端按原身份排查。验证与业务读取一致，退出只读事务后只交还底稿，不解封确认凭据。"""
        with self._transaction(identity, snapshot=True) as tx:
            return tx._load(run_id, lock=False)[0]

    @contextmanager
    def _transaction(self, identity: ActionIdentity, *, snapshot: bool) -> Iterator[ActionTransaction]:
        _check(type(identity) is ActionIdentity)
        owner = (identity.user, identity.application, identity.ontology, identity.authorization, identity.revision)
        with self._scope(identity.application, identity.ontology, snapshot=snapshot) as (db, enabled, generation):
            yield ActionTransaction(db, enabled, generation, owner, self._protection)


@dataclass(frozen=True, slots=True, repr=False)
class ActionTransaction:
    """仅命令入口持有控制锁并允许登记意图。事务都由账本统一收口。"""

    db: psycopg.Connection
    enabled: bool
    generation: int
    _owner: tuple[str, ...]
    _protection: Protection

    def now(self) -> datetime:
        """锁后取主库实时时钟，等待锁的时间不能延长预检和派发资格。"""
        return self.db.execute("SELECT clock_timestamp()").fetchone()[0]

    def check_session(self, session_id: str) -> bool:
        """只查本账本登记的会话。首次从只读会话接续时另由运行端核对父任务。"""
        row = self.db.execute(
            f"SELECT seal FROM action_sessions WHERE session_id = %s AND {_OWNER}",
            (session_id, *self._owner),
        ).fetchone()
        if row is None:
            return False
        self._protection.verify(row[0], "session", self._owner, session_id)
        return True

    def _document(self, state: dict, secret: bytes | None) -> bytes:
        return self._protection.seal(
            (state, _fingerprint(secret)), "document", self._owner, state["ref"]["runId"],
        )

    def _origin(self, checked: dict) -> bytes:
        """按已还原的起点类型和实键互斥。换人、换版、换候选或更名参数均不能绕过。"""
        try:
            action = checked["definition"]["id"]
            obj = checked["objects"][checked["origin"]]
            kind, key = obj["objectType"], obj["key"]
        except (KeyError, TypeError):
            raise LedgerError("conflict") from None
        _check(_text(action) and _text(kind) and (_text(key) or type(key) is int), "conflict")
        return self._protection.digest("in_flight", self._owner[1:3], action, kind, key)

    def assert_free(self, checked: dict) -> None:
        """预检占位和确认共用同一控制锁。冲突只报告不可占用，不披露另一笔的归属。"""
        row = self.db.execute("SELECT 1 FROM action_runs WHERE in_flight = %s", (self._origin(checked),))
        _check(row.fetchone() is None, "conflict")

    def _in_flight(self, state: dict) -> bytes | None:
        """从加密底稿重算唯一索引，防止状态和占用分开更新或在恢复时错配。"""
        item = active(state)
        status = state["ref"]["status"]
        if not item or item["state"] not in _INTENT_STEPS:
            _check(status not in ("confirmed", "reconciling"))
            return None
        _check(status == ("confirmed" if item["state"] == "confirmed" else "reconciling")
               and _text(item.get("intentRef")) and type(item.get("agreement")) is dict
               and type(item.get("attempt")) is dict and item["attempt"].get("run") == state["ref"]["runId"])
        return self._origin(item.get("checked"))

    def _load(self, run_id: str, *, lock: bool = True) -> tuple[dict | None, bytes | None]:
        """先按完整身份筛选，再交叉核对底稿、当前事件、到期索引与密文，防止错拼和旧版回填。"""
        row = self.db.execute(
            f"""SELECT session_id, seal, version, generation, due_at, document, secret, in_flight,
                       (SELECT status FROM action_events WHERE run_id = r.run_id AND event_id = r.last_event_id),
                       (SELECT max(event_id) FROM action_events WHERE run_id = r.run_id)
                FROM action_runs r JOIN action_sessions USING (session_id)
                WHERE run_id = %s AND {_OWNER}""" + (" FOR UPDATE OF r" if lock else ""), (run_id, *self._owner),
        ).fetchone()
        if row is None:
            return None, None
        session, seal, version, generation, due, document, secret, in_flight, status, latest = row
        self._protection.verify(seal, "session", self._owner, session)
        state, fingerprint = self._protection.open(document, "document", self._owner, run_id)
        ref = state["ref"]
        _check(ref["sessionId"] == session and ref["runId"] == run_id and ref["status"] == status
               and ref["version"] == version == latest and state["generation"] == generation <= self.generation
               and _deadline(state) == due and self._in_flight(state) == in_flight)
        # 停写会跨成员整批清空密文，此时旧代底稿仍可核对，不能据此恢复凭据。
        if secret is not None or generation == self.generation:
            _check(_fingerprint(secret) == fingerprint)
        return state, secret

    def read(self, run_id: str) -> dict | None:
        """不可见与不存在同样返回空。只返回已认证的底稿，不返回确认凭据。"""
        return self._load(run_id)[0]

    def _active(self, state: dict) -> bool:
        deadline = _deadline(state)
        return (self.enabled and state["generation"] == self.generation
                and deadline is not None and deadline > self.now())

    def save(self, state: dict, *, confirmation: str | None = None, keep: bool = False) -> None:
        """整份替换，版本和事件各推进一次。仅同提议登记同意可原样保留密文。"""
        ref = state.get("ref")
        _check(type(ref) is dict and ref.get("readOnly") is False and "confirmation" not in state
               and all(_text(ref.get(k)) for k in ("runId", "sessionId", "status"))
               and type(state.get("generation")) is int and type(state.get("items")) is list)
        run_id, session, version = ref["runId"], ref["sessionId"], ref.get("version")
        _check(type(version) is int and 1 <= version <= 9007199254740991
               and type(ref.get("lastEventId")) is int and ref["lastEventId"] == version, "conflict")
        current, previous = self._load(run_id)
        if current is None:
            _check(version == 1 and self.enabled and state["generation"] == self.generation, "conflict")
        else:
            _check(current["ref"]["status"] != "ended" and current["ref"]["sessionId"] == session
                   and version == current["ref"]["version"] + 1
                   and state["generation"] in (current["generation"], self.generation), "conflict")
        _preserve_intent(current, state, previous)
        secret = None
        _check(keep == (ref["status"] == "confirmed"))
        if keep or confirmation is not None:
            _check(self._active(state), "conflict")
            binding = _binding(state)
            if keep:
                _check(confirmation is None and previous is not None
                       and current["ref"]["status"] == "waiting_confirmation"
                       and encode(binding) == encode(_binding(current)))
                secret = previous
            else:
                _check(_text(confirmation) and ref["status"] == "waiting_confirmation")
                _check(current is None or current.get("proposal") is None, "conflict")
                secret = self._protection.seal(confirmation, "confirmation", self._owner, binding)
        values = (version, version, state["generation"], _deadline(state), self._document(state, secret),
                  secret, self._in_flight(state))
        if current is None:
            self.db.execute(
                """INSERT INTO action_sessions
                       (session_id, user_id, application, ontology, authorization_ref, authorization_revision, seal)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (session, *self._owner, self._protection.digest("session", self._owner, session)),
            )
            _check(self.check_session(session), "conflict")
            self.db.execute(
                """INSERT INTO action_runs
                       (run_id, session_id, version, last_event_id, generation, due_at, document, secret, in_flight)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""", (run_id, session, *values),
            )
        else:
            updated = self.db.execute(
                """UPDATE action_runs SET version = %s, last_event_id = %s, generation = %s,
                       due_at = %s, document = %s, secret = %s, in_flight = %s
                   WHERE run_id = %s AND session_id = %s AND version = %s""",
                (*values, run_id, session, version - 1),
            )
            _check(updated.rowcount == 1, "conflict")
        self.db.execute(
            "INSERT INTO action_events (run_id, event_id, status) VALUES (%s, %s, %s)",
            (run_id, version, ref["status"]),
        )

    def has_secret(self, run_id: str) -> bool:
        """检查有无有效密文，查看卡片时不解密确认值。"""
        state, secret = self._load(run_id)
        return secret is not None and self._active(state)

    def _ready(self, state: dict, status: str) -> dict:
        """等待锁后重新核对整项原件、版本、凭据和代次。仅能同意最新卡，或领取这次同意。"""
        ref = state.get("ref") if type(state) is dict else None
        _check(type(ref) is dict and ref.get("status") == status and _text(ref.get("runId")), "conflict")
        current, secret = self._load(ref["runId"])
        _check(secret is not None and encode(current) == encode(state) and self._active(state), "conflict")
        _binding(state)
        item, proposal = active(state), state["proposal"]
        version = ref["version"] - 1 if status == "confirmed" else ref["version"]
        _check(item and item["itemRef"] == proposal["itemRef"] and proposal["proposalVersion"] == version
               and item.get("proposalId") == proposal["proposalId"]
               and item.get("confirmationExpiresAt") == proposal["expiresAt"], "conflict")
        return item

    def confirm(self, state: dict) -> None:
        """同一事务登记独立意图、尝试和本人同意。保留密文，调用方随后登记命令回执。"""
        item = self._ready(state, "waiting_confirmation")
        ref, proposal = state["ref"], state["proposal"]
        self.assert_free(item.get("checked"))
        try:
            attempt = freeze_attempt(
                item["checked"], item["preview"], run=ref["runId"], intent_id=str(uuid7()),
                attempt_id=str(uuid7()), idempotency_key=token_urlsafe(32),
            )
        except (KeyError, ActionFailure):
            raise LedgerError("conflict") from None
        user, application, ontology, authorization, revision = self._owner
        # 主对象、版本、完整参数与原取证回执由同一项的 attempt 固定，预检回执另记。
        agreement = dict(
            user=user, application=application, ontology=ontology, authorization=authorization, revision=revision,
            sessionId=ref["sessionId"], itemRef=item["itemRef"], proposalId=proposal["proposalId"],
            proposalVersion=proposal["proposalVersion"], agreedAt=self.now().isoformat(),
            parameterDigest=sha256(encode(attempt["parameters"])).hexdigest(), previewReceipt=item["preview"]["receipt"],
        )
        item.update(state="confirmed", intentRef=public_ref(), attempt=attempt, agreement=agreement)
        bump(state, "confirmed")
        self.save(state, keep=True)

    def dispatch(self, state: dict, fresh: dict, lease_seconds: int) -> str:
        """只领取一次，保存独立重核依据与查证租约。外层事务成功提交前不得使用返回值。"""
        item = self._ready(state, "confirmed")
        checked = item["checked"]
        # 重核在事务外完成。这里只核对交接的是同一项的第二批依据，不用新回执重建提交参数。
        _check(type(lease_seconds) is int and lease_seconds > 0 and type(fresh) is dict
               and self._origin(fresh) == self._origin(checked)
               and all(encode(fresh.get(k)) == encode(checked.get(k)) for k in (
                   "itemRef", "identity", "release", "definition", "parameters",
               ))
               and _text(fresh.get("dataSnapshot")) and fresh["dataSnapshot"] != checked["dataSnapshot"]
               and type(fresh.get("receipts")) is list and fresh["receipts"]
               and all(_text(r) and r not in checked["receipts"] for r in fresh["receipts"]), "conflict")
        # 保存点覆盖消费和派发记录。即使上层在事务内处理异常，也不能只清空密文。
        with self.db.transaction():
            token = self.consume(state["ref"]["runId"])
            now = self.now()
            try:
                lease = now + timedelta(seconds=lease_seconds)
            except OverflowError:
                raise LedgerError("conflict") from None
            item.update(state="submitting", rechecked=fresh, dispatchedAt=now.isoformat())
            state["leaseUntil"] = lease.isoformat()
            bump(state, "reconciling")
            self.save(state)
        return token

    def consume(self, run_id: str) -> str:
        """仅供派发事务。解封后同事务清空，调用方必须等事务成功退出才能使用。"""
        state, secret = self._load(run_id)
        _check(secret is not None and state["ref"]["status"] == "confirmed" and self._active(state))
        token = self._protection.open(secret, "confirmation", self._owner, _binding(state))
        _check(_text(token))
        changed = self.db.execute(
            """UPDATE action_runs SET secret = NULL, document = %s
               WHERE run_id = %s AND secret = %s AND due_at > clock_timestamp()""",
            (self._document(state, None), run_id, secret),
        )
        _check(changed.rowcount == 1)
        return token

    def pending(self) -> list[str]:
        """恢复只领取本授权未派发项或到期的查证租约。没有租约的未决项等待用户手动查证。"""
        rows = self.db.execute(
            f"""SELECT r.run_id FROM {_CURRENT} WHERE {_OWNER} AND r.in_flight IS NOT NULL
                AND (e.status = 'confirmed' OR (e.status = 'reconciling' AND r.due_at <= %s))
                ORDER BY r.due_at, r.run_id""", (*self._owner, self.now()),
        )
        return [row[0] for row in rows]

    def due(self) -> list[str]:
        """返回本授权下需要检查到期的任务号。运行服务重读后决定如何推进状态。"""
        rows = self.db.execute(
            f"""SELECT run_id FROM action_runs JOIN action_sessions USING (session_id)
                WHERE {_OWNER} AND due_at <= %s ORDER BY due_at, run_id""", (*self._owner, self.now()),
        )
        return [row[0] for row in rows]

    def _command(self, scope: str, key: str) -> bytes:
        # 授权代次变化不能使同一个创建命令变成新键。回放时仍须核准原任务。
        _check(_text(scope) and _text(key))
        return self._protection.digest("command", self._owner[:3], scope, key)

    def prior(self, scope: str, key: str, body: dict) -> dict | None:
        """重发只取原受理引用，先核任务可见性，再检查规范化请求是否相同。"""
        command = self._command(scope, key)
        row = self.db.execute(
            "SELECT run_id, event_id, receipt FROM action_commands WHERE command_key = %s", (command,),
        ).fetchone()
        if row is None:
            return None
        run_id, event, receipt = row
        _check(self.read(run_id) is not None, "not_found")
        digest, ref = self._protection.open(receipt, "receipt", self._owner, command.hex(), run_id, event)
        _check(digest == self._protection.digest("body", body).hex(), "conflict")
        return ref

    def record(self, scope: str, key: str, body: dict, ref: dict) -> None:
        """命令只能指向已在同一事务核准的当前事件，重发须先走 prior。"""
        command = self._command(scope, key)
        run_id, event = ref["runId"], ref["lastEventId"]
        current = self.read(run_id)
        _check(current is not None and encode(current["ref"]) == encode(ref), "conflict")
        receipt = self._protection.seal(
            (self._protection.digest("body", body).hex(), ref),
            "receipt", self._owner, command.hex(), run_id, event,
        )
        self.db.execute(
            "INSERT INTO action_commands (command_key, run_id, event_id, receipt) VALUES (%s, %s, %s, %s)",
            (command, run_id, event, receipt),
        )
