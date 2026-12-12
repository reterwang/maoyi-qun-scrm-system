import time
import threading
import uuid
from datetime import date
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from fastapi import Depends, FastAPI, HTTPException, Header, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response

from .config import get_settings
from .auth import require_review_identity, signed_scope, chat_identity, smart_pick_scope_allowed
from .business_policy import BusinessPolicies
from .graph import OnlineReplyGraph
from .knowledge_broadcast_service import KnowledgeBroadcastService
from .knowledge_broadcast_config import KnowledgeBroadcastConfig
from .knowledge_broadcast_feishu import BroadcastFeishuClient, BroadcastFeishuError
from .knowledge_gap_service import KnowledgeGapService
from .knowledge_review_config import KnowledgeReviewConfig
from .knowledge_source import KnowledgeSourceSelection
from .langfuse_observability import LangfuseObservability
from .quality_observations import QualityObservationService, report_markdown
from .schemas import (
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
    SupportDraftDecision,
    SupportDraftRetry,
)
from .trace_service import TraceService


settings = get_settings()
langfuse_observability = LangfuseObservability(settings)
trace_service = TraceService(settings.database_url, observability=langfuse_observability)
runtime_graph: OnlineReplyGraph | None = None
review_config = KnowledgeReviewConfig(settings)
knowledge_gap_service = KnowledgeGapService(settings, review_config)
quality_observations = QualityObservationService(settings.database_url)
broadcast_config = KnowledgeBroadcastConfig(settings)
broadcast_service = KnowledgeBroadcastService(settings, config=broadcast_config)
TEST_CONSOLE_PATH = Path(__file__).with_name("test_console.html")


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
        verification_thread.join(timeout=2)


app = FastAPI(title="Local AI Customer Service Runtime", version="1.0.0", lifespan=lifespan)


@app.get("/test", response_class=HTMLResponse, include_in_schema=False)
def test_console():
    return HTMLResponse(TEST_CONSOLE_PATH.read_text(encoding="utf-8"))


@app.get("/health")
def health():
    review = review_config.snapshot()
    return {
        "status": "ok",
        "graph_version": settings.graph_version,
        "model": settings.model_name,
        "manual_review_forced": settings.force_manual_review,
        "model_configured": bool(settings.model_token) or settings.model_mock_mode,
        "model_mock_mode": settings.model_mock_mode,
        "rag_configured": bool(settings.rag_token),
        "rag_mock_mode": settings.rag_mock_mode,
        "knowledge_publish_mode": review["publish_mode"],
        "knowledge_publish_ready": review["readiness"]["ready"],
        "weknora_enabled": settings.weknora_enabled,
        "langfuse": trace_service.observation_status(),
    }


@app.post("/api/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    review_token: str = "",
    authorization: str | None = Header(default=None),
    knowledge_review_token: str | None = Header(default=None, alias="X-Knowledge-Review-Token"),
):
    if runtime_graph is None:
        raise HTTPException(status_code=503, detail="runtime is not ready")
    trace_id = str(uuid.uuid4())
    request_data = request.model_dump(mode="json")
    knowledge_scoped = bool(settings.weknora_enabled or settings.knowledge_business_groups_json != "[]")
    scoped = knowledge_scoped or settings.smart_pick_scope_members_json != "[]"
    scope_token = review_token or str(knowledge_review_token or "")
    pick_only = False
    if scope_token or scoped:
        scope = chat_identity(settings, authorization, scope_token) if scoped else signed_scope(scope_token, settings)
        if scoped:
            try:
                if not knowledge_scoped:
                    raise PermissionError("knowledge scope disabled")
                BusinessPolicies(settings).resolve(scope["account_id"], scope["binding_id"])
            except PermissionError as exc:
                if not smart_pick_scope_allowed(settings, scope, request_data):
                    raise HTTPException(status_code=403, detail="账号尚未授权知识业务组") from exc
                pick_only = True
        conversation = dict(request_data.get("conversation") or {})
        if scoped:
            forbidden = {"business_id", "business_group", "knowledge_base_id", "knowledge_base_ids"}
            if forbidden.intersection(conversation) or forbidden.intersection(request_data):
                raise HTTPException(status_code=403, detail="知识业务与知识库由服务端授权")
            if any(conversation.get(key) not in (None, "", value) for key, value in scope.items()):
                raise HTTPException(status_code=403, detail="请求账号与登录身份不一致")
        conversation.update(scope)
        request_data["conversation"] = conversation
    started = time.perf_counter()
    await run_in_threadpool(trace_service.create, trace_id, request_data, settings.graph_version)
    initial_state = {"trace_id": trace_id, "node_sequence": 0, "request": request_data,
                     "pick_only": pick_only}
    state = await run_in_threadpool(runtime_graph.invoke, initial_state)
    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    await run_in_threadpool(trace_service.finish, trace_id, state, elapsed_ms)
    try:
        conversation = request_data.get("conversation") or {}
        if not pick_only and not (scoped and knowledge_gap_service.conversation_type(conversation) == "simulation"):
            await run_in_threadpool(
                knowledge_gap_service.capture_from_state, trace_id, request_data, state,
                str(conversation.get("account_id") or "").strip(),
                str(conversation.get("binding_id") or "").strip(),
            )
    except Exception:
        pass
    return ChatResponse.model_validate(trace_service.response_from_state(state))


@app.get("/api/traces/{trace_id}")
async def trace(trace_id: str, identity: dict = Depends(require_review_identity)):
    result = await run_in_threadpool(trace_service.get, trace_id)
    if not result:
        raise HTTPException(status_code=404, detail="trace not found")
    gap = await run_in_threadpool(
        knowledge_gap_service.find_gap_for_trace, trace_id, identity["account_id"], identity["binding_id"]
    )
    if not gap:
        raise HTTPException(status_code=404, detail="trace not found")
    return result


