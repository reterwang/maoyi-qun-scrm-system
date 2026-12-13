"""Durable customer lifecycle state for the high-intent workflow.

This module is intentionally transport-free.  Feishu, Doris, One-Service and
Weiling are injected by the desktop application, while every state change is
first persisted locally as an event plus a customer-dimension projection
outbox item.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from scrm_client_auth import _dpapi_protect, _dpapi_unprotect

CHINA_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
WECHAT_STATES = {"未添加", "搜索中", "待人工确认", "申请已提交", "已添加", "添加失败", "手机号异常", "已停用"}
LIFECYCLE_STATES = {"线索入池", "待加人", "申请中", "已建联", "自动跟进", "AI接管", "流程完成", "失效停用"}
SOP_STAGES = ("T", "T+1", "T+2", "T+3~6", "T+7~13 唤醒", "T+14~20 沉默", "T+21~30 低活", "T+30+ 流失")

# ``extra`` is an internal convenience used by the dispatcher, but its keys
# eventually become SQL identifiers.  Keep the set explicit so a malformed
# upstream payload can never turn into an arbitrary UPDATE clause.  Snapshot
# metadata is recorded in the event/outbox JSON and is not treated as a
# customer-table column.
TRANSITION_EXTRA_COLUMNS = frozenset({
    "dimension_record_id", "dimension_target_id", "dimension_collected_at", "source_rule_id", "source_rule_version", "source_rule_hash",
    "first_pool_at", "last_hit_at", "doris_snapshot_json", "computed_customer_tags_json", "dimension_sync_status",
    "batch_id", "connected_at", "requested_at", "conversation_id", "account_id", "client_id",
    "channel", "remote_target_hash", "attempt_count", "last_attempt_at", "next_attempt_at",
    "claim_token", "claim_client_id", "claim_expires_at", "error_type", "error_summary",
    "operator_id", "proactive_send_status", "stage_entered_at", "next_executable_at",
    "message_sequence", "message_count", "last_message_at", "next_message_at", "stop_reason",
})


class _ClosingConnection:
    """SQLite contexts commit but do not close; Windows needs explicit close."""
    def __init__(self, connection: sqlite3.Connection): self.connection = connection
    def __enter__(self): return self.connection.__enter__()
    def __exit__(self, *args):
        try: return self.connection.__exit__(*args)
        finally: self.connection.close()
    def __getattr__(self, name): return getattr(self.connection, name)


def now_epoch() -> int:
    return int(time.time())


def identifier_hash(value: object) -> str:
    return hashlib.sha256(str(value or "").strip().encode("utf-8")).hexdigest()


def encrypt(value: object) -> str:
    return _dpapi_protect(str(value or "").encode("utf-8")).hex()


def decrypt(value: object) -> str:
    return _dpapi_unprotect(bytes.fromhex(str(value or ""))).decode("utf-8") if value else ""


def sop_stage(connected_at: int | None, current: int | None = None) -> str | None:
    if not connected_at:
        return None
    current = int(current or now_epoch())
    start = datetime.fromtimestamp(int(connected_at), CHINA_TZ).date()
    today = datetime.fromtimestamp(current, CHINA_TZ).date()
    days = max(0, (today - start).days)
    if days == 0: return "T"
    if days == 1: return "T+1"
    if days == 2: return "T+2"
    if days <= 6: return "T+3~6"
    if days <= 13: return "T+7~13 唤醒"
    if days <= 20: return "T+14~20 沉默"
    if days <= 30: return "T+21~30 低活"
    return "T+30+ 流失"


@dataclass
class LifecycleStore:
    connect: Callable[[], sqlite3.Connection]
    clock: Callable[[], int] = now_epoch

    def __post_init__(self):
        factory = self.connect
        self.connect = lambda: _ClosingConnection(factory())

    def _row(self, conn: sqlite3.Connection, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def customer(self, uid: object) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (str(uid),))

    def customers(self, limit: int = 1000) -> list[dict[str, Any]]:
        """Return the local execution records for the Base workbench projection."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM proactive_customers ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(5000, int(limit))),),
            ).fetchall()
        return [dict(row) for row in rows]

    def projection_customers(self, dimension_target_id: object, limit: int = 1000) -> list[dict[str, Any]]:
        """Return projection rows plus an aggregate interaction timestamp.

        A timestamp is exposed only for an already-confirmed local
        UID-to-conversation mapping.  The query deliberately selects no
        message body, sender, direction, or chat metadata.
        """
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT c.*,
                  MAX(m.received_at) AS last_interaction_at,
                  (
                    SELECT confirmed.remote_contact_id_ciphertext
                    FROM proactive_contact_mappings AS confirmed
                    WHERE confirmed.uid = c.uid
                      AND confirmed.mapping_status = 'confirmed'
                    ORDER BY confirmed.updated_at DESC, confirmed.id DESC
                    LIMIT 1
                  ) AS remote_contact_id_ciphertext
                FROM proactive_customers AS c
                LEFT JOIN proactive_contact_mappings AS cm
                  ON cm.uid = c.uid
                 AND cm.mapping_status = 'confirmed'
                 AND COALESCE(cm.conversation_id, '') <> ''
                LEFT JOIN messages AS m
                  ON m.conversation_id = cm.conversation_id
                 AND c.wechat_status = '已添加'
                 AND COALESCE(cm.conversation_id, '') <> ''
                -- Rows with a missing target are legacy local snapshots. They
                -- may already have a UID row in the current customer table;
                -- projecting them repairs stale empty fields without moving
                -- or writing the retired table.
                WHERE (c.dimension_target_id = ? OR c.dimension_target_id IS NULL)
                GROUP BY c.uid
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                (str(dimension_target_id or ""), max(1, min(5000, int(limit)))),
            ).fetchall()
        return [dict(row) for row in rows]

    def customer_uids_for_dimension(self, dimension_target_id: object, limit: int = 5000) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT uid FROM proactive_customers WHERE dimension_target_id = ? OR dimension_target_id IS NULL ORDER BY updated_at DESC LIMIT ?",
                (str(dimension_target_id or ""), max(1, min(5000, int(limit)))),
            ).fetchall()
        return [str(row[0]) for row in rows if str(row[0] or "").isdigit()]

    def refresh_customer_snapshot(self, uid: object, profile: dict[str, Any], *, dimension_target_id: object = "", source: str = "doris_refresh") -> dict[str, Any] | None:
        """Refresh Doris-owned fields without changing lifecycle or intake quota."""
        uid = str(uid or "").strip()
        if not uid.isdigit():
            return None
        with self.connect() as conn:
            old = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))
            if not old:
                return None
            profile = dict(profile or {})
            now = self.clock()
            assignments = {
                "profile_json": json.dumps(profile, ensure_ascii=False),
                "doris_snapshot_json": json.dumps(profile, ensure_ascii=False),
                "nickname": str(profile.get("nickname") or profile.get("buyer_nick") or old.get("nickname") or "").strip(),
                "last_hit_at": now,
                "updated_at": now,
            }
            target = str(dimension_target_id or "").strip()
            if target and not str(old.get("dimension_target_id") or "").strip():
                assignments["dimension_target_id"] = target
            snapshot_changed = any(
                old.get(k) != v
                for k, v in assignments.items()
                if k in {"profile_json", "doris_snapshot_json", "nickname", "dimension_target_id"}
            )
            needs_retry = str(old.get("dimension_sync_status") or "").strip().lower() in {"error", "failed"}
            if snapshot_changed or needs_retry:
                assignments["dimension_sync_status"] = "pending"
            conn.execute("UPDATE proactive_customers SET " + ", ".join(f"{k} = ?" for k in assignments) + " WHERE uid = ?", list(assignments.values()) + [uid])
            current = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or old
            if snapshot_changed or needs_retry:
                self._enqueue_projection(conn, current, reason="customer_snapshot_refreshed", source=source, metadata={"source": "doris"})
            return current

    def replace_tag_sources(self, uid: object, tags: Iterable[dict[str, Any]]) -> None:
        uid = str(uid or "")
        now = self.clock()
        rows = [(uid, str(item.get("tag") or ""), str(item.get("rule_id") or ""), item.get("rule_version"), str(item.get("source_hash") or ""), now) for item in tags if item.get("tag") and item.get("rule_id")]
        with self.connect() as conn:
            conn.execute("DELETE FROM proactive_customer_tag_sources WHERE uid = ?", (uid,))
            if rows:
                conn.executemany("INSERT OR REPLACE INTO proactive_customer_tag_sources (uid, tag, rule_id, rule_version, source_hash, updated_at) VALUES (?, ?, ?, ?, ?, ?)", rows)

    def tag_sources(self, uid: object) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM proactive_customer_tag_sources WHERE uid = ?", (str(uid or ""),)).fetchall()
        return [dict(row) for row in rows]

    def set_computed_customer_tags(self, uid: object, tags: list[str] | tuple[str, ...] | set[str]) -> None:
        """Remember only tags generated by rules after their Base write succeeds."""
        unique = list(dict.fromkeys(str(tag).strip() for tag in tags if str(tag).strip()))
        with self.connect() as conn:
            conn.execute(
                "UPDATE proactive_customers SET computed_customer_tags_json = ? WHERE uid = ?",
                (json.dumps(unique, ensure_ascii=False), str(uid or "")),
            )

    def refresh_sop_stages(self, current: int | None = None) -> int:
        """Advance connected customers to the calendar stage for the current day.

        This changes only the customer lifecycle projection.  It never queues
        or sends a message, so the daily Base stage refresh stays separate
        from the 09:00 outbound-message schedule.
        """
        timestamp = int(current or self.clock())
        refreshed = 0
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM proactive_customers "
                "WHERE wechat_status = '已添加' "
                "AND lifecycle_status IN ('已建联', '自动跟进') "
                "AND connected_at IS NOT NULL"
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                target_stage = sop_stage(int(row["connected_at"]), timestamp)
                if not target_stage or target_stage == row.get("sop_stage"):
                    continue
                self._transition(
                    conn,
                    row,
                    stage=target_stage,
                    reason="daily_sop_stage_refresh",
                    source="daily_projection",
                )
                refreshed += 1
        return refreshed

    def all_events(self, limit: int = 2000) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM proactive_lifecycle_events ORDER BY created_at DESC LIMIT ?",
                (max(1, min(5000, int(limit))),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _enqueue_projection(
        self,
        conn: sqlite3.Connection,
        row: dict[str, Any],
        *,
        reason: str,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Queue a projection of the *current* row without a state change."""
        event_id = "snapshot-" + uuid.uuid4().hex
        version = int(row.get("state_version") or 0)
        payload = {
            "uid": str(row.get("uid") or ""),
            "wechat_status": str(row.get("wechat_status") or ""),
            "lifecycle_status": str(row.get("lifecycle_status") or ""),
            "sop_stage": row.get("sop_stage"),
            "state_version": version,
            "event_id": event_id,
        }
        conn.execute(
            "INSERT INTO proactive_state_outbox "
            "(event_id, uid, destination, payload_json, state_version, status, created_at, updated_at) "
            "VALUES (?, ?, 'dimension', ?, ?, 'pending', ?, ?)",
            (
                event_id,
                row["uid"],
                json.dumps(payload, ensure_ascii=False),
                version,
                self.clock(),
                self.clock(),
            ),
        )
        conn.execute(
            "INSERT INTO proactive_lifecycle_events "
            "(event_id, uid, old_wechat_status, new_wechat_status, old_lifecycle_status, "
            "new_lifecycle_status, old_sop_stage, new_sop_stage, reason, source, state_version, metadata_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                row["uid"],
                row.get("wechat_status"),
                row.get("wechat_status"),
                row.get("lifecycle_status"),
                row.get("lifecycle_status"),
                row.get("sop_stage"),
                row.get("sop_stage"),
                str(reason)[:500],
                str(source)[:64],
                version,
                json.dumps(metadata or {}, ensure_ascii=False),
                self.clock(),
            ),
        )
        return event_id

    def upsert_customer(self, uid: object, phone: object, nickname: object = "", profile: dict[str, Any] | None = None, *, source: str = "collection", extra: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str(uid or "").strip()
        if not uid.isdigit():
            raise ValueError("customer UID is required")
        now = self.clock()
        phone_text = str(phone or "").strip()
        incoming_extra = dict(extra or {})
        unknown_extra = set(incoming_extra) - TRANSITION_EXTRA_COLUMNS
        if unknown_extra:
            raise ValueError("unsupported customer fields: " + ", ".join(sorted(unknown_extra)))
        with self.connect() as conn:
            old = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))
            if old:
                # Preserve the first pool timestamp and never replace a good
                # phone/nickname with an empty Doris value.  A re-hit still
                # creates a projection outbox item when any owned snapshot
                # field changes, even though no lifecycle status changed.
                assignments: dict[str, object] = {
                    "phone_ciphertext": encrypt(phone_text) if phone_text else old.get("phone_ciphertext") or "",
                    "phone_hash": identifier_hash(phone_text) if phone_text else old.get("phone_hash") or "",
                    "phone_mask": ("***" + phone_text[-4:]) if phone_text else old.get("phone_mask") or "",
                    "nickname": str(nickname or "").strip() or old.get("nickname") or "",
                    "profile_json": json.dumps(profile or {}, ensure_ascii=False),
                    "doris_snapshot_json": json.dumps(profile or {}, ensure_ascii=False),
                    "updated_at": now,
                }
                for key, value in incoming_extra.items():
                    if key == "first_pool_at" and old.get(key):
                        continue
                    # A fresh Doris hit in the same customer table must not
                    # extend the day's intake allowance. The timestamp is
                    # replaced only when a customer is deliberately moved to
                    # another release-pinned customer dimension.
                    if (
                        key == "dimension_collected_at"
                        and str(old.get("dimension_target_id") or "")
                        == str(incoming_extra.get("dimension_target_id") or "")
                        and old.get(key)
                    ):
                        continue
                    assignments[key] = value
                changed = any(old.get(key) != value for key, value in assignments.items() if key != "updated_at")
                if not changed:
                    # Keep updated_at stable for a truly identical re-hit; it
                    # should not create needless Base writes or reorder rows.
                    return old
                assignments["dimension_sync_status"] = "pending"
                conn.execute(
                    "UPDATE proactive_customers SET " + ", ".join(f"{key} = ?" for key in assignments) + " WHERE uid = ?",
                    list(assignments.values()) + [uid],
                )
                current = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or old
                self._enqueue_projection(
                    conn,
                    current,
                    reason="customer_snapshot_updated",
                    source=source,
                    metadata={"changed_fields": sorted(key for key in assignments if key != "updated_at")},
                )
                return self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or {}
            status = "未添加" if phone_text else "手机号异常"
            allowed_extra = {key: value for key, value in incoming_extra.items() if key in TRANSITION_EXTRA_COLUMNS}
            names = ["uid", "uid_hash", "uid_ciphertext", "phone_ciphertext", "phone_hash", "nickname", "profile_json", "wechat_status", "lifecycle_status", "created_at", "updated_at"] + list(allowed_extra)
            # ``phone_mask`` is optional in old databases, but is part of the
            # formal schema and useful for local diagnostics.
            if "phone_mask" not in names:
                names.insert(5, "phone_mask")
                values_mask = "***" + phone_text[-4:] if phone_text else ""
            else:
                values_mask = ""
            values = [uid, identifier_hash(uid), encrypt(uid), encrypt(phone_text) if phone_text else "", identifier_hash(phone_text) if phone_text else "", str(nickname or ""), json.dumps(profile or {}, ensure_ascii=False), status, "待加人", now, now] + list(allowed_extra.values())
            if "phone_mask" in names and len(values) == len(names) - 1:
                values.insert(5, values_mask)
            conn.execute("INSERT INTO proactive_customers (" + ", ".join(names) + ") VALUES (" + ", ".join("?" for _ in names) + ")", values)
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or {}
            self._transition(conn, row, wechat_status=status, lifecycle_status="待加人", reason="collection_created", source=source)
            return self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or {}

    def resolve_missing_phone(self, uid: object, phone: object) -> dict[str, Any]:
        """Recover a waiting customer after One-Service supplies its phone."""
        uid = str(uid or "").strip()
        phone_text = str(phone or "").strip()
        if not uid or not phone_text:
            raise ValueError("uid and phone are required")
        with self.connect() as conn:
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))
            if not row:
                raise ValueError("customer not found")
            if row.get("wechat_status") != "手机号异常" or row.get("lifecycle_status") != "待加人":
                return row
            conn.execute(
                "UPDATE proactive_customers SET phone_ciphertext = ?, phone_hash = ?, phone_mask = ? WHERE uid = ?",
                (encrypt(phone_text), identifier_hash(phone_text), "***" + phone_text[-4:], uid),
            )
            current = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or row
            self._transition(
                conn,
                current,
                wechat_status="未添加",
                lifecycle_status="待加人",
                reason="phone_resolved_retry",
                source="one_service",
                extra={"error_type": "", "error_summary": ""},
            )
            return self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or {}

    def requeue_for_changed_dimension_phone(self, uid: object, phone: object, *, record_id: object = "") -> dict[str, Any] | None:
        """Start a new contact cycle when Base explicitly resets a changed phone."""
        uid = str(uid or "").strip()
        phone_text = str(phone or "").strip()
        record_id = str(record_id or "").strip()
        if not uid or not phone_text:
            return None
        now = self.clock()
        with self.connect() as conn:
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))
            if not row or str(row.get("phone_hash") or "") == identifier_hash(phone_text):
                return None
            existing_record_id = str(row.get("dimension_record_id") or "").strip()
            if record_id and existing_record_id and record_id != existing_record_id:
                return None

            # Preserve sent-message audit rows while freeing their idempotency
            # keys for the new phone's contact cycle.
            conn.execute(
                "UPDATE proactive_lifecycle_messages SET idempotency_key = idempotency_key || ':superseded:' || ? || ':' || id, "
                "status = CASE WHEN status IN ('pending', 'claimed') THEN 'cancelled' ELSE status END, updated_at = ? WHERE uid = ?",
                (now, now, uid),
            )
            conn.execute(
                "UPDATE proactive_state_outbox SET status = 'superseded', owner = NULL, lease_until = NULL, updated_at = ? "
                "WHERE uid = ? AND status IN ('pending', 'claimed')",
                (now, uid),
            )
            conn.execute("DELETE FROM proactive_contact_mappings WHERE uid = ?", (uid,))
            conn.execute(
                "UPDATE proactive_batch_candidates SET status = 'cancelled', error_summary = '手机号已变更，旧候选已失效', updated_at = ? "
                "WHERE uid_hash = ? AND status IN ('ready', 'pending_review', 'review_failed', 'review_retrying', 'request_submitted')",
                (now, identifier_hash(uid)),
            )
            conn.execute(
                "UPDATE proactive_customers SET phone_ciphertext = ?, phone_hash = ?, phone_mask = ? WHERE uid = ?",
                (encrypt(phone_text), identifier_hash(phone_text), "***" + phone_text[-4:], uid),
            )
            current = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or row
            self._transition(
                conn,
                current,
                wechat_status="未添加",
                lifecycle_status="待加人",
                stage="",
                reason="dimension_phone_changed_requeue",
                source="customer_dimension_import",
                extra={
                    "batch_id": None,
                    "connected_at": None,
                    "requested_at": None,
                    "conversation_id": None,
                    "account_id": "",
                    "client_id": None,
                    "channel": "",
                    "remote_target_hash": None,
                    "attempt_count": 0,
                    "last_attempt_at": None,
                    "next_attempt_at": None,
                    "claim_token": None,
                    "claim_client_id": None,
                    "claim_expires_at": None,
                    "error_type": "",
                    "error_summary": "",
                    "proactive_send_status": None,
                    "stage_entered_at": None,
                    "next_executable_at": None,
                    "message_sequence": 0,
                    "message_count": 0,
                    "last_message_at": None,
                    "next_message_at": None,
                    "stop_reason": "",
                    "dimension_sync_status": "pending",
                },
            )
            return self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))

    def _transition(self, conn: sqlite3.Connection, row: dict[str, Any], *, wechat_status: str | None = None, lifecycle_status: str | None = None, stage: str | None = None, reason: str = "", source: str = "system", extra: dict[str, Any] | None = None) -> dict[str, Any]:
        new_wechat = wechat_status or row["wechat_status"]
        new_lifecycle = lifecycle_status or row["lifecycle_status"]
        new_stage = stage if stage is not None else row.get("sop_stage")
        if new_wechat not in WECHAT_STATES or new_lifecycle not in LIFECYCLE_STATES or (new_stage and new_stage not in SOP_STAGES):
            raise ValueError("invalid lifecycle transition")
        raw_extra = dict(extra or {})
        metadata = raw_extra.pop("metadata", None)
        metadata_json = raw_extra.pop("metadata_json", None)
        unknown_extra = set(raw_extra) - TRANSITION_EXTRA_COLUMNS
        if unknown_extra:
            raise ValueError("unsupported lifecycle fields: " + ", ".join(sorted(unknown_extra)))
        if metadata_json is not None:
            if isinstance(metadata_json, str):
                try:
                    metadata = json.loads(metadata_json)
                except json.JSONDecodeError as exc:
                    raise ValueError("metadata_json must be valid JSON") from exc
            else:
                metadata = metadata_json
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be an object")
        now = self.clock(); version = int(row.get("state_version") or 0) + 1; event_id = uuid.uuid4().hex
        assignments = {
            "wechat_status": new_wechat, "lifecycle_status": new_lifecycle, "sop_stage": new_stage,
            "state_version": version, "last_event_id": event_id, "dimension_sync_status": "pending",
            "updated_at": now,
        }
        if new_stage != row.get("sop_stage"):
            assignments["stage_entered_at"] = now
        assignments.update(raw_extra)
        values = list(assignments.values()) + [row["uid"]]
        conn.execute("UPDATE proactive_customers SET " + ", ".join(f"{key} = ?" for key in assignments) + " WHERE uid = ?", values)
        conn.execute(
            "INSERT INTO proactive_lifecycle_events "
            "(event_id, uid, old_wechat_status, new_wechat_status, old_lifecycle_status, "
            "new_lifecycle_status, old_sop_stage, new_sop_stage, reason, source, state_version, metadata_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                row["uid"],
                row.get("wechat_status"),
                new_wechat,
                row.get("lifecycle_status"),
                new_lifecycle,
                row.get("sop_stage"),
                new_stage,
                str(reason)[:500],
                str(source)[:64],
                version,
                json.dumps(metadata, ensure_ascii=False),
                now,
            ),
        )
        payload = {
            "uid": row["uid"],
            "wechat_status": new_wechat,
            "lifecycle_status": new_lifecycle,
            "sop_stage": new_stage,
            "state_version": version,
            "event_id": event_id,
            **raw_extra,
        }
        conn.execute(
            "INSERT INTO proactive_state_outbox "
            "(event_id, uid, destination, payload_json, state_version, status, created_at, updated_at) "
            "VALUES (?, ?, 'dimension', ?, ?, 'pending', ?, ?)",
            (event_id, row["uid"], json.dumps(payload, ensure_ascii=False), version, now, now),
        )
        return payload

    def transition(self, uid: object, **kwargs: Any) -> dict[str, Any]:
        with self.connect() as conn:
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (str(uid),))
            if not row: raise ValueError("customer not found")
            return self._transition(conn, row, **kwargs)

    def claim_for_dispatch(self, limit: int, owner: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT uid FROM proactive_customers WHERE wechat_status = '未添加' AND lifecycle_status = '待加人' "
                "AND (claim_expires_at IS NULL OR claim_expires_at <= ?) ORDER BY created_at LIMIT ?",
                (self.clock(), max(1, int(limit))),
            ).fetchall()
        return self.claim_uids_for_dispatch([row[0] for row in rows], owner)

    def claim_uids_for_dispatch(self, uids: list[object], owner: str) -> list[dict[str, Any]]:
        """Atomically lease exactly the Base rows selected for one batch."""
        now = self.clock(); until = now + 15 * 60; claimed = []
        ordered = list(dict.fromkeys(str(uid).strip() for uid in uids if str(uid).strip()))
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for uid in ordered:
                row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))
                if not row or row.get("wechat_status") != "未添加" or row.get("lifecycle_status") != "待加人":
                    continue
                if int(row.get("claim_expires_at") or 0) > now:
                    continue
                token = uuid.uuid4().hex
                self._transition(
                    conn, row, wechat_status="搜索中", lifecycle_status="申请中", reason="dispatch_claimed", source="contact_dispatch",
                    extra={
                        "batch_id": str(owner), "attempt_count": int(row.get("attempt_count") or 0) + 1,
                        "last_attempt_at": now, "next_attempt_at": None, "claim_token": token,
                        "claim_client_id": str(owner), "claim_expires_at": until, "error_summary": "", "error_type": "",
                    },
                )
                claimed.append(self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)) or {})
        return claimed

    def dispatchable_count(self) -> int:
        with self.connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM proactive_customers WHERE wechat_status = '未添加' AND lifecycle_status = '待加人' AND (claim_expires_at IS NULL OR claim_expires_at <= ?)",
                (self.clock(),),
            ).fetchone()[0])

    def expire_dispatch_locks(self) -> int:
        """Turn an abandoned processing lease into a manual-review item.

        Expiry is deliberately not a retry.  It protects against a crash after
        a task was created but before its Base state could be written.
        """
        now = self.clock(); expired = 0
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM proactive_customers WHERE wechat_status = '搜索中' "
                "AND claim_expires_at IS NOT NULL AND claim_expires_at <= ?",
                (now,),
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                self._transition(
                    conn, row, wechat_status="待人工确认", lifecycle_status="待加人", reason="dispatch_lock_expired", source="lock_recovery",
                    extra={"batch_id": None, "claim_token": None, "claim_client_id": None, "claim_expires_at": None, "error_type": "timeout", "error_summary": "处理超时，请人工重试"},
                )
                expired += 1
        return expired

    def record_contact_mapping(
        self,
        uid: object,
        remote_contact_id: object = "",
        *,
        remote_contact_id_hash: object = "",
        contact_type: str = "wechat",
        account_id: str = "",
        client_id: int = 0,
        mapping_status: str = "submitted",
        conversation_id: str = "",
    ) -> dict[str, Any]:
        """Persist an explicit UID-to-contact link without name-based matching."""
        uid = str(uid or "").strip()
        remote_contact_id = str(remote_contact_id or "").strip()
        supplied_hash = str(remote_contact_id_hash or "").strip().lower()
        if supplied_hash and (
            len(supplied_hash) != 64
            or any(character not in "0123456789abcdef" for character in supplied_hash)
        ):
            raise ValueError("remote_contact_id_hash is invalid")
        calculated_hash = identifier_hash(remote_contact_id) if remote_contact_id else ""
        if supplied_hash and calculated_hash and supplied_hash != calculated_hash:
            raise ValueError("remote contact id does not match its hash")
        remote_hash = supplied_hash or calculated_hash
        if not uid or not remote_hash:
            raise ValueError("uid and remote contact identity are required")
        if mapping_status not in {"pending", "submitted", "confirmed"}:
            raise ValueError("invalid mapping status")
        now = self.clock()
        with self.connect() as conn:
            if not self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,)):
                raise ValueError("customer not found")
            existing = self._row(
                conn,
                "SELECT * FROM proactive_contact_mappings WHERE uid = ? AND client_id = ? AND account_id = ?",
                (uid, int(client_id), str(account_id)),
            )
            if existing and str(existing.get("remote_contact_id_hash") or "") not in {"", remote_hash}:
                raise ValueError("remote contact changed; manual confirmation is required")
            remote_ciphertext = (
                encrypt(remote_contact_id)
                if remote_contact_id
                else str((existing or {}).get("remote_contact_id_ciphertext") or "")
            )
            values = (
                remote_ciphertext, remote_hash, str(contact_type or "wechat"), str(mapping_status),
                str(conversation_id or "") or None, now if mapping_status == "submitted" else existing.get("requested_at") if existing else None,
                now if mapping_status == "confirmed" else existing.get("confirmed_at") if existing else None,
                now, now,
            )
            if existing:
                conn.execute(
                    "UPDATE proactive_contact_mappings SET remote_contact_id_ciphertext = ?, remote_contact_id_hash = ?, "
                    "contact_type = ?, mapping_status = ?, conversation_id = COALESCE(?, conversation_id), "
                    "requested_at = COALESCE(?, requested_at), confirmed_at = COALESCE(?, confirmed_at), "
                    "last_seen_at = ?, updated_at = ? WHERE id = ?",
                    values + (int(existing["id"]),),
                )
            else:
                conn.execute(
                    "INSERT INTO proactive_contact_mappings (uid, remote_contact_id_ciphertext, remote_contact_id_hash, "
                    "contact_type, account_id, client_id, mapping_status, conversation_id, requested_at, confirmed_at, "
                    "last_seen_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (uid, values[0], values[1], values[2], str(account_id), int(client_id), values[3], values[4], values[5], values[6], values[7], now, values[8]),
                )
            return self._row(
                conn,
                "SELECT * FROM proactive_contact_mappings WHERE uid = ? AND client_id = ? AND account_id = ?",
                (uid, int(client_id), str(account_id)),
            ) or {}

    def confirm_contact_mapping(
        self, remote_contact_id: object, conversation_id: object = "", *, account_id: str = "", client_id: int = 0
    ) -> dict[str, Any] | None:
        """Confirm one submitted mapping by its exact remote technical ID.

        Friend acceptance and a private conversation are separate signals in
        Weiling.  A confirmed mapping may therefore have no conversation yet;
        only a later non-empty ID binds that conversation.  Display names are
        never part of this lookup.
        """
        remote_hash = identifier_hash(remote_contact_id)
        conversation_id = str(conversation_id or "").strip()
        account_id = str(account_id or "").strip()
        if not remote_hash:
            return None
        now = self.clock()
        remote_ciphertext = encrypt(remote_contact_id)
        with self.connect() as conn:
            candidates = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM proactive_contact_mappings WHERE remote_contact_id_hash = ? AND client_id = ? "
                    "AND mapping_status IN ('submitted', 'confirmed')",
                    (remote_hash, int(client_id)),
                ).fetchall()
            ]
            if account_id:
                exact = [row for row in candidates if str(row.get("account_id") or "") == account_id]
                unscoped = [row for row in candidates if not str(row.get("account_id") or "")]
                mapping = exact[0] if len(exact) == 1 else unscoped[0] if not exact and len(unscoped) == 1 else None
            else:
                mapping = candidates[0] if len(candidates) == 1 else None
            if not mapping:
                return None
            conn.execute(
                "UPDATE proactive_contact_mappings SET remote_contact_id_ciphertext = ?, "
                "account_id = CASE WHEN account_id = '' THEN ? ELSE account_id END, "
                "mapping_status = 'confirmed', conversation_id = COALESCE(NULLIF(?, ''), conversation_id), "
                "confirmed_at = COALESCE(confirmed_at, ?), last_seen_at = ?, updated_at = ? WHERE id = ?",
                (remote_ciphertext, account_id, conversation_id, now, now, now, int(mapping["id"])),
            )
            return self._row(conn, "SELECT * FROM proactive_contact_mappings WHERE id = ?", (int(mapping["id"]),))

    def bound_conversation_id(self, uid: object) -> str:
        """Return the local private-conversation binding eligible for touch."""
        with self.connect() as conn:
            row = self._row(
                conn,
                "SELECT conversation_id FROM proactive_customers WHERE uid = ? "
                "AND wechat_status = '已添加' AND COALESCE(conversation_id, '') <> ''",
                (str(uid or "").strip(),),
            )
        return str((row or {}).get("conversation_id") or "").strip()

    def mark_connected(self, uid: object, conversation_id: str = "", channel: str = "") -> dict[str, Any]:
        """Persist friend acceptance, and bind a conversation only when known."""
        conversation_id = str(conversation_id or "").strip()
        with self.connect() as conn:
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (str(uid),))
            if not row:
                raise ValueError("customer not found")
            existing_conversation_id = str(row.get("conversation_id") or "").strip()
            newly_connected = row.get("wechat_status") != "已添加"
            newly_bound = bool(conversation_id and not existing_conversation_id)
            if not newly_connected and not newly_bound:
                return row

            now = self.clock()
            connected_at = int(row.get("connected_at") or now)
            if newly_connected:
                wechat_status = "已添加"
                lifecycle_status = "已建联"
                stage = sop_stage(connected_at, now) or "T"
            else:
                # Later conversation discovery must not restart the SOP or
                # undo a stopped/completed lifecycle state.
                wechat_status = str(row.get("wechat_status") or "已添加")
                lifecycle_status = str(row.get("lifecycle_status") or "已建联")
                stage = row.get("sop_stage") or sop_stage(connected_at, now) or "T"

            extra: dict[str, Any] = {"connected_at": connected_at}
            if newly_bound:
                extra.update({
                    "conversation_id": conversation_id,
                    "channel": str(channel or row.get("channel") or ""),
                    "next_message_at": now,
                })
            elif newly_connected:
                # Friend acceptance alone is visible to Base, but is never
                # sufficient to enqueue or send a lifecycle message.
                extra["next_message_at"] = None

            self._transition(
                conn,
                row,
                wechat_status=wechat_status,
                lifecycle_status=lifecycle_status,
                stage=stage,
                reason="conversation_bound" if newly_bound else "contact_confirmed",
                source="reconcile",
                extra=extra,
            )
            return self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (str(uid),)) or {}

    def stop_for_reply(self, conversation_id: str) -> bool:
        with self.connect() as conn:
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE conversation_id = ? AND lifecycle_status IN ('已建联', '自动跟进')", (str(conversation_id),))
            if not row: return False
            self._transition(conn, row, lifecycle_status="AI接管", reason="customer_replied", source="incoming_message", extra={"stop_reason": "客户已回复", "next_message_at": None})
            conn.execute("UPDATE proactive_lifecycle_messages SET status = 'cancelled', updated_at = ? WHERE uid = ? AND status IN ('pending', 'claimed')", (self.clock(), row["uid"]))
            return True

    def queue_message(self, uid: object, rule_id: str, rule_version: int, sequence: int, content: str, due_at: int) -> dict[str, Any]:
        uid = str(uid); content = str(content or "").strip()
        if not content: raise ValueError("lifecycle message content is required")
        with self.connect() as conn:
            customer = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (uid,))
            if not customer: raise ValueError("customer not found")
            key = f"{uid}:{rule_id}:{int(rule_version)}:{int(sequence)}"
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            now = self.clock()
            conn.execute("INSERT OR IGNORE INTO proactive_lifecycle_messages (idempotency_key, uid, rule_id, rule_version, message_sequence, content, content_hash, due_at, state_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (key, uid, str(rule_id), int(rule_version), int(sequence), content, digest, int(due_at), int(customer["state_version"]), now, now))
            return self._row(conn, "SELECT * FROM proactive_lifecycle_messages WHERE idempotency_key = ?", (key,)) or {}

    def has_first_connect_message(self, uid: object, rule_ids: Iterable[str]) -> bool:
        """Return whether a reserved T-stage message already exists.

        Fallback selection may change after a Doris refresh; one UID must still
        have at most one first-connect delivery across those branch IDs.
        """
        ids = [str(item) for item in rule_ids if str(item)]
        if not ids:
            return False
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT 1 FROM proactive_lifecycle_messages WHERE uid = ? AND rule_id IN ({placeholders}) "
                "AND idempotency_key NOT LIKE '%:superseded:%' LIMIT 1",
                (str(uid), *ids),
            ).fetchone()
        return bool(row)

    def first_greeting_sent(self, uid: object, rule_ids: Iterable[str]) -> bool:
        """Require a successful first greeting from the current contact cycle."""
        ids = list(dict.fromkeys(str(item) for item in rule_ids if str(item)))
        if not ids:
            return False
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT 1 FROM proactive_lifecycle_messages WHERE uid = ? AND rule_id IN ({placeholders}) "
                "AND status = 'sent' AND sent_at IS NOT NULL "
                "AND idempotency_key NOT LIKE '%:superseded:%' LIMIT 1",
                (str(uid), *ids),
            ).fetchone()
        return bool(row)

    def _due_message_filter(
        self,
        now: int,
        *,
        rule_ids: Iterable[str] | None = None,
        exclude_rule_ids: Iterable[str] | None = None,
        uids: Iterable[str] | None = None,
        include_expired: bool = False,
    ) -> tuple[str, list[Any]]:
        clauses = [
            "(m.status = 'pending' OR (m.status = 'claimed' AND m.lease_until IS NOT NULL AND m.lease_until <= ?))"
            if include_expired else "m.status = 'pending'",
            "m.due_at <= ?",
            "(m.next_attempt_at IS NULL OR m.next_attempt_at <= ?)",
            "m.idempotency_key NOT LIKE '%:superseded:%'",
            "c.lifecycle_status IN ('已建联', '自动跟进')",
            "COALESCE(c.conversation_id, '') <> ''",
        ]
        args: list[Any] = [now] if include_expired else []
        args.extend([now, now])
        for column, values, exclude in (
            ("m.rule_id", rule_ids, False),
            ("m.rule_id", exclude_rule_ids, True),
            ("m.uid", uids, False),
        ):
            if values is None:
                continue
            items = [values] if isinstance(values, str) else values
            normalized = list(dict.fromkeys(str(item).strip() for item in items if item is not None and str(item).strip()))
            if not normalized:
                if not exclude:
                    clauses.append("0")
                continue
            placeholders = ",".join("?" for _ in normalized)
            clauses.append(f"{column} {'NOT IN' if exclude else 'IN'} ({placeholders})")
            args.extend(normalized)
        return " AND ".join(clauses), args

    def preview_due_messages(
        self,
        rule_ids: Iterable[str] | None = None,
        exclude_rule_ids: Iterable[str] | None = None,
        uids: Iterable[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Read eligible work, including expired leases, without claiming it."""
        predicate, args = self._due_message_filter(
            self.clock(), rule_ids=rule_ids, exclude_rule_ids=exclude_rule_ids,
            uids=uids, include_expired=True,
        )
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT m.*, c.conversation_id, c.lifecycle_status, c.state_version AS customer_state_version "
                "FROM proactive_lifecycle_messages m JOIN proactive_customers c ON c.uid = m.uid "
                f"WHERE {predicate} ORDER BY m.due_at, m.id LIMIT ?",
                (*args, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_due_messages(
        self,
        owner: str,
        limit: int = 20,
        *,
        rule_ids: Iterable[str] | None = None,
        exclude_rule_ids: Iterable[str] | None = None,
        uids: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Lease one filtered message batch for an independent workflow stage."""
        now = self.clock(); result = []
        lease_until = now + 300
        predicate, args = self._due_message_filter(
            now, rule_ids=rule_ids, exclude_rule_ids=exclude_rule_ids, uids=uids,
        )
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE proactive_lifecycle_messages SET status = 'pending', owner = NULL, lease_until = NULL "
                "WHERE status = 'claimed' AND lease_until IS NOT NULL AND lease_until <= ?",
                (now,),
            )
            rows = conn.execute(
                "SELECT m.*, c.conversation_id, c.lifecycle_status, c.state_version AS customer_state_version "
                "FROM proactive_lifecycle_messages m JOIN proactive_customers c ON c.uid = m.uid "
                f"WHERE {predicate} ORDER BY m.due_at, m.id LIMIT ?",
                (*args, max(1, int(limit))),
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                if conn.execute(
                    "UPDATE proactive_lifecycle_messages SET status = 'claimed', owner = ?, lease_until = ?, "
                    "attempt_count = attempt_count + 1, updated_at = ? WHERE id = ? AND status = 'pending'",
                    (str(owner), lease_until, now, row["id"]),
                ).rowcount:
                    row["status"] = "claimed"
                    row["owner"] = owner
                    row["lease_until"] = lease_until
                    row["attempt_count"] = int(row.get("attempt_count") or 0) + 1
                    row["updated_at"] = now
                    result.append(row)
        return result

    def release_message(self, message_id: int, *, owner: str) -> None:
        """Return unstarted work without consuming an execution attempt."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE proactive_lifecycle_messages SET status = 'pending', owner = NULL, lease_until = NULL, "
                "attempt_count = MAX(0, attempt_count - 1), updated_at = ? "
                "WHERE id = ? AND status = 'claimed' AND owner = ?",
                (self.clock(), int(message_id), str(owner)),
            )

    def hold_message(self, message_id: int, error: str, *, owner: str) -> None:
        """Keep unknown deliveries or ownership conflicts out of automatic retry."""
        with self.connect() as conn:
            conn.execute("UPDATE proactive_lifecycle_messages SET status='needs_review',owner=NULL,lease_until=NULL,error_summary=?,updated_at=? WHERE id=? AND status='claimed' AND owner=?",
                         (str(error)[:500], self.clock(), int(message_id), owner))

    def finish_message(self, message_id: int, *, success: bool, error: str = "", owner: str | None = None, retryable: bool = True) -> None:
        """Confirm a claim, allowing at most three retries after initial failure."""
        now = self.clock()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            message = self._row(conn, "SELECT * FROM proactive_lifecycle_messages WHERE id = ?", (int(message_id),))
            if not message or message["status"] != "claimed": return
            if owner is not None and str(message.get("owner") or "") != str(owner):
                return
            if not success:
                attempts = int(message.get("attempt_count") or 0)
                delay = min(3600, max(30, 30 * (2 ** min(attempts, 6))))
                can_retry = bool(retryable) and attempts < 4
                conn.execute(
                    "UPDATE proactive_lifecycle_messages SET status = ?, owner = NULL, lease_until = NULL, "
                    "error_summary = ?, next_attempt_at = ?, updated_at = ? WHERE id = ? AND status = 'claimed'",
                    ("pending" if can_retry else "needs_review", str(error)[:500], now + delay if can_retry else None, now, int(message_id)),
                )
                return
            row = self._row(conn, "SELECT * FROM proactive_customers WHERE uid = ?", (message["uid"],))
            if not row or row["lifecycle_status"] not in {"已建联", "自动跟进"}:
                conn.execute("UPDATE proactive_lifecycle_messages SET status = 'cancelled', owner = NULL, lease_until = NULL, updated_at = ? WHERE id = ?", (now, int(message_id)))
                return
            conn.execute("UPDATE proactive_lifecycle_messages SET status = 'sent', owner = NULL, lease_until = NULL, sent_at = ?, updated_at = ? WHERE id = ? AND status = 'claimed'", (now, now, int(message_id)))
            self._transition(conn, row, lifecycle_status="自动跟进", reason="lifecycle_message_sent", source="lifecycle_dispatch", extra={"message_sequence": int(message["message_sequence"]), "message_count": int(row.get("message_count") or 0) + 1, "last_message_at": now, "next_message_at": None})

    def claim_writebacks(self, destination: str, owner: str, limit: int = 50, *, lease_seconds: int = 300) -> list[dict[str, Any]]:
        """Lease state projections; recover abandoned claims after a crash."""
        now = self.clock(); claimed: list[dict[str, Any]] = []
        lease_until = now + max(30, int(lease_seconds))
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # A process can disappear after claiming a row.  Requeue only
            # expired claims; an active owner's lease remains untouched.
            conn.execute(
                "UPDATE proactive_state_outbox SET status = 'pending', owner = NULL, lease_until = NULL, "
                "next_attempt_at = COALESCE(next_attempt_at, ?), updated_at = ? "
                "WHERE destination = ? AND status = 'claimed' AND lease_until IS NOT NULL AND lease_until <= ?",
                (now, now, str(destination), now),
            )
            rows = conn.execute(
                "SELECT o.*, c.* FROM proactive_state_outbox o JOIN proactive_customers c ON c.uid = o.uid "
                "WHERE o.destination = ? AND o.status = 'pending' "
                "AND (o.next_attempt_at IS NULL OR o.next_attempt_at <= ?) "
                "ORDER BY o.id LIMIT ?",
                (str(destination), now, max(1, min(200, int(limit)))),
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                if conn.execute(
                    "UPDATE proactive_state_outbox SET status = 'claimed', owner = ?, lease_until = ?, "
                    "attempt_count = attempt_count + 1, updated_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (str(owner), lease_until, now, row["id"]),
                ).rowcount:
                    row["owner"] = owner
                    row["lease_until"] = lease_until
                    claimed.append(row)
        return claimed

    def finish_writeback(self, outbox_id: int, *, success: bool, error: str = "", owner: str | None = None) -> None:
        now = self.clock()
        with self.connect() as conn:
            row = self._row(conn, "SELECT * FROM proactive_state_outbox WHERE id = ?", (int(outbox_id),))
            if not row:
                return
            if owner is not None and str(row.get("owner") or "") != str(owner):
                return
            if success:
                conn.execute(
                    "UPDATE proactive_state_outbox SET status = 'done', owner = NULL, lease_until = NULL, "
                    "last_error = '', updated_at = ? WHERE id = ? AND status = 'claimed'",
                    (now, int(outbox_id)),
                )
                if row["destination"] == "dimension":
                    # A newer state/snapshot event may already be pending;
                    # never let an older completion mark the customer synced.
                    newer = conn.execute(
                        "SELECT 1 FROM proactive_state_outbox WHERE uid = ? AND destination = ? "
                        "AND status IN ('pending', 'claimed') AND state_version > ? LIMIT 1",
                        (row["uid"], row["destination"], int(row.get("state_version") or 0)),
                    ).fetchone()
                    if not newer:
                        conn.execute(
                            "UPDATE proactive_customers SET dimension_sync_status = 'synced', updated_at = ? WHERE uid = ?",
                            (now, row["uid"]),
                        )
            else:
                # Leave it retryable.  A failed state projection must never
                # cause a repeat add/request/send.  Exponential backoff is
                # bounded so the next scheduler slot can recover it.
                attempts = int(row.get("attempt_count") or 0)
                delay = min(3600, max(30, 30 * (2 ** min(attempts, 6))))
                conn.execute(
                    "UPDATE proactive_state_outbox SET status = 'pending', owner = NULL, lease_until = NULL, "
                    "last_error = ?, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                    (str(error)[:500], now + delay, now, int(outbox_id)),
                )
                if row["destination"] == "dimension":
                    conn.execute("UPDATE proactive_customers SET dimension_sync_status = 'error', updated_at = ? WHERE uid = ?", (now, row["uid"]))

    def find_by_remote_target_hash(self, target_hash: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._row(conn, "SELECT * FROM proactive_customers WHERE remote_target_hash = ?", (str(target_hash or ""),))

    def collection_count_today(self, dimension_target_id: object) -> int:
        today = datetime.fromtimestamp(self.clock(), CHINA_TZ).date()
        start = int(datetime.combine(today, datetime.min.time(), CHINA_TZ).timestamp())
        end = start + 24 * 60 * 60
        with self.connect() as conn:
            reset_row = conn.execute(
                "SELECT reset_at FROM proactive_dimension_quota_resets WHERE dimension_target_id = ?",
                (str(dimension_target_id or ""),),
            ).fetchone()
            reset_at = int(reset_row[0]) if reset_row and reset_row[0] else None
            # ``created_at`` predates the target-bound customer dimension in
            # existing client databases. Fill the new accounting timestamp
            # from the latest Doris hit once, so a target switch can safely
            # retry today's collection without resetting action history.
            if reset_at is None:
                conn.execute(
                    """
                    UPDATE proactive_customers
                    SET dimension_collected_at = COALESCE(last_hit_at, first_pool_at, created_at)
                    WHERE dimension_target_id = ? AND dimension_collected_at IS NULL
                    """,
                    (str(dimension_target_id or ""),),
                )
            lower_bound = max(start, reset_at or start)
            return int(conn.execute(
                """
                SELECT COUNT(*) FROM proactive_customers
                WHERE dimension_target_id = ?
                  AND dimension_collected_at >= ?
                  AND dimension_collected_at < ?
                """,
                (str(dimension_target_id or ""), lower_bound, end),
            ).fetchone()[0])

    def reset_collection_quota(self, dimension_target_id: object, reset_at: int | None = None, reason: str = "") -> dict[str, Any]:
        """Start a new intake accounting window for one dimension target.

        The reset is metadata only: historical customers, contact mappings,
        batches and proactive actions remain intact and are never deleted.
        """
        target = str(dimension_target_id or "").strip()
        if not target:
            raise ValueError("dimension_target_id is required")
        timestamp = int(reset_at or self.clock())
        with self.connect() as conn:
            previous = self._row(
                conn,
                "SELECT reset_at, reason FROM proactive_dimension_quota_resets WHERE dimension_target_id = ?",
                (target,),
            )
            conn.execute(
                """
                INSERT INTO proactive_dimension_quota_resets
                    (dimension_target_id, reset_at, reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(dimension_target_id) DO UPDATE SET
                    reset_at = excluded.reset_at,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (target, timestamp, str(reason or "")[:500], self.clock(), self.clock()),
            )
        return {"dimension_target_id": target, "reset_at": timestamp, "previous": previous}

    def known_uid_hashes(self, dimension_target_id: object) -> set[str]:
        with self.connect() as conn:
            return {
                str(row[0])
                for row in conn.execute(
                    "SELECT uid_hash FROM proactive_customers WHERE dimension_target_id = ?",
                    (str(dimension_target_id or ""),),
                )
                if row[0]
            }

    def has_customers_for_other_dimension_target(self, dimension_target_id: object) -> bool:
        with self.connect() as conn:
            return bool(conn.execute(
                "SELECT 1 FROM proactive_customers WHERE COALESCE(dimension_target_id, '') <> ? LIMIT 1",
                (str(dimension_target_id or ""),),
            ).fetchone())

    def events(self, uid: object, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM proactive_lifecycle_events WHERE uid = ? ORDER BY created_at DESC LIMIT ?", (str(uid), max(1, min(500, int(limit))))) ]

    def status(self) -> dict[str, Any]:
        with self.connect() as conn:
            by_life = {row[0]: row[1] for row in conn.execute("SELECT lifecycle_status, COUNT(*) FROM proactive_customers GROUP BY lifecycle_status")}
            outbox = conn.execute("SELECT destination, COUNT(*) FROM proactive_state_outbox WHERE status = 'pending' GROUP BY destination").fetchall()
            return {"lifecycle_counts": by_life, "pending_writebacks": {row[0]: row[1] for row in outbox}, "due_messages": int(conn.execute("SELECT COUNT(*) FROM proactive_lifecycle_messages WHERE status = 'pending' AND due_at <= ?", (self.clock(),)).fetchone()[0])}
