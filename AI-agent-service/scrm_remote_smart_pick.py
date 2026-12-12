"""Fail-closed client for the standalone tiaohuoai recommendation service."""
from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable


USER_CONFIG = {
    "timeout_seconds": 15,
    "poll_seconds": 2,
    "max_poll_attempts": 20,
}


class RemoteSmartPickError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


@dataclass
class RemoteSmartPickAdapter:
    base_url: str
    client_id: str
    api_key: str
    account_id: str
    binding_id: str
    request: Callable[..., Any] | None = None
    timeout_seconds: int = USER_CONFIG["timeout_seconds"]
    poll_seconds: float = USER_CONFIG["poll_seconds"]
    max_poll_attempts: int = USER_CONFIG["max_poll_attempts"]

    def __post_init__(self) -> None:
        self.base_url = str(self.base_url or "").strip().rstrip("/")
        self.client_id = str(self.client_id or "").strip()
        self.api_key = str(self.api_key or "").strip()
        self.account_id = str(self.account_id or "").strip()
        self.binding_id = str(self.binding_id or "").strip()
        if not self.base_url or not self.client_id or not self.api_key or not self.account_id or not self.binding_id:
            raise RemoteSmartPickError("remote_smart_pick_configuration_incomplete")
        if not self.base_url.startswith(("http://", "https://")):
            raise RemoteSmartPickError("remote_smart_pick_url_invalid")

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json", "Accept": "application/json"}

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        if self.request:
            result = self.request(method, self.base_url + path, self._headers, payload, self.timeout_seconds)
            if not isinstance(result, dict):
                raise RemoteSmartPickError("remote_smart_pick_invalid_response")
            return result
        request = urllib.request.Request(self.base_url + path, data=payload, headers=self._headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read(2 * 1024 * 1024)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RemoteSmartPickError("remote_smart_pick_network_error") from exc
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteSmartPickError("remote_smart_pick_invalid_response") from exc
        if not isinstance(result, dict):
            raise RemoteSmartPickError("remote_smart_pick_invalid_response")
        return result

    def health(self) -> dict[str, Any]:
        return self._call("GET", "/health")

    def customer_activity(self, customer_ref: str) -> dict[str, Any]:
        query = urllib.parse.urlencode({"account_id": self.account_id, "binding_id": self.binding_id})
        return self._call("GET", "/api/v1/pick/customers/" + urllib.parse.quote(customer_ref, safe="") + "/activity?" + query)

    def submit_cycle(self, customers: list[dict[str, str]], *, mode: str, request_id: str | None = None) -> dict[str, Any]:
        if mode not in {"shadow", "live"}:
            raise RemoteSmartPickError("remote_smart_pick_mode_invalid")
        if not customers or len(customers) > 20:
            raise RemoteSmartPickError("remote_smart_pick_customer_limit")
        response = self._call("POST", "/api/v1/pick/cycles", {
            "request_id": request_id or f"scrm-{uuid.uuid4().hex}",
            "account_id": self.account_id,
            "binding_id": self.binding_id,
            "mode": mode,
            "customers": customers,
        })
        if not response.get("cycle_id"):
            raise RemoteSmartPickError("remote_smart_pick_cycle_missing")
        return response

    def wait_cycle(self, cycle_id: str) -> dict[str, Any]:
        for _ in range(max(1, int(self.max_poll_attempts))):
            result = self._call("GET", f"/api/v1/pick/cycles/{cycle_id}")
            if result.get("status") in {"completed", "partial", "failed", "expired"}:
                return result
            time.sleep(max(0.1, float(self.poll_seconds)))
        raise RemoteSmartPickError("remote_smart_pick_poll_timeout")

    def get_cycle(self, cycle_id: str) -> dict[str, Any]:
        """Poll once; the durable SCRM queue schedules retries across restarts."""
        if not cycle_id or not all(c.isalnum() or c in "-_" for c in cycle_id):
            raise RemoteSmartPickError("remote_smart_pick_cycle_invalid")
        return self._call("GET", f"/api/v1/pick/cycles/{cycle_id}")

    def verify_items(self, decision_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self._call("POST", "/api/v1/pick/items/verify", {
            "account_id": self.account_id,
            "binding_id": self.binding_id,
            "decision_id": decision_id,
            "items": [{"item_id": item["item_id"], "price": item["facts"]["price"], "stock": item["facts"]["stock"]} for item in items],
        })

    def send_feedback(
        self,
        decision_id: str,
        event_type: str,
        *,
        event_id: str | None = None,
        message: str | None = None,
        message_hash: str | None = None,
        occurred_at: datetime | None = None,
        exposed_item_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._call("POST", "/api/v1/pick/feedback", {
            "event_id": event_id or f"scrm-feedback-{uuid.uuid4().hex}",
            "account_id": self.account_id,
            "binding_id": self.binding_id,
            "decision_id": decision_id,
            "event_type": event_type,
            "occurred_at": (occurred_at or datetime.now(timezone.utc)).isoformat(),
            "message": message,
            "message_hash": message_hash,
            "exposed_item_ids": exposed_item_ids,
        })

    def download_asset(self, token: str, *, max_bytes: int = 5 * 1024 * 1024) -> tuple[bytes, str]:
        token = str(token or "").strip()
        if not token or "/" in token or "\\" in token:
            raise RemoteSmartPickError("remote_smart_pick_asset_token_invalid")
        request = urllib.request.Request(
            self.base_url + "/api/v1/pick/assets/" + token,
            headers={"Authorization": f"Bearer {self.api_key}", "Accept": "image/png,image/jpeg,image/webp"},
            method="GET",
        )
        try:
            with urllib.request.build_opener(_NoRedirect).open(request, timeout=self.timeout_seconds) as response:
                mime = str(response.headers.get_content_type() or "").lower()
                raw = response.read(max_bytes + 1)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RemoteSmartPickError("remote_smart_pick_asset_download_failed") from exc
        if mime not in {"image/png", "image/jpeg", "image/webp"} or len(raw) > max_bytes:
            raise RemoteSmartPickError("remote_smart_pick_asset_invalid")
        return raw, mime


def customer_ref_hash(customer_ref: str) -> str:
    return hashlib.sha256(str(customer_ref).encode("utf-8")).hexdigest()
