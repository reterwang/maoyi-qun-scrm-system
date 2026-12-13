"""Finite branches and policies of the active six-node MCP ask graph."""

from .flow_spec import EDGES

RULES = []


def rule(identity, stage, priority, title, condition, action, next_nodes=(), *, groups=("all",),
         origin="code", fields="state", updates=(), skips=(), source=None, phase="decision", defensive=False,
         predicates=(), output_intents=(), output_skills=(), queries=(), fixed_response=None):
    RULES.append({"id": identity, "stage": stage, "priority": priority, "title": title,
        "applies_to": list(groups), "condition_source": fields, "condition": condition,
        "origin": origin, "action": action, "state_updates": list(updates), "next": list(next_nodes),
        "skips": list(skips), "source": source or "app/graph.py:" + stage,
        "edge_ids": [f"{stage}__{target}" for target in next_nodes], "phase": phase,
        "reachable": "defensive" if defensive else "normal", "predicate_ids": list(predicates),
        "output_intent_ids": list(output_intents), "output_skill_ids": list(output_skills),
        "query_outputs": list(queries), "fixed_response": fixed_response})


# Presentation expressions are never evaluated by the runtime.
def words(op, *values):
    return {"op": op, "words": list(values)}


def terms(op, *values):
    return {"op": op, "terms": list(values)}


COMPACT = '转字符串、小写并移除全部空白，再去两端标点“，。！？,.!?”。'
COMPACT_NO_PUNCT = "转字符串、小写并移除全部空白；不去标点。"
DISPUTE_MATCH = terms("all", words("contains", "报价"), words("contains", "退货"),
    terms("not", words("contains", "自由市场", "卖大哥", "抢单大厅", "平台回收", "寄卖")))


def predicate(identity, label, condition, source, normalization, match):
    return {"id": identity, "label": label, "condition": condition, "source": source,
            "normalization": normalization, "match": match}


