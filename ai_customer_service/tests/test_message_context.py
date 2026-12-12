"""Identity and role cleanup uses explicit metadata, never repeated-text guesses."""
from copy import deepcopy

from app.message_context import normalize_context


def normalize(history, current=None):
    incoming = {"current_message": current or {"content": "now", "message_id": "now"},
                "recent_messages": history}
    before = deepcopy(incoming)
    result, stats = normalize_context(incoming)
    assert incoming == before
    return result["recent_messages"], stats


def test_same_identity_same_payload_deduplicates_but_repeated_text_survives():
    history, stats = normalize([
        {"message_id": "a", "content": "same"},
        {"message_ids": ["a"], "role": "user", "content": "same", "timestamp": "later"},
        {"message_id": "b", "content": "same"},
        {"content": "same"}, {"content": "same"},
    ])
    assert [item["content"] for item in history] == ["same"] * 4
    assert stats["duplicates_removed"] == 1
    assert stats["effective_history_count"] == 4


def test_current_priority_and_all_conflicting_history_items_are_excluded():
    history, stats = normalize([
        {"message_id": "now", "content": "old current"},
        {"message_id": "clash", "content": "one"},
        {"message_id": "clash", "content": "two"},
        {"message_id": "role-clash", "content": "same", "role": "user"},
        {"message_id": "role-clash", "content": "same", "role": "assistant"},
        {"message_id": "valid", "content": "keep"},
    ])
    assert [item["content"] for item in history] == ["keep"]
    assert stats["identity_conflicts"] == 3
    assert stats["input_history_count"] == 6


def test_partial_aggregate_overlap_is_preserved_without_splitting_text():
    history, stats = normalize([
        {"message_ids": ["now", "other"], "content": "complete aggregate"},
        {"message_ids": ["a", "b"], "content": "first aggregate"},
        {"message_ids": ["b", "c"], "content": "second aggregate"},
    ])
    assert len(history) == 3
    assert stats["partial_overlaps"] == 2
    assert stats["identity_conflicts"] == 0


def test_direction_roles_internal_markers_and_assistant_attachments():
    history, stats = normalize([
        {"direction": "inbound", "role": "system", "content": "user by direction"},
        {"direction": "outbound", "role": "tool", "content": "real reply", "images": [{"message_id": "assistant"}]},
        {"role": "system", "content": "internal"},
        {"role": "tool", "content": "internal"},
        {"role": "notice", "content": "internal"},
        {"role": "assistant", "content": "[human_operator_required]", "images": [{"message_id": "state"}]},
        {"role": "user", "content": "[human_operator_required]"},
        {"role": "assistant", "content": "正文提到 [human_operator_required]"},
        {"content": "legacy user"},
    ])
    assert [item["role"] for item in history] == ["user", "assistant", "user", "assistant", "user"]
    assert history[1]["content"] == "real reply" and "images" not in history[1]
    assert stats["events_removed"] == 3 and stats["internal_states_removed"] == 1
    assert {item["reason"] for item in stats["image_skip_reasons"]} == {"assistant_attachment", "internal_assistant_state"}


def test_only_user_images_participate_in_payload_deduplication():
    payload = {"message_id": "photo", "content": "photo", "images": [{"message_id": "photo", "data_url": "synthetic"}]}
    history, stats = normalize([payload, deepcopy(payload)])
    assert len(history) == 1 and stats["duplicates_removed"] == 1
    different = deepcopy(payload)
    different["images"][0]["data_url"] = "different"
    history, stats = normalize([payload, different])
    assert history == [] and stats["identity_conflicts"] == 1
