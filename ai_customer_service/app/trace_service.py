import json
import time
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .langfuse_observability import LangfuseObservability
from .reply_feedback import ReplyFeedbackService, original_draft


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ai_traces (
    trace_id TEXT PRIMARY KEY,
    session_id TEXT,
    user_id TEXT,
    query TEXT,
    status TEXT NOT NULL,
    final_action TEXT,
    final_answer TEXT,
    skill_id TEXT,
    graph_version TEXT,
    workflow_generation TEXT NOT NULL DEFAULT 'legacy',
    skill_version TEXT,
    model_version TEXT,
    retrieval_version TEXT,
    request_json JSONB NOT NULL,
    response_json JSONB,
    error_json JSONB,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    elapsed_ms INTEGER
);

ALTER TABLE ai_traces ADD COLUMN IF NOT EXISTS workflow_generation TEXT NOT NULL DEFAULT 'legacy';

CREATE INDEX IF NOT EXISTS idx_ai_traces_generation_started_id
    ON ai_traces(workflow_generation, started_at DESC, trace_id DESC);
CREATE INDEX IF NOT EXISTS idx_ai_traces_started_id
    ON ai_traces(started_at DESC, trace_id DESC);
CREATE INDEX IF NOT EXISTS idx_ai_traces_account_started_id
    ON ai_traces((request_json#>>'{conversation,account_id}'), started_at DESC, trace_id DESC);

CREATE TABLE IF NOT EXISTS ai_trace_nodes (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL REFERENCES ai_traces(trace_id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    node_name TEXT NOT NULL,
    status TEXT NOT NULL,
    input_json JSONB NOT NULL,
    output_json JSONB,
    error_json JSONB,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    elapsed_ms INTEGER
);

ALTER TABLE ai_trace_nodes ADD COLUMN IF NOT EXISTS model_requests_json JSONB;

CREATE INDEX IF NOT EXISTS idx_ai_trace_nodes_trace_sequence
    ON ai_trace_nodes(trace_id, sequence);

CREATE TABLE IF NOT EXISTS ai_handoff_events (
    handoff_id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL UNIQUE REFERENCES ai_traces(trace_id) ON DELETE CASCADE,
    account_id TEXT NOT NULL DEFAULT '',
    binding_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    conversation_type TEXT NOT NULL DEFAULT 'real',
    event_id TEXT NOT NULL DEFAULT '',
    message_text TEXT NOT NULL DEFAULT '',
    resolved_query TEXT NOT NULL DEFAULT '',
    reason_category TEXT NOT NULL,
    reason_label TEXT NOT NULL,
    reason_detail TEXT NOT NULL DEFAULT '',
    risk_level TEXT NOT NULL DEFAULT 'low',
    primary_intent TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    knowledge_gap BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_handoff_scope_time
    ON ai_handoff_events(account_id, binding_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_handoff_scope_reason_time
    ON ai_handoff_events(account_id, binding_id, reason_category, created_at DESC);

WITH source AS (
    SELECT t.*,
        CASE
            WHEN COALESCE(t.response_json->>'knowledge_gap','false')='true' THEN 'knowledge_gap'
            WHEN COALESCE(t.response_json->>'reason','')='knowledge backend unavailable' THEN 'knowledge_service_unavailable'
            WHEN COALESCE(t.response_json->>'risk_level','low')='high' THEN 'high_risk'
            WHEN COALESCE(t.query,t.request_json#>>'{current_message,content}','') ~ '(转人工|人工客服|找客服|真人客服)' THEN 'explicit_request'
            WHEN COALESCE(t.response_json#>>'{decision_summary,intent,primary}','')='' THEN 'intent_unclear'
            WHEN COALESCE(t.response_json#>>'{decision_summary,answer,verifier_decision}','')='transfer' THEN 'answer_validation_failed'
            ELSE 'other'
        END AS category
    FROM ai_traces t
    WHERE t.final_action='transfer'
      AND NOT EXISTS (SELECT 1 FROM ai_handoff_events h WHERE h.trace_id=t.trace_id)
)
INSERT INTO ai_handoff_events (
    trace_id,account_id,binding_id,conversation_id,conversation_type,event_id,
    message_text,resolved_query,reason_category,reason_label,reason_detail,
    risk_level,primary_intent,confidence,knowledge_gap,created_at
)
SELECT trace_id,
    COALESCE(request_json#>>'{conversation,account_id}',''),
    COALESCE(request_json#>>'{conversation,binding_id}',''),
    COALESCE(request_json#>>'{conversation,conversation_id}',session_id,''),
    CASE WHEN COALESCE(request_json#>>'{conversation,simulation_mode}','false')='true'
              OR COALESCE(request_json#>>'{conversation,conversation_type}','')='simulation'
              OR COALESCE(request_json#>>'{conversation,conversation_id}','') LIKE 'SIM:%'
              OR COALESCE(request_json#>>'{conversation,conversation_id}','') LIKE 'console-%'
         THEN 'simulation' ELSE 'real' END,
    COALESCE(request_json#>>'{current_message,event_id}',trace_id),
    COALESCE(query,request_json#>>'{current_message,content}',''),
    COALESCE(response_json#>>'{decision_summary,context,resolved_query}',query,''),
    category,
    CASE category
        WHEN 'knowledge_gap' THEN '知识缺失'
        WHEN 'knowledge_service_unavailable' THEN '知识服务异常'
        WHEN 'high_risk' THEN '高风险事项'
        WHEN 'explicit_request' THEN '用户明确要求人工'
        WHEN 'intent_unclear' THEN '意图识别不清'
        WHEN 'answer_validation_failed' THEN '回答校验未通过'
        ELSE '其他原因' END,
    COALESCE(NULLIF(response_json->>'knowledge_gap_reason',''),
             NULLIF(response_json->>'reason',''),
             response_json#>>'{decision_summary,answer,reason}',''),
    COALESCE(response_json->>'risk_level','low'),
    COALESCE(response_json#>>'{decision_summary,intent,primary}',''),
    CASE WHEN COALESCE(response_json->>'confidence','') ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$'
         THEN (response_json->>'confidence')::DOUBLE PRECISION ELSE 0 END,
    COALESCE(response_json->>'knowledge_gap','false')='true',
    COALESCE(finished_at,started_at,NOW())
FROM source
ON CONFLICT (trace_id) DO NOTHING;
"""


class TraceService:
    def __init__(self, database_url: str, observability: LangfuseObservability | None = None):
        self.database_url = database_url
        self.observability = observability
        self.reply_feedback = ReplyFeedbackService(database_url)

    def initialize(self) -> None:
        with psycopg.connect(self.database_url) as conn:
            conn.execute(SCHEMA_SQL)
            self.reply_feedback.initialize(conn)
            conn.commit()
        if self.observability:
            self.observability.start()

    def close(self) -> None:
        if self.observability:
            self.observability.close()

    def observation_status(self) -> dict[str, Any]:
        if not self.observability:
            return {"enabled": False, "configured": False, "healthy": False}
        return self.observability.snapshot()

    @staticmethod
    def _validate_generation(workflow_generation: str, *, optional: bool = False) -> None:
        allowed = {"legacy", "merged", ""} if optional else {"legacy", "merged"}
        if not isinstance(workflow_generation, str) or workflow_generation not in allowed:
            raise ValueError("未知流程世代")

    def create(
        self, trace_id: str, request: dict[str, Any], graph_version: str,
        *, workflow_generation: str = "legacy",
    ) -> None:
        self._validate_generation(workflow_generation)
        conversation = request.get("conversation") or {}
        sender = request.get("sender") or {}
        current_message = request.get("current_message") or {}
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """
                INSERT INTO ai_traces (
                    trace_id, session_id, user_id, query, status, graph_version, workflow_generation, request_json
                ) VALUES (%s, %s, %s, %s, 'running', %s, %s, %s::jsonb)
                """,
                (
                    trace_id,
                    conversation.get("conversation_id"),
                    sender.get("sender_id"),
                    current_message.get("content"),
                    graph_version,
                    workflow_generation,
                    self._json(request),
                ),
            )
            conn.commit()
        if self.observability:
            self.observability.create_trace(trace_id, request, graph_version)

    def record_node(
        self,
        trace_id: str,
        sequence: int,
        node_name: str,
        input_data: dict[str, Any],
        output_data: dict[str, Any] | None,
        started: float,
        error: dict[str, Any] | None = None,
        *,
        model_requests: list[dict[str, Any]] | None = None,
    ) -> None:
        elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
        status = "failed" if error else "completed"
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """
                INSERT INTO ai_trace_nodes (
                    trace_id, sequence, node_name, status, input_json, output_json,
                    error_json, model_requests_json, finished_at, elapsed_ms
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, NOW(), %s)
                """,
                (
                    trace_id,
                    sequence,
                    node_name,
                    status,
                    self._json(input_data),
                    self._json(output_data) if output_data is not None else None,
                    self._json(error) if error else None,
                    self._json(model_requests) if model_requests is not None else None,
                    elapsed_ms,
                ),
            )
            conn.commit()
        if self.observability:
            self.observability.record_node(
                trace_id, sequence, node_name, elapsed_ms, output_data, error
            )

    def finish(self, trace_id: str, state: dict[str, Any], elapsed_ms: int) -> None:
        response = self.response_from_state(state)
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """
                UPDATE ai_traces SET
                    status = %s, final_action = %s, final_answer = %s, skill_id = %s,
                    skill_version = %s, model_version = %s, retrieval_version = %s,
                    response_json = %s::jsonb, error_json = %s::jsonb,
                    finished_at = NOW(), elapsed_ms = %s
                WHERE trace_id = %s
                """,
                (
                    "failed" if state.get("error") else "completed",
                    state.get("final_action"),
                    state.get("final_answer"),
                    state.get("skill_id"),
                    state.get("skill_version"),
                    state.get("model_version"),
                    state.get("retrieval_version"),
                    self._json(response),
                    self._json(state.get("error")) if state.get("error") else None,
                    elapsed_ms,
                    trace_id,
                ),
            )
            if state.get("final_action") == "transfer":
                self._record_handoff(conn, trace_id, state, response)
            conn.commit()
        if self.observability:
            self.observability.finish_trace(trace_id, state, response, elapsed_ms)

    def bind_observation_node(self, trace_id: str, node_name: str):
        if not self.observability:
            from contextlib import nullcontext

            return nullcontext()
        return self.observability.bind_node(trace_id, node_name)

    @staticmethod
    def _handoff_reason(state: dict[str, Any]) -> tuple[str, str, str]:
        labels = {
            "knowledge_gap": "知识缺失",
            "intent_unclear": "意图识别不清",
            "high_risk": "高风险事项",
            "explicit_request": "用户明确要求人工",
            "knowledge_service_unavailable": "知识服务异常",
            "answer_validation_failed": "回答校验未通过",
            "other": "其他原因",
        }
        question = str(state.get("query") or ((state.get("request") or {}).get("current_message") or {}).get("content") or "")
        diagnostics = state.get("retrieval_diagnostics") or []
        answer_evaluation = state.get("answer_evaluation") or {}
        if state.get("knowledge_gap"):
            category = "knowledge_gap"
            detail = str(state.get("knowledge_gap_reason") or "未找到足以回答的可复用知识")
        elif ((state.get("error") or {}).get("node") == "mcp_ask"
              or (state.get("mcp_ask_result") or {}).get("status") == "failed"):
            category, detail = "knowledge_service_unavailable", str(state.get("reason") or "MCP 问答服务未能提供可用答案")
        elif any(isinstance(item, dict) and item.get("degraded") for item in diagnostics):
            category, detail = "knowledge_service_unavailable", "知识检索服务不可用或已降级"
        elif str(state.get("risk_level") or "").lower() == "high":
            category, detail = "high_risk", str(state.get("reason") or "高风险事项需人工处理")
        elif any(keyword in question for keyword in ("转人工", "人工客服", "找客服", "真人客服")):
            category, detail = "explicit_request", "用户在当前消息中明确要求人工客服"
        elif state.get("missing_slots") or not (state.get("intents") or []) or float(state.get("confidence") or 0) < 0.5:
            category, detail = "intent_unclear", str(state.get("reason") or "当前问题意图或必要上下文不明确")
        elif (state.get("answer_source") == "mcp_ask" and answer_evaluation
              or str(answer_evaluation.get("decision") or "").lower() == "transfer"):
            category, detail = "answer_validation_failed", str(answer_evaluation.get("reason") or "候选回答未通过发送前校验")
        else:
            category, detail = "other", str(state.get("reason") or "AI 判断需要人工继续处理")
        return category, labels[category], detail[:2000]

    def _record_handoff(self, conn, trace_id: str, state: dict[str, Any], response: dict[str, Any]) -> None:
        request = state.get("request") or {}
        conversation = request.get("conversation") or {}
        current = request.get("current_message") or {}
        intents = state.get("intents") or []
        category, label, detail = self._handoff_reason(state)
        conversation_id = str(conversation.get("conversation_id") or "")
        simulation = bool(conversation.get("simulation_mode")) or str(conversation.get("conversation_type") or "") == "simulation" or conversation_id.startswith(("SIM:", "console-"))
        conn.execute(
            """INSERT INTO ai_handoff_events (
                   trace_id,account_id,binding_id,conversation_id,conversation_type,event_id,
                   message_text,resolved_query,reason_category,reason_label,reason_detail,
                   risk_level,primary_intent,confidence,knowledge_gap,created_at
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
               ON CONFLICT (trace_id) DO UPDATE SET
                   reason_category=excluded.reason_category,reason_label=excluded.reason_label,
                   reason_detail=excluded.reason_detail,risk_level=excluded.risk_level,
                   primary_intent=excluded.primary_intent,confidence=excluded.confidence,
                   knowledge_gap=excluded.knowledge_gap""",
            (trace_id, str(conversation.get("account_id") or ""), str(conversation.get("binding_id") or ""),
             conversation_id, "simulation" if simulation else "real", str(current.get("event_id") or trace_id),
             str(current.get("content") or state.get("query") or "")[:12000],
             str(state.get("resolved_query") or state.get("query") or current.get("content") or "")[:12000],
             category, label, detail, str(state.get("risk_level") or "low"),
             str(intents[0] if intents else "")[:200], float(state.get("confidence") or 0),
             bool(state.get("knowledge_gap"))),
        )

    def list_handoffs(
        self, account_id: str, binding_id: str, window: str = "24h",
        reason: str = "", limit: int = 100,
    ) -> dict[str, Any]:
        windows = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30, "all": None}
        categories = {"knowledge_gap", "intent_unclear", "high_risk", "explicit_request",
                      "knowledge_service_unavailable", "answer_validation_failed", "other"}
        if window not in windows:
            raise ValueError("unsupported handoff window")
        if reason and reason not in categories:
            raise ValueError("unsupported handoff reason")
        limit = max(1, min(int(limit), 200))
        clauses = ["account_id=%s", "binding_id=%s"]
        params: list[Any] = [str(account_id), str(binding_id)]
        if windows[window] is not None:
            clauses.append("created_at >= NOW()-(%s * INTERVAL '1 hour')")
            params.append(windows[window])
        window_where = " AND ".join(clauses)
        item_clauses = list(clauses)
        item_params = list(params)
        if reason:
            item_clauses.append("reason_category=%s")
            item_params.append(reason)
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            rows = conn.execute(
                f"""SELECT *, EXISTS (
                    SELECT 1 FROM knowledge_gaps g WHERE g.trace_id=ai_handoff_events.trace_id
                        AND g.account_id=ai_handoff_events.account_id
                        AND g.binding_id=ai_handoff_events.binding_id
                ) AS knowledge_gap_captured
                FROM ai_handoff_events WHERE {' AND '.join(item_clauses)} ORDER BY created_at DESC LIMIT %s""",
                (*item_params, limit),
            ).fetchall()
            counts = conn.execute(
                f"SELECT reason_category,reason_label,COUNT(*)::int AS count FROM ai_handoff_events WHERE {window_where} GROUP BY reason_category,reason_label ORDER BY count DESC,reason_category",
                params,
            ).fetchall()
        by_reason = [{"category": row["reason_category"], "label": row["reason_label"], "count": row["count"]} for row in counts]
        total = sum(item["count"] for item in by_reason)
        selected_total = sum(item["count"] for item in by_reason if not reason or item["category"] == reason)
        return {"window": window, "reason": reason, "items": [dict(row) for row in rows],
                "summary": {"total": total, "selected_total": selected_total, "by_reason": by_reason}}

    def list_accounts(self, q: str = "", limit: int = 200, *, workflow_generation: str = "") -> dict[str, Any]:
        """Suggest source accounts from archived requests, not customer identities."""
        self._validate_generation(workflow_generation, optional=True)
        if not isinstance(q, str) or len(q) > 256:
            raise ValueError("账号查询长度无效")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("账号选项数量必须为 1 到 200 的整数")
        clauses = ["request_json#>>'{conversation,account_id}' IS NOT NULL",
                   "BTRIM(request_json#>>'{conversation,account_id}') <> ''"]
        params: list[Any] = []
        if workflow_generation:
            clauses.append("workflow_generation=%s")
            params.append(workflow_generation)
        if q.strip():
            pattern = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("request_json#>>'{conversation,account_id}' ILIKE %s")
            params.append(f"%{pattern}%")
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            rows = conn.execute(
                f"""SELECT request_json#>>'{{conversation,account_id}}' AS account_id,
                    COUNT(*) AS trace_count, MAX(started_at) AS last_seen_at
                    FROM ai_traces WHERE {' AND '.join(clauses)}
                    GROUP BY request_json#>>'{{conversation,account_id}}'
                    ORDER BY MAX(started_at) DESC, account_id LIMIT %s""",
                (*params, limit),
            ).fetchall()
        return {"items": [dict(row) for row in rows]}

    def list_traces(
        self, *, started_after: datetime | None = None, started_before: datetime | None = None,
        account_id: str = "", status: str = "", final_action: str = "", q: str = "",
        page: int = 1, page_size: int = 25, workflow_generation: str = "",
    ) -> dict[str, Any]:
        self._validate_generation(workflow_generation, optional=True)
        for value in (started_after, started_before):
            if value is not None and (not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None):
                raise ValueError("时间筛选必须包含时区")
        if started_after is not None and started_before is not None and started_after >= started_before:
            raise ValueError("结束时间必须晚于开始时间")
        if status not in {"", "running", "completed", "failed"}:
            raise ValueError("未知执行状态")
        if final_action not in {"", "reply", "clarify", "transfer", "reject", "no_reply"}:
            raise ValueError("未知最终动作")
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 1000000:
            raise ValueError("页码必须为 1 到 1000000 的整数")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
            raise ValueError("每页条数必须为 1 到 100 的整数")
        if not isinstance(account_id, str) or len(account_id) > 256 or not isinstance(q, str) or len(q) > 500:
            raise ValueError("账号或关键词长度无效")
        clauses, params = [], []
        if workflow_generation:
            clauses.append("workflow_generation=%s")
            params.append(workflow_generation)
        if started_after is not None:
            clauses.append("started_at >= %s")
            params.append(started_after)
        if started_before is not None:
            clauses.append("started_at < %s")
            params.append(started_before)
        if account_id.strip():
            clauses.append("request_json#>>'{conversation,account_id}'=%s")
            params.append(account_id.strip())
        if status:
            clauses.append("status=%s")
            params.append(status)
        if final_action:
            clauses.append("final_action=%s")
            params.append(final_action)
        if q.strip():
            pattern = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("(query ILIKE %s OR session_id ILIKE %s OR trace_id ILIKE %s)")
            params.extend([f"%{pattern}%"] * 3)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            total = conn.execute(f"SELECT COUNT(*) AS total FROM ai_traces{where}", params).fetchone()["total"]
            rows = conn.execute(
                f"""SELECT trace_id,started_at,finished_at,
                    request_json#>>'{{conversation,account_id}}' AS account_id,
                    request_json#>>'{{conversation,binding_id}}' AS binding_id,
                    session_id,user_id,LEFT(query,500) AS query,status,final_action,elapsed_ms,
                    graph_version,workflow_generation
                    FROM ai_traces{where}
                    ORDER BY started_at DESC,trace_id DESC LIMIT %s OFFSET %s""",
                (*params, page_size, (page - 1) * page_size),
            ).fetchall()
            feedback = self.reply_feedback.summaries(conn, [row["trace_id"] for row in rows])
        return {"items": [{**row, "reply_feedback": feedback.get(row["trace_id"])} for row in rows],
                "total": total, "page": page, "page_size": page_size}

    def get(self, trace_id: str) -> dict[str, Any] | None:
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            trace = conn.execute("SELECT * FROM ai_traces WHERE trace_id = %s", (trace_id,)).fetchone()
            if not trace:
                return None
            nodes = conn.execute(
                "SELECT * FROM ai_trace_nodes WHERE trace_id = %s ORDER BY sequence, id",
                (trace_id,),
            ).fetchall()
            feedback = self.reply_feedback.summaries(conn, [trace_id], include_events=True).get(trace_id)
        if feedback is not None:
            feedback["original_draft"] = original_draft(trace, nodes)
        return {"trace": trace, "nodes": nodes, "reply_feedback": feedback}

    @staticmethod
    def response_from_state(state: dict[str, Any]) -> dict[str, Any]:
        documents = state.get("retrieved_documents") or []
        intents = state.get("intents") or []
        request = state.get("request") or {}
        current_message = request.get("current_message") or {}
        retrieval_evaluation = state.get("retrieval_evaluation") or {}
        answer_evaluation = state.get("answer_evaluation") or {}
        evidence = [
            {key: item.get(key) for key in ("document_id", "chunk_id", "score", "source", "version", "backend", "business_id", "knowledge_id")}
            for item in documents
        ]
        return {
            "trace_id": state.get("trace_id"),
            "event_id": current_message.get("event_id") or state.get("trace_id") or "",
            "reply": state.get("final_answer") or "",
            "final_action": state.get("final_action") or "transfer",
            "control_state": state.get("control_state") or "human_operator_required",
            "answer_level": state.get("answer_level") or "human",
            "auto_send": bool(state.get("auto_send")),
            "needs_handoff": bool(state.get("needs_handoff")),
            "needs_human_operator": bool(state.get("needs_human_operator") or state.get("needs_handoff")),
            "knowledge_gap": bool(state.get("knowledge_gap")),
            "knowledge_gap_reason": state.get("knowledge_gap_reason") or "",
            "confidence": float(state.get("confidence") or 0),
            "risk_level": state.get("risk_level") or "low",
            "reason": state.get("reason") or "",
            "skill_id": state.get("skill_id") or "",
            "skill_version": state.get("skill_version") or "",
            "evidence": evidence,
            "decision_summary": {
                **({"workflow": {
                    "route": state.get("workflow"),
                    "decision_source": state.get("decision_source") or "",
                    "reason": (state.get("decision_result") or {}).get("reason_code")
                    or (state.get("boundary_result") or {}).get("reason_code") or "",
                }} if "workflow" in state else {}),
                "context": {
                    "message_count": len(state.get("history") or []),
                    "resolved_query": state.get("resolved_query") or state.get("query") or "",
                    "rewritten_queries": state.get("rewritten_queries") or [],
                },
                "intent": {
                    "primary": intents[0] if intents else "",
                    "secondary": intents[1:] if len(intents) > 1 else [],
                    "entities": state.get("entities") or {},
                    "missing_slots": state.get("missing_slots") or [],
                    "confidence": (state.get("intent_confidence") if "intent_confidence" in state
                                   else float(state.get("confidence") or 0)),
                    **({"assessment": state["intent_assessment"]} if "intent_assessment" in state else {}),
                },
                "knowledge": {
                    "backends": state.get("retrieval_diagnostics") or [],
                    "coverage": (None if state.get("answer_source") == "mcp_ask" else
                                 retrieval_evaluation.get("coverage") or ("full" if documents else "none")),
                    "sufficient": None if state.get("answer_source") == "mcp_ask" else bool(retrieval_evaluation.get("sufficient")),
                    "conflict": bool(retrieval_evaluation.get("conflict")),
                    "retrieved_count": len(documents),
                    "reason": retrieval_evaluation.get("reason") or "",
                    **({"source": "mcp_ask", "status": (state.get("mcp_ask_result") or {}).get("status"),
                        "evidence_status": (state.get("mcp_ask_result") or {}).get("evidence_status"),
                        "ask": {key: value for key, value in (state.get("mcp_ask_result") or {}).items() if key != "answer"}}
                       if state.get("answer_source") == "mcp_ask" else {}),
                    **({"query_history": state["retrieval_query_history"], "rounds": state.get("retrieval_rounds") or []}
                       if "retrieval_query_history" in state else {}),
                },
                "answer": {
                    "level": state.get("answer_level") or "human",
                    "verifier_decision": answer_evaluation.get("decision") or state.get("final_action") or "transfer",
                    **({"verification_status": answer_evaluation["status"],
                        "review_required": bool(state.get("answer_review_required"))}
                       if "status" in answer_evaluation else {}),
                    "risk_level": state.get("risk_level") or "low",
                    "reason": (state.get("reason") if state.get("answer_source") == "mcp_ask"
                               and state.get("final_action") == "transfer" else answer_evaluation.get("reason"))
                              or state.get("reason") or "",
                    **({"confidence": state["generation_confidence"]} if "generation_confidence" in state else {}),
                },
                **({"answer_requirements": {
                    "primary_intent": intents[0] if intents else "", "skill_id": state.get("skill_id") or "",
                    "secondary": [{"intent": item.get("intent"), "skill_id": item.get("skill_id")}
                                  for item in state.get("supplementary_skills") or []],
                }} if "intent_assessment" in state else {}),
            },
            "versions": {
                "graph": state.get("graph_version"),
                "skill": state.get("skill_version"),
                "prompts": state.get("prompt_versions") or {},
                "model": state.get("model_version"),
                **({"verification_model": state["verification_model_version"]} if "verification_model_version" in state else {}),
                "retrieval": state.get("retrieval_version"),
            },
        }

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, default=str)
