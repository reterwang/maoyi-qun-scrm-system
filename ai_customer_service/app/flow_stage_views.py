"""Presentation order for the current six-node ask graph."""

from .flow_rules import RULES
from .flow_spec import NODE_IDS


def group(identity, title, kind, note, *rule_ids):
    return {"id": identity, "title": title, "kind": kind, "note": note, "rule_ids": list(rule_ids)}


HISTORY_INPUT = "history：message_context规范后的同一份user／assistant历史；显式空列表不回退原历史，与澄清守卫及上下文门槛共用"
ACTIVE_ISSUE_INPUT = "active_issue投影：summary / resolved_query / entities / asked_clarification_fields及明确澄清记录、known_facts；不带内部状态或旧目标"
SKILL_INPUT = "主skill与非空supplementary_skills：description / intent.include、exclude / answer.required_fields、forbidden / boundary.transfer_when；模板不创造任务，ID版本仅Trace"
DOCUMENTS_INPUT = "retrieved_documents投影：真实ask来源document_id / chunk_id / title / content完整正文，以及有效evidence资源定位；不把kb标签或引用ID当正文，不发送下载URL、分数或图片字节"


def model(call_when, inputs, prompt, contract_id, *result_rule_ids):
    role = "专用verification角色，沿用Qwen发布校验标准；名称和HTTP尝试以Trace实际记录为准。" if prompt == "answer_verifier" else "generation角色仅做理解与决策；具体模型与HTTP尝试以Trace为准。"
    return {"call_when": call_when,
            "inputs": ["执行节点读完整state；下列才是本地模型白名单，不直接发送完整request或state。",
                       "messages：静态system → 规范history → [参考数据] → 当前query；参考投影省略空值，False／0保留。",
                       *inputs, role, "context_cleanup／reference_projection仅Trace；实际本地HTTP与MCP ask记录分开。"],
            "prompt": "prompts/" + prompt + ".jinja2", "contract_id": contract_id,
            "result_rule_ids": list(result_rule_ids)}


