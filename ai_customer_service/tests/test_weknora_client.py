import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.weknora_client import WeKnoraClient


@pytest.fixture
def client_factory(monkeypatch):
    original = httpx.Client

    def build(handler, **overrides):
        observed = []

        def factory(**kwargs):
            observed.append(kwargs)
            return original(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr("app.weknora_client.httpx.Client", factory)
        settings = Settings(_env_file=None, allow_remote_knowledge_writes=True,
            weknora_api_url="http://127.0.0.1:18201/api/v1",
            weknora_api_key="fake-test-credential",
            weknora_timeout_seconds=8,
        )
        for key, value in overrides.items():
            setattr(settings, key, value)
        return WeKnoraClient(settings), observed

    return build


def test_create_embeds_recovery_marker_and_get_preserves_parse_status(client_factory):
    requests = []

    def handler(request):
        requests.append(request)
        data = {"id": "doc-1", "knowledge_base_id": "kb-1", "parse_status": "processing"}
        return httpx.Response(200, json={"success": True, "data": data})

    client, clients = client_factory(handler)
    assert client.create("kb-1", "提现规则", "测试通用答案", "op-1") == "doc-1"
    assert client.get("doc-1")["parse_status"] == "processing"
    body = json.loads(requests[0].content)
    assert body["status"] == "publish"
    assert body["content"].splitlines()[-1] == "<!-- SCRM_OPERATION:op-1 -->"
    assert requests[0].url.path == "/api/v1/knowledge-bases/kb-1/knowledge/manual"
    assert requests[0].headers["X-API-Key"] == "fake-test-credential"
    assert clients == [{"trust_env": False, "follow_redirects": False}] * 2


def test_search_never_contacts_remote_with_empty_allowlist(client_factory):
    def handler(request):
        pytest.fail("empty allowlist must never become an unrestricted search")

    client, clients = client_factory(handler)
    assert client.search("kb-1", "问题", []) == []
    assert clients == []


def test_search_enforces_scope_and_distinguishes_document_and_chunk(client_factory):
    def handler(request):
        body = json.loads(request.content)
        assert body["knowledge_ids"] == ["doc-1"]
        assert body["knowledge_base_ids"] == ["kb-1"]
        assert request.url.path == "/api/v1/knowledge-search"
        return httpx.Response(200, json={"success": True, "data": [
            {"id": "chunk-1", "knowledge_id": "doc-1", "knowledge_base_id": "kb-1", "content": "通用答案", "score": 0.7},
            {"id": "bad-kb", "knowledge_id": "doc-1", "knowledge_base_id": "kb-other", "content": "不应可见"},
            {"id": "unapproved", "knowledge_id": "doc-unapproved", "knowledge_base_id": "kb-1", "content": "未审核"},
            {"id": "missing-kb", "knowledge_id": "doc-1", "content": "缺少业务归属"},
        ]})

    client, _ = client_factory(handler)
    rows = client.search("kb-1", "问题", ["doc-1", "doc-1"])
    assert len(rows) == 1
    assert rows[0]["document_id"] == "doc-1"
    assert rows[0]["chunk_id"] == "chunk-1"
    assert rows[0]["backend"] == "weknora"


@pytest.mark.parametrize("payload", [[], {"success": False, "message": "secret upstream body"}, {"data": []}, {"success": True, "data": "invalid"}])
def test_malformed_or_unsuccessful_search_is_an_error_not_a_gap(client_factory, payload):
    client, _ = client_factory(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(RuntimeError) as error:
        client.search("kb-1", "private customer content", ["doc-1"])
    assert "private customer content" not in str(error.value)
    assert "secret upstream body" not in str(error.value)


@pytest.mark.parametrize("mode", ["timeout", "http", "json", "redirect"])
def test_failures_are_bounded_not_retried_and_redacted(client_factory, mode):
    requests = []

    def handler(request):
        requests.append(request)
        if mode == "timeout":
            raise httpx.ReadTimeout("fake-test-credential private query http://private", request=request)
        if mode == "http":
            return httpx.Response(401, text="fake-test-credential private query")
        if mode == "redirect":
            return httpx.Response(302, headers={"Location": "https://private/fake-test-credential"})
        return httpx.Response(200, text="fake-test-credential private query")

    client, _ = client_factory(handler)
    with pytest.raises(RuntimeError) as error:
        client.create("kb-1", "title", "private query", "op-1")
    assert len(requests) == 1
    assert requests[0].extensions["timeout"]["read"] == 8
    assert requests[0].extensions["timeout"]["connect"] == 5
    assert all(text not in str(error.value) for text in ["fake-test-credential", "private query", "http"])


def test_find_operation_reads_all_pages_and_returns_duplicate_matches(client_factory):
    marker = WeKnoraClient.operation_marker("op-1")

    def row(index):
        return {"id": f"doc-{index}", "knowledge_base_id": "kb-1", "type": "manual", "metadata": {"content": marker if index in {2, 101} else "other"}}

    pages = []

    def handler(request):
        page = int(request.url.params["page"])
        pages.append(page)
        rows = [row(index) for index in range(1, 101)] if page == 1 else [row(101)]
        return httpx.Response(200, json={"success": True, "data": rows, "total": 101})

    client, _ = client_factory(handler)
    assert [item["id"] for item in client.find_operation("kb-1", "op-1")] == ["doc-2", "doc-101"]
    assert pages == [1, 2]


@pytest.mark.parametrize("payload", [
    {"data": [], "total": 10},
    {"data": [], "total": 2001},
    {"data": [], "total": "0"},
    {"data": [{"id": "doc-1", "knowledge_base_id": "other", "type": "manual"}], "total": 1},
    {"data": [{"id": "doc-1", "knowledge_base_id": "kb-1", "type": "manual"}], "total": 1},
])
def test_incomplete_reconciliation_never_claims_operation_absent(client_factory, payload):
    client, _ = client_factory(lambda request: httpx.Response(200, json={"success": True, **payload}))
    with pytest.raises(RuntimeError, match="WeKnora reconciliation"):
        client.find_operation("kb-1", "op-1")


def test_delete_returns_queued_task_not_completion(client_factory):
    client, _ = client_factory(lambda request: httpx.Response(200, json={"success": True, "data": {"task_id": "delete-1"}}))
    assert client.delete("doc-1") == {"task_id": "delete-1"}


@pytest.mark.parametrize("identifier", ["../other", "bad/id", "", "id?token=secret"])
def test_untrusted_identifiers_cannot_change_request_path(client_factory, identifier):
    client, clients = client_factory(lambda request: pytest.fail("invalid path must not contact remote"))
    with pytest.raises(ValueError, match="Invalid WeKnora identifier"):
        client.get(identifier)
    assert clients == []


def test_create_rejects_wrong_remote_knowledge_base(client_factory):
    client, _ = client_factory(lambda request: httpx.Response(200, json={"success": True, "data": {"id": "doc-1", "knowledge_base_id": "other"}}))
    with pytest.raises(RuntimeError, match="scope"):
        client.create("kb-1", "title", "content", "op-1")
