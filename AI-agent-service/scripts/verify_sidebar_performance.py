"""Targeted offline integration checks; never import or start the SCRM app."""

USER_CONFIG = {
    "source": r"C:\project1\AI-agent-service\wecom_customer_service_demo.py",
    "cache_module": r"C:\project1\AI-agent-service\scrm_sidebar_cache.py",
    "node": "node",
    "temp_dir": None,
}

import argparse
import ast
from datetime import datetime, timedelta, timezone
import gzip
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def load_cache(path):
    spec = importlib.util.spec_from_file_location("sidebar_integration_cache", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def verify_backend(tree, cache_module, temp):
    names = {"sidebar_response_version", "sidebar_response_payload", "sidebar_cached_response",
             "parse_message_processing_start_time", "message_processing_start_timestamp"}
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    require({node.name for node in functions} == names, "missing sidebar functions")
    methods = [method for node in tree.body if isinstance(node, ast.ClassDef)
               for method in node.body if isinstance(method, ast.FunctionDef)
               and method.name == "write_conversation_list"]
    require(len(methods) == 1, "expected one HTTP sidebar method")
    extracted = ast.Module(body=functions + methods, type_ignores=[])
    clock = [100.0]
    cache = cache_module.SidebarResponseCache(clock=lambda: clock[0])
    db = temp / "synthetic.db"
    wal = Path(str(db) + "-wal")
    db.write_bytes(b"synthetic database version 1")
    sequence = [1]
    calls = {"build": 0, "close": 0}

    def build():
        calls["build"] += 1
        return [{"conversation_id": "synthetic-private", "display_name": "合成客户",
                 "conversation_type": "private", "version": calls["build"]}]

    def close_expired():
        calls["close"] += 1

    namespace = {
        "Path": Path, "DB_PATH": db, "CONFIG_LOCK": threading.Lock(),
        "CONFIG": {"message_processing_start_time": ""},
        "DEFAULT_CONFIG": {"message_processing_start_time": ""},
        "datetime": datetime, "timezone": timezone, "CHINA_TZ": timezone(timedelta(hours=8)),
        "configured_self_user_ids": lambda: {"synthetic-self"},
        "conversation_event_sequence": lambda: sequence[0],
        "MESSAGE_PROCESSING_STARTED_AT": 123,
        "SIDEBAR_RESPONSE_CACHE": cache,
        "active_conversations_for_sidebar": build,
        "close_expired_private_conversations": close_expired,
    }
    exec(compile(extracted, "extracted-sidebar-backend", "exec"), namespace)

    class FakeHandler:
        def __init__(self, headers):
            self.headers = headers
            self.wfile = io.BytesIO()
            self.response_headers = {}
            self.status = None
            self.ended = False

        def send_response(self, status):
            self.status = status

        def send_header(self, name, value):
            self.response_headers[name] = value

        def end_headers(self):
            self.ended = True

    def request(headers=None):
        handler = FakeHandler(headers or {})
        namespace["write_conversation_list"](handler)
        require(handler.ended, "HTTP headers not completed")
        require(handler.response_headers.get("Vary") == "Accept-Encoding", "missing Vary")
        require(handler.response_headers.get("Cache-Control") == "private, no-cache", "wrong cache policy")
        return handler, handler.response_headers, handler.wfile.getvalue()

    identity, headers, body = request()
    require(identity.status == 200, "identity status")
    require("Content-Encoding" not in headers, "identity unexpectedly encoded")
    require(headers.get("Content-Length") == str(len(body)), "identity length")
    require(headers.get("Content-Type") == "application/json; charset=utf-8", "JSON content type")
    require(json.loads(body)["conversations"][0]["display_name"] == "合成客户", "payload/unicode")
    etag = headers["ETag"]
    require(etag.startswith('W/"'), "shared representation ETag must be weak")
    cached = namespace["sidebar_cached_response"]()
    second, _, second_body = request()
    require(second_body == body and calls == {"build": 1, "close": 1}, "unchanged response rebuilt")
    require(namespace["sidebar_cached_response"]() is cached, "cache object not reused")
    for encoding, compressed in (("gzip", True), ("br, gzip;q=0.6", True),
                                 ("gzip;q=0", False), ("br, gzip;q=0, identity", False)):
        result, result_headers, result_body = request({"Accept-Encoding": encoding})
        require(result.status == 200, "encoded status")
        require((result_headers.get("Content-Encoding") == "gzip") == compressed, "gzip quality ignored")
        require(result_headers["Content-Length"] == str(len(result_body)), "encoded length")
        require((gzip.decompress(result_body) if compressed else result_body) == body, "encoded body mismatch")
        require(result_headers["ETag"] == etag, "identity/gzip ETags differ")
    for match in (etag, f'"other", {etag}', "*"):
        result, result_headers, result_body = request({"If-None-Match": match, "Accept-Encoding": "gzip"})
        require(result.status == 304 and result_body == b"", "304 must not write a body")
        require("Content-Length" not in result_headers, "304 must omit Content-Length")
        require("Content-Encoding" not in result_headers, "304 unexpectedly encoded")
        require(result_headers["ETag"] == etag, "304 missing ETag")
    require(calls["build"] == 1, "encoding/conditional requests rebuilt payload")
    print("PASS backend identity/gzip/q=0/ETag304/cache reuse")

    for path, data in ((db, b" database changed"), (wal, b"synthetic WAL created"),
                       (wal, b" WAL changed")):
        before = namespace["sidebar_response_version"]()
        previous = calls["build"]
        with path.open("ab") as output:
            output.write(data)
        require(namespace["sidebar_response_version"]() != before, "file change not versioned")
        namespace["sidebar_cached_response"]()
        require(calls["build"] == previous + 1, "DB/WAL change did not rebuild")
    before = namespace["sidebar_response_version"]()
    wal.unlink()
    require(namespace["sidebar_response_version"]() != before, "WAL removal not versioned")
    namespace["sidebar_cached_response"]()
    for change in (lambda: sequence.__setitem__(0, sequence[0] + 1),
                   lambda: namespace["CONFIG"].update(private_conversation_auto_close_hours=12)):
        previous = calls["build"]
        change()
        namespace["sidebar_cached_response"]()
        require(calls["build"] == previous + 1, "event/config change did not rebuild")
    previous = calls["build"]
    for clock[0] in (110, 120, 129.99):
        namespace["sidebar_cached_response"]()
        require(calls["build"] == previous, "10-second poll rebuilt before TTL")
    clock[0] = 130
    namespace["sidebar_cached_response"]()
    require(calls["build"] == previous + 1, "mocked TTL did not expire")
    require(calls["close"] == calls["build"], "payload did not execute expiry helper")
    print("PASS backend DB/WAL/event/config version changes and mocked TTL")

    previous = calls["build"]
    version = namespace["sidebar_response_version"]()
    namespace["CONFIG"]["message_processing_start_time"] = "2026-12-10T12:00:00+08:00"
    require(namespace["sidebar_response_version"]() != version, "Configured cutoff missing from cache version")
    fixed = namespace["sidebar_cached_response"]()
    require(calls["build"] == previous + 1, "Configured cutoff did not rebuild sidebar")
    version = namespace["sidebar_response_version"]()
    namespace["MESSAGE_PROCESSING_STARTED_AT"] += 3600
    require(namespace["sidebar_response_version"]() == version, "Restart moved fixed-cutoff cache version")
    require(namespace["sidebar_cached_response"]() is fixed, "Restart rebuilt fixed-cutoff response")
    for value in ("2026-12-10 12:00:00", "2026-12-10T04:00:00Z"):
        namespace["CONFIG"]["message_processing_start_time"] = value
        require(namespace["sidebar_response_version"]() == version, "Equivalent timezone spelling changed cutoff")
        require(namespace["sidebar_cached_response"]() is fixed, "Equivalent cutoff rebuilt response")
    for value in ("2026-12-10T13:00:00+08:00", ""):
        previous = calls["build"]
        version = namespace["sidebar_response_version"]()
        namespace["CONFIG"]["message_processing_start_time"] = value
        require(namespace["sidebar_response_version"]() != version, "Changed/cleared cutoff missing from cache key")
        namespace["sidebar_cached_response"]()
        require(calls["build"] == previous + 1, "Changed/cleared cutoff did not rebuild sidebar")
    require(namespace["message_processing_start_timestamp"]() == namespace["MESSAGE_PROCESSING_STARTED_AT"],
            "Cleared cutoff did not restore startup fallback")
    previous = calls["build"]
    namespace["MESSAGE_PROCESSING_STARTED_AT"] += 1
    namespace["sidebar_cached_response"]()
    require(calls["build"] == previous + 1, "Unconfigured startup change did not rebuild sidebar")
    require(calls["close"] == calls["build"], "Cutoff-triggered rebuild skipped expiry helper")
    print("PASS backend cutoff change/clear invalidation, timezone equality and restart stability")


def extract_js_function(source, name):
    start = re.search(rf"(?m)^    (?:async )?function {re.escape(name)}\(", source)
    if start is None:
        start = re.search(rf"(?m)^    const {re.escape(name)} = ", source)
    require(start is not None, f"missing JavaScript function {name}")
    line_end = source.index("\n", start.start())
    if source[start.start():line_end].rstrip().endswith(";"):
        return source[start.start():line_end]
    end = re.search(r"(?m)^    };?\s*$", source[line_end:])
    require(end is not None, f"missing end of JavaScript function {name}")
    return source[start.start():line_end + end.end()]


def source_between(source, start, end):
    offset = source.index(start)
    return source[offset:source.index(end, offset + len(start))]


JS_SETUP = r'''
const assert = require("node:assert/strict");
const nodes = new Map(), storage = new Map(), timers = new Map();
let nextTimerId = 1;
let writes = 0, fetches = 0, parses = 0, messageLoads = 0;
function fakeNode(dataset = {}) {
  let markup = "";
  return { dataset, handlers: {}, scrollTop: 37, textContent: "", value: "",
    classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, addEventListener(type, fn) { this.handlers[type] = fn; },
    get innerHTML() { return markup; }, set innerHTML(value) { markup = value; writes++; } };
}
const $ = (id) => { if (!nodes.has(id)) nodes.set(id, fakeNode()); return nodes.get(id); };
const filters = ["all", "pending"].map(conversationFilter => fakeNode({ conversationFilter }));
const document = { body: fakeNode(), querySelectorAll: () => filters };
const window = { innerWidth: 1440 };
const localStorage = { getItem: key => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, String(value)) };
const setTimeout = (fn, delay = 0) => {
  const id = nextTimerId++;
  timers.set(id, { fn, delay });
  return id;
};
const clearTimeout = id => timers.delete(id);
function flushTimers() {
  // Run one batch of zero-delay tasks; fetch watchdogs remain pending until cleared.
  for (const [id, timer] of [...timers]) {
    if (timer.delay !== 0 || !timers.has(id)) continue;
    timers.delete(id);
    timer.fn();
  }
}
const esc = value => String(value ?? "").replace(/[&<>\"]/g, character =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[character]);
const fmt = (item, key) => String(item[key] || 0);
const noop = () => {};
const stopMessageNotification = noop, setMessageFeedbackOpen = noop, resetSupportDraft = noop;
const renderManualReplyImages = noop, setReplyDockMode = noop, applyLayoutCollapse = noop;
const updateSimulationTimingHint = noop, setManualReplyCollapsed = noop, showMessageNotification = noop;
const dryRunText = () => "synthetic", layoutCollapsedKey = side => `layout:${side}`;
let messageResolve;
const loadMessages = () => { messageLoads++; return new Promise(resolve => { messageResolve = resolve; }); };
const loadPendingReviews = async () => {}, loadRecords = async () => {}, loadNeeds = async () => {};
const loadMembers = async () => {}, loadAiProgress = async () => {}, loadFeedbackRecords = async () => {};
let conversations = [], currentId = "", conversationListMarkup = "";
let conversationSearchTerm = "", conversationFilter = "all", conversationRenderTimer = null;
let conversationLoadPromise = null, conversationListEtag = "", inboundNotificationInitialized = false;
const conversationRefreshTimeoutMs = 8000, conversationSectionPageSize = 100;
const conversationSectionLimits = new Map(), conversationReadCache = new Map(), inboundSeenAt = new Map();
let manualReplyImages = [], aiDraftAutoValue = "", currentReplyProgress = {}, aiReplyWaitStartedAt = 0;
let aiReplyWaitRecordId = null, simulationReplyRecords = [], messagesPayloadSignature = "";
let recordsPayloadSignature = "", pendingPayloadSignature = "", currentPendingRecords = [];
let pendingReviewLoadState = "idle", aiProgressRequestId = 0;
let replyComposerState = "", activeAiReply = null, replyDecisionBusy = false, replyDockMode = "";
let replyComposerView = "ai", replyComposerViewExplicit = false, manualReplyDraft = null;
let activeMessageId = "", activeRecordId = "", recordsPage = 1, feedbackPage = 1, needsPage = 1;
let initialUnreadAnchorAt = 0, activeRightTab = "records";
let fetchPlan = () => { throw new Error("unexpected fetch"); };
const fetch = (...args) => { fetches++; return fetchPlan(...args); };
'''

JS_TESTS = r'''
const synthetic = Array.from({length: 3358}, (_, index) => ({
  conversation_id: `synthetic-${String(index).padStart(4, "0")}`,
  conversation_type: index < 73 ? "private" : "group",
  display_name: index === 3357 ? "unique-tail-customer" : `Synthetic ${index}`,
  last_message: "synthetic only", last_message_at: 10000 - index,
  last_inbound_message_at: 0, pending_review_count: index === 3357 ? 1 : 0,
}));
const itemButtons = () => [...$("conversationList").innerHTML.matchAll(/<button class="conversation [^>]*data-id="([^"]+)"/g)].map(match => match[1]);
const countSection = type => itemButtons().filter(id => synthetic.find(item => item.conversation_id === id).conversation_type === type).length;
const click = (selector, dataset) => $("conversationList").handlers.click({ target: {
  closest: query => query === selector ? { dataset } : null,
}});
const search = value => { $("conversationSearch").handlers.input({target: {value}}); flushTimers(); };
function reply(status = 200) {
  return {status, ok: status === 200, statusText: "synthetic failure",
    headers: {get: key => key === "ETag" ? 'W/"synthetic-etag"' : null},
    json: async () => { parses++; assert.notEqual(status, 304, "304 parsed JSON"); return {conversations: synthetic}; }};
}
(async () => {
  conversations = synthetic;
  scheduleConversationRender(); scheduleConversationRender();
  assert.equal(writes, 0, "render ran before next task");
  assert.equal(timers.size, 1, "same-tick renders not coalesced");
  assert.equal(timers.get(conversationRenderTimer).delay, 0, "render timer is not immediate");
  flushTimers();
  assert.equal(conversationRenderTimer, null, "render timer not released");
  assert.equal(timers.size, 0, "render timer remained pending");
  assert.equal(conversations.length, 3358);
  assert.equal($("conversationCount").textContent, "3358");
  assert.equal(countSection("private"), 73);
  assert.equal(countSection("group"), 100);
  assert.equal($("conversationList").scrollTop, 37);
  const initialWrites = writes;
  renderConversations();
  assert.equal(writes, initialWrites, "identical markup reassigned DOM");
  scheduleConversationRender(); scheduleConversationRender();
  assert.equal(timers.size, 1, "render scheduling not coalesced"); flushTimers();
  assert.equal(conversationRenderTimer, null, "render timer not reusable");
  click("[data-section]", {section: "group"}); flushTimers();
  assert.equal(countSection("group"), 0, "collapsed section retained item buttons");
  click("[data-section]", {section: "private"}); flushTimers();
  assert.equal(itemButtons().length, 0, "collapsed sections rendered items");
  click("[data-section]", {section: "group"}); flushTimers();
  click("[data-section]", {section: "private"}); flushTimers();
  click("[data-more-section]", {moreSection: "group"}); flushTimers();
  assert.equal(countSection("group"), 200, "more did not add 100");
  search("unique-tail-customer");
  assert.deepEqual(itemButtons(), ["synthetic-3357"], "search ignored full dataset tail");
  search("");
  assert.equal(countSection("group"), 100, "search did not reset paging");
  filters[1].handlers.click(); flushTimers();
  assert.deepEqual(itemButtons(), ["synthetic-3357"], "pending filter missed tail");
  filters[0].handlers.click(); flushTimers();
  assert.equal(fetches, 0, "local search/filter/collapse fetched data");
  console.log("PASS frontend 3358 items, section 100/200, collapse 0, full search/filter, no fetch");

  const selected = selectConversation("synthetic-3357");
  assert.equal(messageLoads, 1, "messages did not load immediately on selection");
  assert.equal(fetches, 0, "selection reloaded conversations");
  assert.equal(currentId, "synthetic-3357");
  messageResolve(); await selected; flushTimers();
  assert(itemButtons().includes("synthetic-3357"), "selected tail absent from page");
  console.log("PASS frontend selection starts messages immediately without list fetch");

  currentId = "";
  let releaseFetch;
  fetchPlan = () => new Promise(resolve => { releaseFetch = resolve; });
  const first = loadConversations(), second = loadConversations();
  assert.equal(fetches, 1, "concurrent loads duplicated fetch");
  releaseFetch(reply()); await Promise.all([first, second]); flushTimers();
  assert.equal(parses, 1); assert.equal(conversationLoadPromise, null);
  const beforeWrites = writes, beforeConversations = conversations;
  fetchPlan = async (_url, options) => {
    assert.equal(options.headers["If-None-Match"], 'W/"synthetic-etag"'); return reply(304);
  };
  await loadConversations();
  assert.equal(parses, 1, "304 parsed response");
  assert.equal(timers.size, 0, "304 scheduled render or leaked watchdog");
  assert.equal(conversationRenderTimer, null, "304 retained render timer");
  assert.equal(writes, beforeWrites, "304 rendered DOM");
  assert.equal(conversations, beforeConversations, "304 replaced data");
  console.log("PASS frontend shared fetch and 304 without parse/render");

  for (const status of ["network", "http"]) {
    fetchPlan = status === "network" ? async () => { throw new Error("synthetic network failure"); }
      : async () => reply(503);
    await assert.rejects(loadConversations());
    assert.equal(conversationLoadPromise, null, "failed promise retained");
    fetchPlan = async () => reply();
    await loadConversations(); flushTimers();
    assert.equal(conversationLoadPromise, null, "recovery promise retained");
  }
  assert.equal(timers.size, 0, "fetch failure/recovery leaked timers");
  console.log("PASS frontend network/HTTP failure releases promise and recovers");
})().catch(error => { console.error(error); process.exitCode = 1; });
'''


def verify_frontend(source, node, temp):
    names = [
        "readAtKey", "viewedMessageKey", "conversationReadAt", "conversationTimestamp", "conversationLastInboundAt",
        "markConversationRead", "isConversationUnread", "compareConversations", "conversationSectionKey",
        "isConversationSectionCollapsed", "toggleConversationSection", "isSimulationConversation",
        "loadConversations", "scheduleConversationRender", "renderConversations", "selectConversation",
    ]
    snippets = [extract_js_function(source, name) for name in names]
    list_listener = source_between(source, '    $("conversationList").addEventListener("click",',
                                   '    const setConversationRefreshStatus')
    local_listeners = source_between(source, '    $("conversationSearch").addEventListener("input",',
                                    '    document.querySelectorAll("[data-right-tab]")')
    local_operations = [extract_js_function(source, name) for name in (
        "conversationSectionKey", "isConversationSectionCollapsed", "toggleConversationSection", "selectConversation",
    )]
    for snippet in [*local_operations, list_listener, local_listeners]:
        require(not re.search(r"\b(?:fetch|api|loadConversations|refreshConversationList)\s*\(", snippet),
                "local sidebar operation contains a list/network load")
    script = temp / "verify_sidebar_frontend.cjs"
    script.write_text(JS_SETUP + "\n" + "\n".join(snippets)
                      + "\n" + list_listener + local_listeners + JS_TESTS, encoding="utf-8")
    subprocess.run([node, "--check", str(script)], check=True, timeout=15)
    subprocess.run([node, str(script)], check=True, timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in USER_CONFIG:
        parser.add_argument("--" + key.replace("_", "-"), default=USER_CONFIG[key])
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    source = Path(args.source).read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=args.source)
    module = load_cache(Path(args.cache_module).resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix="sidebar-integration-", dir=args.temp_dir) as directory:
        temp = Path(directory)
        verify_backend(tree, module, temp)
        verify_frontend(source, args.node, temp)
    print("PASS all offline sidebar integration checks; no app import or network")


if __name__ == "__main__":
    main()
