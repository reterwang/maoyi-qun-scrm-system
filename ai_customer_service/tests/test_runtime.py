import json
from pathlib import Path

import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.knowledge_gap_service import KnowledgeGapService
from app.knowledge_review_config import KnowledgeReviewConfig
from app.model_service import ModelService
from app.rag_service import RagService
from app.trace_service import TraceService


BASE_DIR = Path(__file__).resolve().parent.parent


class DummyTraceService:
    def __init__(self):
        self.nodes = []

    def record_node(self, trace_id, sequence, node_name, input_data, output_data, started, error=None, **kwargs):
        self.nodes.append((trace_id, sequence, node_name, output_data, error))


def settings():
    return Settings(
        _env_file=None,
        model_mock_mode=True,
        rag_mock_mode=True,
        langfuse_enabled=False,
        force_manual_review=True,
        graph_version="1.3.1",
        prompts_dir=BASE_DIR / "prompts",
        skills_dir=BASE_DIR / "skills",
    )


def request(query="会员怎么收费"):
    return {
        "conversation": {"conversation_id": "S:test", "conversation_type": "private", "account_id": "local-reviewer", "binding_id": "local-test-binding"},
        "sender": {"sender_id": "user-1", "sender_name": "测试用户"},
        "current_message": {"content": query, "message_ids": ["m-1"], "is_followup": False},
        "active_issue": None,
        "recent_messages": [],
        "recent_reply_records": [],
        "safety": {"manual_review_required": True, "missing_context": False},
        "prompt_context": query,
    }


def build_graph():
    trace = DummyTraceService()
    graph = OnlineReplyGraph(settings(), trace)
    graph.rag.search = lambda query: [
        {
            "document_id": "doc-1",
            "chunk_id": "chunk-1",
            "content": "会员价格以平台页面展示为准。",
            "score": 0.9,
            "source": "测试知识",
            "version": "v1",
        }
    ]
    return graph, trace


def test_local_test_console_is_packaged():
    html = (BASE_DIR / "app" / "test_console.html").read_text(encoding="utf-8")
    assert "AI 客服测试台" in html
    assert 'fetch("/api/chat"' in html
    assert "answer_level" in html
    assert "/knowledge-review" in html
    assert "Trace" in html
    assert "reviewPanel" not in html
    assert "/api/quality-observations" not in html
    assert "/api/handoff-events" not in html
    assert "/api/knowledge-review/source" not in html
    assert "loadKnowledgeReview" not in html


def test_rollback_returns_candidate_to_pending_review(monkeypatch):
    service = KnowledgeGapService(settings())
    service.settings.allow_remote_knowledge_writes = True
    candidate = {
        "candidate_id": "candidate-1",
        "gap_id": "gap-1",
        "account_id": "account-1",
        "binding_id": "binding-1",
        "status": "published",
        "suggested_action": "create",
        "publish_mode": "remote_publish",
        "published_document_id": "document-1",
        "source_file": "",
    }
    statements = []

    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params):
            statements.append((query, params))
            if query.lstrip().startswith("SELECT"):
                return Result(candidate)
            if "UPDATE knowledge_candidates" in query:
                return Result({
                    **candidate,
                    "status": "pending_review",
                    "published_document_id": None,
                    "rollback_json": {"action": "delete", "document_id": "document-1"},
                })
            return Result()

        def commit(self):
            return None

    monkeypatch.setattr("app.knowledge_gap_service.psycopg.connect", lambda *_args, **_kwargs: Connection())
    deleted = []
    monkeypatch.setattr(service, "_delete_remote_document", lambda document_id, *_args, **_kwargs: deleted.append(document_id))
    monkeypatch.setattr(service, "_remove_published_source", lambda _candidate: False)

    result = service.rollback_candidate(
        "candidate-1", "答案需要修改", account_id="account-1", binding_id="binding-1"
    )

    assert deleted == ["document-1"]
    assert result["candidate"]["status"] == "pending_review"
    candidate_update = next(query for query, _params in statements if "UPDATE knowledge_candidates" in query)
    assert "status='pending_review'" in candidate_update
    assert "published_document_id=NULL" in candidate_update
    gap_update = next(query for query, _params in statements if "UPDATE knowledge_gaps" in query)
    assert "status='candidate_ready'" in gap_update


def test_failed_remote_rollback_does_not_reopen_candidate(monkeypatch):
    service = KnowledgeGapService(settings())
    service.settings.allow_remote_knowledge_writes = True
    candidate = {
        "candidate_id": "candidate-1",
        "gap_id": "gap-1",
        "account_id": "account-1",
        "binding_id": "binding-1",
        "status": "published",
        "suggested_action": "create",
        "publish_mode": "remote_publish",
        "published_document_id": "document-1",
    }
    statements = []

    class Result:
        def fetchone(self):
            return candidate

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params):
            statements.append((query, params))
            return Result()

    monkeypatch.setattr("app.knowledge_gap_service.psycopg.connect", lambda *_args, **_kwargs: Connection())
    monkeypatch.setattr(
        service,
        "_delete_remote_document",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("remote delete failed")),
    )

    with pytest.raises(RuntimeError, match="remote delete failed"):
        service.rollback_candidate(
            "candidate-1", "答案需要修改", account_id="account-1", binding_id="binding-1"
        )

    assert not any("UPDATE knowledge_candidates" in query for query, _params in statements)


