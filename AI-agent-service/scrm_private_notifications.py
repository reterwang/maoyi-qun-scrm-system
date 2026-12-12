"""Account-wide notifications for inbound private messages."""
from __future__ import annotations

from contextlib import closing
import json
from scrm_feishu_handoff import _md
import re
import threading
import time
import uuid

from scrm_feishu_settings import HandoffSettingsError


NOTIFICATION_LOCK = threading.RLock()
DEFAULT_MENTION_DELAY_MINUTES = 0
MAX_MENTION_DELAY_MINUTES = 1440


def _normalized_target(target: dict) -> dict:
    normalized = dict(target)
    normalized["mention_delay_minutes"] = int(
        normalized.get("mention_delay_minutes", DEFAULT_MENTION_DELAY_MINUTES) or 0
    )
    return normalized


def _same_target(left: dict, right: dict) -> bool:
    return _normalized_target(left) == _normalized_target(right)


def read_settings(conn) -> dict:
    """Return disabled defaults without inheriting any handoff target."""
    row = conn.execute(
        "SELECT settings_json FROM private_notification_account_settings WHERE singleton=1",
    ).fetchone()
    target = json.loads(row[0]) if row else {
        "enabled": False,
        "chat_id": "", "chat_name": "", "members": [],
    }
    return _normalized_target(target)


def save_settings(connect, directory, payload: dict) -> dict:
    """Validate recipients with the sending bot and persist an isolated target."""
    if not isinstance(payload.get("enabled"), bool):
        raise HandoffSettingsError("通知开关必须是布尔值")
    if "conversation_id" in payload:
        raise HandoffSettingsError("配置已改为当前账号全局生效，请刷新页面后重新保存")
    # Turning off must work even if Feishu is unavailable.
    target = None
    if payload["enabled"]:
        chat_id = payload.get("chat_id")
        ids = payload.get("mention_open_ids")
        delay = payload.get("mention_delay_minutes", DEFAULT_MENTION_DELAY_MINUTES)
        if (isinstance(delay, bool) or not isinstance(delay, (int, float))
                or not float(delay).is_integer()):
            raise HandoffSettingsError("@ 延迟必须是整数分钟")
        delay = int(delay)
        if not 0 <= delay <= MAX_MENTION_DELAY_MINUTES:
            raise HandoffSettingsError("@ 延迟必须在 0 至 1440 分钟之间")
        if not isinstance(chat_id, str) or not re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id):
            raise HandoffSettingsError("请输入有效的飞书群 ID")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or any(not isinstance(item, str) or not re.fullmatch(r"ou_[A-Za-z0-9_-]+", item) for item in ids)):
            raise HandoffSettingsError("请选择 1 至 100 位群成员")
        path = directory._chat_path(chat_id)
        chat = directory._request(path)
        if directory._request(path + "/members/is_in_chat").get("is_in_chat") is not True:
            raise HandoffSettingsError("当前客服应用机器人不在该群，请先加入同一个机器人")
        people = {item["open_id"]: item for item in directory.members(chat_id)}
        ids = list(dict.fromkeys(ids))
        if any(item not in people for item in ids):
            raise HandoffSettingsError("所选人员已不在群内，请重新读取成员")
        target = {"enabled": True,
                  "chat_id": chat_id, "chat_name": str(chat.get("name") or "未命名群"),
                  "members": [people[item] for item in ids],
                  "mention_delay_minutes": delay}
    with NOTIFICATION_LOCK, closing(connect()) as conn, conn:
        previous = read_settings(conn)
        if target is None:
            target = {**previous, "enabled": False}
        conn.execute(
            "INSERT INTO private_notification_account_settings VALUES (1, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET settings_json=excluded.settings_json",
            (json.dumps(target, ensure_ascii=False),),
        )
        if not _same_target(target, previous):
            conn.execute(
                "UPDATE private_message_notifications SET status='cancelled' "
                "WHERE status IN ('pending','waiting_ai')",
            )
    return target


