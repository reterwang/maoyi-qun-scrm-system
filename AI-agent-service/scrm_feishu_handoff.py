"""Feishu group notifications for SCRM handoff events."""
from __future__ import annotations

import json
import re
import uuid
from html import escape
from typing import Any

from scrm_high_intent_adapters import FeishuBaseClient


def _text(value: object, limit: int = 800) -> str:
    return str(value or "").strip()[:limit]


def _http_url(value: object) -> str:
    url = _text(value, 2048)
    return url if url.startswith(("http://", "https://")) else ""


def _md(value: object, limit: int = 800) -> str:
    text = escape(_text(value, limit), quote=False)
    text = re.sub(r"[\*~>\[\]\(\)#:_`]", lambda match: f"&#{ord(match.group(0))};", text)
    return text.replace("\n", "<br>")


def handoff_card(
    conversation_id: str,
    context: dict[str, Any],
    result: dict[str, Any],
    mention_open_id: str = "",
    dashboard_url: str = "",
    notification_id: str = "",
    draft: dict[str, Any] | None = None,
    messages: list[dict[str, Any]] | None = None,
    action_enabled: bool = False,
    action_status: str = "pending",
) -> dict[str, Any]:
    sender = context.get("sender") or {}
    current = context.get("current_message") or {}
    reason = _text(result.get("reason") or ((result.get("decision_summary") or {}).get("knowledge") or {}).get("reason"))
    mention = f"<at id={_text(mention_open_id, 128)}></at> " if _text(mention_open_id, 128) else ""
    dashboard_url = _http_url(dashboard_url)
    draft = draft if isinstance(draft, dict) else {}
    messages = [item for item in (messages or []) if isinstance(item, dict)]
    message_lines = []
    for item in messages[:12]:
        sender_name = _md(item.get("sender_name") or sender.get("sender_name") or "商户", 80)
        message_lines.append(f"**{sender_name}**：{_md(item.get('content') or '[非文字消息]', 500)}")
    if not message_lines:
        message_lines.append(_md(current.get("content") or "未提供消息内容"))
    draft_status = str(draft.get("status") or "not_found")
    reply_draft = _text(draft.get("reply_draft"), 4000)
    accepted = action_status == "accepted"
    rejected = action_status == "rejected"
    stale = draft_status == "stale" or action_status == "stale"
    draft_display = _md(reply_draft, 4000) if reply_draft else {
        "pending": "AI 草稿仍在生成，准备好后会自动更新本卡片。",
        "generating": "AI 草稿仍在生成，准备好后会自动更新本卡片。",
        "stale": "静默窗口内收到了未参与草稿生成的新消息，已禁止一键采纳。",
        "failed": "AI 草稿生成失败，请人工回复。",
    }.get(draft_status, "本次转人工暂时没有可用的 AI 草稿，请人工回复。")
    header_template = "green" if accepted else ("grey" if rejected else "red")
    header_status = "已回复" if accepted else ("已不采纳" if rejected else "待处理")
    elements = [
        {"tag": "div", "fields": [
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**商户**\n{_md(sender.get('sender_name') or sender.get('sender_id') or '未知商户', 120)}"}},
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**消息数**\n{len(messages) or 1}"}},
        ]},
        {"tag": "markdown", "content": f"{mention}请及时跟进这条商户会话。"},
        {"tag": "column_set", "flex_mode": "none", "background_style": "red-50", "columns": [
            {"tag": "column", "width": "weighted", "weight": 1, "padding": "12px", "vertical_spacing": "8px", "elements": [
                {"tag": "markdown", "content": "**静默窗口内的客户消息**\n" + "<br>".join(message_lines)},
                {"tag": "markdown", "content": f"<font color='grey'>转人工原因：{_md(reason or 'AI 判断需要人工确认')}</font>", "text_size": "notation"},
            ]},
        ]},
        {"tag": "column_set", "flex_mode": "none", "background_style": "green-50" if accepted else "blue-50", "columns": [
            {"tag": "column", "width": "weighted", "weight": 1, "padding": "12px", "vertical_spacing": "8px", "elements": [
                {"tag": "markdown", "content": f"**AI 回复草稿**\n{draft_display}"},
                {"tag": "markdown", "content": "<font color='grey'>" + (
                    "客服已采纳并发送" if accepted else "客服已选择不采纳" if rejected else "采纳后将直接回复企微会话"
                ) + "</font>", "text_size": "notation"},
            ]},
        ]},
    ]
    can_accept = bool(
        action_enabled
        and notification_id
        and reply_draft
        and draft_status in {"ready", "needs_facts"}
        and not draft.get("mock")
        and not stale
        and action_status == "pending"
    )
    if can_accept:
        elements.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "采纳并回复"},
            "type": "primary_filled",
            "width": "fill",
            "behaviors": [{"type": "callback", "value": {
                "action": "accept_handoff_draft",
                "notification_id": _text(notification_id, 32),
            }}],
            "confirm": {
                "title": {"tag": "plain_text", "content": "确认发送"},
                "text": {"tag": "plain_text", "content": "将按卡片中的 AI 草稿直接回复商户，是否继续？"},
            },
        })
        elements.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "不采纳"},
            "type": "default",
            "width": "fill",
            "behaviors": [{"type": "callback", "value": {
                "action": "reject_handoff_draft",
                "notification_id": _text(notification_id, 32),
            }}],
        })
    if dashboard_url:
        elements.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "打开对应工作台会话"},
            "type": "default",
            "width": "fill",
            "behaviors": [{"type": "open_url", "default_url": dashboard_url}],
        })
    elements.append({"tag": "markdown", "content": f"<font color='grey'>追踪编号：{_text(result.get('trace_id'), 120) or '无'}</font>", "text_size": "notation"})
    return {
        "schema": "2.0",
        "config": {"width_mode": "default", "enable_forward": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "转人工回复"},
            "subtitle": {"tag": "plain_text", "content": "已合并静默窗口内的商户消息"},
            "template": header_template,
            "text_tag_list": [{"tag": "text_tag", "text": {"tag": "plain_text", "content": header_status}, "color": header_template}],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 20px 12px",
            "vertical_spacing": "8px",
            "elements": elements,
        },
    }


