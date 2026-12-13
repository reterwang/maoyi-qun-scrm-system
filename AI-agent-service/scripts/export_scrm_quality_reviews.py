"""Export SCRM AI/manual reply quality and review records to CSV.

The exported CSV is encoded as UTF-8 with BOM so it can be imported into
Feishu Sheets/Base without garbled Chinese text.
"""

import argparse
import csv
import json
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

USER_CONFIG = {
    # 本地 SCRM SQLite 数据库路径。
    "db_path": str(ROOT / "customer_service.db"),
    # 导出目录。
    "output_dir": str(ROOT / "outputs" / "quality_export"),
    # 默认导出最近多少天；为空/0 表示不按时间过滤。
    "days": 30,
    # 只导出某一次 AI 质量分析 run_id；为空表示导出所有已关联质量分析的记录。
    "run_id": "",
    # 是否包含没有质量评分、但有回复记录/人工审核记录的回复。
    "include_unscored": True,
    # 是否只导出 AI 相关记录；False 会包含人工手动发送和本地规则回复。
    "ai_only": False,
    # 输出文件名；为空则自动按时间生成。
    "output_csv": "",
    # 是否同步到飞书多维表格。
    "sync_feishu": False,
    # 飞书 Base token。来自用户指定的 ai客服回复质量分析多维表。
    "feishu_base_token": "HWXsbSHJdaC6jSsfIIAc6Rlznse",
    # 飞书 table id。来自用户指定 URL 的 table 参数。
    "feishu_table_id": "tblatqGAfe7J8sQA",
    # 同步前自动创建缺失字段。
    "feishu_create_missing_fields": True,
    # 单次批量创建记录数量，飞书建议不超过 200。
    "feishu_batch_size": 100,
}


ALL_HEADERS = [
    "reply_record_id",
    "quality_evaluation_id",
    "quality_run_id",
    "conversation_id",
    "conversation_type",
    "display_name",
    "account_id",
    "reply_origin",
    "reply_rule",
    "reply_status",
    "review_action",
    "edited_by_human",
    "ai_draft_reply",
    "final_reply",
    "reply_created_at",
    "reply_sent_at",
    "total_score",
    "should_reply",
    "handoff_assessment",
    "issues",
    "improvement_targets",
    "quality_reason",
    "human_review_status",
    "human_review_action",
    "human_review_reason",
    "human_suggested_change",
    "human_review_priority",
    "human_review_owner",
    "source_message_ids",
    "trigger_messages",
]


HEADERS = [
    "reply_record_id",
    "reply_origin",
    "conversation_id",
    "conversation_type",
    "display_name",
    "edited_by_human",
    "ai_draft_reply",
    "final_reply",
    "reply_sent_at",
    "total_score",
    "issues",
    "quality_reason",
    "human_review_status",
    "human_review_action",
    "human_suggested_change",
    "trigger_messages",
]


FEISHU_FIELD_MAP = {
    "reply_record_id": "回复记录ID",
    "quality_evaluation_id": "质量评估ID",
    "quality_run_id": "质量分析RunID",
    "conversation_id": "会话ID",
    "conversation_type": "会话类型",
    "display_name": "会话名称",
    "account_id": "客服账号ID",
    "reply_origin": "回复来源",
    "reply_rule": "回复规则",
    "reply_status": "回复状态",
    "review_action": "审核动作",
    "edited_by_human": "是否人工编辑",
    "ai_draft_reply": "AI原稿",
    "final_reply": "最终发送内容",
    "reply_created_at": "回复创建时间",
    "reply_sent_at": "回复发送时间",
    "total_score": "质量总分",
    "should_reply": "是否应该回复",
    "handoff_assessment": "转人工判断",
    "issues": "问题点",
    "improvement_targets": "优化方向",
    "quality_reason": "质量分析原因",
    "human_review_status": "人工复盘状态",
    "human_review_action": "人工复盘动作",
    "human_review_reason": "人工复盘原因",
    "human_suggested_change": "人工建议改法",
    "human_review_priority": "人工复盘优先级",
    "human_review_owner": "负责人",
    "source_message_ids": "触发消息ID",
    "trigger_messages": "触发消息内容",
}


FEISHU_FIELD_TYPES = {
    "质量总分": "number",
}


