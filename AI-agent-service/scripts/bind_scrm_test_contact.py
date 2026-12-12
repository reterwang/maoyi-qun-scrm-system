"""Register an explicitly selected existing contact as a synthetic test customer.

This utility never submits friend requests, queues messages, or sends messages.
It reuses the lifecycle and customer ownership stores used by SCRM.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import urllib.request

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "workbench_url": "http://127.0.0.1:18081",
    "data_root": str(Path(os.environ.get("LOCALAPPDATA", ".")) / "AI-SCRM"),
    "expected_computer": "",
    "expected_sender_id": "",
    "recipient_id": "",
    "recipient_name": "",
    "test_uid": "999999990000001",
    "input": "",
    "apply": False,
    "timeout_seconds": 20,
}
# ========================================================================
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scrm_customer_ownership import CustomerOwnership, SharedCustomerDimensionSink
from scrm_high_intent_adapters import FeishuBaseClient
from scrm_lifecycle import LifecycleStore, identifier_hash
from scrm_local_secrets import LocalSecretStore


def request_json(url, payload=None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=USER_CONFIG["timeout_seconds"]) as response:
        return json.load(response)


def select_contact(contacts, *, sender_id, recipient_id, recipient_name):
    matches = [row for row in contacts if str(row.get("user_id") or row.get("uin") or "") == recipient_id]
    conversations = {str(row.get("conversation_id") or "") for row in matches}
    if len(conversations) != 1 or not matches:
        raise ValueError("Test recipient is missing or has conflicting conversations")
    contact = matches[0]
    names = {str(contact.get(key) or "").strip() for key in ("remark", "nickname", "username", "realname")}
    if recipient_name not in names:
        raise ValueError("Test recipient name does not match the supplied contact ID")
    conversation = str(contact.get("conversation_id") or "")
    if conversation.removeprefix("S:") != sender_id + "_" + recipient_id:
        raise ValueError("Conversation does not match the expected sender and recipient")
    return contact


def register_customer(store, ledger, sink, *, scope, sender, uid, recipient_id, conversation, nickname, table):
    """Create a repeatable explicit binding; never create a delivery or a message."""
    marker = {"is_test": True, "test_recipient_hash": identifier_hash(recipient_id)}
    existing = store.customer(uid)
    if existing:
        profile = json.loads(existing.get("profile_json") or "{}")
        if any(profile.get(key) != value for key, value in marker.items()):
            raise ValueError("Selected test UID is already used by another customer")
        if existing.get("conversation_id") not in (None, "", conversation):
            raise ValueError("Selected test UID is bound to a different conversation")
    with store.connect() as conn:
        conflicts = conn.execute(
            "SELECT uid FROM proactive_contact_mappings WHERE remote_contact_id_hash=? AND uid<>?",
            (identifier_hash(recipient_id), uid),
        ).fetchall()
    if conflicts:
        raise ValueError("Recipient is already associated with a different customer UID")
    if not ledger.available(scope, uid, sender):
        raise ValueError("Selected test UID is owned by another account")
    remote_rows = [row for row in sink.read() if row.get("uid") == uid]
    if remote_rows and not existing:
        raise ValueError("Selected test UID already exists in the customer dimension")
    if not ledger.claim(scope, uid, sender, source="manual_test_bind"):
        raise ValueError("Unable to claim selected test UID")
    if (existing and len(remote_rows) == 1 and existing.get("conversation_id") == conversation
            and existing.get("wechat_status") == "已添加" and remote_rows[0].get("wechat_id") == recipient_id):
        return {"uid": uid, "nickname": existing["nickname"], "record_id": remote_rows[0]["record_id"],
                "conversation": conversation, "wechat_status": existing["wechat_status"],
                "lifecycle_status": existing["lifecycle_status"], "touch_stage_status": remote_rows[0].get("touch_stage_status"),
                "created": False, "real_messages_sent": 0, "messages_queued": 0}
    if not existing:
        profile = {**marker, "nickname": nickname, "first_connect_context": {
            "branch": "generic_fallback", "data_complete": False,
            "fallback_reason": "synthetic_test_customer",
        }}
        store.upsert_customer(uid, "", nickname, profile, source="manual_test_bind", extra={
            "dimension_target_id": table, "account_id": sender["user_id"],
            "client_id": sender["client_id"],
        })
    store.record_contact_mapping(uid, recipient_id, account_id=sender["user_id"],
                                 client_id=sender["client_id"], mapping_status="confirmed",
                                 conversation_id=conversation, contact_type="wechat")
    customer = store.mark_connected(uid, conversation, "wechat")
    report = sink.upsert([{
        "uid": uid, "nickname": nickname, "wechat_id": recipient_id,
        "connection_status": "已建联", "touch_stage_status": "待触达",
        "connected_at": customer["connected_at"], "status_updated_at": customer["updated_at"],
        "sync_status": "已同步", "synced_at": int(customer["updated_at"]),
        "_state_version": int(customer.get("state_version") or 0),
    }])
    if report.get("skipped"):
        raise ValueError("Test customer projection was skipped; local state retained for repair")
    rows = [row for row in sink.read() if row.get("uid") == uid]
    if len(rows) != 1 or rows[0].get("wechat_id") != recipient_id:
        raise ValueError("Projected test customer could not be verified")
    row = rows[0]
    # Attach only the projection coordinates; do not reset an existing workflow.
    with store.connect() as conn:
        conn.execute("UPDATE proactive_customers SET dimension_record_id=?,dimension_sync_status='synced' WHERE uid=?",
                     (row["record_id"], uid))
    return {"uid": uid, "nickname": nickname, "record_id": row["record_id"],
            "conversation": conversation, "wechat_status": customer["wechat_status"],
            "lifecycle_status": customer["lifecycle_status"], "touch_stage_status": row.get("touch_stage_status"),
            "created": not bool(existing), "real_messages_sent": 0, "messages_queued": 0}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=USER_CONFIG["input"], help="JSON parameters; do not put credentials here")
    parser.add_argument("--apply", action="store_true", default=USER_CONFIG["apply"])
    for key in ("workbench_url", "data_root", "expected_computer", "expected_sender_id", "recipient_id", "recipient_name", "test_uid"):
        parser.add_argument("--" + key.replace("_", "-"), default=None)
    args = parser.parse_args(argv)
    options = {**USER_CONFIG}
    if args.input:
        options.update(json.loads(Path(args.input).read_text(encoding="utf-8-sig")))
    for key, value in vars(args).items():
        if value is not None and key not in {"input", "apply"}:
            options[key] = value
    if not options["expected_computer"] or platform.node().casefold() != options["expected_computer"].casefold():
        raise ValueError("Unexpected computer")
    if not all(str(options[key]).isdigit() for key in ("expected_sender_id", "recipient_id", "test_uid")):
        raise ValueError("Expected numeric sender, recipient, and synthetic UID")
    url = str(options["workbench_url"]).rstrip("/")
    config, status = request_json(url + "/api/config"), request_json(url + "/api/high-intent/status")
    if status.get("enabled") or status.get("auto_execute") or any(row.get("enabled") for row in status.get("operations", {}).get("stages", [])):
        raise ValueError("Automatic operations must be disabled during test binding")
    if any(row.get("status") == "running" for row in status.get("operations", {}).get("jobs", [])):
        raise ValueError("An operation is running")
    data_root = Path(options["data_root"]).resolve()
    with closing(sqlite3.connect(data_root / "multi-account/registry.db")) as conn:
        conn.row_factory = sqlite3.Row
        found = conn.execute(
            "SELECT b.*,s.base_dir,s.db_path,t.display_name FROM bindings b "
            "JOIN scrm_instances s ON s.instance_id=b.instance_id JOIN tenants t ON t.tenant_id=b.tenant_id "
            "WHERE b.binding_id=?", (config["binding_id"],),
        ).fetchone()
    if not found or found["weling_user_id"] != options["expected_sender_id"]:
        raise ValueError("Runtime registry sender mismatch")
    binding = dict(found)
    client_id = int(config["client_id"])
    endpoint = config["wecom_api"]
    def read_weiling(kind, data):
        if kind not in {11035, 11037}:
            raise ValueError("Only read-only login/contact commands are allowed")
        result = request_json(endpoint, {"type": kind, "client": client_id, "getData": True, "data": data})
        if result.get("code") != 200:
            raise ValueError("Weiling read failed")
        return result.get("data") or {}
    me = read_weiling(11035, {})
    if str(me.get("user_id") or "") != options["expected_sender_id"]:
        raise ValueError("Live sender identity mismatch")
    contacts, page = [], 1
    while True:
        response = read_weiling(11037, {"page_num": page, "page_size": 100})
        contacts.extend(response.get("user_list") or [])
        if page >= int(response.get("total_page") or page):
            break
        page += 1
        if page > 25:
            raise ValueError("Contact pagination limit exceeded")
    contact = select_contact(contacts, sender_id=options["expected_sender_id"],
                             recipient_id=options["recipient_id"], recipient_name=options["recipient_name"])
    install = Path(binding["base_dir"]) / "instance-manifest.json"
    manifest = json.loads(install.read_text(encoding="utf-8-sig"))
    program = Path(manifest["process_executable"]).parent
    secrets = LocalSecretStore(Path(binding["base_dir"]) / "high_intent_secrets.bin", env_file=program / ".env")
    client = FeishuBaseClient(config["high_intent_feishu_app_id"], secrets.get("feishu_app_secret"))
    owner_path = data_root / "multi-account/customer-ownership.sqlite"
    ledger = CustomerOwnership(owner_path)
    sender = {"user_id": options["expected_sender_id"], "binding_id": config["binding_id"],
              "name": binding["display_name"], "client_id": client_id}
    base, table = config["high_intent_dimension_base_token"], config["high_intent_dimension_table_id"]
    sink = SharedCustomerDimensionSink(client, base, table, ledger, lambda: sender)
    sink.validate_schema()
    nickname = "测试客户｜" + options["recipient_name"]
    if not args.apply:
        print(json.dumps({"mode": "preview", "contact_verified": True, "sender_verified": True,
                          "uid": options["test_uid"], "nickname": nickname,
                          "real_messages_sent": 0, "messages_queued": 0}, ensure_ascii=False))
        return 0
    backup = data_root / "maintenance-backups" / ("test-contact-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    backup.mkdir(parents=True)
    for source, name in ((Path(binding["db_path"]), "customer_service.db"), (owner_path, "customer-ownership.sqlite")):
        with closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(backup / name)) as destination:
            origin.backup(destination)
    def connect():
        connection = sqlite3.connect(binding["db_path"], timeout=30)
        connection.row_factory = sqlite3.Row
        return connection
    result = register_customer(LifecycleStore(connect), ledger, sink, scope=CustomerOwnership.scope(base, table),
                               sender=sender, uid=options["test_uid"], recipient_id=options["recipient_id"],
                               conversation=contact["conversation_id"], nickname=nickname, table=table)
    result["backup"] = str(backup)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__, "error": str(error)[:200]}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
