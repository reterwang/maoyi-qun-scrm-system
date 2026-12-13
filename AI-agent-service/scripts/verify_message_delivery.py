"""Targeted offline checks; extract application functions without importing the app."""

USER_CONFIG = {
    "source": r"C:\project1\AI-agent-service\wecom_customer_service_demo.py",
    "schema": r"C:\project1\AI-agent-service\customer_service_schema.sql",
    "temp_dir": None,
    "node": "node",
}

import argparse
import ast
import base64
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import tempfile
import threading
import types
import urllib.error
import urllib.request
from unittest.mock import patch
import zlib


FUNCTIONS = {
    "event_time", "is_message_before_processing_start", "record_message", "should_enqueue",
    "parse_message_processing_start_time", "message_processing_start_timestamp",
    "active_conversations_for_sidebar", "recent_messages_for_context",
    "upsert_merchant_need_from_event", "current_review_draft_sql", "row_dict",
    "conversation_chain_ids_with_conn", "configured_account_for_conversation",
    "event_client_id", "event_content_text", "message_id", "message_type_label",
    "clean_display_text", "clean_sender_name", "clean_message_content",
    "is_read_receipt_event", "is_read_receipt_message", "is_system_notice_event",
    "mark_peer_unread_with_conn",
    "is_system_notice_message", "should_record_message", "recent_chat_records",
    "notify_desktop_inbound",
    "is_contact_verification_notice", "is_self_message_event", "is_text_message",
    "is_customer_image_message", "should_recognize_customer_image_event",
    "should_persist_customer_image_event", "is_ai_input_message", "remember_processed",
    "message_media_kind", "image_media_source_event", "apply_display_directions",
    "message_display_timestamp", "outbound_echo_content_key", "parse_json_object",
    "parse_json_list", "runtime_image_parts", "attach_runtime_images",
    "read_message_media_file", "media_file_result", "media_content_type",
    "private_conversation_display_name_with_conn", "private_conversation_member_ids",
    "conversation_display_name", "call_ai_runtime",
}
OPTIONAL_FUNCTIONS = {"runtime_http_error_details", "safe_runtime_error_text"}
STARTED_AT = 1_800_000_000
CHINA_TZ = timezone(timedelta(hours=8))
CUTOFF_ISO = "2026-12-10T12:00:00+08:00"
CUTOFF_AT = int(datetime.fromisoformat(CUTOFF_ISO).timestamp())
ACCOUNT = "synthetic-account"
CONVERSATION = "S:synthetic-account_synthetic-customer"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def extract_functions(source, names=None):
    tree = ast.parse(source, filename="application-source")
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    required = FUNCTIONS if names is None else set(names)
    missing = required - functions.keys()
    require(not missing, "Missing application functions: " + ", ".join(sorted(missing)))
    selected_names = required | ((OPTIONAL_FUNCTIONS & functions.keys()) if names is None else set())
    selected = [functions[name] for name in sorted(selected_names)]
    # Only definitions execute. No imports, module assignments, startup, or config reads.
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *selected], type_ignores=[])
    return compile(ast.fix_missing_locations(module), "<isolated-application-functions>", "exec")


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Harness:
    def __init__(self, code, root, schema):
        self.database = root / "synthetic.sqlite"
        self.clock = STARTED_AT + 10
        self.effects = []
        self.logs = []
        self.records = []
        with self.connect() as connection:
            connection.executescript(schema)
        self.ns = {
            "__builtins__": __builtins__, "json": json, "re": re, "math": math,
            "base64": base64, "hashlib": hashlib, "sqlite3": sqlite3,
            "datetime": datetime, "timezone": timezone, "CHINA_TZ": CHINA_TZ,
            "Path": Path, "closing": closing,
            "DEFAULT_CONFIG": {"message_processing_start_time": ""},
            "deepcopy": deepcopy, "threading": threading, "urllib": urllib,
            "MESSAGE_PROCESSING_STARTED_AT": STARTED_AT,
            "CONFIG": {"message_processing_start_time": "",
                       "auto_reply_enabled": True, "ai_runtime_multimodal_enabled": True,
                       "issue_tracking_enabled": True, "client_id": 1,
                       "ai_context_message_limit": 30, "ai_context_candidate_limit": 60,
                       "ai_runtime_timeout_seconds": 3, "account_id": ACCOUNT,
                       "binding_id": "synthetic-binding"},
            "STATE": {"processed_messages": [], "context_cleared_at": {}, "handoff_paused_until": {}},
            "STATE_LOCK": threading.Lock(), "TRANSIENT_IMAGE_EVENTS": {},
            "IMAGE_MESSAGE_CONTENT_TYPES": {14, 101, 123},
            "VOICE_MESSAGE_CONTENT_TYPES": {16}, "VIDEO_MESSAGE_CONTENT_TYPES": {23, 103},
            "SYSTEM_NOTICE_CONTENT_TYPES": {1011},
            "SYSTEM_NOTICE_KEYWORDS": ["聊天已结束", "已接入", "未回复客户"],
            "db_connect": self.connect, "now_ts": lambda: self.clock,
            "configured_self_user_ids": lambda: {ACCOUNT},
            "configured_internal_sender_ids": lambda: set(),
            "configured_self_user_id": lambda: ACCOUNT,
            "is_private_chat": lambda value: str(value).startswith("S:"),
            "is_group_chat": lambda value: str(value).startswith("R:"),
            "is_simulation_chat": lambda value: str(value).startswith("SIM:"),
            "conversation_type": lambda value: "private",
            "private_conversation_member_ids": lambda value: [ACCOUNT, "synthetic-customer"],
            "personal_conversation_parts": lambda value: None,
            "event_account_id": lambda event: ACCOUNT,
            "conversation_display_name": lambda *args: "Synthetic customer",
            "personal_wechat_enabled": lambda: False,
            "ai_takeover_simulation_enabled": lambda value: False,
            "is_internal_sender_event": lambda event: False,
            "is_recent_sent_echo": lambda *args: False,
            "should_recognize_image_for_conversation": lambda value: True,
            "infer_self_user_id": lambda *args: None,
            "remember_self_user_id": lambda *args, **kwargs: None,
            "is_paused": lambda value: False,
            "pause_applies_to_event": lambda event: False,
            "in_scope": lambda value: True,
            "save_state": lambda: None,
            "handoff_at_message": lambda: "@synthetic-operator",
            "has_issue_signal": lambda value: True,
            "is_followup_text": lambda value: False,
            "image_summary_context": lambda value: "",
            "log_event": lambda event, details: self.logs.append((event, deepcopy(details))),
            "redact_proactive_error": lambda value: type(value).__name__,
            "add_reply_record": lambda *args, **kwargs: self.records.append(deepcopy(kwargs)),
            "link_outbound_message_to_reply_record_with_conn": lambda *args, **kwargs: None,
            "ai_reply_provider": lambda: "local_runtime",
            "ai_runtime_headers": lambda **kwargs: {"Content-Type": "application/json"},
            "upsert_conversation_scene": lambda *args: None,
            "fetch_message_media": self.forbidden_media,
            "read_wxwork_mapped_image": self.forbidden_media,
        }
        self.ns["DESKTOP_NOTIFIER"] = types.SimpleNamespace(notify=self.spy("desktop_notification", {"accepted": True}))
        self.ns["enrich_recent_chat_reply_audits"] = lambda messages: messages
        exec(code, self.ns)
        for name in ("set_image_recognition_state",
                     "schedule_message_image_persist", "close_superseded_private_conversations",
                     "notify_conversation_list_changed", "mark_internal_replied",
                     "clear_pending_for_conversation"):
            self.ns[name] = self.spy(name)
        self.ns["_queue_smart_pick_customer_reply"] = self.spy("smart_pick", False)
        self.ns["scrm_private_notifications"] = types.SimpleNamespace(enqueue=self.spy("private_notification"))
        lifecycle = types.SimpleNamespace(confirm_contact_mapping=self.spy("lifecycle"))
        self.ns["high_intent_lifecycle_store"] = lambda: lifecycle

    def connect(self):
        connection = sqlite3.connect(self.database, factory=ClosingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        # Schema creation precedes self.ns; resolve the application classifier on use.
        connection.create_function(
            "scrm_system_notice", 3,
            lambda event_type, content_type, content: self.ns["is_system_notice_message"](
                {"event_type": event_type, "content_type": content_type, "content": content}
            ),
            deterministic=True,
        )
        return connection

    def spy(self, name, result=None):
        def record(*args, **kwargs):
            self.effects.append(name)
            return result
        return record

    @staticmethod
    def forbidden_media(*args, **kwargs):
        raise AssertionError("Unexpected media fetch or private cache access")

    def event(self, message_id, sent_at=None, *, image=False, conversation=CONVERSATION, field="send_time"):
        data = {"conversation_id": conversation, "sender": "synthetic-customer",
                "sender_name": "Synthetic customer", "receiver": ACCOUNT,
                "content": "[图片]" if image else "synthetic text " + message_id,
                "content_type": 14 if image else 0, "server_id": message_id,
                "local_id": "local-" + message_id}
        if field is not None:
            data[field] = sent_at
        return {"type": 11042 if image else 11041, "client": 1, "data": data}

    def sidebar(self, conversation=CONVERSATION):
        rows = self.ns["active_conversations_for_sidebar"]()
        return next(row for row in rows if row["conversation_id"] == conversation)

    def one(self, sql, parameters=()):
        with self.connect() as connection:
            return connection.execute(sql, parameters).fetchone()


def check_delivery(harness):
    ns = harness.ns
    current = harness.event("current-text", STARTED_AT + 1)
    ns["record_message"](current)
    require(ns["should_enqueue"](current) == (True, "queued"), "New text must be eligible for queueing")
    with harness.connect() as connection:
        connection.execute(
            "INSERT INTO reply_records(conversation_id,source_message_ids,rule,reply_content,status,created_at) VALUES (?,?,?,?,?,?)",
            (CONVERSATION, '["current-text"]', "synthetic", "Synthetic draft", "pending_review", harness.clock),
        )
    before = harness.sidebar()
    require(before["has_unanswered_message"] == 1, "Positive control: new inbound must be unanswered")
    effect_start = len(harness.effects)
    for index, image in enumerate((False, True)):
        harness.clock += 10
        event = harness.event("old-image" if image else "old-text", STARTED_AT - 3600 + index, image=image)
        ns["record_message"](event)
        require(ns["should_enqueue"](event) == (False, "before_processing_start_context_only"), "Old message must be context-only")
        require(ns["upsert_merchant_need_from_event"](event) is None, "Old message must not create a merchant need")
    effects = harness.effects[effect_start:]
    require(set(effects) <= {"schedule_message_image_persist", "notify_conversation_list_changed"}, "Historical message triggered live side effects")
    require(effects.count("schedule_message_image_persist") == 1, "Historical image persistence should remain eligible")
    require(harness.one("SELECT COUNT(*) FROM messages")[0] == 3, "Old text and image must remain in SQLite")
    require(harness.one("SELECT status FROM reply_records")[0] == "pending_review", "Late historical input replaced current draft")
    require(harness.one("SELECT COUNT(*) FROM merchant_needs")[0] == 0, "Historical input created merchant need")
    after = harness.sidebar()
    require(after["last_inbound_message_at"] == before["last_inbound_message_at"], "Late historical input advanced unread marker")
    require(after["has_unanswered_message"] == 1, "Late historical input erased new unanswered message")
    context = ns["recent_messages_for_context"](CONVERSATION)
    require({"old-text", "old-image", "current-text"} <= {item["message_id"] for item in context}, "Historical messages missing from new-turn context")
    old_row = harness.one("SELECT send_time,received_at FROM messages WHERE message_id='old-text'")
    require(old_row["send_time"] < STARTED_AT < old_row["received_at"], "Expected late delivery with original send time")
    harness.clock += 10
    only_old = "S:synthetic-account_historical-only"
    ns["record_message"](harness.event("historical-only", STARTED_AT - 60, conversation=only_old))
    sidebar = harness.sidebar(only_old)
    require(sidebar["last_inbound_message_at"] is None and sidebar["has_unanswered_message"] == 0, "Historical-only conversation became unread")
    with harness.connect() as connection:
        connection.execute("INSERT INTO reply_records(conversation_id,status,sent_at,created_at) VALUES (?,?,?,?)", (CONVERSATION, "sent", harness.clock, harness.clock))
    require(harness.sidebar()["has_unanswered_message"] == 0, "Positive control: successful reply must answer current inbound")
    harness.clock += 10
    ns["record_message"](harness.event("old-after-reply", STARTED_AT - 30))
    require(harness.sidebar()["has_unanswered_message"] == 0, "Late old input resurrected answered conversation")
    harness.clock += 10
    newer = harness.event("newer-text", STARTED_AT + 2)
    ns["record_message"](newer)
    require(ns["should_enqueue"](newer)[0], "New text stopped being eligible after historical delivery")
    require(harness.one("SELECT status FROM reply_records WHERE rule='synthetic'")[0] == "skipped", "Positive control: newer inbound did not supersede previous draft")
    require(harness.sidebar()["has_unanswered_message"] == 1, "New input after a reply must become unanswered")


def check_time_boundaries(harness):
    ns = harness.ns
    for index, field in enumerate(("send_time", "timestamp", "time", "createTime", "create_time")):
        for suffix, timestamp, historical in (("seconds", STARTED_AT, False), ("milliseconds", STARTED_AT * 1000 + 999, False), ("old", (STARTED_AT - 1) * 1000, True)):
            event = harness.event(f"time-{index}-{suffix}", timestamp, field=field)
            require(ns["event_time"](event["data"], None) == (STARTED_AT - 1 if historical else STARTED_AT), "Timestamp alias or millisecond normalization failed")
            require(ns["is_message_before_processing_start"](event) is historical, "Startup second boundary failed")
            queued, reason = ns["should_enqueue"](event)
            require(queued is not historical, "Timestamp boundary has incorrect queue eligibility")
            if historical:
                require(reason == "before_processing_start_context_only", "Incorrect historical skip reason")
    for index, value in enumerate((None, "invalid", 0, -1, "nan", "inf")):
        event = harness.event(f"invalid-time-{index}", value)
        require(ns["event_time"](event["data"], harness.clock) == harness.clock, "Invalid time must fall back to receipt time")
        require(ns["should_enqueue"](event)[0], "Unusable timestamp must not reject live delivery")
    missing = harness.event("missing-time", field=None)
    require(ns["should_enqueue"](missing)[0], "Missing time must remain queue-eligible")
    image = harness.event("new-image", STARTED_AT, image=True)
    require(ns["should_enqueue"](image)[0], "Image at startup second must remain eligible")


def check_cutoff_config(source, root):
    names = {
        "parse_message_processing_start_time", "message_processing_start_timestamp",
        "normalize_runtime_config", "deep_merge", "apply_instance_environment",
        "public_config", "save_config",
    }
    tree = ast.parse(source)
    defaults = [node.value for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "DEFAULT_CONFIG"
                        for target in node.targets) and isinstance(node.value, ast.Dict)]
    require(len(defaults) == 1, "Expected one literal DEFAULT_CONFIG")
    entries = [value for key, value in zip(defaults[0].keys, defaults[0].values)
               if isinstance(key, ast.Constant) and key.value == "message_processing_start_time"]
    require(len(entries) == 1 and ast.literal_eval(entries[0]) == "",
            "DEFAULT_CONFIG must leave message_processing_start_time unconfigured")
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            require(not any(isinstance(item, ast.Constant) and isinstance(item.value, str)
                            and re.search(r"\b\d{4}-\d{2}-\d{2}\b", item.value)
                            for item in ast.walk(node)),
                    "Cutoff/config code contains a hardcoded calendar date: " + node.name)

    # Only synthetic config and isolated definitions; no real environment or secrets.
    ns = {
        "__builtins__": __builtins__, "datetime": datetime, "timezone": timezone,
        "CHINA_TZ": CHINA_TZ, "deepcopy": deepcopy, "json": json,
        "os": types.SimpleNamespace(environ={}, replace=os.replace),
        "DEFAULT_CONFIG": {"message_processing_start_time": ""},
        "LEGACY_DIFY_CONFIG_KEYS": (), "HIGH_INTENT_VERSIONED_CONFIG": {},
        "PROACTIVE_CONTACT_DAILY_HARD_LIMIT": 10, "DEFAULT_VERIFY_MAX_CHARS": 60,
        "normalize_contact_settings": lambda *args, **kwargs: {},
        "normalize_operations_settings": lambda *args, **kwargs: {},
        "IS_FROZEN": False, "VERSION_HISTORY": [{"version": "synthetic"}],
        "CONFIG": {"message_processing_start_time": ""},
        "CONFIG_LOCK": threading.RLock(), "CONFIG_PATH": root / "synthetic-config.json",
        "MESSAGE_PROCESSING_STARTED_AT": STARTED_AT,
        "LOCAL_SECRET_STORE": types.SimpleNamespace(configured=lambda: {}),
        "LocalSecretError": RuntimeError,
    }
    for name in ("image_recognition_token", "dashboard_config_password",
                 "feishu_handoff_app_secret", "feishu_handoff_verification_token",
                 "knowledge_review_scope_token"):
        ns[name] = lambda: ""
    exec(extract_functions(source, names), ns)
    parse = ns["parse_message_processing_start_time"]
    for value in (None, "", " \t\n"):
        require(parse(value) is None, "Blank cutoff must remain unconfigured")
    for value in (CUTOFF_ISO, "2026-12-10 12:00:00", "2026-12-10T04:00:00Z"):
        parsed = parse(value)
        require(parsed is not None and parsed.timestamp() == CUTOFF_AT
                and parsed.utcoffset() == timedelta(hours=8), "Cutoff timezone parsing differs")
        original = {"message_processing_start_time": value, "synthetic_marker": "preserved"}
        normalized = ns["normalize_runtime_config"](original)
        require(normalized["message_processing_start_time"] == CUTOFF_ISO,
                "Cutoff was not normalized to a stable ISO string")
        require(original["message_processing_start_time"] == value, "Normalization mutated input")
        require(normalized["synthetic_marker"] == "preserved", "Normalization lost another config key")
    for value in ("not-a-date", "2026-13-10T12:00:00", "2026-12-10T25:00:00",
                  "2026-02-30T12:00:00+08:00"):
        try:
            parse(value)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid cutoff must raise ValueError")
    for config in ({}, {"message_processing_start_time": None},
                   {"message_processing_start_time": "  "}):
        ns["CONFIG"] = ns["normalize_runtime_config"](config)
        require(ns["CONFIG"]["message_processing_start_time"] == "", "Blank cutoff gained a default date")
        for startup in (STARTED_AT, STARTED_AT + 3600):
            ns["MESSAGE_PROCESSING_STARTED_AT"] = startup
            require(ns["message_processing_start_timestamp"]() == startup,
                    "Unconfigured cutoff must follow actual startup")

    for value in (CUTOFF_ISO, "2031-02-03T04:05:06+08:00"):
        ns["CONFIG"] = ns["normalize_runtime_config"](
            {"message_processing_start_time": value, "synthetic_marker": "preserved"})
        expected = int(datetime.fromisoformat(value).timestamp())
        ns["MESSAGE_PROCESSING_STARTED_AT"] = expected + 3600
        public = ns["public_config"]()
        require(public["message_processing_start_at"] == expected, "Public effective cutoff is incorrect")
        require(public["message_processing_started_at"] == expected + 3600,
                "Public startup timestamp must remain the real startup")
        public["message_processing_start_at"] = 1
        public["message_processing_started_at"] = 2
        saved = ns["save_config"](public)
        persisted = json.loads(ns["CONFIG_PATH"].read_text(encoding="utf-8"))
        require(saved == persisted == ns["CONFIG"], "Saved config did not round-trip through disk")
        require(persisted["message_processing_start_time"] == value
                and persisted["synthetic_marker"] == "preserved", "Save overwrote configured cutoff or other key")
        require("message_processing_start_at" not in persisted
                and "message_processing_started_at" not in persisted, "Derived timestamps were persisted")
        require(not ns["CONFIG_PATH"].with_suffix(".tmp").exists(), "Config temporary file remained")
        ns["MESSAGE_PROCESSING_STARTED_AT"] += 86400
        require(ns["message_processing_start_timestamp"]() == expected, "Restart moved saved fixed cutoff")