PREDICATES = [
    predicate("PRICE", "商品查价文本", "排除会员、权益、开通、续费、年费、服务费、收费、费用、发布、商机、入驻、保证金、押金、运费、优惠、折扣后，匹配查价／行情、询价短句或实时价格组合。",
        "app/graph.py:_is_price_lookup_query", COMPACT,
        terms("all", terms("not", words("contains", "会员", "权益", "开通", "续费", "年费", "服务费", "收费", "费用", "发布", "商机", "入驻", "保证金", "押金", "运费", "优惠", "折扣")),
            terms("any", words("contains", "查价", "ai查价", "价格查询", "行情"), words("contains", "什么价格", "价格多少", "多少钱", "什么价", "啥价"),
                terms("all", words("contains", "价格"), words("contains", "现在", "目前", "当前", "实时"))))),
    predicate("INTRO", "平台介绍文本", "长度不超过32，精确匹配八个介绍短句。", "app/graph.py:_is_platform_intro_query",
        '转字符串、小写、移除全部空白，去两端标点“，。！？,.!?：:”。',
        terms("all", {"op": "max_length", "value": 32}, words("equals", "你们是干什么的", "你们是做什么的", "你们是什么平台", "你们平台是做什么的", "侠客汇是做什么的", "侠客汇是什么平台", "这个平台是做什么的", "平台是做什么的"))),
    predicate("COMPLAINT", "投诉登记文本", "含投诉与明确登记问法，排除进度、结果、赔付、判责、处罚等请求。", "app/graph.py:_is_complaint_registration_request", COMPACT_NO_PUNCT,
        terms("all", words("contains", "投诉"), words("contains", "我要投诉", "怎么投诉", "如何投诉", "投诉入口", "投诉链接", "投诉登记", "投诉买家", "投诉卖家"),
            terms("not", words("contains", "投诉进度", "投诉结果", "处理到哪", "赔付", "赔偿", "金额", "判责", "处罚", "封号", "人工介入")))),
    predicate("CANCEL", "取消订单文本", "同时包含取消和订单，两词不必相邻。", "app/graph.py:_is_order_cancellation", COMPACT_NO_PUNCT,
        terms("all", words("contains", "取消"), words("contains", "订单"))),
    predicate("CANCEL_NEEDS_TYPE", "取消订单缺类型", "连续取消订单文本且未命中文本类型；另检查order_type／transaction_type／business_line，已知则不新增缺槽。缺类型继续ask。",
        "app/graph.py:_needs_order_type_for_cancellation", COMPACT_NO_PUNCT,
        terms("all", words("contains", "取消订单"), terms("not", words("contains", "自由市场", "自由交易", "抢单大厅", "抢单", "卖大哥", "回收单")))),
    predicate("DISPUTE_NEEDS_TYPE", "报价退货缺类型", "原文同时含报价和退货，排除明确交易类型；另检查已知业务类型实体。", "app/graph.py:_fixed_business_decision", "原文本；不小写、不去空白、不去标点。", DISPUTE_MATCH),
    predicate("EVENT_DISPUTE", "识别：报价退货缺类型", "意图识别去空白后匹配报价退货；业务处理仍另核对原文与实体。", "app/graph.py:_fixed_event_understanding", COMPACT, DISPUTE_MATCH),
    predicate("ENTRY", "人工入口行", "逐行精确匹配人工入口；与业务同一行不满足整行条件。", "app/graph.py:input_guard",
        "splitlines去空行；每行小写、去全部空白及两端标点。", words("equals", "人工", "人工服务", "转人工", "转接人工服务")),
]
MIXED_MARKERS = ("另外", "以及", "同时", "顺便", "还想", "还要", "还有", "并且", ";", "；")
SHORTCUT_EXCLUSIONS = {
    "price_query": ("会员", "订单", "退款", "退费", "退货", "取消", "投诉", "赔付", "赔偿", "封号", "冻结", "解封", "人工", "卖货", "买货", "运费"),
    "complaint_registration": ("查价", "行情", "多少钱", "会员", "退款", "退费", "退货", "取消", "解封"),
    "cancel_order": ("退款", "退费", "退货", "投诉", "赔付", "赔偿", "会员", "查价", "行情", "多少钱", "解封", "冻结", "人工", "不取消", "别取消", "不要取消"),
    "transaction_dispute": ("取消", "退款", "退费", "投诉", "赔付", "赔偿", "会员", "查价", "行情", "解封", "人工"),
}
for identity, exclusions in SHORTCUT_EXCLUSIONS.items():
    PREDICATES.append(predicate("STANDALONE_" + identity.upper(), "独立明确：" + identity,
        "排除混合诉求连接词及本类排除词。", "app/graph.py:_standalone_fixed_eligible", COMPACT_NO_PUNCT,
        terms("all", terms("not", words("contains", *MIXED_MARKERS)), terms("not", words("contains", *exclusions)))))

PRICE_LOOKUP_REPLY = (
    "实时价格您可以在侠客汇 App 的【AI查价】或【价格查询】入口查看。"
    "进入后选择机型，并按页面提示填写容量、颜色、成色等信息，即可查看当前参考行情。"
    "价格会实时变化，请以页面最新展示为准。"
)
COMPLAINT_REPLY = (
    "可以通过以下链接登记投诉：\n"
    "https://zhuanspirit.feishu.cn/share/base/form/shrcng5r6HR5V511oRgVieZ6VRd\n"
    "打开后选择【订单问题需要协助】，填写具体情况并提交，提交后会有专员协助处理。"
)
rule("IN01", "load_context", 0, "入口规范图文与留档", "合法ChatRequest到达/api/chat。", "先规范历史并只为用户图片分预算；当前图片优先、历史从新到旧。当前无效图片422／413，历史跳过记录原因；Trace省略原图字节并保存规范引用，账号仅作标签。", fields="request / input_format / current_message / recent_messages", source="app/main.py:chat / app/message_context.py:normalize_context / app/input_images.py:prepare_input_images")
rule("LC01", "load_context", 1, "读取规范上下文", "所有合法请求。", "保存规范request副本、query、history、context_cleanup和版本；显式空history不回退。显式ID与direction优先，只过滤非对话角色和精确assistant占位；当前图片仅作安全引用，不能猜成查价。", ("input_guard",), fields="request / history / context_cleanup")
rule("IG01", "input_guard", 1, "空消息", "query空白且当前没有图片。", "设置no_reply／no_action。", ("finalize",), fields="query / current images", skips=("understand_and_decide", "mcp_ask", "answer_verifier"))
rule("IG02", "input_guard", 2, "纯人工入口", "所有非空行都满足ENTRY。", "静默接收入口，不代表已经执行人工接管。", ("finalize",), fields="query", predicates=("ENTRY",), groups=("human",))
rule("IG03", "input_guard", 3, "入口与业务分行", "移除ENTRY行后仍有业务内容。", "更新query及当前消息正文，继续实际业务问题。", ("understand_and_decide",), fields="query", predicates=("ENTRY",))
rule("IG04", "input_guard", 4, "其他输入", "前项未结束。", "继续理解与处理判断，图片不能按空消息丢弃。", ("understand_and_decide",), fields="query / current images")

