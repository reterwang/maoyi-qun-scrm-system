"""Role configuration and safe captures; all settings and HTTP responses are synthetic."""

import json
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.model_service import (
    ModelResponseFormatError,
    ModelService,
    capture_model_requests,
    model_role_context,
)


OVERRIDES = {
    "name": "synthetic-verifier",
    "api_url": "https://verifier.example.test/chat",
    "token": "synthetic-verifier-token",
    "auth_header": "Authorization",
    "timeout_seconds": 12.5,
    "max_retries": 0,
    "json_max_retries": 0,
    "retry_base_seconds": 0.0,
    "max_concurrency": 3,
    "mock_mode": False,
    "bypass_proxy": False,
}


def settings(**overrides):
    values = {
        "_env_file": None,
        "model_api_url": "https://generation.example.test/chat",
        "model_token": "synthetic-generation-token",
        "model_name": "synthetic-generator",
        "model_auth_header": "token",
        "model_timeout_seconds": 45,
        "model_max_retries": 3,
        "model_json_max_retries": 1,
        "model_retry_base_seconds": 0,
        "model_max_concurrency": 1,
        "model_mock_mode": True,
        "model_bypass_proxy": True,
        "intent_confidence_threshold": 0.75,
        **{f"verification_model_{name}": None for name in OVERRIDES},
    }
    return Settings(**(values | overrides))


def intercept_http(monkeypatch, handler):
    original = httpx.Client
    monkeypatch.setattr(
        "app.model_service.httpx.Client",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )


def response(content='{"ok":true}', **extra):
    return httpx.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {"content": content, **extra}}],
    })


@pytest.mark.parametrize("role", ["generation", "verification"])
def test_unconfigured_role_returns_unchanged_copy(role):
    base = settings()
    before = deepcopy(base.model_dump())
    selected = base.model_for_role(role)
    assert selected is not base
    assert selected.model_dump() == before == base.model_dump()
    selected.model_name = "changed-copy-only"
    assert base.model_name == "synthetic-generator"


def test_name_only_inherits_gateway_credentials_auth_and_media_paths():
    base = settings(verification_model_name="synthetic-verifier", model_auth_header="Authorization")
    before = deepcopy(base.model_dump())
    verifier = base.model_for_role("verification")
    assert verifier.model_name == "synthetic-verifier"
    for field in ("model_api_url", "model_token", "model_auth_header", "model_json_max_retries",
                  "input_media_dir", "retrieval_media_dir"):
        assert getattr(verifier, field) == getattr(base, field)
    assert base.model_dump() == before
    assert base.model_for_role("generation").model_dump() == before


def test_every_override_applies_including_false_and_zero_without_mutation():
    base = settings(**{f"verification_model_{key}": value for key, value in OVERRIDES.items()})
    before = deepcopy(base.model_dump())
    verifier = base.model_for_role("verification")
    assert {name: getattr(verifier, f"model_{name}") for name in OVERRIDES} == OVERRIDES
    assert base.model_dump() == before
    assert base.model_for_role("generation").model_dump() == before
    assert base.model_token not in repr(base)
    assert verifier.model_token not in repr(verifier)
    assert base.verification_model_token not in repr(base)


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_empty_overrides_inherit_even_for_numeric_and_boolean_fields(empty):
    base = settings(**{f"verification_model_{name}": empty for name in OVERRIDES})
    assert base.model_for_role("verification").model_dump() == base.model_dump()


@pytest.mark.parametrize("token", [None, "", "   "])
@pytest.mark.parametrize("main_token", ["synthetic-generation-token", ""])
def test_changed_url_requires_explicit_token_and_error_contains_no_connection_details(token, main_token):
    base = settings(verification_model_api_url="https://verifier.example.test/chat",
                    verification_model_token=token, model_token=main_token)
    before = deepcopy(base.model_dump())
    with pytest.raises(ValueError, match="VERIFICATION_MODEL_TOKEN") as exc:
        base.model_for_role("verification")
    assert base.model_dump() == before
    assert base.model_api_url not in str(exc.value)
    assert base.verification_model_api_url not in str(exc.value)
    assert "synthetic-generation-token" not in str(exc.value)


def test_explicit_same_url_can_inherit_token_and_different_url_uses_independent_token():
    base = settings()
    same = base.model_copy(update={"verification_model_api_url": base.model_api_url})
    assert same.model_for_role("verification").model_token == base.model_token
    independent = base.model_copy(update={
        "verification_model_api_url": "https://verifier.example.test/chat",
        "verification_model_token": "synthetic-independent-token",
    }).model_for_role("verification")
    assert independent.model_token == "synthetic-independent-token"
    assert independent.model_auth_header == base.model_auth_header