class FeishuHandoffNotifier:
    def __init__(self, app_id: str, app_secret: str, timeout_seconds: int = 20):
        self.client = FeishuBaseClient(app_id, app_secret, timeout_seconds=timeout_seconds)

    def send_to_group(
        self,
        chat_id: str,
        conversation_id: str,
        context: dict[str, Any],
        result: dict[str, Any],
        idempotency_key: str,
        mention_open_id: str = "",
        dashboard_url: str = "",
        notification_id: str = "",
        draft: dict[str, Any] | None = None,
        messages: list[dict[str, Any]] | None = None,
        action_enabled: bool = False,
        action_status: str = "pending",
    ) -> dict[str, Any]:
        card = handoff_card(
            conversation_id, context, result, mention_open_id, dashboard_url,
            notification_id, draft, messages, action_enabled, action_status,
        )
        payload = {
            "receive_id": _text(chat_id, 128),
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False, separators=(",", ":")),
            "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key)),
        }
        response = self.client.request("POST", "/im/v1/messages?receive_id_type=chat_id", payload)
        return {"message_id": (response.get("data") or {}).get("message_id"), "card": card}

    def update_message(self, message_id: str, card: dict[str, Any]) -> dict[str, Any]:
        response = self.client.request(
            "PATCH",
            f"/im/v1/messages/{_text(message_id, 128)}",
            {"content": json.dumps(card, ensure_ascii=False, separators=(",", ":"))},
        )
        return {"message_id": _text(message_id, 128), "response": response, "card": card}