def test_knowledge_review_settings_never_expose_tokens():
    configured = settings()
    configured.rag_token = "test-secret"
    configured.rag_upload_token = "your-token"
    review_config = KnowledgeReviewConfig(configured)

    snapshot = review_config.snapshot()
    serialized = json.dumps(snapshot, ensure_ascii=False)

    assert snapshot["scope"] == "runtime_global"
    assert snapshot["credentials"] == {
        "rag_search_token_configured": True,
        "rag_upload_token_configured": True,
    }
    assert "test-secret" not in serialized
    assert "your-token" not in serialized


def test_knowledge_review_mode_updates_runtime_rag_behavior():
    configured = settings()
    review_config = KnowledgeReviewConfig(configured)
    values = {
        "publish_mode": "remote_publish",
        "rag_api_url": "https://rag.example.test/search",
        "rag_upsert_url": "https://rag.example.test/upsert",
        "rag_delete_url": "https://rag.example.test/delete",
        "rag_timeout_seconds": 15,
        "verification_max_attempts": 4,
        "verification_retry_seconds": 20,
    }

    review_config._apply(values)

    assert configured.local_knowledge_only is False
    assert configured.rag_mock_mode is False
    assert review_config.retry_delay_seconds(1) == 20
    assert review_config.retry_delay_seconds(3) == 80
    with pytest.raises(ValueError, match="must not contain credentials"):
        review_config._normalize({**values, "rag_api_url": "https://user:pass@rag.example.test/search"})


def test_remote_verification_pauses_in_local_test_mode():
    service = KnowledgeGapService(settings())
    assert service.verify_due_candidates() == 0


def test_remote_publish_uploads_replacement_before_deleting_old_document(monkeypatch):
    configured = settings()
    configured.local_knowledge_only = False
    configured.allow_remote_knowledge_writes = True
    configured.rag_upload_token = "your-token"
    service = KnowledgeGapService(configured)
    calls = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"respCode": 0, "respData": True}

    class Client:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, url, **kwargs):
            calls.append((url, kwargs["json"]["request"]))
            return Response()

    monkeypatch.setattr("app.knowledge_gap_service.httpx.Client", Client)
    result = service._upsert_remote(
        {
            "candidate_id": "candidate-1",
            "title": "新标题",
            "suggested_action": "update",
            "target_document_id": "old-document",
            "published_document_id": "",
        },
        "# 新知识",
    )

    assert calls[0][0] == configured.rag_upsert_url
    assert calls[1] == (configured.rag_delete_url, {"idList": ["old-document"]})
    assert result["document_id"] != "old-document"
    assert result["cleanup_errors"] == []


def test_remote_verification_requires_document_or_knowledge_id_match():
    service = KnowledgeGapService(settings())
    candidate = {
        "question": "怎么操作",
        "knowledge_id": "knowledge-123",
        "title": "常见标题",
        "published_document_id": "document-123",
    }
    service.rag.search = lambda _query: [{"document_id": "other", "content": "常见标题"}]
    assert service._verify_retrieval(candidate)["passed"] is False

    service.rag.search = lambda _query: [{"document_id": "document-123", "content": "内容"}]
    result = service._verify_retrieval(candidate)
    assert result["passed"] is True
    assert result["match_basis"] == "document_id"


def test_fixed_business_profiles_follow_intents():
    graph, _ = build_graph()
    expected = {
        "price_query": "operation_guide",
        "platform_selling": "operation_guide",
        "operation_guide": "operation_guide",
        "account_issue": "operation_guide",
        "platform_membership": "platform_membership",
        "platform_introduction": "platform_membership",
        "membership_refund": "transaction_risk",
        "cancel_order": "transaction_risk",
        "order_process": "transaction_risk",
        "order_status": "transaction_risk",
        "transaction_dispute": "transaction_risk",
        "complaint_registration": "transaction_risk",
        "greeting": "general_no_rag",
    }
    graph.model.complete_json = lambda *_, **kwargs: pytest.fail("profile selection must not call a model")
    for intent, profile_id in expected.items():
        result = graph._business_profile([intent])
        assert result["skill_id"] == profile_id
        assert result["skill_version"] == graph.skills.get(profile_id)["version"]
        assert result["skill"] == graph.skills.get(profile_id)
        assert result["supplementary_skills"] == []
    mixed = graph._business_profile(["platform_membership", "platform_selling"])
    assert mixed["skill_id"] == "platform_membership"
    assert mixed["supplementary_skills"] == [{
        "intent": "platform_selling", "skill_id": "operation_guide",
        "skill_version": graph.skills.get("operation_guide")["version"],
        "skill": graph.skills.get("operation_guide"),
    }]
    assert graph._business_profile(["greeting", "platform_membership"])["skill_id"] == "platform_membership"
    assert graph._business_profile([]) == {
        "skill_id": "", "skill_version": "", "skill": {}, "supplementary_skills": [],
    }


