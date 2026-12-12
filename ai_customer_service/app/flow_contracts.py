"""Expose existing structured model result contracts without invoking models."""

from .schemas import AnswerVerificationResult, ChatResponse, DecisionResult

CLARIFICATION_NOTES = [
    "本地decision与verification沿用prompts/clarification_policy.jinja2及现有schema；request凭针对性问题、reason和匹配用户原话的context，业务条件凭实际来源正文。",
    "request字段限request_goal／referent／operation_context／observed_behavior；已知False／0、asked／answered历史及安全硬限制仍阻止重问。",
    "clarification_result保存守卫结果；无效澄清与要求修正的校验结果直接人工，不进入本地生成或再次ask。",
]

MODELS = (
    ("decision", "understand_and_decide", "理解与处理判断结果", DecisionResult, [*CLARIFICATION_NOTES,
        "主次意图为{name,confidence}，0–1分数独立、不要求和为1；代码做结构、同名去重和阈值筛选，原始评分保留。",
        "workflow由代码计算stop／ask；允许继续的寒暄与业务问题都走ask，固定回复和有效澄清、拒绝、人工可提前结束。低分不单独触发人工。"]),
    ("verification", "answer_verifier", "专用回答校验结果", AnswerVerificationResult, [*CLARIFICATION_NOTES,
        "沿用专用Qwen事实发布标准；answer_verifier=2.7.2与ask共用customer_reply_style=1.0.1，检查自然礼貌简洁、称您、无报告标题或Markdown；【】与「」是普通标点，只问资格时不扩展整套材料清单或替代方案，不弱化事实、价格与条件。",
        "publish／limited_answer采纳校验过的同一份纯文本draft_answer，不在校验后改写；业务缺实际来源正文时不能事实放行，纯寒暄保留无文档标准。",
        "保留原模型decision枚举包括retry，但在线代码把拒绝／retry一次转人工；answer_verifier固定后继finalize，没有重试路由。"]),
    ("response", "finalize", "最终响应契约", ChatResponse, [
        "auto_send只表示发送资格；转人工清空最终回复，ask原始答案和候选仍保留在节点Trace。",
        "decision_summary.knowledge包含source=mcp_ask、status／evidence_status和ask实际元数据；响应不补造生成分数或来源正文。"]),
)

# This is the public tool boundary, rather than a local model output schema.
ASK_CONTRACTS = (
    ("ask_request", "MCP ask实际工具参数", {
        "type": "object", "required": [], "properties": {
            "question": {"type": "string"},
            "images": {"type": "array", "maxItems": 5, "items": {
                "type": "object", "additionalProperties": False, "required": ["data"], "properties": {
                    "data": {"type": "string", "description": "Base64 data URI (web format) or raw Base64 image bytes"}}}},
            "session_id": {"type": "string"},
            "knowledge_base_ids": {"type": "array", "items": {"type": "string"}},
        }}, [
        "远端schema的question／images／session_id／knowledge_base_ids均可选，字段不变；question为固定可信客服表达要求、[本轮问题数据 JSON]及JSON数据组合，current_question取resolved_query或query，仅不同时附original_message当前原话，不拼历史，不改写原state字段。",
        "图片仍单独按images=[{data:Base64 data URI}]发送校验后的原图，不猜上传URL。",
        "服务端最多5张PNG／JPEG／GIF／WebP，单张10 MiB；Runtime保持最多5张、单张8 MiB、总计20 MiB的更严格预算。",
        "mcp_ask_request只保存实际组合question／image_count／images安全引用供Trace核对，不保存实际data或Base64，不增加工具字段；旧纯文本schema不支持图片时明确失败并转人工，不丢图后调用。",
        "指定ask已获授权且可能保存对话，不要求readonly注解；只调用一次且不重试，远端知识增删改工具不允许调用。"]),
    ("ask_result", "MCP ask节点记录", {
        "type": "object", "required": ["tool", "status", "duration_ms", "evidence_status"], "properties": {
            "tool": {"type": "string", "enum": ["ask"]}, "status": {"type": "string"},
            "duration_ms": {"type": "number", "minimum": 0}, "protocol_version": {"type": "string"},
            "server_session_id": {"type": "string"}, "agent_id": {"type": "string"},
            "answer": {"type": "string"}, "reply_style_version": {"type": "string"}, "evidence_status": {"type": "string"},
            "citations": {"type": "array", "items": {"type": "object", "properties": {
                "title": {"type": "string"}, "chunk_id": {"type": "string"}, "knowledge_base_id": {"type": "string"}}}},
            "citation_count": {"type": "integer", "minimum": 0},
            "error_type": {"type": "string"}, "error": {"type": "string"},
        }}, [
        "ask须保留实际kb引用标签及references协议，客服纯文本要求只约束客户正文；先保存原answer与实际证据，再仅对draft_answer在校验前由plain_reply确定性整理为纯文本，保留表格字段和值、链接、价格及条件，不增加模型调用；retrieved_documents另存实际ask正文证据。",
        "reply_style_version记录共享客服要求版本，当前为1.0.1；Trace对非空字符串版本标注纯文本草稿，历史无标记时不补造处理状态。",
        "引用标题与ID不是正文；references为空时保留缺证据状态，不能虚构文档或分数。",
        "agent_id只表示远端Agent标识，不表示模型名称；失败保留请求、耗时、error_type及safe error。"]),
)


def _values(schema):
    if "enum" in schema:
        return schema["enum"]
    for option in schema.get("anyOf", []):
        if "enum" in option:
            return option["enum"]
    return None


def _type(schema):
    if "anyOf" in schema:
        return " | ".join(_type(option) for option in schema["anyOf"])
    kind = schema.get("type", "object")
    if kind == "array":
        return f"list[{_type(schema.get('items', {}))}]"
    return kind


def _field_view(field, required, definitions, references=()):
    # Keep the original type/constraints presentation contract; only nested
    # properties/items are expanded through local JSON Schema definitions.
    result = {"type": _type(field), "required": required, "default": field.get("default"),
              "values": _values(field),
              "constraints": {key: field[key] for key in ("minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum") if key in field}}
    resolved = field
    reference = field.get("$ref", "")
    if reference.startswith("#/$defs/"):
        if reference in references:
            return result
        references = (*references, reference)
        resolved = {**definitions.get(reference.removeprefix("#/$defs/"), {}), **field}
    if "properties" in resolved:
        result["properties"] = {
            name: _field_view(child, name in resolved.get("required", []), definitions, references)
            for name, child in resolved["properties"].items()
        }
    if "items" in resolved:
        result["items"] = _field_view(resolved["items"], False, definitions, references)
    return result


def model_contracts():
    result = []
    for identity, stage, label, model, notes in MODELS:
        schema = model.model_json_schema()
        fields = [{"name": name, **_field_view(field, name in schema.get("required", []), schema.get("$defs", {}))}
                  for name, field in schema["properties"].items()]
        result.append({"id": identity, "stage": stage, "label": label, "fields": fields, "notes": notes})
    for identity, label, schema, notes in ASK_CONTRACTS:
        fields = [{"name": name, **_field_view(field, name in schema.get("required", []), {})}
                  for name, field in schema["properties"].items()]
        result.append({"id": identity, "stage": "mcp_ask", "label": label, "fields": fields, "notes": notes})
    return result
