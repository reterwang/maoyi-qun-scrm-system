"""Feishu card callback ingress and binding-scoped action outbox."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field


NOTIFICATION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def now_ts() -> int:
    return int(time.time())


class NotificationRegistration(BaseModel):
    notification_id: str = Field(min_length=32, max_length=32)
    binding_id: str = Field(min_length=1, max_length=128)
    action_type: str = Field(default="accept_handoff_draft", pattern="^(accept_handoff_draft|accept_private_notification_draft)$")
    allowed_open_ids: list[str] = Field(default_factory=list, max_length=100)


class ActionClaim(BaseModel):
    binding_id: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=10, ge=1, le=50)


class ActionCompletion(BaseModel):
    binding_id: str = Field(min_length=1, max_length=128)
    status: str = Field(pattern="^(sent|rejected|failed|stale)$")
    error: str = Field(default="", max_length=500)


def initialize_handoff_card_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS handoff_card_notifications (
            notification_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            binding_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'registered',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS handoff_card_actions (
            action_id TEXT PRIMARY KEY,
            notification_id TEXT NOT NULL UNIQUE,
            binding_id TEXT NOT NULL,
            action_type TEXT NOT NULL DEFAULT 'accept_handoff_draft',
            operator_open_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            lease_token TEXT,
            lease_until INTEGER,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            FOREIGN KEY (notification_id) REFERENCES handoff_card_notifications(notification_id)
        );
        CREATE INDEX IF NOT EXISTS idx_handoff_card_actions_claim
            ON handoff_card_actions(binding_id, status, lease_until, created_at);
        """
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(handoff_card_actions)")}
    if "action_type" not in columns:
        connection.execute(
            "ALTER TABLE handoff_card_actions ADD COLUMN action_type TEXT NOT NULL DEFAULT 'accept_handoff_draft'"
        )
    if "reply_content" not in columns:
        connection.execute("ALTER TABLE handoff_card_actions ADD COLUMN reply_content TEXT NOT NULL DEFAULT ''")
    notification_columns = {row[1] for row in connection.execute("PRAGMA table_info(handoff_card_notifications)")}
    if "action_type" not in notification_columns:
        connection.execute("ALTER TABLE handoff_card_notifications ADD COLUMN action_type TEXT NOT NULL DEFAULT 'accept_handoff_draft'")
    if "allowed_open_ids_json" not in notification_columns:
        connection.execute("ALTER TABLE handoff_card_notifications ADD COLUMN allowed_open_ids_json TEXT NOT NULL DEFAULT '[]'")


def _callback_fields(payload: dict[str, Any]) -> tuple[str, str, str, str, str]:
    header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    action = event.get("action") if isinstance(event.get("action"), dict) else {}
    value = action.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = {}
    value = value if isinstance(value, dict) else {}
    operator = event.get("operator") if isinstance(event.get("operator"), dict) else {}
    operator_id = operator.get("operator_id") if isinstance(operator.get("operator_id"), dict) else {}
    return (
        str(header.get("event_id") or payload.get("event_id") or event.get("token") or "").strip(),
        str(header.get("token") or payload.get("token") or "").strip(),
        str(value.get("action") or "").strip(),
        str(value.get("notification_id") or "").strip(),
        str(operator_id.get("open_id") or operator.get("open_id") or payload.get("open_id") or "").strip(),
    )


