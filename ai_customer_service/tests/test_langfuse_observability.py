import base64
import json
import time
from datetime import datetime, timezone

import pytest

from app.config import Settings
from app.langfuse_observability import LangfuseObservability


def settings(**updates):
    values = {
        "langfuse_enabled": True,
        "langfuse_host": "http://langfuse.test:3000",
        "langfuse_public_key": "pk-test",
        "langfuse_secret_key": "sk-test",
        "langfuse_flush_interval_seconds": 0.01,
        "langfuse_timeout_seconds": 0.1,
        "langfuse_batch_size": 100,
        "langfuse_queue_size": 100,
    }
    values.update(updates)
    return Settings(_env_file=None, **values)


def request_payload():
    return {
        "conversation": {
            "conversation_id": "conversation-private",
            "account_id": "account-1",
            "binding_id": "binding-1",
            "conversation_type": "private",
        },
        "sender": {"sender_id": "merchant-private"},
        "current_message": {"content": "private customer question"},
        "recent_messages": [{"content": "private history"}],
    }


def wait_for_batches(batches, count=1):
    deadline = time.time() + 1
    while len(batches) < count and time.time() < deadline:
        time.sleep(0.01)
    assert len(batches) >= count


def finish(exporter, trace_id="9c67dbfd-47a5-4c7f-88aa-6a13e366c7cf"):
    exporter.finish_trace(
        trace_id, {}, {"final_action": "transfer", "reply": "private answer", "knowledge_gap": True}, 42
    )


def test_disabled_or_incomplete_configuration_is_noop():
    for configured in (
        settings(langfuse_enabled=False),
        settings(langfuse_public_key=""),
        settings(langfuse_secret_key=""),
        settings(langfuse_host="file:///tmp/not-http"),
    ):
        exporter = LangfuseObservability(configured, sender=lambda *_: (_ for _ in ()).throw(AssertionError()))
        exporter.start()
        exporter.create_trace("trace-1", request_payload(), "1.0")
        assert exporter.snapshot()["configured"] is False
        assert exporter.snapshot()["queue_depth"] == 0


def test_export_uses_otlp_basic_auth_without_leaking_content_by_default():
    batches = []

    def sender(endpoint, headers, payload, timeout):
        batches.append((endpoint, headers, json.loads(payload), timeout))

    trace_id = "9c67dbfd-47a5-4c7f-88aa-6a13e366c7cf"
    exporter = LangfuseObservability(settings(), sender=sender)
    exporter.start()
    exporter.create_trace(trace_id, request_payload(), "1.3.1")
    finish(exporter, trace_id)
    wait_for_batches(batches)
    exporter.close()

    endpoint, headers, payload, timeout = batches[0]
    assert endpoint == "http://langfuse.test:3000/api/public/otel/v1/traces"
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"pk-test:sk-test").decode()
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert spans[0]["traceId"] == trace_id.replace("-", "")
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "private customer question" not in serialized
    assert "private history" not in serialized
    assert "merchant-private" not in serialized
    assert "private answer" not in serialized
    assert "account-1" in serialized
    assert timeout == 0.1


def test_capture_content_only_exports_current_message_and_final_reply():
    batches = []
    exporter = LangfuseObservability(
        settings(langfuse_capture_content=True),
        sender=lambda endpoint, headers, payload, timeout: batches.append(json.loads(payload)),
    )
    exporter.start()
    exporter.create_trace("trace-content", request_payload(), "1.3.1")
    finish(exporter, "trace-content")
    wait_for_batches(batches)
    exporter.close()

    serialized = json.dumps(batches, ensure_ascii=False)
    assert "private customer question" in serialized
    assert "private answer" in serialized
    assert "private history" not in serialized
    assert "merchant-private" not in serialized


