"""Bootstrap only a synthetic local workspace; never enable a real Runtime pilot."""

# USER_CONFIG: command-line arguments override these local synthetic defaults.
USER_CONFIG = {
    "api_url": "http://127.0.0.1:18110/api/v1",
    "project_name": "scrm-weknora-local",
    "embedding_model": "builtin-scrm-bge-m3",
    "command_timeout": 300,
}

import argparse
import json
import os
from pathlib import Path
import secrets
import sys
import urllib.error
import urllib.request

from setup import BASE_DIR, initialize, run_compose


class LocalAPIError(RuntimeError):
    def __init__(self, status=0):
        self.status = status
        super().__init__(f"Synthetic local setup API failed (HTTP {status or 'unavailable'}); response and credentials suppressed")


def request(base, method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise LocalAPIError(error.code) from None
    except (OSError, ValueError):
        raise LocalAPIError() from None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise LocalAPIError()
    return payload


def save_state(path: Path, state: dict):
    """Atomic private generated output; never log secret values."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        json.dump(state, output, ensure_ascii=False, indent=2)
        output.write("\n")
    os.replace(temporary, path)


def collection(payload):
    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError("Synthetic local setup received an invalid collection")
    return data


def bootstrap(args, *, call=request, compose=run_compose, directory=BASE_DIR):
    initialize(directory)
    path = directory / ".bootstrap.json"
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("synthetic_only") is not True:
            raise RuntimeError("Refusing to modify a non-synthetic bootstrap state")
    else:
        suffix = secrets.token_hex(6)
        state = {"synthetic_only": True, "username": "scrm-demo-" + suffix,
                 "email": "scrm-demo-" + suffix + "@example.invalid", "password": "Aa1!" + secrets.token_hex(12),
                 "kb_name": "SCRM synthetic acceptance " + suffix}
        save_state(path, state)
    login_body = {"email": state["email"], "password": state["password"]}
    try:
        login = call(args.api_url, "POST", "/auth/login", login_body)
    except LocalAPIError as error:
        if error.status not in {400, 401, 404}:
            raise
        # Registration is opened only on the isolated loopback-bound application.
        options = {"project": args.project_name, "timeout": args.command_timeout}
        try:
            compose(["up", "--detach", "--no-deps", "--wait", "--wait-timeout", "120", "app"],
                    registration_disabled=False, **options)
            call(args.api_url, "POST", "/auth/register", {k: state[k] for k in ("username", "email", "password")})
        finally:
            compose(["up", "--detach", "--no-deps", "--wait", "--wait-timeout", "120", "app"],
                    registration_disabled=True, **options)
        login = call(args.api_url, "POST", "/auth/login", login_body)
    token = login.get("token")
    tenant = login.get("active_tenant") or login.get("tenant")
    if not isinstance(token, str) or not token or not isinstance(tenant, dict) or not tenant.get("id"):
        raise RuntimeError("Synthetic login did not return an active workspace")
    state["tenant_id"] = tenant["id"]
    save_state(path, state)

    if not state.get("knowledge_base_id"):
        matches = [kb for kb in collection(call(args.api_url, "GET", "/knowledge-bases", token=token))
                   if kb.get("name") == state["kb_name"]]
        if len(matches) == 1:
            state["knowledge_base_id"] = matches[0]["id"]
        elif len(matches) > 1 or state.get("kb_create_pending"):
            raise RuntimeError("Knowledge-base creation is uncertain; reconcile the synthetic workspace before retrying")
        else:
            state["kb_create_pending"] = True
            save_state(path, state)
            data = call(args.api_url, "POST", "/knowledge-bases", {
                "name": state["kb_name"], "description": "Synthetic-only local SCRM acceptance; no real customer data",
                "type": "document", "embedding_model_id": args.embedding_model,
                "chunking_config": {"chunk_size": 512, "chunk_overlap": 64},
                "indexing_strategy": {"vector_enabled": True, "keyword_enabled": True, "wiki_enabled": False, "graph_enabled": False},
                "question_generation_config": {"enabled": False}, "profile_config": {"enabled": False},
            }, token=token).get("data")
            if not isinstance(data, dict) or not data.get("id"):
                raise RuntimeError("Synthetic knowledge-base creation returned an invalid identity")
            state["knowledge_base_id"] = data["id"]
        state.pop("kb_create_pending", None)
        save_state(path, state)

    if not state.get("api_key"):
        if state.get("api_key_create_pending"):
            raise RuntimeError("Workspace-key creation is uncertain; revoke the orphaned synthetic key before resetting its pending state")
        state["api_key_create_pending"] = True
        save_state(path, state)
        data = call(args.api_url, "POST", f"/tenants/{state['tenant_id']}/api-keys", {
            "name": "SCRM synthetic Runtime", "full_access": False,
            # v0.8.3 rejects knowledge_ids with a KB-restricted API key, even
            # when knowledge_base_ids is explicit. Keep immutable document
            # allowlists in Runtime; bound this key to this synthetic tenant
            # and only retrieve/ingest capabilities (never full/platform access).
            "knowledge_base_ids": [], "capabilities": ["retrieve", "ingest"],
        }, token=token).get("data")
        if not isinstance(data, dict) or not data.get("token"):
            raise RuntimeError("Synthetic workspace-key creation returned no credential")
        state.update(api_key=data["token"], api_key_id=data.get("id"), api_key_scope="tenant_retrieve_ingest")
        state.pop("api_key_create_pending", None)
        save_state(path, state)

    if state.get("api_key_scope") != "tenant_retrieve_ingest":
        if not state.get("api_key_id"):
            raise RuntimeError("Synthetic API key identity is required to reconcile its v0.8.3 scope")
        call(args.api_url, "PUT", f"/tenants/{state['tenant_id']}/api-keys/{state['api_key_id']}", {
            "name": "SCRM synthetic Runtime", "full_access": False,
            "knowledge_base_ids": [], "capabilities": ["retrieve", "ingest"],
        }, token=token)
        state["api_key_scope"] = "tenant_retrieve_ingest"
        save_state(path, state)

    # Runtime remains off until verified account/binding identities are explicitly configured.
    groups = [{"business_id": "synthetic-demo", "knowledge_base_id": state["knowledge_base_id"],
               "enabled": False, "members": [], "publishers": [], "legacy_enabled": False, "legacy_document_ids": []}]
    env_path = directory / ".runtime.env"
    descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        output.write("WEKNORA_ENABLED=false\nWEKNORA_API_URL=" + args.api_url + "\n")
        output.write("WEKNORA_API_KEY=" + state["api_key"] + "\nWEKNORA_TIMEOUT_SECONDS=15\n")
        output.write("KNOWLEDGE_BUSINESS_GROUPS_JSON='" + json.dumps(groups, separators=(",", ":")) + "'\n")
    return {"synthetic_workspace": "ready", "scoped_api_key": "saved_privately", "runtime_pilot_enabled": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--api-url", default=USER_CONFIG["api_url"], choices=[USER_CONFIG["api_url"]])
    parser.add_argument("--project-name", default=USER_CONFIG["project_name"], choices=[USER_CONFIG["project_name"]])
    parser.add_argument("--embedding-model", default=USER_CONFIG["embedding_model"])
    parser.add_argument("--command-timeout", type=int, default=USER_CONFIG["command_timeout"])
    args = parser.parse_args(argv)
    if not 1 <= args.command_timeout <= 7200:
        parser.error("Command timeout must be between 1 and 7200 seconds")
    if not args.apply:
        print("Dry run: --apply creates only a synthetic local workspace and private credentials; Runtime stays disabled.")
        return 0
    try:
        print(json.dumps(bootstrap(args)))
        return 0
    except (RuntimeError, OSError, ValueError):
        print("Synthetic local bootstrap did not finish. Inspect stage fields in the ignored state locally; no credentials were logged.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
