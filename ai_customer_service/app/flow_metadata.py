"""Read-only metadata for the active MCP ask graph; historical views stay frozen."""

from .config import Settings
from .flow_contracts import model_contracts
from .flow_intents import intent_catalog
from .flow_rules import PREDICATES, RULES
from .flow_spec import EDGES, GRAPH_VERSION, NODE_IDS
from .flow_stage_views import stage_views
from .skills import SkillRegistry


def node(identity, label, kind, description, inputs, outputs, calls, conditions, source):
    if identity in {"understand_and_decide", "answer_verifier"}:
        inputs = ["节点执行接收完整state；实际模型白名单见“模型判断”页签。", *inputs]
        outputs = [*outputs, "reference_projection（仅Trace）", "实际本地模型HTTP：model_execution=[{model,role,attempt,http_duration_ms}]；固定／mock不补造"]
        conditions = [*conditions, "模型与澄清守卫共用规范history；显式空列表不回退原历史。参考对象按白名单投影，False／0有效，current_question保持本轮目标。"]
    return {"id": identity, "label": label, "kind": kind, "description": description,
            "inputs": inputs, "outputs": outputs, "calls": calls, "conditions": conditions, "source": source}


NODES = (
    node("load_context", "加载上下文", "rule", "读取规范request和同一份history，保存上下文清理统计与版本。",
         ["规范request / context_cleanup", "提示词与回答要求配置版本"],
         ["request / query / history / 会话标识", "context_cleanup / 版本"], [],
         ["显式当前ID优先；同ID冲突排除历史，部分聚合ID重叠保留；无ID／不同ID的重复文字保留。", "有效direction优先；无有效direction时排除显式非对话role，只过滤精确assistant状态占位。", "用户原图只保存安全本机引用；调用ask时按已发现的images[].data契约加载校验后的原图数据，Trace不保存字节，不能忽略图片后仅发送文字。"],
         "app/graph.py:load_context / app/message_context.py:normalize_context"),
    node("input_guard", "输入处理", "rule", "识别空消息与精确人工入口行，保留同次业务内容。",
         ["query / 当前图片引用"], ["可继续处理的问题", "或 no_reply / entry_received / no_action"], [],
         ["空消息无需回复；只有图片不能视为空消息。", "单独的人工入口词静默接收，不代表已经执行人工接管。", "入口与业务分行时删除入口行并继续。"], "app/graph.py:input_guard"),
    node("understand_and_decide", "理解与处理判断", "mixed", "一次理解问题、意图和能力边界；保留固定回复及有效澄清、拒绝、人工出口，其余进入ask。",
         ["query / history / active_issue", "entities / missing_slots / 当前图片"],
         ["resolved_query / intents / entities / missing_slots", "intent_assessment / intent_confidence / decision_result / boundary_result", "clarification_result / risk_level / answer_level", "workflow=stop|ask / 主skill及supplementary_skills"],
         ["非快捷路径调用decision模型"],
         ["独立明确快捷条件保持原样；有上下文先由合并模型理解。", "有效request澄清、固定入口回复、transfer／reject优先终止；其他允许继续的问题统一workflow=ask，包括纯寒暄。", "意图各自独立评分；代码做结构、去重与阈值筛选。低分不单独触发人工，回答要求不创造任务。", "本地模型只做理解与判断，不生成客服业务答案。"], "app/graph.py:understand_and_decide"),
    node("mcp_ask", "MCP 问答", "mcp", "固定客服表达要求与本轮问题组合后调用指定ask，保存实际请求、远端原答案、纯文本草稿和真实证据。",
         ["resolved_query或query（本轮完整问题；原state字段不变）", "当前图片引用 / 会话标识"],
         ["answer_source=mcp_ask / draft_answer（校验前的纯文本）", "mcp_ask_request={question:实际组合请求,image_count,images:安全引用}", "mcp_ask_result={tool:ask,status,duration_ms,protocol_version,server_session_id?,agent_id?,answer,reply_style_version,evidence_status,citations,citation_count}", "retrieved_documents：ask实际返回的正文证据；失败保留error_type／error"],
         ["MCP tools/call：ask(question、images:[{data}]、session_id、knowledge_base_ids均可选；字段不变，客服表达要求放在question内，图片单独发送)"],
         ["question由共享customer_reply_style固定可信要求、[本轮问题数据 JSON]和JSON问题数据组合；current_question为完整问题，仅与query不同时附original_message当前原话，不拼历史；query／resolved_query不被改写。", "图片按images[].data发送Base64 data URI；Trace仅保留安全引用，不保存字节。旧纯文本schema不支持图片时明确失败并转人工，不能丢图后作答。", "服务端最多5张PNG／JPEG／GIF／WebP、单张10 MiB；Runtime保持最多5张、单张8 MiB、总计20 MiB，不猜图片上传URL。", "ask可能保存服务端会话，不能声称只读；授权仅覆盖指定ask，不开放远端知识增删改。", "调用一次且不重试；无本地规划、检索评估、生成、补查或再次ask。超时RAG_MCP_ASK_TIMEOUT_SECONDS默认180秒、最大600秒。", "ask须保留实际kb引用标签及references协议，客服纯文本要求只约束面向客户的正文；先保存mcp_ask_result.answer原文与实际证据，再仅对draft_answer在校验前由plain_reply确定性移除kb标签并将Markdown整理为纯文本，保留表格字段和值、链接、价格与适用条件，不调用本地生成。引用ID或标题不等于正文，references为空时不能伪造retrieved_documents。", "证据状态保持远端实际结果；不猜远端模型名称，不生成本地答案自评分。失败直接人工，成功草稿交独立校验。"], "app/graph.py:mcp_ask / app/reply_format.py:plain_reply"),
    node("answer_verifier", "校验回答", "mixed", "启用时由专用Qwen校验事实、范围和客服表达；关闭时程序跳过模型校验，候选回复待人工客服审核。所有结果沿固定边归一输出。",
         ["answer_verification_enabled", "current_question / draft_answer（纯文本） / retrieved_documents", "entities / history / active_issue / skill / supplementary_skills", "mcp_ask_result.evidence_status"],
         ["answer_evaluation / clarification_result / 最终动作", "answer_review_required：跳过校验时为true", "保留ask原答案、纯文本草稿与真实证据状态"], ["仅answer_verification_enabled=true时调用专用verification模型；名称和HTTP记录以Trace为准"],
         ["关闭校验时记录status=skipped、decision=skipped和人工审核原因，不记录passed，不调用校验模型或启用分支的证据守卫；非空候选草稿即使无来源正文也返回，answer_review_required=true且auto_send=false。服务故障、空答案和已有终止动作仍终止。", "以下校验标准及事实证据守卫仅在answer_verification_enabled=true时应用。沿用专用Qwen连接与事实发布标准；answer_verifier=2.7.2与ask共用customer_reply_style=1.0.1：自然、礼貌、简洁，称呼用您；不写报告标题或Markdown，【】与「」是普通标点；只问资格时不扩展整套材料清单或替代方案，不弱化事实、价格与条件。", "publish仅代表采纳回复，最终采用校验过的同一份draft_answer，不在校验后重新格式化。", "业务回答没有正文证据时，即使模型建议publish也不能事实放行；纯寒暄沿用原标准，可无文档通过。", "有效澄清共用消息依据／业务证据及防重问守卫。拒绝、retry、无效澄清或校验故障一次转人工，不回到生成或ask。", "唯一后继是finalize，不增加模型调用或节点，不使用生成重试预算。"], "app/graph.py:answer_verifier"),
    node("finalize", "归一输出", "rule", "整理最终动作、回复和人工标志，计算自动发送资格。",
         ["final_action / final_answer / risk_level / 人工标志", "answer_source / mcp_ask_result / 真实证据"],
         ["reply / clarify / transfer / reject / no_reply", "control_state / answer_level / auto_send", "响应knowledge：source=mcp_ask / status / evidence_status / ask元数据"], [],
         ["转人工或静默入口清空面向用户的最终回复；Trace保留MCP原始答案和候选草稿。", "auto_send需可发送动作、低风险、无人工要求、force_manual_review=false且answer_verification_enabled=true；关闭回答模型校验始终禁止自动发送，候选回复须人工客服审核。资格不代表已经发消息。", "知识缺口、服务故障和能力限制分别记录；不把所有人工出口当知识缺口。"], "app/graph.py:finalize / app/main.py:chat"),
)

