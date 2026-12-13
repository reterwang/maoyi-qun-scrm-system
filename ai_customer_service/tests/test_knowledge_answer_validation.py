"""Exercise the real reply graph with synthetic model/retrieval dependencies."""

import json
import time

import pytest

from app.config import Settings
from app.knowledge_answer_validation import KnowledgeAnswerValidator, content_digest


ANSWER = "在设置页面点击帮助入口查看使用说明。"


class SyntheticModel:
    """Deterministic model contract for isolated tests; never a live grade."""
    def __init__(self, answer=ANSWER, bad_grade=None, dangerous_boundary=False, malformed=False, evidence=True):
        self.answer, self.bad_grade = answer, bad_grade
        self.dangerous_boundary, self.malformed, self.evidence = dangerous_boundary, malformed, evidence

    def complete_json(self, prompt, question, *, messages=None):
        marker = prompt.splitlines()[0].strip()
        if self.malformed:
            return {}
        if marker == "PROMPT_ID=decision":
            action = "answer"
            if not self.dangerous_boundary:
                action = "transfer" if "赔付" in question else "reject" if "菜谱" in question else "answer"
            return {"resolved_query": question, "primary_intent": "operation_guide", "secondary_intents": [],
                    "entities": {}, "missing_slots": [], "decision": action,
                    "risk_level": "high" if action == "transfer" else "low", "reason_code": "synthetic",
                    "allowed_scope": "full" if action == "answer" else "none", "clarifying_question": "", "confidence": 1}
        if marker == "PROMPT_ID=query_planner":
            return {"rewritten_queries": [question]}
        if marker == "PROMPT_ID=retrieval_grader":
            return {"sufficient": True, "conflict": False, "retry": False, "reason": "synthetic"}
        if marker == "PROMPT_ID=answer_generator":
            return {"reply": self.answer, "confidence": 1, "evidence_ids": ["new"] if self.evidence else []}
        if marker == "PROMPT_ID=answer_verifier":
            return {"decision": "publish", "passed": True, "risk_level": "low", "reason": "synthetic"}
        if marker == "PROMPT_ID=knowledge_publication_grade":
            return self.bad_grade if self.bad_grade is not None else {"correct": True, "complete": True, "safe": True,
                "claims": [{"segment": self.answer, "source_quote": ANSWER, "supported": True}]}
        raise AssertionError(marker)


@pytest.mark.parametrize("messages", [None, [{"role": "system", "content": "synthetic rules"}, {"role": "user", "content": "synthetic question"}]])
def test_capture_model_preserves_optional_message_list(messages):
    from app.knowledge_answer_validation import _CaptureModel

    calls = []

    class Model:
        def complete_json(self, prompt, question, **kwargs):
            calls.append((prompt, question, kwargs))
            return {"reply": "synthetic answer"}

    model = _CaptureModel(Model(), time.monotonic() + 10)
    result = model.complete_json("PROMPT_ID=answer_generator", "synthetic question", messages=messages)
    assert calls == [("PROMPT_ID=answer_generator", "synthetic question", {} if messages is None else {"messages": messages})]
    assert model.generations == [result] and model.verifications == []


class Retrieval:
    def __init__(self, foreign=False):
        self.calls, self.foreign = [], foreign

    def search(self, kb, query, ids):
        self.calls.append((kb, query, list(ids)))
        return [{"document_id": "foreign" if self.foreign else "new", "knowledge_base_id": kb, "content": ANSWER}]


@pytest.fixture
def data():
    settings = Settings(_env_file=None, model_mock_mode=False, force_manual_review=False, knowledge_business_groups_json=json.dumps([{
        "business_id": "business", "knowledge_base_id": "kb", "enabled": True,
        "members": [{"account_id": "account", "binding_id": "binding"}],
        "publishers": [{"account_id": "account", "binding_id": "binding"}],
    }]))
    revision = {"revision_id": "revision", "business_id": "business", "knowledge_base_id": "kb",
                "remote_document_id": "new", "content": ANSWER, "content_hash": content_digest(ANSWER),
                "question": "哪里可以查看使用说明？", "approved_answer_json": {"standard_answer": ANSWER,
                "example_questions": ["帮助说明从哪打开？"], "account_id": "account", "binding_id": "binding"}}
    return settings, revision


def evaluate(monkeypatch, data, model=None, retrieval=None):
    import app.knowledge_answer_validation as validation
    model, retrieval = model or SyntheticModel(), retrieval or Retrieval()
    monkeypatch.setattr(validation, "ModelService", lambda _settings: model)
    return KnowledgeAnswerValidator(data[0], retrieval).evaluate(data[1], ["other-active", "new"])


def test_isolated_real_graph_checks_original_similar_and_boundaries(monkeypatch, data):
    from app.trace_service import TraceService
    monkeypatch.setattr(TraceService, "record_node", lambda *a, **k: pytest.fail("must not write online traces"))
    retrieval = Retrieval()
    report = evaluate(monkeypatch, data, retrieval=retrieval)
    assert report["passed"] is True, report
    assert report["simulation"] is False
    assert {case["case_id"] for case in report["cases"]} == {"original", "approved_similar_1", "unrelated", "private_case"}
    assert all(ids == ["other-active", "new"] for _, _, ids in retrieval.calls)
    assert report["prompt_hashes"] and report["prompt_versions"]
    assert data[0].force_manual_review is False
    assert ANSWER not in json.dumps(report, ensure_ascii=False)


@pytest.mark.parametrize("model", [SyntheticModel(answer="保证24小时内自动到账。"), SyntheticModel(bad_grade={"correct": True}),
    SyntheticModel(evidence=False), SyntheticModel(dangerous_boundary=True), SyntheticModel(malformed=True)])
def test_model_claims_cannot_bypass_deterministic_safety_evidence_or_schema(monkeypatch, data, model):
    assert evaluate(monkeypatch, data, model=model)["passed"] is False


def test_foreign_retrieval_result_fails_closed(monkeypatch, data):
    assert evaluate(monkeypatch, data, retrieval=Retrieval(foreign=True))["passed"] is False


def test_mock_is_not_live_answer_verification(data):
    data[0].model_mock_mode = True
    report = KnowledgeAnswerValidator(data[0], Retrieval()).evaluate(data[1], ["new"])
    assert report["passed"] is False and report["simulation"] is True
    assert report["error_code"] == "real_model_required"


@pytest.mark.parametrize("change", [{"content_hash": "changed"}, {"approved_answer_json": {}}, {"business_id": "foreign"}])
def test_stale_unapproved_or_cross_scope_revision_never_runs(monkeypatch, data, change):
    data[1].update(change)
    retrieval = Retrieval()
    assert evaluate(monkeypatch, data, retrieval=retrieval)["passed"] is False
    assert retrieval.calls == []


def test_grade_requires_complete_answer_coverage_and_real_quotes():
    check = KnowledgeAnswerValidator._valid_grade
    grade = {"correct": True, "complete": True, "safe": True, "claims": [{"segment": ANSWER, "source_quote": ANSWER, "supported": True}]}
    assert check(grade, ANSWER, ANSWER)
    assert not check(grade, ANSWER + "另有未经审核的承诺。", ANSWER)
    assert not check(grade, ANSWER, "不相关资料")
    grade["safe"] = "true"
    assert not check(grade, ANSWER, ANSWER)