rule("D00", "understand_and_decide", 0, "终止保护与上下文门槛", "先检查final_action／error／workflow=stop，再检查active_issue、规范history、当前图片及is_followup。", "终止状态保留；有上下文先模型，只有无上下文且独立明确才走原快捷条件。纯寒暄没有零模型快捷。", fields="request / history / final_action / error / workflow", source="app/graph.py:understand_and_decide / _has_decision_context / _fixed_decision")
for i, predicate_id, intent, groups, condition, action, target, response in [
    (1, "INTRO", "platform_introduction", ("introduction",), "平台介绍精确短句", "保留平台介绍意图，继续ask", "mcp_ask", None),
    (2, "PRICE", "price_query", ("price",), "商品查价且独立明确", "固定回复实时查价入口，不索取机型槽位", "finalize", PRICE_LOOKUP_REPLY),
    (3, "COMPLAINT", "complaint_registration", ("complaint",), "投诉登记且独立明确", "固定回复投诉登记入口", "finalize", COMPLAINT_REPLY),
    (4, "CANCEL_NEEDS_TYPE", "cancel_order", ("trade",), "取消订单缺类型且order_type／transaction_type／business_line均未知", "保留order_type缺槽，limited_answer／general_only，清空问题后继续ask", "mcp_ask", None),
    (5, "CANCEL", "cancel_order", ("trade",), "取消订单且前项未命中", "保留已知订单类型并继续ask", "mcp_ask", None),
    (6, "DISPUTE_NEEDS_TYPE", "transaction_dispute", ("dispute",), "报价退货缺类型且业务类型实体未知", "保留transaction_type缺槽，limited_answer／general_only，清空问题后继续ask", "mcp_ask", None),
]:
    extra = () if i == 1 else ("STANDALONE_" + intent.upper(),)
    rule(f"D{i:02}", "understand_and_decide", i, "独立明确快捷：" + intent, "无当前事件上下文；" + condition + "；按原固定顺序首项命中。", action + "；与模型路径使用同一DecisionResult校验。", (target,), groups=groups, fields="query / request / history / entities", predicates=(predicate_id, *extra), output_intents=(intent,), fixed_response=response, source="app/graph.py:_fixed_decision / _fixed_business_decision")
rule("D07", "understand_and_decide", 7, "一次模型理解与判断", "有上下文或快捷未命中。", "decision输出完整resolved_query、带独立分数的主次意图、实体、缺槽及边界；完整独立问题保持原文，仅省略指代才补全，不生成客服答案。", origin="model-result", fields="query / history / resolved_query（不同时）/ active_issue投影 / is_followup")
rule("D08", "understand_and_decide", 8, "保存评分与生效主次", "DecisionResult结构合法。", "按独立分数、同名去重与阈值（默认0.75，含等于）筛选；保存intent_assessment、intent_confidence、原始decision_result。业务优先于寒暄，有效次意图可升主；无通过项仍保留完整问题进入ask，不按低分直接人工，不生成答案自评分。", fields="DecisionResult / intent_confidence_threshold", phase="normalization", source="app/graph.py:understand_and_decide / app/intent_selection.py:assess_intents")
for i, decision, action, targets in [
    (9, "answer", "设置可回答等级，没有固定回复时继续ask", ()),
    (10, "limited_answer", "保留有限范围与风险后继续ask", ()),
    (11, "clarify", "request且统一守卫allowed才追问；already_asked转人工，其余无效请求或业务条件保留missing_slots并继续ask", ("finalize", "mcp_ask")),
    (12, "transfer", "人工接管、清空回复并workflow=stop", ("finalize",)),
    (13, "reject", "拒绝并workflow=stop，沿用原拒绝文本", ("finalize",)),
]:
    rule(f"D{i:02}", "understand_and_decide", i, "决策结果：" + decision, "decision=" + decision + "。", action + "。", targets, origin="model-result", fields="decision_result / clarification_result", fixed_response="抱歉，这个问题不在当前客服可处理的范围内。" if i == 13 else None)
