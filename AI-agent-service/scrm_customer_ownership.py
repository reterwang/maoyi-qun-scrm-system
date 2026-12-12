"""Coordinate one customer's owner and Base projection across local instances."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable

from scrm_high_intent_adapters import FeishuCustomerDimensionSink, HighIntentAdapterError, feishu_cell_text

USER_CONFIG = {"database_timeout_seconds": 120}
OWNER_FIELDS = {"owner_name": "负责企微", "owner_user_id": "负责企微ID"}


class CustomerOwnershipError(RuntimeError):
    pass


class CustomerOwnershipConflictError(CustomerOwnershipError):
    """A definite pre-send ownership gate rejection."""


class CustomerOwnership:
    def __init__(self, path: Path, *, clock: Callable = time.time):
        self.path, self.clock = Path(path), clock

    @staticmethod
    def scope(base: str, table: str) -> str:
        if not base or not table:
            raise CustomerOwnershipError("客户公共池未配置")
        return hashlib.sha256(json.dumps([base, table]).encode()).hexdigest()

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=USER_CONFIG["database_timeout_seconds"])
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS customer_owners (
                scope TEXT NOT NULL, uid TEXT NOT NULL, user_id TEXT NOT NULL,
                binding_id TEXT NOT NULL, owner_name TEXT NOT NULL DEFAULT '',
                conflict INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL,
                claimed_at INTEGER NOT NULL, PRIMARY KEY(scope,uid)
            );
            CREATE TABLE IF NOT EXISTS base_creations (
                scope TEXT NOT NULL, uid TEXT NOT NULL, started_at INTEGER NOT NULL,
                PRIMARY KEY(scope,uid)
            );
            CREATE TABLE IF NOT EXISTS customer_deliveries (
                scope TEXT NOT NULL, uid TEXT NOT NULL, delivery_key TEXT NOT NULL,
                status TEXT NOT NULL, updated_at INTEGER NOT NULL,
                PRIMARY KEY(scope,uid,delivery_key)
            );
            CREATE TABLE IF NOT EXISTS projection_versions (
                scope TEXT NOT NULL, uid TEXT NOT NULL, version INTEGER NOT NULL,
                PRIMARY KEY(scope,uid)
            );
            CREATE TABLE IF NOT EXISTS customer_owner_transfers (
                transfer_id TEXT PRIMARY KEY, scope TEXT NOT NULL, uid TEXT NOT NULL,
                from_user_id TEXT NOT NULL, from_binding_id TEXT NOT NULL,
                to_user_id TEXT NOT NULL, to_binding_id TEXT NOT NULL,
                operator_id TEXT NOT NULL, reason TEXT NOT NULL, transferred_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_customer_owner_transfers_customer
                ON customer_owner_transfers(scope,uid,transferred_at);
        """)
        return conn

    @staticmethod
    def _identity(sender: dict) -> tuple[str, str]:
        user, binding = str(sender.get("user_id") or ""), str(sender.get("binding_id") or "")
        if not user or not binding:
            raise CustomerOwnershipError("未绑定可靠企微身份，已停止客户处理")
        return user, binding

    def owner(self, scope: str, uid: str, *, connection=None) -> dict | None:
        if connection is not None:
            row = connection.execute("SELECT * FROM customer_owners WHERE scope=? AND uid=?", (scope, str(uid))).fetchone()
            return dict(row) if row else None
        with closing(self.connect()) as conn:
            return self.owner(scope, uid, connection=conn)

    @staticmethod
    def matches(owner: dict | None, sender: dict) -> bool:
        return bool(owner and not owner["conflict"] and owner["user_id"] == sender.get("user_id")
                    and owner["binding_id"] == sender.get("binding_id"))

    def available(self, scope: str, uid: str, sender: dict) -> bool:
        self._identity(sender)
        owner = self.owner(scope, uid)
        return owner is None or self.matches(owner, sender)

    def claim(self, scope: str, uid: str, sender: dict, *, source="dispatch", historical=False) -> bool:
        user, binding = self._identity(sender)
        uid = str(uid).strip()
        if not uid.isdigit():
            raise CustomerOwnershipError("客户 UID 无效")
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO customer_owners VALUES (?,?,?,?,?,0,?,?)",
                         (scope, uid, user, binding, str(sender.get("name") or ""), source, int(self.clock())))
            owner = self.owner(scope, uid, connection=conn)
            same = self.matches(owner, sender)
            if historical and not same and owner["source"] != "manual_transfer":
                # Two existing execution histories cannot be assigned by startup order.
                # An explicit operator transfer remains authoritative after restarts.
                conn.execute("UPDATE customer_owners SET conflict=1 WHERE scope=? AND uid=?", (scope, uid))
            return same

    def require(self, scope: str, uid: str, sender: dict) -> dict:
        self._identity(sender)
        owner = self.owner(scope, uid)
        if not self.matches(owner, sender):
            reason = "已有多账户执行历史，需人工核查归属" if owner and owner["conflict"] else "该客户未归属当前企微账户"
            raise CustomerOwnershipConflictError(reason)
        return owner

    def transfer(self, scope: str, uid: str, sender: dict, *, expected_user_id: str,
                 expected_binding_id: str, operator_id: str, reason: str) -> dict:
        """Explicitly transfer one owner after a human-reviewed conflict."""
        user, binding = self._identity(sender)
        uid, operator_id, reason = str(uid).strip(), str(operator_id).strip(), str(reason).strip()
        if not uid.isdigit():
            raise CustomerOwnershipError("客户 UID 无效")
        if not operator_id or len(operator_id) > 128 or any(ord(ch) < 32 for ch in operator_id):
            raise CustomerOwnershipError("操作人无效")
        if not re.fullmatch(r"[a-z0-9_]{1,64}", reason):
            raise CustomerOwnershipError("转移原因无效")
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            owner = self.owner(scope, uid, connection=conn)
            if not owner:
                raise CustomerOwnershipError("客户归属记录不存在")
            if self.matches(owner, sender) and owner["source"] == "manual_transfer":
                return {"transferred": False, "idempotent": True}
            if owner["user_id"] != str(expected_user_id) or owner["binding_id"] != str(expected_binding_id):
                raise CustomerOwnershipError("客户归属已变化，请刷新后重试")
            uncertain = conn.execute(
                "SELECT 1 FROM customer_deliveries WHERE scope=? AND uid=? AND status='sending' LIMIT 1",
                (scope, uid),
            ).fetchone()
            if uncertain:
                raise CustomerOwnershipError("存在发送结果未知的历史记录，禁止转移归属")
            now, transfer_id = int(self.clock()), uuid.uuid4().hex
            conn.execute(
                "INSERT INTO customer_owner_transfers VALUES (?,?,?,?,?,?,?,?,?,?)",
                (transfer_id, scope, uid, owner["user_id"], owner["binding_id"], user, binding,
                 operator_id, reason, now),
            )
            conn.execute(
                "UPDATE customer_owners SET user_id=?,binding_id=?,owner_name=?,conflict=0,"
                "source='manual_transfer',claimed_at=? WHERE scope=? AND uid=?",
                (user, binding, str(sender.get("name") or ""), now, scope, uid),
            )
            return {"transferred": True, "transfer_id": transfer_id}

    def block_unassigned(self, scope: str, uid: str) -> None:
        """Hold unexplained existing Base execution state for a manual decision."""
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO customer_owners VALUES (?,?,'','','',1,'unattributed_history',?)",
                         (scope, str(uid), int(self.clock())))

    def block(self, scope: str, uid: str) -> None:
        self.block_unassigned(scope, uid)
        with closing(self.connect()) as conn, conn:
            conn.execute("UPDATE customer_owners SET conflict=1 WHERE scope=? AND uid=?", (scope, str(uid)))

    @contextmanager
    def projection_lock(self):
        # Serialize the read-create/update cycle for every local publisher.
        # Creation reservations are committed before network calls, so an unknown
        # create result survives a crash and cannot cause a second Base row.
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            finally:
                conn.rollback()

    def begin_delivery(self, scope: str, uid: str, key: str, sender: dict) -> bool:
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self.matches(self.owner(scope, uid, connection=conn), sender):
                raise CustomerOwnershipError("该客户未归属当前企微账户")
            row = conn.execute("SELECT status FROM customer_deliveries WHERE scope=? AND uid=? AND delivery_key=?", (scope, uid, key)).fetchone()
            if row:
                if row[0] == "sent":
                    return False
                if row[0] == "sending":
                    raise CustomerOwnershipError("上一条发送结果未知，需人工核查，已阻止重复发送")
            conn.execute("INSERT INTO customer_deliveries VALUES (?,?,?,'sending',?) ON CONFLICT(scope,uid,delivery_key) DO UPDATE SET status='sending',updated_at=excluded.updated_at",
                         (scope, uid, key, int(self.clock())))
            return True

    def finish_delivery(self, scope: str, uid: str, key: str, *, success: bool, definite_failure=False) -> None:
        status = "sent" if success else "retryable" if definite_failure else "sending"
        with closing(self.connect()) as conn, conn:
            conn.execute("UPDATE customer_deliveries SET status=?,updated_at=? WHERE scope=? AND uid=? AND delivery_key=?",
                         (status, int(self.clock()), scope, uid, key))