STAGES = {
    "load_context": {
        "intro": "保存规范request、当前问题及同一份history，留存清理统计与版本。",
        "execution": [group("context-load", "规范上下文与初始化", "code-check", "入口规范与图片安全引用保持；显式空history不回退，不按图片猜诉求。", "IN01", "LC01")],
        "model": None,
    },
    "input_guard": {
        "intro": "保留空消息和人工入口处理，入口接收不等于人工接管。",
        "execution": [group("guard-checks", "检查消息与入口行", "code-check", "按原条件检查空白与精确入口；业务分行保留，图片不能视为空消息。", "IG01", "IG02", "IG03", "IG04"),
                      group("guard-routing", "继续或归一", "routing", "已有动作或错误先归一，否则进入理解与处理判断。", "RT01", "RT02")],
        "model": None,
    },
    "understand_and_decide": {
        "intro": "一次理解意图、实体和边界；固定回复、有效澄清、拒绝和人工可结束，其余全部进入ask。",
        "execution": [
            group("decision-shortcuts", "独立明确快捷检查", "code-check", "只有无当前事件上下文才检查固定快捷；有上下文先模型。", "D00", "D01", "D02", "D03", "D04", "D05", "D06"),
            group("decision-model", "一次模型理解与判断", "model-call", "只产生问题补全、评分主次意图、实体、缺槽及边界，不生成客服答案。", "D07"),
            group("decision-normalize", "保存评分、已知条件与固定整理", "normalization", "按独立阈值和同名去重保存intent_assessment，原低分不直接人工；已知实体和缺槽保留。", "D08", "D18"),
            group("decision-results", "处理有效终止决策", "result", "request只有守卫允许才追问；已问转人工，其他无效请求或业务条件保留缺槽交ask。", "D09", "D10", "D11", "D12", "D13"),
            group("decision-workflow", "统一ask与回答要求", "normalization", "终止优先；所有生成答案（含寒暄）统一workflow=ask。主次要求只约束对应诉求。", "D14", "D15", "D16", "D17"),
            group("decision-routing", "两个出口", "routing", "实际router只返回mcp_ask或finalize。", "RT03", "RT04"),
        ],
        "model": model("有当前事件上下文，或未满足原独立明确快捷条件。", ["query（最后一条当前user）", HISTORY_INPUT, "resolved_query仅与query不同时作为参考", ACTIVE_ISSUE_INPUT, "is_followup仅显式提供时"], "decision", "decision", *[f"D{i:02}" for i in range(8, 19)]),
    },
    "mcp_ask": {
        "intro": "共享客服表达要求与本轮问题数据组合为实际question，当前图片单独提交指定MCP ask；原始答案、校验前纯文本草稿及真实证据分别记录。",
        "execution": [
            group("ask-input", "组合实际请求并检查能力", "code-check", "question为固定可信客服要求、[本轮问题数据 JSON]及JSON数据；current_question为resolved_query或query，仅不同时附original_message当前原话，不拼历史，不改写query／resolved_query。工具仍仅question、images、session_id和knowledge_base_ids四个可选字段；图片按images=[{data:Base64 data URI}]单独发送。Trace只存安全引用；Runtime保持最多5张、单张8 MiB、总计20 MiB，比服务端单张10 MiB更严格。旧纯文本schema带图明确失败人工，不能丢图，不猜上传URL。", "ASK01", "ASK02"),
            group("ask-call", "调用远端ask一次", "tool-call", "工具可能保存远端对话，指定ask已授权；不调用知识写工具，也不要求只读注解。180秒默认超时、最大600秒；只调用一次且不重试。", "ASK03"),
            group("ask-result", "保存原答案、纯文本草稿与真实证据", "result", "ask须保留实际kb引用标签及references协议，纯文本要求只约束客户正文；先保存原answer与实际证据，再仅对draft由plain_reply在校验前确定性整理为纯文本，保留表格字段和值、链接、价格与条件，不调用本地模型。空references或仅引用ID明确缺证据；失败保留请求、耗时与原因。", "ASK04", "ASK05"),
            group("ask-routing", "校验或归一", "routing", "成功草稿进入专用校验，失败或不支持输入直接归一人工。", "RT05", "RT06"),
        ],
        "model": None,
    },
    "answer_verifier": {
        "intro": "启用时由专用Qwen校验事实、范围和客服表达；关闭时程序跳过模型校验，候选草稿待人工客服审核。唯一后继为finalize。",
        "execution": [
            group("verification-skip", "检查回答模型校验开关", "code-check", "answer_verification_enabled=false时记录skipped，不调用校验模型；非空候选草稿即使无来源正文也返回，强制人工审核且auto_send=false。", "AV_SKIP"),
            group("verification-call", "专用模型校验纯文本草稿", "model-call", "answer_verifier=2.7.2与ask共用customer_reply_style=1.0.1：自然礼貌简洁、称您，不用报告标题或Markdown；【】与「」是普通标点，只问资格时不扩展整套材料清单或替代方案，不弱化事实和条件。实际模型消息与MCP工具调用分开展示；不把远端agent_id标成模型名。", "AV00"),
            group("verification-results", "应用证据与澄清守卫", "result", "有据采纳／有限回答时使用校验过的同一份draft_answer，不在校验后改写；有效澄清沿用守卫。仅启用校验时应用：业务无正文、拒绝、retry或校验故障均一次人工。纯寒暄保留原无文档标准。", "AV01", "AV02", "AV03", "AV04", "AV05"),
            group("verification-finalize", "固定进入归一", "routing", "不回到本地生成或再次ask，不增加模型调用或节点，不使用生成重试预算。", "AV06"),
        ],
        "model": model("answer_verification_enabled=true，ask成功并有可校验草稿，且没有终止动作或错误。", ["query（最后一条当前user）", HISTORY_INPUT, "current_question（本轮完整校验目标）", "entities / answer_level / draft_answer（校验前已整理为纯文本）", ACTIVE_ISSUE_INPUT, SKILL_INPUT, "intent_scope={primary,secondary,threshold}", DOCUMENTS_INPUT], "answer_verifier", "verification", "AV01", "AV02", "AV03", "AV04", "AV05"),
    },
    "finalize": {
        "intro": "整理最终动作、人工标志、回复和自动发送资格，保留ask元数据供响应与Trace使用。",
        "execution": [group("finalize-state", "归一动作与等级", "normalization", "缺动作默认人工，统一人工标志和回答等级。", "F01", "F02", "F03"),
                      group("finalize-send", "计算发送资格", "normalization", "关闭回答模型校验、强制审核、风险或人工要求关闭auto_send；资格不表示已发消息。", "F04"),
                      group("finalize-output", "返回结果并保留草稿", "result", "人工接管清空最终回复，Trace仍能查看MCP原始答案和draft；响应不伪造正文、模型或分数。", "F05", "F06")],
        "model": None,
    },
}


def stage_views():
    views = []
    for identity in NODE_IDS:
        spec = STAGES[identity]
        execution = [{**item, "rule_ids": list(item["rule_ids"])} for item in spec["execution"]]
        model_view = None
        if spec["model"]:
            model_view = {**spec["model"], "inputs": list(spec["model"]["inputs"]),
                          "result_rule_ids": list(spec["model"]["result_rule_ids"]),
                          "policy_rule_ids": [rule["id"] for rule in RULES if rule["stage"] == identity and rule["phase"] == "policy"]}
        linked = {rule_id for item in execution for rule_id in item["rule_ids"]}
        if model_view:
            linked.update(model_view["result_rule_ids"])
            linked.update(model_view["policy_rule_ids"])
        residual = [rule["id"] for rule in RULES if rule["stage"] == identity and rule["id"] not in linked]
        fields = [*residual, "H02", "X01", "X02", "X03", "X04"]
        if model_view:
            fields.append("H01")
        views.append({"id": identity, "intro": spec["intro"], "execution": execution, "model": model_view,
                      "field_rule_ids": list(dict.fromkeys(fields))})
    return views