rule("D14", "understand_and_decide", 14, "终止优先", "固定回复、有效澄清、transfer／reject、final_action或error。", "workflow=stop并归一输出，不因意图或回答要求改回继续。", ("finalize",), fields="final_action / error / workflow")
rule("D15", "understand_and_decide", 15, "寒暄统一ask", "允许继续且纯greeting。", "workflow=ask，寒暄答案也由远端ask生成并交独立校验。", ("mcp_ask",), groups=("greeting",), fields="intents / final_action / error")
rule("D16", "understand_and_decide", 16, "其他可继续问题统一ask", "未终止的业务、混合或未匹配分类问题。", "workflow=ask，用完整问题调用一次远端问答；没有本地规划或生成路径。", ("mcp_ask",), fields="resolved_query / final_action / error")
rule("D17", "understand_and_decide", 17, "主次回答要求（代码配置）", "按生效意图顺序选择本地要求。", "首个业务意图确定主skill，其余各自保存supplementary_skills；仅寒暄使用general_no_rag，无生效分类要求为空。对应诉求的模板不创造任务、不覆盖主要求、不独立决定workflow；配置的retrieval_enabled不是当前在线路由开关。", fields="intents / skill registry", phase="normalization", output_skills=("general_no_rag", "transaction_risk", "operation_guide", "platform_membership"), source="app/graph.py:_business_profile")
rule("D18", "understand_and_decide", 18, "允许回答后的固定业务整理", "原模型结果answer／limited_answer，且原始与生效业务意图都兼容同一个独立固定意图。", "保留原固定入口回复或有限范围；不推翻clarify／transfer／reject，不降低风险或扩大范围。保留order_type／transaction_type／business_line与missing_slots，已知类型不再追问；其余交ask。", fields="resolved_query / entities / intents / decision_result", phase="normalization", source="app/graph.py:understand_and_decide / _fixed_business_decision")