class SharedCustomerDimensionSink(FeishuCustomerDimensionSink):
    """Only the owner's journal may project execution state to the public Base."""
    def __init__(self, client, base_token, table_id, ownership: CustomerOwnership, sender: Callable[[], dict]):
        super().__init__(client, base_token, table_id)
        self.ownership, self.sender = ownership, sender
        self.scope = ownership.scope(base_token, table_id)

    def validate_schema(self):
        lookup = super().validate_schema()
        fields = {self._field_name(field): field for field in self.client.fields(self.base_token, self.table_id)}
        for key, name in OWNER_FIELDS.items():
            field = fields.get(name)
            if not field or field.get("type") != 1:
                raise HighIntentAdapterError("公共客户池缺少负责企微字段，请完成升级配置", 409)
            lookup[key] = {**field, "resolved_name": name}
        return lookup

    def _write_values(self, lookup, customer, *, include_uid):
        values = super()._write_values(lookup, customer, include_uid=include_uid)
        for key, name in OWNER_FIELDS.items():
            if customer.get(key):
                values[name] = str(customer[key])
        return values

    def _normalise_customer(self, customer):
        row = super()._normalise_customer(customer)
        if row is not None:
            for key in OWNER_FIELDS:
                if customer.get(key):
                    row[key] = customer[key]
        return row

    def read(self):
        rows = super().read()
        raw_rows = self.client.records(self.base_token, self.table_id)
        raw = {str(row.get("record_id") or ""): row.get("fields") or {} for row in raw_rows}
        counts = {}
        for row in raw_rows:
            uid = feishu_cell_text((row.get("fields") or {}).get("UID"))
            counts[uid] = counts.get(uid, 0) + 1
        for uid, count in counts.items():
            if uid and count > 1:
                self.ownership.block(self.scope, uid)
        for row in rows:
            for key, name in OWNER_FIELDS.items():
                row[key] = feishu_cell_text(raw.get(row["record_id"], {}).get(name))
        return rows

    def upsert(self, customers, *, preserve_existing_state=False):
        sender = self.sender()
        customers = [dict(row) for row in customers]
        # Reserve previously unseen creations durably, then serialize all writers.
        # Shared UID owners never change; non-owners skip the whole projection.
        with self.ownership.projection_lock() as conn:
            lookup = self.validate_schema()
            remote = self._existing_by_uid(lookup["uid"])
            rows, skipped, suppressed, reserved = [], [], [], set()
            for item in customers:
                uid = str(item.get("uid") or "")
                owner = self.ownership.owner(self.scope, uid, connection=conn)
                if owner and not self.ownership.matches(owner, sender):
                    skipped.append(uid)
                    suppressed.append(uid)
                    continue
                if owner:
                    item.update(owner_user_id=owner["user_id"], owner_name=owner["owner_name"] or owner["user_id"])
                else:
                    # Intake can refresh profiles but never reset another journal's
                    # existing add/touch state. Only new rows receive defaults.
                    item = {key: value for key, value in item.items() if key in {"uid", "phone", "nickname", "customer_tags"}}
                    if uid not in remote:
                        item.update(connection_status="待建联", touch_stage_status="未建联")
                if uid not in remote:
                    prior = conn.execute("SELECT 1 FROM base_creations WHERE scope=? AND uid=?", (self.scope, uid)).fetchone()
                    if prior:
                        skipped.append(uid)
                        continue
                    conn.execute("INSERT INTO base_creations VALUES (?,?,?)", (self.scope, uid, int(self.ownership.clock())))
                    reserved.add(uid)
                rows.append(item)
            # Keep creation markers across failures; release the transaction only
            # after saving them, then reacquire and re-read before creating.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            current_rows = []
            for row in rows:
                uid = str(row.get("uid") or "")
                owner = self.ownership.owner(self.scope, uid, connection=conn)
                version = conn.execute("SELECT version FROM projection_versions WHERE scope=? AND uid=?", (self.scope, uid)).fetchone()
                if (owner and not self.ownership.matches(owner, sender)) or (version and int(row.get("_state_version") or 0) < version[0]):
                    skipped.append(uid)
                    suppressed.append(uid)
                    if uid in reserved:
                        # No create request has begun for this reservation yet.
                        # The winner must be able to publish the still-missing row.
                        conn.execute("DELETE FROM base_creations WHERE scope=? AND uid=?", (self.scope, uid))
                    continue
                current_rows.append(row)
            rows = current_rows
            report = super().upsert(rows, preserve_existing_state=preserve_existing_state)
            for row in rows:
                if row["uid"] not in report.get("skipped_uids", []):
                    conn.execute("INSERT INTO projection_versions VALUES (?,?,?) ON CONFLICT(scope,uid) DO UPDATE SET version=MAX(version,excluded.version)",
                                 (self.scope, row["uid"], int(row.get("_state_version") or 0)))
            conn.commit()
            report["skipped_uids"] = list(dict.fromkeys([*report.get("skipped_uids", []), *skipped]))
            report["skipped"] = len(report["skipped_uids"])
            report["suppressed_uids"] = list(dict.fromkeys(suppressed))
            report["status"] = "partial" if set(report["skipped_uids"]) - set(suppressed) else "completed"
            return report

    def update_state(self, record_id, fields_by_key):
        sender = self.sender()
        with self.ownership.projection_lock() as conn:
            rows = super().read()
            row = next((row for row in rows if row["record_id"] == record_id), None)
            if not row:
                raise CustomerOwnershipError("客户记录缺失或 UID 重复，已停止回填")
            owner = self.ownership.owner(self.scope, row["uid"], connection=conn)
            if not self.ownership.matches(owner, sender):
                raise CustomerOwnershipError("该客户未归属当前企微账户，已停止回填")
            version = conn.execute("SELECT version FROM projection_versions WHERE scope=? AND uid=?", (self.scope, row["uid"])).fetchone()
            incoming = int(fields_by_key.get("_state_version") or 0)
            if version and incoming < version[0]:
                return row
            payload = {**fields_by_key, "owner_user_id": owner["user_id"], "owner_name": owner["owner_name"] or owner["user_id"]}
            result = super().update_state(record_id, payload)
            conn.execute("INSERT INTO projection_versions VALUES (?,?,?) ON CONFLICT(scope,uid) DO UPDATE SET version=MAX(version,excluded.version)", (self.scope, row["uid"], incoming))
            conn.commit()
            return result
