"""Scope-aware retrieval without comparing unrelated providers' raw scores."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from time import perf_counter
from typing import Any

from .business_policy import BusinessPolicies
from .config import Settings
from .knowledge_versions import KnowledgeVersions
from .knowledge_source import KnowledgeSourceSelection
from .rag_service import RagService
from .weknora_client import WeKnoraClient


class KnowledgeRetrieval:
    def __init__(self, settings: Settings, legacy: RagService):
        self.settings = settings
        self.legacy = legacy
        self.policies = BusinessPolicies(settings)
        self.versions = KnowledgeVersions(settings)
        self.sources = KnowledgeSourceSelection(settings)
        self.weknora = WeKnoraClient(settings)

    def search(self, query: str, identity: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        policy = self.policies.resolve(identity.get("account_id", ""), identity.get("binding_id", ""))
        mode = self.sources.mode(policy.business_id)
        # Read suppressions even when the pilot is disabled: never revive obsolete rules.
        snapshot = self.versions.active_snapshot(policy.business_id)
        suppressed = set(snapshot["suppressed_legacy_ids"])
        by_remote = snapshot["versions"] if self.settings.weknora_enabled and policy.enabled else {}
        if snapshot["knowledge_base_ids"] and snapshot["knowledge_base_ids"] != [policy.knowledge_base_id]:
            raise RuntimeError("active knowledge base mapping changed; review configuration")
        tasks = {}
        results = {}
        diagnostics = {"business_id": policy.business_id, "source_mode": mode, "backends": {}, "degraded": False}
        if (mode == "weknora" and not by_remote) or (mode == "legacy" and not policy.legacy_enabled):
            return [], {**diagnostics, "degraded": True, "error": "selected_source_not_ready"}

        def run(call):
            start = perf_counter()
            try:
                return call(), {"ok": True, "latency_ms": int((perf_counter() - start) * 1000)}
            except Exception:
                # Provider bodies/URLs can contain sensitive values; expose a stable code only.
                return [], {"ok": False, "error": "retrieval_unavailable", "latency_ms": int((perf_counter() - start) * 1000)}

        with ThreadPoolExecutor(max_workers=2) as pool:
            if policy.legacy_enabled and mode in {"legacy", "hybrid"}:
                tasks[pool.submit(run, lambda: self.legacy.search(query))] = "legacy"
            if by_remote and mode in {"weknora", "hybrid"}:
                tasks[pool.submit(run, lambda: self.weknora.search(policy.knowledge_base_id, query, list(by_remote)))] = "weknora"
            for future in as_completed(tasks):
                backend = tasks[future]
                documents, status = future.result()
                status["result_count"] = len(documents)
                diagnostics["backends"][backend] = status
                diagnostics["degraded"] |= not status["ok"]
                results[backend] = documents
        fused = {}
        for backend in ("legacy", "weknora"):
            seen = set()
            for rank, item in enumerate(results.get(backend, []), 1):
                doc = str(item.get("document_id") or "")
                if backend == "legacy" and (doc in suppressed or doc not in policy.legacy_document_ids):
                    continue
                if backend == "weknora" and doc not in by_remote:
                    continue
                key = (backend, doc, item.get("chunk_id") or item.get("content"))
                if key in seen:
                    continue
                seen.add(key)
                row = {**item, "backend": backend, "business_id": policy.business_id,
                       "provider_score": item.get("score"), "score": 1.0 / (60 + rank)}
                if backend == "weknora":
                    row.update(version=by_remote[doc], knowledge_id=snapshot.get("managed_knowledge_ids", {}).get(doc))
                fused[key] = row
        return sorted(fused.values(), key=lambda r: (-r["score"], r["backend"], r["document_id"]))[:20], diagnostics
