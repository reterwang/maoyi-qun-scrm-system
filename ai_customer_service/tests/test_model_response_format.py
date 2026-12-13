"""Bounded recovery for malformed model JSON; HTTP responses are synthetic."""
import json

import httpx
import pytest

from app.config import Settings
from app.model_service import ModelResponseFormatError, ModelService, capture_model_requests


def service(**overrides):
    return ModelService(Settings(**({"_env_file": None, "model_mock_mode": False,
        "model_token": "synthetic-private-token", "model_api_url": "https://model.example.test/chat",
        "model_max_retries": 3, "model_json_max_retries": 1, "model_bypass_proxy": True} | overrides)))


def model_response(content, finish_reason="stop", **extra):
    return httpx.Response(200, json={"choices": [{"finish_reason": finish_reason,
        "message": {"content": content, **extra}}]})


def transport(monkeypatch, handler):
    original = httpx.Client
    monkeypatch.setattr("app.model_service.httpx.Client", lambda **kwargs:
        original(transport=httpx.MockTransport(handler), **kwargs))


@pytest.mark.parametrize("first", [None, "", "  ", "Plain text is not structured JSON", '{"reply":'])
def test_format_error_retries_once_with_same_messages_and_safe_diagnostics(monkeypatch, first):
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        return model_response(first, reasoning_content="must-not-store-reasoning") if len(calls) == 1 else model_response('{"ok":true}')

    transport(monkeypatch, handle)
    model = service()
    with capture_model_requests() as attempts:
        assert model.complete_json("Static rules", "Synthetic question") == {"ok": True}
    assert len(calls) == len(attempts) == 2
    assert calls[0] == calls[1]
    assert attempts[0]["response"]["retrying"] is True
    assert attempts[0]["response"]["content_type"] == type(first).__name__
    assert attempts[0]["response"]["finish_reason"] == "stop"
    assert "response" not in attempts[1]
    serialized = json.dumps(attempts)
    assert "must-not-store-reasoning" not in serialized
    assert model.settings.model_token not in serialized


@pytest.mark.parametrize("content", ["bad synthetic-private-token", "", None])
def test_repeated_invalid_outputs_stop_at_format_budget_and_do_not_accept_reasoning(monkeypatch, content):
    count = []
    transport(monkeypatch, lambda request: count.append(1) or model_response(content, reasoning_content='{"reply":"never use reasoning"}'))
    with capture_model_requests() as attempts, pytest.raises(ModelResponseFormatError) as error:
        service().complete_json("rules", "question")
    assert len(count) == len(attempts) == 2
    assert "synthetic-private-token" not in str(error.value)
    assert "never use reasoning" not in json.dumps(attempts)
    assert attempts[0]["response"]["retrying"] is True
    assert "retrying" not in attempts[-1]["response"]


@pytest.mark.parametrize("overrides", [{"model_json_max_retries": 0}, {"model_max_retries": 0}])
def test_zero_retry_budget_makes_one_attempt(monkeypatch, overrides):
    transport(monkeypatch, lambda request: model_response(""))
    with capture_model_requests() as attempts, pytest.raises(ModelResponseFormatError, match="empty"):
        service(**overrides).complete_json("rules", "question")
    assert len(attempts) == 1


def test_text_content_parts_are_parsed_without_using_other_message_fields(monkeypatch):
    content = [{"type": "text", "text": '{"ok":'}, {"type": "output_text", "text": "true}"}]
    transport(monkeypatch, lambda request: model_response(content))
    with capture_model_requests() as attempts:
        assert service().complete_json("rules", "question") == {"ok": True}
    assert len(attempts) == 1 and attempts[0]["response"]["parsed"] is True


@pytest.mark.parametrize("content", [
    [{"type": "image_url", "image_url": {"url": "data:image/png;base64,synthetic"}}],
    [{"type": "text", "text": '{"ok":true}'}, {"type": "refusal", "refusal": "Synthetic refusal"}],
    12, '[{"ok":true}]', "```json\n```",
])
def test_unknown_parts_and_nonobject_output_are_rejected(content):
    with pytest.raises(ModelResponseFormatError):
        ModelService._parse_json(content)


@pytest.mark.parametrize("finish", ["length", "content_filter", "tool_calls"])
def test_unfinished_output_is_not_accepted_even_when_json_happens_to_parse(monkeypatch, finish):
    transport(monkeypatch, lambda request: model_response('{"ok":true}', finish_reason=finish))
    with capture_model_requests() as attempts, pytest.raises(ModelResponseFormatError, match="not completed"):
        service().complete_json("rules", "question")
    assert len(attempts) == 2 and attempts[-1]["response"]["finish_reason"] == finish


def test_non_json_successful_http_body_can_recover(monkeypatch):
    calls = []
    transport(monkeypatch, lambda request: calls.append(1) or
        (httpx.Response(200, text="synthetic gateway output") if len(calls) == 1 else model_response('{"ok":true}')))
    with capture_model_requests() as attempts:
        assert service().complete_json("rules", "question") == {"ok": True}
    assert attempts[0]["response"]["body_json"] is False
    assert "synthetic gateway output" not in json.dumps(attempts)


def test_http_errors_are_not_format_retried(monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(502, text="synthetic private gateway error"))
    with capture_model_requests() as attempts, pytest.raises(httpx.HTTPStatusError):
        service().complete_json("rules", "question")
    assert len(attempts) == 1 and attempts[0]["response"]["http_status"] == 502


def test_rate_limit_and_format_errors_share_existing_total_attempt_budget(monkeypatch):
    responses = [httpx.Response(429, json={"error": "rate_limit_exceeded"}), model_response("")]
    transport(monkeypatch, lambda request: responses.pop(0))
    monkeypatch.setattr("app.model_service.time.sleep", lambda seconds: None)
    with capture_model_requests() as attempts, pytest.raises(ModelResponseFormatError):
        service(model_max_retries=1).complete_json("rules", "question")
    assert len(attempts) == 2 and responses == []
