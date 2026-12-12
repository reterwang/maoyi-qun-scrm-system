"""Pure graph wiring shared by LangGraph and the read-only design view."""

GRAPH_VERSION = "3.0.0"

NODE_IDS = (
    "load_context", "input_guard", "understand_and_decide",
    "mcp_ask", "answer_verifier", "finalize",
)


def edge(source, target, label, condition="always", category="normal", *, router=None, route_key=None):
    return {"id": f"{source}__{target}", "source": source, "target": target, "label": label,
            "condition": condition, "category": category, "router": router, "route_key": route_key}


EDGES = (
    edge("__start__", "load_context", "接收请求"),
    edge("load_context", "input_guard", "上下文加载完成"),
    edge("input_guard", "understand_and_decide", "理解与处理判断", "guard_continue", router="_route_after_guard", route_key="understand_and_decide"),
    edge("input_guard", "finalize", "空消息或人工入口接收", "guard_stop", "bypass", router="_route_after_guard", route_key="finalize"),
    edge("understand_and_decide", "mcp_ask", "交给 MCP 检索并生成", "decision_ask", router="_route_after_decision", route_key="mcp_ask"),
    edge("understand_and_decide", "finalize", "固定回复、追问、拒绝、转人工或错误兜底", "decision_stop", "bypass", router="_route_after_decision", route_key="finalize"),
    edge("mcp_ask", "answer_verifier", "校验 MCP 返回答案", "ask_continue", router="_route_after_ask", route_key="answer_verifier"),
    edge("mcp_ask", "finalize", "MCP 问答异常或不支持的输入", "ask_stop", "bypass", router="_route_after_ask", route_key="finalize"),
    edge("answer_verifier", "finalize", "校验通过、追问或转人工", "verification_stop"),
    edge("finalize", "__end__", "返回处理结果"),
)