@pytest.mark.parametrize("threshold", [0, 0.75, 1])
def test_intent_confidence_threshold_accepts_boundaries(threshold):
    assert settings(intent_confidence_threshold=threshold).intent_confidence_threshold == threshold


@pytest.mark.parametrize("overrides", [
    {"intent_confidence_threshold": -0.01}, {"intent_confidence_threshold": 1.01},
    {"verification_model_json_max_retries": -1}, {"verification_model_json_max_retries": 3},
])
def test_bounded_configuration_rejects_invalid_values(overrides):
    with pytest.raises(ValidationError):
        settings(**overrides)


def test_distinct_clients_send_selected_models_and_capture_safe_response_statistics(monkeypatch):
    base = settings(model_mock_mode=False, **{
        f"verification_model_{key}": value for key, value in OVERRIDES.items()
    })
    generation = ModelService(base)
    verifier = ModelService(base.model_for_role("verification"), role="verification")
    posted = []
    secret_reasoning = "synthetic-private-reasoning-do-not-store"

    def handler(request):
        posted.append((request, json.loads(request.content)))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok":true}', "reasoning_content": secret_reasoning}}],
            "usage": {
                "prompt_tokens": 11, "completion_tokens": 7,
                "completion_tokens_details": {"reasoning_tokens": 3, "text": secret_reasoning},
                "token": base.model_token, "url": base.model_api_url, "unknown": secret_reasoning,
            },
        })

    intercept_http(monkeypatch, handler)
    clock = iter([1.0, 1.012, 5.0, 5.034])
    monkeypatch.setattr("app.model_service.time", SimpleNamespace(perf_counter=lambda: next(clock)))
    with capture_model_requests() as attempts:
        assert generation.complete_json("rules", "question") == {"ok": True}
        assert verifier.complete_json("rules", "question") == {"ok": True}
    assert generation.role == "generation" and verifier.role == "verification"
    assert verifier.settings is not base
    assert [body["model"] for _, body in posted] == [base.model_name, "synthetic-verifier"]
    assert all(body["enable_thinking"] is False for _, body in posted)
    assert str(posted[0][0].url) == base.model_api_url
    assert str(posted[1][0].url) == verifier.settings.model_api_url
    assert posted[0][0].headers["token"] == base.model_token
    assert posted[1][0].headers["Authorization"] == "Bearer synthetic-verifier-token"
    assert [item["model_role"] for item in attempts] == ["generation", "verification"]
    assert [item["model"] for item in attempts] == [body["model"] for _, body in posted]
    assert [item["http_duration_ms"] for item in attempts] == pytest.approx([12, 34])
    assert all(item["response"] == {
        "http_status": 200, "content_type": "str", "parsed": True,
        "reasoning_characters": len(secret_reasoning),
        "usage": {"input_tokens": 11, "output_tokens": 7, "reasoning_tokens": 3},
    } for item in attempts)
    serialized = json.dumps(attempts, allow_nan=False)
    for secret in (base.model_token, verifier.settings.model_token, base.model_api_url,
                   verifier.settings.model_api_url, secret_reasoning):
        assert secret not in serialized
    assert "headers" not in serialized and "Authorization" not in serialized


@pytest.mark.parametrize("usage, expected", [
    (None, {}), ("synthetic-private-value", {}),
    ({"input_tokens": 0, "output_tokens": 2.0, "reasoning_tokens": 0},
     {"input_tokens": 0, "output_tokens": 2.0, "reasoning_tokens": 0}),
    ({"input_tokens": True, "output_tokens": "12", "reasoning_tokens": -1}, {}),
    ({"input_tokens": float("nan"), "output_tokens": float("inf"),
      "completion_tokens_details": ["invalid"]}, {}),
])
def test_malformed_usage_does_not_block_valid_answers_or_enter_capture(monkeypatch, usage, expected):
    intercept_http(monkeypatch, lambda _: httpx.Response(200, json={
        "choices": [{"message": {"content": '{"ok":true}'}}],
    }))
    monkeypatch.setattr(ModelService, "_response_payload", staticmethod(lambda _: {
        "choices": [{"message": {"content": '{"ok":true}'}}], "usage": usage,
    }))
    with capture_model_requests() as attempts:
        assert ModelService(settings(model_mock_mode=False)).complete_json("rules", "question") == {"ok": True}
    assert attempts[0]["response"]["usage"] == expected
    json.dumps(attempts, allow_nan=False)


