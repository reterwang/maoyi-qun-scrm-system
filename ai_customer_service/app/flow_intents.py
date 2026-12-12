"""Current intent vocabulary and provenance, for documentation rather than routing."""

import re

from .quality_observations import INTENT_LABELS


GROUPS = (
    ("greeting", "寒暄／确认", "纯日常交流与业务生成答案均使用ask；混合业务保留完整诉求。"),
    ("price", "实时价格查询", "商品实时询价与查价入口，不含会员、运费等收费规则。"),
    ("introduction", "平台介绍", "平台定位、服务内容和可办理业务。"),
    ("operation", "产品操作／平台卖货", "功能入口、发布和买卖操作流程。"),
    ("membership", "会员／权益／费用", "会员规则、权益费用与会员退款咨询。"),
    ("trade", "订单／交易规则", "取消订单、订单流程、状态与交易风险。"),
    ("dispute", "交易纠纷", "通用纠纷规则与需人工核实的判责赔付边界。"),
    ("complaint", "投诉登记", "登记入口与投诉进度、判责赔付分开判断。"),
    ("account", "账号问题", "方法入口、个人实时状态与人工权限操作分开判断。"),
    ("human", "人工请求", "精确人工入口由输入节点静默接收，真实代办要求由合并决策判断。"),
    ("unclear", "不明确／其他意图", "未知编码保留；不单凭意图不明确强制人工。"),
)

INTENT_GROUPS = {
    "greeting": "greeting", "price_query": "price", "platform_introduction": "introduction",
    "platform_selling": "operation", "operation_guide": "operation",
    "platform_membership": "membership", "membership_refund": "membership", "membership_query": "membership",
    "cancel_order": "trade", "order_process": "trade", "order_status": "trade", "transaction_risk": "trade",
    "transaction_dispute": "dispute", "complaint_registration": "complaint", "account_issue": "account",
    "human_request": "human", "unclear": "unclear",
}

DESCRIPTIONS = {
    "greeting": "合并模型识别寒暄、确认和感谢并独立评分；存在有效业务时业务优先成为主意图。所有需要生成的寒暄答案仍调用ask并校验，不另设直接本地生成路径。",
    "price_query": "独立明确查价可固定回复入口；有上下文先模型理解，混合诉求不因查价词丢弃其他业务意图。",
    "platform_selling": "卖货方式或操作咨询；有效主意图时主回答要求为operation_guide，有效次意图时只作为对应诉求的补充要求，不覆盖主业务。",
    "operation_guide": "意图与同名回答要求配置属于不同字段；按生效主次分别提供要求，允许继续时ask，不能据此执行业务操作。",
    "platform_membership": "会员、权益、费用和活动咨询；边界仍区分通用规则、个人状态与权限操作。",
    "membership_refund": "退款规则或方式可说明，实际退款执行按能力边界判断。代码选交易回答要求，不按配置转人工。",
    "cancel_order": "独立明确取消可快捷处理；缺订单类型保留missing_slots并交ask，已提取order_type／transaction_type／business_line时保留，不重复索取。",
    "order_process": "标准流程、时限及处理路径；不能据此读取或操作个人订单。允许继续时ask。",
    "order_status": "不因订单状态意图直接转人工；通用流程可有限说明，查后台或催办按合并决策判断。",
    "transaction_dispute": "独立报价退货且缺类型可快捷有限处理，保留缺槽交ask；仅依据实际正文规则决定是否追问，已知类型不重复索取。",
    "complaint_registration": "独立登记诉求可固定回复入口；进度、赔付、处罚或混合问题需完整决策。",
    "account_issue": "方法入口可检索说明，实时状态或执行解封等人工权限由合并决策判断。",
    "human_request": "精确人工入口词在 input_guard 静默接收；其他真实人工操作要求由 decision 判断，不按配置名自动路由。",
    "unclear": "提示词推荐编码；不是空主意图默认值。ScoredIntent.name要求非空，未知编码仍按独立分数和阈值筛选；全部未通过时保留完整问题走既有澄清／RAG，不单凭低分转人工。",
    "platform_introduction": "当前固定处理可产生的额外具名意图，未列入 decision 提示词推荐值；独立精确介绍短句继续ask获取平台答案。",
    "transaction_risk": "历史模拟输出的兼容展示编码；当前 decision 模拟模型不再产生它。代码仍识别它以提供交易回答要求。",
    "membership_query": "历史效果观测兼容展示编码；当前识别代码与提示词未声明产生规则，不自动改名为 platform_membership。",
}