def register_handoff_card_routes(
    app: FastAPI,
    store: Any,
    current_identity: Callable[..., Any],
    verification_token: str,
) -> None:
    token = str(verification_token or "").strip()
    with store.connection() as connection:
        initialize_handoff_card_schema(connection)
        connection.commit()

    @app.post("/api/handoff-notifications")
    def register_notification(
        body: NotificationRegistration,
        identity: tuple[dict[str, Any], sqlite3.Row] = Depends(current_identity),
    ):
        claims, user = identity
        binding_id = str(claims.get("binding_id") or "")
        if body.binding_id != binding_id or not NOTIFICATION_ID_RE.fullmatch(body.notification_id):
            raise HTTPException(status_code=403, detail="binding mismatch")
        if body.action_type == "accept_private_notification_draft" and (
            not body.allowed_open_ids or any(not re.fullmatch(r"ou_[A-Za-z0-9_-]+", item) for item in body.allowed_open_ids)
        ):
            raise HTTPException(status_code=400, detail="private actions require valid allowed recipients")
        current = now_ts()
        with store.connection() as connection:
            connection.execute(
                """INSERT INTO handoff_card_notifications
                   (notification_id,user_id,binding_id,status,created_at,updated_at,action_type,allowed_open_ids_json)
                   VALUES(?,?,?,'registered',?,?,?,?)
                   ON CONFLICT(notification_id) DO UPDATE SET updated_at=excluded.updated_at
                   WHERE user_id=excluded.user_id AND binding_id=excluded.binding_id""",
                (body.notification_id, user["id"], binding_id, current, current, body.action_type,
                 json.dumps(sorted(set(body.allowed_open_ids)))),
            )
            row = connection.execute(
                "SELECT user_id,binding_id,action_type,allowed_open_ids_json FROM handoff_card_notifications WHERE notification_id=?",
                (body.notification_id,),
            ).fetchone()
            connection.commit()
        if not row or int(row["user_id"]) != int(user["id"]) or row["binding_id"] != binding_id:
            raise HTTPException(status_code=409, detail="notification id already belongs to another binding")
        if row["action_type"] != body.action_type or set(json.loads(row["allowed_open_ids_json"])) != set(body.allowed_open_ids):
            raise HTTPException(status_code=409, detail="notification action registration is immutable")
        return {"ok": True, "notification_id": body.notification_id, "action_type": row["action_type"]}

    @app.post("/api/feishu/handoff-card-action")
    async def feishu_card_action(request: Request):
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="invalid callback")
        if payload.get("type") == "url_verification":
            if not token or str(payload.get("token") or "") != token:
                raise HTTPException(status_code=403, detail="invalid verification token")
            return {"challenge": str(payload.get("challenge") or "")}
        if payload.get("encrypt"):
            raise HTTPException(status_code=400, detail="encrypted callbacks are not enabled")
        event_id, callback_token, action, notification_id, operator_open_id = _callback_fields(payload)
        if not token or not secrets.compare_digest(callback_token, token):
            raise HTTPException(status_code=403, detail="invalid verification token")
        event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
        card_action = event.get("action") if isinstance(event.get("action"), dict) else {}
        name = str(card_action.get("name") or "")
        reply_content = ""
        if name.startswith("private_accept_"):
            action = "accept_private_notification_draft"
            notification_id = name.removeprefix("private_accept_")
            form = card_action.get("form_value")
            content = form.get("reply_content") if isinstance(form, dict) else None
            if not isinstance(content, str) or not content.strip() or len(content) > 1000:
                raise HTTPException(status_code=400, detail="reply_content must contain 1 to 1000 characters")
            reply_content = content.strip()
        elif action == "accept_private_notification_draft":
            raise HTTPException(status_code=400, detail="private action requires form submission")
        if action not in {"accept_handoff_draft", "reject_handoff_draft", "accept_private_notification_draft"} or not NOTIFICATION_ID_RE.fullmatch(notification_id):
            raise HTTPException(status_code=400, detail="unsupported card action")
        current = now_ts()
        action_id = event_id[:200] or secrets.token_hex(16)
        with store.connection() as connection:
            notification = connection.execute(
                "SELECT * FROM handoff_card_notifications WHERE notification_id=?",
                (notification_id,),
            ).fetchone()
            if not notification:
                return {"toast": {"type": "error", "content": "这条通知已失效，请在工作台处理"}}
            private_action = action == "accept_private_notification_draft"
            if private_action != (notification["action_type"] == "accept_private_notification_draft"):
                raise HTTPException(status_code=403, detail="notification action type mismatch")
            if private_action and operator_open_id not in json.loads(notification["allowed_open_ids_json"]):
                raise HTTPException(status_code=403, detail="operator is not an allowed recipient")
            connection.execute(
                """INSERT OR IGNORE INTO handoff_card_actions
                   (action_id,notification_id,binding_id,action_type,operator_open_id,status,created_at,updated_at,reply_content)
                   VALUES(?,?,?,?,?,'pending',?,?,?)""",
                (action_id, notification_id, notification["binding_id"], action, operator_open_id[:128], current, current, reply_content),
            )
            connection.execute(
                "UPDATE handoff_card_notifications SET status='clicked',updated_at=? WHERE notification_id=?",
                (current, notification_id),
            )
            existing = connection.execute(
                "SELECT status,action_type FROM handoff_card_actions WHERE notification_id=?",
                (notification_id,),
            ).fetchone()
            connection.commit()
        if existing and existing["status"] == "sent":
            label = "已经发送，无需重复操作"
        elif existing and existing["status"] == "rejected":
            label = "已经标记为不采纳"
        else:
            queued_action = str(existing["action_type"] if existing else action)
            label = "已提交，正在回复商户" if queued_action in {"accept_handoff_draft", "accept_private_notification_draft"} else "已提交不采纳"
        return {"toast": {"type": "success", "content": label}}

    @app.post("/api/handoff-actions/claim")
    def claim_actions(
        body: ActionClaim,
        identity: tuple[dict[str, Any], sqlite3.Row] = Depends(current_identity),
    ):
        claims, _user = identity
        binding_id = str(claims.get("binding_id") or "")
        if body.binding_id != binding_id:
            raise HTTPException(status_code=403, detail="binding mismatch")
        current = now_ts()
        lease_token = secrets.token_urlsafe(24)
        with store.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT action_id FROM handoff_card_actions
                   WHERE binding_id=? AND (status='pending' OR (status='processing' AND lease_until<?))
                   ORDER BY created_at LIMIT ?""",
                (binding_id, current, body.limit),
            ).fetchall()
            ids = [row["action_id"] for row in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                connection.execute(
                    f"""UPDATE handoff_card_actions SET status='processing',lease_token=?,lease_until=?,
                        attempt_count=attempt_count+1,updated_at=? WHERE action_id IN ({placeholders})""",
                    (lease_token, current + 60, current, *ids),
                )
                claimed = connection.execute(
                    f"SELECT action_id,notification_id,action_type,operator_open_id,reply_content,attempt_count FROM handoff_card_actions WHERE action_id IN ({placeholders})",
                    ids,
                ).fetchall()
            else:
                claimed = []
            connection.commit()
        return {"ok": True, "items": [{**dict(row), "lease_token": lease_token} for row in claimed]}

    @app.post("/api/handoff-actions/{action_id}/complete")
    def complete_action(
        action_id: str,
        body: ActionCompletion,
        identity: tuple[dict[str, Any], sqlite3.Row] = Depends(current_identity),
    ):
        claims, _user = identity
        binding_id = str(claims.get("binding_id") or "")
        if body.binding_id != binding_id:
            raise HTTPException(status_code=403, detail="binding mismatch")
        with store.connection() as connection:
            cursor = connection.execute(
                """UPDATE handoff_card_actions SET status=?,error=?,lease_token=NULL,lease_until=NULL,updated_at=?
                   WHERE action_id=? AND binding_id=? AND (status='processing' OR status=?)""",
                (body.status, body.error, now_ts(), action_id[:200], binding_id, body.status),
            )
            if not cursor.rowcount:
                raise HTTPException(status_code=404, detail="action not found")
            connection.execute(
                """UPDATE handoff_card_notifications SET status=?,updated_at=?
                   WHERE notification_id=(SELECT notification_id FROM handoff_card_actions WHERE action_id=?)""",
                (body.status, now_ts(), action_id[:200]),
            )
            connection.commit()
        return {"ok": True, "status": body.status}
