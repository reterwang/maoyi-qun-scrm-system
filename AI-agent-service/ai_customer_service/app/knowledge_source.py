"""Persist business-scoped answer-source selection without changing source ACLs."""

from typing import Any

import psycopg
from psycopg.rows import dict_row

from .business_policy import BusinessPolicies
from .config import Settings
from .knowledge_versions import KnowledgeVersions


SOURCE_SQL = """
CREATE TABLE IF NOT EXISTS knowledge_source_selection (
    business_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('legacy','weknora','hybrid')),
    updated_by_account TEXT NOT NULL,
    updated_by_binding TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class KnowledgeSourceSelection:
    """Choose among server-authorized providers; never accept client KB IDs."""

    MODES = {"legacy", "weknora", "hybrid"}

    def __init__(self, settings: Settings):
        self.settings = settings

    def mode(self, business_id: str) -> str:
        """Read on each search so switching works across Runtime processes."""
        with psycopg.connect(self.settings.database_url) as conn:
            row = conn.execute("SELECT mode FROM knowledge_source_selection WHERE business_id=%s", (business_id,)).fetchone()
        return row[0] if row else "hybrid"

    @staticmethod
    def unavailable_snapshot(reason: str = "账号尚未授权知识业务组") -> dict[str, Any]:
        """Keep source controls visible while withholding unavailable providers."""
        return {
            "business_id": "未配置",
            "mode": "",
            "can_switch": False,
            "scope": "unassigned",
            "options": [
                {"mode": "legacy", "label": "旧知识库", "ready": False, "reason": reason},
                {"mode": "weknora", "label": "WeKnora", "ready": False, "reason": reason},
                {"mode": "hybrid", "label": "双库过渡", "ready": False, "reason": reason},
            ],
            "readiness_is_health_check": False,
        }

    def snapshot(self, account_id: str, binding_id: str) -> dict[str, Any]:
        """Expose only this business's selection and configuration readiness."""
        policy = BusinessPolicies(self.settings).resolve(account_id, binding_id)
        active = KnowledgeVersions(self.settings).active_snapshot(policy.business_id)
        weknora_ready = bool(self.settings.weknora_enabled and policy.enabled and self.settings.weknora_api_key
                             and active["versions"] and active["knowledge_base_ids"] == [policy.knowledge_base_id])
        legacy_ready = bool(policy.legacy_enabled and policy.legacy_document_ids
                            and (self.settings.rag_mock_mode or self.settings.rag_token))
        return {"business_id": policy.business_id, "mode": self.mode(policy.business_id),
                "can_switch": policy.can_publish(account_id, binding_id),
                "scope": "business", "options": [
                    {"mode": "legacy", "label": "旧知识库", "ready": legacy_ready,
                     "reason": "" if legacy_ready else "旧库业务授权或检索凭据未配置"},
                    {"mode": "weknora", "label": "WeKnora", "ready": weknora_ready,
                     "reason": "" if weknora_ready else "WeKnora 未启用、未配置或尚无已验证生效知识"},
                    {"mode": "hybrid", "label": "双库过渡", "ready": legacy_ready and weknora_ready,
                     "reason": "" if legacy_ready and weknora_ready else "需两个知识源均就绪"},
                ], "readiness_is_health_check": False}

    def update(self, mode: str, account_id: str, binding_id: str) -> dict[str, Any]:
        """Persist an authorized switch; in-flight answers may retain old evidence."""
        policy = BusinessPolicies(self.settings).resolve(account_id, binding_id)
        if not policy.can_publish(account_id, binding_id):
            raise PermissionError("只有本业务发布管理员可以切换知识源")
        if mode not in self.MODES:
            raise ValueError("未知知识源")
        current = self.snapshot(account_id, binding_id)
        if not next(option["ready"] for option in current["options"] if option["mode"] == mode):
            raise ValueError("目标知识源未就绪，请先完成配置与知识验证")
        with psycopg.connect(self.settings.database_url) as conn:
            conn.execute("""INSERT INTO knowledge_source_selection(business_id,mode,updated_by_account,updated_by_binding)
                         VALUES(%s,%s,%s,%s) ON CONFLICT (business_id) DO UPDATE SET
                         mode=excluded.mode,updated_by_account=excluded.updated_by_account,
                         updated_by_binding=excluded.updated_by_binding,updated_at=NOW()""",
                         (policy.business_id, mode, account_id, binding_id))
        return self.snapshot(account_id, binding_id)
