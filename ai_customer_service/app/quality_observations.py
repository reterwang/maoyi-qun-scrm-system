"""Read-only quality observations for human evaluation and export."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row


INTENT_LABELS = {
    "unclear": "意图不明确",
    "greeting": "寒暄或确认",
    "price_query": "价格查询",
    "platform_introduction": "平台介绍",
    "platform_selling": "平台卖货咨询",
    "cancel_order": "取消订单",
    "order_process": "订单流程咨询",
    "order_status": "订单状态查询",
    "transaction_dispute": "交易纠纷",
    "transaction_risk": "交易规则与风险咨询",
    "complaint_registration": "投诉登记",
    "membership_query": "会员咨询",
    "platform_membership": "平台会员与规则咨询",
    "membership_refund": "会员退款咨询",
    "operation_guide": "办理流程咨询",
    "account_issue": "账号问题",
    "human_request": "要求人工客服",
}
WINDOW_HOURS = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30, "all": None}
REPORT_TIMEZONE = ZoneInfo("Asia/Shanghai")


def intent_text(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "未识别"
    label = INTENT_LABELS.get(raw)
    return f"{label}（{raw}）" if label else f"其他意图（{raw}）"


def finite_score(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
        return score if math.isfinite(score) else None
    except (TypeError, ValueError):
        return None


def knowledge_view(document: dict[str, Any], excerpt_length: int = 1200) -> dict[str, Any]:
    provider_score = finite_score(
        document.get("provider_score") if "provider_score" in document else document.get("score")
    )
    content = " ".join(str(document.get("content") or "").split())[:excerpt_length]
    return {
        "document_id": str(document.get("document_id") or ""),
        "chunk_id": str(document.get("chunk_id") or ""),
        "backend": str(document.get("backend") or "legacy"),
        "title": str(document.get("title") or document.get("source") or document.get("document_id") or "未命名知识")[:300],
        "content_excerpt": content,
        "similarity": provider_score,
        "rank_score": finite_score(document.get("score")),
    }


def build_quality_report(
    trace_rows: list[dict[str, Any]], node_rows: list[dict[str, Any]], window: str
) -> dict[str, Any]:
    """Build one report without inventing accuracy or recall labels."""
    nodes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in node_rows:
        nodes[str(row.get("trace_id") or "")].append(row)

    items = []
    provider_top1: dict[str, list[float]] = defaultdict(list)
    tool_total = tool_success = retrieved_total = 0
    for trace in trace_rows:
        trace_id = str(trace.get("trace_id") or "")
        response = trace.get("response_json") or {}
        decision = response.get("decision_summary") or {}
        intent_data = decision.get("intent") or {}
        predicted = str(intent_data.get("primary") or "")
        intent_confidence = finite_score(intent_data.get("confidence"))
        documents: list[dict[str, Any]] = []
        tools: list[dict[str, Any]] = []
        seen = set()
        for node in nodes.get(trace_id, []):
            output = node.get("output_json") or {}
            if node.get("node_name") in {"event_understanding", "understand_and_decide"}:
                intents = output.get("intents") or []
                predicted = str(intents[0] if intents else predicted)
                intent_confidence = finite_score(output.get("intent_confidence") if "intent_confidence" in output
                                                 else output.get("confidence"))
            if node.get("node_name") not in {"retrieval", "mcp_ask"}:
                continue
            if node.get("node_name") == "mcp_ask":
                result = output.get("mcp_ask_result") or {}
                tools.append({"name": "mcp.ask", "success": result.get("status") in {"completed", "mock"},
                              "duration_ms": int(result.get("duration_ms") or 0),
                              "result_count": len(output.get("retrieved_documents") or []),
                              "error_type": str(result.get("error_type") or "")})
            for document in output.get("retrieved_documents") or []:
                if not isinstance(document, dict):
                    continue
                view = knowledge_view(document)
                key = (view["backend"], view["document_id"], view["chunk_id"])
                if key not in seen:
                    seen.add(key)
                    documents.append(view)
            for diagnostic in output.get("retrieval_diagnostics") or []:
                if not isinstance(diagnostic, dict):
                    continue
                for backend, status in (diagnostic.get("backends") or {}).items():
                    status = status if isinstance(status, dict) else {}
                    tools.append({
                        "name": f"{backend}.search",
                        "success": bool(status.get("ok")),
                        "duration_ms": int(status.get("latency_ms") or 0),
                        "result_count": int(status.get("result_count") or 0),
                        "error_type": str(status.get("error") or ""),
                    })
        by_provider: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for document in documents:
            by_provider[document["backend"]].append(document)
        for backend, provider_documents in by_provider.items():
            scores = [doc["similarity"] for doc in provider_documents if doc["similarity"] is not None]
            if scores:
                provider_top1[backend].append(max(scores))
        retrieved_total += len(documents)
        tool_total += len(tools)
        tool_success += sum(1 for tool in tools if tool["success"])
        request = trace.get("request_json") or {}
        conversation = request.get("conversation") or {}
        conversation_id = str(conversation.get("conversation_id") or "")
        simulation = bool(conversation.get("simulation_mode")) or conversation_id.startswith(("SIM:", "console-"))
        items.append({
            "trace_id": trace_id,
            "created_at": trace.get("finished_at") or trace.get("started_at"),
            "conversation_type": "simulation" if simulation else "real",
            "question": str(trace.get("query") or "")[:4000],
            "answer": str(trace.get("final_answer") or response.get("reply") or "")[:12000],
            "intent": {"raw": predicted, "text": intent_text(predicted), "confidence": intent_confidence},
            "knowledge": documents,
            "tools": tools,
            "final_action": str(trace.get("final_action") or ""),
            "elapsed_ms": int(trace.get("elapsed_ms") or 0),
            "graph_version": str(trace.get("graph_version") or ""),
        })
    providers = {
        backend: {"samples": len(scores), "average_top1_similarity": sum(scores) / len(scores)}
        for backend, scores in provider_top1.items() if scores
    }
    return {
        "window": window,
        "summary": {
            "request_count": len(items),
            "intent_observation_count": sum(1 for item in items if item["intent"]["raw"]),
            "retrieved_document_count": retrieved_total,
            "average_documents_per_request": retrieved_total / len(items) if items else 0,
            "tool_call_count": tool_total,
            "tool_success_count": tool_success,
            "tool_success_rate": tool_success / tool_total if tool_total else None,
            "similarity_by_provider": providers,
            "intent_accuracy": None,
            "knowledge_recall": None,
            "answer_accuracy": None,
        },
        "items": items,
        "notes": [
            "意图准确率待客服或业务人工判断，当前只展示每轮识别结果。",
            "知识召回率待人工判断，当前只展示召回文档及知识源原始相似度。",
            "回答准确率待人工判断，当前展示每轮 AI 最终回复供客服或业务评审。",
            "不同知识源的相似度口径可能不同，不做跨知识源比较。",
            "工具调用成功率统计在线回答链路中的知识检索及 MCP 问答调用；成功返回不代表证据充分或校验通过。",
        ],
    }


def report_markdown(report: dict[str, Any]) -> str:
    labels = {"24h": "最近24小时", "7d": "最近7天", "30d": "最近30天", "all": "全部时间"}
    summary = report["summary"]
    rate = summary["tool_success_rate"]
    lines = [
        "# AI客服效果观测报告",
        "",
        f"- 统计范围：{labels.get(report['window'], report['window'])}",
        f"- 导出时间：{datetime.now(REPORT_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')}（北京时间）",
        f"- 请求数：{summary['request_count']}",
        f"- 平均每轮召回知识数：{summary['average_documents_per_request']:.2f}",
        f"- 知识检索工具调用成功率：{rate * 100:.2f}%（{summary['tool_success_count']}/{summary['tool_call_count']}）" if rate is not None else "- 知识检索工具调用成功率：暂无调用数据",
        "- 意图识别准确率：待人工评审",
        "- 知识召回率：待人工评审",
        "- 回答准确率：待人工评审",
    ]
    for backend, metric in summary["similarity_by_provider"].items():
        lines.append(f"- {backend} 平均 Top1 相似度：{metric['average_top1_similarity']:.4f}（{metric['samples']}轮）")
    lines.extend(["", "## 逐轮记录", ""])
    for index, item in enumerate(report["items"], 1):
        created_at = item.get("created_at")
        if isinstance(created_at, datetime):
            created_at = created_at.astimezone(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S") + "（北京时间）"
        lines.extend([
            f"### {index}. {created_at or '时间未知'}",
            "",
            f"- Trace：`{item['trace_id']}`",
            f"- 问题：{item['question'] or '未记录'}",
            f"- AI识别意图：{item['intent']['text']}",
            f"- 意图置信度：{item['intent']['confidence'] if item['intent']['confidence'] is not None else '未提供'}",
            f"- AI最终回复：{item['answer'] or '未生成回复'}",
            f"- 最终动作：{item['final_action'] or '未记录'}",
            "",
            "**召回知识**",
            "",
        ])
        if not item["knowledge"]:
            lines.append("- 未召回知识")
        for rank, document in enumerate(item["knowledge"], 1):
            score = document["similarity"] if document["similarity"] is not None else "未提供"
            lines.extend([
                f"{rank}. [{document['backend']}] {document['title']}，原始相似度：{score}",
                f"   - {document['content_excerpt'] or '无正文摘录'}",
            ])
        lines.extend(["", "**工具调用**", ""])
        if not item["tools"]:
            lines.append("- 未记录工具调用")
        for tool in item["tools"]:
            state = "成功" if tool["success"] else f"失败（{tool['error_type'] or '未知错误'}）"
            lines.append(f"- {tool['name']}：{state}，{tool['duration_ms']}ms，返回 {tool['result_count']} 条")
        lines.append("")
    lines.extend(["## 口径说明", "", *[f"- {note}" for note in report["notes"]], ""])
    return "\n".join(lines)


class QualityObservationService:
    def __init__(self, database_url: str):
        self.database_url = database_url

    def list(self, account_id: str, binding_id: str, window: str = "24h", limit: int = 200) -> dict[str, Any]:
        if window not in WINDOW_HOURS:
            raise ValueError("unsupported quality window")
        limit = max(1, min(int(limit), 500))
        clauses = ["request_json#>>'{conversation,account_id}'=%s", "request_json#>>'{conversation,binding_id}'=%s"]
        params: list[Any] = [str(account_id), str(binding_id)]
        if WINDOW_HOURS[window] is not None:
            clauses.append("started_at >= NOW()-(%s * INTERVAL '1 hour')")
            params.append(WINDOW_HOURS[window])
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            traces = conn.execute(
                f"""SELECT trace_id,query,status,final_action,final_answer,graph_version,response_json,request_json,
                           started_at,finished_at,elapsed_ms
                    FROM ai_traces WHERE {' AND '.join(clauses)}
                    ORDER BY started_at DESC LIMIT %s""",
                (*params, limit),
            ).fetchall()
            trace_ids = [row["trace_id"] for row in traces]
            nodes = conn.execute(
                """SELECT trace_id,node_name,output_json,status,elapsed_ms,error_json
                   FROM ai_trace_nodes WHERE trace_id=ANY(%s)
                   AND node_name IN ('event_understanding','understand_and_decide','retrieval','mcp_ask') ORDER BY trace_id,sequence""",
                (trace_ids,),
            ).fetchall() if trace_ids else []
        return build_quality_report([dict(row) for row in traces], [dict(row) for row in nodes], window)
