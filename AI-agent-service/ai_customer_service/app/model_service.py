import json
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import Settings
from .langfuse_observability import LangfuseObservability
from .schemas import IntentResult


class ModelService:
    def __init__(self, settings: Settings, observability: LangfuseObservability | None = None):
        self.settings = settings
        self.observability = observability
        self._request_slots = threading.BoundedSemaphore(max(int(settings.model_max_concurrency), 1))

    def complete_json(self, system_prompt: str, user_content: str) -> dict[str, Any]:
        with self._request_slots:
            return self._complete_json(system_prompt, user_content)

    def _headers(self) -> dict[str, str]:
        header = str(self.settings.model_auth_header or "token").strip()
        if header.lower() == "authorization":
            token = self.settings.model_token
            value = token if token.lower().startswith("bearer ") else f"Bearer {token}"
            return {"Content-Type": "application/json", "Authorization": value}
        if header.lower() != "token":
            raise ValueError("MODEL_AUTH_HEADER must be token or Authorization")
        return {"Content-Type": "application/json", "token": self.settings.model_token}

    def _complete_json(self, system_prompt: str, user_content: str) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        if self.settings.model_mock_mode:
            result = self._mock_response(system_prompt, user_content)
            self._record_generation(started_at, result, {})
            return result
        if not self.settings.model_token:
            raise RuntimeError("MODEL_TOKEN is not configured")
        max_retries = max(int(self.settings.model_max_retries), 0)
        request_body = {
            "model": self.settings.model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if self.settings.model_json_object_mode:
            request_body["response_format"] = {"type": "json_object"}
        if (self.settings.model_intent_schema_mode
                and system_prompt.partition("\n")[0].strip() == "PROMPT_ID=intent"):
            schema = IntentResult.model_json_schema()
            schema["required"] = list(schema["properties"])
            schema["additionalProperties"] = False
            pick = schema["$defs"]["PickIntent"]
            pick["required"] = list(pick["properties"])
            pick["additionalProperties"] = False
            request_body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "customer_intent", "schema": schema},
            }
        try:
            with httpx.Client(trust_env=not self.settings.model_bypass_proxy) as client:
                for attempt in range(max_retries + 1):
                    response = client.post(
                        self.settings.model_api_url,
                        headers=self._headers(),
                        json=request_body,
                        timeout=self.settings.model_timeout_seconds,
                    )
                    payload = self._response_payload(response)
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
                    try:
                        content = payload["choices"][0]["message"]["content"]
                    except (KeyError, IndexError, TypeError) as exc:
                        raise RuntimeError(f"unexpected model response: {payload}") from exc
                    result = self._parse_json(content)
                    self._record_generation(started_at, result, payload.get("usage") or {})
                    return result
        except Exception as exc:
            self._record_generation(started_at, None, {}, error=exc)
            raise
        raise RuntimeError("model request exhausted retries")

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
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"model returned non-JSON response: {response.text[:500]!r}") from exc
        return payload if isinstance(payload, dict) else {"payload": payload}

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
        text = str(content or "").strip()
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("model output must be a JSON object")
        return parsed

    @staticmethod
    def _mock_response(system_prompt: str, user_content: str) -> dict[str, Any]:
        marker = system_prompt.splitlines()[0].strip()
        query = user_content.lower()
        if marker == "PROMPT_ID=boundary":
            if any(word in query for word in ("投诉", "赔付", "金额", "封号", "冻结")):
                return {"decision": "transfer", "risk_level": "high", "reason_code": "HIGH_RISK", "confidence": 0.95}
            return {"decision": "answer", "risk_level": "low", "reason_code": "IN_SCOPE", "confidence": 0.9}
        if marker == "PROMPT_ID=intent":
            excluded = any(word in query for word in ("售后", "投诉", "退款", "退货", "维修", "人工", "订单"))
            inquiry = any(word in query for word in ("多少钱", "什么价", "保修", "怎么下单", "还有货"))
            refine = any(word in query for word in ("太贵", "换成", "改成", "预算", "256g", "512g"))
            start = any(word in query for word in ("挑货", "选货", "找货", "帮我找", "帮我选", "推荐几"))
            action = "none" if excluded else "refine" if refine else "start" if start else "inquiry" if inquiry else "none"
            intent = "smart_pick" if action in {"start", "refine"} else "price_query" if action == "inquiry" else "platform_membership"
            return {
                "resolved_query": user_content,
                "primary_intent": intent,
                "secondary_intents": [],
                "entities": {},
                "missing_slots": [],
                "confidence": 0.8,
                "pick_intent": {"action": action, "confidence": 0.9 if action != "none" else 0.8, "reason": "mock intent classification"},
            }
        if marker == "PROMPT_ID=skill_router":
            skill_id = "transaction_risk" if "transaction_risk" in query else "platform_membership"
            return {"skill_id": skill_id, "confidence": 0.8, "reason": "mock route"}
        if marker == "PROMPT_ID=query_planner":
            return {"rewritten_queries": [user_content[-500:]], "filters": {}, "top_k": 10}
        if marker == "PROMPT_ID=retrieval_grader":
            return {"sufficient": True, "conflict": False, "retry": False, "reason": "mock retrieval"}
        if marker == "PROMPT_ID=answer_generator":
            return {"reply": "这是本地 AI Runtime 的模拟回复。", "confidence": 0.8, "evidence_ids": []}
        if marker == "PROMPT_ID=answer_verifier":
            return {"passed": True, "risk_level": "low", "needs_handoff": False, "reason": "mock verified"}
        return {}