def test_shared_client_role_context_overrides_default_and_restores_after_exception(monkeypatch):
    intercept_http(monkeypatch, lambda _: response())
    model = ModelService(settings(model_mock_mode=False))
    with capture_model_requests() as attempts:
        model.complete_json("rules", "generation")
        with model_role_context("verification"):
            model.complete_json("rules", "shared verifier")
            with pytest.raises(RuntimeError), model_role_context("generation"):
                model.complete_json("rules", "nested generation")
                raise RuntimeError("synthetic context failure")
            model.complete_json("rules", "restored verifier")
        model.complete_json("rules", "restored generation")
    assert [item["model_role"] for item in attempts] == [
        "generation", "verification", "generation", "verification", "generation",
    ]
    assert all(item["model"] == model.settings.model_name for item in attempts)
    assert model.role == "generation"


@pytest.mark.parametrize("first", ["empty", "non_json_http", "truncated"])
def test_verifier_json_recovery_keeps_messages_role_and_bounded_budget(monkeypatch, first):
    posted = []

    def handler(request):
        posted.append(json.loads(request.content))
        if len(posted) == 1:
            if first == "non_json_http":
                return httpx.Response(200, text="synthetic-private-http-body")
            if first == "truncated":
                return httpx.Response(200, json={"choices": [{"finish_reason": "length",
                    "message": {"content": '{"ok":true}', "reasoning_content": "private-reasoning"}}]})
            return response("", reasoning_content='{"never":"use-reasoning"}')
        return response([{"type": "text", "text": '{"ok":'}, {"type": "output_text", "text": "true}"}])

    intercept_http(monkeypatch, handler)
    model = ModelService(settings(model_mock_mode=False, verification_model_name="synthetic-verifier")
                         .model_for_role("verification"), role="verification")
    with capture_model_requests() as attempts:
        assert model.complete_json("rules", "question") == {"ok": True}
    assert len(attempts) == len(posted) == 2 and posted[0] == posted[1]
    assert attempts[0]["response"]["retrying"] is True
    assert attempts[1]["response"]["parsed"] is True
    assert all(item["model_role"] == "verification" and item["model"] == "synthetic-verifier"
               for item in attempts)
    assert "private-reasoning" not in json.dumps(attempts)
    assert "use-reasoning" not in json.dumps(attempts)
    assert "synthetic-private-http-body" not in json.dumps(attempts)


@pytest.mark.parametrize("max_retries,json_retries,expected", [(3, 1, 2), (0, 1, 1), (3, 0, 1)])
def test_invalid_final_json_never_uses_reasoning_and_stops_at_existing_budget(
    monkeypatch, max_retries, json_retries, expected,
):
    intercept_http(monkeypatch, lambda _: response("", reasoning_content='{"ok":true}'))
    model = ModelService(settings(model_mock_mode=False, model_max_retries=max_retries,
                                  model_json_max_retries=json_retries), role="verification")
    with capture_model_requests() as attempts, pytest.raises(ModelResponseFormatError, match="empty"):
        model.complete_json("rules", "question")
    assert len(attempts) == expected
    assert all(item["model_role"] == "verification" for item in attempts)
    assert "retrying" not in attempts[-1]["response"]


def test_rate_limit_and_json_failure_share_total_budget(monkeypatch):
    responses = [httpx.Response(429, json={"error": "rate_limit_exceeded"}), response("")]
    intercept_http(monkeypatch, lambda _: responses.pop(0))
    monkeypatch.setattr("app.model_service.time.sleep", lambda _: None)
    with capture_model_requests() as attempts, pytest.raises(ModelResponseFormatError):
        ModelService(settings(model_mock_mode=False, model_max_retries=1)).complete_json("rules", "question")
    assert len(attempts) == 2 and responses == []


def test_mock_decision_intents_are_confidence_objects_and_do_not_create_http_attempts():
    with capture_model_requests() as attempts:
        result = ModelService(settings()).complete_json("PROMPT_ID=decision", "你好，会员退款怎么处理")
    assert result["primary_intent"] == {"name": "membership_refund", "confidence": 0.9}
    assert result["secondary_intents"] == [{"name": "greeting", "confidence": 0.9}]
    assert result["confidence"] == 0.9 and attempts == []
