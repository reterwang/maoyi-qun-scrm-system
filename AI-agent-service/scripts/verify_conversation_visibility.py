"""Offline synthetic checks and a loopback preview for conversation viewing state."""

USER_CONFIG = {
    "source": r"C:\project1\AI-agent-service\wecom_customer_service_demo.py",
    "schema": r"C:\project1\AI-agent-service\customer_service_schema.sql",
    "node": "node",
    "port": 0,
}

import argparse
import ast
from contextlib import closing
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import io
import sqlite3
import types
import urllib.request
import subprocess
import tempfile
from urllib.parse import parse_qs, unquote, urlparse


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def extract_js(source, name):
    start = re.search(rf"(?m)^    (?:(?:async )?function {re.escape(name)}\(|const {re.escape(name)} = )", source)
    require(start is not None, f"missing JavaScript function {name}")
    line_end = source.index("\n", start.start())
    if source[start.start():line_end].rstrip().endswith(";"):
        return source[start.start():line_end]
    end = re.search(r"(?m)^    };?\s*$", source[line_end:])
    require(end is not None, f"missing function end: {name}")
    return source[start.start():line_end + end.end()]


def literals(tree):
    result = {"DEFAULT_CONFIG": {}}
    for item in tree.body:
        if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
            if item.targets[0].id == "DASHBOARD_HTML" and isinstance(item.value, ast.Constant):
                result[item.targets[0].id] = ast.literal_eval(item.value)
    return result