def enqueue(conn, conversation_id: str, message_id: str, sender: str, content: str) -> None:
    """Persist eligible inbound messages; only completed AI batches can be sent."""
    target = read_settings(conn)
    if not target["enabled"]:
        return
    payload = {"version": 2, "target": target, "sender": sender[:120], "content": content[:4000],
               "enqueued_at": time.time()}
    conn.execute(
        "INSERT OR IGNORE INTO private_message_notifications "
        "(conversation_id,message_id,payload_json,delivery_uuid,status) VALUES (?,?,?,?,'waiting_ai')",
        (conversation_id, message_id, json.dumps(payload, ensure_ascii=False), str(uuid.uuid4())),
    )


def register_support_batch(conn, conversation_id: str, source_ids: list, result: dict, *, await_support=True) -> bool:
    """Remember a transfer's exact source batch, independent of its confirmation text."""
    rows = conn.execute(
        "SELECT * FROM private_message_notifications WHERE conversation_id=? AND status='waiting_ai' "
        "AND message_id IN (SELECT value FROM json_each(?))", (conversation_id, json.dumps(source_ids)),
    ).fetchall()
    if not rows:
        return False
    target = read_settings(conn)
    registered = False
    for row in rows:
        payload = json.loads(row['payload_json'])
        if not _same_target(payload['target'], target) or not target['enabled']:
            continue
        if not await_support:
            registered = True
            continue
        payload['support_batch'] = {'source_ids': source_ids, 'result': result, 'wait_started_at': time.time()}
        conn.execute("UPDATE private_message_notifications SET payload_json=? WHERE id=?",
                     (json.dumps(payload, ensure_ascii=False), row['id']))
        registered = True
    return registered


def resolve_support_batches(connect, fetch_draft, add_record) -> None:
    """Poll asynchronous support drafts before sending, never update an existing card."""
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM private_message_notifications WHERE status='waiting_ai' "
            "AND next_attempt<=? AND json_extract(payload_json,'$.support_batch') IS NOT NULL ORDER BY id LIMIT 20",
            (time.time(),),
        ).fetchall()
    seen = set()
    for row in rows:
        payload = json.loads(row['payload_json'])
        batch = payload['support_batch']
        result = batch['result']
        key = (row['conversation_id'], tuple(batch['source_ids']))
        if key in seen:
            continue
        seen.add(key)
        with closing(connect()) as conn:
            if not _same_target(read_settings(conn), payload['target']):
                continue
        draft = ({'status': 'ready', 'reply_draft': result['reply']} if result.get('reply')
                 else fetch_draft(result.get('trace_id')))
        if 'wait_started_at' not in batch:
            batch['wait_started_at'] = time.time()
            with closing(connect()) as conn, conn:
                conn.execute("UPDATE private_message_notifications SET payload_json=json_set(payload_json, "
                             "'$.support_batch.wait_started_at',?) WHERE conversation_id=? AND status='waiting_ai' "
                             "AND message_id IN (SELECT value FROM json_each(?))",
                             (batch['wait_started_at'], row['conversation_id'], json.dumps(batch['source_ids'])))
        # A completed transfer must still reach an operator when its optional
        # draft fails. Transport/auth failures are not terminal draft results.
        failed = draft.get('status') in {'failed', 'disabled'} and not draft.get('reason')
        # Runtime may publish its gap shortly after returning the transfer.
        # Give that insert time to finish, but do not wait forever for a gap
        # which was never created (e.g. a non-knowledge-gap transfer).
        failed = failed or (draft.get('status') == 'not_found' and not draft.get('reason')
                            and time.time() - batch['wait_started_at'] >= 30)
        rule = 'private_notification_support_failed' if failed else 'private_notification_support'
        if not failed and (draft.get('status') not in {'ready', 'needs_facts'} or draft.get('mock') or not str(draft.get('reply_draft') or '').strip()):
            with closing(connect()) as conn, conn:
                conn.execute("UPDATE private_message_notifications SET next_attempt=? WHERE conversation_id=? "
                             "AND status='waiting_ai' AND message_id IN (SELECT value FROM json_each(?))",
                             (time.time() + 5, row['conversation_id'], json.dumps(batch['source_ids'])))
            continue
        # add_reply_record and the outbox share this account database. Recover a
        # completed insert after interruption rather than creating another draft.
        with closing(connect()) as conn:
            existing = conn.execute("SELECT id FROM reply_records WHERE conversation_id=? "
                                    "AND rule IN ('private_notification_support','private_notification_support_failed') AND source_message_ids=? LIMIT 1",
                                    (row['conversation_id'], json.dumps(batch['source_ids'], ensure_ascii=False))).fetchone()
        if not existing:
            add_record(row['conversation_id'], batch['source_ids'], rule=rule,
                       reply_content='' if failed else draft['reply_draft'], status='suggested' if failed else 'pending_review',
                       ai_provider='local_runtime', trace_id=result.get('trace_id'),
                       result=json.dumps({'ai_result': result, 'handoff_required': False}, ensure_ascii=False))