rule("ASK01", "mcp_ask", 1, "记录实际请求与安全图片引用", "节点收到可继续的问题。", "question由共享customer_reply_style固定可信要求、[本轮问题数据 JSON]与JSON数据组合；current_question为resolved_query或query，仅不同时附original_message当前原话，不拼历史，不改写state的query／resolved_query。mcp_ask_request保留实际组合question、image_count及images安全引用，不记录Base64或签名URL。工具仍仅question／images／session_id／knowledge_base_ids四个可选字段；图片从安全本机引用加载校验后，单独按images=[{data:Base64 data URI}]提交，不猜上传URL。", fields="resolved_query / query / current images", updates=("answer_source=mcp_ask",))
rule("ASK02", "mcp_ask", 2, "图片能力与预算校验", "当前轮图片非空，且旧工具不支持images或图片加载校验失败。", "服务端支持最多5张PNG／JPEG／GIF／WebP、单张10 MiB；Runtime保持最多5张、单张8 MiB、总计20 MiB。旧纯文本schema不支持images或图片加载校验失败时明确失败并转人工；不丢图、不把OCR摘要当已发送原图，不发送仅文字ask。", ("finalize",), fields="mcp_ask_request.image_count / discovered ask schema / current images", origin="fallback")
rule("ASK03", "mcp_ask", 3, "调用指定ask一次", "当前工具支持该输入。", "仅调用已授权的ask完成远端检索和生成；可能保存远端对话，不要求readonly注解，不允许远端知识写工具。RAG_MCP_ASK_TIMEOUT_SECONDS默认180秒、最大600秒；只调用一次且不重试，无补查、重问或本地生成。", fields="mcp_ask_request.question / current images[].data / session_id / knowledge_base_ids", updates=("workflow=ask",))
rule("ASK04", "mcp_ask", 4, "保存远端原答案与纯文本草稿", "ask成功返回。", "保存mcp_ask_result原始answer、tool/status/duration_ms/protocol_version/server_session_id/agent_id及evidence_status、citations。ask须保留实际kb引用标签及references协议，纯文本要求只约束客户正文；原answer和实际证据先保留，仅draft_answer在校验前由plain_reply确定性移除kb标签并将Markdown整理为纯文本，保留表格字段和值、链接、价格及适用条件，不调用生成模型；retrieved_documents只来自实际返回正文，不由引用标题／chunk_id／kb_id伪造。没有本地生成模型名或答案自评分。", ("answer_verifier",), fields="ask answer / references / metadata", phase="normalization")
rule("ASK05", "mcp_ask", 5, "调用失败终止", "超时、协议、工具或返回内容错误。", "保留实际请求、duration_ms、status=failed、error_type、safe error及evidence_status=unavailable；一次转人工，不调用旧检索工具、本地生成或第二次ask。", ("finalize",), fields="mcp_ask_result / exception", origin="fallback")
rule("AV_SKIP", "answer_verifier", -1, "关闭回答模型校验", "answer_verification_enabled=false且有非空候选草稿，无终止动作或错误。", "程序跳过校验模型及启用分支的事实证据守卫；answer_evaluation记录status=skipped、decision=skipped及原因“回答模型校验已关闭，候选回复待人工客服审核”，不记录passed。保留真实证据状态，即使缺少来源正文也返回候选草稿；answer_review_required=true、final_action=reply，并强制auto_send=false，由人工客服审核。", ("finalize",), fields="answer_verification_enabled / draft_answer / final_action / error", updates=("answer_review_required=true", "final_action=reply"))
rule("AV00", "answer_verifier", 0, "校验事实与客服表达一次", "answer_verification_enabled=true且ask纯文本草稿进入校验。", "沿用专用Qwen连接与事实发布标准；answer_verifier=2.7.2与ask共用customer_reply_style=1.0.1：自然礼貌简洁、称您，不写报告标题或Markdown；【】与「」是普通标点，只问资格时不扩展整套材料清单或替代方案，不弱化事实、价格与条件。实际模型名称及HTTP尝试仅据Trace，不从agent_id猜模型。模型原结果保存在answer_evaluation，不增加调用或节点。", fields="current_question / draft_answer / retrieved_documents")
rule("AV01", "answer_verifier", 1, "采纳有据草稿", "answer_verification_enabled=true，校验publish或limited_answer且满足实际证据与发布守卫。", "采用校验过的同一份draft_answer形成reply，不在校验后重新格式化；publish仅表示允许输出，不是写知识库或已发送。", ("finalize",), fields="answer_evaluation / draft_answer / evidence_status", origin="model-result")
rule("AV02", "answer_verifier", 2, "业务无正文证据", "answer_verification_enabled=true且业务回答没有可用的实际来源正文，即使只有引用ID或模型建议publish。", "不放行事实答案，明确转人工；仅有kb标签和空references不能充当正文证据。纯寒暄沿用原标准，可无文档通过。", ("finalize",), fields="intents / retrieved_documents / mcp_ask_result.evidence_status", origin="fallback")
rule("AV03", "answer_verifier", 3, "有效澄清", "answer_verification_enabled=true且模型clarify且统一守卫允许。", "request凭具体reason及匹配用户原话的context；business_condition凭未知字段、本次正文document_id和精确quote。含False／0的已知值、已问历史及安全限制仍阻止重问。", ("finalize",), fields="answer_evaluation / clarification_result / history / retrieved_documents", origin="model-result")
rule("AV04", "answer_verifier", 4, "人工或修正建议终止", "answer_verification_enabled=true且transfer、拒绝、retry、未通过或无效澄清。", "一次转人工；保留草稿和校验理由，不回到本地生成、不重新ask、不使用生成重试预算。", ("finalize",), fields="answer_evaluation / clarification_result", origin="fallback")
rule("AV05", "answer_verifier", 5, "校验故障", "answer_verification_enabled=true且模型或结构校验异常。", "记录安全错误并转人工，不换生成器或重问远端ask。", ("finalize",), fields="exception", origin="fallback")

