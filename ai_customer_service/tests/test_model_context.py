"""Reference projection contracts using synthetic data, without runtime/config imports."""

import json
from copy import deepcopy

import pytest

from app.model_context import project_reference


QA_FIELDS = {"field", "question", "answer", "quote", "source", "fact", "value", "asked", "answered"}
OBJECTS = ("active_issue", "skill", "retrieved_documents", "answer_evaluation")


def test_document_content_and_evaluation_reason_remain_complete():
    content = "  演示规则正文\n" + "业务条件、操作步骤和例外说明。\n" * 1000 + "最后的完整条款。  "
    reason = "  校验意见\n" + "必须根据当前问题与知识正文修正回答。\n" * 500 + "最后一项修正理由。  "
    projected, _ = project_reference({
        "retrieved_documents": [{
            "document_id": "demo-document", "chunk_id": "demo-chunk", "title": "演示规则",
            "content": content, "score": 0.9, "knowledge_id": "internal-knowledge",
            "kb": "internal-kb", "kb_id": "internal-kb-id", "version": 7,
            "status": "published", "backend": {"name": "internal-backend"},
        }],
        "answer_evaluation": {"reason": reason},
    })
    assert projected["retrieved_documents"] == [{
        "document_id": "demo-document", "chunk_id": "demo-chunk",
        "title": "演示规则", "content": content,
    }]
    assert projected["answer_evaluation"] == {"reason": reason}


@pytest.mark.parametrize("known_facts", [
    {"order_id": "demo-order", "has_paid": False, "refund_count": 0,
     "nested": {"business_id": "demo-business", "status": "买家尚未付款", "flag": False, "count": 0}},
    [{"fact": "演示订单尚未支付", "value": False}, {"field": "refund_count", "value": 0}],
])
def test_active_issue_retains_summary_entities_business_keys_and_facts(known_facts):
    active = {
        "summary": "用户确认的真实业务摘要：演示订单未支付。",
        "resolved_query": "演示订单如何取消？",
        "entities": {"order_id": "demo-order", "member_id": "demo-member", "has_paid": False,
                     "refund_count": 0, "details": {"store_id": "demo-store", "amount": 0}},
        "known_facts": known_facts,
        "issue_id": "internal-issue", "status": "active", "version": 3,
        "backend": {"owner_id": "internal-owner"},
    }
    projected, _ = project_reference({"active_issue": active})
    assert projected["active_issue"] == {
        key: active[key] for key in ("summary", "resolved_query", "entities", "known_facts")
    }
    assert projected["active_issue"]["entities"]["has_paid"] is False
    assert type(projected["active_issue"]["entities"]["refund_count"]) is int


def test_structured_clarifications_recursively_allow_only_question_answer_fields():
    item = {
        "field": "has_paid", "question": "是否已付款？", "answer": False,
        "quote": "还没付款", "source": "history", "fact": "尚未付款", "value": 0,
        "asked": True, "answered": False,
        "id": "internal-record", "status": "closed", "backend_id": "internal-backend",
    }
    expected = {key: value for key, value in item.items() if key in QA_FIELDS}
    nested = {"question": "演示问题", "answer": {"value": 0, "id": "internal-answer"},
              "source": {"quote": "用户原话", "backend": "internal-source"}, "version": 4}
    active = {
        "asked_clarification_fields": ["has_paid"],
        "clarification_questions": [item],
        "clarification_answers": [item],
        "clarification_history": [item, nested],
        "clarifications": [item],
    }
    projected, _ = project_reference({"active_issue": active})
    assert projected["active_issue"] == {
        "asked_clarification_fields": ["has_paid"],
        "clarification_questions": [expected],
        "clarification_answers": [expected],
        "clarification_history": [expected, {
            "question": "演示问题", "answer": {"value": 0}, "source": {"quote": "用户原话"},
        }],
        "clarifications": [expected],
    }


def test_structured_known_facts_drop_backend_fields_and_keep_business_id_values():
    projected, _ = project_reference({"active_issue": {"known_facts": [
        {"field": "order_id", "value": "demo-order", "fact": "用户提供演示订单号",
         "id": "internal-fact", "status": "active", "backend_id": "internal-backend"},
        {"field": "has_paid", "value": False, "source": "history", "version": 2},
        {"field": "refund_count", "value": 0, "backend": {"id": "internal"}},
    ]}})
    assert projected == {"active_issue": {"known_facts": [
        {"field": "order_id", "value": "demo-order", "fact": "用户提供演示订单号"},
        {"field": "has_paid", "value": False, "source": "history"},
        {"field": "refund_count", "value": 0},
    ]}}


