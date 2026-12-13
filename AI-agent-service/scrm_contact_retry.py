"""Durable daily retry budgets for definite contact failures; no transport."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from typing import Callable

from scrm_contact_guard import CHINA_TZ, normalize_contact_settings


class ContactRetryStore:
    def __init__(self, connect: Callable[[], sqlite3.Connection], *, clock: Callable = time.time):
        self.connect, self.clock = connect, clock

    def schedule(self, candidate: dict, *, retryable: bool) -> None:
        """Keep one active failure per UID, preserving daily usage across attempts."""
        key = str(candidate.get("uid_hash") or "")
        if not key:
            return
        failure_key = f"{candidate['id']}:{int(candidate.get('retry_count') or 0)}"
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM proactive_contact_retries WHERE uid_hash=?", (key,)).fetchone()
            if old and old["failure_key"] == failure_key and old["status"] != "executing":
                # A later definite popup may turn an unknown outcome into a safe retry.
                if old["status"] == "manual" and retryable:
                    conn.execute("UPDATE proactive_contact_retries SET status='pending' WHERE uid_hash=?", (key,))
                return
            conn.execute("""INSERT INTO proactive_contact_retries
                (uid_hash,batch_id,candidate_id,failure_key,failed_at,status,retry_day,retry_count)
                VALUES (?,?,?,?,?,?,'',0) ON CONFLICT(uid_hash) DO UPDATE SET
                batch_id=excluded.batch_id,candidate_id=excluded.candidate_id,failure_key=excluded.failure_key,
                failed_at=excluded.failed_at,status=excluded.status""",
                (key, candidate["batch_id"], candidate["id"], failure_key,
                 int(candidate.get("updated_at") or self.clock()), "pending" if retryable else "manual"))

    def complete(self, candidate: dict) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("UPDATE proactive_contact_retries SET status='completed' WHERE candidate_id=?", (candidate["id"],))

    def _due_at(self, row: dict, cfg: dict) -> float | None:
        if not cfg["proactive_contact_customer_retry_enabled"] or cfg["proactive_contact_customer_retry_max_retries"] == 0:
            return None
        now = self.clock()
        current = datetime.fromtimestamp(now, CHINA_TZ)
        reset = cfg["proactive_contact_midnight_reset_enabled"]
        used = int(row["retry_count"]) if row["retry_day"] == current.date().isoformat() or not reset else 0
        due = float(row["failed_at"]) + cfg["proactive_contact_customer_retry_interval_minutes"] * 60
        if used >= cfg["proactive_contact_customer_retry_max_retries"]:
            if not reset:
                return None
            midnight = (current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()
            return max(due, midnight)
        return due

    def pending(self, config: dict, *, limit: int = 100) -> list[dict]:
        cfg = normalize_contact_settings(config)
        with closing(self.connect()) as conn:
            rows = conn.execute("""SELECT r.* FROM proactive_contact_retries r
                JOIN proactive_batch_candidates c ON c.id=r.candidate_id
                JOIN proactive_batches b ON b.batch_id=r.batch_id
                WHERE r.status='pending' AND c.status IN ('pending_review','review_failed')
                AND b.status NOT IN ('cancelled','executing')
                ORDER BY r.failed_at,r.candidate_id LIMIT ?""", (max(1, int(limit)),)).fetchall()
        result = []
        for raw in rows:
            row = dict(raw)
            due = self._due_at(row, cfg)
            if due is not None:
                result.append({**row, "due_at": due})
        return result

    def claim(self, candidate_id: int, config: dict) -> dict | None:
        """Atomically consume one UID retry and move its candidate to review."""
        cfg, now = normalize_contact_settings(config), self.clock()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            raw = conn.execute("SELECT * FROM proactive_contact_retries WHERE candidate_id=? AND status='pending'", (candidate_id,)).fetchone()
            if not raw:
                return None
            row = dict(raw)
            batch = conn.execute("SELECT status FROM proactive_batches WHERE batch_id=?", (row["batch_id"],)).fetchone()
            if not batch or batch["status"] in {"cancelled", "executing"}:
                return None
            due = self._due_at(row, cfg)
            if due is None or due > now:
                return None
            changed = conn.execute("""UPDATE proactive_batch_candidates SET status='review_retrying',
                retry_count=retry_count+1,operator_id='automatic-retry',proactive_action_id=NULL,updated_at=?
                WHERE id=? AND status IN ('pending_review','review_failed')""", (int(now), candidate_id)).rowcount
            if not changed:
                return None
            day = datetime.fromtimestamp(now, CHINA_TZ).date().isoformat()
            count = row["retry_count"] if row["retry_day"] == day or not cfg["proactive_contact_midnight_reset_enabled"] else 0
            conn.execute("UPDATE proactive_contact_retries SET status='executing',retry_day=?,retry_count=? WHERE candidate_id=?",
                         (day, count + 1, candidate_id))
            return dict(conn.execute("SELECT * FROM proactive_batch_candidates WHERE id=?", (candidate_id,)).fetchone())

    def summary(self, config: dict) -> dict:
        current = datetime.fromtimestamp(self.clock(), CHINA_TZ).date().isoformat()
        by_candidate = {}
        for row in self.pending(config, limit=5000):
            used = row["retry_count"] if row["retry_day"] == current or not config.get("proactive_contact_midnight_reset_enabled", True) else 0
            by_candidate[str(row["candidate_id"])] = {"used": used, "next_at": row["due_at"]}
        return {"pending": len(by_candidate), "by_candidate": by_candidate}