def parse_args():
    parser = argparse.ArgumentParser(description="导出本地 SCRM AI/人工回复质量复盘记录。")
    parser.add_argument("--db-path", default=USER_CONFIG["db_path"], help="SQLite 数据库路径。")
    parser.add_argument("--output-dir", default=USER_CONFIG["output_dir"], help="导出目录。")
    parser.add_argument("--days", type=int, default=int(USER_CONFIG["days"] or 0), help="导出最近 N 天；0 表示不过滤。")
    parser.add_argument("--run-id", default=USER_CONFIG["run_id"], help="只导出指定质量分析 run_id。")
    parser.add_argument("--include-unscored", action=argparse.BooleanOptionalAction, default=USER_CONFIG["include_unscored"], help="包含未评分但已发送/审核的回复。")
    parser.add_argument("--ai-only", action=argparse.BooleanOptionalAction, default=USER_CONFIG["ai_only"], help="只导出 AI 相关回复。")
    parser.add_argument("--output-csv", default=USER_CONFIG["output_csv"], help="输出 CSV 文件路径。")
    parser.add_argument("--sync-feishu", action=argparse.BooleanOptionalAction, default=USER_CONFIG["sync_feishu"], help="同步到飞书多维表格。")
    parser.add_argument("--feishu-base-token", default=USER_CONFIG["feishu_base_token"], help="飞书 Base token。")
    parser.add_argument("--feishu-table-id", default=USER_CONFIG["feishu_table_id"], help="飞书 table id。")
    parser.add_argument("--feishu-create-missing-fields", action=argparse.BooleanOptionalAction, default=USER_CONFIG["feishu_create_missing_fields"], help="同步前自动创建缺失字段。")
    parser.add_argument("--feishu-batch-size", type=int, default=int(USER_CONFIG["feishu_batch_size"] or 100), help="飞书批量创建每批条数。")
    return parser.parse_args()