def check_configured_cutoff(harness):
    ns = harness.ns
    ns["MESSAGE_PROCESSING_STARTED_AT"] = CUTOFF_AT + 3600
    harness.clock = ns["MESSAGE_PROCESSING_STARTED_AT"] + 10
    config_values = (CUTOFF_ISO, "2026-12-10 12:00:00", "2026-12-10T04:00:00Z")
    live_conversations = []
    for config_index, value in enumerate(config_values):
        ns["CONFIG"]["message_processing_start_time"] = value
        require(ns["message_processing_start_timestamp"]() == CUTOFF_AT, "Configured cutoff differs")
        for milliseconds in (False, True):
            for offset in (-1, 0, 1):
                harness.clock += 1
                label = f"cutoff-{config_index}-{int(milliseconds)}-{offset}"
                conversation = "S:synthetic-account_" + label
                timestamp = (CUTOFF_AT + offset) * 1000 + 999 if milliseconds else CUTOFF_AT + offset
                event = harness.event(label, timestamp, conversation=conversation)
                effect_start = len(harness.effects)
                ns["record_message"](event)
                require(ns["is_message_before_processing_start"](event) is (offset < 0),
                        "Configured cutoff second boundary is incorrect")
                expected = (False, "before_processing_start_context_only") if offset < 0 else (True, "queued")
                require(ns["should_enqueue"](event) == expected, "Configured cutoff queue eligibility is incorrect")
                row = harness.one("SELECT send_time,received_at FROM messages WHERE message_id=?", (label,))
                require(row["send_time"] == CUTOFF_AT + offset and row["received_at"] > row["send_time"],
                        "Configured message send time was not normalized or receipt time replaced it")
                context = ns["recent_messages_for_context"](conversation)
                require([item["message_id"] for item in context] == [label], "Configured message missing from context")
                sidebar = harness.sidebar(conversation)
                effects = harness.effects[effect_start:]
                if offset < 0:
                    require(ns["upsert_merchant_need_from_event"](event) is None, "Old configured input created merchant need")
                    require(set(effects) <= {"notify_conversation_list_changed"}, "Old configured input triggered live effects")
                    require(sidebar["last_inbound_message_at"] is None and sidebar["has_unanswered_message"] == 0,
                            "11:59:59 input became unread")
                else:
                    require("private_notification" in effects and "desktop_notification" in effects,
                            "Eligible pre-startup input lost notification")
                    require(sidebar["last_inbound_message_at"] == harness.clock
                            and sidebar["has_unanswered_message"] == 1, "12:00 or later input lost unread state")
                    live_conversations.append(conversation)

    ns["CONFIG"]["message_processing_start_time"] = CUTOFF_ISO
    for startup in (CUTOFF_AT + 7200, CUTOFF_AT + 86400):
        ns["MESSAGE_PROCESSING_STARTED_AT"] = startup
        harness.clock = startup + 10
        require(ns["message_processing_start_timestamp"]() == CUTOFF_AT, "Restart moved configured cutoff")
        for conversation in live_conversations:
            require(harness.sidebar(conversation)["has_unanswered_message"] == 1,
                    "Restart erased unread state for a configured-cutoff message")
        event = harness.event(f"restart-{startup}", CUTOFF_AT, conversation=f"S:synthetic-account_restart-{startup}")
        effect_start = len(harness.effects)
        ns["record_message"](event)
        require(ns["should_enqueue"](event) == (True, "queued"), "Restart rejected cutoff-boundary input")
        require(harness.sidebar(event["data"]["conversation_id"])["has_unanswered_message"] == 1
                and "desktop_notification" in harness.effects[effect_start:], "Restart lost unread or notification")

    for offset in (-1, 0):
        event = harness.event(f"cutoff-image-{offset}", CUTOFF_AT + offset, image=True,
                              conversation=f"S:synthetic-account_cutoff-image-{offset}")
        effect_start = len(harness.effects)
        ns["record_message"](event)
        require(ns["should_enqueue"](event)[0] is (offset == 0), "Image cutoff boundary failed")
        effects = harness.effects[effect_start:]
        require(("desktop_notification" in effects) is (offset == 0), "Image cutoff notification failed")
        require("schedule_message_image_persist" in effects, "Historical/context image persistence was lost")
        require(harness.sidebar(event["data"]["conversation_id"])["has_unanswered_message"] == int(offset == 0),
                "Image cutoff unread boundary failed")


