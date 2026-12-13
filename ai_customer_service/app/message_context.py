"""Normalize message identity and roles without changing the recorded request."""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any


INTERNAL_STATES = {
    "[entry_received]", "[reply_ready]", "[clarification_required]",
    "[human_operator_required]", "[rejected]", "[no_action]",
}


def message_ids(message: dict[str, Any]) -> set[str]:
    values = message.get("message_ids")
    values = list(values) if isinstance(values, list) else []
    values.append(message.get("message_id"))
    return {str(value).strip() for value in values if value is not None and str(value).strip()}


def message_role(message: dict[str, Any]) -> str | None:
    direction = str(message.get("direction") or "").strip().lower()
    if direction in {"in", "inbound"}:
        return "user"
    if direction in {"out", "outbound"}:
        return "assistant"
    role = str(message.get("role") or "").strip().lower()
    return role if role in {"user", "assistant"} else ("user" if not role else None)


def _payload(message: dict[str, Any]) -> str:
    images = message.get("images") or []
    # Compare image identity and payload, not timestamps or display metadata.
    if isinstance(images, list):
        images = [{key: image[key] for key in ("message_id", "mime_type", "data_url", "sha256", "asset_id")
                   if key in image} if isinstance(image, dict) else image for image in images]
    return json.dumps([message_role(message), str(message.get("content") or ""), images],
                      ensure_ascii=False, sort_keys=True, default=str)


def normalize_context(request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    result = deepcopy(request)
    for key in ("normalized_context", "context_cleanup", "input_image_diagnostics"):
        result.pop(key, None)
    current = result.get("current_message") or {}
    current["role"] = "user"
    result["current_message"] = current
    history = result.get("recent_messages") or []
    stats = {"input_history_count": len(history), "effective_history_count": 0,
             "duplicates_removed": 0, "internal_states_removed": 0, "events_removed": 0,
             "identity_conflicts": 0, "partial_overlaps": 0, "empty_history_removed": 0,
             "conflicts": [], "image_skip_reasons": []}
    current_ids = message_ids(current)
    groups: dict[frozenset[str], list[int]] = {}
    excluded = set()

    def skip_images(index: int, item: dict[str, Any], reason: str):
        images = item.get("images")
        if isinstance(images, list) and images:
            stats["image_skip_reasons"].append({"history_index": index, "reason": reason, "count": len(images)})

    for index, item in enumerate(history):
        if not isinstance(item, dict):
            excluded.add(index)
            stats["events_removed"] += 1
            continue
        ids = message_ids(item)
        if ids and ids <= current_ids:
            excluded.add(index)
            if _payload(item) == _payload(current):
                stats["duplicates_removed"] += 1
            else:
                stats["identity_conflicts"] += 1
                stats["conflicts"].append({"history_indices": [index], "reason": "current_message_priority"})
            skip_images(index, item, "current_message_priority")
            continue
        if ids & current_ids:
            stats["partial_overlaps"] += 1
            stats["conflicts"].append({"history_indices": [index], "reason": "partial_current_overlap_preserved"})
        if ids:
            groups.setdefault(frozenset(ids), []).append(index)

    keys = list(groups)
    for position, ids in enumerate(keys):
        indices = groups[ids]
        if len({_payload(history[index]) for index in indices}) > 1:
            excluded.update(indices)
            stats["identity_conflicts"] += 1
            stats["conflicts"].append({"history_indices": indices, "reason": "history_identity_conflict"})
            for index in indices:
                skip_images(index, history[index], "history_identity_conflict")
        else:
            for index in indices[1:]:
                excluded.add(index)
                stats["duplicates_removed"] += 1
                skip_images(index, history[index], "duplicate_message")
        for other in keys[position + 1:]:
            if ids & other:
                stats["partial_overlaps"] += 1
                stats["conflicts"].append({"history_indices": [indices[0], groups[other][0]],
                                           "reason": "partial_history_overlap_preserved"})

    normalized = []
    for index, item in enumerate(history):
        if index in excluded:
            continue
        role = message_role(item)
        content = str(item.get("content") or "")
        if role is None:
            stats["events_removed"] += 1
            skip_images(index, item, "non_dialogue_event")
            continue
        if role == "assistant" and content.strip() in INTERNAL_STATES:
            stats["internal_states_removed"] += 1
            skip_images(index, item, "internal_assistant_state")
            continue
        item["role"] = role
        if role == "assistant":
            skip_images(index, item, "assistant_attachment")
            item.pop("images", None)
        if not content.strip() and not item.get("images"):
            stats["empty_history_removed"] += 1
            continue
        normalized.append(item)
    result["recent_messages"] = normalized
    stats["effective_history_count"] = len(normalized)
    return result, stats