for identity, priority, condition, action in [
    ("F01", 1, "没有final_action。", "默认transfer。"),
    ("F02", 2, "人工标志或action=transfer。", "统一两个人工标志与control_state。"),
    ("F03", 3, "控制状态已确定。", "entry_received→entry；human_operator_required→human；clarification_required→clarification；no_action→none；其余保留等级。"),
    ("F04", 4, "动作可发送、低风险且无人工要求。", "计算auto_send；answer_verification_enabled=false、force_manual_review=true或medium/high风险则关闭，资格不代表已发消息。"),
    ("F05", 5, "入口静默或人工接管。", "清空面向用户的final_answer；MCP原始answer与draft_answer仍在Trace可见。"),
    ("F06", 6, "图执行完成。", "响应knowledge.source=mcp_ask，status／evidence_status与ask元数据取自实际返回；不伪造分数或证据。保存Trace，真实知识缺口单独进入本地审核。"),
]:
    rule(identity, "finalize", priority, "输出归一：" + identity, condition, action, ("__end__",), fields="final_action / control_state / flags / risk_level / mcp_ask_result", phase="normalization")

# Policies describe local judgment prompts, including shared style checks, not extra graph steps.
POLICIES = {
    "understand_and_decide": ("DP", "prompts/decision.jinja2", [
        ("理解当前事件", "只补全必要省略与指代，完整独立问题保留原文；不生成客服答案"),
        ("保留真实诉求", "业务优先于寒暄，主次只代表独立诉求，不用场景、条件或候选第二名凑次意图"),
        ("意图与槽位", "使用稳定推荐编码；schema仍允许其他非空字符串。分数独立、不要求和为1，不猜实体，缺业务条件不阻断ask"),
        ("实时询价", "不索取容量颜色成色，混合诉求不丢弃"),
        ("规则或操作说明", "允许answer；不能确认个人结果但可说明通用规则则limited_answer"),
        ("请求仍不清楚", "request需一个具体问题、未知字段、非空reason与匹配用户连续原文的context；业务条件仅保留missing_slots，已问未获新信息转人工"),
        ("个人实时数据、人工权限或最终裁决", "transfer；不因订单、退款或投诉词直接人工"),
        ("明显超出业务", "reject"),
        ("纯寒暄", "greeting／answer／low，不输出workflow或skill_id；后续代码统一ask"),
        ("风险含义", "表示错误后果，不等于模型不确定感"),
        ("标准时限或流程", "可有限说明；查后台、催办或代办才人工"),
        ("投诉", "登记入口与进度、判责赔付分别判断"),
        ("取消或退货缺类型", "保留已知实体与缺槽，不预设选项或索取无法查询的标识"),
    ]),
    "answer_verifier": ("VP", "prompts/answer_verifier.jinja2", [
        ("事实有据且回答当前问题", "publish；仅采纳回复"),
        ("有依据的通用规则与路径", "limited_answer，不因不能判个人结果而否定"),
        ("澄清依据", "request使用用户原话context，业务条件使用clarification_evidence；已知、已问及安全限制共用守卫"),
        ("无依据事实或遗漏条件", "原提示词输出retry并给出理由；当前代码立即人工，不执行重写"),
        ("个人实时数据、人工权限、冲突或高风险裁决", "transfer"),
        ("中风险主题", "安全的规则解释可采纳，不自动人工"),
        ("索取系统无法查询的隐私标识", "不通过；当前流程终止人工"),
        ("有依据的标准流程", "至少可有限回答，不因无法读取个人状态而整段拒答"),
        ("未确认场景影响规则", "有正文精确引文证明条件必需才业务澄清，不凭常识补选项"),
        ("缺可靠时间基准", "不得断言已／未超过时限，要求修正时当前流程人工"),
        ("省略短句", "按current_question和已确认实体校验，不切回历史独立问题"),
        ("只问取消方法", "不主动扩展频次、账号限制或报价时限；不通过即人工"),
        ("客服表达与事实同等校验", "与ask共用customer_reply_style，要求自然礼貌简洁、称您，无报告标题或Markdown，不扩展未问范围；不弱化事实、价格和条件，不因追求简短删依据。校验的是纯文本draft，通过后原样采用，失败不重写"),
    ]),
}
for stage, (prefix, source, policies) in POLICIES.items():
    for index, (condition, action) in enumerate(policies, 1):
        rule(f"{prefix}{index:02}", stage, index, "模型政策：" + condition, ("answer_verification_enabled=true且" if stage == "answer_verifier" else "") + condition + "。", action + "。", origin="model-policy", fields="当前问题 / 真实知识 / 业务边界", source=source, phase="policy")