def as_text(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def parse_jsonish(value, fallback=None):
    if fallback is None:
        fallback = {}
    if not value:
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def ts_text(value):
    if not value:
        return ""
    try:
        return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def classify_origin(rule, review_action, edited):
    lower_rule = (rule or "").lower()
    action = (review_action or "").lower()
    edited_bool = str(edited or "").strip() in {"1", "true", "True"}
    if lower_rule == "manual_reply" or action.startswith("manual_reply"):
        return "人工手动发送"
    if action == "approved_edited" or edited_bool:
        return "AI生成后人工编辑发送"
    if action == "approved_unchanged":
        return "AI生成后直接确认发送"
    if "dify" in lower_rule:
        return "AI自动发送/模拟发送"
    if lower_rule == "greeting":
        return "打招呼规则自动发送"
    return "本地规则自动发送"


def latest_review_subquery():
    return """
        SELECT ev.*
        FROM reply_review_events ev
        JOIN (
            SELECT reply_record_id, MAX(id) AS max_id
            FROM reply_review_events
            WHERE reply_record_id IS NOT NULL
            GROUP BY reply_record_id
        ) latest ON latest.reply_record_id = ev.reply_record_id
            AND latest.max_id = ev.id
    """


def build_query(args):
    params = []
    where = [
        "r.status IN ('sent', 'simulated')",
        "r.reply_content IS NOT NULL",
        "TRIM(r.reply_content) <> ''",
        "(r.rule IS NULL OR substr(r.rule, -3) <> '_at')",
    ]
    if args.days and args.days > 0:
        where.append("COALESCE(r.sent_at, r.created_at, 0) >= ?")
        params.append(int(time.time()) - args.days * 86400)
    if args.run_id:
        where.append("e.run_id = ?")
        params.append(int(args.run_id))
    if not args.include_unscored:
        where.append("e.id IS NOT NULL")
    if args.ai_only:
        where.append("(LOWER(COALESCE(r.rule, '')) LIKE '%dify%' OR rev.action IN ('approved_edited', 'approved_unchanged'))")
    query = f"""
        SELECT
            r.id AS reply_record_id,
            r.conversation_id,
            r.account_id,
            r.source_message_ids,
            r.rule AS reply_rule,
            r.reply_content AS final_reply,
            r.status AS reply_status,
            r.created_at AS reply_created_at,
            r.sent_at AS reply_sent_at,
            c.conversation_type,
            c.display_name,
            rev.action AS review_action,
            rev.edited AS edited_by_human,
            rev.draft_reply_content AS ai_draft_reply,
            rev.final_reply_content AS reviewed_final_reply,
            e.id AS quality_evaluation_id,
            e.run_id AS quality_run_id,
            e.total_score,
            e.should_reply,
            e.handoff_assessment,
            e.issues_json,
            e.improvement_targets_json,
            e.reason AS quality_reason,
            e.context_json,
            q.human_status,
            q.action_type AS human_action_type,
            q.human_reason,
            q.suggested_change,
            q.priority,
            q.owner
        FROM reply_records r
        LEFT JOIN conversations c ON c.conversation_id = r.conversation_id
        LEFT JOIN ({latest_review_subquery()}) rev ON rev.reply_record_id = r.id
        LEFT JOIN ai_reply_evaluations e ON e.reply_record_id = r.id
        LEFT JOIN quality_review_actions q ON q.evaluation_id = e.id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(r.sent_at, r.created_at, 0) DESC, r.id DESC
    """
    return query, params


def trigger_messages_from_context(context):
    messages = context.get("source_messages") if isinstance(context, dict) else []
    if not isinstance(messages, list):
        return ""
    parts = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        sender = item.get("sender_name") or item.get("sender_id") or item.get("direction") or ""
        content = item.get("content") or f"[{item.get('message_type') or 'non_text'}]"
        parts.append(f"{sender}: {content}")
    return "\n".join(parts)


def export_rows(conn, args):
    query, params = build_query(args)
    rows = conn.execute(query, params).fetchall()
    exported = []
    for row in rows:
        item = dict(row)
        context = parse_jsonish(item.get("context_json"), {})
        issues = parse_jsonish(item.get("issues_json"), [])
        targets = parse_jsonish(item.get("improvement_targets_json"), [])
        review_action = item.get("review_action") or ""
        origin = classify_origin(item.get("reply_rule"), review_action, item.get("edited_by_human"))
        final_reply = item.get("reviewed_final_reply") or item.get("final_reply") or ""
        ai_draft = item.get("ai_draft_reply") or ""
        exported.append(
            {
                "reply_record_id": item.get("reply_record_id"),
                "quality_evaluation_id": item.get("quality_evaluation_id"),
                "quality_run_id": item.get("quality_run_id"),
                "conversation_id": item.get("conversation_id"),
                "conversation_type": item.get("conversation_type"),
                "display_name": item.get("display_name"),
                "account_id": item.get("account_id"),
                "reply_origin": origin,
                "reply_rule": item.get("reply_rule"),
                "reply_status": item.get("reply_status"),
                "review_action": review_action,
                "edited_by_human": item.get("edited_by_human"),
                "ai_draft_reply": ai_draft,
                "final_reply": final_reply,
                "reply_created_at": ts_text(item.get("reply_created_at")),
                "reply_sent_at": ts_text(item.get("reply_sent_at")),
                "total_score": item.get("total_score"),
                "should_reply": item.get("should_reply"),
                "handoff_assessment": item.get("handoff_assessment"),
                "issues": as_text(issues),
                "improvement_targets": as_text(targets),
                "quality_reason": item.get("quality_reason"),
                "human_review_status": item.get("human_status"),
                "human_review_action": item.get("human_action_type"),
                "human_review_reason": item.get("human_reason"),
                "human_suggested_change": item.get("suggested_change"),
                "human_review_priority": item.get("priority"),
                "human_review_owner": item.get("owner"),
                "source_message_ids": item.get("source_message_ids"),
                "trigger_messages": trigger_messages_from_context(context),
            }
        )
    return exported


def output_path(args):
    if args.output_csv:
        return Path(args.output_csv)
    out_dir = Path(args.output_dir)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_run_{args.run_id}" if args.run_id else ""
    return out_dir / f"scrm_quality_reviews{suffix}_{stamp}.csv"


def lark_cli_path():
    for name in ("lark-cli.cmd", "lark-cli.exe", "lark-cli"):
        path = shutil.which(name)
        if path:
            return path
    raise RuntimeError("lark-cli not found in PATH")


def run_lark(args):
    command = [lark_cli_path(), *args, "--format", "json"]
    proc = subprocess.run(command, text=True, encoding="utf-8", errors="replace", capture_output=True)
    output = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"lark-cli failed: {' '.join(command)}\n{proc.stderr or proc.stdout}")
    try:
        data = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"lark-cli returned non-json: {output[:500]}") from exc
    if not data.get("ok", True):
        raise RuntimeError(f"lark-cli api error: {json.dumps(data, ensure_ascii=False)[:1000]}")
    return data