def verify_backend(tree, schema, directory):
    database = directory / "synthetic.sqlite"
    names = {"is_read_receipt_event", "retain_read_receipt", "active_conversations_for_sidebar",
             "mark_peer_unread_with_conn", "mark_conversation_peer_unread", "extract_outbound_message_id"}
    functions = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name in names]
    require(len(functions) == len(names), "missing backend functions")
    clock = [1800000000.0]
    effects = []

    def connect():
        conn = sqlite3.connect(database)
        conn.row_factory = sqlite3.Row
        conn.create_function("scrm_system_notice", 3, lambda event, kind, content: int(event == 11200))
        return closing_transaction(conn)

    class closing_transaction:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self.conn

        def __exit__(self, *args):
            try:
                return self.conn.__exit__(*args)
            finally:
                self.conn.close()

    ns = {"json": json, "hashlib": hashlib, "db_connect": connect, "now_ts": lambda: clock[0],
          "row_dict": dict, "is_private_chat": lambda value: False,
          "is_simulation_chat": lambda value: str(value).startswith("SIM:"),
          "personal_conversation_parts": lambda value: ("account", "peer", False) if str(value).startswith("PS:") else None,
          "notify_conversation_list_changed": lambda: effects.append("refresh"),
          "log_event": lambda *args: effects.append("storage-error"),
          "sqlite3": sqlite3,
          "is_system_notice_event": lambda value: False,
          "message_processing_start_timestamp": lambda: 1800000000}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "<isolated-conversation-functions>", "exec"), ns)
    with connect() as conn:
        conn.executescript(schema)
        conn.executescript(schema)
        conn.execute("INSERT INTO conversations(conversation_id,conversation_type,display_name,created_at,updated_at) VALUES ('synthetic','private','合成客户',?,?)", (clock[0], clock[0]))
        for message_id, direction, sent_at, event_type in [
            ("in-1", "in", clock[0], 11041), ("out-1", "out", clock[0], 11041),
            ("in-2", "in", clock[0], 11041), ("old", "in", clock[0] - 1, 11041),
            ("control", "in", clock[0], 11200),
        ]:
            conn.execute("INSERT INTO messages(message_id,conversation_id,conversation_type,direction,send_time,received_at,event_type,raw_json,created_at) VALUES (?,'synthetic','private',?,?,?,?, '{}',?)", (message_id, direction, sent_at, clock[0], event_type, clock[0]))
        conn.execute("INSERT INTO reply_records(conversation_id,status,reply_content,created_at) VALUES ('synthetic','pending_review','合成建议',?)", (clock[0],))
    row = ns["active_conversations_for_sidebar"]()[0]
    require(row["last_inbound_message_seq"] == 3, "cutoff/control/outbound changed inbound viewing watermark")
    require(row["pending_review_count"] == 1, "pending review lost")
    event = {"type": 11200, "client": 1, "data": {"content": "已读上报", "conversation_id": "synthetic"}}
    require(ns["retain_read_receipt"](event), "read receipt not retained")
    require(ns["retain_read_receipt"](event), "duplicate callback not accepted")
    require(not ns["retain_read_receipt"]({"type": 11041, "data": {"content": "已读上报"}}), "ordinary text treated as read receipt")
    with connect() as conn:
        require(conn.execute("SELECT COUNT(*) FROM channel_read_receipts").fetchone()[0] == 1, "duplicate receipt stored")
        stored = conn.execute("SELECT event_json FROM channel_read_receipts").fetchone()[0]
        require(json.loads(stored) == event, "receipt fields lost")
        require(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5, "receipt polluted chat history")
        require(conn.execute("SELECT COUNT(*) FROM reply_records").fetchone()[0] == 1, "receipt created reply")
    print("PASS backend: exact inbound sequence, same-second messages, cutoff/system/outbound exclusions, pending review, idempotent local receipt retention")

    def peer_unread(conversation="synthetic"):
        with connect() as conn:
            state = conn.execute("SELECT has_peer_unread_message FROM conversation_peer_read_state WHERE conversation_id=?", (conversation,)).fetchone()
        return bool(state and state[0])

    clock[0] += 0.1
    ns["mark_conversation_peer_unread"]("synthetic", {"message_id": "outbound-first"}, clock[0])
    require(peer_unread(), "send did not show peer unread")
    require(ns["active_conversations_for_sidebar"]()[0]["has_peer_unread_message"] == 1, "sidebar omitted peer unread")
    clock[0] += 0.1
    ns["retain_read_receipt"](event)
    require(not peer_unread(), "conversation read report did not clear peer unread")
    clock[0] += 0.1
    ns["mark_conversation_peer_unread"]("synthetic", {"message_id": "outbound-first"}, clock[0])
    require(not peer_unread(), "same outbound echo reset peer unread")
    ns["mark_conversation_peer_unread"]("synthetic", {"message_id": "outbound-second"}, clock[0])
    require(peer_unread(), "next same-second send did not reset peer unread")
    ns["retain_read_receipt"]({"type": 11200, "data": {"content": "已读上报", "conversation_id": "other"}})
    require(peer_unread(), "other conversation receipt cleared state")
    clock[0] += 0.1
    ns["retain_read_receipt"](event)
    require(not peer_unread(), "identical report in next cycle did not clear state")
    clock[0] += 0.1
    ns["mark_conversation_peer_unread"]("synthetic", {}, clock[0])
    require(peer_unread(), "send without message ID not supported")
    ns["retain_read_receipt"]({"type": 11200, "data": {"text_content": "[已读上报]", "room_conversation_id": "synthetic"}})
    require(not peer_unread(), "room conversation read report did not clear state")
    clock[0] += 0.1
    ns["mark_conversation_peer_unread"]("synthetic", {"message_id": "outbound-third"}, clock[0])
    require(peer_unread(), "third cycle did not show peer unread")
    ns["retain_read_receipt"]({"type": 11200, "data": {"content": "已读上报"}})
    require(peer_unread(), "unscoped read report cleared unrelated state")
    ns["retain_read_receipt"](event)
    clock[0] += 0.1
    with connect() as conn:
        ns["mark_peer_unread_with_conn"](conn, "synthetic", clock[0] - 10, "late-response")
    require(not peer_unread(), "late success response overrode newer read report")
    clock[0] += 0.1
    ns["mark_conversation_peer_unread"]("synthetic", {"message_id": "success-after-read"}, clock[0])
    require(peer_unread(), "send success after a read report did not rearm state")
    new_send_at = clock[0]
    clock[0] -= 0.05
    ns["retain_read_receipt"](event)
    require(peer_unread(), "older delayed read report cleared a newer send")
    clock[0] = new_send_at + 0.1
    ns["retain_read_receipt"](event)
    require(not peer_unread(), "newer read report did not clear state")
    for excluded in ("SIM:synthetic", "PS:synthetic"):
        ns["mark_conversation_peer_unread"](excluded, {}, clock[0])
        require(not peer_unread(excluded), "simulation/personal conversation received WeCom unread state")
    require("storage-error" not in effects and effects.count("refresh") > 0, "status did not trigger refresh")
    print("PASS peer unread: send/read/send/read cycles, identical reports, same-second events, missing message ID, isolated conversations, duplicate echo and late response guards")