def prepare_batches(conn) -> None:
    """Promote exact completed reply batches; never send a generating draft."""
    # Old per-message queue items must not be delivered after this upgrade.
    conn.execute("UPDATE private_message_notifications SET status='cancelled' "
                 "WHERE status='pending' AND json_extract(payload_json,'$.version') IS NOT 2")
    records = conn.execute(
        "SELECT DISTINCT r.* FROM reply_records r JOIN private_message_notifications n "
        "ON n.conversation_id=r.conversation_id AND n.status='waiting_ai' "
        "AND n.message_id IN (SELECT value FROM json_each(r.source_message_ids)) "
        "WHERE r.status IN ('pending_review','suggested','sent') "
        "AND (length(trim(COALESCE(r.reply_content,'')))>0 OR r.rule IN ('ai_runtime_unavailable','private_notification_support_failed')) "
        "AND (r.rule='ai_runtime' OR r.ai_provider='local_runtime') "
        "AND r.rule NOT LIKE 'control_state_%' ORDER BY r.id LIMIT 100"
    ).fetchall()
    for record in records:
        source_ids = json.loads(record['source_message_ids'])
        batch = conn.execute(
            "SELECT * FROM private_message_notifications WHERE conversation_id=? "
            "AND status='waiting_ai' AND message_id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (record['conversation_id'], json.dumps(source_ids)),
        ).fetchall()
        if not batch:
            continue
        payloads = [json.loads(item['payload_json']) for item in batch]
        target = read_settings(conn)
        if any(not _same_target(item['target'], target) for item in payloads):
            conn.executemany("UPDATE private_message_notifications SET status='cancelled' WHERE id=?",
                             [(item['id'],) for item in batch])
            continue
        payload = {"version": 2, "target": target, "reply_record_id": record['id'],
                   "ai_failed": record['rule'] in {'ai_runtime_unavailable', 'private_notification_support_failed'},
                   "support_failed": record['rule'] == 'private_notification_support_failed',
                   "draft": record['reply_content'], "reply_status": record['status'],
                   "messages": [{"sender": item['sender'], "content": item['content']} for item in payloads],
                   "source_ids": source_ids, "action_status": "pending"}
        last_message_at = max(float(item.get('enqueued_at') or 0) for item in payloads)
        payload['mention_due_at'] = last_message_at + target['mention_delay_minutes'] * 60
        conn.executemany("UPDATE private_message_notifications SET status='batched' WHERE id=?",
                         [(item['id'],) for item in batch[1:]])
        conn.execute("UPDATE private_message_notifications SET status='pending',payload_json=?,next_attempt=? WHERE id=?",
                     (json.dumps(payload, ensure_ascii=False), payload['mention_due_at'], batch[0]['id']))


