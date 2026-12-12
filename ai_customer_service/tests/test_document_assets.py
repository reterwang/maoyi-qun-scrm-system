"""Synthetic document-assets.v1 contracts; no runtime/config or network imports."""

from copy import deepcopy
import json
import socket

import pytest

from app.document_assets import merge_document_assets, normalize_document_assets


def test_document_assets_sample_preserves_text_and_projects_only_safe_fields(monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("normalization must not make requests")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    caption = "  演示图片原文\n" + "完整说明。" * 1000 + "  "
    name = "  " + "完整附件名" * 500 + ".pdf  "
    location = "  第0页 / 位置0至12345\n" + "完整章节" * 1000 + " / 附录末尾  "
    row = {
        "document_id": "doc-demo", "title": " 原始标题 ", "content": " 正文\n保留原值 ",
        "image": [{"resource_id": "img-demo", "caption": caption, "status": "ready",
                   "url": "https://media.example.test/demo.png?signature=synthetic",
                   "private_metadata": {"token": "synthetic-private"}}],
        "attachments": [{"resource_id": "att-demo", "name": name, "parse_status": "completed",
                         "url": "http://files.example.test/demo.pdf", "size": 123}],
        "evidence": [{"type": "image", "resource_id": "img-demo", "location": location,
                      "url": "https://excluded.example.test/evidence", "quote": "不透传"},
                     {"type": "attachment", "resource_id": "att-demo", "location": "附录全文"}],
        "asset_diagnostics": [{"reason": "https://excluded.example.test/raw"}],
        "extra": "not projected",
    }
    before = deepcopy(row)
    safe, sources = normalize_document_assets(row)
    assert set(safe) == {"image", "attachments", "evidence", "asset_diagnostics"}
    assert safe["image"] == [{"resource_id": "img-demo", "caption": caption,
                              "status": "ready", "url_status": "available"}]
    assert safe["attachments"] == [{"resource_id": "att-demo", "name": name,
                                    "parse_status": "completed", "url_status": "available"}]
    assert safe["evidence"] == [
        {"type": "image", "resource_id": "img-demo", "location": location, "resource_status": "resolved"},
        {"type": "attachment", "resource_id": "att-demo", "location": "附录全文", "resource_status": "resolved"},
    ]
    assert sources == [
        {"kind": "image", "resource_id": "img-demo",
         "url": "https://media.example.test/demo.png?signature=synthetic"},
        {"kind": "attachment", "resource_id": "att-demo", "url": "http://files.example.test/demo.pdf"},
    ]
    assert safe["asset_diagnostics"] == []
    serialized = json.dumps(safe, ensure_ascii=False)
    assert "https://" not in serialized and "http://" not in serialized
    assert "signature" not in serialized and "private_metadata" not in serialized
    assert row == before
    safe["evidence"][0]["location"] = "仅修改结果"
    safe["image"][0]["caption"] = "仅修改结果"
    sources[0]["url"] = "https://changed.example.test/result-only"
    assert row == before


def test_document_without_assets_returns_empty_metadata_and_preserves_document():
    row = {"document_id": "plain", "content": "正文", "title": "标题"}
    before = deepcopy(row)
    safe, sources = normalize_document_assets(row)
    assert safe == {"image": [], "attachments": [], "evidence": [], "asset_diagnostics": []}
    assert sources == []
    assert row == before


@pytest.mark.parametrize("field", ["image", "attachments", "evidence"])
@pytest.mark.parametrize("bad", [None, "not-a-list", {"url": "https://private.example.test/bad"}, 7])
def test_invalid_lists_are_diagnosed_without_changing_document(field, bad):
    row = {field: bad, "content": "正文不能丢失", "title": "标题"}
    before = deepcopy(row)
    safe, sources = normalize_document_assets(row)
    assert safe[field] == [] and sources == []
    assert any(item["reason"] == "invalid_list" for item in safe["asset_diagnostics"])
    assert "https://private" not in json.dumps(safe)
    assert row == before


def test_invalid_items_and_fields_are_not_stringified_or_guessed():
    row = {
        "content": "坏元数据不影响正文",
        "image": [None, "bad", {"resource_id": [], "caption": {"secret": "never-echo"},
                                "status": False, "url": {"secret": "never-echo"}}, {}],
        "attachments": [0, {"resource_id": "attachment", "name": ["never-echo"], "parse_status": 9}],
        "evidence": [None, 1, {"type": [], "resource_id": {}}, {}],
    }
    before = deepcopy(row)
    safe, sources = normalize_document_assets(row)
    assert len(safe["image"]) == 2
    assert safe["image"][0] == {"resource_id": "unknown", "caption": "unknown",
                                 "status": "unknown", "url_status": "invalid"}
    assert safe["image"][1]["url_status"] == "missing"
    assert safe["attachments"][0]["name"] == "unknown"
    assert safe["attachments"][0]["parse_status"] == "unknown"
    assert all(item["resource_status"] == "invalid_type" for item in safe["evidence"])
    assert sources == [] and "never-echo" not in json.dumps(safe)
    assert {item["reason"] for item in safe["asset_diagnostics"]} >= {
        "invalid_item", "invalid_resource_id", "invalid_caption", "invalid_status",
        "invalid_name", "invalid_parse_status", "invalid_type", "invalid_url",
    }
    assert row == before


@pytest.mark.parametrize("url,expected", [
    (None, "missing"), ("", "missing"),
    ("https://example.test/image.png?token=synthetic", "available"),
    ("http://127.0.0.1:18100/image", "available"),
    ("https://[::1]:443/image", "available"),
    ("HTTPS://example.test/image", "available"),
    ("file:///private/image", "invalid"), ("data:image/png;base64,abc", "invalid"),
    ("//example.test/image", "invalid"), ("https:///image", "invalid"),
    ("https://user:pass@example.test/image", "invalid"),
    ("https://@example.test/image", "invalid"),
    ("https://example.test/image#fragment", "invalid"),
    ("https://example.test/image#", "invalid"),
    ("https://example.test/image\nsecret", "invalid"),
    ("https://example.test/image\x00", "invalid"),
    ("https://example.test/image\x7f", "invalid"),
    ("https://example.test/image%0D%0Asecret", "invalid"),
    (" https://example.test/image", "invalid"),
    ("https://example.test/image name", "invalid"),
    ("https://example.test:broken/image", "invalid"),
    ("https://example.test:99999/image", "invalid"),
    ("https://[invalid/image", "invalid"),
    ("https://example.test\\@other.test/image", "invalid"),
    (42, "invalid"), ({"url": "never-echo"}, "invalid"),
])
def test_url_validation_is_local_and_urls_stay_only_in_sources(url, expected):
    safe, sources = normalize_document_assets({
        "image": [{"resource_id": "image", "url": url}],
        "attachments": [{"resource_id": "attachment", "url": url}],
    })
    assert safe["image"][0]["url_status"] == expected
    assert safe["attachments"][0]["url_status"] == expected
    assert len(sources) == (2 if expected == "available" else 0)
    if sources:
        assert all(source["url"] == url for source in sources)
    for field in ("image", "attachments", "asset_diagnostics"):
        assert all("url" not in item for item in safe[field])
    assert "example.test" not in json.dumps(safe)
    assert "never-echo" not in json.dumps(safe)


@pytest.mark.parametrize("field,kind", [("image", "image"), ("attachments", "attachment")])
def test_identical_resources_deduplicate(field, kind):
    item = {"resource_id": "same", "url": "https://media.example.test/same", "caption": "原文",
            "name": "原名", "status": "ready", "parse_status": "completed"}
    safe, sources = normalize_document_assets({field: [item, deepcopy(item)]})
    assert len(safe[field]) == 1
    assert sources == [{"kind": kind, "resource_id": "same", "url": item["url"]}]
    assert safe["asset_diagnostics"] == []


@pytest.mark.parametrize("field,kind,text_field", [
    ("image", "image", "caption"), ("attachments", "attachment", "name"),
])
@pytest.mark.parametrize("change", ["url", "metadata", "extra_metadata"])
def test_different_payloads_for_same_id_conflict_and_remove_sources(field, kind, text_field, change):
    item = {"resource_id": "shared", text_field: "原始值", "url": "https://media.example.test/original"}
    other = deepcopy(item)
    other[{"url": "url", "metadata": text_field, "extra_metadata": "mime_type"}[change]] = "different"
    safe, sources = normalize_document_assets({
        field: [item, other, deepcopy(item)],
        "evidence": [{"type": kind, "resource_id": "shared", "location": "第1页"}],
    })
    assert len(safe[field]) == 1
    assert safe[field][0]["status" if kind == "image" else "resource_status"] == "conflict"
    assert sources == []
    assert safe["evidence"][0]["resource_status"] == "conflict"
    assert any(item["resource_id"] == "shared" and item["reason"] == "resource_conflict"
               for item in safe["asset_diagnostics"])
    assert "media.example.test" not in json.dumps(safe)
    assert "different" not in json.dumps(safe["asset_diagnostics"])


def test_cross_kind_conflict_retains_one_resource_and_marks_both_evidence_types():
    safe, sources = normalize_document_assets({
        "image": [{"resource_id": "shared", "url": "https://media.example.test/image"},
                  {"resource_id": "unrelated", "url": "https://media.example.test/keep"}],
        "attachments": [{"resource_id": "shared", "url": "https://media.example.test/attachment"}],
        "evidence": [{"type": kind, "resource_id": "shared", "location": str(page)}
                     for page, kind in enumerate(("image", "attachment"))],
    })
    assert sum(item["resource_id"] == "shared" for field in ("image", "attachments")
               for item in safe[field]) == 1
    assert safe["image"][0]["status"] == "conflict"
    assert [source["resource_id"] for source in sources] == ["unrelated"]
    assert [item["resource_status"] for item in safe["evidence"]] == ["conflict", "conflict"]
    assert all(set(item) == {"kind", "resource_id", "reason"} for item in safe["asset_diagnostics"])


def test_evidence_matches_type_and_id_without_guessing_and_keeps_complete_locations():
    location = "  第0页 / 位置0至9000\n" + "章节与附录" * 1000 + "  "
    safe, sources = normalize_document_assets({
        "image": [{"resource_id": "img"}, {"caption": "不猜ID"}],
        "attachments": [{"resource_id": "att"}],
        "evidence": [
            {"type": "image", "resource_id": "img", "location": location},
            {"type": "attachment", "resource_id": "att", "location": False},
            {"type": "attachment", "resource_id": "img", "location": 0},
            {"type": "image", "resource_id": "att", "location": "完整位置"},
            {"type": "image", "resource_id": "absent"},
            {"type": "image"},
            {"type": "text", "resource_id": "img"},
            {"resource_id": "img"},
        ],
    })
    assert [item["resource_status"] for item in safe["evidence"]] == [
        "resolved", "resolved", "type_mismatch", "type_mismatch", "missing", "missing",
        "invalid_type", "invalid_type",
    ]
    assert safe["evidence"][0]["location"] == location
    assert safe["evidence"][1]["location"] == "unknown"
    assert safe["evidence"][2]["location"] == "unknown"
    assert {item["resource_id"] for item in safe["asset_diagnostics"]
            if item["reason"] == "invalid_location"} == {"att", "img"}
    assert safe["evidence"][4]["location"] == "unknown"
    assert safe["evidence"][5]["resource_id"] == "unknown"
    assert safe["evidence"][6]["type"] == "text"
    assert safe["evidence"][7]["type"] == "unknown"
    assert sources == []  # An existing resource can resolve without a usable URL.


@pytest.mark.parametrize("operation", ["normalize", "merge"])
@pytest.mark.parametrize("bad_location", [
    None, 0, False, [], ["https://private.example.test/raw"],
    {"url": "https://private.example.test/raw", "backend": {"token": "never-echo"}},
])
def test_non_string_locations_become_unknown_without_leaking_nested_data(operation, bad_location):
    incoming = {
        "content": "原始正文不能丢失", "title": "原始标题", "document_id": "parent",
        "image": [{"resource_id": "img"}],
        "evidence": [{"type": "image", "resource_id": "img", "location": bad_location}],
    }
    before = deepcopy(incoming)
    if operation == "normalize":
        safe, sources = normalize_document_assets(incoming)
        assert sources == []
    else:
        safe = {"content": "保留目标正文", "title": "保留目标标题", "document_id": "target"}
        merge_document_assets(safe, incoming)
        assert safe["content"] == "保留目标正文"
        assert safe["title"] == "保留目标标题"
        assert safe["document_id"] == "target"
    assert safe["evidence"] == [{"type": "image", "resource_id": "img", "location": "unknown",
                                 "resource_status": "resolved"}]
    assert {"kind": "evidence", "resource_id": "img", "reason": "invalid_location"} in safe["asset_diagnostics"]
    serialized = json.dumps(safe)
    assert "private.example.test" not in serialized
    assert "backend" not in serialized and "never-echo" not in serialized
    assert incoming == before
    safe["evidence"][0]["location"] = "只修改输出"
    assert incoming == before


def test_each_metadata_list_is_limited_to_24_items_and_reports_overflow():
    safe, sources = normalize_document_assets({
        "image": [{"resource_id": f"img-{i}", "url": f"https://media.example.test/{i}"} for i in range(25)],
        "attachments": [{"resource_id": f"att-{i}"} for i in range(25)],
        "evidence": [{"type": "image", "resource_id": f"img-{i}", "location": str(i)} for i in range(25)],
    })
    assert len(safe["image"]) == len(safe["attachments"]) == len(safe["evidence"]) == len(sources) == 24
    assert {item["kind"] for item in safe["asset_diagnostics"] if item["reason"] == "metadata_limit"} == {
        "image", "attachment", "evidence",
    }


def test_merge_preserves_document_fields_incoming_and_evidence_at_distinct_locations():
    first, _ = normalize_document_assets({
        "image": [{"resource_id": "img", "caption": "说明"}],
        "evidence": [{"type": "image", "resource_id": "img", "location": "第1页"}],
    })
    second, _ = normalize_document_assets({
        "image": [{"resource_id": "img", "caption": "说明"}],
        "attachments": [{"resource_id": "att", "name": "附件"}],
        "evidence": [{"type": "image", "resource_id": "img", "location": "第2页"},
                     {"type": "attachment", "resource_id": "att", "location": "第3页"}],
    })
    target = {"content": "  完整原始正文\n ", "title": "原始标题", "document_id": "parent",
              "knowledge_id": "knowledge", "chunk_id": "chunk", "nested": {"keep": True}, **first}
    incoming = {"content": "不能覆盖", "title": "不能覆盖", "document_id": "other",
                "sources": [{"url": "https://private.example.test/ignored"}], **second}
    before = deepcopy(incoming)
    assert merge_document_assets(target, incoming) is None
    assert {key: target[key] for key in ("content", "title", "document_id", "knowledge_id", "chunk_id", "nested")} == {
        "content": "  完整原始正文\n ", "title": "原始标题", "document_id": "parent",
        "knowledge_id": "knowledge", "chunk_id": "chunk", "nested": {"keep": True},
    }
    assert len(target["image"]) == len(target["attachments"]) == 1
    assert [item["location"] for item in target["evidence"]] == ["第1页", "第2页", "第3页"]
    assert all(item["resource_status"] == "resolved" for item in target["evidence"])
    assert "sources" not in target
    assert incoming == before
    merged = deepcopy(target)
    merge_document_assets(target, incoming)
    assert target == merged
    target["evidence"][1]["location"] = "第999页"
    assert incoming == before


@pytest.mark.parametrize("field,kind,text_field", [
    ("image", "image", "caption"), ("attachments", "attachment", "name"),
])
def test_merge_conflict_is_sticky_and_retains_original_diagnostics(field, kind, text_field):
    target, _ = normalize_document_assets({field: [{"resource_id": "shared", text_field: "first"}],
        "evidence": [{"type": kind, "resource_id": "shared", "location": "first"}]})
    incoming, _ = normalize_document_assets({field: [{"resource_id": "shared", text_field: "second"}],
        "evidence": [{"type": kind, "resource_id": "shared", "location": "second"}]})
    target["asset_diagnostics"].append({"kind": kind, "resource_id": "shared", "reason": "invalid_url"})
    merge_document_assets(target, incoming)
    assert len(target[field]) == 1
    assert target[field][0]["status" if kind == "image" else "resource_status"] == "conflict"
    assert len(target["evidence"]) == 2
    assert all(item["resource_status"] == "conflict" for item in target["evidence"])
    assert {item["reason"] for item in target["asset_diagnostics"]} >= {"invalid_url", "resource_conflict"}
    before = deepcopy(target)
    merge_document_assets(target, incoming)
    assert target == before


def test_merge_keeps_url_conflicts_from_capture_and_does_not_compare_raw_urls():
    conflicted, _ = normalize_document_assets({"image": [
        {"resource_id": "img", "url": "https://media.example.test/first"},
        {"resource_id": "img", "url": "https://media.example.test/second"},
    ]})
    target = {}
    merge_document_assets(target, conflicted)
    assert target["image"][0]["status"] == "conflict"
    assert any(item["reason"] == "resource_conflict" for item in target["asset_diagnostics"])
    target = {"image": [{"resource_id": "img", "caption": "说明", "status": "ready",
                          "url_status": "available", "url": "https://media.example.test/first"}]}
    incoming = {"image": [{**target["image"][0], "url": "https://media.example.test/second"}]}
    merge_document_assets(target, incoming)
    assert len(target["image"]) == 1
    assert target["image"][0]["status"] == "ready"
    assert target["asset_diagnostics"] == []
    assert "media.example.test" not in json.dumps(target)


def test_merge_cross_kind_conflicts_and_resolves_previously_missing_evidence():
    target, _ = normalize_document_assets({
        "image": [{"resource_id": "shared"}],
        "evidence": [{"type": "attachment", "resource_id": "new", "location": "第1页"},
                     {"type": "image", "resource_id": "shared", "location": "第2页"}],
    })
    incoming, _ = normalize_document_assets({
        "attachments": [{"resource_id": "shared"}, {"resource_id": "new"}],
        "evidence": [{"type": "attachment", "resource_id": "shared", "location": "第3页"}],
    })
    merge_document_assets(target, incoming)
    assert [item["resource_id"] for item in target["attachments"]] == ["new"]
    assert [item["resource_status"] for item in target["evidence"]] == ["resolved", "conflict", "conflict"]
    assert any(item["reason"] == "missing" for item in target["asset_diagnostics"])
    assert any(item["reason"] == "resource_conflict" for item in target["asset_diagnostics"])


def test_merge_limits_combined_lists_and_whitelists_diagnostics():
    target, _ = normalize_document_assets({"image": [{"resource_id": f"img-{i}"} for i in range(24)]})
    incoming, _ = normalize_document_assets({"image": [{"resource_id": "overflow"}]})
    incoming["asset_diagnostics"] = [
        {"kind": "image", "resource_id": "overflow", "reason": "invalid_url",
         "url": "https://private.example.test/secret", "raw": {"token": "never-echo"}},
        {"kind": "https://private.example.test", "resource_id": "https://private.example.test/id",
         "reason": "https://private.example.test/reason"},
    ]
    before = deepcopy(incoming)
    merge_document_assets(target, incoming)
    assert len(target["image"]) == 24
    assert any(item["reason"] == "metadata_limit" for item in target["asset_diagnostics"])
    assert any(item["reason"] == "invalid_url" for item in target["asset_diagnostics"])
    assert "private.example.test" not in json.dumps(target)
    assert "never-echo" not in json.dumps(target)
    assert incoming == before