@pytest.mark.parametrize("history", ["asked", "answered"])
def test_active_issue_keeps_scalar_clarification_history(history):
    assert project_reference({"active_issue": {"clarification_history": history}})[0] == {
        "active_issue": {"clarification_history": history},
    }


def test_skill_retains_only_agreed_business_instructions_at_each_level():
    skill = {
        "id": "internal-skill", "version": "1.0", "status": "draft",
        "retrieval": {"enabled": True, "backend": "internal-search"},
        "description": "演示操作指导",
        "intent": {"include": ["功能入口"], "exclude": ["实时审核结果"],
                   "id": "internal-intent", "status": "draft", "retrieval": True},
        "answer": {"required_fields": ["入口", "关键步骤"], "forbidden": ["编造处理结果"],
                   "id": "internal-answer", "version": 3, "status": "draft"},
        "boundary": {"transfer_when": ["需要人工核实个案"], "id": "internal-boundary",
                     "status": "draft", "retrieval": {"enabled": True}},
        "unknown_config": {"value": "internal-only"},
    }
    projected, _ = project_reference({"skill": skill})
    assert projected == {"skill": {
        "description": "演示操作指导",
        "intent": {"include": ["功能入口"], "exclude": ["实时审核结果"]},
        "answer": {"required_fields": ["入口", "关键步骤"], "forbidden": ["编造处理结果"]},
        "boundary": {"transfer_when": ["需要人工核实个案"]},
    }}


@pytest.mark.parametrize(("title", "source", "expected"), [
    ("演示规则", "演示规则", "演示规则"),
    (" 演示规则 ", "演示规则", "演示规则"),
    ("取消订单", "演示交易手册", "取消订单 / 演示交易手册"),
    (None, "演示交易手册", "演示交易手册"),
    ("", "演示交易手册", "演示交易手册"),
    ("取消订单", "  ", "取消订单"),
    ("", None, None),
])
def test_document_title_and_source_are_combined_without_losing_information(title, source, expected):
    document = {"document_id": "demo-doc", "content": "完整演示正文", "title": title, "source": source}
    projected, _ = project_reference({"retrieved_documents": [document]})
    expected_document = {"document_id": "demo-doc", "content": "完整演示正文"}
    if expected is not None:
        expected_document["title"] = expected
    assert projected == {"retrieved_documents": [expected_document]}


@pytest.mark.parametrize("chunk_id", [None, "", "  ", "demo-chunk"])
def test_documents_only_keep_nonempty_chunk_id(chunk_id):
    projected, _ = project_reference({"retrieved_documents": [{
        "document_id": "demo-doc", "chunk_id": chunk_id, "content": "演示正文",
    }]})
    document = {"document_id": "demo-doc", "content": "演示正文"}
    if chunk_id == "demo-chunk":
        document["chunk_id"] = chunk_id
    assert projected == {"retrieved_documents": [document]}


def test_evaluation_drops_old_targets_controls_and_backend_fields_but_keeps_clarification():
    evaluation = {
        "reason": "保留完整校验意见。",
        "clarification_type": "request", "clarification_field": "referent",
        "clarification_reason": "当前用户原话没有指明对象。",
        "clarifying_question": "您说的是哪个功能？", "clarification_history": "asked",
        "clarification_context": [{"source": "current", "quote": "这个不行",
                                   "message_id": "internal-message", "current_question": "旧目标"}],
        "clarification_evidence": [{"document_id": "demo-doc", "chunk_id": "demo-chunk",
                                    "quote": "演示知识原文", "score": 0.8,
                                    "knowledge_id": "internal-knowledge", "backend": "internal"}],
        "decision": "retry", "passed": False, "risk_level": "high", "needs_handoff": True,
        "query": "旧原话", "current_question": "旧问题", "resolved_query": "旧补全问题",
        "status": "internal-status", "unknown": {"value": "internal-unknown"},
    }
    reference = {"current_question": "本轮完整问题", "retry_count": 0, "answer_level": "direct",
                 "is_followup": False, "resolved_query": "本轮补全问题", "answer_evaluation": evaluation}
    projected, _ = project_reference(reference)
    assert projected == {**{key: value for key, value in reference.items() if key != "answer_evaluation"},
        "answer_evaluation": {
            "reason": evaluation["reason"], "clarification_type": "request", "clarification_field": "referent",
            "clarification_reason": evaluation["clarification_reason"],
            "clarifying_question": "您说的是哪个功能？", "clarification_history": "asked",
            "clarification_context": [{"source": "current", "quote": "这个不行"}],
            "clarification_evidence": [{"document_id": "demo-doc", "chunk_id": "demo-chunk",
                                        "quote": "演示知识原文"}],
        },
    }
    assert "旧" not in json.dumps(projected["answer_evaluation"], ensure_ascii=False)
    assert projected["is_followup"] is False and type(projected["retry_count"]) is int