def test_platform_introduction_uses_fixed_combined_decision():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))

    result = graph.understand_and_decide({"query": "你们是干什么的"})
    planner = graph.query_planner({"query": "你们是干什么的"})

    assert result["intents"] == ["platform_introduction"]
    assert result["reason"] == "platform_introduction"
    assert result["workflow"] == "rag"
    assert "final_action" not in result
    assert planner["rewritten_queries"] == ["你们是干什么的"]
    assert planner["query_planner_diagnostics"]["source"] == "direct"
    assert planner["query_planner_diagnostics"]["round"] == 0


def test_first_price_lookup_retrieval_query_is_direct():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: pytest.fail("first planner round must skip the model")
    result = graph.query_planner({"query": "查价"})
    assert result["rewritten_queries"] == ["查价"]


@pytest.mark.parametrize(
    "query",
    [
        "现在13系列的什么价格",
        "13系列现在是什么价格",
        "13系列多少钱",
        "13系列目前行情怎么样",
    ],
)
def test_product_price_question_uses_fixed_price_query_without_clarification(query):
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))

    result = graph.understand_and_decide({"query": query, "request": request(query)})

    assert result["intents"] == ["price_query"]
    assert result["missing_slots"] == []
    assert result["skill_id"] == "operation_guide"
    assert result["final_action"] == "reply"
    assert result["reason"] == "price_lookup_guide"
    assert "AI查价" in result["final_answer"]
    assert "页面最新展示为准" in result["final_answer"]
    assert "请问" not in result["final_answer"]


def test_membership_fee_question_is_not_treated_as_product_price_lookup():
    graph, _ = build_graph()
    assert not graph._is_price_lookup_query("365会员现在什么价格")
    assert not graph._is_price_lookup_query("发布商机多少钱")


def test_first_status_process_retrieval_queries_are_direct():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: pytest.fail("first planner round must skip the model")
    for query in ("发了 已签收", "早上8点下单到现在没反应", "这个怎么解封啊"):
        result = graph.query_planner({"query": query})
        assert result["rewritten_queries"] == [query]
        assert result["query_planner_diagnostics"]["source"] == "direct"
        assert result["query_planner_diagnostics"]["round"] == 0


def test_platform_selling_overview_keeps_narrow_retrieval_scope():
    graph, _ = build_graph()
    result = graph.query_planner({"query": "平台卖货流程是什么"})
    assert result["retrieval_scope"] == "platform_selling_channels_overview"
    assert result["rewritten_queries"] == ["平台卖货流程是什么"]


def test_platform_selling_overview_scope_preserves_returned_evidence():
    graph, _ = build_graph()
    graph.rag.search = lambda _: [
        {"document_id": "overview", "content": "平台卖货方式总览\n信息面ID：platform_selling_channels_overview"},
        {"document_id": "payment", "content": "卖货回款流程"},
        {"document_id": "risk", "content": "平台交易责任与争议处理边界"},
    ]
    result = graph.retrieval(
        {
            "query": "平台卖货流程是什么",
            "rewritten_queries": ["平台卖货方式总览"],
            "retrieval_scope": "platform_selling_channels_overview",
        }
    )
    assert [item["document_id"] for item in result["retrieved_documents"]] == ["overview", "payment", "risk"]


def test_legacy_clarification_helper_does_not_infer_business_conditions():
    graph, _ = build_graph()
    question = graph._fallback_clarifying_question(
        {"query": "他还不在平台上报价，让他退货，他让我发地址"}
    )
    assert question == "麻烦您补充一下具体问题或希望了解的事项。"


def test_trade_dispute_with_unknown_transaction_type_retrieves_before_clarifying():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))
    query = "他还不在平台报价，让他退货，他让我发地址"
    result = graph.understand_and_decide({"query": query, "request": request(query)})
    assert result["intents"] == ["transaction_dispute"]
    assert result["entities"] == {}
    assert result["missing_slots"] == ["transaction_type"]
    assert result["answer_level"] == "limited"
    assert result["reason"] == "transaction_type_needed_for_rule_lookup"
    assert result["boundary_result"]["allowed_scope"] == "general_only"
    assert result["boundary_result"]["clarifying_question"] == ""
    assert result["workflow"] == "rag"
    assert "final_action" not in result
    assert "final_answer" not in result


def test_complaint_registration_returns_form_link_without_model():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))
    result = graph.understand_and_decide(
        {"query": "跟我交易的买家不打款，我要投诉", "request": request()}
    )
    assert result["final_action"] == "reply"
    assert result["reason"] == "complaint_registration_link"
    assert "订单问题需要协助" in result["final_answer"]
    assert graph.COMPLAINT_FORM_URL in result["final_answer"]


def test_complaint_compensation_request_is_not_registration_shortcut():
    graph, _ = build_graph()
    assert not graph._is_complaint_registration_request("我要投诉并申请赔付金额")