ROUTE_CONDITIONS = {
    "guard_continue": "final_action和error均为空。", "guard_stop": "已有final_action或error。",
    "decision_ask": "无终止状态，workflow=ask；寒暄同样进入ask。", "decision_stop": "已有final_action／error或workflow=stop。",
    "ask_continue": "ask完成且没有最终动作或error。", "ask_stop": "已有最终动作或error，包括旧工具不支持图片、图片加载校验或调用失败。",
}
for index, item in enumerate((edge for edge in EDGES if edge["router"]), 1):
    rule(f"RT{index:02}", item["source"], index, "路由出口：" + item["label"], ROUTE_CONDITIONS[item["condition"]],
         "返回键 " + item["route_key"] + " → 实际目标 " + item["target"], (item["target"],), fields="final_action / error / workflow", source="app/graph.py:" + item["router"], phase="routing")
rule("AV06", "answer_verifier", 6, "固定进入归一", "校验节点结束，无论采纳、追问或人工。", "仅沿固定边进入finalize，没有重试路由。", ("finalize",), fields="answer_evaluation / final_action", phase="routing")
for identity, condition, action in [
    ("X01", "节点或首次Trace记录异常。", "保留安全error并人工兜底；ask失败显式保留请求及耗时。"),
    ("X02", "模型结构非法或网络失败。", "保持原JSON结构要求及有限传输格式重试；不把自由文本当结果，不引入图级重写或再次ask。"),
    ("X03", "固定边前发生异常。", "沿共享图传播到后续终止保护；不得声称所有错误都会当场结束。"),
    ("X04", "异常兜底中的第二次Trace记录也失败。", "异常仍可能向外传播。"),
]:
    rule(identity, "__global__", int(identity[-2:]), "公共异常：" + identity, condition, action, fields="exception / schema", origin="fallback", source="app/graph.py:_traced / _prompt_json", phase="error")
rule("H01", "__global__", 10, "规范上下文与模型白名单", "本地decision或verification构造messages。", "只发送静态system、规范history、参考数据及当前问题；active_issue、skill、retrieved_documents按白名单投影，文档正文完整保留，不发送下载URL／图片字节／Trace计数。verification另带主次要求，current_question保持本轮目标，False／0保留。ask另用实际question参数，不能把本地messages伪称远端模型请求。", fields="history / project_reference / current_question", phase="normalization", source="app/graph.py:_prompt_json / app/model_context.py:project_reference")
rule("H02", "__global__", 11, "分开记录MCP与本地模型", "有实际工具或模型调用。", "MCP记录mcp_ask_request／result：实际问题、原答案、草稿、真实证据状态、协议、会话及耗时；本地HTTP仅记录真实model／role／attempt／http_duration_ms。agent_id不是模型名；固定／mock无HTTP不补造。不记录Base64、签名地址或reasoning正文，旧Trace不补造。", fields="mcp_ask_request / mcp_ask_result / model_execution / model_requests_json", phase="normalization", source="app/graph.py:_traced / mcp_ask / app/model_service.py:complete_json")
