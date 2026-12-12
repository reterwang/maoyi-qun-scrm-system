"""Local, account-scoped admission control for outbound friend requests.

No transport or credentials live here. Managed instances share this ledger;
the caller must verify the stable WeCom identity before reserving an attempt.
"""
from __future__ import annotations

import hashlib
import random
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

CHINA_TZ = timezone(timedelta(hours=8))
CONTACT_DEFAULTS = {
    "proactive_contacts_daily_limit": 50,
    "high_intent_contact_batch_size": 20,
    "high_intent_contact_interval_minutes": 60,
    # Collection has its own cadence.  It shares the contact window below,
    # but must not reuse the add-person interval.
    "high_intent_collection_interval_minutes": 180,
    "high_intent_contact_start_time": "09:00",
    "high_intent_contact_end_time": "18:00",
    "high_intent_contact_weekdays": [0, 1, 2, 3, 4],
    "proactive_contact_interval_min_seconds": 8,
    "proactive_contact_interval_max_seconds": 15,
    "proactive_search_cache_ttl_seconds": 900,
    "proactive_contact_cooldown_seconds": 86400,
    "proactive_contact_failure_threshold": 3,
    "proactive_contact_auto_resume_enabled": True,
    "proactive_contact_resume_interval_minutes": 60,
    "proactive_contact_resume_max_retries": 3,
    "proactive_contact_midnight_reset_enabled": True,
    "proactive_contact_customer_retry_enabled": True,
    "proactive_contact_customer_retry_interval_minutes": 60,
    "proactive_contact_customer_retry_max_retries": 3,
    "proactive_sender_user_id": "",
}
CONTACT_SETTING_KEYS = tuple(CONTACT_DEFAULTS) + (
    "high_intent_auto_execute", "proactive_contacts_enabled", "proactive_action_dry_run",
    "high_intent_collection_enabled", "high_intent_contact_dispatch_enabled",
    "high_intent_lifecycle_messages_enabled", "high_intent_pick_records_enabled",
)
RISK_WORDS = ("添加好友过于频繁", "向微信好友发消息功能已被限制", "加好友功能已被限制", "操作过于频繁")
CUSTOMER_FAILURE_WORDS = ("无法找到该用户", "用户不存在", "手机号不存在", "对方拒绝")


class ContactGuardError(ValueError):
    def __init__(self, message: str, *, code: str = "blocked", retry_after: float = 0, status: int = 409):
        super().__init__(message)
        self.code, self.retry_after, self.status = code, retry_after, status


def normalize_contact_settings(raw: dict, *, strict: bool = False) -> dict:
    """Preserve old values and fill missing settings; reject invalid API saves."""
    result = {**CONTACT_DEFAULTS, **{k: v for k, v in raw.items() if k in CONTACT_SETTING_KEYS}}
    for key, minimum in (
        ("proactive_contacts_daily_limit", 1), ("high_intent_contact_batch_size", 1),
        ("high_intent_contact_interval_minutes", 1), ("high_intent_collection_interval_minutes", 1),
        ("proactive_contact_failure_threshold", 1),
        ("proactive_contact_resume_interval_minutes", 1),
        ("proactive_contact_resume_max_retries", 0),
        ("proactive_contact_customer_retry_interval_minutes", 1),
        ("proactive_contact_customer_retry_max_retries", 0),
        ("proactive_contact_cooldown_seconds", 0),
        ("proactive_search_cache_ttl_seconds", 1),
    ):
        value = result[key]
        try:
            if isinstance(value, bool) or int(value) != float(value) or int(value) < minimum:
                raise ValueError()
            result[key] = int(value)
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise ValueError(f"{key} 必须是大于等于 {minimum} 的整数") from None
            result[key] = CONTACT_DEFAULTS[key]
    for key in ("proactive_contact_interval_min_seconds", "proactive_contact_interval_max_seconds"):
        try:
            value = float(result[key])
            if isinstance(result[key], bool) or not 0 <= value < float("inf"):
                raise ValueError()
            result[key] = value
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise ValueError(f"{key} 必须是有限非负秒数") from None
            result[key] = CONTACT_DEFAULTS[key]
    if result["proactive_contact_interval_min_seconds"] > result["proactive_contact_interval_max_seconds"]:
        raise ValueError("申请间隔最小值不能超过最大值")
    if strict and result["high_intent_contact_batch_size"] > result["proactive_contacts_daily_limit"]:
        raise ValueError("单批人数不能超过每日申请上限")
    for key in ("high_intent_contact_start_time", "high_intent_contact_end_time"):
        try:
            datetime.strptime(str(result[key]), "%H:%M")
            if len(str(result[key])) != 5:
                raise ValueError()
        except ValueError:
            raise ValueError(f"{key} 必须为 HH:MM") from None
    if result["high_intent_contact_start_time"] >= result["high_intent_contact_end_time"]:
        raise ValueError("加人结束时间必须晚于开始时间")
    days = result["high_intent_contact_weekdays"]
    if not isinstance(days, list) or not days or any(type(day) is not int or day not in range(7) for day in days):
        raise ValueError("执行星期必须是 0 至 6 的非空列表")
    result["high_intent_contact_weekdays"] = sorted(set(days))
    for key in ("high_intent_auto_execute", "proactive_contacts_enabled", "proactive_action_dry_run",
                "proactive_contact_auto_resume_enabled", "proactive_contact_midnight_reset_enabled",
                "proactive_contact_customer_retry_enabled",
                "high_intent_collection_enabled", "high_intent_contact_dispatch_enabled",
                "high_intent_lifecycle_messages_enabled", "high_intent_pick_records_enabled"):
        if key in result and type(result[key]) is not bool:
            raise ValueError(f"{key} 必须是布尔值")
    result["proactive_sender_user_id"] = str(result["proactive_sender_user_id"] or "").strip()
    return result


