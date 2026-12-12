"""Import existing local dependencies into the pick service without enabling sends."""
from __future__ import annotations

USER_CONFIG = {
    "scrm_url": "http://127.0.0.1:18081",
    "agent_url": "http://127.0.0.1:18200",
    "catalog_price_divisor": 100,
    "mode": "legacy_base",
    "docker_model_host": "host.docker.internal",
    "client_name": "SCRM private pick",
}

import argparse
import getpass
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scrm_local_secrets import LocalSecretStore


def read_model_environment(path: Path) -> dict[str, str]:
    """Read a narrow dotenv subset without interpolation or execution."""
    allowed = {"MODEL_API_URL", "MODEL_NAME", "MODEL_TOKEN", "MODEL_AUTH_HEADER"}
    result = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() in allowed:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            result[key.strip()] = value
    return result


def model_base_url(url: str, docker_host: str) -> str:
    """Translate only loopback hostnames, keeping scheme/port/path semantics."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("model_url_invalid")
    host = parts.hostname
    if host in {"127.0.0.1", "localhost", "::1"} and docker_host:
        host = docker_host
    elif ":" in host:
        host = "[" + host + "]"
    netloc = host + (":" + str(parts.port) if parts.port else "")
    path = parts.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[:-len("/chat/completions")]
    return urlunsplit((parts.scheme, netloc, path, "", ""))


def build_import(config: dict[str, Any], model: dict[str, str], doris_password: str, *, divisor: int,
                 docker_host: str) -> dict[str, Any]:
    """Build in-memory import payloads; callers must not print this result."""
    account, binding = str(config.get("account_id") or ""), str(config.get("binding_id") or "")
    if not account or not binding:
        raise ValueError("scrm_scope_missing")
    if divisor not in {1, 100}:
        raise ValueError("catalog_price_unit_unverified")
    if not doris_password or not model.get("MODEL_NAME"):
        raise ValueError("source_dependency_missing")
    auth = (model.get("MODEL_AUTH_HEADER") or "token").strip().lower()
    if auth not in {"authorization", "x-api-key", "token"}:
        raise ValueError("model_auth_header_unsupported")
    token = model.get("MODEL_TOKEN", "")
    if auth == "authorization" and token.lower().startswith("bearer "):
        token = token[7:]
    datasource = {"adapter": "existing_warehouse", "catalog_price_divisor": divisor,
        "max_state_age_seconds": 300, "allowed_image_hosts": [],
        "order_paid_statuses": [], "order_reversed_statuses": [],
        **{key: config.get("high_intent_" + key) for key in ("doris_host", "doris_port", "doris_database", "doris_user")}}
    if not all(datasource.get(key) for key in ("doris_host", "doris_database", "doris_user")):
        raise ValueError("doris_config_missing")
    agent = {"model_base_url": model_base_url(model["MODEL_API_URL"], docker_host),
        "model_name": model["MODEL_NAME"], "model_auth_mode": ("bearer" if auth == "authorization" else auth) if token else "none",
        "temperature": 0, "timeout_seconds": 120, "retries": 1, "top_k": 20,
        "min_confidence": .75, "max_items": 3}
    return {"account_id": account, "binding_id": binding,
        "datasource": {"payload": datasource, "secrets": {"doris_password": doris_password}},
        "agent": {"payload": agent, "secrets": {"model_api_key": token or None}}}


def safe_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """Only readiness facts are eligible for console output."""
    return {"scope_present": bool(plan["account_id"] and plan["binding_id"]),
        "doris_password_found": bool(plan["datasource"]["secrets"]["doris_password"]),
        "model_key_found": bool(plan["agent"]["secrets"]["model_api_key"]),
        "model_auth_mode": plan["agent"]["payload"]["model_auth_mode"],
        "adapter": "existing_warehouse", "catalog_price_divisor": plan["datasource"]["payload"]["catalog_price_divisor"],
        "order_status_mapping_verified": False, "product_delivery": "manual", "live_sending_enabled": False}


def api(client: httpx.Client, method: str, path: str, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def apply_import(scrm: httpx.Client, agent: httpx.Client, plan: dict[str, Any], *, agent_url: str,
                 admin_password: str, config_password: str = "", mode: str = "legacy_base") -> dict[str, Any]:
    """Version imports and pair a dedicated client; never enables live sending."""
    if mode not in {"legacy_base", "agent_shadow"}:
        raise ValueError("live_mode_forbidden_in_provisioning")
    login = api(agent, "POST", "/admin/api/login", json={"username": "admin", "password": admin_password})
    agent.headers["X-CSRF-Token"] = login["csrf_token"]
    originals, versions = {}, {}
    created = None
    try:
        for kind in ("datasource", "agent"):
            history = api(agent, "GET", "/admin/api/config/" + kind)["versions"]
            active = next((row for row in history if row["active"]), None)
            originals[kind] = active["version"] if active else None
            payload = dict(active["payload"] if active else {})
            payload.update(plan[kind]["payload"])
            # A validated administrator mapping must survive subsequent imports.
            if kind == "datasource" and active:
                for name in ("order_paid_statuses", "order_reversed_statuses"):
                    if active["payload"].get(name):
                        payload[name] = active["payload"][name]
            saved = api(agent, "POST", "/admin/api/config/" + kind,
                        json={"payload": payload, "secrets": plan[kind]["secrets"]})
            versions[kind] = saved["version"]
        # Read again immediately before saving because SCRM replaces config.
        config = api(scrm, "GET", "/api/config")
        if any(str(config.get(key) or "") != plan[key] for key in ("account_id", "binding_id")):
            raise ValueError("scrm_scope_changed")
        clients = api(agent, "GET", "/admin/api/clients")
        current_id = config.get("smart_pick_agent_client_id")
        reusable = next((row for row in clients if row["client_id"] == current_id and row["enabled"]
            and row["account_id"] == plan["account_id"] and row["binding_id"] == plan["binding_id"]), None)
        has_key = bool((config.get("high_intent_secret_status") or {}).get("smart_pick_agent_api_key"))
        if not reusable or not has_key:
            created = api(agent, "POST", "/admin/api/clients", json={"name": USER_CONFIG["client_name"],
                "account_id": plan["account_id"], "binding_id": plan["binding_id"]})
            current_id = created["client_id"]
            # This API enters the running instance's DPAPI store, not a guessed
            # source-directory store belonging to a different account instance.
            config["_high_intent_secrets"] = {"smart_pick_agent_api_key": created["api_key"]}
        config.update({"high_intent_pick_mode": mode, "smart_pick_delivery_mode": "manual",
            "smart_pick_rollout_enabled": False, "smart_pick_agent_url": agent_url,
            "smart_pick_agent_client_id": current_id, "smart_pick_agent_account_id": plan["account_id"],
            "smart_pick_agent_binding_id": plan["binding_id"], "_config_password": config_password})
        api(scrm, "POST", "/api/config", json=config)
        return {"applied": True, "mode": mode, "config_versions": versions,
            "previous_versions": originals, "client_created": bool(created), "live_sending_enabled": False}
    except Exception:
        # Preserve prior encrypted config via server-side immutable versions.
        rollback_failed = False
        for kind, version in originals.items():
            if kind in versions and version is not None:
                try:
                    api(agent, "POST", "/admin/api/config/" + kind + "/rollback", json={"version": version})
                except Exception:
                    rollback_failed = True
        if created:
            try:
                api(agent, "POST", "/admin/api/clients/" + created["client_id"] + "/toggle")
            except Exception:
                rollback_failed = True
        if rollback_failed:
            raise RuntimeError("import_failed_rollback_requires_operator") from None
        raise RuntimeError("import_failed_agent_configs_rolled_back") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scrm-url", default=USER_CONFIG["scrm_url"])
    parser.add_argument("--agent-url", default=USER_CONFIG["agent_url"])
    parser.add_argument("--secret-store", type=Path, default=PROJECT_ROOT / "high_intent_secrets.bin")
    parser.add_argument("--runtime-env", type=Path, default=PROJECT_ROOT / "ai_customer_service" / ".env")
    parser.add_argument("--catalog-price-divisor", type=int, choices=(1, 100), default=USER_CONFIG["catalog_price_divisor"])
    parser.add_argument("--docker-model-host", default=USER_CONFIG["docker_model_host"])
    parser.add_argument("--mode", choices=("legacy_base", "agent_shadow"), default=USER_CONFIG["mode"])
    parser.add_argument("--apply", action="store_true", help="Create versions/client and save SCRM pairing; default is read-only")
    args = parser.parse_args()
    try:
        with httpx.Client(base_url=args.scrm_url, timeout=20, follow_redirects=False, trust_env=False) as scrm:
            config = api(scrm, "GET", "/api/config")
            plan = build_import(config, read_model_environment(args.runtime_env),
                LocalSecretStore(args.secret_store).get("doris_password"), divisor=args.catalog_price_divisor,
                docker_host=args.docker_model_host)
            if not args.apply:
                print(json.dumps({"dry_run": True, **safe_summary(plan)}, ensure_ascii=False))
                return 0
            admin_password = os.environ.get("TIAOHUO_ADMIN_PASSWORD") or getpass.getpass("Agent admin password: ")
            config_password = os.environ.get("SCRM_CONFIG_PASSWORD", "")
            if config.get("dashboard_config_password_configured") and not config_password:
                config_password = getpass.getpass("SCRM configuration password: ")
            with httpx.Client(base_url=args.agent_url, timeout=30, follow_redirects=False, trust_env=False) as agent:
                result = apply_import(scrm, agent, plan, agent_url=args.agent_url, admin_password=admin_password,
                    config_password=config_password, mode=args.mode)
            print(json.dumps(result, ensure_ascii=False))
            return 0
    except Exception as exc:
        # URLs, request bodies and database exception strings may contain secrets.
        print(json.dumps({"ok": False, "error_type": type(exc).__name__, "action": "inspect_configuration_without_printing_secrets"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
