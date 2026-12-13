import threading
from typing import Any
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row

from .config import Settings
from .business_policy import BusinessPolicies


SETTINGS_SQL = """
CREATE TABLE IF NOT EXISTS knowledge_review_settings (
    singleton_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),
    publish_mode TEXT NOT NULL,
    rag_api_url TEXT NOT NULL,
    rag_upsert_url TEXT NOT NULL,
    rag_delete_url TEXT NOT NULL,
    rag_timeout_seconds DOUBLE PRECISION NOT NULL,
    verification_max_attempts INTEGER NOT NULL DEFAULT 5,
    verification_retry_seconds INTEGER NOT NULL DEFAULT 30,
    updated_by_account TEXT NOT NULL DEFAULT '',
    updated_by_binding TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class KnowledgeReviewConfig:
    """Own the effective knowledge-publishing configuration and readiness checks."""

    MODES = {"local_test", "remote_publish"}

    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.RLock()
        self.verification_max_attempts = 5
        self.verification_retry_seconds = 30

    def initialize(self) -> None:
        with psycopg.connect(self.settings.database_url, row_factory=dict_row) as conn:
            conn.execute(SETTINGS_SQL)
            row = conn.execute(
                "SELECT * FROM knowledge_review_settings WHERE singleton_id=1"
            ).fetchone()
            conn.commit()
        if row:
            self._apply(dict(row))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            mode = "local_test" if self.settings.local_knowledge_only else "remote_publish"
            readiness = self._readiness(mode)
            return {
                "weknora": {
                    "enabled": self.settings.weknora_enabled,
                    "configured": bool(self.settings.weknora_api_key),
                },
                "scope": "runtime_global",
                "remote_writes_enabled": self.settings.allow_remote_knowledge_writes,
                "publish_simulated": not self.settings.allow_remote_knowledge_writes,
                "publish_mode": mode,
                "rag_backend": self.settings.rag_backend,
                "rag_api_url": self.settings.rag_api_url,
                "rag_upsert_url": self.settings.rag_upsert_url,
                "rag_delete_url": self.settings.rag_delete_url,
                "rag_timeout_seconds": self.settings.rag_timeout_seconds,
                "verification_max_attempts": self.verification_max_attempts,
                "verification_retry_seconds": self.verification_retry_seconds,
                "credentials": {
                    "rag_search_token_configured": bool(self.settings.rag_token),
                    "rag_upload_token_configured": bool(self.settings.rag_upload_token),
                },
                "model": {
                    "mock_mode": bool(self.settings.model_mock_mode),
                    "configured": bool(self.settings.model_token) or bool(self.settings.model_mock_mode),
                    "name": self.settings.model_name,
                },
                "readiness": readiness,
            }

    def business_snapshot(self, account_id: str, binding_id: str) -> dict[str, Any]:
        """Expose the caller's publish destination without revealing credentials or other memberships."""
        result = self.snapshot()
        if not (self.settings.weknora_enabled or self.settings.knowledge_business_groups_json != "[]"):
            return result
        try:
            policy = BusinessPolicies(self.settings).resolve(account_id, binding_id)
            ready = self.settings.weknora_enabled and policy.enabled and policy.can_publish(account_id, binding_id) and bool(self.settings.weknora_api_key)
            result["business_id"] = policy.business_id
            result["weknora"].update(business_id=policy.business_id, can_publish=policy.can_publish(account_id, binding_id), pilot_enabled=policy.enabled)
            result["publish_mode"] = "remote_publish"
            result["readiness"] = {"ready": ready, "target": "weknora", "label": "WeKnora 共享知识", "blockers": [] if ready else ["WeKnora 试点、发布权限或凭据未就绪"]}
        except PermissionError:
            result["readiness"] = {"ready": False, "target": "weknora", "label": "WeKnora 共享知识", "blockers": ["账号尚未授权业务组"]}
        return result

    def update(
        self,
        values: dict[str, Any],
        account_id: str,
        binding_id: str,
    ) -> dict[str, Any]:
        normalized = self._normalize(values)
        with psycopg.connect(self.settings.database_url) as conn:
            conn.execute(
                """INSERT INTO knowledge_review_settings (
                       singleton_id, publish_mode, rag_api_url, rag_upsert_url,
                       rag_delete_url, rag_timeout_seconds, verification_max_attempts,
                       verification_retry_seconds, updated_by_account, updated_by_binding
                   ) VALUES (1,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (singleton_id) DO UPDATE SET
                       publish_mode=excluded.publish_mode,
                       rag_api_url=excluded.rag_api_url,
                       rag_upsert_url=excluded.rag_upsert_url,
                       rag_delete_url=excluded.rag_delete_url,
                       rag_timeout_seconds=excluded.rag_timeout_seconds,
                       verification_max_attempts=excluded.verification_max_attempts,
                       verification_retry_seconds=excluded.verification_retry_seconds,
                       updated_by_account=excluded.updated_by_account,
                       updated_by_binding=excluded.updated_by_binding,
                       updated_at=NOW()""",
                (
                    normalized["publish_mode"],
                    normalized["rag_api_url"],
                    normalized["rag_upsert_url"],
                    normalized["rag_delete_url"],
                    normalized["rag_timeout_seconds"],
                    normalized["verification_max_attempts"],
                    normalized["verification_retry_seconds"],
                    str(account_id or ""),
                    str(binding_id or ""),
                ),
            )
            conn.commit()
        self._apply(normalized)
        return self.snapshot()

    def require_publish_ready(self) -> dict[str, Any]:
        snapshot = self.snapshot()
        readiness = snapshot["readiness"]
        if not readiness["ready"]:
            raise RuntimeError("knowledge publishing is not ready: " + "; ".join(readiness["blockers"]))
        return {
            "publish_mode": snapshot["publish_mode"],
            "target": readiness["target"],
        }

    def retry_delay_seconds(self, attempts: int) -> int:
        with self._lock:
            exponent = max(0, min(int(attempts) - 1, 4))
            return min(self.verification_retry_seconds * (2**exponent), 3600)

    def _apply(self, values: dict[str, Any]) -> None:
        normalized = self._normalize(values)
        with self._lock:
            remote = normalized["publish_mode"] == "remote_publish"
            self.settings.local_knowledge_only = not remote
            if self.settings.rag_backend == "http":
                self.settings.rag_mock_mode = not remote
            self.settings.rag_api_url = normalized["rag_api_url"]
            self.settings.rag_upsert_url = normalized["rag_upsert_url"]
            self.settings.rag_delete_url = normalized["rag_delete_url"]
            self.settings.rag_timeout_seconds = normalized["rag_timeout_seconds"]
            self.verification_max_attempts = normalized["verification_max_attempts"]
            self.verification_retry_seconds = normalized["verification_retry_seconds"]

    def _normalize(self, values: dict[str, Any]) -> dict[str, Any]:
        mode = str(values.get("publish_mode") or "").strip()
        if mode not in self.MODES:
            mode = "local_test" if self.settings.local_knowledge_only else "remote_publish"
        result = {
            "publish_mode": mode,
            "rag_api_url": self._url(values.get("rag_api_url") or self.settings.rag_api_url, "RAG search URL"),
            "rag_upsert_url": self._url(values.get("rag_upsert_url") or self.settings.rag_upsert_url, "RAG publish URL"),
            "rag_delete_url": self._url(values.get("rag_delete_url") or self.settings.rag_delete_url, "RAG delete URL"),
            "rag_timeout_seconds": self._number(
                values.get("rag_timeout_seconds", self.settings.rag_timeout_seconds), 1, 120, "RAG timeout"
            ),
            "verification_max_attempts": int(
                self._number(values.get("verification_max_attempts", self.verification_max_attempts), 1, 10, "verification attempts")
            ),
            "verification_retry_seconds": int(
                self._number(values.get("verification_retry_seconds", self.verification_retry_seconds), 10, 3600, "verification retry interval")
            ),
        }
        return result

    def _readiness(self, mode: str) -> dict[str, Any]:
        if mode == "local_test":
            return {
                "ready": True,
                "target": "local_file",
                "label": "本地测试知识目录",
                "blockers": [],
            }
        blockers = []
        if self.settings.rag_mock_mode:
            blockers.append("RAG is still in mock mode")
        if not self.settings.rag_token:
            blockers.append("RAG search token is not configured")
        if not self.settings.rag_upload_token:
            blockers.append("RAG upload token is not configured")
        return {
            "ready": not blockers,
            "target": "remote_rag",
            "label": "远端正式知识库",
            "blockers": blockers,
        }

    @staticmethod
    def _url(value: Any, label: str) -> str:
        text = str(value or "").strip()
        parsed = urlparse(text)
        if len(text) > 500 or parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"{label} must be a valid HTTP(S) URL")
        if parsed.username or parsed.password:
            raise ValueError(f"{label} must not contain credentials")
        return text

    @staticmethod
    def _number(value: Any, minimum: float, maximum: float, label: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be a number") from exc
        if number < minimum or number > maximum:
            raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}")
        return number
