import json
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from math import isfinite
from typing import Any

import httpx

from .config import Settings
from .langfuse_observability import LangfuseObservability
from .input_images import redact_image_data, wire_model_messages


class ModelResponseFormatError(ValueError):
    """A model response cannot be used as a structured final answer."""


_model_requests: ContextVar[list[dict[str, Any]] | None] = ContextVar("model_requests", default=None)
_model_role: ContextVar[str | None] = ContextVar("model_role", default=None)


@contextmanager
def model_role_context(role: str) -> Iterator[None]:
    """Label calls made through a shared model client within the current context."""
    token = _model_role.set(role)
    try:
        yield
    finally:
        _model_role.reset(token)


@contextmanager
def capture_model_requests() -> Iterator[list[dict[str, Any]]]:
    """Capture HTTP message attempts only within the current execution context."""
    requests: list[dict[str, Any]] = []
    token = _model_requests.set(requests)
    try:
        yield requests
    finally:
        _model_requests.reset(token)


class ModelService:
    def __init__(
        self, settings: Settings, observability: LangfuseObservability | None = None, *, role: str = "generation"
    ):
        self.settings = settings
        self.role = role
        self.observability = observability
        self._request_slots = threading.BoundedSemaphore(max(int(settings.model_max_concurrency), 1))

    def complete_json(
        self, system_prompt: str, user_content: str, *, messages: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        with self._request_slots:
            return self._complete_json(system_prompt, user_content, messages=messages)

    def _headers(self) -> dict[str, str]:
        header = str(self.settings.model_auth_header or "token").strip()
        if header.lower() == "authorization":
            token = self.settings.model_token
            value = token if token.lower().startswith("bearer ") else f"Bearer {token}"
            return {"Content-Type": "application/json", "Authorization": value}
        if header.lower() != "token":
            raise ValueError("MODEL_AUTH_HEADER must be token or Authorization")
        return {"Content-Type": "application/json", "token": self.settings.model_token}

    def _complete_json(
        self, system_prompt: str, user_content: str, *, messages: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        if self.settings.model_mock_mode:
            result = self._mock_response(system_prompt, user_content, messages=messages)
            self._record_generation(started_at, result, {})
            return result
        if not self.settings.model_token:
            raise RuntimeError("MODEL_TOKEN is not configured")
        request_messages = messages if messages is not None else [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        has_images = any(isinstance(message.get("content"), list) and any(
            isinstance(part, dict) and part.get("type") == "image_url" for part in message["content"]
        ) for message in request_messages)
        max_retries = max(int(self.settings.model_max_retries), 0)
        format_retries = 0
        try:
            wire_messages = wire_model_messages(request_messages, self.settings)
            with httpx.Client(trust_env=not self.settings.model_bypass_proxy) as client:
                for attempt in range(max_retries + 1):
                    headers = self._headers()
                    requests = _model_requests.get()
                    capture = deepcopy({
                        "attempt": attempt + 1,
                        "model": self.settings.model_name,
                        "model_role": _model_role.get() or self.role,
                        "messages": redact_image_data(request_messages),
                    })
                    if requests is not None:
                        requests.append(capture)
                    http_started = time.perf_counter()
                    try:
                        response = client.post(
                            self.settings.model_api_url,
                            headers=headers,
                            json={
                                "model": self.settings.model_name,
                                "enable_thinking": False,
                                "messages": wire_messages,
                            },
                            timeout=self.settings.model_timeout_seconds,
                        )
                    finally:
                        capture["http_duration_ms"] = max((time.perf_counter() - http_started) * 1000, 0.0)
                    try:
                        payload = self._response_payload(response)
                    except ModelResponseFormatError as exc:
                        capture["response"] = {"http_status": response.status_code, "body_json": False,
                                               "body_bytes": len(response.content), "error": str(exc)}
                        if response.is_success and format_retries < self.settings.model_json_max_retries and attempt < max_retries:
                            format_retries += 1
                            capture["response"]["retrying"] = True
                            continue
                        if not response.is_success:
                            response.raise_for_status()
                        raise
                    error_message = self._error_message(payload)
                    retryable = response.status_code == 429 or error_message == "rate_limit_exceeded"
                    if retryable and attempt < max_retries:
                        retry_after = response.headers.get("Retry-After")
                        try:
                            delay = float(retry_after) if retry_after else 0.0
                        except (TypeError, ValueError):
                            delay = 0.0
                        if delay <= 0:
                            delay = float(self.settings.model_retry_base_seconds) * (2**attempt)
                        time.sleep(max(delay, 0.0))
                        continue
                    response.raise_for_status()
                    choices = payload.get("choices")
                    choice = choices[0] if isinstance(choices, list) and choices else None
                    message = choice.get("message") if isinstance(choice, dict) else None
                    content = message.get("content") if isinstance(message, dict) else None
                    try:
                        if not isinstance(message, dict):
                            raise ModelResponseFormatError("model response is missing a choice message")
                        if choice.get("finish_reason") in {"length", "content_filter", "tool_calls", "function_call"}:
                            raise ModelResponseFormatError("model final answer was not completed")
                        result = self._parse_json(content)
                    except ModelResponseFormatError as exc:
                        capture["response"] = {
                            "http_status": response.status_code, "body_json": True,
                            "content_type": type(content).__name__,
                            "content_characters": len(content) if isinstance(content, str) else None,
                            "reasoning_characters": len(str((message or {}).get("reasoning_content") or "")) if isinstance(message, dict) else 0,
                            "finish_reason": str(choice.get("finish_reason") or "")[:40] if isinstance(choice, dict) else "",
                            "error": str(exc),
                        }
                        if format_retries < self.settings.model_json_max_retries and attempt < max_retries:
                            format_retries += 1
                            capture["response"]["retrying"] = True
                            continue
                        raise
                    capture["response"] = {
                        "http_status": response.status_code,
                        "content_type": type(content).__name__,
                        "parsed": True,
                        "reasoning_characters": len(str(message.get("reasoning_content") or "")),
                        "usage": self._safe_usage(payload.get("usage")),
                    }
                    self._record_generation(started_at, result, payload.get("usage") or {})
                    return result
        except Exception as exc:
            if has_images:
                suffix = f" (HTTP {exc.response.status_code})" if isinstance(exc, httpx.HTTPStatusError) else f" ({type(exc).__name__})"
                safe_error = RuntimeError("multimodal model request failed" + suffix)
                self._record_generation(started_at, None, {}, error=safe_error)
                raise safe_error from None
            self._record_generation(started_at, None, {}, error=exc)
            raise
        raise RuntimeError("model request exhausted retries")

    @staticmethod
    def _safe_usage(usage: Any) -> dict[str, int | float]:
        if not isinstance(usage, dict):
            return {}
        details = usage.get("completion_tokens_details")
        if not isinstance(details, dict):
            details = {}
        fields = {
            "input_tokens": (usage.get("input_tokens"), usage.get("prompt_tokens")),
            "output_tokens": (usage.get("output_tokens"), usage.get("completion_tokens")),
            "reasoning_tokens": (usage.get("reasoning_tokens"), details.get("reasoning_tokens")),
        }
        result = {}
        for name, values in fields.items():
            for value in values:
                if type(value) in (int, float) and value >= 0 and (type(value) is int or isfinite(value)):
                    result[name] = value
                    break
        return result

    def _record_generation(
        self,
        started_at: datetime,
        output: dict[str, Any] | None,
        usage: dict[str, Any],
        error: Exception | None = None,
    ) -> None:
        if self.observability:
            self.observability.record_generation(
                "model-generation", self.settings.model_name, started_at, output, usage, error
            )

    @staticmethod
    def _response_payload(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except json.JSONDecodeError:
            raise ModelResponseFormatError("model HTTP response is not a JSON object") from None
        if not isinstance(payload, dict):
            raise ModelResponseFormatError("model HTTP response is not a JSON object")
        return payload

    @staticmethod
    def _error_message(payload: dict[str, Any]) -> str:
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "")
        return str(error or "")

    @staticmethod
    def _parse_json(content: Any) -> dict[str, Any]:
        if isinstance(content, dict):
            return content
        if isinstance(content, list):
            if not all(isinstance(part, dict) and part.get("type") in {"text", "output_text"}
                       and isinstance(part.get("text"), str) for part in content):
                raise ModelResponseFormatError("model final answer contains unsupported content parts")
            content = "".join(part["text"] for part in content)
        if content is None or (isinstance(content, str) and not content.strip()):
            raise ModelResponseFormatError("model final answer is empty")
        if not isinstance(content, str):
            raise ModelResponseFormatError("model final answer has an unsupported content type")
        text = content.lstrip("\ufeff").strip()
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start and not text.startswith("["):
            text = text[start : end + 1]
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError, TypeError):
            raise ModelResponseFormatError("model final answer is not valid JSON") from None
        if not isinstance(parsed, dict):
            raise ModelResponseFormatError("model final answer must be a JSON object")
        return parsed

    @staticmethod
    def _mock_response(
        system_prompt: str, user_content: str, *, messages: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        marker = system_prompt.splitlines()[0].strip()
        reference = {}
        history = []
        if messages is not None:
            def text_content(value):
                if isinstance(value, list):
                    return "\n".join(str(part.get("text") or "") for part in value
                                     if isinstance(part, dict) and part.get("type") == "text")
                return str(value or "")

            for message in messages[:-1]:
                content = text_content(message.get("content"))
                if message.get("role") == "user" and content.startswith("[参考数据]\n"):
                    try:
                        data = json.loads(content.removeprefix("[参考数据]\n"))
                    except (TypeError, ValueError):
                        continue
                    if isinstance(data, dict):
                        reference.update(data)
                elif message.get("role") in {"user", "assistant"}:
                    history.append(content)
            if messages and messages[-1].get("role") == "user":
                user_content = text_content(messages[-1].get("content"))
        if marker == "PROMPT_ID=decision":
            resolved = user_content.strip()
            # Synthetic context resolution for the local mock only.
            active = reference.get("active_issue") or {}
            previous = str(active) + " ".join(history)
            entities = {}
            if "取消" in previous and any(word in resolved for word in ("抢单大厅", "自由市场", "卖大哥")):
                for order_type in ("抢单大厅", "自由市场", "卖大哥"):
                    if order_type in resolved:
                        entities["order_type"] = order_type
                        resolved = f"{order_type}订单怎么取消"
                        break
            compact = "".join(resolved.lower().split()).strip("，。！？,.!?")
            if compact in {"你好", "您好", "好的", "好", "谢谢", "感谢", "收到"}:
                intent = "greeting"
            elif any(word in resolved for word in ("退会员", "会员退款", "会员退费")):
                intent = "membership_refund"
            elif "取消" in resolved and "订单" in resolved:
                intent = "cancel_order"
            elif "投诉" in resolved:
                intent = "complaint_registration"
            elif any(word in resolved for word in ("订单", "退款", "交易", "回款", "签收")):
                intent = "order_process"
            elif any(word in resolved for word in ("查价", "行情", "什么价格", "多少钱")) and "会员" not in resolved:
                intent = "price_query"
            elif any(word in resolved for word in ("卖货", "解封", "入口", "操作", "使用说明")):
                intent = "operation_guide"
            else:
                intent = "platform_membership"
            secondary = []
            if any(word in resolved for word in ("你好", "您好", "谢谢")) and intent != "greeting":
                secondary.append("greeting")
            if intent == "price_query" and any(word in resolved for word in ("退款", "退费", "取消")):
                secondary.append("membership_refund" if "会员" in resolved else "order_process")
            high_risk = any(word in resolved for word in ("赔付", "赔偿", "金额", "封号", "冻结"))
            return {
                "resolved_query": resolved,
                "primary_intent": {"name": intent, "confidence": 0.9},
                "secondary_intents": [{"name": name, "confidence": 0.9} for name in secondary],
                "entities": entities,
                "missing_slots": [],
                "confidence": 0.9,
                "decision": "transfer" if high_risk else "answer",
                "risk_level": "high" if high_risk else "low",
                "reason_code": "HIGH_RISK" if high_risk else "IN_SCOPE",
                "allowed_scope": "none" if high_risk else "full",
                "clarifying_question": "",
            }
        if marker == "PROMPT_ID=query_planner":
            return {"rewritten_queries": [str(reference.get("resolved_query") or user_content)[-500:]], "filters": {}, "top_k": 10}
        if marker == "PROMPT_ID=retrieval_grader":
            return {"sufficient": True, "conflict": False, "retry": False, "reason": "mock retrieval"}
        if marker == "PROMPT_ID=answer_generator":
            return {"reply": "这是本地 AI Runtime 的模拟回复。", "confidence": 0.8, "evidence_ids": []}
        if marker == "PROMPT_ID=answer_verifier":
            return {"passed": True, "risk_level": "low", "needs_handoff": False, "reason": "mock verified"}
        return {}