def system_notice_events(harness, conversation):
    events = []
    for minutes in (2, 5):
        prompt = harness.event(f"system-prompt-{minutes}", harness.clock, conversation=conversation)
        prompt["type"] = 11200
        prompt["data"].update(content_type=None, raw_type=1011, message_type="text_control",
                              content=f"[系统提示] 你已超过{minutes}分钟未回复客户")
        reminder = harness.event(f"system-reminder-{minutes}", harness.clock, conversation=conversation)
        reminder["data"].update(content_type=1011, content=f"[系统提醒]：你已经{minutes}分钟没有回复客户了")
        events.extend((prompt, reminder))
    return events


def check_system_notices(harness):
    ns = harness.ns
    conversation = "S:synthetic-account_notice-live"
    before = {table: harness.one(f"SELECT COUNT(*) FROM {table}")[0]
              for table in ("messages", "conversations", "merchant_needs", "reply_records")}
    effect_start = len(harness.effects)
    for event in system_notice_events(harness, conversation):
        label = event["data"]["server_id"]
        require(ns["is_system_notice_event"](event), label + " was not classified as a system notice")
        require(not ns["should_record_message"](event), label + " remained recordable")
        require(ns["should_enqueue"](event) == (False, "system_notice_ignored"), label + " remained queue-eligible")
        ns["record_message"](event)  # Exercise its independent guard, not just callback dispatch.
        require(ns["upsert_merchant_need_from_event"](event) is None, label + " created a merchant need")
        result = ns["notify_desktop_inbound"](event, account_id=ACCOUNT, conversation_id=conversation, message_id_value=label)
        require(not result.get("accepted"), label + " triggered a desktop notification")
        item = dict(event["data"], event_type=event["type"])
        require(ns["is_system_notice_message"](item), label + " failed database-row classification")
        require(harness.one("SELECT scrm_system_notice(?, ?, ?)", (event["type"], item["content_type"], item["content"]))[0] == 1,
                label + " failed SQLite classification")
    require(harness.effects[effect_start:] == [], "System notice triggered notification, lifecycle/opportunity or other live effects")
    for table, count in before.items():
        require(harness.one(f"SELECT COUNT(*) FROM {table}")[0] == count, "System notice changed " + table)

    quotes = ("[系统提示] 你已超过2分钟未回复客户", "[系统提醒]：你已经2分钟没有回复客户了",
              "页面提示“[系统提醒]：你已经5分钟没有回复客户了”，怎么办？")
    for index, content in enumerate(quotes):
        event = harness.event(f"customer-notice-quote-{index}", harness.clock, conversation=conversation)
        event["data"].update(content_type=2, content=content)
        item = dict(event["data"], event_type=11041)
        require(not ns["is_system_notice_event"](event) and not ns["is_system_notice_message"](item), "Customer quote misclassified as a system notice")
        require(ns["should_record_message"](event) and ns["should_enqueue"](event)[0], "Customer quote rejected by storage or queue gate")
        effect_start = len(harness.effects)
        ns["record_message"](event)
        require("desktop_notification" in harness.effects[effect_start:], "Positive control: normal customer quote lost desktop notification")
        require(harness.one("SELECT content FROM messages WHERE message_id=?", (event["data"]["server_id"],))[0] == content, "Customer quote was not preserved in SQLite")
        require(harness.one("SELECT scrm_system_notice(11041, 2, ?)", (content,))[0] == 0, "SQLite filtered normal customer quote")
    context = ns["recent_messages_for_context"](conversation)
    require({item["content"] for item in context} == set(quotes), "Customer quotes missing from AI history")


