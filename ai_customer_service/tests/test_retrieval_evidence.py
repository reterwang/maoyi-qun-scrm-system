"""Synthetic evidence merging contracts; no runtime, settings or I/O imports."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from app.retrieval_evidence import merge_evidence


def document(number, **overrides):
    return {"backend": "weknora_mcp", "document_id": f"doc-{number}",
            "chunk_id": f"chunk-{number}", "title": f"标题 {number}",
            "content": f"完整证据 {number}", "score": 0.7, **overrides}


def query(text, round=1, branch="question", branch_index=1):
    return {"query": text, "round": round, "branch": branch, "branch_index": branch_index}


def source(row, *queries, **overrides):
    return {**{field: row.get(field) for field in ("backend", "document_id", "chunk_id")},
            "content_sha256": sha256(row["content"].encode("utf-8")).hexdigest(),
            "queries": list(queries), **overrides}


def test_old_ten_and_two_new_query_branches_all_receive_slots():
    previous = [document(f"old-{i}") for i in range(10)]
    left = [document(f"left-{i}") for i in range(6)]
    right = [document(f"right-{i}") for i in range(6)]
    first, second = query("补查一", 2, branch_index=1), query("补查二", 2, branch_index=2)
    # Sources can be in another order; branch_index defines query execution order.
    sources = [source(row, second) for row in right] + [source(row, first) for row in left]
    rows, origins = merge_evidence(previous, left + right, [], sources)
    assert rows == [previous[0], left[0], right[0], previous[1], left[1], right[1],
                    previous[2], left[2], right[2], previous[3]]
    assert len(origins) == 10
    assert all(origin["retained"] is True for origin in origins)
    assert {origin["document_id"] for origin in origins} == {row["document_id"] for row in rows}
    assert all("score" not in origin and "content" not in origin for origin in origins)


def test_overlapping_query_pools_preserve_their_own_result_order():
    old = [document(f"old-{i}") for i in range(10)]
    left = [document(f"left-{i}") for i in range(6)]
    right = [document("right-0"), document("right-1"), *left[:4]]
    first, second = query("first"), query("second", branch_index=2)
    sources = [source(row, first) for row in left] + [source(row, second) for row in right]
    rows, _ = merge_evidence(old, [*left, *right], [], sources, query_pools=[left, right])
    assert rows == [old[0], left[0], right[0], old[1], left[1], right[1],
                    old[2], left[2], left[3], old[3]]


def test_empty_first_round_still_shares_supplement_slots_across_queries():
    left = [document(f"left-{i}") for i in range(10)]
    right = [document(f"right-{i}") for i in range(10)]
    rows, _ = merge_evidence([], [*left, *right], [], [], query_pools=[left, right])
    assert rows == [row for pair in zip(left[:5], right[:5]) for row in pair]


def test_cross_round_duplicates_merge_all_query_origins_without_rewriting_ids_or_scores():
    shared = document("actual-id", document_id="真实文档ID", chunk_id="真实片段ID", score=0.2)
    other = document("other")
    first = query("首轮查询")
    follow_up = query("缺口补查", 2, branch_index=1)
    another = query("另一查询", 2, branch_index=2)
    duplicate = {**shared, "score": 0.99, "title": "不覆盖首轮标题"}
    rows, origins = merge_evidence(
        [shared], [duplicate, other, deepcopy(duplicate)],
        [source(shared, first, first)],
        [source(shared, follow_up, follow_up), source(other, follow_up), source(shared, another)],
    )
    assert rows == [shared, other]
    assert origins[0] == {**source(shared, first, follow_up, another), "retained": True}
    assert origins[1]["queries"] == [follow_up]
    # Same text on a different round/branch is a distinct observed origin.
    origins2 = merge_evidence([shared], [shared], [source(shared, first)],
                             [source(shared, query("首轮查询", 2, branch_index=1))])[1]
    assert len(origins2[0]["queries"]) == 2


def test_overlap_does_not_consume_the_next_query_pool_turn():
    old = [document(f"old-{i}") for i in range(10)]
    a, b = document("a"), document("b")
    left, right = query("left", 2, branch_index=1), query("right", 2, branch_index=2)
    current = [deepcopy(old[0]), a, b]
    rows, origins = merge_evidence(old, current, [], [source(old[0], left, right),
                                                    source(a, left), source(b, right)], limit=3)
    assert rows == [old[0], a, b]
    assert origins[0]["queries"] == [left, right]


def test_v1_duplicate_assets_merge_with_existing_helper_and_keep_urls_out_of_sources():
    previous = document("assets", schema_version="document-assets.v1", image=[{
        "resource_id": "img", "caption": "完整图注", "status": "ready", "url_status": "available",
        "url": "https://private.example.test/img?signature=synthetic",
    }], evidence=[{"type": "attachment", "resource_id": "att", "location": " 第0页\n完整位置 "}])
    current = document("assets", schema_version="document-assets.v1", attachments=[{
        "resource_id": "att", "name": "完整附件.pdf", "parse_status": "completed", "url_status": "available",
        "url": "https://private.example.test/att?signature=synthetic",
    }], evidence=[{"type": "image", "resource_id": "img", "location": " 图一 "}])
    first, second = query("原始问法"), query("缺口", 2)
    raw = "https://private.example.test/raw?signature=synthetic"
    rows, origins = merge_evidence([previous], [current],
        [source(previous, {**first, "url": raw}, raw_source={"url": raw})],
        [source(current, {**second, "raw": {"url": raw}}, url=raw)])
    merged = rows[0]
    assert merged["content"] == previous["content"]
    assert merged["schema_version"] == "document-assets.v1"
    assert [asset["resource_id"] for asset in merged["image"]] == ["img"]
    assert [asset["resource_id"] for asset in merged["attachments"]] == ["att"]
    assert [item["location"] for item in merged["evidence"]] == [" 第0页\n完整位置 ", " 图一 "]
    assert all(item["resource_status"] == "resolved" for item in merged["evidence"])
    assert origins == [{**source(previous, first, second), "retained": True}]
    assert "private.example.test" not in json.dumps((rows, origins))


@pytest.mark.parametrize("first_v1", [False, True])
@pytest.mark.parametrize("duplicate", [False, True])
def test_v1_on_either_side_or_unique_document_uses_safe_metadata(first_v1, duplicate):
    plain = document("upgrade")
    v1 = document("upgrade", schema_version="document-assets.v1", image=[{
        "resource_id": "img", "caption": "图注", "status": "ready", "url_status": "available",
        "url": "https://private.example.test/signed",
    }])
    previous, current = ([v1], [plain]) if first_v1 else ([plain], [v1])
    if not duplicate:
        previous, current = ([], [v1]) if first_v1 else ([v1], [])
    rows, origins = merge_evidence(previous, current, [], [])
    assert len(rows) == len(origins) == 1
    assert rows[0]["schema_version"] == "document-assets.v1"
    assert rows[0]["image"][0]["resource_id"] == "img"
    assert "private.example.test" not in json.dumps((rows, origins))


def test_same_document_different_chunks_and_exact_content_remain_separate_and_complete():
    text = "  完整正文\n" + "正文不能截断。" * 3000 + " 尾部  "
    first = document("a", content=text)
    second = {**first, "chunk_id": "different-chunk"}
    changed = {**first, "content": text + "\n新版本"}
    other_backend = {**first, "backend": "http"}
    rows, origins = merge_evidence([], [first, second, changed, other_backend], [], [])
    assert rows == [first, second, changed, other_backend]
    assert len(origins) == 4
    assert origins[0]["content_sha256"] == origins[1]["content_sha256"]
    assert origins[0]["content_sha256"] != origins[2]["content_sha256"]
    assert rows[0]["content"] == text


@pytest.mark.parametrize("wrong_field,wrong_value", [
    ("backend", "another-backend"), ("document_id", "another-doc"),
    ("chunk_id", "another-chunk"), ("content_sha256", "0" * 64),
])
def test_sources_require_all_ids_and_exact_content_digest(wrong_field, wrong_value):
    row = document("same")
    valid = query("正确来源")
    mismatched = source(row, query("不应串入"), **{wrong_field: wrong_value})
    rows, origins = merge_evidence([], [row], [], [mismatched, source(row, valid)])
    assert rows == [row]
    assert origins == [{**source(row, valid), "retained": True}]


def test_no_previous_preserves_current_natural_order_and_origins_from_late_duplicates():
    current = [document(i) for i in range(13)]
    first, second = query("second branch", branch_index=2), query("first branch", branch_index=1)
    sources = [source(row, first if i % 2 else second) for i, row in enumerate(current)]
    sources.append(source(current[0], query("重复来源", branch_index=3)))
    rows, origins = merge_evidence([], current + [deepcopy(current[0])], [], sources)
    assert rows == current[:10]
    assert origins[0]["queries"] == [second, query("重复来源", branch_index=3)]
    assert len(origins) == 10 and all(origin["retained"] is True for origin in origins)


def test_missing_sources_form_compatibility_records_without_invented_queries():
    old = [document(f"old-{i}") for i in range(10)]
    current = [document("missing", chunk_id=None), document("missing-two")]
    rows, origins = merge_evidence(old, current, [], [])
    assert rows[:4] == [old[0], current[0], old[1], current[1]]
    assert all(origin == {**source(row), "retained": True} for row, origin in zip(rows, origins))
    assert origins[1]["chunk_id"] is None
    incomplete = source(current[0], {"query": "do not invent round or branch"})
    assert merge_evidence([], current[:1], [], [incomplete])[1][0]["queries"] == []
    assert merge_evidence([], [], [], []) == ([], [])


def test_sources_without_retained_document_data_cannot_resurrect_old_business_evidence():
    old, fresh, discarded = document("old"), document("fresh"), document("discarded")
    rows, origins = merge_evidence([old], [fresh],
        [source(discarded, query("discarded"), retained=False)], [source(fresh, query("fresh", 2))])
    assert rows == [old, fresh]
    assert [origin["document_id"] for origin in origins] == [old["document_id"], fresh["document_id"]]
    assert "discarded" not in json.dumps(origins)


def test_results_are_deep_copies_of_all_four_inputs():
    old = document("old", nested={"values": [1]})
    new = document("new", nested={"values": [2]})
    args = ([old], [new], [source(old, query("old"))], [source(new, query("new", 2))])
    before = deepcopy(args)
    rows, origins = merge_evidence(*args)
    assert args == before
    rows[0]["nested"]["values"].append(3)
    rows[1]["nested"]["values"].append(4)
    origins[0]["queries"][0]["query"] = "changed"
    origins[1]["queries"].append(query("changed"))
    assert args == before
    old["nested"]["values"].append(5)
    assert rows[0]["nested"]["values"] == [1, 3]


@pytest.mark.parametrize("limit,expected", [(-5, 1), (0, 1), (1, 1), (3, 3), (10, 10), (20, 10)])
def test_limit_is_bounded_and_only_final_retained_sources_are_returned(limit, expected):
    current = [document(i) for i in range(12)]
    rows, origins = merge_evidence([], current, [], [source(row, query("query")) for row in current], limit)
    assert rows == current[:expected]
    assert len(origins) == expected
    assert all(origin["retained"] is True for origin in origins)
