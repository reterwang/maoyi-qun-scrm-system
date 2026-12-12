"""The human-facing Trace page must coexist with the original JSON API."""

from pathlib import Path
from types import SimpleNamespace
import json
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.config import Settings


@pytest.fixture
def trace_api(monkeypatch):
    settings = Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                        knowledge_business_groups_json="[]", weknora_enabled=False,
                        allow_remote_knowledge_writes=False)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    import app.main as main
    stored = {"trace": {"trace_id": "synthetic-trace", "workflow_generation": "merged", "query": "Synthetic question",
                         "status": "completed", "final_action": "reply", "final_answer": "Synthetic answer",
                         "elapsed_ms": 1234, "request_json": {}, "response_json": {}},
              "nodes": [{"sequence": 1, "node_name": "retrieval", "status": "completed",
                         "elapsed_ms": 100, "input_json": {},
                         "output_json": {"retrieved_documents": [{"document_id": "synthetic-doc", "chunk_id": "synthetic-chunk",
                                                                  "source": "Synthetic source", "content": "Synthetic evidence"}]} }]}
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(get=lambda trace_id: stored if trace_id == "synthetic-trace" else None))
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(find_gap_for_trace=lambda *args: None))
    client = TestClient(main.app)
    try:
        yield client, stored
    finally:
        client.close()


def test_trace_page_returns_html_and_keeps_json_api_accessible(trace_api):
    client, stored = trace_api
    page = client.get("/traces/synthetic-trace", headers={"Authorization": "Bearer expired"})
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "no-store"
    assert "Trace 执行详情" in page.text and "检索证据" in page.text
    api = client.get("/api/traces/synthetic-trace")
    assert api.status_code == 200 and api.headers["content-type"].startswith("application/json")
    assert api.headers["cache-control"] == "no-store"
    assert api.json() == stored


def test_new_trace_labels_workflow_and_legacy_redirect_are_explicit(trace_api):
    client, _ = trace_api
    html = client.get("/traces/synthetic-trace").text
    assert 'understand_and_decide:"理解与处理判断"' in html
    assert 'direct:"直接生成回答"' in html and 'rag:"检索知识后回答"' in html and 'stop:"结束本轮处理"' in html
    assert 'pieces.push("代码出口："' in html
    assert 'skill_router:"选择业务技能"' not in html
    assert 'addMeta($("answerMeta"), "技能"' not in html
    assert 'payload.trace.workflow_generation || "legacy"' in html
    assert 'window.location.replace("/traces/legacy/"' in html
    assert 'id="versionSwitch"' in html and 'aria-label="切换旧版 Trace"' in html
    assert 'href="/traces/legacy"' in html and 'href="/flow/legacy"' not in html
    assert '$("versionSwitch").href = "/traces/legacy" + new URL($("listLink").href, window.location.origin).search;' in html


@pytest.mark.parametrize("path", ["/traces/synthetic-trace", "/traces/legacy/synthetic-old"])
def test_embedded_detail_keeps_data_actions_and_removes_presentation_query(trace_api, path):
    client, _ = trace_api
    page = client.get(path + "?embed=1")
    assert page.status_code == 200
    assert 'get("embed") === "1" && window.self !== window.top' in page.text
    assert 'classList.add("trace-embedded")' in page.text
    assert '.trace-embedded header nav > a:not(#rawLink)' in page.text
    assert 'id="rawLink"' in page.text and 'id="refreshButton"' in page.text
    assert page.text.count('params.delete("embed")') == 2
    assert "输入数据（执行前状态）" in page.text and "检索证据" in page.text


def test_legacy_trace_keeps_old_node_rendering_and_safe_list_return(trace_api):
    client, _ = trace_api
    html = client.get("/traces/legacy/synthetic-old").text
    assert 'event_understanding:"理解问题与意图"' in html
    assert 'boundary:"业务边界判断"' in html and 'skill_router:"选择业务技能"' in html
    assert "understand_and_decide" not in html
    assert 'return "/api/legacy/traces/" + encodeURIComponent(id)' in html
    assert 'listUrl.origin === window.location.origin && listUrl.pathname === "/traces/legacy"' in html
    listing = client.get("/traces/legacy").text
    assert 'listEndpoint:"/api/legacy/traces", listPath:"/traces/legacy"' in listing
    assert 'encodeURIComponent("/traces/legacy" + location.search)' in listing


def test_trace_not_found_has_page_shell_and_explicit_api_status(trace_api):
    client, _ = trace_api
    assert client.get("/traces/no-such-trace").status_code == 200
    response = client.get("/api/traces/no-such-trace")
    assert response.status_code == 404
    assert response.json()["detail"] == "trace not found"


def test_trace_page_does_not_embed_trace_ids_as_html(trace_api):
    client, _ = trace_api
    from app.main import TEST_CONSOLE_PATH, TRACE_CONSOLE_PATH
    page = client.get("/traces/%3Cscript%3Esynthetic%3C%2Fscript%3E")
    # Slash-bearing identifiers may not match the route; valid path segments never
    # become server-rendered JavaScript or HTML either.
    assert page.status_code in (200, 404)
    html = TRACE_CONSOLE_PATH.read_text(encoding="utf-8")
    assert "element.innerHTML" not in html
    assert "textContent" in html and "encodeURIComponent(id)" in html
    console = TEST_CONSOLE_PATH.read_text(encoding="utf-8")
    assert 'reviewUrl("/traces/" + encodeURIComponent(options.result.trace_id))' in console
    assert 'link.href = "/api/traces/"' not in console


