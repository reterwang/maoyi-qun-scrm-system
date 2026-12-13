"""Strict, offline normalization of Weiling personal WeChat text callbacks.

The local bridge emits 2000 (group) and 2004 (private). Its top level or data contains
protobuf-style fromUserName/toUserName/content.String, msgType, newMsgId and
createTime, with real_content and room_sender_by added for group messages.
Self-send notifications (1/2/3) and unsupported payloads are deliberately ignored.
"""
from __future__ import annotations

from urllib.parse import quote, unquote


def _identifier(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    result = str(value)
    if not result or len(result) > 256 or any(c.isspace() or ord(c) < 32 for c in result):
        return None
    return result


def personal_conversation_parts(conversation_id: object) -> tuple[str, str, bool] | None:
    """Decode a canonical account-scoped personal conversation, or reject it."""
    if not isinstance(conversation_id, str):
        return None
    parts = conversation_id.split(":")
    if len(parts) != 3 or parts[0] not in {"PS", "PR"}:
        return None
    try:
        account, peer = (unquote(part, errors="strict") for part in parts[1:])
    except UnicodeError:
        return None
    if not _identifier(account) or not _identifier(peer):
        return None
    if [quote(account, safe=""), quote(peer, safe="")] != parts[1:]:
        return None
    is_group = parts[0] == "PR"
    if account.endswith("@chatroom") or peer.endswith("@chatroom") != is_group:
        return None
    return account, peer, is_group


def _string_field(data: dict, key: str) -> str | None:
    nested = data.get(key)
    result = nested.get("String") if isinstance(nested, dict) else None
    flat = data.get(f"{key}.String")
    if result is not None and flat is not None and result != flat:
        return None
    value = result if result is not None else flat
    return value if isinstance(value, str) else None


def _positive_integer(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    if isinstance(value, str) and (not value.isascii() or not value.isdecimal() or len(value) > 20):
        return None
    number = int(value)
    return number if 0 < number <= 2**64 - 1 else None


def normalize_personal_event(payload: object, *, account_wxid: str) -> dict | None:
    """Return an inbound text event only when its identity and stable ID validate.

    The caller must supply the workstation's trusted bound wxid. Missing or
    conflicting account identity, unsupported events, self echoes, missing
    message IDs, and ambiguous group attribution are rejected without logging
    customer data. No network calls or implicit delivery occur here.
    """
    account = _identifier(account_wxid)
    if not account or account.endswith("@chatroom") or not isinstance(payload, dict):
        return None
    identities = [payload[key] for key in ("robot_id", "account_wxid") if key in payload]
    if not identities or any(_identifier(value) != account for value in identities):
        return None
    event_type = _positive_integer(payload.get("event_type", payload.get("even_type")))
    if "event_type" in payload and "even_type" in payload:
        if event_type != _positive_integer(payload["even_type"]):
            return None
    if event_type not in {2000, 2004}:
        return None
    # v1.10.1 forwards the event fields at the top level; older wrappers
    # place them under data. An explicitly malformed wrapper stays rejected.
    data = payload.get("data", payload)
    if not isinstance(data, dict) or _positive_integer(data.get("msgType")) != 1:
        return None
    for key in ("robot_id", "account_wxid"):
        if key in data and _identifier(data[key]) != account:
            return None
    source = _identifier(_string_field(data, "fromUserName"))
    target = _identifier(_string_field(data, "toUserName"))
    message_id = _positive_integer(data.get("newMsgId"))
    timestamp = _positive_integer(data.get("createTime"))
    if not source or target != account or source == account or not message_id or not timestamp:
        return None
    is_group = event_type == 2000
    if source.endswith("@chatroom") != is_group:
        return None
    sender = _identifier(data.get("room_sender_by")) if is_group else source
    if not sender or sender == account or sender.endswith("@chatroom"):
        return None
    if "real_content" in data:
        content = data["real_content"]
    else:
        content = _string_field(data, "content")
    if not isinstance(content, str):
        return None
    if is_group and content.startswith(f"{sender}:\n"):
        content = content[len(sender) + 2:]
    if not content.strip() or len(content) > 65536:
        return None
    conversation_id = f"{'PR' if is_group else 'PS'}:{quote(account, safe='')}:{quote(source, safe='')}"
    return {
        "type": 11041, "channel": "personal", "robot_id": account,
        "data": {
            "conversation_id": conversation_id, "sender": sender,
            "receiver": account, "account_id": account,
            "content": content, "content_type": 2,
            "server_id": f"personal:{quote(account, safe='')}:{message_id}",
            "send_time": timestamp,
        },
    }