def next_contact_batch_at(now: datetime, config: dict, *, inclusive: bool = False) -> datetime:
    """Return the next allowed slot, skipping closed periods without catch-up."""
    cfg = normalize_contact_settings(config)
    now = now.astimezone(CHINA_TZ)
    for offset in range(8):
        date = now.date() + timedelta(days=offset)
        if date.weekday() not in cfg["high_intent_contact_weekdays"]:
            continue
        start = datetime.combine(date, datetime.strptime(cfg["high_intent_contact_start_time"], "%H:%M").time(), CHINA_TZ)
        end = datetime.combine(date, datetime.strptime(cfg["high_intent_contact_end_time"], "%H:%M").time(), CHINA_TZ)
        slot = start
        delta = timedelta(minutes=cfg["high_intent_contact_interval_minutes"])
        while slot < end:
            if slot > now or (inclusive and slot >= now):
                return slot
            slot += delta
    raise ValueError("没有可用的加人执行时间")


def contact_window_open(now: datetime, config: dict) -> bool:
    """Automatic requests obey the current weekday and time window."""
    cfg = normalize_contact_settings(config)
    now = now.astimezone(CHINA_TZ)
    return now.weekday() in cfg["high_intent_contact_weekdays"] and cfg["high_intent_contact_start_time"] <= now.strftime("%H:%M") < cfg["high_intent_contact_end_time"]