def test_actual_model_messages_use_saved_requests_and_preserve_missing_empty_distinction():
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    render_nodes = html.split("function renderNodes(", 1)[1].split("function renderEvidence(", 1)[0]
    assert "const requests = node.model_requests_json;" in render_nodes
    assert 'const modelMessages = !Array.isArray(requests) ? "未记录"' in render_nodes
    assert 'requests.length ? requests : "未发送模型HTTP请求（如固定规则或模拟路径）"' in render_nodes
    assert 'jsonDetails("实际模型消息（HTTP 提交记录）", node.node_name === "mcp_ask"' in render_nodes
    assert '"MCP工具调用在独立面板展示，不是本地模型HTTP请求。" : modelMessages' in render_nodes
    assert 'jsonDetails("输入数据（执行前状态）", node.input_json)' in render_nodes
    assert "requests.sort(" not in render_nodes and "requests.reverse(" not in render_nodes


def test_actual_model_messages_keep_lazy_json_text_rendering():
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    details = html.split("function jsonDetails(", 1)[1].split("function collectEvidence(", 1)[0]
    assert 'details.addEventListener("toggle"' in details
    assert 'details.open && !details.querySelector("pre")' in details
    assert 'details.append(element("pre", printable(value)))' in details
    assert 'node.textContent = String(text)' in html
    assert "innerHTML" not in html and "insertAdjacentHTML" not in html