def verify_send_paths(tree):
    names = {"send_text", "send_image", "send_group_at_text"}
    definitions = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name in names]
    compiled = []
    for item in definitions:
        copy = ast.parse(ast.unparse(item)).body[0]
        copy.decorator_list = []
        compiled.append(copy)
    require(len(compiled) == len(names), "missing channel send paths")
    clock, outcomes, marks = [100.1], [False], []

    def command(*args, **kwargs):
        return {"ok": not outcomes[0], "message_id": "synthetic-send"}

    def validate(result):
        if not result.get("ok"):
            raise RuntimeError("synthetic channel rejection")
        return result

    class Response(io.BytesIO):
        def __init__(self):
            super().__init__(json.dumps(command()).encode())

    ns = {"json": json, "Path": Path, "now_ts": lambda: clock[0], "CONFIG": {"wecom_api": "http://127.0.0.1:9"},
          "is_simulation_chat": lambda value: False, "personal_wechat_enabled": lambda: False,
          "personal_conversation_parts": lambda value: None,
          "ensure_weiling_service_for_send": lambda: {"available": True},
          "client_id_for_conversation": lambda value: 1, "customer_ownership": lambda: None,
          "assert_proactive_transport_window": lambda value: None,
          "urllib": types.SimpleNamespace(request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda *args, **kwargs: Response())),
          "parse_weiling_response": json.loads, "ensure_weiling_success": validate,
          "weiling_exec_command": command,
          "mark_conversation_peer_unread": lambda conversation, result, sent: marks.append((conversation, sent))}
    exec(compile(ast.Module(body=compiled, type_ignores=[]), "<isolated-send-functions>", "exec"), ns)
    for name, arguments in (("send_text", ("synthetic", "hello")), ("send_image", ("synthetic", "synthetic.png")), ("send_group_at_text", ("synthetic", "hello", ["operator"]))):
        previous = len(marks)
        outcomes[0] = True
        try:
            ns[name](*arguments)
        except RuntimeError:
            pass
        else:
            raise AssertionError(name + " accepted channel failure")
        require(len(marks) == previous, name + " marked failed send unread")
        outcomes[0] = False
        ns[name](*arguments)
        require(len(marks) == previous + 1 and marks[-1] == ("synthetic", clock[0]), name + " success did not update conversation state")
        original_validate = ns["ensure_weiling_success"]
        def validate_then_advance(result):
            validated = original_validate(result)
            clock[0] += 0.1
            return validated
        ns["ensure_weiling_success"] = validate_then_advance
        ns[name](*arguments)
        require(marks[-1][1] == clock[0], name + " used request start rather than successful completion time")
        ns["ensure_weiling_success"] = original_validate
    print("PASS transport hooks: text/image/group-at successes mark unread at completion; rejected sends do not")


JS_SETUP = r'''
const assert = require("node:assert/strict");
const nodes = new Map(), storage = new Map();
function element() { return {textContent: "", innerHTML: "", scrollTop: 0,
  getBoundingClientRect: () => ({width: 600}), classList: {toggle(){},add(){},remove(){}}}; }
const $ = id => { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); };
const localStorage = {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value))};
const document = {visibilityState: "visible", hasFocus: () => focused};
let focused = true, renders = 0, currentId = "synthetic", conversations = [], currentMessages = [];
let conversationFilter = "all", conversationSearchTerm = "", conversationListMarkup = "";
const conversationReadCache = new Map(), conversationSectionLimits = new Map(), inboundSeenAt = new Map();
const config = {message_processing_start_at: 100};
const scheduleConversationRender = () => { renders++; };
const conversationSectionPageSize = 100, conversationRefreshTimeoutMs = 8000;
let conversationLoadPromise = null, conversationListEtag = "", inboundNotificationInitialized = false;
const showMessageNotification = () => {}, updateReplyComposerVisibility = () => {};
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = (item, key) => String(item[key] || "");
const item = {conversation_id: currentId, conversation_type: "private", display_name: "合成客户", last_inbound_message_at: 100, last_inbound_message_seq: 1, pending_review_count: 2, failed_reply_count: 9, has_unanswered_message: 1};
const message = {conversation_id: currentId, id: 1, direction: "in", received_at: 100, send_time: 100};
const fetch = async () => ({ok: true, status: 200, headers: {get: () => "synthetic-etag"}, json: async () => ({conversations: [item]})});
'''