def check_system_notice_history(harness):
    ns = harness.ns
    conversation = "S:synthetic-account_notice-history-mixed"
    notice_only = "S:synthetic-account_notice-history-only"
    valid_ids = []
    for index, content in enumerate(("Synthetic customer question", "客户引用：[系统提醒]：你已经2分钟没有回复客户了")):
        harness.clock += 10
        event = harness.event(f"notice-history-valid-{index}", harness.clock, conversation=conversation)
        event["data"].update(content_type=2, content=content)
        ns["record_message"](event)
        valid_ids.append(event["data"]["server_id"])
    with harness.connect() as connection:
        connection.execute("INSERT INTO reply_records(conversation_id,status,sent_at,created_at) VALUES (?,?,?,?)",
                           (conversation, "sent", harness.clock + 1, harness.clock + 1))
        connection.execute("INSERT INTO conversations(conversation_id,account_id,conversation_type,display_name,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                           (notice_only, ACCOUNT, "private", "Synthetic notices only", harness.clock, harness.clock))
    baseline = harness.sidebar(conversation)
    require(baseline["has_unanswered_message"] == 0, "Positive control: mixed conversation should be answered before notices")
    # Bypass record_message to represent legacy stored rows, newer than the real reply.
    for target in (conversation, notice_only):
        for index, event in enumerate(system_notice_events(harness, target)):
            harness.clock += 10
            data = event["data"]
            message_id = f"{target}-stored-{index}"
            data.update(server_id=message_id, send_time=harness.clock)
            with harness.connect() as connection:
                connection.execute(
                    "INSERT INTO messages(message_id,conversation_id,account_id,conversation_type,sender_id,sender_name,content,content_type,message_type,event_type,direction,send_time,received_at,raw_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (message_id, target, ACCOUNT, "private", "synthetic-system", "Synthetic system", data["content"], data["content_type"],
                     data.get("message_type", "non_text_1011"), event["type"], "in", harness.clock, harness.clock, json.dumps(event, ensure_ascii=False), harness.clock),
                )
                connection.execute("UPDATE conversations SET last_message=?,last_message_at=?,updated_at=? WHERE conversation_id=?",
                                   (data["content"], harness.clock, harness.clock, target))
    snapshot_sql = "SELECT * FROM messages WHERE conversation_id IN (?, ?) ORDER BY id"
    with harness.connect() as connection:
        stored_before = [dict(row) for row in connection.execute(snapshot_sql, (conversation, notice_only))]
    require(len(stored_before) == 10, "Synthetic history must contain two real messages and eight notices")
    displayed = ns["apply_display_directions"](deepcopy(stored_before), ACCOUNT)
    require([item["message_id"] for item in displayed] == valid_ids, "Display history retained notices or removed customer quote")
    with patch.dict(ns["CONFIG"], {"ai_context_candidate_limit": 2}):
        context = ns["recent_messages_for_context"](conversation, limit=2)
        require([item["message_id"] for item in context] == valid_ids, "Notices entered AI context or consumed its candidate limit")
        require(ns["recent_messages_for_context"](notice_only, limit=2) == [], "Notice-only history entered AI context")
    sidebar = harness.sidebar(conversation)
    for key in ("last_inbound_message_at", "has_unanswered_message", "last_message", "last_message_at"):
        require(sidebar[key] == baseline[key], "Legacy notice changed sidebar " + key)
    sidebar = harness.sidebar(notice_only)
    require(sidebar["last_inbound_message_at"] is None and sidebar["has_unanswered_message"] == 0, "Notice-only history became unread/unanswered")
    require(not sidebar["last_message"] and not sidebar["last_message_at"], "Notice-only sidebar retained reminder preview/time")
    for offset in range(3):
        page = ns["recent_chat_records"](days=1, conversation_type="private", direction="in", search=conversation, limit=1, offset=offset)
        require(page["total"] == 2, "Recent chat total counted stored notices")
        expected = [valid_ids[1 - offset]] if offset < 2 else []
        require([item["message_id"] for item in page["messages"]] == expected, "Stored notices consumed a recent-chat page or removed a customer quote")
    page = ns["recent_chat_records"](search=notice_only, limit=1)
    require(page["total"] == 0 and page["messages"] == [], "Notice-only recent chat history was not filtered")
    with harness.connect() as connection:
        stored_after = [dict(row) for row in connection.execute(snapshot_sql, (conversation, notice_only))]
    require(stored_after == stored_before, "History filtering modified or deleted stored messages")


