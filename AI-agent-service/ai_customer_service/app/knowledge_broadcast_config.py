"""Shared, non-secret settings for the Runtime-wide daily report."""

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


SETTINGS_SQL = """
CREATE TABLE IF NOT EXISTS knowledge_broadcast_settings (
    singleton_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),
    config JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_by_account TEXT NOT NULL DEFAULT '',
    updated_by_binding TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class KnowledgeBroadcastConfig:
    def __init__(self, settings):
        self.settings = settings

    def initialize(self) -> None:
        with psycopg.connect(self.settings.database_url) as conn:
            conn.execute(SETTINGS_SQL)
            conn.commit()

    def defaults(self) -> dict:
        return {
            "enabled": self.settings.knowledge_broadcast_enabled,
            "delivery_mode": "webhook",
            "chat_id": "",
            "chat_name": "",
            "time": self.settings.knowledge_broadcast_time,
            "timezone": self.settings.knowledge_broadcast_timezone,
            "send_empty": True,
        }

    def snapshot(self) -> dict:
        # Read shared state on each operation, so all workers see saved changes.
        with psycopg.connect(self.settings.database_url, row_factory=dict_row) as conn:
            row = conn.execute(
                "SELECT config FROM knowledge_broadcast_settings WHERE singleton_id=1"
            ).fetchone()
        values = self.defaults()
        if row:
            values.update(row["config"])
        return {
            **values,
            "scope": "runtime_global",
            "app_configured": bool(self.settings.knowledge_broadcast_app_id and self.settings.knowledge_broadcast_app_secret),
            "webhook_configured": bool(self.settings.knowledge_broadcast_webhook),
        }

    @staticmethod
    def normalize(values: dict) -> dict:
        mode = values.get("delivery_mode")
        if mode not in {"group", "webhook"}:
            raise ValueError("请选择群聊或原 Webhook 播报方式")
        clock = str(values.get("time", ""))
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
            raise ValueError("播报时间必须为 HH:MM")
        zone = str(values.get("timezone", "")).strip()
        try:
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("请选择有效的时区") from None
        chat_id = str(values.get("chat_id", "")).strip()
        if chat_id and not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,128}", chat_id):
            raise ValueError("群聊 ID 无效")
        if mode == "group" and values.get("enabled") and not chat_id:
            raise ValueError("请选择播报群聊")
        if type(values.get("enabled")) is not bool or type(values.get("send_empty")) is not bool:
            raise ValueError("播报开关必须为布尔值")
        return {
            "enabled": values["enabled"], "delivery_mode": mode,
            "chat_id": chat_id, "chat_name": str(values.get("chat_name", ""))[:200],
            "time": clock, "timezone": zone, "send_empty": values["send_empty"],
        }

    def update(self, values: dict, account_id: str, binding_id: str) -> dict:
        normalized = self.normalize(values)
        with psycopg.connect(self.settings.database_url) as conn:
            conn.execute(
                """INSERT INTO knowledge_broadcast_settings
                   (singleton_id, config, updated_by_account, updated_by_binding)
                   VALUES (1,%s,%s,%s) ON CONFLICT (singleton_id) DO UPDATE SET
                   config=excluded.config, updated_by_account=excluded.updated_by_account,
                   updated_by_binding=excluded.updated_by_binding, updated_at=NOW()""",
                (Jsonb(normalized), str(account_id or ""), str(binding_id or "")),
            )
            conn.commit()
        return self.snapshot()