JS_TESTS = r'''
(async () => {
  conversations = [item];
  assert.equal(isConversationUnread(item), true);
  await loadConversations();
  assert.equal(isConversationUnread(item), true, "list refresh cleared unopened message");
  assert.equal(storage.size, 0, "list refresh wrote viewing state");
  currentMessages = [];
  markDisplayedMessagesViewed();
  assert.equal(isConversationUnread(item), true, "empty/failed detail load marked viewed");
  currentMessages = [message];
  focused = false; markDisplayedMessagesViewed();
  assert.equal(isConversationUnread(item), true, "unfocused page cleared state");
  focused = true; document.visibilityState = "hidden"; markDisplayedMessagesViewed();
  assert.equal(isConversationUnread(item), true, "background page cleared state");
  document.visibilityState = "visible"; markDisplayedMessagesViewed();
  assert.equal(isConversationUnread(item), false, "displayed message stayed unviewed");
  item.last_inbound_message_seq = 2;
  assert.equal(isConversationUnread(item), true, "new message in same second lost");
  markDisplayedMessagesViewed();
  assert.equal(isConversationUnread(item), true, "old displayed data cleared new message");
  currentMessages.push({...message, id: 2}); markDisplayedMessagesViewed();
  assert.equal(isConversationUnread(item), false);
  assert.equal(isConversationUnread({...item, conversation_id: "other"}), true, "other conversation marked viewed");
  currentMessages = [{...message, id: 8, direction: "out"}, {...message, id: 9, send_time: 99}];
  markDisplayedMessagesViewed();
  assert.equal(storage.get(viewedMessageKey(currentId)), "2", "outbound/old message advanced viewing state");
  item.last_inbound_message_seq = 3;
  renderConversations();
  const markup = $("conversationList").innerHTML;
  assert(markup.includes("客户消息未查看"));
  assert(markup.includes("待确认 2"));
  assert(!markup.includes("未回复") && !markup.includes("失败 9"));
  assert(!markup.includes(">private<") && !markup.includes(">group<") && !markup.includes(">unknown<"));
  assert.equal($("unviewedMetric").textContent, "1");
  conversationFilter = "customer-unviewed"; renderConversations();
  assert($("conversationList").innerHTML.includes("合成客户"));
  currentMessages = [{...message, id: 3}]; markDisplayedMessagesViewed(); renderConversations();
  assert(!$("conversationList").innerHTML.includes("合成客户"));
  conversationFilter = "all";
  item.has_peer_unread_message = 1; renderConversations();
  assert($("conversationList").innerHTML.includes("对方未读"));
  markDisplayedMessagesViewed(); renderConversations();
  assert($("conversationList").innerHTML.includes("对方未读"), "opening conversation cleared peer unread");
  item.has_peer_unread_message = 0; renderConversations();
  assert(!$("conversationList").innerHTML.includes("对方未读"), "read report did not hide badge");
  item.has_peer_unread_message = 1; renderConversations();
  assert($("conversationList").innerHTML.includes("对方未读"), "next send did not show badge");
  assert($("conversationList").innerHTML.includes("待确认 2"));
  console.log("PASS frontend: list refresh/failed load/background guards, same-second arrivals, independent customer-view and peer-read badges, repeated peer-read cycle, labels and filter");
})().catch(error => {console.error(error); process.exitCode = 1;});
'''