def check_private_names(harness):
    ns = harness.ns
    first = "S:synthetic-account_entry;S:synthetic-account_customer-one"
    second = "S:synthetic-account_entry;S:synthetic-account_customer-two"
    no_history = "S:synthetic-account_customer-empty"
    self_name = "Synthetic operator"

    def inbound(mid, conversation, customer, name, sent_at):
        event = harness.event(mid, sent_at, conversation=conversation)
        event["data"].update(sender=customer, sender_name=name)
        return event

    def outbound(mid, conversation, sent_at):
        event = harness.event(mid, sent_at, conversation=conversation)
        event["data"].update(sender=ACCOUNT, receiver=ACCOUNT, sender_name=self_name, is_self=True)
        return event

    def stored_name(conversation):
        return harness.one("SELECT display_name FROM conversations WHERE conversation_id=?", (conversation,))[0]

    harness.clock += 100
    ns["record_message"](outbound("name-empty-out", no_history, STARTED_AT + 10))
    require(stored_name(no_history) == "customer-empty", "Outbound-only conversation used self name or ID")
    ns["record_message"](outbound("name-out-first", first, STARTED_AT + 10))
    ns["record_message"](inbound("name-customer-one", first, "customer-one", "Customer one", STARTED_AT + 11))
    for mid in ("name-out-next", "name-out-next", "name-out-again"):
        ns["record_message"](outbound(mid, first, STARTED_AT + 12))
        require(stored_name(first) == "Customer one", "Self-addressed echo overwrote customer name")
    ns["record_message"](outbound("name-out-again", first, STARTED_AT + 12))
    require(stored_name(first) == "Customer one", "Duplicate outbound changed customer name")
    blank_name = inbound("name-blank-customer", first, "customer-one", "", STARTED_AT + 13)
    ns["record_message"](blank_name)
    require(stored_name(first) == "Customer one", "Message without nickname erased known customer name")
    ns["record_message"](outbound("name-old-out", first, STARTED_AT - 10))
    require(stored_name(first) == "Customer one", "Historical outbound changed customer name")
    ns["record_message"](inbound("name-old-customer", first, "customer-one", "Old customer name", STARTED_AT - 20))
    require(stored_name(first) == "Customer one", "Older callback replaced latest customer nickname")
    ns["record_message"](inbound("name-customer-two", second, "customer-two", self_name, STARTED_AT + 13))
    ns["record_message"](outbound("name-second-out", second, STARTED_AT + 14))
    require(stored_name(second) == self_name, "Customer with same nickname as operator was rejected")
    with harness.connect() as connection:
        connection.execute("UPDATE conversations SET display_name=? WHERE conversation_id=?", (self_name, first))
    before = stored_name(first)
    require(harness.sidebar(first)["display_name"] == "Customer one", "Sidebar did not recover polluted nickname")
    records = ns["recent_chat_records"](limit=500)["messages"]
    names = {item["display_name"] for item in records if item["conversation_id"] == first}
    require(names == {"Customer one"}, "Recent chat did not recover polluted nickname")
    require(stored_name(first) == before, "Read-time recovery unexpectedly rewrote database")
    require(harness.sidebar(second)["display_name"] == self_name, "Names leaked across distinct customers")
    ns["record_message"](outbound("name-repair-next-out", first, STARTED_AT + 15))
    require(stored_name(first) == "Customer one", "New outbound failed to repair stored nickname")
    require(ns["conversation_display_name"]("R:synthetic-group", {"room_name": "Synthetic group"}, self_name) == "Synthetic group", "Group name changed")


