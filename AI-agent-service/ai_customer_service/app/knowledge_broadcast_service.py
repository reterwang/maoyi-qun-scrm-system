"""Daily Feishu broadcast for knowledge-review activity."""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .knowledge_broadcast_feishu import BroadcastFeishuClient


ACTION_LABELS = {"published": "发布", "local_saved": "本地保存", "rejected": "驳回", "rolled_back": "回滚"}

REVIEW_AUDIT_SQL = """
CREATE TABLE IF NOT EXISTS knowledge_review_events (
    event_id BIGSERIAL PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    binding_id TEXT NOT NULL DEFAULT '',
    conversation_type TEXT NOT NULL DEFAULT 'real',
    action TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE knowledge_review_events ADD COLUMN IF NOT EXISTS account_id TEXT NOT NULL DEFAULT '';
ALTER TABLE knowledge_review_events ADD COLUMN IF NOT EXISTS binding_id TEXT NOT NULL DEFAULT '';
ALTER TABLE knowledge_review_events ADD COLUMN IF NOT EXISTS conversation_type TEXT NOT NULL DEFAULT 'real';
CREATE INDEX IF NOT EXISTS idx_knowledge_review_events_time
    ON knowledge_review_events(occurred_at DESC);
CREATE TABLE IF NOT EXISTS knowledge_broadcast_runs (
    report_date DATE PRIMARY KEY,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    payload JSONB NOT NULL DEFAULT '{}'::jsonb
);

DROP TRIGGER IF EXISTS trg_knowledge_review_event ON knowledge_candidates;
DROP FUNCTION IF EXISTS capture_knowledge_review_event();
"""