def test_evaluation_supports_context_evidence_and_structured_history_names():
    projected, _ = project_reference({"answer_evaluation": {
        "reason": "演示理由", "field": "has_paid", "clarification_type": "business_condition",
        "clarifying_question": "是否已付款？",
        "context": [{"source": "history", "quote": "尚未付款", "id": "internal-context"}],
        "evidence": [{"document_id": "demo-doc", "quote": "演示条款", "status": "internal-status"}],
        "history": [{"field": "has_paid", "question": "是否已付款？", "answer": False,
                     "asked": True, "answered": True, "value": 0, "id": "internal-history",
                     "query": "旧目标"}],
    }})
    assert projected == {"answer_evaluation": {
        "reason": "演示理由", "field": "has_paid", "clarification_type": "business_condition",
        "clarifying_question": "是否已付款？",
        "context": [{"source": "history", "quote": "尚未付款"}],
        "evidence": [{"document_id": "demo-doc", "quote": "演示条款"}],
        "history": [{"field": "has_paid", "question": "是否已付款？", "answer": False,
                     "asked": True, "answered": True, "value": 0}],
    }}


def test_pruning_is_recursive_keeps_false_zero_and_leaves_other_top_level_fields_exact():
    untouched = {"current_question": "", "retry_count": 0, "answer_level": None, "is_followup": False,
                 "entities": {}, "missing_slots": [], "other": {"empty": None, "values": [False, 0, ""]}}
    reference = {**untouched,
        "active_issue": {"summary": "  ", "entities": {
            "none": None, "empty_text": "", "empty_map": {}, "empty_list": [],
            "nested_empty": {"empty": [None, " ", {}, []]}, "false": False, "zero": 0,
            "values": [None, "", {}, [], False, 0, " 保留原文 "]},
            "clarification_answers": [{"answer": False}, {"value": 0}, {"answer": None}]},
        "skill": {"intent": {"include": []}, "description": ""},
        "retrieved_documents": [{"content": "", "title": None}, {}],
        "answer_evaluation": {"reason": None, "clarification_context": [], "passed": False},
    }
    projected, _ = project_reference(reference)
    assert projected == {**untouched, "active_issue": {
        "entities": {"false": False, "zero": 0, "values": [False, 0, " 保留原文 "]},
        "clarification_answers": [{"answer": False}, {"value": 0}],
    }}
    assert projected["active_issue"]["entities"]["false"] is False
    assert type(projected["active_issue"]["entities"]["zero"]) is int


def test_projection_and_later_mutations_do_not_change_input_in_either_direction():
    reference = {
        "active_issue": {"summary": "演示摘要", "entities": {"order_id": "demo-order"},
                         "known_facts": [{"fact": "演示事实", "value": False}],
                         "clarifications": [{"answer": {"value": 0}}]},
        "skill": {"intent": {"include": ["演示入口"]}},
        "retrieved_documents": [{"document_id": "demo-doc", "content": "演示正文"}],
        "answer_evaluation": {"reason": "演示理由", "clarification_context": [{"source": "current", "quote": "演示"}]},
        "other": {"nested": [False, 0]},
    }
    before = deepcopy(reference)
    projected, stats = project_reference(reference)
    assert reference == before
    assert projected is not reference
    projected["active_issue"]["entities"]["order_id"] = "changed"
    projected["active_issue"]["known_facts"][0]["value"] = True
    projected["active_issue"]["clarifications"][0]["answer"]["value"] = 9
    projected["skill"]["intent"]["include"].append("changed")
    projected["retrieved_documents"][0]["content"] = "changed"
    projected["answer_evaluation"]["clarification_context"][0]["quote"] = "changed"
    projected["other"]["nested"].append("changed")
    stats["active_issue"]["kept_fields"] = -1
    assert reference == before
    second, _ = project_reference(reference)
    second_before = deepcopy(second)
    reference["active_issue"]["entities"]["order_id"] = "input-changed"
    reference["other"]["nested"].append("input-changed")
    assert second == second_before


