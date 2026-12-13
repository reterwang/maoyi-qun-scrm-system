"""Bounded WeKnora v0.8.3 API adapter for Runtime-managed knowledge only."""

import json
import math
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings


class WeKnoraClient:
    """Keep remote identities distinct and never expose upstream error bodies."""

    _MAX_LIST_PAGES = 20
    _PAGE_SIZE = 100

    def __init__(self, settings: Settings):
        self.settings = settings

    @staticmethod
    def _identifier(value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
            raise ValueError("Invalid WeKnora identifier")
        return value

    @classmethod
    def operation_marker(cls, operation_id: str) -> str:
        """Return the exact persisted marker used to reconcile uncertain creates."""
        return f"<!-- SCRM_OPERATION:{cls._identifier(operation_id)} -->"

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        base = self.settings.weknora_api_url.rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise RuntimeError("WeKnora endpoint configuration is invalid")
        if not self.settings.weknora_api_key:
            raise RuntimeError("WeKnora API key is not configured")
        seconds = self.settings.weknora_timeout_seconds
        if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or not 0 < seconds <= 60:
            raise RuntimeError("WeKnora timeout configuration is invalid")
        try:
            with httpx.Client(trust_env=False, follow_redirects=False) as client:
                response = client.request(
                    method, base + path,
                    headers={"X-API-Key": self.settings.weknora_api_key},
                    timeout=httpx.Timeout(seconds, connect=min(seconds, 5)),
                    **kwargs,
                )
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException:
            raise RuntimeError("WeKnora request timed out") from None
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"WeKnora request rejected (HTTP {exc.response.status_code})") from None
        except (httpx.RequestError, ValueError, TypeError):
            raise RuntimeError("WeKnora request failed") from None
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise RuntimeError("WeKnora returned an invalid or unsuccessful response")
        return payload

    @staticmethod
    def _data(payload: dict[str, Any]) -> dict[str, Any]:
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("WeKnora returned invalid knowledge metadata")
        return data

    def create(self, kb_id: str, title: str, content: str, operation_id: str) -> str:
        """Create one immutable Markdown version; never retry uncertain writes."""
        self.settings.require_remote_knowledge_writes()
        kb_id = self._identifier(kb_id)
        marker = self.operation_marker(operation_id)
        if not isinstance(title, str) or not title.strip() or not isinstance(content, str) or not content.strip():
            raise ValueError("Knowledge title and content are required")
        data = self._data(self._request(
            "POST", f"/knowledge-bases/{kb_id}/knowledge/manual",
            json={"title": title, "content": f"{content}\n\n{marker}\n", "status": "publish", "channel": "api"},
        ))
        remote_id = data.get("id")
        if data.get("knowledge_base_id") != kb_id:
            raise RuntimeError("WeKnora returned knowledge outside the requested scope")
        try:
            return self._identifier(remote_id)
        except ValueError:
            raise RuntimeError("WeKnora returned an invalid knowledge identity") from None

    def get(self, remote_id: str) -> dict[str, Any]:
        """Fetch parse status and metadata for a known remote identity."""
        remote_id = self._identifier(remote_id)
        data = self._data(self._request("GET", f"/knowledge/{remote_id}"))
        if data.get("id") != remote_id:
            raise RuntimeError("WeKnora returned a different knowledge identity")
        return data

    def search(self, kb_id: str, query: str, knowledge_ids: list[str]) -> list[dict[str, Any]]:
        """Search an explicit allowlist, post-filtering every remote result."""
        if not knowledge_ids:
            return []
        kb_id = self._identifier(kb_id)
        allowed = list(dict.fromkeys(self._identifier(value) for value in knowledge_ids))
        payload = self._request("POST", "/knowledge-search", json={
            "query": query, "knowledge_base_ids": [kb_id], "knowledge_ids": allowed, "match_count": 20,
        })
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise RuntimeError("WeKnora returned invalid search results")
        results = []
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("WeKnora returned invalid search results")
            if row.get("knowledge_base_id") != kb_id or row.get("knowledge_id") not in allowed:
                continue
            if not isinstance(row.get("content"), str) or not row["content"].strip():
                continue
            score = row.get("score")
            try:
                score = float(score)
                if not math.isfinite(score):
                    score = None
            except (TypeError, ValueError):
                score = None
            results.append({
                "document_id": row["knowledge_id"], "chunk_id": row.get("id"),
                "content": row["content"], "score": score,
                "source": row.get("knowledge_title") or row["knowledge_id"],
                "knowledge_base_id": kb_id, "backend": "weknora", "status": "effective",
                "version": None,
            })
        return results

    def find_operation(self, kb_id: str, operation_id: str) -> list[dict[str, Any]]:
        """Reconcile creates only after a complete bounded listing of the KB."""
        kb_id = self._identifier(kb_id)
        marker = self.operation_marker(operation_id)
        seen: set[str] = set()
        matches = []
        expected_total = None
        for page in range(1, self._MAX_LIST_PAGES + 1):
            payload = self._request("GET", f"/knowledge-bases/{kb_id}/knowledge", params={
                "page": page, "page_size": self._PAGE_SIZE,
            })
            rows, total = payload.get("data"), payload.get("total")
            if not isinstance(rows, list) or type(total) is not int or total < 0:
                raise RuntimeError("WeKnora reconciliation listing is incomplete")
            if expected_total is not None and total != expected_total:
                raise RuntimeError("WeKnora reconciliation listing changed")
            expected_total = total
            if total > self._MAX_LIST_PAGES * self._PAGE_SIZE:
                raise RuntimeError("WeKnora reconciliation listing exceeds the safe limit")
            for row in rows:
                if not isinstance(row, dict) or row.get("knowledge_base_id") != kb_id:
                    raise RuntimeError("WeKnora reconciliation scope is invalid")
                remote_id = row.get("id")
                if not isinstance(remote_id, str) or not remote_id or remote_id in seen:
                    raise RuntimeError("WeKnora reconciliation listing is inconsistent")
                seen.add(remote_id)
                if row.get("type") != "manual":
                    continue
                metadata = row.get("metadata")
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except ValueError:
                        raise RuntimeError("WeKnora reconciliation metadata is invalid") from None
                if not isinstance(metadata, dict) or not isinstance(metadata.get("content"), str):
                    raise RuntimeError("WeKnora reconciliation metadata is incomplete")
                if marker in metadata["content"].splitlines():
                    matches.append(row)
            if len(seen) == total:
                return matches
            if len(seen) > total or len(rows) < self._PAGE_SIZE:
                raise RuntimeError("WeKnora reconciliation listing is incomplete")
        raise RuntimeError("WeKnora reconciliation listing exceeds the safe limit")

    def delete(self, remote_id: str) -> dict[str, Any]:
        """Queue remote deletion; the response does not assert deletion completed."""
        self.settings.require_remote_knowledge_writes()
        remote_id = self._identifier(remote_id)
        data = self._data(self._request("DELETE", f"/knowledge/{remote_id}"))
        if not isinstance(data.get("task_id"), str) or not data["task_id"]:
            raise RuntimeError("WeKnora returned an invalid deletion task")
        return data