def feishu_fields(base_token, table_id):
    data = run_lark([
        "base", "+field-list",
        "--base-token", base_token,
        "--table-id", table_id,
        "--limit", "200",
    ])
    fields = (data.get("data") or {}).get("fields") or []
    return {field.get("name"): field for field in fields if field.get("name")}


def ensure_feishu_fields(base_token, table_id):
    existing = feishu_fields(base_token, table_id)
    created = []
    for field_name in [FEISHU_FIELD_MAP[key] for key in HEADERS]:
        if field_name in existing:
            continue
        field_type = FEISHU_FIELD_TYPES.get(field_name, "text")
        payload = {"name": field_name, "type": field_type}
        run_lark([
            "base", "+field-create",
            "--base-token", base_token,
            "--table-id", table_id,
            "--json", json.dumps(payload, ensure_ascii=False),
        ])
        created.append(field_name)
    return created


def existing_feishu_records(base_token, table_id):
    existing = {}
    offset = 0
    while True:
        data = run_lark([
            "base", "+record-list",
            "--base-token", base_token,
            "--table-id", table_id,
            "--field-id", FEISHU_FIELD_MAP["reply_record_id"],
            "--offset", str(offset),
            "--limit", "200",
        ])
        body = data.get("data") or {}
        fields = body.get("fields") or []
        rows = body.get("data") or []
        record_ids = body.get("record_id_list") or []
        try:
            key_index = fields.index(FEISHU_FIELD_MAP["reply_record_id"])
        except ValueError:
            key_index = 0
        for index, row in enumerate(rows):
            if index >= len(record_ids):
                continue
            value = row[key_index] if isinstance(row, list) and key_index < len(row) else None
            if value not in (None, ""):
                existing[str(value)] = record_ids[index]
        if not body.get("has_more"):
            break
        offset += len(rows) or 200
    return existing


def feishu_value(header, value):
    if value in ("", None):
        return None
    if FEISHU_FIELD_MAP[header] == "质量总分":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return str(value)


def row_to_feishu_fields(row):
    return {FEISHU_FIELD_MAP[key]: feishu_value(key, row.get(key)) for key in HEADERS}


def chunked(items, size):
    size = max(1, int(size or 100))
    for start in range(0, len(items), size):
        yield items[start:start + size]


def sync_feishu(rows, args):
    base_token = args.feishu_base_token
    table_id = args.feishu_table_id
    if not base_token or not table_id:
        raise ValueError("missing --feishu-base-token or --feishu-table-id")
    created_fields = []
    if args.feishu_create_missing_fields:
        created_fields = ensure_feishu_fields(base_token, table_id)
    existing = existing_feishu_records(base_token, table_id)
    create_rows = []
    update_rows = []
    for row in rows:
        business_id = str(row.get("reply_record_id") or "")
        if not business_id:
            continue
        fields = row_to_feishu_fields(row)
        record_id = existing.get(business_id)
        if record_id:
            update_rows.append((record_id, fields))
        else:
            create_rows.append(fields)
    created = 0
    updated = 0
    field_order = [FEISHU_FIELD_MAP[key] for key in HEADERS]
    for batch in chunked(create_rows, args.feishu_batch_size):
        payload = {
            "fields": field_order,
            "rows": [[item.get(field) for field in field_order] for item in batch],
        }
        run_lark([
            "base", "+record-batch-create",
            "--base-token", base_token,
            "--table-id", table_id,
            "--json", json.dumps(payload, ensure_ascii=False),
        ])
        created += len(batch)
    for record_id, fields in update_rows:
        run_lark([
            "base", "+record-upsert",
            "--base-token", base_token,
            "--table-id", table_id,
            "--record-id", record_id,
            "--json", json.dumps(fields, ensure_ascii=False),
        ])
        updated += 1
    return {
        "created_fields": created_fields,
        "created_records": created,
        "updated_records": updated,
        "existing_records": len(existing),
    }


def main():
    args = parse_args()
    db_path = Path(args.db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"database not found: {db_path}")
    out_path = output_path(args)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = export_rows(conn, args)
    with out_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADERS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    result = {"ok": True, "rows": len(rows), "output_csv": str(out_path)}
    if args.sync_feishu:
        result["feishu"] = sync_feishu(rows, args)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