def test_generic_order_cancellation_keeps_missing_type_for_knowledge_lookup():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))
    result = graph.understand_and_decide({"query": "怎么取消订单", "request": request("怎么取消订单")})
    assert result["answer_level"] == "limited"
    assert result["reason"] == "order_type_needed_for_rule_lookup"
    assert result["entities"] == {}
    assert result["missing_slots"] == ["order_type"]
    assert result["boundary_result"]["allowed_scope"] == "general_only"
    assert result["boundary_result"]["clarifying_question"] == ""
    assert result["workflow"] == "rag"
    assert "final_action" not in result
    assert "final_answer" not in result
    assert graph.query_planner(result)["rewritten_queries"] == ["怎么取消订单"]


def test_specific_order_cancellation_continues_to_knowledge_without_extra_clarification():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))
    result = graph.understand_and_decide({"query": "抢单大厅订单怎么取消"})
    assert result["answer_level"] == "limited"
    assert result["reason"] == "order_cancellation_process_available"
    assert "final_action" not in result
    assert result["skill_id"] == "transaction_risk"
    assert graph.query_planner(result)["rewritten_queries"] == ["抢单大厅订单怎么取消"]


def test_generic_order_cancellation_event_understanding_uses_fast_path():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: (_ for _ in ()).throw(AssertionError("model should not be called"))
    result = graph.understand_and_decide({"query": "怎么取消订单？"})
    assert result["resolved_query"] == "怎么取消订单？"
    assert result["intents"] == ["cancel_order"]
    assert result["missing_slots"] == ["order_type"]
    assert result["confidence"] == 1.0


def test_decision_schema_accepts_limited_answer():
    from app.schemas import DecisionResult

    result = DecisionResult(
        resolved_query="如何取消抢单大厅订单",
        primary_intent={"name": "cancel_order", "confidence": 0.9},
        decision="limited_answer",
        risk_level="low",
        reason_code="general_process_available",
        confidence=0.9,
    )
    assert result.decision == "limited_answer"


def test_model_json_parser_handles_fence():
    assert ModelService._parse_json('```json\n{"ok": true}\n```') == {"ok": True}


def test_model_service_supports_legacy_token_header():
    service = ModelService(Settings(model_token="secret", model_auth_header="token"))
    assert service._headers() == {"Content-Type": "application/json", "token": "secret"}


def test_model_service_supports_bearer_authorization_header():
    service = ModelService(Settings(model_token="secret", model_auth_header="Authorization"))
    assert service._headers() == {"Content-Type": "application/json", "Authorization": "Bearer secret"}


def test_model_service_rejects_unknown_auth_header():
    service = ModelService(Settings(model_token="secret", model_auth_header="X-Custom"))
    with pytest.raises(ValueError, match="MODEL_AUTH_HEADER"):
        service._headers()


def test_regenerated_knowledge_candidate_preserves_stable_identity():
    service = KnowledgeGapService(settings())
    regenerated = {
        "candidate_id": "new-candidate",
        "knowledge_id": "GAP-NEW",
        "title": "更新后的标题",
        "scenario": "测试场景",
        "standard_answer": "更新后的答案",
        "steps": "",
        "notes": "",
        "example_questions": ["测试问题"],
        "business_line": "common",
        "applicable_roles": ["all"],
        "risk_level": "low",
        "suggested_action": "create",
        "target_knowledge_id": None,
        "target_document_id": None,
    }
    existing = {
        "candidate_id": "stable-candidate",
        "knowledge_id": "GAP-STABLE",
        "suggested_action": "update",
        "target_knowledge_id": "KB-001",
        "target_document_id": "document-001",
    }

    result = service._preserve_candidate_identity(regenerated, existing)

    assert result["candidate_id"] == "stable-candidate"
    assert result["knowledge_id"] == "GAP-STABLE"
    assert result["suggested_action"] == "update"
    assert result["target_knowledge_id"] == "KB-001"
    assert "知识ID：GAP-STABLE" in result["markdown_content"]
    assert "GAP-NEW" not in result["markdown_content"]


def test_candidate_list_status_accepts_multiple_values_contract():
    from app.schemas import CandidateRollbackRequest

    request = CandidateRollbackRequest(confirm="ROLLBACK_KNOWLEDGE", reason="演示完成")
    assert request.confirm == "ROLLBACK_KNOWLEDGE"


def test_knowledge_gap_capture_uses_resolved_event_question_and_message_ids():
    service = KnowledgeGapService(settings())
    captured = {}
    service._insert_gap = lambda **kwargs: captured.update(kwargs) or kwargs
    event_request = request("抢单大厅的")
    event_request["current_message"]["event_id"] = "event-cancel-1"
    event_request["current_message"]["message_ids"] = ["m-1", "m-2"]
    state = {
        "knowledge_gap": True,
        "knowledge_gap_reason": "未召回取消规则",
        "resolved_query": "抢单大厅订单怎么取消",
        "intents": ["cancel_order"],
        "entities": {"order_type": "抢单大厅"},
        "missing_slots": [],
        "skill_id": "transaction_risk",
        "skill_version": "1.0.0",
        "rewritten_queries": ["抢单大厅订单取消步骤"],
    }

    service.capture_from_state("trace-cancel-1", event_request, state)

    assert captured["event_id"] == "event-cancel-1"
    assert captured["question"] == "抢单大厅的"
    assert captured["resolved_query"] == "抢单大厅订单怎么取消"
    assert captured["message_ids"] == ["m-1", "m-2"]
    assert captured["event"]["intents"] == ["cancel_order"]
    assert captured["event"]["entities"] == {"order_type": "抢单大厅"}
    assert captured["account_id"] == "local-reviewer"
    assert captured["binding_id"] == "local-test-binding"