@app.get("/api/handoff-events")
async def handoff_events(
    window: str = "24h", reason: str = "", limit: int = Query(default=100, ge=1, le=200),
    identity: dict = Depends(require_review_identity),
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
    identity: dict = Depends(require_review_identity),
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
    identity: dict = Depends(require_review_identity),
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
async def knowledge_gaps(status: str = "", limit: int = 100, identity: dict = Depends(require_review_identity)):
    return {
        "items": await run_in_threadpool(knowledge_gap_service.list_gaps, status, limit, identity["account_id"], identity["binding_id"]),
        "stats": await run_in_threadpool(knowledge_gap_service.stats, identity["account_id"], identity["binding_id"]),
    }


@app.post("/api/knowledge-gaps/capture")
async def capture_knowledge_gap(body: KnowledgeGapCaptureRequest, identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(knowledge_gap_service.capture_trace, body.trace_id, body.reason, identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/knowledge-gaps/support-draft")
async def support_draft(trace_id: str, identity: dict = Depends(require_review_identity)):
    return await run_in_threadpool(knowledge_gap_service.support_drafts.lookup, trace_id, identity["account_id"], identity["binding_id"])


@app.get("/api/knowledge-review/draft-metrics")
async def support_draft_metrics(identity: dict = Depends(require_review_identity)):
    return await run_in_threadpool(knowledge_gap_service.support_drafts.metrics, identity["account_id"], identity["binding_id"])


@app.post("/api/knowledge-gaps/{gap_id}/draft-decision")
async def support_draft_decision(gap_id: str, body: SupportDraftDecision, identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(knowledge_gap_service.support_drafts.decide, gap_id, body.model_dump(), identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="gap not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/knowledge-gaps/{gap_id}/draft-retry")
async def support_draft_retry(gap_id: str, body: SupportDraftRetry, identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(knowledge_gap_service.support_drafts.retry, gap_id, body.revision, identity["account_id"], identity["binding_id"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/knowledge-gaps/{gap_id}/human-reply")
async def submit_gap_human_reply(gap_id: str, body: HumanReplySubmission, identity: dict = Depends(require_review_identity)):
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
async def submit_conversation_human_reply(body: ConversationHumanReplySubmission, identity: dict = Depends(require_review_identity)):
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
async def knowledge_candidates(status: str = "", limit: int = 100, identity: dict = Depends(require_review_identity)):
    return {
        "items": await run_in_threadpool(knowledge_gap_service.list_candidates, status, limit, identity["account_id"], identity["binding_id"]),
        "stats": await run_in_threadpool(knowledge_gap_service.stats, identity["account_id"], identity["binding_id"]),
    }


@app.get("/api/knowledge-review/settings")
async def knowledge_review_settings(identity: dict = Depends(require_review_identity)):
    return review_config.business_snapshot(identity["account_id"], identity["binding_id"])


@app.get("/api/knowledge-review/source")
async def knowledge_source(identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(KnowledgeSourceSelection(settings).snapshot, identity["account_id"], identity["binding_id"])
    except PermissionError:
        return KnowledgeSourceSelection.unavailable_snapshot()


@app.put("/api/knowledge-review/source")
async def switch_knowledge_source(body: KnowledgeSourceUpdate, identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(KnowledgeSourceSelection(settings).update, body.mode, identity["account_id"], identity["binding_id"])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.put("/api/knowledge-review/settings")
async def update_knowledge_review_settings(
    body: KnowledgeReviewSettingsUpdate,
    identity: dict = Depends(require_review_identity),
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


@app.post("/api/knowledge-candidates/{candidate_id}/publish")
async def publish_knowledge_candidate(candidate_id: str, body: CandidatePublishRequest, identity: dict = Depends(require_review_identity)):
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
async def verify_knowledge_candidate(candidate_id: str, identity: dict = Depends(require_review_identity)):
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
async def reject_knowledge_candidate(candidate_id: str, body: CandidateRejectRequest, identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(knowledge_gap_service.reject_candidate, candidate_id, body.reason, identity["account_id"], identity["binding_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/knowledge-candidates/{candidate_id}/rollback")
async def rollback_knowledge_candidate(candidate_id: str, body: CandidateRollbackRequest, identity: dict = Depends(require_review_identity)):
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
async def knowledge_broadcast_settings(identity: dict = Depends(require_review_identity)):
    return await run_in_threadpool(broadcast_config.snapshot)


@app.get("/api/knowledge-broadcast/groups")
async def knowledge_broadcast_groups(identity: dict = Depends(require_review_identity)):
    try:
        return {"items": await run_in_threadpool(BroadcastFeishuClient(settings).groups)}
    except BroadcastFeishuError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/knowledge-broadcast/check")
async def knowledge_broadcast_check(chat_id: str, identity: dict = Depends(require_review_identity)):
    try:
        return await run_in_threadpool(BroadcastFeishuClient(settings).check, chat_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BroadcastFeishuError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.put("/api/knowledge-broadcast/settings")
async def update_knowledge_broadcast_settings(
    body: KnowledgeBroadcastSettingsUpdate, identity: dict = Depends(require_review_identity),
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
async def knowledge_broadcast(report_date: str = "", force: bool = False, identity: dict = Depends(require_review_identity)):
    try:
        selected = date.fromisoformat(report_date) if report_date else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="report_date must be YYYY-MM-DD") from exc
    try:
        return await run_in_threadpool(broadcast_service.send, selected, force=force)
    except (httpx.HTTPError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail="播报失败，请检查服务端网络、应用权限及群配置") from exc
