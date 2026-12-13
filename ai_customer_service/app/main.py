import logging
import time
import threading
import uuid
from datetime import date, datetime
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, Response

from .config import get_settings
from .auth import generation_context
from .graph import OnlineReplyGraph, RUNTIME_GRAPH_VERSION
from .flow_metadata import flow_metadata
from .knowledge_broadcast_service import KnowledgeBroadcastService
from .knowledge_broadcast_config import KnowledgeBroadcastConfig
from .knowledge_broadcast_feishu import BroadcastFeishuClient, BroadcastFeishuError
from .knowledge_gap_service import CandidateConflictError, KnowledgeGapService
from .knowledge_review_config import KnowledgeReviewConfig
from .knowledge_source import KnowledgeSourceSelection
from .langfuse_observability import LangfuseObservability
from .quality_observations import QualityObservationService, report_markdown
from .schemas import (
    CandidateEditRequest,
    CandidatePublishRequest,
    CandidateRejectRequest,
    CandidateRollbackRequest,
    ChatRequest,
    ChatResponse,
    ConversationHumanReplySubmission,
    HumanReplySubmission,
    KnowledgeGapCaptureRequest,
    KnowledgeReviewSettingsUpdate,
    KnowledgeSourceUpdate,
    KnowledgeBroadcastSettingsUpdate,
    ReplyFeedbackEvent,
    SupportDraftDecision,
    SupportDraftRetry,
)
from .trace_service import TraceService
from .reply_feedback import ReplyFeedbackConflictError, ReplyFeedbackNotFoundError
from .retrieval_media import RetrievalMediaStore, trace_images, trace_image_references
from .input_images import ChatBodyLimitMiddleware, InputImageError, prepare_input_images, redact_image_data, trace_input_images
from .message_context import normalize_context


logger = logging.getLogger(__name__)
settings = get_settings()
langfuse_observability = LangfuseObservability(settings)
trace_service = TraceService(settings.database_url, observability=langfuse_observability)
runtime_graph: OnlineReplyGraph | None = None
review_config = KnowledgeReviewConfig(settings)
knowledge_gap_service = KnowledgeGapService(settings, review_config)
quality_observations = QualityObservationService(settings.database_url)
broadcast_config = KnowledgeBroadcastConfig(settings)
broadcast_service = KnowledgeBroadcastService(settings, config=broadcast_config)
KNOWLEDGE_REVIEW_PATH = Path(__file__).with_name("knowledge_review.html")
TEST_CONSOLE_PATH = Path(__file__).with_name("test_console.html")
TRACE_CONSOLE_PATH = Path(__file__).with_name("trace_console.html")
TRACE_LIST_PATH = Path(__file__).with_name("trace_list.html")
FLOW_CONSOLE_PATH = Path(__file__).with_name("flow_console.html")
LEGACY_PATH = Path(__file__).with_name("legacy")
LEGACY_TRACE_CONSOLE_PATH = LEGACY_PATH / "trace_console.html"
LEGACY_TRACE_LIST_PATH = LEGACY_PATH / "trace_list.html"
LEGACY_FLOW_CONSOLE_PATH = LEGACY_PATH / "flow_console.html"
LEGACY_FLOW_SNAPSHOT_PATH = LEGACY_PATH / "flow_v1.json"


@asynccontextmanager
async def lifespan(_: FastAPI):
    global runtime_graph
    app.state.settings = settings
    await run_in_threadpool(trace_service.initialize)
    await run_in_threadpool(review_config.initialize)
    await run_in_threadpool(knowledge_gap_service.initialize)
    await run_in_threadpool(broadcast_service.initialize)
    runtime_graph = OnlineReplyGraph(settings, trace_service)
    verification_stop = threading.Event()
    verification_thread = threading.Thread(
        target=knowledge_gap_service.run_verification_loop,
        args=(verification_stop,),
        name="knowledge-verification",
        daemon=True,
    )
    if settings.allow_remote_knowledge_writes:
        verification_thread.start()
    draft_stop = threading.Event()
    draft_thread = threading.Thread(target=knowledge_gap_service.support_drafts.run_loop,
                                    args=(draft_stop,), name="support-drafts", daemon=True)
    draft_thread.start()
    try:
        yield
    finally:
        await run_in_threadpool(trace_service.close)
        broadcast_service.stop()
        draft_stop.set()
        draft_thread.join(timeout=2)
        verification_stop.set()
        if verification_thread.ident is not None:
            verification_thread.join(timeout=2)