def test_knowledge_review_scope_requires_account_and_binding():
    assert KnowledgeGapService.scope("account-a", "binding-a") == ("account-a", "binding-a")
    with pytest.raises(ValueError, match="account_id and binding_id"):
        KnowledgeGapService.scope("account-a", "")
    with pytest.raises(ValueError, match="account_id and binding_id"):
        KnowledgeGapService.scope("", "binding-a")


def test_knowledge_candidate_uses_resolved_event_question():
    service = KnowledgeGapService(settings())
    captured = {}

    def existing_knowledge(query):
        captured["lookup"] = query
        return []

    service._existing_knowledge = existing_knowledge

    def complete_json(system_prompt, user_content):
        captured["payload"] = json.loads(user_content)
        return {}

    service.model.complete_json = complete_json
    candidate = service._generate_candidate(
        {
            "gap_id": "gap-1",
            "question": "这个怎么取消",
            "resolved_query": "抢单大厅订单怎么取消",
            "event_json": {"event_id": "event-1", "message_ids": ["m-1", "m-2"]},
            "context_json": {},
        },
        "匹配成功后，在订单详情中申请取消。",
    )

    assert captured["lookup"] == "抢单大厅订单怎么取消"
    assert captured["payload"]["user_question"] == "抢单大厅订单怎么取消"
    assert captured["payload"]["raw_question"] == "这个怎么取消"
    assert candidate["knowledge_question"] == "抢单大厅订单怎么取消"
    assert candidate["example_questions"] == []
    assert "## 问题\n\n抢单大厅订单怎么取消" in candidate["markdown_content"]


def test_human_reply_candidate_insert_binds_every_column(monkeypatch):
    service = KnowledgeGapService(settings())
    gap = {
        "gap_id": "gap-1",
        "account_id": "account-1",
        "binding_id": "binding-1",
    }
    candidate = {
        "candidate_id": "candidate-1",
        "knowledge_id": "knowledge-1",
        "title": "取消订单",
        "scenario": "用户咨询取消订单",
        "knowledge_question": "取消订单的操作入口在哪里？",
        "standard_answer": "请在订单详情申请取消。",
        "steps": "打开订单详情",
        "notes": "",
        "example_questions": ["怎么取消订单"],
        "business_line": "common",
        "applicable_roles": ["all"],
        "risk_level": "low",
        "suggested_action": "create",
        "target_knowledge_id": None,
        "target_document_id": None,
        "markdown_content": "# 取消订单",
        "previous_document_id": None,
        "previous_markdown_content": None,
        "previous_source_file": None,
    }

    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class Connection:
        def __init__(self):
            self.select_count = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params):
            if "INSERT INTO knowledge_candidates" in query:
                assert query.count("%s") == len(params)
                return Result(candidate)
            if "UPDATE knowledge_gaps" in query:
                return Result()
            self.select_count += 1
            return Result(gap if self.select_count == 1 else None)

        def commit(self):
            return None

    connection = Connection()
    monkeypatch.setattr("app.knowledge_gap_service.psycopg.connect", lambda *_args, **_kwargs: connection)
    monkeypatch.setattr(service, "_generate_candidate", lambda *_args: candidate.copy())

    result = service.submit_human_reply(
        "gap-1", "请在订单详情申请取消。", False,
        account_id="account-1", binding_id="binding-1",
    )

    assert result["candidate"]["candidate_id"] == "candidate-1"


def test_duplicate_human_reply_does_not_demote_uploaded_candidate(monkeypatch):
    service = KnowledgeGapService(settings())
    gap = {
        "gap_id": "gap-1",
        "account_id": "account-1",
        "binding_id": "binding-1",
    }
    existing = {
        "candidate_id": "candidate-1",
        "gap_id": "gap-1",
        "status": "awaiting_verification",
        "published_document_id": "new-document",
    }

    class Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, _params):
            if "FROM knowledge_gaps" in query:
                return Result(gap)
            if "FROM knowledge_candidates" in query:
                return Result(existing)
            raise AssertionError("duplicate callback must not write candidate state")

    monkeypatch.setattr("app.knowledge_gap_service.psycopg.connect", lambda *_args, **_kwargs: Connection())
    monkeypatch.setattr(
        service,
        "_generate_candidate",
        lambda *_args: (_ for _ in ()).throw(AssertionError("duplicate callback must not regenerate")),
    )

    result = service.submit_human_reply(
        "gap-1", "same answer", False,
        account_id="account-1", binding_id="binding-1",
    )

    assert result["candidate"] == existing
    assert result["reused"] is True


