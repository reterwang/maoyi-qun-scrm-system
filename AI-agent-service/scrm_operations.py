"""Transport-free primitives for the independently runnable SCRM stages.

The desktop application owns the transport adapters.  This module only keeps
configuration, scheduling, leases and durable workflow membership in SQLite so
that a restart cannot manufacture a second send for the same customer.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

CHINA_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

# These are deliberately plain JSON-compatible values: the manager persists
# them beside the existing contact settings and the UI can edit each one.
OPERATIONS_DEFAULTS: dict[str, Any] = {
    "high_intent_auto_chain_enabled": True,
    "high_intent_first_greeting_enabled": True,
    "high_intent_followup_enabled": True,
    "high_intent_pick_group_dispatch_enabled": False,
    "high_intent_pick_requires_first_greeting": True,
    "high_intent_greeting_batch_size": 20,
    "high_intent_followup_batch_size": 20,
    "high_intent_pick_batch_size": 20,
    "high_intent_first_greeting_poll_seconds": 60,
    "high_intent_followup_interval_minutes": 1440,
    "high_intent_pick_records_poll_seconds": 60,
    "high_intent_message_interval_min_seconds": 8,
    "high_intent_message_interval_max_seconds": 15,
    "high_intent_message_daily_unlimited": True,
    "high_intent_message_daily_limit": 50,
    "high_intent_pick_daily_unlimited": True,
    "high_intent_pick_daily_limit": 50,
    "high_intent_collection_interval_minutes": 180,
    # All stages deliberately share the established contact window.
    "high_intent_contact_start_time": "09:00",
    "high_intent_contact_end_time": "18:00",
    "high_intent_contact_weekdays": [0, 1, 2, 3, 4],
}

_BOOL_KEYS = {
    "high_intent_auto_chain_enabled", "high_intent_first_greeting_enabled",
    "high_intent_followup_enabled", "high_intent_pick_group_dispatch_enabled",
    "high_intent_pick_requires_first_greeting",
    "high_intent_message_daily_unlimited", "high_intent_pick_daily_unlimited",
}
_INT_KEYS = {
    "high_intent_greeting_batch_size": 1,
    "high_intent_followup_batch_size": 1,
    "high_intent_pick_batch_size": 1,
    "high_intent_first_greeting_poll_seconds": 1,
    "high_intent_followup_interval_minutes": 1,
    "high_intent_pick_records_poll_seconds": 1,
    "high_intent_message_daily_limit": 1,
    "high_intent_pick_daily_limit": 1,
    "high_intent_collection_interval_minutes": 1,
}
_NUMBER_KEYS = {
    "high_intent_message_interval_min_seconds": 0,
    "high_intent_message_interval_max_seconds": 0,
}


def _positive_int(value: Any, minimum: int) -> int:
    if isinstance(value, bool):
        raise ValueError
    result = int(value)
    if float(value) != result or result < minimum:
        raise ValueError
    return result


def _finite_number(value: Any, minimum: float) -> float | int:
    if isinstance(value, bool):
        raise ValueError
    result = float(value)
    if not math.isfinite(result) or result < minimum:
        raise ValueError
    return int(result) if result.is_integer() else result


def _time_text(value: Any, key: str) -> str:
    text = str(value)
    try:
        datetime.strptime(text, "%H:%M")
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必须为 HH:MM") from None
    if len(text) != 5:
        raise ValueError(f"{key} 必须为 HH:MM")
    return text


def normalize_operations_settings(raw: dict | None, *, strict: bool = False) -> dict:
    """Fill defaults and validate operation settings.

    ``strict=False`` is used for loading old account files and falls back to a
    default for a malformed individual scalar.  Strict API saves reject the
    malformed value.  The old lifecycle switch is consulted only when the new
    stage switch is absent, preserving explicit new values.
    """
    raw = dict(raw or {})
    result = dict(OPERATIONS_DEFAULTS)
    legacy = raw.get("high_intent_lifecycle_messages_enabled")
    for key in result:
        if key in raw:
            result[key] = raw[key]
    if "high_intent_first_greeting_enabled" not in raw and isinstance(legacy, bool):
        result["high_intent_first_greeting_enabled"] = legacy
    if "high_intent_followup_enabled" not in raw and isinstance(legacy, bool):
        result["high_intent_followup_enabled"] = legacy

    for key in _BOOL_KEYS:
        if type(result[key]) is not bool:
            if strict:
                raise ValueError(f"{key} 必须是布尔值")
            result[key] = OPERATIONS_DEFAULTS[key]
    for key, minimum in _INT_KEYS.items():
        try:
            result[key] = _positive_int(result[key], minimum)
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise ValueError(f"{key} 必须是大于等于 {minimum} 的整数") from None
            result[key] = OPERATIONS_DEFAULTS[key]
    for key, minimum in _NUMBER_KEYS.items():
        try:
            result[key] = _finite_number(result[key], minimum)
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise ValueError(f"{key} 必须是有限非负数") from None
            result[key] = OPERATIONS_DEFAULTS[key]
    if result["high_intent_message_interval_min_seconds"] > result["high_intent_message_interval_max_seconds"]:
        raise ValueError("消息间隔最小值不能超过最大值")
    result["high_intent_contact_start_time"] = _time_text(result["high_intent_contact_start_time"], "high_intent_contact_start_time")
    result["high_intent_contact_end_time"] = _time_text(result["high_intent_contact_end_time"], "high_intent_contact_end_time")
    if result["high_intent_contact_start_time"] > result["high_intent_contact_end_time"]:
        raise ValueError("执行结束时间必须晚于或等于开始时间")
    days = result["high_intent_contact_weekdays"]
    if not isinstance(days, (list, tuple)) or not days or any(type(day) is not int or day not in range(7) for day in days):
        raise ValueError("执行星期必须是 0 至 6 的非空列表")
    result["high_intent_contact_weekdays"] = sorted(set(days))
    return result


def next_stage_at(now: datetime, config: dict | None, interval_minutes: float, *, inclusive: bool = False) -> datetime:
    """Return the next slot anchored at the shared window start.

    With 09:00–18:00 and a 180 minute interval the slots are exactly
    09:00, 12:00 and 15:00 (the end is exclusive). Missed slots are skipped.
    """
    cfg = normalize_operations_settings(config)
    interval = _finite_number(interval_minutes, 0)
    if interval <= 0:
        raise ValueError("执行间隔必须大于 0")
    current = now.astimezone(CHINA_TZ) if now.tzinfo else now.replace(tzinfo=CHINA_TZ)
    start_clock = datetime.strptime(cfg["high_intent_contact_start_time"], "%H:%M").time()
    end_clock = datetime.strptime(cfg["high_intent_contact_end_time"], "%H:%M").time()
    for offset in range(8):
        date = current.date() + timedelta(days=offset)
        if date.weekday() not in cfg["high_intent_contact_weekdays"]:
            continue
        start = datetime.combine(date, start_clock, CHINA_TZ)
        end = datetime.combine(date, end_clock, CHINA_TZ)
        delta = timedelta(minutes=interval)
        if delta.total_seconds() <= 0:
            raise ValueError("执行间隔过小")
        index = max(0, int((current - start) // delta))
        slot = start + index * delta
        if slot < current or (slot == current and not inclusive):
            slot += delta
        if slot < end:
            return slot
    raise ValueError("没有可用的执行时间")


def stage_window_open(now: datetime, config: dict | None) -> bool:
    cfg = normalize_operations_settings(config)
    current = now.astimezone(CHINA_TZ) if now.tzinfo else now.replace(tzinfo=CHINA_TZ)
    return (
        current.weekday() in cfg["high_intent_contact_weekdays"]
        and cfg["high_intent_contact_start_time"] <= current.strftime("%H:%M") < cfg["high_intent_contact_end_time"]
    )


class OperationsStore:
    """Durable stage leases and flow membership within one runtime database."""

    def __init__(self, connect: Callable[[], sqlite3.Connection] | str | Path, *, clock: Callable[[], float] = time.time):
        self._connect_factory = connect if callable(connect) else lambda: sqlite3.connect(str(connect), timeout=10)
        self.clock = clock

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect_factory()
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS operation_leases (
                    stage TEXT PRIMARY KEY, owner TEXT NOT NULL, lease_until REAL NOT NULL,
                    acquired_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_stage_status (
                    stage TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT '', result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS operation_flows (
                    run_id TEXT PRIMARY KEY, automatic INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    stopped_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS operation_flow_members (
                    run_id TEXT NOT NULL, uid TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'pending',
                    error TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL,
                    PRIMARY KEY (run_id, uid), FOREIGN KEY(run_id) REFERENCES operation_flows(run_id)
                );
                CREATE INDEX IF NOT EXISTS operation_flow_members_uid ON operation_flow_members(uid);
                CREATE TABLE IF NOT EXISTS operation_window_waits (
                    wait_key TEXT PRIMARY KEY, revision TEXT NOT NULL,
                    payload_json TEXT NOT NULL, updated_at REAL NOT NULL
                );
            """)
            conn.commit()
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _json(value: Any) -> str:
        if value is None:
            return "{}"
        if isinstance(value, str):
            return json.dumps({"message": value}, ensure_ascii=False)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)

    def defer_until_window(self, key: str, payload: dict) -> None:
        """Persist only operation coordinates, never transport data or secrets."""
        with self._db() as conn:
            conn.execute("INSERT INTO operation_window_waits VALUES(?,?,?,?) "
                         "ON CONFLICT(wait_key) DO UPDATE SET revision=excluded.revision,"
                         "payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                         (key, uuid.uuid4().hex, self._json(payload), float(self.clock())))

    def window_waits(self) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM operation_window_waits ORDER BY updated_at,wait_key").fetchall()
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]

    def finish_window_wait(self, key: str, revision: str) -> None:
        """A closing window may have replaced this wait while it was running."""
        with self._db() as conn:
            conn.execute("DELETE FROM operation_window_waits WHERE wait_key=? AND revision=?", (key, revision))

    def acquire(self, stage: str, owner: str, lease_seconds: int = 120) -> bool:
        stage, owner = str(stage).strip(), str(owner).strip()
        if not stage or not owner or _positive_int(lease_seconds, 1) < 1:
            return False
        now = float(self.clock())
        until = now + int(lease_seconds)
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT owner, lease_until FROM operation_leases WHERE stage=?", (stage,)).fetchone()
            if row and float(row["lease_until"]) > now and row["owner"] != owner:
                return False
            conn.execute("INSERT INTO operation_leases(stage,owner,lease_until,acquired_at,updated_at) VALUES(?,?,?,?,?) "
                         "ON CONFLICT(stage) DO UPDATE SET owner=excluded.owner,lease_until=excluded.lease_until,"
                         "acquired_at=excluded.acquired_at,updated_at=excluded.updated_at",
                         (stage, owner, until, now, now))
        return True

    def renew(self, stage: str, owner: str, lease_seconds: int = 120) -> bool:
        now = float(self.clock())
        until = now + _positive_int(lease_seconds, 1)
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT owner,lease_until FROM operation_leases WHERE stage=?", (str(stage),)).fetchone()
            if not row or row["owner"] != str(owner) or float(row["lease_until"]) <= now:
                return False
            conn.execute("UPDATE operation_leases SET lease_until=?,updated_at=? WHERE stage=? AND owner=?", (until, now, str(stage), str(owner)))
        return True

    def release(self, stage: str, owner: str, result: Any = None, error: str = "") -> None:
        now = float(self.clock())
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT owner FROM operation_leases WHERE stage=?", (str(stage),)).fetchone()
            if not row or row["owner"] != str(owner):
                return
            status = "error" if error else ("waiting_window" if isinstance(result, dict) and result.get("status") == "waiting_window" else "completed")
            conn.execute("INSERT INTO operation_stage_status(stage,status,result_json,error,updated_at) VALUES(?,?,?,?,?) "
                         "ON CONFLICT(stage) DO UPDATE SET status=excluded.status,result_json=excluded.result_json,error=excluded.error,updated_at=excluded.updated_at",
                         (str(stage), status, self._json(result), str(error or ""), now))
            conn.execute("DELETE FROM operation_leases WHERE stage=? AND owner=?", (str(stage), str(owner)))

    def status(self) -> list[dict[str, Any]]:
        now = float(self.clock())
        with self._db() as conn:
            rows = conn.execute("SELECT s.*, l.owner, l.lease_until FROM operation_stage_status s LEFT JOIN operation_leases l ON l.stage=s.stage ORDER BY s.stage").fetchall()
            active = {row["stage"]: row for row in conn.execute("SELECT * FROM operation_leases").fetchall()}
        result = []
        for row in rows:
            value = dict(row)
            value["lease_active"] = bool(value.get("lease_until") and float(value["lease_until"]) > now)
            if value["lease_active"]:
                value["status"] = "running"
            try:
                value["result"] = json.loads(value.pop("result_json") or "{}")
            except (TypeError, ValueError):
                value["result"] = {}
            result.append(value)
        for stage, row in active.items():
            if not any(item["stage"] == stage for item in result):
                result.append({"stage": stage, "status": "running", "result": {}, "error": "", "updated_at": row["updated_at"], "owner": row["owner"], "lease_until": row["lease_until"], "lease_active": float(row["lease_until"]) > now})
        return sorted(result, key=lambda item: item["stage"])

    @staticmethod
    def _flow_status(conn: sqlite3.Connection, run_id: str) -> str:
        rows = conn.execute("SELECT stage FROM operation_flow_members WHERE run_id=?", (run_id,)).fetchall()
        if not rows:
            return "completed"
        stages = [str(row[0]) for row in rows]
        if any(stage == "needs_review" for stage in stages):
            return "attention"
        if all(stage == "completed" for stage in stages):
            return "completed"
        return "active"

    def create_flow(self, uids: list[str], *, run_id: str = "", automatic: bool = False) -> dict:
        values = list(dict.fromkeys(str(uid).strip() for uid in uids if str(uid).strip()))
        now = float(self.clock())
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing: list[str] = []
            for uid in values:
                row = conn.execute("SELECT m.run_id FROM operation_flow_members m JOIN operation_flows f ON f.run_id=m.run_id WHERE m.uid=? AND f.status IN ('active','attention') ORDER BY f.created_at,f.run_id LIMIT 1", (uid,)).fetchone()
                if row and row[0] not in existing:
                    existing.append(row[0])
            chosen = existing[0] if existing else (str(run_id).strip() or uuid.uuid4().hex)
            prior = conn.execute("SELECT status,automatic FROM operation_flows WHERE run_id=?", (chosen,)).fetchone()
            if prior and prior["status"] not in {"active", "attention"}:
                count = conn.execute("SELECT COUNT(*) FROM operation_flow_members WHERE run_id=?", (chosen,)).fetchone()[0]
                return {"run_id": chosen, "automatic": bool(prior["automatic"]), "status": prior["status"], "member_count": int(count), "reused": True}
            conn.execute("INSERT OR IGNORE INTO operation_flows(run_id,automatic,status,created_at,updated_at) VALUES(?,?,?,?,?)", (chosen, int(bool(automatic)), "active", now, now))
            # Merge an accidentally duplicated active flow into the first one.
            for duplicate in existing[1:]:
                conn.execute("INSERT OR IGNORE INTO operation_flow_members(run_id,uid,stage,error,updated_at) SELECT ?,uid,stage,error,? FROM operation_flow_members WHERE run_id=?", (chosen, now, duplicate))
                conn.execute("UPDATE operation_flows SET status='merged',updated_at=? WHERE run_id=?", (now, duplicate))
            for uid in values:
                conn.execute("INSERT OR IGNORE INTO operation_flow_members(run_id,uid,stage,error,updated_at) VALUES(?,?,?,?,?)", (chosen, uid, "pending", "", now))
            flow_status = self._flow_status(conn, chosen)
            conn.execute("UPDATE operation_flows SET updated_at=?, status=? WHERE run_id=? AND status IN ('active','attention')", (now, flow_status, chosen))
            count = conn.execute("SELECT COUNT(*) FROM operation_flow_members WHERE run_id=?", (chosen,)).fetchone()[0]
            saved = conn.execute("SELECT automatic FROM operation_flows WHERE run_id=?", (chosen,)).fetchone()
        return {"run_id": chosen, "automatic": bool(saved["automatic"]), "status": flow_status, "member_count": int(count), "reused": bool(existing) or bool(prior)}

    def flow_uids(self, run_id: str) -> set[str]:
        with self._db() as conn:
            return {str(row[0]) for row in conn.execute("SELECT uid FROM operation_flow_members WHERE run_id=?", (str(run_id),)).fetchall()}

    def flow_members(self, run_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """Return bounded member detail for a caller-authorized workflow."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT uid,stage,error,updated_at FROM operation_flow_members "
                "WHERE run_id=? ORDER BY updated_at DESC,uid LIMIT ?",
                (str(run_id), max(1, min(1000, int(limit)))),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_flow_uids(self) -> set[str]:
        with self._db() as conn:
            return {str(row[0]) for row in conn.execute("SELECT DISTINCT m.uid FROM operation_flow_members m JOIN operation_flows f ON f.run_id=m.run_id WHERE f.status IN ('active','attention') AND m.stage NOT IN ('completed','needs_review')").fetchall()}

    def set_member_stage(self, uid: str, stage: str, *, run_id: str | None = None, error: str = "") -> int:
        now = float(self.clock())
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if run_id:
                rows = conn.execute("SELECT m.run_id FROM operation_flow_members m JOIN operation_flows f ON f.run_id=m.run_id WHERE m.run_id=? AND m.uid=? AND f.status IN ('active','attention')", (str(run_id), str(uid))).fetchall()
            else:
                rows = conn.execute("SELECT m.run_id FROM operation_flow_members m JOIN operation_flows f ON f.run_id=m.run_id WHERE m.uid=? AND f.status IN ('active','attention')", (str(uid),)).fetchall()
            for row in rows:
                rid = row[0]
                conn.execute("UPDATE operation_flow_members SET stage=?,error=?,updated_at=? WHERE run_id=? AND uid=?", (str(stage), str(error or ""), now, rid, str(uid)))
                conn.execute("UPDATE operation_flows SET status=?,updated_at=? WHERE run_id=?", (self._flow_status(conn, rid), now, rid))
        return len(rows)

    def stop_flow(self, run_id: str = "") -> int:
        now = float(self.clock())
        with self._db() as conn:
            if run_id:
                result = conn.execute("UPDATE operation_flows SET status='stopped',stopped_at=?,updated_at=? WHERE run_id=? AND status IN ('active','attention')", (now, now, str(run_id)))
            else:
                result = conn.execute("UPDATE operation_flows SET status='stopped',stopped_at=?,updated_at=? WHERE status IN ('active','attention')", (now, now))
        return int(result.rowcount)

    def active_flows(self) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT f.run_id,f.automatic,f.status,f.created_at,f.updated_at,COUNT(m.uid) member_count,SUM(m.stage='pending') pending_count,SUM(m.stage='needs_review') attention_count,SUM(m.stage='completed') completed_count FROM operation_flows f LEFT JOIN operation_flow_members m ON m.run_id=f.run_id WHERE f.status IN ('active','attention') GROUP BY f.run_id ORDER BY f.created_at").fetchall()
            return self._flow_summaries(conn, rows)

    def latest_flows(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT f.run_id,f.automatic,f.status,f.created_at,f.updated_at,f.stopped_at,COUNT(m.uid) member_count,SUM(m.stage='pending') pending_count,SUM(m.stage='needs_review') attention_count,SUM(m.stage='completed') completed_count FROM operation_flows f LEFT JOIN operation_flow_members m ON m.run_id=f.run_id GROUP BY f.run_id ORDER BY f.updated_at DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
            return self._flow_summaries(conn, rows)

    @staticmethod
    def _flow_summaries(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        summaries = []
        for row in rows:
            summary = dict(row)
            counts = conn.execute(
                "SELECT stage,COUNT(*) FROM operation_flow_members WHERE run_id=? GROUP BY stage",
                (summary["run_id"],),
            ).fetchall()
            summary["stage_counts"] = {str(count[0]): int(count[1]) for count in counts}
            summaries.append(summary)
        return summaries


__all__ = ["CHINA_TZ", "OPERATIONS_DEFAULTS", "normalize_operations_settings", "next_stage_at", "stage_window_open", "OperationsStore"]