def synthetic_png():
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0\xff\0\0")) + chunk(b"IEND", b"")


class FakeRuntime(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.captured.append((self.path, self.headers.get("Content-Type"), raw))
        if self.server.reject:
            status, payload = 422, self.server.validation_error
        else:
            status, payload = 200, {"final_action": "clarify", "risk_level": "low", "reply": "Synthetic local reply"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def safe_details(result, forbidden):
    require(isinstance(result, dict), "HTTP diagnostic helper must return a dictionary")
    require(result.get("http_status", result.get("status")) == 422, "HTTP status missing from diagnostics")
    details = result.get("runtime_details", result.get("details"))
    require(isinstance(details, list) and details, "Structured validation diagnostics missing")
    location = details[0].get("location", details[0].get("loc"))
    require([str(item) for item in location] == ["body", "current_message", "images", "0", "data_url"], "Validation field location was lost")
    encoded = json.dumps(result, ensure_ascii=False)
    require(not any(value in encoded for value in forbidden), "Validation diagnostics leaked image/input content")
    require(not any(key in details[0] for key in ("input", "ctx")), "Validation diagnostics retained input or ctx")


def check_http(harness, root, skipped):
    raw = synthetic_png()
    image_path = root / "synthetic.png"
    image_path.write_bytes(raw)
    harness.clock += 10
    ns = harness.ns
    ns["record_message"](harness.event("wire-image", STARTED_AT, image=True))
    with harness.connect() as connection:
        connection.execute("INSERT INTO media_files(message_id,conversation_id,media_type,file_path,download_status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", ("wire-image", CONVERSATION, "image", str(image_path), "completed", harness.clock, harness.clock))
    context = {"conversation": {"conversation_id": CONVERSATION}, "sender": {"sender_id": "synthetic-customer"}, "current_message": {"content": "Synthetic PNG only", "message_ids": ["wire-image"]}, "recent_messages": [{"message_id": "wire-image", "message_type": "image", "content": "[图片]"}]}
    ns["attach_runtime_images"](context)
    require("images" not in context["recent_messages"][0], "Current image bytes were duplicated into history")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeRuntime)
    server.daemon_threads = True
    server.captured, server.reject, server.validation_error = [], False, {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_port}/api/chat"
    ns["ai_runtime_endpoint"] = lambda: endpoint
    original_connect = socket.socket.connect

    def loopback_only(sock, address):
        require(isinstance(address, tuple) and address[0] == "127.0.0.1" and address[1] == server.server_port, "Blocked non-test network connection")
        return original_connect(sock, address)

    try:
        with patch.object(socket.socket, "connect", loopback_only):
            result = ns["call_ai_runtime"](context)
            require(result is not None, "Synthetic PNG request failed against fake Runtime")
            path, content_type, body = server.captured[-1]
            require(path == "/api/chat" and content_type.startswith("application/json"), "Incorrect HTTP request envelope")
            request = json.loads(body)
            require(isinstance(request, dict), "Request JSON was serialized more than once")
            image = request["current_message"]["images"][0]
            header, encoded = image["data_url"].split(",", 1)
            require(header == "data:image/png;base64" and image["mime_type"] == "image/png", "PNG MIME and data URL do not match")
            require(base64.b64decode(encoded, validate=True) == raw, "Standard Base64 did not round-trip original PNG")
            require(image["message_id"] == "wire-image", "Image message identity was lost")
            require(request["current_message"]["content"] == "Synthetic PNG only", "Current text was lost")
            if "runtime_http_error_details" not in ns:
                skipped.append("422 diagnostic helper is not present in this source snapshot")
                return
            marker = "SYNTHETIC_INPUT_MUST_NOT_APPEAR"
            secret = "synthetic-never-log"
            payload = {"detail": [{"loc": ["body", "current_message", "images", 0, "data_url"], "type": "value_error", "msg": "invalid image " + image["data_url"] + " token=" + secret, "input": {"data_url": image["data_url"], "marker": marker}, "ctx": {"marker": marker}}]}
            forbidden = [image["data_url"], encoded, marker, secret]
            error = urllib.error.HTTPError(endpoint, 422, "Unprocessable Entity", {}, io.BytesIO(json.dumps(payload).encode("utf-8")))
            safe_details(ns["runtime_http_error_details"](error), forbidden)
            server.reject, server.validation_error = True, payload
            require(ns["call_ai_runtime"](context) is None, "422 must fail the Runtime call")
            failures = [details for event, details in harness.logs if event == "ai_runtime_call_failed"]
            require(bool(failures), "422 failure log missing")
            safe_details(failures[-1], forbidden)
            recorded = json.dumps(harness.logs + harness.records, ensure_ascii=False)
            require(not any(value in recorded for value in forbidden), "422 logs/reply records leaked synthetic image or input")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def check_javascript(source, node, skipped):
    executable = shutil.which(node)
    if executable is None:
        skipped.append("Node is unavailable; messageTime JavaScript was not executed")
        return
    snippets = []
    for name in ("messageTimestamp", "messageTime"):
        match = re.search(r"const " + name + r"\s*=\s*\(item\)\s*=>\s*\{.*?\n    \};", source, re.S)
        require(match is not None, "Missing JavaScript helper: " + name)
        snippets.append(match.group(0))
    anchor = re.search(r"const unread = currentMessages\.find\(\(item\) => \(\s*(.*?)\s*\)\);", source, re.S)
    require(anchor is not None and "config.message_processing_start_at" in anchor.group(1),
            "Unread anchor must use the effective processing cutoff")
    snippets.append("const findUnread = (currentMessages, config, anchorAt) => currentMessages.find((item) => ("
                    + anchor.group(1) + "));")
    program = "\n".join(snippets) + "\n" + r'''
const check = (ok) => { if (!ok) throw new Error("message time precedence failed"); };
check(messageTimestamp({send_time: 1800000000, received_at: 1800003600, created_at: 1800007200}) === 1800000000);
check(messageTimestamp({send_time: 1800000000123, received_at: 1800003600}) === 1800000000.123);
check(messageTimestamp({received_at: 1800003600, created_at: 1800007200}) === 1800003600);
check(messageTimestamp({send_time: 0, created_at: 1800007200}) === 1800007200);
check(messageTime({send_time: 1800000000, received_at: 1800003600}) === new Date(1800000000 * 1000).toLocaleString());
const cutoff = Date.parse("2026-12-10T12:00:00+08:00") / 1000;
const config = {message_processing_start_at: cutoff, message_processing_started_at: cutoff + 3600};
const messages = [-1, 0, 1].map((offset, index) =>
  ({message_id: String(index), direction: "in", send_time: cutoff + offset, received_at: cutoff + 7200 + index}));
check(findUnread(messages, config, 0).message_id === "1");
check(findUnread(messages.slice(0, 1), config, 0) === undefined);
check(findUnread(messages.slice(2), config, 0).message_id === "2");
check(findUnread(messages, {...config, message_processing_started_at: cutoff + 86400}, 0).message_id === "1");
check(findUnread([{...messages[1], send_time: cutoff * 1000 + 999}], config, 0).message_id === "1");
check(findUnread(messages, config, cutoff + 7202) === undefined);
'''
    result = subprocess.run([executable, "-e", program], capture_output=True, text=True, timeout=10)
    require(result.returncode == 0, "Extracted JavaScript time helpers failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in USER_CONFIG.items():
        parser.add_argument("--" + name.replace("_", "-"), default=default)
    args = parser.parse_args()
    source = Path(args.source).resolve().read_text(encoding="utf-8-sig")
    schema = Path(args.schema).resolve().read_text(encoding="utf-8-sig")
    code = extract_functions(source)
    skipped = []
    with tempfile.TemporaryDirectory(prefix="scrm-delivery-verify-", dir=args.temp_dir) as directory:
        root = Path(directory)
        harness = Harness(code, root, schema)
        for label, run in (
            ("historical storage, context, draft and unread state", lambda: check_delivery(harness)),
            ("startup boundary, aliases, milliseconds and missing time", lambda: check_time_boundaries(harness)),
            ("system notice guards and ordinary customer quotes", lambda: check_system_notices(harness)),
            ("stored system notices: context, sidebar, pagination and preservation", lambda: check_system_notice_history(harness)),
            ("private customer names survive self echoes and recover read-only", lambda: check_private_names(harness)),
            ("PNG over loopback HTTP and redacted 422 diagnostics", lambda: check_http(harness, root, skipped)),
            ("JavaScript send-time precedence", lambda: check_javascript(source, args.node, skipped)),
        ):
            run()
            print("PASS " + label)
        check_cutoff_config(source, root)
        print("PASS cutoff parsing/normalization/default/public fields and synthetic save/reload")
        fixed_root = root / "fixed-cutoff"
        fixed_root.mkdir()
        check_configured_cutoff(Harness(code, fixed_root, schema))
        print("PASS fixed cutoff seconds/milliseconds/timezones, context/notifications/unread and restart")
    for item in skipped:
        print("SKIP " + item)
    print("Completed targeted isolated checks; temporary data removed; no application startup or remote requests.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("FAIL " + type(exc).__name__ + ": " + str(exc))
        raise SystemExit(1)