def test_generation_is_attached_to_bound_trace_with_usage():
    batches = []
    exporter = LangfuseObservability(
        settings(langfuse_capture_content=True),
        sender=lambda endpoint, headers, payload, timeout: batches.append(json.loads(payload)),
    )
    exporter.start()
    exporter.create_trace("trace-generation", request_payload(), "1.3.1")
    with exporter.bind_node("trace-generation", "answer_generator"):
        exporter.record_generation(
            "model-generation",
            "test-model",
            datetime.now(timezone.utc),
            {"reply": "synthetic answer"},
            {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )
    finish(exporter, "trace-generation")
    wait_for_batches(batches)
    exporter.close()

    spans = batches[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    generation = next(span for span in spans if span["name"] == "model-generation")
    attributes = {item["key"]: next(iter(item["value"].values())) for item in generation["attributes"]}
    assert generation["traceId"] == exporter._trace_id("trace-generation")
    assert generation["parentSpanId"] == spans[0]["spanId"]
    assert attributes["langfuse.observation.type"] == "generation"
    assert json.loads(attributes["langfuse.observation.usage_details"]) == {
        "input": 10, "output": 5, "total": 15
    }
    assert json.loads(attributes["langfuse.observation.output"]) == {"reply": "synthetic answer"}


def test_quality_content_and_retrieval_tool_metrics_are_exported():
    calls = []
    exporter = LangfuseObservability(
        settings(langfuse_quality_content=True),
        sender=lambda endpoint, headers, payload, timeout: calls.append((endpoint, json.loads(payload))),
    )
    exporter.start()
    exporter.create_trace("trace-quality", request_payload(), "1.3.1")
    exporter.record_node("trace-quality", 1, "event_understanding", 4,
                         {"intents": ["price_query"], "confidence": 0.95}, None)
    exporter.record_node("trace-quality", 2, "retrieval", 12, {
        "retrieved_documents": [{"document_id": "doc-1", "backend": "legacy",
                                  "source": "价格规则", "content": "价格以页面展示为准。", "score": 0.83}],
        "retrieval_diagnostics": [{"backends": {"legacy": {
            "ok": True, "latency_ms": 10, "result_count": 1,
        }}}],
    }, None)
    finish(exporter, "trace-quality")
    deadline = time.time() + 1
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.01)
    exporter.close()

    otlp = next(payload for endpoint, payload in calls if endpoint.endswith("/api/public/otel/v1/traces"))
    serialized = json.dumps(otlp, ensure_ascii=False)
    assert "private customer question" in serialized
    assert "价格查询（price_query）" in serialized
    assert "价格以页面展示为准。" in serialized
    assert "private answer" in serialized
    assert "tool:legacy.search" in serialized
    scores = [payload for endpoint, payload in calls if endpoint.endswith("/api/public/scores")]
    assert {score["name"] for score in scores} == {"retrieval_legacy_top1_similarity", "tool_call_success"}
    assert next(score for score in scores if score["name"] == "tool_call_success")["value"] == 1


def test_export_failure_is_bounded_and_reported_without_raising_to_caller():
    def failed_sender(*_):
        raise OSError("secret-bearing transport detail")

    exporter = LangfuseObservability(settings(), sender=failed_sender)
    exporter.start()
    exporter.create_trace("trace-failed", request_payload(), "1.3.1")
    finish(exporter, "trace-failed")
    deadline = time.time() + 1
    while not exporter.snapshot()["last_error"] and time.time() < deadline:
        time.sleep(0.01)
    exporter.close()

    status = exporter.snapshot()
    assert status["last_error"] == "OSError"
    assert status["dropped_events"] == 1
    assert "secret-bearing" not in status["last_error"]


@pytest.mark.parametrize("node_name", ["event_understanding", "understand_and_decide"])
def test_understanding_observations_keep_intents_and_workflow_without_content(node_name):
    exporter = LangfuseObservability(settings(), sender=lambda *_: None)
    exporter.create_trace("synthetic-decision", {}, "2.0.0")
    exporter.record_node("synthetic-decision", 1, node_name, 3, {
        "intents": ["platform_membership", "operation_guide"], "confidence": 0.92,
        "workflow": "rag", "decision_source": "model", "resolved_query": "Synthetic private query",
        "decision_result": {"resolved_query": "Synthetic private query"},
    }, None)
    exporter.finish_trace("synthetic-decision", {"intents": ["platform_membership"], "workflow": "rag", "decision_source": "model"}, {}, 3)
    event = exporter._queue.get_nowait()
    span = next(span for span in event["spans"] if span["name"] == node_name)
    attributes = {item["key"]: next(iter(item["value"].values())) for item in span["attributes"]}
    output = json.loads(attributes["langfuse.observation.output"])
    assert output["predicted_intent"] == "平台会员与规则咨询（platform_membership）"
    assert output["secondary_intents"] == ["办理流程咨询（operation_guide）"]
    assert output["confidence"] == 0.92
    assert output["workflow"] == "rag" and output["decision_source"] == "model"
    assert "Synthetic private query" not in json.dumps(event)
    root = {item["key"]: next(iter(item["value"].values())) for item in event["spans"][0]["attributes"]}
    metadata = json.loads(root["langfuse.trace.metadata"])
    assert metadata["workflow"] == "rag" and metadata["decision_source"] == "model"


def test_score_failure_does_not_mark_an_accepted_trace_as_dropped():
    calls = []

    def sender(endpoint, headers, payload, timeout):
        calls.append(endpoint)
        if endpoint.endswith("/api/public/scores"):
            raise OSError("score endpoint unavailable")

    exporter = LangfuseObservability(settings(langfuse_quality_content=True), sender=sender)
    exporter.start()
    exporter.create_trace("trace-score-failed", request_payload(), "1.3.1")
    exporter.record_node("trace-score-failed", 1, "retrieval", 12, {
        "retrieved_documents": [
            {"document_id": "doc-1", "backend": "legacy", "content": "synthetic", "score": 0.8}
        ],
        "retrieval_diagnostics": [{"backends": {"legacy": {
            "ok": True, "latency_ms": 10, "result_count": 1,
        }}}],
    }, None)
    finish(exporter, "trace-score-failed")
    deadline = time.time() + 1
    while exporter.snapshot()["queue_depth"] and time.time() < deadline:
        time.sleep(0.01)
    exporter.close()

    status = exporter.snapshot()
    assert calls[0].endswith("/api/public/otel/v1/traces")
    assert status["dropped_events"] == 0
    assert status["dropped_scores"] == 2
    assert status["last_error"] == "score export: OSError"