COMMON_STAGE_NOTES = {
    "understand_and_decide": "主次独立评分并筛选；保留固定回复、有效澄清、拒绝与人工出口，其余全部workflow=ask，含寒暄。缺槽不自行创造澄清条件。",
    "mcp_ask": "完整问题与校验后的当前图片images[].data调用指定ask一次且不重试；旧纯文本工具不支持图片时明确失败人工。Trace仅保留图片安全引用，原答案、候选草稿和实际正文证据分别记录，引用ID不等于正文。",
    "answer_verifier": "专用Qwen按原标准校验一次；业务无正文证据不能事实放行，纯寒暄保留原无文档标准。拒绝、retry或无效澄清直接人工，不重写或重问ask。",
    "finalize": "整理动作、回复与发送资格；人工出口清空最终回复，Trace保留ask草稿与失败信息。",
}

GROUP_STAGE_NOTES = {
    "greeting": {"understand_and_decide": "寒暄仍先合并判断；无固定回复时与所有生成答案一样走ask，业务次意图不丢失。"},
    "price": {"understand_and_decide": "独立明确查价可固定回复入口；有上下文或混合诉求先模型，未结束则ask。"},
    "introduction": {"understand_and_decide": "原八个精确介绍短句保留快捷识别；需要生成答案时进入ask。"},
    "trade": {"understand_and_decide": "保留已知类型与缺槽；固定取消识别可继续ask，通用规则与个人后台代办分开判断。"},
    "dispute": {"understand_and_decide": "报价退货缺类型保留缺槽继续ask，不先猜选项；已知条件不重复索取。"},
    "complaint": {"understand_and_decide": "独立登记可固定回复入口；进度、赔付或混合请求由完整决策判断。"},
    "unclear": {"understand_and_decide": "兼容其他非空name及独立分数；低分或未知编码不单独触发人工，允许继续时仍ask。"},
}

FIXED_RULES = {
    "platform_introduction": ["D01"], "price_query": ["D02"], "complaint_registration": ["D03"],
    "cancel_order": ["D04", "D05"], "transaction_dispute": ["D06"],
}
MOCK_INTENTS = {"greeting", "membership_refund", "cancel_order", "complaint_registration",
                "order_process", "price_query", "operation_guide", "platform_membership"}


def intent_catalog(settings):
    prompt = (settings.prompts_dir / "decision.jinja2").read_text(encoding="utf-8")
    match = re.search(r"意图标识只能使用已有稳定编码：([^。\n]+)", prompt)
    if not match:
        raise ValueError("Intent vocabulary is not declared in the decision prompt")
    recommended = [identity.strip() for identity in match.group(1).split("、") if identity.strip()]
    origins = [(identity, "prompt", "prompts/decision.jinja2") for identity in recommended]
    origins.extend([
        ("platform_introduction", "code", "app/graph.py:_fixed_decision / _fixed_event_understanding"),
        ("transaction_risk", "compatibility", "app/quality_observations.py:INTENT_LABELS / app/graph.py:_business_profile"),
        ("membership_query", "compatibility", "app/quality_observations.py:INTENT_LABELS"),
    ])
    labels = {identity: label for identity, label, _ in GROUPS}
    intents = []
    for identity, origin, source in origins:
        sources = []
        if origin == "prompt":
            sources.append({"kind": "model", "label": "合并模型提示词推荐", "source": source, "rule_ids": ["D07", "DP03"]})
        if identity in FIXED_RULES:
            sources.append({"kind": "fixed", "label": "独立明确请求快捷处理", "source": "app/graph.py:_fixed_decision / _fixed_business_decision", "rule_ids": FIXED_RULES[identity]})
        if identity in MOCK_INTENTS:
            sources.append({"kind": "mock", "label": "本地合并模拟模型", "source": "app/model_service.py:_mock_response", "rule_ids": ["D07"]})
        if origin == "compatibility":
            sources.append({"kind": "compatibility", "label": "历史兼容展示编码", "source": source, "rule_ids": []})
        group_id = INTENT_GROUPS.get(identity, "unclear")
        intents.append({"id": identity, "label": INTENT_LABELS.get(identity, identity), "group_id": group_id,
                        "group_label": labels[group_id], "origin": origin, "description": DESCRIPTIONS[identity],
                        "source": source, "sources": sources})
    intents.append({"id": "__other__", "label": "其他／未列出意图", "group_id": "unclear", "group_label": labels["unclear"],
                    "origin": "open", "description": "页面入口；其他非空name仍按结构、同名去重与独立分数阈值筛选，生效后按同一决策与工作流处理。",
                    "source": "app/schemas.py:ScoredIntent / app/intent_selection.py:assess_intents",
                    "sources": [{"kind": "open", "label": "自由非空name及0–1评分", "source": "app/schemas.py:ScoredIntent", "rule_ids": ["D08"]}]})
    groups = [{"id": identity, "label": label, "description": description,
               "stage_notes": {**COMMON_STAGE_NOTES, **GROUP_STAGE_NOTES.get(identity, {})}}
              for identity, label, description in GROUPS]
    return intents, groups
