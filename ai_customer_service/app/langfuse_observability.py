import base64
import hashlib
import json
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

from .config import Settings
from .quality_observations import finite_score, intent_text, knowledge_view


SendBatch = Callable[[str, dict[str, str], bytes, float], None]


class LangfuseObservability:
    """Best-effort OTLP exporter that never blocks the reply path."""

    def __init__(self, settings: Settings, sender: SendBatch | None = None):
        self.settings = settings
        self.enabled = bool(settings.langfuse_enabled)
        self.configured = bool(
            self.enabled
            and settings.langfuse_public_key.strip()
            and settings.langfuse_secret_key.strip()
            and self._valid_host(settings.langfuse_host)
        )
        self._sender = sender or self._send_batch
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(
            maxsize=max(10, int(settings.langfuse_queue_size))
        )
        self._pending: dict[str, dict[str, Any]] = {}
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_error = ""
        self._dropped_events = 0
        self._dropped_scores = 0
        self._current_trace: ContextVar[str] = ContextVar("langfuse_trace_id", default="")
        self._current_node: ContextVar[str] = ContextVar("langfuse_node_id", default="")

    @staticmethod
    def _valid_host(value: str) -> bool:
        parsed = urlparse(str(value or "").strip())
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    @staticmethod
    def _trace_id(runtime_trace_id: str) -> str:
        try:
            return uuid.UUID(str(runtime_trace_id)).hex
        except (ValueError, TypeError, AttributeError):
            return hashlib.sha256(str(runtime_trace_id).encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _span_id(seed: str | None = None) -> str:
        if seed:
            return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
        return uuid.uuid4().hex[:16]

    @staticmethod
    def _unix_nano(value: datetime | None = None) -> str:
        if value is None:
            return str(time.time_ns())
        return str(int(value.astimezone(timezone.utc).timestamp() * 1_000_000_000))

    def start(self) -> None:
        if not self.configured or self._worker is not None:
            return
        self._worker = threading.Thread(target=self._run, name="langfuse-export", daemon=True)
        self._worker.start()

    def close(self) -> None:
        if not self._worker:
            return
        self._stop.set()
        self._worker.join(timeout=max(float(self.settings.langfuse_flush_interval_seconds) * 2, 2.0))
        self._worker = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "configured": self.configured,
                "healthy": self.configured and not self._last_error,
                "queue_depth": self._queue.qsize(),
                "dropped_events": self._dropped_events,
                "dropped_scores": self._dropped_scores,
                "last_error": self._last_error,
            }

    def create_trace(self, runtime_trace_id: str, request: dict[str, Any], graph_version: str) -> None:
        if not self.configured:
            return
        trace_id = self._trace_id(runtime_trace_id)
        conversation = request.get("conversation") or {}
        current = request.get("current_message") or {}
        metadata = {
            "runtime_trace_id": runtime_trace_id,
            "account_id": str(conversation.get("account_id") or ""),
            "binding_id": str(conversation.get("binding_id") or ""),
            "conversation_type": str(conversation.get("conversation_type") or ""),
            "simulation": bool(conversation.get("simulation_mode")),
            "graph_version": graph_version,
        }
        attributes = {
            "langfuse.trace.name": "ai-runtime-chat",
            "langfuse.trace.session.id": self._opaque_id(conversation.get("conversation_id")),
            "langfuse.trace.tags": json.dumps([
                "ai-runtime", "simulation" if conversation.get("simulation_mode") else "real"
            ]),
            "langfuse.trace.metadata": json.dumps(metadata, ensure_ascii=False),
            "langfuse.release": str(graph_version or ""),
            "langfuse.environment": str(self.settings.langfuse_environment or "production"),
            "langfuse.observation.type": "span",
        }
        if self.settings.langfuse_capture_content or self.settings.langfuse_quality_content:
            attributes["langfuse.observation.input"] = json.dumps(
                {"message": str(current.get("content") or "")[:4000]}, ensure_ascii=False
            )
        with self._lock:
            self._pending[trace_id] = {
                "root_span_id": self._span_id(trace_id + ":root"),
                "start_time": self._unix_nano(),
                "attributes": attributes,
                "children": [],
                "scores": [],
            }

    def record_node(
        self,
        runtime_trace_id: str,
        sequence: int,
        node_name: str,
        elapsed_ms: int,
        output_data: dict[str, Any] | None,
        error: dict[str, Any] | None,
    ) -> None:
        if not self.configured:
            return
        trace_id = self._trace_id(runtime_trace_id)
        end_ns = time.time_ns()
        span_id = self._span_id()
        span = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": node_name,
            "kind": 1,
            "startTimeUnixNano": str(end_ns - max(elapsed_ms, 0) * 1_000_000),
            "endTimeUnixNano": str(end_ns),
            "attributes": self._attributes({
                "langfuse.observation.type": "span",
                "langfuse.observation.metadata": json.dumps(
                    {"sequence": sequence, "elapsed_ms": elapsed_ms}, ensure_ascii=False
                ),
                "langfuse.observation.output": json.dumps(
                    self._node_summary(node_name, output_data or {}), ensure_ascii=False
                ),
            }),
            "status": self._status(error),
        }
        self._append_child(trace_id, span)
        if node_name == "retrieval":
            self._record_retrieval_observations(trace_id, span_id, end_ns, output_data or {})

    def finish_trace(
        self,
        runtime_trace_id: str,
        state: dict[str, Any],
        response: dict[str, Any],
        elapsed_ms: int,
    ) -> None:
        if not self.configured:
            return
        trace_id = self._trace_id(runtime_trace_id)
        end_ns = time.time_ns()
        with self._lock:
            pending = self._pending.pop(trace_id, None)
        if pending is None:
            pending = {
                "root_span_id": self._span_id(trace_id + ":root"),
                "start_time": str(end_ns - max(elapsed_ms, 0) * 1_000_000),
                "attributes": {"langfuse.trace.name": "ai-runtime-chat"},
                "children": [],
                "scores": [],
            }
        metadata = json.loads(pending["attributes"].get("langfuse.trace.metadata", "{}"))
        metadata.update({
            "runtime_trace_id": runtime_trace_id,
            "elapsed_ms": elapsed_ms,
            "final_action": response.get("final_action"),
            "control_state": response.get("control_state"),
            "knowledge_gap": bool(response.get("knowledge_gap")),
            "risk_level": response.get("risk_level"),
            "skill_id": response.get("skill_id"),
            "retrieved_count": len(response.get("evidence") or []),
            "failed": bool(state.get("error")),
            "intent": intent_text((state.get("intents") or [""])[0]),
        })
        if "workflow" in state:
            metadata["workflow"] = state.get("workflow")
            metadata["decision_source"] = state.get("decision_source") or ""
        pending["attributes"]["langfuse.trace.metadata"] = json.dumps(metadata, ensure_ascii=False)
        pending["attributes"]["langfuse.observation.output"] = json.dumps(
            self._trace_output(response), ensure_ascii=False
        )
        root = {
            "traceId": trace_id,
            "spanId": pending["root_span_id"],
            "name": "ai-runtime-chat",
            "kind": 1,
            "startTimeUnixNano": pending["start_time"],
            "endTimeUnixNano": str(end_ns),
            "attributes": self._attributes(pending["attributes"]),
            "status": self._status(state.get("error")),
        }
        for child in pending["children"]:
            child.setdefault("parentSpanId", pending["root_span_id"])
        self._enqueue({"trace_id": trace_id, "spans": [root, *pending["children"]], "scores": pending["scores"]})

    @contextmanager
    def bind_node(self, runtime_trace_id: str, node_name: str) -> Iterator[None]:
        trace_token = self._current_trace.set(self._trace_id(runtime_trace_id) if self.configured else "")
        node_token = self._current_node.set(str(node_name or ""))
        try:
            yield
        finally:
            self._current_node.reset(node_token)
            self._current_trace.reset(trace_token)

    def record_generation(
        self,
        name: str,
        model: str,
        started_at: datetime,
        output: dict[str, Any] | None,
        usage: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        trace_id = self._current_trace.get()
        if not self.configured or not trace_id:
            return
        attributes: dict[str, Any] = {
            "langfuse.observation.type": "generation",
            "langfuse.observation.model.name": model,
            "langfuse.observation.metadata": json.dumps(
                {"node": self._current_node.get()}, ensure_ascii=False
            ),
            "gen_ai.request.model": model,
        }
        if usage:
            normalized = self._usage(usage)
            attributes["langfuse.observation.usage_details"] = json.dumps(normalized)
            if "input" in normalized:
                attributes["gen_ai.usage.input_tokens"] = normalized["input"]
            if "output" in normalized:
                attributes["gen_ai.usage.output_tokens"] = normalized["output"]
        if self.settings.langfuse_capture_content and output is not None:
            attributes["langfuse.observation.output"] = json.dumps(output, ensure_ascii=False)
        span = {
            "traceId": trace_id,
            "spanId": self._span_id(),
            "name": name or self._current_node.get() or "model-generation",
            "kind": 1,
            "startTimeUnixNano": self._unix_nano(started_at),
            "endTimeUnixNano": self._unix_nano(),
            "attributes": self._attributes(attributes),
            "status": self._status(error),
        }
        self._append_child(trace_id, span)

    def _append_child(self, trace_id: str, span: dict[str, Any]) -> None:
        with self._lock:
            pending = self._pending.get(trace_id)
            if pending is not None:
                pending["children"].append(span)

    def _append_score(self, trace_id: str, score: dict[str, Any]) -> None:
        with self._lock:
            pending = self._pending.get(trace_id)
            if pending is not None:
                pending["scores"].append(score)

    def _record_retrieval_observations(
        self, trace_id: str, retrieval_span_id: str, end_ns: int, output: dict[str, Any]
    ) -> None:
        documents = [document for document in (output.get("retrieved_documents") or []) if isinstance(document, dict)]
        top1: dict[str, float] = {}
        for document in documents:
            backend = str(document.get("backend") or "legacy")
            score = finite_score(
                document.get("provider_score") if "provider_score" in document else document.get("score")
            )
            if score is not None:
                top1[backend] = max(score, top1.get(backend, score))
        for backend, score in top1.items():
            self._append_score(trace_id, {
                "id": self._opaque_id(f"{retrieval_span_id}:{backend}:similarity"),
                "traceId": trace_id, "observationId": retrieval_span_id,
                "name": f"retrieval_{backend}_top1_similarity", "value": score, "dataType": "NUMERIC",
            })
        for query_index, diagnostic in enumerate(output.get("retrieval_diagnostics") or [], 1):
            if not isinstance(diagnostic, dict):
                continue
            for backend, status in (diagnostic.get("backends") or {}).items():
                status = status if isinstance(status, dict) else {}
                success = bool(status.get("ok"))
                latency_ms = max(0, int(status.get("latency_ms") or 0))
                tool_span_id = self._span_id()
                details = {
                    "tool_name": f"{backend}.search", "success": success,
                    "duration_ms": latency_ms, "result_count": int(status.get("result_count") or 0),
                    "error_type": str(status.get("error") or ""), "query_index": query_index,
                }
                self._append_child(trace_id, {
                    "traceId": trace_id, "spanId": tool_span_id, "parentSpanId": retrieval_span_id,
                    "name": f"tool:{backend}.search", "kind": 3,
                    "startTimeUnixNano": str(end_ns - latency_ms * 1_000_000), "endTimeUnixNano": str(end_ns),
                    "attributes": self._attributes({
                        "langfuse.observation.type": "tool",
                        "langfuse.observation.metadata": json.dumps(details, ensure_ascii=False),
                        "langfuse.observation.output": json.dumps(details, ensure_ascii=False),
                        "tool.name": details["tool_name"], "tool.success": success,
                    }),
                    "status": {"code": 1 if success else 2, "message": details["error_type"]},
                })
                self._append_score(trace_id, {
                    "id": self._opaque_id(f"{tool_span_id}:success"), "traceId": trace_id,
                    "observationId": tool_span_id, "name": "tool_call_success",
                    "value": 1 if success else 0, "dataType": "NUMERIC",
                })

    def _trace_output(self, response: dict[str, Any]) -> dict[str, Any]:
        result = {
            "final_action": response.get("final_action"),
            "control_state": response.get("control_state"),
            "knowledge_gap": bool(response.get("knowledge_gap")),
            "knowledge_gap_reason": response.get("knowledge_gap_reason"),
            "confidence": response.get("confidence"),
            "risk_level": response.get("risk_level"),
            "reason": response.get("reason"),
            "skill_id": response.get("skill_id"),
            "decision_summary": response.get("decision_summary"),
        }
        if self.settings.langfuse_capture_content or self.settings.langfuse_quality_content:
            result["reply"] = response.get("reply")
        return result

    def _node_summary(self, node_name: str, output: dict[str, Any]) -> dict[str, Any]:
        allowed = (
            "final_action", "control_state", "answer_level", "needs_handoff",
            "knowledge_gap", "knowledge_gap_reason", "confidence", "risk_level",
            "reason", "skill_id", "retrieval_retry_count", "generation_retry_count",
            "workflow", "decision_source",
        )
        result = {key: output.get(key) for key in allowed if key in output}
        if node_name in {"event_understanding", "understand_and_decide"}:
            intents = [str(value) for value in (output.get("intents") or [])]
            result["predicted_intent"] = intent_text(intents[0] if intents else "")
            result["secondary_intents"] = [intent_text(value) for value in intents[1:]]
        if "retrieved_documents" in output:
            result["retrieved_count"] = len(output.get("retrieved_documents") or [])
            if self.settings.langfuse_quality_content:
                result["retrieved_knowledge"] = [
                    knowledge_view(document) for document in (output.get("retrieved_documents") or [])[:20]
                    if isinstance(document, dict)
                ]
        return result

    @staticmethod
    def _usage(usage: dict[str, Any]) -> dict[str, int]:
        mapping = {
            "input": usage.get("prompt_tokens") or usage.get("input_tokens"),
            "output": usage.get("completion_tokens") or usage.get("output_tokens"),
            "total": usage.get("total_tokens"),
        }
        return {key: int(value) for key, value in mapping.items() if isinstance(value, (int, float))}

    @staticmethod
    def _opaque_id(value: Any) -> str:
        text = str(value or "").strip()
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24] if text else ""

    @staticmethod
    def _attributes(values: dict[str, Any]) -> list[dict[str, Any]]:
        result = []
        for key, value in values.items():
            if value in (None, ""):
                continue
            if isinstance(value, bool):
                otlp_value = {"boolValue": value}
            elif isinstance(value, int):
                otlp_value = {"intValue": str(value)}
            elif isinstance(value, float):
                otlp_value = {"doubleValue": value}
            else:
                otlp_value = {"stringValue": str(value)}
            result.append({"key": key, "value": otlp_value})
        return result

    @staticmethod
    def _status(error: Any) -> dict[str, Any]:
        if not error:
            return {"code": 1}
        message = str(error.get("message") if isinstance(error, dict) else error)[:1000]
        return {"code": 2, "message": message}

    def _enqueue(self, trace: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait(trace)
        except queue.Full:
            with self._lock:
                self._dropped_events += 1

    def _run(self) -> None:
        interval = max(float(self.settings.langfuse_flush_interval_seconds), 0.2)
        batch_size = max(1, min(int(self.settings.langfuse_batch_size), 100))
        while not self._stop.is_set() or not self._queue.empty():
            traces: list[dict[str, Any]] = []
            try:
                traces.append(self._queue.get(timeout=interval))
            except queue.Empty:
                continue
            while len(traces) < batch_size:
                try:
                    traces.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                score_error = self._export(traces)
                with self._lock:
                    self._last_error = score_error
            except Exception as exc:
                with self._lock:
                    self._last_error = self._safe_error(exc)
                    self._dropped_events += len(traces)
            finally:
                for _ in traces:
                    self._queue.task_done()

    def _export(self, traces: list[dict[str, Any]]) -> str:
        token = base64.b64encode(
            f"{self.settings.langfuse_public_key}:{self.settings.langfuse_secret_key}".encode("utf-8")
        ).decode("ascii")
        headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
        spans = [span for trace in traces for span in trace.get("spans", [])]
        payload = json.dumps({
            "resourceSpans": [{
                "resource": {"attributes": self._attributes({"service.name": "ai-runtime"})},
                "scopeSpans": [{"scope": {"name": "ai-runtime"}, "spans": spans}],
            }]
        }, ensure_ascii=False).encode("utf-8")
        base = self.settings.langfuse_host.strip().rstrip("/")
        if spans:
            self._sender(base + "/api/public/otel/v1/traces", headers, payload,
                         float(self.settings.langfuse_timeout_seconds))
        score_error = ""
        for score in (score for trace in traces for score in trace.get("scores", [])):
            try:
                self._sender(base + "/api/public/scores", headers,
                             json.dumps(score, ensure_ascii=False).encode("utf-8"),
                             float(self.settings.langfuse_timeout_seconds))
            except Exception as exc:
                score_error = f"score export: {self._safe_error(exc)}"
                with self._lock:
                    self._dropped_scores += 1
        return score_error

    @staticmethod
    def _send_batch(endpoint: str, headers: dict[str, str], payload: bytes, timeout: float) -> None:
        request = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status >= 300:
                raise RuntimeError(f"Langfuse OTLP returned HTTP {response.status}")

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        if isinstance(exc, urllib.error.HTTPError):
            return f"HTTP {exc.code}"
        if isinstance(exc, urllib.error.URLError):
            return "network error"
        return type(exc).__name__
