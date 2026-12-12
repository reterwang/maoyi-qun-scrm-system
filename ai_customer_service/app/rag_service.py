import time
from typing import Any

import httpx

from .config import Settings
from .mcp_retrieval import McpRetrieval


class RagService:
    def __init__(self, settings: Settings):
        self.settings = settings

    def search(self, query: str) -> list[dict[str, Any]]:
        if self.settings.rag_mock_mode:
            return [
                {
                    "document_id": "mock-document",
                    "chunk_id": "mock-chunk",
                    "content": f"用于本地链路验证的模拟知识：{query}",
                    "score": 1.0,
                    "source": "mock",
                    "version": "mock-v1",
                    "status": "effective",
                }
            ]
        if self.settings.rag_backend == "mcp":
            return McpRetrieval(self.settings).search(query)
        if not self.settings.rag_token:
            raise RuntimeError("RAG_TOKEN is not configured")
        last_error: Exception | None = None
        for attempt in range(max(1, self.settings.rag_max_retries + 1)):
            try:
                with httpx.Client(trust_env=not self.settings.rag_bypass_proxy) as client:
                    response = client.post(
                        self.settings.rag_api_url,
                        headers={"Content-Type": "application/json", "token": self.settings.rag_token},
                        json={"query": query},
                        timeout=self.settings.rag_timeout_seconds,
                    )
                response.raise_for_status()
                return self._normalize(response.json())
            except Exception as exc:
                last_error = exc
                if attempt < self.settings.rag_max_retries:
                    time.sleep(min(1.0 * (attempt + 1), 2.0))
        raise RuntimeError(f"RAG request failed: {last_error}")

    def read_images(self, documents: list[dict[str, Any]]) -> None:
        if self.settings.rag_backend == "mcp" and not self.settings.rag_mock_mode:
            McpRetrieval(self.settings).read_images(documents)

    @classmethod
    def _normalize(cls, payload: Any) -> list[dict[str, Any]]:
        current = payload
        if isinstance(current, dict):
            for key in ("respData", "data"):
                if key in current and current[key] not in (None, ""):
                    current = current[key]
                    break
        if isinstance(current, dict):
            for key in ("documents", "results", "records", "chunks", "retriever_resources"):
                if isinstance(current.get(key), list):
                    current = current[key]
                    break
            else:
                current = [current]
        elif isinstance(current, str):
            current = [{"content": current}]
        if not isinstance(current, list):
            return []

        documents = []
        for index, item in enumerate(current):
            if isinstance(item, str):
                item = {"content": item}
            if not isinstance(item, dict):
                continue
            content = cls._first(item, "content", "page_content", "text", "document", "answer", "result")
            if not content:
                continue
            documents.append(
                {
                    "document_id": cls._first(item, "document_id", "documentId", "doc_id", "id") or f"document-{index + 1}",
                    "chunk_id": cls._first(item, "chunk_id", "chunkId", "segment_id"),
                    "content": str(content),
                    "score": cls._float(cls._first(item, "score", "relevance_score", "similarity")),
                    "source": cls._first(item, "source", "document_name", "title"),
                    "version": cls._first(item, "version", "document_version"),
                    "status": cls._first(item, "status") or "unknown",
                }
            )
        return documents

    @staticmethod
    def _first(item: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if item.get(key) not in (None, ""):
                return item[key]
        return None

    @staticmethod
    def _float(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
