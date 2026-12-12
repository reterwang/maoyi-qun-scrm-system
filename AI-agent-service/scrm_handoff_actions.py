"""Binding-scoped bridge for Feishu handoff card actions."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable


class HandoffActionBridge:
    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str],
        binding_id: str,
        *,
        timeout_seconds: int = 10,
        transport: Callable[[str, str, dict[str, Any] | None, str], dict[str, Any]] | None = None,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.token_provider = token_provider
        self.binding_id = str(binding_id or "").strip()
        self.timeout_seconds = max(3, int(timeout_seconds))
        self.transport = transport

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.binding_id and self.token_provider())

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        token = str(self.token_provider() or "").strip()
        if not self.base_url or not self.binding_id or not token:
            raise RuntimeError("handoff action bridge is unavailable")
        if self.transport:
            return self.transport(method, path, payload, token)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                **({"Content-Type": "application/json; charset=utf-8"} if body is not None else {}),
            },
            method=method,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"handoff action bridge returned HTTP {exc.code}") from exc
        result = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(result, dict) or result.get("ok") is False:
            raise RuntimeError("handoff action bridge returned an invalid response")
        return result

    def register(self, notification_id: str) -> dict[str, Any]:
        return self._request("POST", "/api/handoff-notifications", {
            "notification_id": str(notification_id or "").strip(),
            "binding_id": self.binding_id,
        })

    def register_private(self, notification_id: str, allowed_open_ids: list[str]) -> dict[str, Any]:
        """Register an editable card with binding and operator scope."""
        return self._request("POST", "/api/handoff-notifications", {
            "notification_id": notification_id, "binding_id": self.binding_id,
            "action_type": "accept_private_notification_draft", "allowed_open_ids": allowed_open_ids,
        })

    def claim(self, limit: int = 10) -> list[dict[str, Any]]:
        result = self._request("POST", "/api/handoff-actions/claim", {
            "binding_id": self.binding_id,
            "limit": max(1, min(50, int(limit))),
        })
        return [item for item in result.get("items", []) if isinstance(item, dict)]

    def complete(self, action_id: str, status: str, error: str = "") -> dict[str, Any]:
        return self._request("POST", f"/api/handoff-actions/{action_id}/complete", {
            "binding_id": self.binding_id,
            "status": status,
            "error": str(error or "")[:500],
        })
