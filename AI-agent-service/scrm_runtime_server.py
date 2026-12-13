#!/usr/bin/env python
"""
SCRM Multi-Tenant Runtime Server

HTTP service wrapping MultiTenantRuntime for starting/stopping SCRM instances by binding_id.
"""
import argparse
import json
import sqlite3
import sys
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from instance_registry import InstanceRegistry
from scrm_multi_tenant_runtime import MultiTenantRuntime

# ============================================================================
# USER_CONFIG
# ============================================================================
DEFAULT_REGISTRY_PATH = Path.home() / ".scrm" / "registry.db"
DEFAULT_ALLOWED_ROOT = Path.home() / ".scrm" / "instances"
DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 18880


# ============================================================================
# Transport & Secret Resolver Adapters
# ============================================================================

class LocalTransport:
    """Transport that logs to stdout (dev mode)."""
    def send(self, context, payload):
        print(f"[Transport] Sending to binding {context.binding_id}: {payload}")
        return {"ok": True, "binding_id": context.binding_id}


class SecretResolver:
    """Returns a static secret for HMAC (dev mode)."""
    def __init__(self, secret="dev-secret"):
        self.secret = secret

    def __call__(self, binding):
        return self.secret


# ============================================================================
# HTTP Request Handler
# ============================================================================

class RuntimeHandler(BaseHTTPRequestHandler):
    """HTTP handler for runtime control endpoints."""

    def _send_json(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _send_error(self, status, message):
        self._send_json(status, {"error": message})

    def do_GET(self):
        """Health check and status endpoints."""
        if self.path == "/health":
            self._send_json(200, {"ok": True, "runtime": "scrm-multi-tenant"})
        elif self.path.startswith("/bindings"):
            # List all bindings
            try:
                conn = self.server.registry.connect()
                conn.row_factory = sqlite3.Row
                rows = conn.execute("""
                    SELECT b.binding_id, b.tenant_id, b.state,
                           s.listen_host, s.listen_port, s.base_dir
                    FROM bindings b
                    JOIN scrm_instances s ON s.instance_id = b.instance_id
                    ORDER BY b.created_at DESC
                """).fetchall()
                bindings = [dict(row) for row in rows]
                self._send_json(200, {"bindings": bindings})
            except Exception as e:
                self._send_error(500, str(e))
        else:
            self._send_error(404, "Not found")

    def do_POST(self):
        """Start/stop instance endpoints."""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8")
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._send_error(400, "Invalid JSON")
            return

        if self.path == "/start":
            self._handle_start(data)
        elif self.path == "/stop":
            self._handle_stop(data)
        elif self.path == "/dispatch":
            self._handle_dispatch(data)
        else:
            self._send_error(404, "Not found")

    def _handle_start(self, data):
        """
        POST /start
        {
          "principal_id": "...",
          "binding_id": "...",
          "command": ["python", "wecom_customer_service_demo.py"],
          "callback_url": "http://..."
        }
        """
        try:
            principal_id = data.get("principal_id")
            binding_id = data.get("binding_id")
            command = data.get("command")
            callback_url = data.get("callback_url", "")

            if not principal_id or not binding_id or not command:
                self._send_error(400, "Missing required fields: principal_id, binding_id, command")
                return

            result = self.server.runtime.start(
                principal_id,
                binding_id,
                command,
                callback_url=callback_url,
            )
            self._send_json(200, result)
        except Exception as e:
            self._send_error(500, str(e))

    def _handle_stop(self, data):
        """
        POST /stop
        {
          "principal_id": "...",
          "binding_id": "..."
        }
        """
        try:
            principal_id = data.get("principal_id")
            binding_id = data.get("binding_id")

            if not principal_id or not binding_id:
                self._send_error(400, "Missing required fields: principal_id, binding_id")
                return

            result = self.server.runtime.stop(principal_id, binding_id)
            self._send_json(200, result)
        except Exception as e:
            self._send_error(500, str(e))

    def _handle_dispatch(self, data):
        """
        POST /dispatch
        {
          "principal_id": "...",
          "binding_id": "...",
          "task_id": "..."
        }
        """
        try:
            principal_id = data.get("principal_id")
            binding_id = data.get("binding_id")
            task_id = data.get("task_id")

            if not principal_id or not binding_id or not task_id:
                self._send_error(400, "Missing required fields: principal_id, binding_id, task_id")
                return

            result = self.server.runtime.dispatch(principal_id, binding_id, task_id)
            self._send_json(200, result)
        except Exception as e:
            self._send_error(500, str(e))

    def log_message(self, format, *args):
        """Override to customize logging."""
        sys.stderr.write(f"[{self.log_date_time_string()}] {format % args}\n")


# ============================================================================
# HTTP Server
# ============================================================================

class RuntimeServer(HTTPServer):
    """HTTP server with injected runtime and registry."""
    def __init__(self, server_address, handler_class, registry, runtime):
        super().__init__(server_address, handler_class)
        self.registry = registry
        self.runtime = runtime


# ============================================================================
# CLI Entry Point
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description="SCRM Multi-Tenant Runtime Server")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH, help="Registry database path")
    parser.add_argument("--allowed-root", type=Path, default=DEFAULT_ALLOWED_ROOT, help="Allowed root for instances")
    parser.add_argument("--host", default=DEFAULT_LISTEN_HOST, help="Runtime server listen host")
    parser.add_argument("--port", type=int, default=DEFAULT_LISTEN_PORT, help="Runtime server listen port")

    args = parser.parse_args()

    if not args.registry.exists():
        sys.exit(f"Registry not found: {args.registry}\nRun: scrm_registry_cli.py init")

    # Initialize registry and runtime
    conn = sqlite3.connect(str(args.registry))
    registry = InstanceRegistry(lambda: conn, allowed_root=args.allowed_root)
    transport = LocalTransport()
    secret_resolver = SecretResolver()
    runtime = MultiTenantRuntime(registry, transport, secret_resolver)

    # Start HTTP server
    server = RuntimeServer((args.host, args.port), RuntimeHandler, registry, runtime)
    print(f"SCRM Multi-Tenant Runtime Server")
    print(f"Listening on {args.host}:{args.port}")
    print(f"Registry: {args.registry}")
    print(f"Allowed root: {args.allowed_root}")
    print()
    print("Endpoints:")
    print("  GET  /health        - Health check")
    print("  GET  /bindings      - List all bindings")
    print("  POST /start         - Start instance (principal_id, binding_id, command)")
    print("  POST /stop          - Stop instance (principal_id, binding_id)")
    print("  POST /dispatch      - Dispatch task (principal_id, binding_id, task_id)")
    print()
    print("Press Ctrl+C to stop.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