def test_evidence_image_extraction_handles_markup_duplicates_and_unusable_sources():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the browser-side image parser")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    parser = html.split("    function decodeImageText(", 1)[1].split("    function renderEvidenceImages(", 1)[0]
    samples = [
        '![Markdown](https://images.example.test/photo.png)\n<img src="https://images.example.test/photo.png" alt="Duplicate">',
        '<img name="screen.png" src="internal-resource-token"><img alt="Missing">',
        '<img src="javascript:alert(1)"><img src="data:image/png;base64,synthetic"><img src="file:///private.png"><img src="//images.example.test/photo.png">',
        '[ordinary link](https://images.example.test/photo.png) and screenshot.png',
        '<img src="https://images.example.test/a.png?width=200&amp;height=100" alt="A &amp; B" onerror="alert(1)">',
        '![A \\] label](<https://images.example.test/a(b).png> "caption")',
        '<img src="https://user:password@images.example.test/private.png">',
        '\n'.join(f'![{index}](https://images.example.test/{index}.png)' for index in range(11)),
    ]
    source = "function decodeImageText(" + parser + "\nconsole.log(JSON.stringify(" + json.dumps(samples) + ".map(extractEvidenceImages)));"
    result = subprocess.run([node, "-"], input=source, text=True, capture_output=True, check=True, encoding="utf-8")
    rows = json.loads(result.stdout)
    assert rows[0] == [{"url": "https://images.example.test/photo.png", "label": "Markdown", "status": "ready"}]
    assert [item["status"] for item in rows[1]] == ["unresolved", "unresolved"]
    assert [item["source_path"] for item in rows[1]] == ["internal-resource-token", ""]
    assert all(item["status"] == "unsupported" and item["url"] == "" for item in rows[2])
    assert rows[3] == []
    assert rows[4] == [{"url": "https://images.example.test/a.png?width=200&height=100", "label": "A & B", "status": "ready"}]
    assert rows[5] == [{"url": "https://images.example.test/a(b).png", "label": "A ] label", "status": "ready"}]
    assert rows[6][0]["status"] == "unsupported" and rows[6][0]["url"] == ""
    assert len(rows[7]) == 10


def test_evidence_image_lifecycle_handles_success_failure_and_timeout():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the browser-side image renderer")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    renderer = "function decodeImageText(" + html.split("    function decodeImageText(", 1)[1].split("    function renderEvidence(", 1)[0]
    harness = r'''
const assert = require("node:assert/strict");
let timers, observerCallback;
function element(tag, text, className = "") {
  const events = {};
  return {tag, textContent:text, className, children:[], hidden:false,
    classList:{add(){}},
    append(...children) { this.children.push(...children); },
    setAttribute(name, value) { this[name] = value; },
    addEventListener(name, callback) { events[name] = callback; },
    events,
  };
}
function setTimeout(callback, delay) { assert.equal(delay, 15000); timers.push(callback); return callback; }
function clearTimeout(callback) { timers = timers.filter(item => item !== callback); }
const location = {pathname:"/traces/test-trace"};
class IntersectionObserver {
  constructor(callback) { observerCallback = callback; }
  observe() {}
  disconnect() {}
}
'''
    cases = r'''
function render() {
  timers = [];
  const card = element("article");
  renderEvidenceImages(card, '![Preview](https://images.example.test/photo.png)');
  const figure = card.children[0].children[1];
  const status = figure.children[1], link = figure.children[2], image = link.children[0];
  assert.equal(image.src, undefined);
  observerCallback([{isIntersecting:true}]);
  assert.equal(image.src, "https://images.example.test/photo.png");
  assert.equal(image.referrerPolicy, "no-referrer");
  assert.equal(link.target, "_blank");
  assert.equal(link.rel, "noopener noreferrer");
  assert.equal(timers.length, 1);
  return {status, image};
}
let state = render();
state.image.events.load();
assert.equal(state.status.hidden, true);
assert.equal(state.image.hidden, false);
assert.equal(timers.length, 0);
state = render();
state.image.events.error();
assert.equal(state.image.hidden, true);
assert.match(state.status.textContent, /图片加载失败/);
assert.equal(timers.length, 0);
state = render();
timers[0]();
assert.equal(state.image.hidden, true);
assert.match(state.status.textContent, /图片加载超时/);
state.image.events.load();
assert.equal(state.image.hidden, false);
assert.equal(state.status.hidden, true);
const unresolved = element("article");
renderEvidenceImages(unresolved, '<img src="internal-token" alt="Internal">');
assert.equal(unresolved.children[0].children[1].children[1].textContent, "缺少可访问图片地址");
assert.equal(unresolved.children[0].children[1].children.length, 2);
const asset = "a".repeat(64) + ".png";
assert.equal(traceImageAddress("/api/traces/test-trace/media/" + asset), "/api/traces/test-trace/media/" + asset);
assert.equal(traceImageAddress("/api/traces/another-trace/media/" + asset), "");
assert.equal(traceImageAddress("https://outside.example.test/image.png"), "");
assert.equal(traceImageAddress("//outside.example.test/image.png"), "");
const stored = element("article");
renderEvidenceImages(stored, "", [{url:"/api/traces/test-trace/media/" + asset, caption:"Stored image"}]);
assert.equal(stored.children[0].children[1].children[0].textContent, "Stored image");
const localMedia = [{asset_id:asset, url:"/api/traces/test-trace/media/" + asset, title:"query.png"}];
const resolved = element("article");
renderEvidenceImages(resolved, '![query](图片和附件/query.png)', [],
  [{source_path:"图片和附件/query.png", filename:"query.png", status:"resolved", asset_ids:[asset]}], localMedia);
assert.equal(resolved.children[0].children.length, 2);
assert.equal(resolved.children[0].children[1].children[2].children[0].src, localMedia[0].url);
const missing = element("article");
renderEvidenceImages(missing, '![missing](图片和附件/mini-ai%202.png)', [],
  [{source_path:"图片和附件/mini-ai%202.png", filename:"mini-ai 2.png", status:"missing", asset_ids:[]}], localMedia);
assert.equal(missing.children[0].children[1].children[1].textContent, "同一知识库未找到对应图片文件");
'''
    subprocess.run([node, "-"], input=harness + renderer + cases, text=True, capture_output=True, check=True, encoding="utf-8")


def test_document_assets_v1_helper_preserves_metadata_locations_and_local_identity():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the document asset helpers")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    helpers = "function traceImageAddress(" + html.split("    function traceImageAddress(", 1)[1].split("    function renderDocumentAssets(", 1)[0]
    cases = r'''
const assert = require("node:assert/strict");
const location = {pathname:"/traces/test-trace"};
const asset = "a".repeat(64) + ".png", other = "b".repeat(64) + ".png";
const url = "/api/traces/test-trace/media/" + asset;
const unsafe = "javascript:alert('synthetic')";
const evidenceLocation = "第 23 页\n" + "完整证据位置 / ".repeat(200) + "末尾锚点";
const doc = {schema_version:"document-assets.v1", document_id:"doc-a",
  image:[{resource_id:"img-1", caption:"资源一说明", status:"ready", url_status:"available", url:unsafe},
    {resource_id:"img-2", caption:"同字节的资源二", status:"ready", url_status:"available", url:"https://outside.example.test/private.png"},
    {resource_id:"img-missing", caption:"只有来源声明", status:"ready", url_status:"available", url:unsafe},
    {resource_id:"img-invalid", caption:"非法本机地址", status:"ready", url_status:"available"}],
  attachments:[{resource_id:"file-1", name:"合成附件.pdf", parse_status:"parsed", url_status:"missing", url:unsafe},
    {resource_id:"file-2", name:"缺失附件.zip", parse_status:"failed", url_status:"unavailable", resource_status:"missing", url:unsafe}],
  evidence:[{type:"attachment", resource_id:"file-1", location:evidenceLocation, resource_status:"resolved"},
    {type:"image", resource_id:"unknown", location:{page:27, section:["完整", "对象位置"]}, resource_status:"missing"},
    ...["conflict", "type_mismatch", "invalid_type"].map(resource_status => ({type:"image", resource_id:"bad", location:"附录", resource_status}))],
  asset_diagnostics:[{resource_id:"img-missing", reason:"local_media_missing"}, {reason:"invalid_resource"}]};
const media = [
  {document_id:"doc-a", resource_id:"img-1", asset_id:asset, url, caption:"原始图片说明"},
  {document_id:"doc-a", resource_id:"img-2", asset_id:asset, url},
  {document_id:"doc-b", resource_id:"img-missing", asset_id:asset, url},
  {document_id:"doc-a", resource_id:"img-invalid", asset_id:asset, url:unsafe},
];
const view = documentAssetView(doc, media);
assert.equal(view.images.length, 4);
assert.deepEqual(view.images.map(image => image.status), ["pending", "pending", "missing", "missing"]);
assert.equal(view.images[0].url, url);
assert.equal(view.images[0].label, "资源一说明");
assert.equal(view.images[1].resource_id, "img-2");
assert.equal(view.images[2].url, "");
assert.match(view.images[2].message, /本机图片缺失/);
assert.match(view.images[3].message, /本机图片不可用/);
assert.match(view.attachments[0].metadata, /解析状态：已解析.*地址状态：资源缺失/);
assert.equal(view.attachments[0].label, "合成附件.pdf");
assert.equal(view.attachments[1].message, "资源缺失");
assert.equal(view.evidence[0].type, "附件");
assert.equal(view.evidence[0].location, evidenceLocation);
assert.equal(view.evidence[1].location, JSON.stringify(doc.evidence[1].location, null, 2));
assert.deepEqual(view.evidence.map(item => item.message), ["资源已匹配", "资源缺失", "资源冲突", "资源类型不匹配", "证据类型无效"]);
assert.deepEqual(view.diagnostics, [{resource_id:"img-missing", reason:"local_media_missing"}, {resource_id:"", reason:"invalid_resource"}]);
assert.ok(!JSON.stringify(view).includes(unsafe));
assert.ok(!JSON.stringify(view).includes("outside.example.test"));
assert.notEqual(evidenceMediaKey(media[0]), evidenceMediaKey(media[1]));
assert.notEqual(evidenceMediaKey(media[0]), evidenceMediaKey({...media[0], document_id:"doc-b"}));
for (const invalidUrl of ["https://outside.example.test/private.png", "//outside.example.test/a.png",
  "file:///private.png", "data:image/png;base64,synthetic", "/api/traces/other/media/" + asset,
  "/api/traces/test-trace/input-media/" + asset, "/api/traces/test-trace/media/" + other]) {
  const invalid = documentAssetView({...doc, image:[doc.image[0]]}, [{...media[0], url:invalidUrl}]).images[0];
  assert.equal(invalid.url, "");
  assert.equal(invalid.status, "missing");
}
const conflict = documentAssetView({...doc, image:[doc.image[0]]}, [media[0], {...media[0], asset_id:other, url:"/api/traces/test-trace/media/" + other}]);
assert.equal(conflict.images[0].status, "conflict");
assert.equal(conflict.images[0].url, "");
const missingId = documentAssetView({document_id:"doc-a", image:[{caption:"未提供编号", status:"ready"}], attachments:[{name:"无编号附件"}]});
assert.match(missingId.images[0].message, /缺少 resource_id/);
assert.equal(missingId.attachments[0].status, "missing");
'''
    subprocess.run([node, "-"], input=helpers + cases, text=True, capture_output=True, check=True, encoding="utf-8")


def test_document_assets_v1_rendering_uses_safe_text_and_keeps_each_resource_owner():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the document asset renderer")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    renderer = "function decodeImageText(" + html.split("    function decodeImageText(", 1)[1].split("    async function renderTrace(", 1)[0]
    harness = r'''
const assert = require("node:assert/strict");
const location = {pathname:"/traces/test-trace"};
const timers = new Set();
function setTimeout(callback, delay) { assert.equal(delay, 15000); timers.add(callback); return callback; }
function clearTimeout(callback) { timers.delete(callback); }
function element(tag, text, className = "") {
  const events = {};
  return {tag, textContent:text, className, children:[], hidden:false, events,
    classList:{add(){}}, append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    setAttribute(name, value) { this[name] = value; },
    addEventListener(name, callback) { events[name] = callback; }};
}
const target = element("div");
function $(id) { assert.equal(id, "evidence"); return target; }
function walk(node) { return [node, ...node.children.flatMap(walk)]; }
function text(node) { return walk(node).map(item => item.textContent || "").join("\n"); }
'''
    cases = r'''
const asset = "a".repeat(64) + ".png";
const url = "/api/traces/test-trace/media/" + asset;
const unsafe = "javascript:alert('synthetic')", remote = "https://outside.example.test/private.png";
const caption = '<img src=x onerror="alert(1)"> 字面说明';
const longLocation = "第 8 页\n" + "不截断的完整位置 ".repeat(200) + "终点";
const doc = {schema_version:"document-assets.v1", document_id:"doc-a", source:"合成文档 A",
  content:'![旧引用](图片和附件/query.png) ![外部引用](' + remote + ')',
  image:[{resource_id:"img-1", caption, status:"ready", url_status:"available", url:unsafe},
    {resource_id:"img-2", caption:"相同字节第二资源", status:"ready", url_status:"available"},
    {resource_id:"img-absent", caption:"未下载", status:"ready", url_status:"available", url:remote}],
  attachments:[{resource_id:"file-1", name:"附件 <script>synthetic</script>.pdf", parse_status:"failed", url_status:"unavailable", resource_status:"missing", url:unsafe}],
  evidence:[{type:"attachment", resource_id:"file-1", location:longLocation, resource_status:"missing"}],
  asset_diagnostics:[{resource_id:"img-absent", reason:"local_media_missing"}]};
const media = [{document_id:"doc-a", resource_id:"img-1", asset_id:asset, url},
  {document_id:"doc-a", resource_id:"img-2", asset_id:asset, url},
  {document_id:"doc-b", resource_id:"img-1", asset_id:asset, url}];
const docB = {...doc, document_id:"doc-b", source:"合成文档 B", image:[{resource_id:"img-1", caption:"B 文档图片", status:"ready"}]};
renderEvidence([doc, docB], media, [{parent_document_id:"doc-a", source_path:"图片和附件/query.png", status:"resolved", asset_ids:[asset]}]);
assert.equal(target.children.length, 2);
assert.ok(text(target.children[0]).includes("附件 <script>synthetic</script>.pdf"));
assert.ok(text(target.children[0]).includes("解析状态：失败 · 地址状态：不可用"));
assert.ok(text(target.children[0]).includes("资源缺失"));
assert.ok(text(target.children[0]).includes("仅展示元数据与证据，不提供下载"));
assert.ok(text(target.children[0]).includes("位置：" + longLocation));
assert.ok(text(target.children[0]).includes(caption + " · resource_id：img-1"));
assert.ok(text(target.children[0]).includes("local_media_missing"));
const figures = walk(target).filter(item => item.tag === "figure");
assert.equal(figures.length, 4);
assert.deepEqual(figures.map(item => item["data-resource-id"]), ["img-1", "img-2", "img-absent", "img-1"]);
assert.deepEqual(figures.map(item => item["data-document-id"]), ["doc-a", "doc-a", "doc-a", "doc-b"]);
assert.deepEqual(figures.map(item => item["data-status"]), ["pending", "pending", "missing", "pending"]);
const previews = walk(target).filter(item => item.tag === "img");
const links = walk(target).filter(item => item.tag === "a");
assert.equal(previews.length, 3);
assert.equal(links.length, 3);
assert.ok(previews.every(item => item.src === url));
assert.ok(links.every(item => item.href === url));
assert.ok(!walk(target).some(item => item.tag === "script"));
assert.ok(!walk(target).some(item => item.href === unsafe || item.src === unsafe || item.href === remote || item.src === remote));
assert.ok(!JSON.stringify(target).includes(unsafe));
previews[0].events.load();
assert.equal(figures[0]["data-status"], "ready");
assert.match(text(figures[0]), /本机图片可用（ready）/);
previews[1].events.error();
assert.equal(figures[1]["data-status"], "unavailable");
assert.match(text(figures[1]), /本机图片不可用或文件已缺失/);
for (const timer of [...timers]) timer();
assert.equal(figures[3]["data-status"], "unavailable");
assert.match(text(figures[3]), /本机图片加载超时/);
previews[2].events.load();
assert.equal(figures[3]["data-status"], "ready");
assert.equal(timers.size, 0);
// The old image summary and URL parser remain available for historical records.
const legacy = element("article");
renderEvidenceImages(legacy, '![旧图片](https://images.example.test/old.png)');
assert.equal(legacy.children[0].children[0].textContent, "知识图片 · 最多预览 10 张");
assert.equal(walk(legacy).find(item => item.tag === "figcaption").textContent, "旧图片");
assert.equal(walk(legacy).find(item => item.tag === "img").src, "https://images.example.test/old.png");
const oldDocs = [{document_id:"doc-a", content:"旧文档"}, {document_id:"doc-b", content:"另一旧文档"}];
renderEvidence(oldDocs, media);
assert.deepEqual(target.children.map(card => walk(card).filter(item => item.tag === "img").length), [2, 1]);
renderEvidence([], media);
assert.equal(walk(target).filter(item => item.tag === "img").length, 3);
'''
    subprocess.run([node, "-"], input=harness + renderer + cases, text=True, capture_output=True, check=True, encoding="utf-8")


def test_evidence_images_keep_safe_text_rendering_and_explicit_load_states():
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    rendering = html.split("function renderEvidenceImages(", 1)[1].split("async function renderTrace(", 1)[0]
    assert 'preview.loading = "lazy"' in rendering
    assert 'preview.referrerPolicy = "no-referrer"' in rendering
    assert 'link.rel = "noopener noreferrer"' in rendering
    assert 'preview.addEventListener("load"' in rendering and 'preview.addEventListener("error"' in rendering
    assert "IntersectionObserver" in rendering and "setTimeout(" in rendering
    assert "图片加载超时" in rendering and "clearTimeout(timer)" in rendering
    assert "缺少可访问图片地址" in rendering and "图片加载失败" in rendering
    assert "renderEvidenceImages(card, doc.content, attached, links, media)" in rendering
    assert "此记录仅保存了证据元数据，未保存正文。" in rendering
    assert "fetch(" not in rendering and "innerHTML" not in html


def test_skipped_verification_render_keeps_historical_results_and_missing_messages():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the Trace summaries")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    renderer = "function object(" + html.split("    function object(", 1)[1].split("    function decodeImageText(", 1)[0]
    harness = r'''
const assert = require("node:assert/strict");
const workflowLabels = {}, decisionSourceLabels = {}, actionLabels = {}, nodeLabels = {}, statusLabels = {};
function formatDuration(value) { return String(value ?? "未记录"); }
function element(tag, text, className = "") {
  return {tag, textContent:text, className, children:[], events:{}, style:{},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    querySelector(tag) { return this.children.find(child => child.tag === tag); },
    addEventListener(name, callback) { this.events[name] = callback; }};
}
const target = element("div");
function $(id) { assert.equal(id, "nodes"); return target; }
function walk(node) { return [node, ...node.children.flatMap(walk)]; }
function text(node) { return walk(node).map(item => item.textContent || "").join("\n"); }
'''
    cases = r'''
const evaluation = {status:"skipped", decision:"skipped", reason:"回答模型校验已关闭，候选回复待人工客服审核"};
const saved = {node_name:"answer_verifier", output_json:{answer_evaluation:evaluation}, status:"completed"};
const before = JSON.stringify(saved);
assert.match(nodeSummary(saved), /模型校验已跳过，候选回复待人工客服审核/);
assert.ok(!nodeSummary(saved).includes("校验通过") && !nodeSummary(saved).includes("校验未通过"));
assert.ok(!nodeSummary({...saved, output_json:{answer_evaluation:{...evaluation, passed:true}}}).includes("校验通过"));
assert.match(nodeSummary({...saved, output_json:{answer_evaluation:{decision:"publish", passed:true}}}), /校验通过/);
assert.ok(!nodeSummary({node_name:"answer_verifier", output_json:{}}).includes("已跳过"));
renderNodes([saved], 100);
for (const details of walk(target).filter(item => item.tag === "details")) {
  details.open = true; details.events.toggle();
}
const modelDetail = walk(target).find(item => item.tag === "details" && text(item).includes("实际模型消息（HTTP 提交记录）"));
assert.match(text(modelDetail), /未记录/);
assert.ok(!text(modelDetail).includes("未发送模型HTTP请求"));
assert.equal(JSON.stringify(saved), before);
'''
    subprocess.run([node, "-"], input=harness + renderer + cases, text=True, capture_output=True, check=True, encoding="utf-8")
    assert 'answerSummary.verification_status === "skipped"' in html
    assert 'object(object(node.output_json).answer_evaluation).status === "skipped"' in html


def test_retrieval_node_summary_shows_only_the_current_round():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the Trace summaries")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    helpers = "function object(" + html.split("    function object(", 1)[1].split("    function renderNodes(", 1)[0]
    cases = r'''
const assert = require("node:assert/strict");
const direct = {round:0, query_count:1, candidate_count:6, retained_count:6};
const supplement = {round:1, query_count:2, candidate_count:8, retained_count:10};
const first = nodeSummary({node_name:"retrieval", input_json:{retrieval_retry_count:0}, output_json:{retrieval_rounds:[direct]}});
assert.equal(first, "首轮直查：1 条查询 · 新候选 6 条 · 合并后保留 6 条");
const rounds = [direct, supplement];
const second = nodeSummary({node_name:"retrieval", input_json:{retrieval_retry_count:1}, output_json:{retrieval_rounds:rounds}});
assert.equal(second, "补查：2 条查询 · 新候选 8 条 · 合并后保留 10 条");
assert.equal(nodeSummary({node_name:"retrieval", output_json:{retrieval_rounds:rounds}}), second);
assert.ok(!nodeSummary({node_name:"retrieval_grader", output_json:{retrieval_rounds:rounds}}).includes("合并后保留"));
assert.ok(!nodeSummary({node_name:"retrieval", output_json:{retrieved_documents:[]}}).includes("首轮直查"));
assert.deepEqual(rounds, [direct, supplement]);
'''
    subprocess.run([node, "-"], input=helpers + cases, text=True, capture_output=True, check=True, encoding="utf-8")


def test_evidence_origin_matching_uses_full_identity_and_recorded_history_only():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the Trace provenance helpers")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    helpers = "function object(" + html.split("    function object(", 1)[1].split("    function count(", 1)[0]
    cases = r'''
const assert = require("node:assert/strict");
const {createHash, webcrypto} = require("node:crypto");
Object.defineProperty(globalThis, "crypto", {value:webcrypto, configurable:true, writable:true});
(async () => {
  const content = "完整正文 \r\n" + "多字节证据".repeat(1200) + "终点";
  const doc = {backend:"mcp", document_id:"same", chunk_id:"chunk", content};
  const changed = {...doc, content:content + "不同结论"};
  const backend = {...doc, backend:"http"}, chunk = {...doc, chunk_id:"other"}, differentId = {...doc, document_id:"other"};
  const metadataOnly = {backend:"mcp", document_id:"same", chunk_id:"chunk"};
  const direct = {query:"首轮完整查询", round:0, branch:"question", branch_index:1};
  const supplement = {query:"未覆盖条件的新查询", round:1, branch:"question", branch_index:2};
  const hyde = {query:"假设检索正文", round:1, branch:"hyde", branch_index:3};
  const digest = createHash("sha256").update(content, "utf8").digest("hex");
  assert.equal(await evidenceContentHash(content), digest);
  const source = {backend:"mcp", document_id:"same", chunk_id:"chunk", content_sha256:digest, queries:[direct]};
  const nodes = [
    {output_json:{retrieved_documents:[doc], retrieval_evidence_sources:[source]}},
    {input_json:{retrieval_evidence_sources:[source]}, output_json:{retrieved_documents:[doc],
      retrieval_evidence_sources:[{...source, queries:[direct, supplement, hyde], url:"https://assets.example.test/a?signature=secret"}]}},
    {output_json:{retrieved_documents:[doc, changed, backend, chunk, differentId, metadataOnly]}},
  ];
  const snapshot = JSON.stringify(nodes);
  const docs = collectEvidence({}, nodes);
  const origins = await collectEvidenceOrigins(docs, nodes);
  assert.deepEqual(origins.get(docs[0]), [direct, supplement, hyde]);
  for (const other of docs.slice(1)) assert.equal(origins.has(other), false);
  assert.equal(JSON.stringify(nodes), snapshot);
  assert.ok(!JSON.stringify([...origins.values()]).includes("signature"));
  const history = [{input_json:{retrieved_documents:[doc]}, output_json:{retrieval_query_history:[direct], retrieval_diagnostics:[direct]}}];
  assert.deepEqual(collectEvidence({}, history), [doc]);
  assert.equal((await collectEvidenceOrigins([doc], history)).size, 0);
  const responseOnly = {response_json:{evidence:[doc]}};
  assert.deepEqual(collectEvidence(responseOnly, []), [doc]);
  assert.equal((await collectEvidenceOrigins([doc], [])).size, 0);
  const legacy = {document_id:"legacy", content:"旧证据"};
  const legacySource = {backend:null, document_id:"legacy", chunk_id:null,
    content_sha256:createHash("sha256").update(legacy.content).digest("hex"), queries:[direct]};
  assert.deepEqual((await collectEvidenceOrigins([legacy], [{output_json:{retrieval_evidence_sources:[legacySource]}}])).get(legacy), [direct]);
  globalThis.crypto = undefined;
  const unavailable = await collectEvidenceOrigins([doc], nodes);
  assert.equal(unavailable.size, 0);
  assert.equal(unavailable.hashUnavailable, true);
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    subprocess.run([node, "-"], input=helpers + cases, text=True, capture_output=True, check=True, encoding="utf-8")


def test_evidence_cards_show_query_origins_safe_urls_and_history_fallback():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the Trace provenance renderer")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    renderer = "function evidenceOriginText(" + html.split("    function evidenceOriginText(", 1)[1].split("    async function renderTrace(", 1)[0]
    cases = r'''
const assert = require("node:assert/strict");
function element(tag, text, className = "") {
  return {tag, textContent:text, className, children:[], append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; }};
}
const target = element("div");
function $(id) { assert.equal(id, "evidence"); return target; }
function renderEvidenceImages() {}
function renderDocumentAssets() {}
function walk(node) { return [node, ...node.children.flatMap(walk)]; }
function text(node) { return walk(node).map(item => item.textContent || "").join("\n"); }
const doc = {document_id:"same", content:"已保留正文"};
const historic = {...doc, content:"另一版本正文"};
const query = "尚缺依据 " + "完整查询".repeat(100) + ' <script>synthetic</script>';
const sources = new Map([[doc, [
  {query:"首轮原文", round:0, branch:"question", branch_index:1},
  {query, round:1, branch:"question", branch_index:2},
  {query:"参考 https://assets.example.test/a?signature=secret&expires=now#private", round:1, branch:"hyde", branch_index:3},
]]]);
renderEvidence([doc, historic], [], [], [], sources);
assert.match(text(target.children[0]), /查询来源\n首轮直查 · 分支 1（question）/);
assert.ok(text(target.children[0]).includes("补查第 1 轮 · 分支 2（question）\n实际查询：" + query));
assert.ok(text(target.children[0]).includes("分支 3（hyde）"));
assert.ok(text(target.children[0]).includes("https://assets.example.test/a [地址参数已隐藏]"));
assert.ok(!text(target).includes("signature") && !text(target).includes("expires") && !text(target).includes("#private"));
assert.ok(text(target.children[1]).includes("未记录匹配的查询来源"));
assert.ok(!text(target.children[1]).includes("首轮原文"));
assert.ok(!walk(target).some(item => item.tag === "script" || item.tag === "a"));
const unavailable = new Map(); unavailable.hashUnavailable = true;
renderEvidence([doc], [], [], [], unavailable);
assert.match(text(target), /无法校验正文 SHA-256/);
renderEvidence([historic]);
assert.ok(text(target).includes("历史记录缺少时不推断"));
'''
    subprocess.run([node, "-"], input=renderer + cases, text=True, capture_output=True, check=True, encoding="utf-8")


@pytest.mark.parametrize("case", ["missing_evidence", "safe_failure", "metadata_only"])
def test_mcp_ask_panel_keeps_draft_evidence_failure_and_model_boundaries(case):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to verify the Trace ask renderer")
    html = (Path(__file__).resolve().parents[1] / "app" / "trace_console.html").read_text(encoding="utf-8")
    helpers = "function object(" + html.split("    function object(", 1)[1].split("    function renderNodes(", 1)[0]
    harness = r'''
const assert = require("node:assert/strict");
const workflowLabels = {ask:"MCP 检索与生成"}, decisionSourceLabels = {}, actionLabels = {};
function element(tag, text, className = "") {
  return {tag, textContent:text, className, children:[], hidden:false,
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener() {}, querySelector() { return null; }};
}
const targets = {mcpAskPanel:element("section"), mcpAsk:element("div")};
function $(id) { return targets[id]; }
function walk(node) { return [node, ...node.children.flatMap(walk)]; }
function text(node) { return walk(node).map(item => item.textContent || "").join("\n"); }
'''
    cases = {
        "missing_evidence": r'''
const question = "当前独立问题 " + "完整内容".repeat(100);
const answer = "远端返回正文 <kb doc=\"合成标题\" chunk_id=\"chunk\" kb_id=\"kb\"/>";
const nodes = [{node_name:"mcp_ask", output_json:{mcp_ask_request:{question,image_count:0,images:[]},
  mcp_ask_result:{tool:"ask",status:"completed",duration_ms:15000,protocol_version:"2025-11-25",
    agent_id:"synthetic-agent",evidence_status:"missing",answer,citation_count:1,
    citations:[{title:"合成标题",chunk_id:"chunk",knowledge_base_id:"kb"}]},
  draft_answer:"去标签的候选草稿",retrieved_documents:[]}}];
const before = JSON.stringify(nodes);
const calls = askCallData({final_action:"transfer",final_answer:""}, nodes);
renderAskCalls(calls);
assert.equal(targets.mcpAskPanel.hidden, false);
assert.ok(text(targets.mcpAsk).includes(question));
assert.ok(text(targets.mcpAsk).includes(answer));
assert.ok(text(targets.mcpAsk).includes("去标签的候选草稿"));
assert.match(text(targets.mcpAsk), /missing|缺少来源正文/);
assert.match(text(targets.mcpAsk), /实际来源正文：0 条/);
assert.match(text(targets.mcpAsk), /不作为独立来源正文/);
assert.match(text(targets.mcpAsk), /远端 Agent（非模型名）/);
assert.ok(text(targets.mcpAsk).includes("实际 ask 请求"));
assert.ok(text(targets.mcpAsk).includes("候选草稿（确定性去标签）"));
assert.ok(!text(targets.mcpAsk).includes("候选草稿（纯文本整理后）"));
assert.equal(JSON.stringify(nodes), before);
for (const reply_style_version of ["1.0.0", "1.0.1"]) {
  const styledCalls = askCallData({}, [{...nodes[0], output_json:{...nodes[0].output_json,
    mcp_ask_result:{...nodes[0].output_json.mcp_ask_result,reply_style_version}}}]);
  renderAskCalls(styledCalls);
  assert.ok(text(targets.mcpAsk).includes("候选草稿（纯文本整理后）"));
  assert.ok(!text(targets.mcpAsk).includes("候选草稿（确定性去标签）"));
}
assert.deepEqual(collectEvidence({}, nodes), []);
assert.match(nodeSummary(nodes[0]), /不计为本地模型HTTP调用/);
''',
        "safe_failure": r'''
const unsafe = "https://assets.example.test/a?signature=private#fragment data:image/png;base64,AAAASYNTHETIC";
const calls = [{request:{question:"失败的实际问题",image_count:1,images:[]},
  result:{tool:"ask",status:"failed",duration_ms:180000,evidence_status:"unavailable",
    error_type:"McpAskError",error:"timeout " + unsafe}}];
renderAskCalls(calls);
const rendered = text(targets.mcpAsk);
assert.match(rendered, /失败／能力限制/);
assert.match(rendered, /timeout/);
assert.ok(!rendered.includes("signature") && !rendered.includes("AAAASYNTHETIC"));
assert.ok(!printable(calls).includes("signature") && !printable(calls).includes("AAAASYNTHETIC"));
assert.match(rendered, /证据不可用/);
''',
        "metadata_only": r'''
const trace = {query:"不能冒充实际工具问题",response_json:{decision_summary:{knowledge:{source:"mcp_ask",
  status:"completed",evidence_status:"missing",ask:{tool:"ask",duration_ms:1000}}}}};
const calls = askCallData(trace, []);
assert.equal(calls.length, 1);
renderAskCalls(calls);
assert.match(text(targets.mcpAsk), /未记录实际工具问题/);
assert.ok(!text(targets.mcpAsk).includes(trace.query));
assert.match(text(targets.mcpAsk), /未记录远端答案/);
assert.match(text(targets.mcpAsk), /实际来源正文：未记录/);
assert.deepEqual(askCallData({query:"历史请求"}, []), []);
renderAskCalls([]);
assert.equal(targets.mcpAskPanel.hidden, true);
''',
    }
    subprocess.run([node, "-"], input=harness + helpers + cases[case], text=True, capture_output=True, check=True, encoding="utf-8")
