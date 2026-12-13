"""Local callback fan-out for one V0 endpoint serving multiple SCRM bindings."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "listen_host": "127.0.0.1",
    "listen_port": 18079,
    "upstream_timeout_seconds": 10,
}
# ========================================================================


class SharedV0RoutingError(Exception):
    pass


class SharedV0CallbackRouter:
    def __init__(self, registry, weling_id: str, *, host=None, port=None, resync=None,
                 personal_weling_id=None, personal_resync=None):
        self.registry = registry
        self.weling_id = str(weling_id)
        self.host = str(host or USER_CONFIG["listen_host"])
        self.port = int(port or USER_CONFIG["listen_port"])
        # Called with no arguments when a Client ID matches no binding.  V0
        # re-assigns Client IDs on every re-login, so one refresh from the
        # live V0 directory is attempted before the callback is rejected.
        self.personal_weling_id = personal_weling_id
        self.personal_resync = personal_resync
        self.resync = resync
        self.server = None
        self.thread = None

    def _target_for_binding(self, binding: dict, path: str = "/wecom") -> str:
        instance = self.registry.get_scrm(binding["instance_id"])
        if not instance:
            raise SharedV0RoutingError(f"binding {binding['binding_id'][:8]} 缺少 SCRM 实例")
        # ``0.0.0.0`` is a bind-only address.  It must never be used as an
        # upstream destination even though SCRM listens on it for LAN access.
        target_host = str(instance["listen_host"])
        if target_host in ("0.0.0.0", "", "*"):
            target_host = "127.0.0.1"
        return f"http://{target_host}:{int(instance['listen_port'])}{path}"

    def resolve_target(self, payload: dict) -> str:
        try:
            client_id = str(int(payload.get("client")))
        except (AttributeError, TypeError, ValueError) as exc:
            raise SharedV0RoutingError("回调缺少有效的 Client ID") from exc
        binding = self.registry.binding_for_client(self.weling_id, client_id)
        if binding is None and self.resync is not None:
            try:
                self.resync()
            except Exception as exc:  # noqa: BLE001 - a failed refresh must not hide the routing error
                raise SharedV0RoutingError(
                    f"Client ID {client_id} 未匹配任何 binding，且刷新 V0 账号目录失败：{exc}"
                ) from exc
            binding = self.registry.binding_for_client(self.weling_id, client_id)
        if binding is None:
            raise SharedV0RoutingError(
                f"Client ID {client_id} 未匹配任何 active binding（V0 账号目录已刷新）"
            )
        return self._target_for_binding(binding)

    def resolve_personal_target(self, payload: dict) -> str:
        """Require session and stable identity to agree in the personal namespace."""
        client = payload.get("client")
        robot = payload.get("robot_id")
        if (not self.personal_weling_id or isinstance(client, bool)
                or not isinstance(client, (str, int)) or not str(client).isdigit()
                or int(client) < 1 or not isinstance(robot, str) or not robot.strip()):
            raise SharedV0RoutingError("个人微信回调缺少有效 client / robot_id")
        client_id = str(int(client))
        binding = self.registry.binding_for_client(self.personal_weling_id, client_id)
        if (binding is None or binding.get("weling_user_id") != robot) and self.personal_resync:
            try:
                self.personal_resync()
            except Exception as exc:
                raise SharedV0RoutingError("个人微信目录刷新失败") from exc
            binding = self.registry.binding_for_client(self.personal_weling_id, client_id)
        if binding is None or binding.get("weling_user_id") != robot:
            raise SharedV0RoutingError("个人微信会话与绑定账号不匹配")
        return self._target_for_binding(binding, "/personal-wx/callback")

    def forward(self, raw: bytes, content_type="application/json", *, path="/wecom") -> tuple[int, bytes, str]:
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
            if isinstance(payload, str):
                payload = json.loads(payload)
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if not isinstance(payload, dict):
                raise SharedV0RoutingError("V0 回调必须是 JSON 对象")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SharedV0RoutingError("V0 回调不是有效 JSON") from exc
        target = self.resolve_personal_target(payload) if path == "/personal-wx/callback" else self.resolve_target(payload)
        request = urllib.request.Request(
            target, data=raw, method="POST", headers={"Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(request, timeout=float(USER_CONFIG["upstream_timeout_seconds"])) as response:
                status = getattr(response, "status", None)
                if not isinstance(status, int):
                    status = int(response.getcode() or 200)
                return status, response.read(), response.headers.get_content_type()
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read(), exc.headers.get_content_type()
        except OSError as exc:
            raise SharedV0RoutingError(f"目标 SCRM 不可连接：{target}") from exc

    def record_unrouted(self, raw: bytes, reason: str, *, path="/wecom") -> None:
        """Keep every rejected callback readable instead of dropping it."""
        try:
            body = raw.decode("utf-8-sig", errors="replace")
        except Exception:  # noqa: BLE001 - persisting the reason matters more than the body
            body = ""
        client_id = ""
        try:
            client_id = str(json.loads(body).get("client") or "")
        except (ValueError, AttributeError):
            pass
        try:
            self.registry.record_unrouted_callback(
                weling_id=(self.personal_weling_id if path == "/personal-wx/callback" else self.weling_id),
                client_id=client_id, reason=reason, payload=body,
            )
        except Exception:  # noqa: BLE001 - the router must answer V0 even if bookkeeping fails
            pass

    def start(self) -> dict:
        if self.server:
            return {"host": self.host, "port": self.server.server_address[1], "reused": True}
        router = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                path = self.path.split("?", 1)[0]
                if path not in {"/wecom", "/personal-wx/callback"}:
                    self.send_error(404)
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                try:
                    status, body, content_type = router.forward(raw, self.headers.get("Content-Type") or "application/json", path=path)
                except SharedV0RoutingError as exc:
                    router.record_unrouted(raw, str(exc), path=path)
                    status, body, content_type = 422, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                return

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, name="shared-v0-router", daemon=True)
        self.thread.start()
        return {"host": self.host, "port": self.server.server_address[1], "reused": False}

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread:
            self.thread.join(timeout=2)
            self.thread = None
