"""Explicit account memberships and allowed legacy sources, configured by operators."""

import json
import re
from dataclasses import dataclass

from .config import Settings


@dataclass(frozen=True)
class BusinessPolicy:
    business_id: str
    knowledge_base_id: str
    members: tuple[tuple[str, str], ...]
    publishers: tuple[tuple[str, str], ...]
    legacy_enabled: bool = False
    enabled: bool = True
    legacy_document_ids: tuple[str, ...] = ()

    def can_publish(self, account_id: str, binding_id: str) -> bool:
        return (account_id, binding_id) in self.publishers


class BusinessPolicies:
    def __init__(self, settings: Settings):
        values = json.loads(settings.knowledge_business_groups_json)
        if not isinstance(values, list):
            raise ValueError("business groups must be a list")
        self.groups = []
        identities = set()
        businesses = set()
        for value in values:
            if not isinstance(value, dict):
                raise ValueError("business group must be an object")
            business_id = value.get("business_id", "")
            if not isinstance(business_id, str):
                raise ValueError("business ID must be a string")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", business_id) or business_id in businesses:
                raise ValueError("invalid or duplicate business ID")
            businesses.add(business_id)
            def memberships(key):
                entries = value.get(key, [])
                if not isinstance(entries, list) or any(not isinstance(m, dict) or not isinstance(m.get("account_id"), str) or not isinstance(m.get("binding_id"), str) for m in entries):
                    raise ValueError("memberships require account and binding strings")
                result = tuple((m["account_id"].strip(), m["binding_id"].strip()) for m in entries)
                if any(not a or not b for a, b in result):
                    raise ValueError("empty membership")
                if len(set(result)) != len(result):
                    raise ValueError("duplicate membership")
                return result
            members = memberships("members")
            publishers = memberships("publishers")
            if not set(publishers).issubset(members) or identities.intersection(members):
                raise ValueError("publishers must be members; memberships must be unique")
            identities.update(members)
            kb_id = value.get("knowledge_base_id", "")
            if not isinstance(kb_id, str):
                raise ValueError("knowledge base ID must be a string")
            kb_id = kb_id.strip()
            if not kb_id:
                raise ValueError("knowledge base ID required")
            if any(type(value.get(k, False)) is not bool for k in ("legacy_enabled", "enabled")):
                raise ValueError("business flags must be booleans")
            legacy_ids = value.get("legacy_document_ids", [])
            if not isinstance(legacy_ids, list) or any(not isinstance(item, str) or not item.strip() or item == "*" for item in legacy_ids):
                raise ValueError("legacy document allowlist must contain explicit IDs")
            if value.get("legacy_enabled") and not legacy_ids:
                raise ValueError("legacy retrieval requires an explicit document allowlist")
            self.groups.append(BusinessPolicy(business_id, kb_id, members, publishers,
                                               value.get("legacy_enabled", False), value.get("enabled", False), tuple(legacy_ids)))

    def resolve(self, account_id: str, binding_id: str) -> BusinessPolicy:
        for group in self.groups:
            if (account_id, binding_id) in group.members:
                return group
        raise PermissionError("account has no knowledge business authorization")