def verify_frontend(source, html, node, directory):
    require('id="knowledgeReviewTarget"' not in html, "review IP label remains")
    require('data-conversation-filter="unanswered"' not in html and 'data-conversation-filter="failed"' not in html, "obsolete filters remain")
    names = ["readAtKey", "viewedMessageKey", "conversationReadAt", "conversationTimestamp", "conversationLastInboundAt",
             "markConversationRead", "isConversationUnread", "markDisplayedMessagesViewed", "messageTimestamp",
             "isSimulationConversation", "compareConversations", "conversationSectionKey", "isConversationSectionCollapsed",
             "loadConversations", "renderConversations"]
    script = directory / "visibility.cjs"
    script.write_text(JS_SETUP + "\n" + "\n".join(extract_js(source, name) for name in names) + "\n" + JS_TESTS, encoding="utf-8")
    subprocess.run([node, str(script)], check=True, timeout=15)
    selection = extract_js(source, "selectConversation")
    require("markConversationRead(" not in selection, "selection marks viewed before loading")
    loading = extract_js(source, "loadMessages")
    require(loading.index("renderMessages();") < loading.rindex("markDisplayedMessagesViewed();"), "viewing marker precedes message render")
    for index, inline in enumerate(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)):
        js = directory / f"dashboard-{index}.js"
        js.write_text(inline, encoding="utf-8")
        subprocess.run([node, "--check", str(js)], check=True, timeout=15)
    print("PASS dashboard script syntax, load ordering and removed controls")


def serve_preview(html, config, port):
    timestamp = int(datetime.now().timestamp())
    conversation = {"conversation_id": "synthetic-preview", "conversation_type": "private", "display_name": "合成客户 · 状态检查", "last_message": "谢谢，先这样", "last_message_at": timestamp, "last_inbound_message_at": timestamp, "last_inbound_message_seq": 1, "has_peer_unread_message": 1, "pending_review_count": 1, "failed_reply_count": 2, "has_unanswered_message": 1}
    controls = '''<div style="position:fixed;bottom:12px;right:12px;z-index:1000;background:white;padding:12px;border:1px solid #94a3b8;border-radius:8px"><span>仅合成数据：</span><a href="/dashboard?preview=send">模拟我方发送</a> · <a href="/dashboard?preview=read">模拟对方已读</a></div>'''
    html = html.replace("</body>", controls + "</body>")
    config = {**config, "auth_enabled": False, "send_mode": "dry_run", "auto_reply_enabled": False, "message_processing_start_at": timestamp - 10, "ai_runtime_url": "http://127.0.0.1:9"}
    message = {"id": 1, "message_id": "synthetic-message", "conversation_id": conversation["conversation_id"], "direction": "in", "sender_name": "合成客户", "content": "谢谢，先这样", "message_type": "text", "content_type": 0, "received_at": timestamp, "send_time": timestamp, "created_at": timestamp}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = unquote(urlparse(self.path).path)
            if path == "/dashboard":
                action = parse_qs(urlparse(self.path).query).get("preview", [""])[0]
                if action in {"send", "read"}:
                    conversation["has_peer_unread_message"] = int(action == "send")
                body = html.encode("utf-8")
                content_type = "text/html; charset=utf-8"
            else:
                payload = {}
                if path == "/api/conversations":
                    payload = {"conversations": [conversation]}
                elif path == "/api/config":
                    payload = config
                elif path.endswith("/messages"):
                    payload = {"messages": [message]}
                elif path == "/api/auth/status":
                    payload = {"enabled": False, "authenticated": True}
                elif path == "/api/reply-records":
                    payload = {"reply_records": [], "total": 0}
                elif path == "/api/conversation-events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b": synthetic-preview\n\n")
                    return
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                content_type = "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path = urlparse(self.path).path
            if path not in {"/preview/send", "/preview/read"}:
                self.send_error(405, "Synthetic preview only")
                return
            conversation["has_peer_unread_message"] = int(path == "/preview/send")
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"Preview: http://127.0.0.1:{server.server_port}/dashboard", flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key, default in USER_CONFIG.items():
        parser.add_argument("--" + key.replace("_", "-"), default=default, type=int if key == "port" else str)
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    source = Path(args.source).read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=args.source)
    data = literals(tree)
    if args.serve:
        serve_preview(data["DASHBOARD_HTML"], data["DEFAULT_CONFIG"], args.port)
        return
    with tempfile.TemporaryDirectory(prefix="conversation-visibility-") as temporary:
        directory = Path(temporary)
        verify_backend(tree, Path(args.schema).read_text(encoding="utf-8-sig"), directory)
        verify_send_paths(tree)
        verify_frontend(source, data["DASHBOARD_HTML"], args.node, directory)
    print("PASS targeted checks; no application import, real messages or remote services")


if __name__ == "__main__":
    main()
