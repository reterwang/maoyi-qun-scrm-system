"""Explicit, local cross-channel handover; never copies or delivers messages."""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import time
from typing import Iterator

from scrm_personal_events import personal_conversation_parts


class ContinuityError(ValueError):
    """A handover does not satisfy the explicit identity or isolation contract."""


class ContinuityStore:
    """One confirmed account pair and one active endpoint per conversation pair."""

    def __init__(self, path: str | Path, allowed_root: str | Path | None = None, *, initialize: bool = True):
        self.path = Path(path)
        self.initialize = initialize
        self.allowed_root = Path(allowed_root).resolve() if allowed_root else None
        marker = self.path.with_name(self.path.name + ".initialized")
        if not initialize or marker.exists():
            self.initialize = False
            with closing(self._connect()) as db:
                required = {"accounts", "account_pairs", "conversation_pairs", "endpoints", "audit"}
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not required.issubset(tables):
                    raise ContinuityError("接续记录库不完整，已阻止发送；请恢复原记录库")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    binding_id TEXT PRIMARY KEY, channel TEXT NOT NULL,
                    base_dir TEXT NOT NULL, account_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS account_pairs (
                    left_id TEXT NOT NULL, right_id TEXT NOT NULL,
                    PRIMARY KEY(left_id, right_id));
                CREATE TABLE IF NOT EXISTS conversation_pairs (
                    id INTEGER PRIMARY KEY, active_side INTEGER NOT NULL,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS endpoints (
                    pair_id INTEGER NOT NULL, side INTEGER NOT NULL,
                    binding_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                    PRIMARY KEY(binding_id, conversation_id), UNIQUE(pair_id, side));
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, action TEXT NOT NULL,
                    affected_count INTEGER NOT NULL, created_at INTEGER NOT NULL);
            """)
        marker.touch(exist_ok=True)
        self.initialize = False

    def _connect(self) -> sqlite3.Connection:
        if self.initialize:
            db = sqlite3.connect(self.path, timeout=30)
        else:
            db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _account(self, account: dict) -> dict:
        result = {key: str(account.get(key) or "").strip()
                  for key in ("binding_id", "channel", "base_dir", "weling_user_id")}
        if not all(result.values()) or result["channel"] not in {"wecom", "personal"}:
            raise ContinuityError("账号身份或渠道不完整")
        base = Path(result["base_dir"]).resolve()
        if self.allowed_root is None:
            raise ContinuityError("管理操作必须指定允许的数据目录")
        if not base.is_relative_to(self.allowed_root):
            raise ContinuityError("账号数据目录不在允许范围")
        source = (base / "customer_service.db").resolve()
        if not source.is_relative_to(self.allowed_root) or not source.is_file():
            raise ContinuityError("账号数据库不存在或目录不合法")
        return {"binding_id": result["binding_id"], "channel": result["channel"],
                "base_dir": str(base), "account_id": result["weling_user_id"]}

    @staticmethod
    @contextmanager
    def _source(account: dict) -> Iterator[sqlite3.Connection]:
        base = Path(account["base_dir"])
        path = base / "customer_service.db"
        if base.resolve() != base or path.resolve().parent != base or not path.is_file():
            raise ContinuityError("账号数据库路径变化，请重新核对数据目录")
        # mode=ro prevents accidental creation and all writes to source history.
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            yield db
        finally:
            db.close()

    @staticmethod
    def _valid_conversation(account: dict, row: sqlite3.Row | dict | None) -> bool:
        if not row or row["account_id"] != account["account_id"] or row["conversation_type"] != "private":
            return False
        cid = row["conversation_id"]
        if account["channel"] == "personal":
            parts = personal_conversation_parts(cid)
            return bool(parts and not parts[2] and parts[0] == account["account_id"])
        return cid.startswith("S:") and not cid.startswith(("PS:", "PR:"))

    def _verify_conversation(self, account: dict, cid: str) -> None:
        with self._source(account) as source:
            row = source.execute("SELECT conversation_id,account_id,conversation_type FROM conversations WHERE conversation_id=?", (cid,)).fetchone()
        if not self._valid_conversation(account, row):
            raise ContinuityError("必须选择属于该账号的已存在私聊会话")

    @staticmethod
    def _register(db: sqlite3.Connection, account: dict) -> None:
        old = db.execute("SELECT * FROM accounts WHERE binding_id=?", (account["binding_id"],)).fetchone()
        if old and dict(old) != account:
            raise ContinuityError("已关联账号身份或目录变化，请先核对账号")
        db.execute("INSERT OR IGNORE INTO accounts VALUES (?,?,?,?)", tuple(account[k] for k in ("binding_id", "channel", "base_dir", "account_id")))

    def link_accounts(self, source_account: dict, target_account: dict, *, confirmed: bool = False) -> dict:
        """Register a trusted cross-channel pair only after human confirmation."""
        if confirmed is not True:
            raise ContinuityError("需要人工确认账号关联")
        source, target = self._account(source_account), self._account(target_account)
        if source["binding_id"] == target["binding_id"] or source["channel"] == target["channel"]:
            raise ContinuityError("请选择不同渠道的两个独立账号")
        left, right = sorted((source["binding_id"], target["binding_id"]))
        with self._transaction() as db:
            self._register(db, source)
            self._register(db, target)
            db.execute("INSERT OR IGNORE INTO account_pairs VALUES (?,?)", (left, right))
            db.execute("INSERT INTO audit(action,affected_count,created_at) VALUES ('link_accounts',2,?)", (int(time.time()),))
        return {"linked": True}

    def list_contacts(self, account: dict) -> list[dict]:
        """List exact private IDs for confirmation; names never establish identity."""
        trusted = self._account(account)
        with self._source(trusted) as source:
            rows = source.execute("SELECT conversation_id,account_id,conversation_type,display_name FROM conversations WHERE account_id=? AND conversation_type='private' ORDER BY conversation_id", (trusted["account_id"],)).fetchall()
        return [{"conversation_id": row["conversation_id"], "display_name": row["display_name"] or "", "account_id": row["account_id"]}
                for row in rows if self._valid_conversation(trusted, row)]

    def switch(self, source_account: dict, source_conversation: str, target_account: dict,
               target_conversation: str, *, confirmed: bool = False) -> dict:
        """Atomically activate the confirmed counterpart and block the old endpoint."""
        if confirmed is not True:
            raise ContinuityError("需要人工确认联系人是同一人")
        source, target = self._account(source_account), self._account(target_account)
        if source["binding_id"] == target["binding_id"] or source["channel"] == target["channel"]:
            raise ContinuityError("不支持相同账号或相同渠道接续")
        left, right = sorted((source["binding_id"], target["binding_id"]))
        with self._transaction() as db:
            self._register(db, source)
            self._register(db, target)
            if not db.execute("SELECT 1 FROM account_pairs WHERE left_id=? AND right_id=?", (left, right)).fetchone():
                raise ContinuityError("请先关联这两个账号")
            self._verify_conversation(source, source_conversation)
            self._verify_conversation(target, target_conversation)
            src = self._state(db, source["binding_id"], source_conversation)
            dst = self._state(db, target["binding_id"], target_conversation)
            now = int(time.time())
            if src or dst:
                if not src or not dst or src["pair_id"] != dst["pair_id"]:
                    raise ContinuityError("会话已关联其他联系人，不允许合并或接续链")
                # Repeating the exact command is idempotent; reverse requires the pair.
                db.execute("UPDATE conversation_pairs SET active_side=?,updated_at=? WHERE id=?", (dst["side"], now, dst["pair_id"]))
            else:
                pair_id = db.execute("INSERT INTO conversation_pairs(active_side,created_at,updated_at) VALUES (1,?,?)", (now, now)).lastrowid
                db.executemany("INSERT INTO endpoints VALUES (?,?,?,?)", ((pair_id, 0, source["binding_id"], source_conversation), (pair_id, 1, target["binding_id"], target_conversation)))
            db.execute("INSERT INTO audit(action,affected_count,created_at) VALUES ('switch',2,?)", (now,))
            return self._state(db, target["binding_id"], target_conversation) or {}

    @staticmethod
    def _state(db: sqlite3.Connection, binding_id: str, conversation_id: str) -> dict | None:
        row = db.execute("""SELECT e.pair_id,e.side,p.active_side,other.binding_id AS peer_binding_id,
            other.conversation_id AS peer_conversation_id,a.channel AS peer_channel
            FROM endpoints e JOIN conversation_pairs p ON p.id=e.pair_id
            JOIN endpoints other ON other.pair_id=e.pair_id AND other.side<>e.side
            JOIN accounts a ON a.binding_id=other.binding_id
            WHERE e.binding_id=? AND e.conversation_id=?""", (binding_id, conversation_id)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["active"] = row["side"] == row["active_side"]
        result["linked"] = True
        return result

    def get_state(self, binding_id: str, conversation_id: str) -> dict:
        """Return only the explicitly paired endpoint for this binding/conversation."""
        with closing(self._connect()) as db:
            return self._state(db, binding_id, conversation_id) or {"active": True, "linked": False}

    def send_block_reason(self, binding_id: str, conversation_id: str) -> str:
        """Empty means allowed; an inactive endpoint is blocked for all send types."""
        return "此会话已切换到另一渠道，请在接续会话回复" if not self.get_state(binding_id, conversation_id)["active"] else ""

    @contextmanager
    def send_guard(self, binding_id: str, conversation_id: str) -> Iterator[None]:
        """Serialize a final external send against switching the active endpoint."""
        with self._transaction() as db:
            state = self._state(db, binding_id, conversation_id)
            if state and not state["active"]:
                raise ContinuityError("此会话已切换到另一渠道，请在接续会话回复")
            yield

    def history(self, binding_id: str, conversation_id: str, *, limit: int = 100, offset: int = 0) -> dict:
        """Read counterpart history only; drafts remain drafts and are never replayed."""
        limit, offset = max(1, min(200, int(limit))), max(0, int(offset))
        with closing(self._connect()) as db:
            state = self._state(db, binding_id, conversation_id)
            if not state:
                return {"items": [], "total": 0, "active": True, "linked": False}
            account = dict(db.execute("SELECT * FROM accounts WHERE binding_id=?", (state["peer_binding_id"],)).fetchone())
        self._verify_conversation(account, state["peer_conversation_id"])
        with self._source(account) as source:
            query = """SELECT 'message' AS kind,id,content,created_at,direction,
                       CASE WHEN direction='in' THEN 'received' ELSE 'sent' END AS status
                       FROM messages WHERE conversation_id=? AND account_id=?
                       UNION ALL SELECT 'reply',id,reply_content,created_at,'out',status
                       FROM reply_records WHERE conversation_id=? AND account_id=?"""
            params = (state["peer_conversation_id"], account["account_id"]) * 2
            total = source.execute("SELECT COUNT(*) FROM (" + query + ")", params).fetchone()[0]
            rows = source.execute("SELECT * FROM (" + query + ") ORDER BY created_at DESC,kind,id DESC LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
        return {**state, "linked": True, "total": total, "limit": limit, "offset": offset,
                "items": [{**dict(row), "source_channel": account["channel"],
                           "source_binding_id": state["peer_binding_id"],
                           "source_conversation_id": state["peer_conversation_id"]} for row in rows]}