def notification_card(payload: dict, notification_id: str, dashboard_url: str, action_enabled: bool) -> dict:
    """Create one immutable Card 2.0, with a form only for a reviewable draft."""
    draft = payload['draft'] or ''
    failed = payload.get('ai_failed', False)
    editable = not failed and action_enabled and payload['reply_status'] in {'pending_review', 'suggested'} and len(draft) <= 1000
    mentions = ' '.join('<at id=' + person['open_id'] + '></at>' for person in payload['target']['members'])
    lines = [_md(item['sender'], 120) + '：' + _md(item['content'], 4000) for item in payload['messages']]
    # Keep the card within Feishu's size limit; full history remains in the workbench.
    message_text = '<br>'.join(lines)
    if len(message_text) > 12000:
        message_text = message_text[:12000] + '<br>消息较长，完整内容请打开工作台查看。'
    elements = [
        {"tag": "markdown", "content": mentions},
        {"tag": "column_set", "background_style": "blue-50", "columns": [
            {"tag": "column", "width": "weighted", "weight": 1, "elements": [
                {"tag": "markdown", "content": "**静默窗口内的客户消息（" + str(len(lines)) + " 条）**\n" + message_text}
            ]}
        ]},
    ]
    if editable:
        elements.append({"tag": "form", "name": "reply_form", "elements": [
            {"tag": "input", "name": "reply_content", "required": True,
             "input_type": "multiline_text", "rows": 5, "max_length": 1000,
             "default_value": draft, "label": {"tag": "plain_text", "content": "AI 草稿（可直接编辑）"}},
            {"tag": "button", "name": "private_accept_" + notification_id,
             "form_action_type": "submit", "type": "primary_filled", "width": "fill",
             "text": {"tag": "plain_text", "content": "采纳并发送"},
             "confirm": {"title": {"tag": "plain_text", "content": "确认发送"},
                         "text": {"tag": "plain_text", "content": "将编辑后的内容发送给此客户。"}}},
        ]})
    else:
        label = 'AI 处理失败' if failed else ('AI 已发送的回复' if payload['reply_status'] == 'sent' else 'AI 回复草稿')
        if failed:
            draft = 'AI 服务超时或不可用，未生成回复。请打开工作台人工处理这批客户消息。'
            if payload.get('support_failed'):
                draft = 'AI 已判定需要人工处理，但没有可用的辅助草稿。请打开工作台处理这批客户消息。'
        elements.append({"tag": "markdown", "content": '**' + label + '**\n' + _md(draft, 4000)})
        if payload['reply_status'] != 'sent':
            reason = '请打开对应工作台会话查看和处理。'
            elements.append({"tag": "markdown", "content": reason})
    if dashboard_url:
        elements.append({"tag": "button", "type": "default", "width": "fill",
                         "text": {"tag": "plain_text", "content": "打开对应工作台会话"},
                         "behaviors": [{"type": "open_url", "default_url": dashboard_url}]})
    return {"schema": "2.0", "config": {"width_mode": "default", "enable_forward": False},
            "header": {"title": {"tag": "plain_text", "content": "客户私聊 · 需要人工处理" if failed else "客户私聊 · AI 回复已完成"}, "template": "orange" if failed else "blue"},
            "body": {"elements": elements}}