SKILL_LABELS = {"general_no_rag": "日常交流", "operation_guide": "功能与操作指引", "platform_membership": "平台规则与会员", "transaction_risk": "交易规则与风险边界", "human_handoff": "人工核实与处理"}
CONDITION_NOTES = {
    "always": "固定连接，处理后继续；实际错误保留在Trace。",
    "guard_continue": "没有final_action或error，继续理解与处理判断。",
    "guard_stop": "已有final_action或error，进入最终归一。",
    "decision_ask": "没有终止动作或错误；全部可继续的问题（含寒暄）进入mcp_ask。",
    "decision_stop": "已有final_action、error或workflow=stop，优先归一输出。",
    "ask_continue": "ask成功且没有终止动作或错误，交给专用回答校验。",
    "ask_stop": "ask失败、图片无效或旧工具不支持图片等终止结果，进入归一并转人工。",
    "verification_stop": "校验只有finalize后继；拒绝或要求修正直接人工，不重问ask或本地重写。",
}


def flow_metadata(settings: Settings):
    intents, groups = intent_catalog(settings)
    skills = []
    for identity, skill in SkillRegistry(settings.skills_dir).skills.items():
        skills.append({"id": identity, "label": SKILL_LABELS.get(identity, identity), "version": skill.get("version"),
            "status": skill.get("status"), "description": skill.get("description"),
            "include": skill.get("intent", {}).get("include", []), "exclude": skill.get("intent", {}).get("exclude", []),
            "retrieval_enabled": bool(skill.get("retrieval", {}).get("enabled")),
            "required_fields": skill.get("answer", {}).get("required_fields", []), "forbidden": skill.get("answer", {}).get("forbidden", [])})
    prompt_count = sum(any(source["kind"] == "model" for source in item["sources"]) for item in intents)
    fixed_count = sum(any(source["kind"] == "fixed" for source in item["sources"]) for item in intents)
    named_count = sum(item["origin"] != "open" for item in intents)
    return {
        "schema_version": 3, "stage_order": list(NODE_IDS), "stage_views": stage_views(),
        "version": GRAPH_VERSION, "title": "AI Runtime 实际处理顺序",
        "description": "6个在线节点：上下文、输入、理解判断、MCP ask、独立校验与归一输出；页面只读。",
        "overview": {
            "input_stage_ids": ["load_context", "input_guard"],
            "recognition": {"stage": "understand_and_decide", "fixed_rule_ids": [f"D{i:02}" for i in range(1, 7)],
                "model_rule_id": "D07", "result_rule_id": "D08",
                "policy_rule_ids": [rule["id"] for rule in RULES if rule["stage"] == "understand_and_decide" and rule["phase"] == "policy"]},
            "stages": [
                {"id": "mcp_ask", "question": "远端怎样回答本轮问题？", "summary": "固定客服要求与本轮问题JSON组合为question，当前图片单独发送；Trace对照实际请求、原答案、纯文本草稿与正文证据。"},
                {"id": "answer_verifier", "question": "这份回答可以发布吗？", "summary": "answer_verification_enabled=true时由专用Qwen校验，业务无正文不放行；false时跳过模型校验，候选回复待人工客服审核。"},
                {"id": "finalize", "question": "最后返回什么结果？", "summary": "整理最终回复、人工状态和自动发送资格；转人工时仍保留ask草稿供Trace查看。"},
            ],
        },
        "parameters": {"rag_backend": settings.rag_backend, "answer_source": "mcp_ask",
            "answer_verification_enabled": settings.answer_verification_enabled,
            "rag_mcp_ask_timeout_seconds": settings.rag_mcp_ask_timeout_seconds,
            "force_manual_review": settings.force_manual_review},
        "nodes": [dict(item) for item in NODES],
        "edges": [{**item, "condition_note": CONDITION_NOTES[item["condition"]]} for item in EDGES],
        "skills": skills, "intents": intents, "intent_groups": groups,
        "rules": RULES, "predicates": PREDICATES, "contracts": model_contracts(),
        "coverage": {"prompt_intent_count": prompt_count, "model_recommended_count": prompt_count,
            "known_intent_count": named_count, "named_intent_count": named_count, "fixed_intent_count": fixed_count,
            "rule_count": len(RULES), "edge_count": len(EDGES), "intent_open": True},
        "notes": [
            "当前图只含6个在线节点，ask是生成答案的唯一在线入口；旧方法和冻结展示仅供离线／历史使用，历史Trace不改写。",
            "固定回复、守卫允许的澄清、拒绝和人工出口保持；所有模型生成答案（包括寒暄）经ask；专用校验仅在answer_verification_enabled=true时调用，关闭时返回候选草稿供人工客服审核，auto_send=false。",
            "意图保持自由非空name及独立分数，兼容来源明确标记；主次意图与本地回答要求不改变ask统一工作流。",
            "ask schema的question／images／session_id／knowledge_base_ids字段不变且均可选；question组合固定可信客服要求与本轮问题JSON，原query／resolved_query不变；当前图片单独按images=[{data:Base64 data URI}]发送，Trace不留字节，旧纯文本工具带图明确失败。",
            "服务端最多5张PNG／JPEG／GIF／WebP、单张10 MiB；Runtime继续使用最多5张、单张8 MiB、总计20 MiB，不猜上传URL。",
            "ask会保存远端对话，指定工具已有授权；不要求其readonly注解，不允许远端知识写工具。",
            "只有ask实际返回的正文进入retrieved_documents；引用标题、kb标签和ID不能补造成文档。仅启用校验时业务无正文由校验后守卫转人工，纯寒暄保留原零文档标准；关闭校验时保留实际证据状态，非空草稿待人工客服审核。",
            "本地HTTP模型只展示实际decision／verification调用；远端agent_id不是模型名，不生成本地答案分数。",
            "Trace分开展示MCP请求与结果、本地模型提交及最终回复；隐藏Base64和地址签名，保留真实证据状态和失败。",
            "输入规范、参考投影和澄清守卫沿用；模型只收白名单，不收完整state或Trace计数。",
            "校验失败、retry或不支持输入一次人工；在线无补查、生成重试或再次ask。",
            "auto_send只表示资格；publish只表示采用答案，不是写知识库或发送消息。",
            "本页不调用模型、MCP、聊天或知识发布；不返回连接地址或凭据。",
        ],
    }