class ContactGuard:
    """Reserve quota and pace atomically, and persist an account-wide pause."""
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self.path, self.clock = Path(path), clock

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS contact_accounts (
                account TEXT PRIMARY KEY, pause_reason TEXT NOT NULL DEFAULT '',
                failures INTEGER NOT NULL DEFAULT 0, last_attempt REAL NOT NULL DEFAULT 0,
                spacing_sample REAL NOT NULL DEFAULT 0, inflight TEXT NOT NULL DEFAULT '',
                inflight_until REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS contact_attempts (
                account TEXT NOT NULL, request_key TEXT NOT NULL, target TEXT NOT NULL,
                started_at REAL NOT NULL, day TEXT NOT NULL, result TEXT NOT NULL,
                PRIMARY KEY(account, request_key)
            );
            CREATE INDEX IF NOT EXISTS contact_attempt_day ON contact_attempts(account, day);
            CREATE TABLE IF NOT EXISTS contact_legacy_imports (
                account TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(account, source)
            );
        """)
        # Additive migration; quota, pauses and attempt histories survive upgrades.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(contact_accounts)")}
            for name, definition in {
                "pause_kind": "TEXT NOT NULL DEFAULT ''", "paused_at": "REAL NOT NULL DEFAULT 0",
                "recovery_day": "TEXT NOT NULL DEFAULT ''", "recovery_count": "INTEGER NOT NULL DEFAULT 0",
                "last_recovery_at": "REAL NOT NULL DEFAULT 0",
            }.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE contact_accounts ADD COLUMN {name} {definition}")
            for raw in conn.execute("SELECT account,pause_reason FROM contact_accounts WHERE pause_reason<>'' AND pause_kind=''").fetchall():
                reason = raw["pause_reason"]
                kind = "risk" if "风控限制" in reason else "failures" if "连续接口失败" in reason else "manual"
                conn.execute("UPDATE contact_accounts SET pause_kind=?,paused_at=? WHERE account=?", (kind, self.clock(), raw["account"]))
        return conn

    def _set_pause(self, conn, account: str, reason: str, kind: str) -> None:
        # Duplicate callbacks must not push the same cooldown further out.
        prior = conn.execute("SELECT pause_reason,pause_kind FROM contact_accounts WHERE account=?", (account,)).fetchone()
        if prior and prior["pause_reason"] and prior["pause_kind"] in {"unknown", "identity", "manual"} and kind in {"risk", "failures"}:
            return
        conn.execute("UPDATE contact_accounts SET paused_at=CASE WHEN pause_reason='' OR pause_kind<>? THEN ? ELSE paused_at END,pause_reason=?,pause_kind=? WHERE account=?",
                     (kind, self.clock(), reason, kind, account))

    def _recover(self, conn, account: str, cfg: dict, now: float) -> dict:
        row = conn.execute("SELECT * FROM contact_accounts WHERE account=?", (account,)).fetchone()
        if not row:
            return {}
        state = dict(row)
        today = datetime.fromtimestamp(now, CHINA_TZ).date().isoformat()
        if state["recovery_day"] != today and (not state["recovery_day"] or cfg["proactive_contact_midnight_reset_enabled"]):
            conn.execute("UPDATE contact_accounts SET recovery_day=?,recovery_count=0 WHERE account=?", (today, account))
            state.update(recovery_day=today, recovery_count=0)
        recoverable = state["pause_kind"] in {"risk", "failures"} and bool(state["pause_reason"])
        # Unknown or live writes, identity mismatches and operator pauses always need acknowledgement.
        if not recoverable or state["inflight"]:
            return state
        midnight = (cfg["proactive_contact_midnight_reset_enabled"] and state["paused_at"] > 0
                    and datetime.fromtimestamp(state["paused_at"], CHINA_TZ).date().isoformat() < today)
        timed = (cfg["proactive_contact_auto_resume_enabled"]
                 and state["recovery_count"] < cfg["proactive_contact_resume_max_retries"]
                 and now >= state["paused_at"] + cfg["proactive_contact_resume_interval_minutes"] * 60)
        if midnight or timed:
            count = 0 if midnight else state["recovery_count"] + 1
            conn.execute("UPDATE contact_accounts SET pause_reason='',pause_kind='',paused_at=0,failures=0,recovery_count=?,last_recovery_at=? WHERE account=?", (count, now, account))
            state.update(pause_reason="", pause_kind="", paused_at=0, failures=0, recovery_count=count, last_recovery_at=now)
        return state

    @staticmethod
    def account_key(user_id: str) -> str:
        if not str(user_id or "").strip():
            raise ContactGuardError("未绑定企微身份，已阻止加人", code="identity")
        return hashlib.sha256(str(user_id).encode()).hexdigest()

    def import_legacy(self, user_id: str, source: str, rows: list[dict]) -> None:
        """Seed existing attempts once, conservatively retaining today's usage."""
        account = self.account_key(user_id)
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("INSERT OR IGNORE INTO contact_legacy_imports VALUES (?,?)", (account, source)).rowcount:
                return
            for row in rows:
                started = float(row["created_at"])
                day = datetime.fromtimestamp(started, CHINA_TZ).date().isoformat()
                conn.execute("INSERT OR IGNORE INTO contact_attempts VALUES (?,?,?,?,?,?)", (
                    account, f"legacy:{source}:{row['id']}", str(row.get("target_key") or ""), started, day, "legacy",
                ))

    def status(self, user_id: str, config: dict) -> dict:
        cfg = normalize_contact_settings(config)
        account = self.account_key(user_id)
        now = self.clock()
        day = datetime.fromtimestamp(now, CHINA_TZ).date().isoformat()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._recover(conn, account, cfg, now)
            used = conn.execute("SELECT COUNT(*) FROM contact_attempts WHERE account=? AND day=?", (account, day)).fetchone()[0]
        interval = cfg["proactive_contact_interval_min_seconds"] + float(state.get("spacing_sample") or 0) * (cfg["proactive_contact_interval_max_seconds"] - cfg["proactive_contact_interval_min_seconds"])
        next_resume = None
        if state.get("pause_reason") and state.get("pause_kind") in {"risk", "failures"} and not state.get("inflight"):
            options = []
            if cfg["proactive_contact_auto_resume_enabled"] and int(state.get("recovery_count") or 0) < cfg["proactive_contact_resume_max_retries"]:
                options.append(float(state.get("paused_at") or now) + cfg["proactive_contact_resume_interval_minutes"] * 60)
            if cfg["proactive_contact_midnight_reset_enabled"]:
                options.append((datetime.fromtimestamp(now, CHINA_TZ).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
            next_resume = min(options) if options else None
        return {
            "used": used, "remaining": max(0, cfg["proactive_contacts_daily_limit"] - used),
            "pause_reason": state.get("pause_reason") or "", "failures": int(state.get("failures") or 0),
            "next_allowed_at": float(state.get("last_attempt") or 0) + interval,
            "pause_kind": state.get("pause_kind") or "", "paused_at": state.get("paused_at") or 0,
            "auto_resume_count": int(state.get("recovery_count") or 0), "next_resume_at": next_resume,
            "last_auto_resume_at": float(state.get("last_recovery_at") or 0),
        }

    def reserve(self, user_id: str, request_key: str, target: str, config: dict) -> bool:
        cfg = normalize_contact_settings(config)
        account, now = self.account_key(user_id), self.clock()
        day = datetime.fromtimestamp(now, CHINA_TZ).date().isoformat()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO contact_accounts(account) VALUES (?)", (account,))
            state = self._recover(conn, account, cfg, now)
            if state["pause_reason"]:
                raise ContactGuardError(state["pause_reason"], code="paused")
            prior = conn.execute("SELECT result FROM contact_attempts WHERE account=? AND request_key=?", (account, request_key)).fetchone()
            if prior:
                raise ContactGuardError("该申请已有执行记录，请核查结果，不能重复发送", code="duplicate")
            if state["inflight"]:
                if state["inflight_until"] <= now:
                    # Persist uncertainty before rejecting; never retry an abandoned write.
                    reason = "上一条申请结果未知，请人工核查后恢复"
                    self._set_pause(conn, account, reason, "unknown")
                    conn.commit()
                    raise ContactGuardError(reason, code="paused")
                raise ContactGuardError("上一条申请正在执行", code="spacing", retry_after=1)
            used = conn.execute("SELECT COUNT(*) FROM contact_attempts WHERE account=? AND day=?", (account, day)).fetchone()[0]
            if used >= cfg["proactive_contacts_daily_limit"]:
                raise ContactGuardError("每日申请额度已用完", code="daily_limit", status=429)
            cooldown = cfg["proactive_contact_cooldown_seconds"]
            recent = conn.execute("SELECT MAX(started_at) FROM contact_attempts WHERE account=? AND target=?", (account, target)).fetchone()[0]
            if recent is not None and recent + cooldown > now:
                raise ContactGuardError("该客户仍在申请冷却期", code="cooldown", status=429)
            interval = cfg["proactive_contact_interval_min_seconds"] + state["spacing_sample"] * (cfg["proactive_contact_interval_max_seconds"] - cfg["proactive_contact_interval_min_seconds"])
            wait = state["last_attempt"] + interval - now
            if state["last_attempt"] and wait > 0:
                raise ContactGuardError("请等待下一次申请间隔", code="spacing", retry_after=wait, status=429)
            conn.execute("INSERT INTO contact_attempts VALUES (?,?,?,?,?,?)", (account, request_key, target, now, day, "executing"))
            conn.execute("UPDATE contact_accounts SET inflight=?,inflight_until=?,last_attempt=?,spacing_sample=? WHERE account=?", (request_key, now + 60, now, random.random(), account))
        return True

    def finish(self, user_id: str, request_key: str, result: str, config: dict, *, error: str = "") -> None:
        cfg = normalize_contact_settings(config)
        account = self.account_key(user_id)
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = conn.execute("SELECT result FROM contact_attempts WHERE account=? AND request_key=?", (account, request_key)).fetchone()
            if not attempt or attempt["result"] != "executing":
                return
            state = conn.execute("SELECT * FROM contact_accounts WHERE account=?", (account,)).fetchone()
            risk = any(word in error for word in RISK_WORDS)
            customer_failure = any(word in error for word in CUSTOMER_FAILURE_WORDS)
            failures = 0 if result == "accepted" else int(state["failures"]) + (0 if customer_failure else 1)
            reason = state["pause_reason"]
            if risk:
                reason = "收到企微风控限制，已暂停加人，请人工核查后恢复"
            elif failures >= cfg["proactive_contact_failure_threshold"]:
                reason = f"连续接口失败已达 {failures} 次，已暂停加人"
            if reason and (risk or failures >= cfg["proactive_contact_failure_threshold"]) and state["pause_kind"] not in {"unknown", "identity", "manual"}:
                self._set_pause(conn, account, reason, "risk" if risk else "failures")
            elif state["pause_kind"] in {"unknown", "identity", "manual"}:
                reason = state["pause_reason"]
            conn.execute("UPDATE contact_attempts SET result=? WHERE account=? AND request_key=?", (result, account, request_key))
            conn.execute("UPDATE contact_accounts SET failures=?,pause_reason=?,last_attempt=?,inflight='',inflight_until=0 WHERE account=?", (failures, reason, self.clock(), account))

    def pause(self, user_id: str, reason: str, *, kind: str = "manual") -> None:
        account = self.account_key(user_id)
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO contact_accounts(account) VALUES (?)", (account,))
            self._set_pause(conn, account, reason, kind)

    def record_operational_failure(self, user_id: str, config: dict, *, error: str) -> None:
        """Search/connection failures can stop an account without consuming quota."""
        account = self.account_key(user_id)
        cfg = normalize_contact_settings(config)
        if any(word in error for word in CUSTOMER_FAILURE_WORDS):
            return
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO contact_accounts(account) VALUES (?)", (account,))
            state = conn.execute("SELECT * FROM contact_accounts WHERE account=?", (account,)).fetchone()
            count = state["failures"] + 1
            reason = state["pause_reason"]
            if any(word in error for word in RISK_WORDS):
                reason = "收到企微风控限制，已暂停加人，请人工核查后恢复"
            elif count >= cfg["proactive_contact_failure_threshold"]:
                reason = f"连续接口失败已达 {count} 次，已暂停加人"
            if reason and (any(word in error for word in RISK_WORDS) or count >= cfg["proactive_contact_failure_threshold"]) and state["pause_kind"] not in {"unknown", "identity", "manual"}:
                self._set_pause(conn, account, reason, "risk" if any(word in error for word in RISK_WORDS) else "failures")
            elif state["pause_kind"] in {"unknown", "identity", "manual"}:
                reason = state["pause_reason"]
            conn.execute("UPDATE contact_accounts SET failures=?,pause_reason=? WHERE account=?", (count, reason, account))

    def cancel_unstarted(self, user_id: str, request_key: str) -> None:
        """Release admission only when the caller knows no external write began."""
        account = self.account_key(user_id)
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM contact_attempts WHERE account=? AND request_key=? AND result='executing'", (account, request_key))
            conn.execute("UPDATE contact_accounts SET inflight='',inflight_until=0 WHERE account=? AND inflight=?", (account, request_key))

    def resume(self, user_id: str) -> None:
        """Manual acknowledgement clears the pause; quota and attempts survive."""
        account = self.account_key(user_id)
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute("SELECT * FROM contact_accounts WHERE account=?", (account,)).fetchone()
            if state and state["inflight"] and state["inflight_until"] > self.clock():
                raise ContactGuardError("仍有加人申请正在执行，请等待结果后恢复", code="inflight")
            conn.execute("UPDATE contact_accounts SET pause_reason='',pause_kind='',paused_at=0,failures=0,inflight='',inflight_until=0 WHERE account=?", (account,))