def test_stats_count_each_object_without_unknown_names_or_values():
    projected, stats = project_reference({
        "active_issue": {"summary": "演示摘要", "private_issue_marker": "private-issue-value"},
        "skill": {"description": "演示技能", "private_skill_marker": "private-skill-value"},
        "retrieved_documents": [{"document_id": "demo-doc", "title": "演示标题", "source": "演示来源",
                                 "content": "演示正文", "private_document_marker": "private-document-value"}],
        "answer_evaluation": {"reason": "演示理由", "private_evaluation_marker": "private-evaluation-value"},
        "other": {"private_top_level_marker": "private-top-level-value"},
    })
    assert stats == {
        "active_issue": {"input_fields": 2, "kept_fields": 1, "excluded_fields": 1, "unknown_fields": 1},
        "skill": {"input_fields": 2, "kept_fields": 1, "excluded_fields": 1, "unknown_fields": 1},
        "retrieved_documents": {"input_fields": 5, "kept_fields": 3, "excluded_fields": 2, "unknown_fields": 1},
        "answer_evaluation": {"input_fields": 2, "kept_fields": 1, "excluded_fields": 1, "unknown_fields": 1},
    }
    assert "private" not in json.dumps(stats)
    assert projected["other"] == {"private_top_level_marker": "private-top-level-value"}


def test_stats_include_nested_fields_pruning_and_unknown_subtrees():
    _, stats = project_reference({"active_issue": {
        "entities": {"order_id": "demo-order", "false": False, "zero": 0, "empty": None},
        "clarifications": [{"field": "has_paid", "answer": False, "id": "private-id"}],
        "backend": {"private_marker": "private-value"},
    }})
    assert stats["active_issue"] == {
        "input_fields": 11, "kept_fields": 7, "excluded_fields": 4, "unknown_fields": 3,
    }
    assert all(type(count) is int for counts in stats.values() for count in counts.values())


@pytest.mark.parametrize("empty", [None, {}, [], "", "  "])
def test_empty_objects_disappear_and_stats_have_only_fixed_object_names(empty):
    projected, stats = project_reference({name: deepcopy(empty) for name in OBJECTS})
    assert projected == {}
    assert set(stats) == set(OBJECTS)
    assert all(count == 0 for counts in stats.values() for count in counts.values())


def test_empty_reference_does_not_gain_objects():
    projected, stats = project_reference({})
    assert projected == {}
    assert set(stats) == set(OBJECTS)
    assert all(count == 0 for counts in stats.values() for count in counts.values())


def test_nested_payloads_cannot_bypass_scalar_or_record_allowlists():
    projected, _ = project_reference({
        "active_issue": {"summary": {"backend": "internal"}},
        "skill": {"description": {"id": "internal"},
                  "answer": {"required_fields": ["演示要求", {"id": "internal", "status": "draft"}]}},
        "retrieved_documents": [{"document_id": "demo-doc", "content": {"backend": "internal"},
                                 "source": {"id": "internal"}}],
        "answer_evaluation": {"reason": "演示理由",
            "clarification_context": [{"source": "current", "quote": {"id": "internal"}}],
            "clarification_evidence": [{"document_id": "demo-doc", "quote": {"id": "internal"}}]},
    })
    assert projected == {
        "skill": {"answer": {"required_fields": ["演示要求"]}},
        "retrieved_documents": [{"document_id": "demo-doc"}],
        "answer_evaluation": {"reason": "演示理由", "clarification_context": [{"source": "current"}],
                              "clarification_evidence": [{"document_id": "demo-doc"}]},
    }