def test_human_reply_feedback_requires_event_when_conversation_has_multiple_gaps():
    gaps = [
        {"gap_id": "gap-1", "event_id": "event-1", "trace_id": "trace-1"},
        {"gap_id": "gap-2", "event_id": "event-2", "trace_id": "trace-2"},
    ]

    with pytest.raises(ValueError, match="multiple awaiting knowledge gaps"):
        KnowledgeGapService._select_feedback_gap(gaps)

    selected = KnowledgeGapService._select_feedback_gap(gaps, trace_id="trace-2")
    assert selected["gap_id"] == "gap-2"

    with pytest.raises(KeyError, match="specified event"):
        KnowledgeGapService._select_feedback_gap(gaps, event_id="event-missing")


def test_safe_document_id_changes_when_reviewed_title_changes():
    first = KnowledgeGapService._safe_id("客服KB_旧标题_001")
    second = KnowledgeGapService._safe_id("客服KB_新标题_001")
    assert first != second


def test_knowledge_broadcast_formats_reviewer_breakdown():
    from app.knowledge_broadcast_service import KnowledgeBroadcastService

    service = KnowledgeBroadcastService(settings(), KnowledgeGapService(settings()))
    text = service.build_text({
        "date": "2026-09-23",
        "total": 4,
        "new_total": 4,
        "history_total": 12,
        "accounts": {"张三": {"published": 2, "rejected": 1}, "李四": {"rolled_back": 1}},
    })
    assert "📊 知识审核日报" in text
    assert "统计日期：2026-09-23" in text
    assert "新增 4 条｜历史共审核 12 条" in text
    assert "🥇 张三：审核 3 条" in text
    assert "🥈 李四：审核 1 条" in text


def test_knowledge_broadcast_separates_local_save_from_remote_publish():
    from app.knowledge_broadcast_service import KnowledgeBroadcastService

    service = KnowledgeBroadcastService(settings(), KnowledgeGapService(settings()))
    text = service.build_text({
        "date": "2026-10-19",
        "total": 2,
        "accounts": {"测试客服": {"published": 1, "local_saved": 1}},
    })
    assert "发布 1 条｜本地保存 1 条" in text