def process_once(connect, client_factory, limit: int = 20, *, dashboard_url=lambda cid: '', action_enabled=False, register_action=None) -> int:
    """Send a completed batch once; retries use the same UUID and never PATCH."""
    sent = 0
    with NOTIFICATION_LOCK, closing(connect()) as conn, conn:
        prepare_batches(conn)
    for _ in range(limit):
        with NOTIFICATION_LOCK:
            with closing(connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM private_message_notifications WHERE status='pending' "
                    "AND next_attempt<=? ORDER BY id LIMIT 1", (time.time(),),
                ).fetchone()
                if row is None:
                    break
                payload = json.loads(row["payload_json"])
                target = payload["target"]
                record = conn.execute("SELECT status,reply_content FROM reply_records WHERE id=?", (payload['reply_record_id'],)).fetchone()
                if (not _same_target(read_settings(conn), target) or not record
                        or record['status'] not in {'pending_review', 'suggested', 'sent'}):
                    with conn:
                        conn.execute("UPDATE private_message_notifications SET status='cancelled' WHERE id=?", (row["id"],))
                    continue
                # Freeze payload on first attempt so retries cannot change the card.
                if 'card' not in payload:
                    payload['reply_status'] = record['status']
                    payload['draft'] = record['reply_content']
                    actions_ready = action_enabled and not payload.get('ai_failed')
                    notification_id = row['delivery_uuid'].replace('-', '')
                    if actions_ready and register_action:
                        try:
                            registration = register_action(notification_id, target)
                            actions_ready = registration.get('action_type') == 'accept_private_notification_draft'
                        except Exception:
                            actions_ready = False
                    payload['card'] = notification_card(payload, notification_id,
                                                        dashboard_url(row['conversation_id']), actions_ready)
                    with conn:
                        conn.execute("UPDATE private_message_notifications SET payload_json=? WHERE id=?",
                                     (json.dumps(payload, ensure_ascii=False), row['id']))
            attempts = row["attempts"] + 1
            try:
                response = client_factory().request("POST", "/im/v1/messages?receive_id_type=chat_id", {
                    "receive_id": target["chat_id"], "msg_type": "interactive",
                    "content": json.dumps(payload['card'], ensure_ascii=False), "uuid": row["delivery_uuid"],
                })
                remote_id = (response.get("data") or {}).get("message_id")
                if not remote_id:
                    raise ValueError("missing message id")
                status, error = "sent", ""
                sent += 1
            except Exception:
                status = "failed" if attempts >= 3 else "pending"
                error, remote_id = "飞书发送失败，请检查机器人权限和网络", ""
            with closing(connect()) as conn, conn:
                conn.execute(
                    "UPDATE private_message_notifications SET status=?,attempts=?,next_attempt=?,"
                    "error=?,remote_message_id=? WHERE id=?",
                    (status, attempts, time.time() + 10 * attempts, error, remote_id, row["id"]),
                )
    return sent


def accept_draft(connect, approve, notification_id: str, operator: str, content: str) -> dict:
    """Authorize this account's recipients and use the workbench's atomic review claim."""
    if not isinstance(content, str) or not content.strip() or len(content) > 1000:
        return {"ok": False, "error": "回复内容必须为 1 至 1000 字"}
    with NOTIFICATION_LOCK, closing(connect()) as conn:
        row = conn.execute("SELECT * FROM private_message_notifications WHERE replace(delivery_uuid,'-','')=?",
                           (notification_id,)).fetchone()
        if not row or row['status'] != 'sent':
            return {"ok": False, "error": "通知不存在或尚未发送"}
        payload = json.loads(row['payload_json'])
        target = read_settings(conn)
        if (not target['enabled'] or not _same_target(payload['target'], target)
                or operator not in {p['open_id'] for p in target['members']}):
            return {"ok": False, "error": "通知已关闭、配置已变更或无权操作"}
        if payload.get('action_status') != 'pending':
            return {"ok": False, "error": "该回复已处理，请到工作台查看结果"}
        payload.update(action_status='sending', operator_open_id=operator)
        with conn:
            conn.execute("UPDATE private_message_notifications SET payload_json=? WHERE id=?",
                         (json.dumps(payload, ensure_ascii=False), row['id']))
    try:
        result = approve(payload['reply_record_id'], reply_content=content.strip())
    except Exception:
        result = {"ok": False, "error": "发送结果未确认，请在工作台查看，勿重复发送"}
    with closing(connect()) as conn, conn:
        payload['action_status'] = 'accepted' if result.get('ok') else 'failed'
        conn.execute("UPDATE private_message_notifications SET payload_json=? WHERE id=?",
                     (json.dumps(payload, ensure_ascii=False), row['id']))
    return result