class KnowledgeBroadcastService:
    def __init__(self, settings, report_provider=None, config=None):
        self.settings = settings
        self.config = config
        self._stop_event = threading.Event()
        self.report_provider = (
            report_provider.review_report
            if report_provider is not None and hasattr(report_provider, "review_report")
            else report_provider
        )
        self._scheduler_started = False
        self._scheduler_lock = threading.Lock()

    def initialize(self) -> None:
        with psycopg.connect(self.settings.database_url) as conn:
            conn.execute(REVIEW_AUDIT_SQL)
            conn.commit()
        if self.config:
            self.config.initialize()
        if self.config or self.settings.knowledge_broadcast_enabled:
            self._start_scheduler()

    def _configured(self):
        values = self.config.snapshot()
        configured = self.settings.model_copy(update={
            "knowledge_broadcast_enabled": values["enabled"],
            "knowledge_broadcast_time": values["time"],
            "knowledge_broadcast_timezone": values["timezone"],
        })
        return KnowledgeBroadcastService(configured, self.report_provider), values

    def stop(self) -> None:
        self._stop_event.set()

    def _zone(self) -> ZoneInfo:
        return ZoneInfo(self.settings.knowledge_broadcast_timezone)

    def build_text(self, report: dict) -> str:
        accounts = report.get("accounts") or {}
        names = self._names()
        ranked = self._rank_accounts(accounts, names)
        action_totals = {action: 0 for action in ACTION_LABELS}
        for _, actions, _total, _display_name in ranked:
            for action, count in actions.items():
                action_totals[action] = action_totals.get(action, 0) + int(count or 0)

        total = int(report.get("total") or sum(item[2] for item in ranked))
        new_total = int(report.get("new_total", total) or 0)
        history_total = int(report.get("history_total", total) or 0)
        action_summary = [f"发布 {action_totals.get('published', 0)} 条"]
        if action_totals.get("local_saved", 0):
            action_summary.append(f"本地保存 {action_totals['local_saved']} 条")
        action_summary.extend([
            f"驳回 {action_totals.get('rejected', 0)} 条",
            f"回滚 {action_totals.get('rolled_back', 0)} 条",
        ])
        lines = [
            "📊 知识审核日报",
            f"统计日期：{report['date']}",
            "",
            f"今日共审核 {total} 条｜参与审核 {len(ranked)} 人",
            "｜".join(action_summary),
            f"新增 {new_total} 条｜历史共审核 {history_total} 条",
            "",
            "━━━━━━━━━━━━━━",
            "🏆 审核排行榜",
            "━━━━━━━━━━━━━━",
        ]
        if not ranked:
            lines.append("暂无审核记录")
        for index, (_account, actions, account_total, display_name) in enumerate(ranked, start=1):
            rank = {1: "🥇", 2: "🥈", 3: "🥉"}.get(index, f"{index}.")
            lines.append(f"{rank} {display_name}：审核 {account_total} 条")
            detail = " · ".join(
                f"{ACTION_LABELS.get(action, action)} {int(count or 0)} 条"
                for action, count in self._ordered_actions(actions)
            )
            if detail:
                lines.append(f"   {detail}")
        lines.extend([
            "",
            "数据口径：真实会话",
            f"统计时区：{self.settings.knowledge_broadcast_timezone}",
            "模拟测试数据不计入日报",
        ])
        return "\n".join(lines)

    @staticmethod
    def _ordered_actions(actions: dict) -> list[tuple[str, int]]:
        known = [(action, int(actions.get(action) or 0)) for action in ACTION_LABELS if action in actions]
        unknown = sorted(
            (str(action), int(count or 0))
            for action, count in actions.items()
            if action not in ACTION_LABELS
        )
        return known + unknown

    @classmethod
    def _rank_accounts(cls, accounts: dict, names: dict[str, str]) -> list[tuple[str, dict, int, str]]:
        ranked = []
        for account, actions in accounts.items():
            normalized = actions if isinstance(actions, dict) else {}
            total = sum(int(count or 0) for count in normalized.values())
            account_key = str(account)
            display_name = names.get(account_key, account_key)
            ranked.append((account_key, normalized, total, display_name))
        return sorted(ranked, key=lambda item: (-item[2], item[3], item[0]))

    def _names(self) -> dict[str, str]:
        try:
            raw = json.loads(str(self.settings.knowledge_broadcast_names_json or "{}"))
        except (TypeError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        result: dict[str, str] = {}
        for account, value in raw.items():
            if isinstance(value, str):
                name = value.strip()
            elif isinstance(value, dict):
                name = str(value.get("name") or account).strip()
            else:
                continue
            if name:
                result[str(account)] = name
        return result

    def _report_window(self, report_date: date) -> tuple[datetime, datetime]:
        zone = self._zone()
        start = datetime.combine(report_date, time.min, tzinfo=zone)
        end = datetime.combine(report_date + timedelta(days=1), time.min, tzinfo=zone)
        return start, end

    def review_report(self, report_date: date) -> dict:
        if self.report_provider:
            return self.report_provider(report_date)
        start, end = self._report_window(report_date)
        with psycopg.connect(self.settings.database_url, row_factory=dict_row) as conn:
            rows = conn.execute(
                """SELECT e.account_id, e.action, COUNT(*)::int AS count
                   FROM knowledge_review_events e
                   LEFT JOIN knowledge_candidates c ON c.candidate_id=e.candidate_id
                   LEFT JOIN knowledge_gaps g ON g.gap_id=c.gap_id
                   WHERE e.occurred_at >= %s AND e.occurred_at < %s
                     AND COALESCE(g.conversation_type, e.conversation_type, 'real') <> 'simulation'
                   GROUP BY e.account_id, e.action ORDER BY e.account_id, e.action""",
                (start, end),
            ).fetchall()
            history_row = conn.execute(
                """SELECT COUNT(*)::int AS count
                   FROM knowledge_review_events e
                   LEFT JOIN knowledge_candidates c ON c.candidate_id=e.candidate_id
                   LEFT JOIN knowledge_gaps g ON g.gap_id=c.gap_id
                   WHERE e.occurred_at < %s
                     AND COALESCE(g.conversation_type, e.conversation_type, 'real') <> 'simulation'""",
                (end,),
            ).fetchone()
        grouped = {}
        for row in rows:
            grouped.setdefault(str(row["account_id"] or "未命名审核人"), {})[str(row["action"])] = int(row["count"])
        daily_total = sum(sum(x.values()) for x in grouped.values())
        return {
            "date": report_date.isoformat(),
            "accounts": grouped,
            "total": daily_total,
            "new_total": daily_total,
            "history_total": int(history_row["count"] if history_row else 0),
        }

    def send(self, report_date: date | None = None, *, force: bool = False) -> dict:
        if self.config:
            worker, values = self._configured()
            return worker._send_configured(report_date, force=force, values=values)
        return self._send_configured(report_date, force=force)

    def _send_configured(self, report_date=None, *, force=False, values=None) -> dict:
        if not self.settings.knowledge_broadcast_enabled:
            return {"sent": False, "reason": "disabled"}
        values = values or {"delivery_mode": "webhook", "send_empty": True}
        webhook = str(self.settings.knowledge_broadcast_webhook or "").strip()
        if values["delivery_mode"] == "webhook" and not webhook:
            return {"sent": False, "reason": "webhook_not_configured"}
        report_date = report_date or (datetime.now(self._zone()).date() - timedelta(days=1))
        report = self.review_report(report_date)
        if not values["send_empty"] and not report.get("total"):
            return {"sent": False, "reason": "empty_report", "date": report_date.isoformat()}
        text = self.build_text(report)
        callback = (
            lambda: BroadcastFeishuClient(self.settings).send(values["chat_id"], text, report)
        ) if values["delivery_mode"] == "group" else lambda: self._post(webhook, text, report, force)
        return self._send_once(
            report_date,
            callback,
            force=force,
        )

    def _send_once(self, report_date: date, callback, *, force: bool = False):
        # A PostgreSQL advisory lock prevents duplicate sends across workers.
        lock_key = int(report_date.strftime("%Y%m%d"))
        with psycopg.connect(self.settings.database_url) as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
            try:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS knowledge_broadcast_runs (
                           report_date DATE PRIMARY KEY, sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), payload JSONB NOT NULL DEFAULT '{}'::jsonb
                       )"""
                )
                sent = conn.execute(
                    "SELECT 1 FROM knowledge_broadcast_runs WHERE report_date=%s", (report_date,)
                ).fetchone()
                if sent and not force:
                    return {"sent": False, "reason": "already_sent", "date": report_date.isoformat()}
                result = callback()
                conn.execute(
                    """INSERT INTO knowledge_broadcast_runs(report_date, payload)
                       VALUES (%s,%s::jsonb)
                       ON CONFLICT (report_date) DO UPDATE
                       SET sent_at=NOW(), payload=excluded.payload""",
                    (report_date, Jsonb(result["report"])),
                )
                conn.commit()
                return result
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
                conn.commit()

    @staticmethod
    def _post(webhook: str, text: str, report: dict, force: bool):
        response = httpx.post(webhook, json={"msg_type": "text", "content": {"text": text}}, timeout=15)
        response.raise_for_status()
        payload = response.json()
        if payload.get("code", 0) not in (0, None) or payload.get("StatusCode", 0) not in (0, None):
            raise RuntimeError("Feishu webhook rejected broadcast")
        return {"sent": True, "date": report["date"], "report": report, "text": text}

    def should_run(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(self._zone())
        try:
            hour, minute = (int(part) for part in str(self.settings.knowledge_broadcast_time).split(":", 1))
            scheduled = time(hour=hour, minute=minute)
        except (ValueError, TypeError) as exc:
            raise ValueError("KNOWLEDGE_BROADCAST_TIME must use HH:MM") from exc
        return now.hour == scheduled.hour and now.minute == scheduled.minute

    def run_loop(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(max(5, int(self.settings.knowledge_broadcast_poll_seconds))):
            try:
                worker, values = self._configured() if self.config else (self, None)
                if worker.settings.knowledge_broadcast_enabled and worker.should_run():
                    worker._send_configured(values=values)
            except Exception as exc:
                # Never log URLs or response bodies containing credentials.
                print(f"knowledge broadcast failed ({type(exc).__name__})")

    def _start_scheduler(self) -> None:
        with self._scheduler_lock:
            if self._scheduler_started:
                return
            self._scheduler_started = True
        threading.Thread(
            target=self.run_loop,
            args=(self._stop_event,),
            name="knowledge-broadcast",
            daemon=True,
        ).start()