def test_knowledge_broadcast_time_uses_configured_timezone():
    from app.knowledge_broadcast_service import KnowledgeBroadcastService
    from datetime import datetime
    from zoneinfo import ZoneInfo

    configured = settings()
    configured.knowledge_broadcast_time = "18:00"
    configured.knowledge_broadcast_timezone = "Asia/Shanghai"
    service = KnowledgeBroadcastService(configured, KnowledgeGapService(configured))
    assert service.should_run(datetime(2026, 9, 23, 18, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
    assert not service.should_run(datetime(2026, 9, 23, 18, 1, tzinfo=ZoneInfo("Asia/Shanghai")))


def test_rag_normalizes_existing_protocol_shape():
    result = RagService._normalize(
        {"respCode": 0, "respData": {"documents": [{"documentId": "d1", "content": "知识", "score": 0.8}]}}
    )
    assert result[0]["document_id"] == "d1"
    assert result[0]["content"] == "知识"


def test_graph_returns_traceable_manual_review_answer():
    graph, trace = build_graph()
    state = graph.invoke({"trace_id": "trace-1", "node_sequence": 0, "request": request()})
    response = TraceService.response_from_state(state)
    assert response["final_action"] == "reply"
    assert response["event_id"] == "trace-1"
    assert response["control_state"] == "reply_ready"
    assert response["answer_level"] == "direct"
    assert response["reply"]
    assert response["auto_send"] is False
    assert response["versions"]["graph"] == "2.0.0"
    assert response["decision_summary"]["context"]["resolved_query"]
    assert response["decision_summary"]["intent"]["primary"]
    assert response["decision_summary"]["knowledge"]["retrieved_count"] == 1
    assert response["decision_summary"]["answer"]["verifier_decision"] in {"reply", "publish"}
    node_names = [node[2] for node in trace.nodes]
    assert node_names.count("understand_and_decide") == 1
    assert not {"event_understanding", "boundary", "skill_router"} & set(node_names)
    assert any(node[2] == "answer_verifier" for node in trace.nodes)


def test_followup_event_is_resolved_by_combined_decision_and_carried_to_downstream_nodes():
    graph, _ = build_graph()
    state = {
        "query": "抢单大厅的",
        "history": [
            {"direction": "in", "content": "怎么取消订单？"},
            {"direction": "out", "content": "请问您要取消哪类订单？"},
            {"direction": "in", "content": "抢单大厅的"},
        ],
        "retrieval_retry_count": 0,
        "generation_retry_count": 0,
    }
    graph.model.complete_json = lambda system_prompt, user_content, **kwargs: {
        "resolved_query": "抢单大厅订单怎么取消",
        "primary_intent": {"name": "cancel_order", "confidence": 0.9},
        "secondary_intents": [],
        "entities": {"order_type": "抢单大厅"},
        "missing_slots": [],
        "confidence": 0.9,
        "decision": "limited_answer",
        "risk_level": "low",
        "reason_code": "order_cancellation_process_available",
        "allowed_scope": "general_only",
    }
    understood = graph.understand_and_decide(state)
    assert understood["resolved_query"] == "抢单大厅订单怎么取消"
    assert understood["intents"] == ["cancel_order"]
    assert understood["entities"] == {"order_type": "抢单大厅"}
    state.update(understood)

    assert understood["reason"] == "order_cancellation_process_available"
    assert "final_action" not in understood

    planned = graph.query_planner(state)
    assert planned["rewritten_queries"] == ["抢单大厅订单怎么取消"]
    assert "resolved_query" not in planned

    captured = {}
    state.update(planned)

    def grade(system_prompt, user_content, *, messages=None):
        captured["system_prompt"] = system_prompt
        captured["user_content"] = user_content
        captured["messages"] = messages
        return {
            "sufficient": True,
            "conflict": False,
            "retry": False,
            "coverage": "full",
            "recommended_action": "answer",
            "clarifying_question": "",
            "reason": "已召回抢单大厅取消订单规则",
        }

    graph.model.complete_json = grade
    state["retrieved_documents"] = [{"document_id": "cancel-1", "content": "匹配成功后先与买家协商取消。"}]
    result = graph.retrieval_grader(state)
    assert result["retrieval_evaluation"]["coverage"] == "full"
    assert captured["user_content"] == "抢单大厅的"
    assert "抢单大厅订单怎么取消" not in captured["system_prompt"]
    assert json.loads(captured["messages"][-2]["content"].split("\n", 1)[1])["resolved_query"] == "抢单大厅订单怎么取消"
    assert captured["messages"][-1] == {"role": "user", "content": "抢单大厅的"}


def test_partial_retrieval_forces_limited_answer_level():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: {
        "sufficient": True,
        "conflict": False,
        "retry": False,
        "coverage": "partial",
        "recommended_action": "limited_answer",
        "clarifying_question": "",
        "reason": "只覆盖匹配成功后的取消方法",
    }
    result = graph.retrieval_grader({
        "query": "抢单大厅订单怎么取消",
        "resolved_query": "抢单大厅订单怎么取消",
        "skill": graph.skills.get("transaction_risk"),
        "retrieved_documents": [{"document_id": "cancel-1", "content": "匹配成功后协商取消"}],
        "retrieval_retry_count": 0,
    })
    assert result["answer_level"] == "limited"
    assert result["retrieval_evaluation"]["recommended_action"] == "limited_answer"


def test_high_risk_is_forced_to_handoff():
    graph, _ = build_graph()
    state = graph.invoke({"trace_id": "trace-2", "node_sequence": 0, "request": request("我要投诉并申请赔付金额")})
    response = TraceService.response_from_state(state)
    assert response["final_action"] == "transfer"
    assert response["control_state"] == "human_operator_required"
    assert response["answer_level"] == "human"
    assert response["needs_human_operator"] is True
    assert response["reply"] == ""
    assert response["needs_handoff"] is True
    assert response["auto_send"] is False
    assert response["risk_level"] == "high"


def test_invalid_model_schema_fails_closed():
    graph, trace = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: {"decision": "unknown"}
    state = graph.invoke({"trace_id": "trace-3", "node_sequence": 0, "request": request()})
    response = TraceService.response_from_state(state)
    assert response["final_action"] == "transfer"
    assert response["auto_send"] is False
    event_node = next(node for node in trace.nodes if node[2] == "understand_and_decide")
    assert event_node[4]["type"] == "ValidationError"


def test_generic_cancellation_clarifies_after_retrieving_order_type_evidence():
    graph, trace = build_graph()
    quote = "取消方式取决于订单类型：自由市场、抢单大厅或卖大哥。"
    question = "请问您要取消的是自由市场订单、抢单大厅订单，还是卖大哥订单？"
    graph.rag.search = lambda _: [{"document_id": "cancel-types", "content": quote}]

    def complete(prompt, query, *, messages=None):
        if prompt.startswith("PROMPT_ID=retrieval_grader\n"):
            return {
                "sufficient": False,
                "conflict": False,
                "retry": False,
                "coverage": "partial",
                "recommended_action": "clarify",
                "clarifying_question": question,
                "clarification_field": "order_type",
                "clarification_evidence": [{"document_id": "cancel-types", "quote": quote}],
                "reason": "已召回按订单类型区分的取消规则，需确认适用分支",
            }
        return ModelService._mock_response(prompt, query, messages=messages)

    graph.model.complete_json = complete
    state = graph.invoke({"trace_id": "trace-cancel-clarify", "node_sequence": 0, "request": request("怎么取消订单")})
    response = TraceService.response_from_state(state)
    node_names = [node[2] for node in trace.nodes]
    assert node_names == ["load_context", "input_guard", "understand_and_decide", "query_planner",
                          "retrieval", "retrieval_grader", "finalize"]
    front_result = next(node[3] for node in trace.nodes if node[2] == "understand_and_decide")
    assert front_result["workflow"] == "rag"
    assert "final_action" not in front_result
    assert state["missing_slots"] == ["order_type"]
    assert state["retrieval_evaluation"]["clarification_evidence"] == [{"document_id": "cancel-types", "quote": quote}]
    assert response["final_action"] == "clarify"
    assert response["reply"] == question
    assert response["answer_level"] == "clarification"
    assert response["needs_human_operator"] is False
    assert response["decision_summary"]["intent"]["primary"] == "cancel_order"
    assert response["decision_summary"]["context"]["resolved_query"] == "怎么取消订单"


def test_manual_keyword_is_upstream_entry_not_human_operator_handoff():
    graph, trace = build_graph()
    state = graph.invoke({"trace_id": "trace-entry", "node_sequence": 0, "request": request("人工")})
    response = TraceService.response_from_state(state)
    assert response["final_action"] == "no_reply"
    assert response["control_state"] == "entry_received"
    assert response["answer_level"] == "entry"
    assert response["needs_human_operator"] is False
    assert response["needs_handoff"] is False
    assert response["reply"] == ""
    assert not any(node[2] == "understand_and_decide" for node in trace.nodes)


def test_runtime_response_exposes_knowledge_gap_as_a_system_fact():
    response = TraceService.response_from_state({
        "knowledge_gap": True,
        "knowledge_gap_reason": "未召回可复用规则",
        "request": {},
    })
    assert response["knowledge_gap"] is True
    assert response["knowledge_gap_reason"] == "未召回可复用规则"


def test_entry_marker_is_removed_when_business_message_follows_in_same_turn():
    graph, _ = build_graph()
    source_request = request("人工\n自由市场卖过")
    result = graph.input_guard({"query": "人工\n自由市场卖过", "request": source_request})
    assert result["query"] == "自由市场卖过"
    assert result["request"]["current_message"]["content"] == "自由市场卖过"
    assert "final_action" not in result


def test_boundary_limited_answer_continues_without_handoff():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: {
        "resolved_query": "为什么参加不了当前活动",
        "primary_intent": {"name": "platform_membership", "confidence": 0.9},
        "decision": "limited_answer",
        "risk_level": "low",
        "reason_code": "GENERAL_HELP_AVAILABLE",
        "confidence": 0.8,
        "allowed_scope": "general_only",
        "clarifying_question": "",
    }
    result = graph.understand_and_decide({"query": "为什么参加不了", "request": request("为什么参加不了")})
    assert result["answer_level"] == "limited"
    assert "final_action" not in result
    assert not result.get("needs_handoff")


def test_partial_retrieval_can_continue_as_limited_answer():
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: {
        "sufficient": False,
        "conflict": False,
        "retry": False,
        "coverage": "partial",
        "recommended_action": "limited_answer",
        "clarifying_question": "",
        "reason": "通用规则足够，但不能判断个人结果",
    }
    result = graph.retrieval_grader({"retrieval_retry_count": 0, "risk_level": "medium"})
    assert result["answer_level"] == "limited"
    assert "final_action" not in result
    assert not result.get("needs_handoff")


@pytest.mark.parametrize("retry_count,budget,should_retry", [(0, 2, True), (1, 2, False), (0, 0, False)])
def test_missing_knowledge_retries_once_then_transfers_and_marks_gap(retry_count, budget, should_retry):
    graph, _ = build_graph()
    graph.settings.rag_max_retries = budget
    graph.model.complete_json = lambda *_, **kwargs: {
        "sufficient": False,
        "conflict": False,
        "retry": False,
        "coverage": "none",
        "recommended_action": "clarify",
        "clarifying_question": "请补充信息",
        "reason": "没有可复用知识",
    }
    result = graph.retrieval_grader({
        "retrieval_retry_count": retry_count,
        "risk_level": "low",
        "retrieved_documents": [],
        "retrieval_diagnostics": [],
    })
    if should_retry:
        assert result["knowledge_gap"] is False
        assert "final_action" not in result and not result.get("needs_handoff")
        assert result["retrieval_retry_count"] == 1
        assert result["retrieval_evaluation"]["recommended_action"] == "retry"
        return
    assert result["knowledge_gap"] is True
    assert result["final_action"] == "transfer"
    assert result["needs_human_operator"] is True
    assert result["final_answer"] == ""


@pytest.mark.parametrize("risk_level", ["low", "medium", "high"])
def test_exhausted_verifier_retries_transfer_without_inventing_a_question(risk_level):
    graph, _ = build_graph()
    graph.model.complete_json = lambda *_, **kwargs: {
        "decision": "retry",
        "passed": False,
        "risk_level": risk_level,
        "needs_handoff": False,
        "reason": "缺少一个关键条件",
        "clarifying_question": "",
    }
    result = graph.answer_verifier({
        "generation_retry_count": graph.settings.generation_max_retries,
        "draft_answer": "",
        "risk_level": risk_level,
    })
    assert result["final_action"] == "transfer"
    assert result["control_state"] == "human_operator_required"
    assert result["answer_level"] == "human"
    assert result["final_answer"] == ""
    assert result["needs_human_operator"] is True
    assert result["needs_handoff"] is True
    assert result["auto_send"] is False