app = FastAPI(title="Local AI Customer Service Runtime", version="1.0.0", lifespan=lifespan)
app.add_middleware(ChatBodyLimitMiddleware, max_bytes=settings.input_images_request_max_bytes)


@app.get("/test", response_class=HTMLResponse, include_in_schema=False)
def test_console():
    return HTMLResponse(TEST_CONSOLE_PATH.read_text(encoding="utf-8"))


@app.get("/knowledge-review", response_class=HTMLResponse, include_in_schema=False)
def knowledge_review_console():
    return HTMLResponse(KNOWLEDGE_REVIEW_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/flow", response_class=HTMLResponse, include_in_schema=False)
def flow_console():
    return HTMLResponse(FLOW_CONSOLE_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/flow/legacy", response_class=HTMLResponse, include_in_schema=False)
def legacy_flow_console():
    return HTMLResponse(LEGACY_FLOW_CONSOLE_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/flow/legacy")
def legacy_flow_design():
    return Response(LEGACY_FLOW_SNAPSHOT_PATH.read_bytes(), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/flow")
def flow_design(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return flow_metadata(settings)


@app.get("/health")
def health():
    review = review_config.snapshot()
    return {
        "status": "ok",
        "graph_version": RUNTIME_GRAPH_VERSION,
        "model": settings.model_name,
        "verification_model": settings.model_for_role("verification").model_name,
        "answer_verification_enabled": settings.answer_verification_enabled,
        "manual_review_required": settings.force_manual_review or not settings.answer_verification_enabled,
        "intent_confidence_threshold": settings.intent_confidence_threshold,
        "manual_review_forced": settings.force_manual_review,
        "model_configured": bool(settings.model_token) or settings.model_mock_mode,
        "model_mock_mode": settings.model_mock_mode,
        "rag_configured": bool(settings.rag_mcp_url and settings.rag_mcp_token) if settings.rag_backend == "mcp" else bool(settings.rag_token),
        "rag_backend": settings.rag_backend,
        "answer_source": "mcp_ask",
        "mcp_ask_configured": bool(settings.rag_mcp_url and settings.rag_mcp_token) or settings.rag_mock_mode,
        "mcp_ask_images_supported": True,
        "rag_mock_mode": settings.rag_mock_mode,
        "knowledge_publish_mode": review["publish_mode"],
        "knowledge_publish_ready": review["readiness"]["ready"],
        "weknora_enabled": settings.weknora_enabled,
        "langfuse": trace_service.observation_status(),
    }


@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest, context: dict = Depends(generation_context)):
    if runtime_graph is None:
        raise HTTPException(status_code=503, detail="runtime is not ready")
    trace_id = str(uuid.uuid4())
    raw_request = request.model_dump(mode="json")
    request_data, cleanup = normalize_context(raw_request)
    try:
        request_data = await run_in_threadpool(prepare_input_images, request_data, trace_id, settings)
        request_data = redact_image_data(request_data)
    except InputImageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    cleanup["image_skip_reasons"].extend(request_data.get("input_image_diagnostics") or [])
    history = request_data.get("recent_messages") or []
    request_data["recent_messages"] = [item for item in history
                                       if str(item.get("content") or "").strip() or item.get("images")]
    cleanup["empty_history_removed"] += len(history) - len(request_data["recent_messages"])
    cleanup["effective_history_count"] = len(request_data["recent_messages"])
    # Account fields are optional record labels, never an authorization gate.
    conversation = dict(request_data.get("conversation") or {})
    conversation["account_id"] = str(conversation.get("account_id") or context["account_id"]).strip() or context["account_id"]
    conversation["binding_id"] = str(conversation.get("binding_id") or context["binding_id"]).strip() or context["binding_id"]
    request_data["conversation"] = conversation
    recorded_request = redact_image_data(raw_request)
    recorded_request["conversation"] = conversation
    recorded_request["normalized_context"] = {
        "current_message": request_data["current_message"],
        "recent_messages": request_data.get("recent_messages") or [],
    }
    recorded_request["context_cleanup"] = cleanup
    recorded_request["input_image_diagnostics"] = request_data.get("input_image_diagnostics") or []
    started = time.perf_counter()
    await run_in_threadpool(
        trace_service.create, trace_id, recorded_request, RUNTIME_GRAPH_VERSION, workflow_generation="merged",
    )
    initial_state = {"trace_id": trace_id, "node_sequence": 0, "request": request_data, "context_cleanup": cleanup}
    state = await run_in_threadpool(runtime_graph.invoke, initial_state)
    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    await run_in_threadpool(trace_service.finish, trace_id, state, elapsed_ms)
    review_status, gap_id = "not_needed", ""
    if state.get("knowledge_gap"):
        review_status = "failed"
        try:
            gap = await run_in_threadpool(
                knowledge_gap_service.capture_from_state, trace_id, request_data, state,
                conversation["account_id"], conversation["binding_id"],
            )
            if gap:
                review_status, gap_id = "captured", str(gap["gap_id"])
        except Exception as exc:
            logger.warning("Knowledge review capture failed: trace_id=%s error_type=%s", trace_id, type(exc).__name__)
    response = trace_service.response_from_state(state)
    response.update(knowledge_review_status=review_status, knowledge_gap_id=gap_id)
    return ChatResponse.model_validate(response)


@app.post("/api/reply-feedback")
async def reply_feedback(body: ReplyFeedbackEvent, response: Response):
    response.headers["Cache-Control"] = "no-store"
    # Body scope fields, like /api/chat conversation fields, are record labels
    # rather than a verified principal. Never infer authorization from them.
    service = getattr(trace_service, "reply_feedback", None)
    if service is None:
        raise HTTPException(status_code=503, detail="reply feedback is not ready")
    try:
        return await run_in_threadpool(service.record, body)
    except ReplyFeedbackNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ReplyFeedbackConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.get("/traces", response_class=HTMLResponse, include_in_schema=False)
def trace_list_console():
    return HTMLResponse(TRACE_LIST_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/traces")
async def trace_list(
    response: Response,
    started_after: datetime | None = None, started_before: datetime | None = None,
    account_id: str = Query(default="", max_length=256),
    status: str = "", final_action: str = "", q: str = Query(default="", max_length=500),
    page: int = Query(default=1, ge=1, le=1000000), page_size: int = Query(default=25, ge=1, le=100),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await run_in_threadpool(
            trace_service.list_traces, started_after=started_after, started_before=started_before,
            account_id=account_id, status=status, final_action=final_action, q=q, page=page, page_size=page_size,
            workflow_generation="merged",
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/traces/accounts")
async def trace_accounts(response: Response, q: str = Query(default="", max_length=256), limit: int = Query(default=200, ge=1, le=200)):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(trace_service.list_accounts, q=q, limit=limit, workflow_generation="merged")


@app.get("/traces/legacy", response_class=HTMLResponse, include_in_schema=False)
def legacy_trace_list_console():
    return HTMLResponse(LEGACY_TRACE_LIST_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/legacy/traces")
async def legacy_trace_list(
    response: Response,
    started_after: datetime | None = None, started_before: datetime | None = None,
    account_id: str = Query(default="", max_length=256),
    status: str = "", final_action: str = "", q: str = Query(default="", max_length=500),
    page: int = Query(default=1, ge=1, le=1000000), page_size: int = Query(default=25, ge=1, le=100),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await run_in_threadpool(
            trace_service.list_traces, started_after=started_after, started_before=started_before,
            account_id=account_id, status=status, final_action=final_action, q=q, page=page, page_size=page_size,
            workflow_generation="legacy",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/legacy/traces/accounts")
async def legacy_trace_accounts(response: Response, q: str = Query(default="", max_length=256), limit: int = Query(default=200, ge=1, le=200)):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(trace_service.list_accounts, q=q, limit=limit, workflow_generation="legacy")


@app.get("/traces/legacy/{trace_id}", response_class=HTMLResponse, include_in_schema=False)
def legacy_trace_console(trace_id: str):
    return HTMLResponse(LEGACY_TRACE_CONSOLE_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/legacy/traces/{trace_id}")
async def legacy_trace(trace_id: str, response: Response, identity: dict = Depends(generation_context)):
    response.headers["Cache-Control"] = "no-store"
    result = await run_in_threadpool(trace_service.get, trace_id)
    if not result or result["trace"].get("workflow_generation", "legacy") != "legacy":
        raise HTTPException(status_code=404, detail="trace not found")
    gap = await run_in_threadpool(
        knowledge_gap_service.find_gap_for_trace, trace_id, identity["account_id"], identity["binding_id"]
    )
    return {**result, "knowledge_gap": gap} if gap else result


@app.get("/traces/{trace_id}", response_class=HTMLResponse, include_in_schema=False)
def trace_console(trace_id: str):
    return HTMLResponse(TRACE_CONSOLE_PATH.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/traces/{trace_id}")
async def trace(trace_id: str, response: Response, identity: dict = Depends(generation_context)):
    response.headers["Cache-Control"] = "no-store"
    result = await run_in_threadpool(trace_service.get, trace_id)
    if not result:
        raise HTTPException(status_code=404, detail="trace not found")
    gap = await run_in_threadpool(
        knowledge_gap_service.find_gap_for_trace, trace_id, identity["account_id"], identity["binding_id"]
    )
    if gap:
        result = {**result, "knowledge_gap": gap}
    inputs = trace_input_images(result)
    if inputs:
        result = {**result, "input_images": [{**image, "url": f"/api/traces/{trace_id}/input-media/{image['asset_id']}"}
                                            for image in inputs]}
    images = trace_images(result)
    if images:
        result = {**result, "evidence_images": [{**image, "url": f"/api/traces/{trace_id}/media/{image['asset_id']}"}
                                               for image in images]}
    references = trace_image_references(result)
    if references:
        result = {**result, "evidence_image_references": references}
    return result


@app.get("/api/traces/{trace_id}/input-media/{asset_id}")
async def trace_input_image(trace_id: str, asset_id: str, identity: dict = Depends(generation_context)):
    try:
        path = RetrievalMediaStore(settings.input_media_dir).path(trace_id, asset_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="image not found") from None
    result = await run_in_threadpool(trace_service.get, trace_id)
    image = next((item for item in trace_input_images(result or {}) if item["asset_id"] == asset_id), None)
    if image is None or not path.is_file():
        raise HTTPException(status_code=404, detail="image not found")
    return FileResponse(path, media_type=image["mime_type"],
                        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'none'; sandbox"})


@app.get("/api/traces/{trace_id}/media/{asset_id}")
async def trace_image(trace_id: str, asset_id: str, identity: dict = Depends(generation_context)):
    try:
        path = RetrievalMediaStore(settings.retrieval_media_dir).path(trace_id, asset_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="image not found") from None
    result = await run_in_threadpool(trace_service.get, trace_id)
    image = next((item for item in trace_images(result or {}) if item["asset_id"] == asset_id), None)
    if image is None or not path.is_file():
        raise HTTPException(status_code=404, detail="image not found")
    return FileResponse(path, media_type=image["mime_type"],
                        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'none'; sandbox"})


@app.get("/api/handoff-events")
async def handoff_events(
    window: str = "24h", reason: str = "", limit: int = Query(default=100, ge=1, le=200),
    identity: dict = Depends(generation_context),
):
    try:
        return await run_in_threadpool(
            trace_service.list_handoffs, identity["account_id"], identity["binding_id"], window, reason, limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/quality-observations")
async def quality_observation_list(
    window: str = "24h", limit: int = Query(default=200, ge=1, le=500),
    identity: dict = Depends(generation_context),
):
    try:
        return await run_in_threadpool(
            quality_observations.list, identity["account_id"], identity["binding_id"], window, limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/quality-observations/export")
async def quality_observation_export(
    window: str = "24h", limit: int = Query(default=500, ge=1, le=500),
    identity: dict = Depends(generation_context),
):
    try:
        report = await run_in_threadpool(
            quality_observations.list, identity["account_id"], identity["binding_id"], window, limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    filename = f"ai-customer-quality-{window}.md"
    return Response(
        report_markdown(report), media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/knowledge-gaps")
async def knowledge_gaps(status: str = "", limit: int = 100, identity: dict = Depends(generation_context)):
    return {
        "items": await run_in_threadpool(knowledge_gap_service.list_gaps, status, limit, identity["account_id"], identity["binding_id"]),
        "stats": await run_in_threadpool(knowledge_gap_service.stats, identity["account_id"], identity["binding_id"]),
    }


@app.post("/api/knowledge-gaps/capture")
async def capture_knowledge_gap(body: KnowledgeGapCaptureRequest, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(knowledge_gap_service.capture_trace, body.trace_id, body.reason, identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/knowledge-gaps/support-draft")
async def support_draft(trace_id: str, identity: dict = Depends(generation_context)):
    return await run_in_threadpool(knowledge_gap_service.support_drafts.lookup, trace_id, identity["account_id"], identity["binding_id"])


@app.get("/api/knowledge-review/draft-metrics")
async def support_draft_metrics(identity: dict = Depends(generation_context)):
    return await run_in_threadpool(knowledge_gap_service.support_drafts.metrics, identity["account_id"], identity["binding_id"])


@app.post("/api/knowledge-gaps/{gap_id}/draft-decision")
async def support_draft_decision(gap_id: str, body: SupportDraftDecision, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(knowledge_gap_service.support_drafts.decide, gap_id, body.model_dump(), identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="gap not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/knowledge-gaps/{gap_id}/draft-retry")
async def support_draft_retry(gap_id: str, body: SupportDraftRetry, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(knowledge_gap_service.support_drafts.retry, gap_id, body.revision, identity["account_id"], identity["binding_id"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/knowledge-gaps/{gap_id}/human-reply")
async def submit_gap_human_reply(gap_id: str, body: HumanReplySubmission, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(
            knowledge_gap_service.submit_human_reply,
            gap_id,
            body.reply,
            body.used_extra_data,
            body.source_note,
            body.source_message_id,
            identity["account_id"],
            identity["binding_id"],
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/human-replies")
async def submit_conversation_human_reply(body: ConversationHumanReplySubmission, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(
            knowledge_gap_service.submit_human_reply_by_conversation,
            body.conversation_id,
            body.reply,
            body.used_extra_data,
            body.source_note,
            body.source_message_id,
            body.gap_id,
            body.event_id,
            body.trace_id,
            identity["account_id"],
            identity["binding_id"],
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/knowledge-candidates")
async def knowledge_candidates(status: str = "", limit: int = 100, identity: dict = Depends(generation_context)):
    return {
        "items": await run_in_threadpool(knowledge_gap_service.list_candidates, status, limit, identity["account_id"], identity["binding_id"]),
        "stats": await run_in_threadpool(knowledge_gap_service.stats, identity["account_id"], identity["binding_id"]),
    }


@app.get("/api/knowledge-review/settings")
async def knowledge_review_settings(identity: dict = Depends(generation_context)):
    return review_config.business_snapshot(identity["account_id"], identity["binding_id"])


@app.get("/api/knowledge-review/source")
async def knowledge_source(identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(KnowledgeSourceSelection(settings).snapshot, identity["account_id"], identity["binding_id"])
    except PermissionError:
        return KnowledgeSourceSelection.unavailable_snapshot()


@app.put("/api/knowledge-review/source")
async def switch_knowledge_source(body: KnowledgeSourceUpdate, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(KnowledgeSourceSelection(settings).update, body.mode, identity["account_id"], identity["binding_id"])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.put("/api/knowledge-review/settings")
async def update_knowledge_review_settings(
    body: KnowledgeReviewSettingsUpdate,
    identity: dict = Depends(generation_context),
):
    if settings.weknora_enabled or settings.knowledge_business_groups_json != "[]":
        raise HTTPException(status_code=403, detail="共享知识配置由服务端管理")
    try:
        values = body.model_dump(exclude={"confirm"})
        await run_in_threadpool(
            review_config.update, values, identity["account_id"], identity["binding_id"]
        )
        return review_config.business_snapshot(identity["account_id"], identity["binding_id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/knowledge-candidates/{candidate_id}")
async def save_knowledge_candidate(candidate_id: str, body: CandidateEditRequest, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(
            knowledge_gap_service.save_candidate, candidate_id, body.model_dump(), identity["account_id"], identity["binding_id"],
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="candidate not found") from exc
    except CandidateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/knowledge-candidates/{candidate_id}/publish")
async def publish_knowledge_candidate(candidate_id: str, body: CandidatePublishRequest, identity: dict = Depends(generation_context)):
    if not settings.allow_remote_knowledge_writes:
        return {"simulated": True, "written": False, "message": "模拟：写入成功"}
    try:
        edits = body.model_dump(exclude={"confirm"}, exclude_none=True)
        return await run_in_threadpool(knowledge_gap_service.publish_candidate, candidate_id, edits, identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/knowledge-candidates/{candidate_id}/verify")
async def verify_knowledge_candidate(candidate_id: str, identity: dict = Depends(generation_context)):
    if not settings.allow_remote_knowledge_writes:
        return {"simulated": True, "written": False, "message": "测试模式：已跳过线上发布验证"}
    try:
        return await run_in_threadpool(
            knowledge_gap_service.verify_candidate,
            candidate_id,
            identity["account_id"],
            identity["binding_id"],
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/knowledge-candidates/{candidate_id}/reject")
async def reject_knowledge_candidate(candidate_id: str, body: CandidateRejectRequest, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(knowledge_gap_service.reject_candidate, candidate_id, body.reason, identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/knowledge-candidates/{candidate_id}/rollback")
async def rollback_knowledge_candidate(candidate_id: str, body: CandidateRollbackRequest, identity: dict = Depends(generation_context)):
    if not settings.allow_remote_knowledge_writes:
        return {"simulated": True, "written": False, "message": "模拟：回滚成功"}
    try:
        return await run_in_threadpool(
            knowledge_gap_service.rollback_candidate, candidate_id, body.reason, identity["account_id"], identity["binding_id"]
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/knowledge-broadcast/settings")
async def knowledge_broadcast_settings(identity: dict = Depends(generation_context)):
    return await run_in_threadpool(broadcast_config.snapshot)


@app.get("/api/knowledge-broadcast/groups")
async def knowledge_broadcast_groups(identity: dict = Depends(generation_context)):
    try:
        return {"items": await run_in_threadpool(BroadcastFeishuClient(settings).groups)}
    except BroadcastFeishuError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/knowledge-broadcast/check")
async def knowledge_broadcast_check(chat_id: str, identity: dict = Depends(generation_context)):
    try:
        return await run_in_threadpool(BroadcastFeishuClient(settings).check, chat_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BroadcastFeishuError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.put("/api/knowledge-broadcast/settings")
async def update_knowledge_broadcast_settings(
    body: KnowledgeBroadcastSettingsUpdate, identity: dict = Depends(generation_context),
):
    try:
        values = broadcast_config.normalize(body.model_dump(exclude={"confirm"}))
        if values["delivery_mode"] == "group" and values["enabled"]:
            group = await run_in_threadpool(BroadcastFeishuClient(settings).check, values["chat_id"])
            values["chat_name"] = group["name"]
        elif values["enabled"] and not settings.knowledge_broadcast_webhook:
            raise ValueError("服务端未配置原 Webhook，请选择播报群聊")
        return await run_in_threadpool(broadcast_config.update, values, identity["account_id"], identity["binding_id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BroadcastFeishuError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/knowledge-broadcast")
async def knowledge_broadcast(report_date: str = "", force: bool = False, identity: dict = Depends(generation_context)):
    try:
        selected = date.fromisoformat(report_date) if report_date else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="report_date must be YYYY-MM-DD") from exc
    try:
        return await run_in_threadpool(broadcast_service.send, selected, force=force)
    except (httpx.HTTPError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail="播报失败，请检查服务端网络、应用权限及群配置") from exc
