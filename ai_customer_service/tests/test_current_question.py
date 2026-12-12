"""Synthetic checks for current-task boundaries when conversation topics change."""
from copy import deepcopy
from pathlib import Path

import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.model_service import ModelService


ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ("decision", "query_planner", "retrieval_grader", "answer_generator", "answer_verifier")


def runtime():
    return OnlineReplyGraph(Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                                    langfuse_enabled=False, prompts_dir=ROOT / "prompts",
                                    skills_dir=ROOT / "skills"), None)


def reference(messages):
    import json
    return json.loads(messages[-2]["content"].split("\n", 1)[1])


@pytest.mark.parametrize("prompt_id", PROMPTS)
def test_prompt_distinguishes_complete_new_question_from_unrelated_history(prompt_id):
    prompt = runtime().prompts.render(prompt_id)
    assert "可能包含已结束或不相关的话题" in prompt
    assert "完整的新问题优先定义当前任务" in prompt
    assert "不得用历史中的独立问题替换当前问题" in prompt
    assert "不是客户发言" in prompt
    assert "前面的 user/assistant 消息是当前事件范围内的历史" not in prompt


def test_console_does_not_infer_followup_from_history_presence():
    html = (ROOT / "app" / "test_console.html").read_text(encoding="utf-8")
    assert "is_followup: priorHistory.length > 0" not in html
    assert "recent_messages: priorHistory" in html


def test_topic_change_target_survives_feedback_without_forcing_approval():
    graph = runtime()
    current = "演示自由市场买货要会员吗"
    supported = "演示自由市场买货不需要会员。"
    unsupported = "购买成功后会自动返还一百元。"
    state = {"request": {"conversation": {}, "sender": {},
        "current_message": {"content": current, "message_ids": ["current-membership"]},
        "recent_messages": [
            {"message_id": "old-price", "direction": "inbound", "content": "这台维修过的演示手机值多少钱？"},
            {"message_id": "old-guide", "direction": "outbound", "content": "请使用演示查价入口。"},
        ]}}
    captured = []
    verifications = 0

    def complete(prompt, query, *, messages=None):
        nonlocal verifications
        captured.append((prompt.splitlines()[0], deepcopy(messages)))
        data = reference(messages)
        assert messages[-1] == {"role": "user", "content": current}
        if prompt.startswith("PROMPT_ID=decision\n"):
            return {"resolved_query": current, "primary_intent": {"name": "platform_membership", "confidence": 0.9}, "confidence": 0.95,
                    "decision": "answer", "risk_level": "low", "reason_code": "new_membership_question"}
        if prompt.startswith("PROMPT_ID=answer_generator\n"):
            assert data["current_question"] == current
            if data.get("answer_evaluation"):
                assert data["answer_evaluation"]["reason"] == "请改为回答上一轮手机估价。"
                assert "不采用该话题重定向" in prompt
            return {"reply": supported, "confidence": 0.9}
        if prompt.startswith("PROMPT_ID=answer_verifier\n"):
            assert data["current_question"] == current
            verifications += 1
            if verifications == 1:
                return {"decision": "retry", "passed": False, "risk_level": "low",
                        "needs_handoff": False, "reason": "请改为回答上一轮手机估价。"}
            if data["draft_answer"] == unsupported:
                return {"decision": "retry", "passed": False, "risk_level": "low",
                        "needs_handoff": False, "reason": "返还金额没有依据。"}
            return {"decision": "publish", "passed": True, "risk_level": "low",
                    "needs_handoff": False, "reason": "回答当前问题且有依据。"}
        raise AssertionError("Unexpected synthetic model call")

    graph.model.complete_json = complete
    state.update(graph.load_context(state))
    state.update(graph.understand_and_decide(state))
    assert state["resolved_query"] == current
    state["retrieved_documents"] = [{"document_id": "synthetic-rule", "content": supported}]
    state.update(graph.answer_generator(state))
    state.update(graph.answer_verifier(state))
    assert state["generation_retry_count"] == 1 and not state.get("final_action")
    assert state["query"] == state["resolved_query"] == current
    state.update(graph.answer_generator(state))
    state.update(graph.answer_verifier(state))
    assert state["final_action"] == "reply" and state["final_answer"] == supported
    assert len(captured) == 5
    assert all(messages[1:3] == [
        {"role": "user", "content": "这台维修过的演示手机值多少钱？"},
        {"role": "assistant", "content": "请使用演示查价入口。"},
    ] for _, messages in captured)
    invalid = {**state, "draft_answer": unsupported, "generation_retry_count": 0}
    invalid.pop("final_action", None)
    invalid.pop("final_answer", None)
    result = graph.answer_verifier(invalid)
    assert result["answer_evaluation"]["passed"] is False
    assert result["generation_retry_count"] == 1 and not result.get("final_action")


@pytest.mark.parametrize("prompt_id", ["answer_generator", "answer_verifier"])
def test_followup_keeps_raw_message_and_bound_resolved_target(prompt_id):
    graph = runtime()
    state = {"query": "抢单大厅的", "resolved_query": "抢单大厅订单怎么取消？",
        "request": {"current_message": {"content": "抢单大厅的", "is_followup": True}},
        "history": [{"direction": "inbound", "content": "怎么取消订单？"},
                    {"direction": "outbound", "content": "请问是哪一类订单？"}],
        "draft_answer": "打开抢单大厅订单详情查看取消入口。"}
    captured = []

    def complete(prompt, query, *, messages=None):
        captured.extend(messages)
        return ModelService._mock_response(prompt, query, messages=messages)

    graph.model.complete_json = complete
    graph._prompt_json(prompt_id, state, {})
    assert captured[-1] == {"role": "user", "content": "抢单大厅的"}
    assert reference(captured)["current_question"] == "抢单大厅订单怎么取消？"
    assert "当前轮是省略短句" in captured[0]["content"]
