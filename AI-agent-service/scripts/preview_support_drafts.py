"""Run the real review UI/API with synthetic data in a disposable PostgreSQL schema."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import sys
import tempfile
import uuid

# ============================== USER_CONFIG ==============================
USER_CONFIG = {"port": 18114, "database_url": "postgresql://postgres@127.0.0.1:15544/postgres"}
# ========================================================================


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=USER_CONFIG["port"])
    parser.add_argument("--database-url", default=USER_CONFIG["database_url"])
    parser.add_argument("--apply", action="store_true", help="Create an isolated schema and start loopback preview")
    args = parser.parse_args()
    if not args.apply:
        print("Dry run: --apply starts a loopback-only Mock preview with synthetic data; no production connections.")
        return

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    import uvicorn
    from fastapi.responses import HTMLResponse, JSONResponse

    db = conninfo_to_dict(args.database_url)
    if db.get("host") != "127.0.0.1" or db.get("port") != "15544" or db.get("dbname") != "postgres":
        raise ValueError("Preview requires the dedicated disposable database at 127.0.0.1:15544/postgres")
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "ai_customer_service"))
    from app import config

    schema = "preview_draft_" + uuid.uuid4().hex
    with psycopg.connect(args.database_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped = make_conninfo(args.database_url, options=f"-csearch_path={schema}")
    output = tempfile.TemporaryDirectory(prefix="support-draft-preview-")
    preview_settings = config.Settings(
        _env_file=None, database_url=scoped, knowledge_output_dir=Path(output.name),
        support_drafts_enabled=True, model_mock_mode=True, rag_mock_mode=True,
        model_token="", rag_token="", rag_upload_token="", weknora_api_key="",
        model_api_url="http://127.0.0.1:1/disabled", rag_api_url="http://127.0.0.1:1/disabled",
        rag_upsert_url="http://127.0.0.1:1/disabled", rag_delete_url="http://127.0.0.1:1/disabled",
        weknora_enabled=False, knowledge_business_groups_json="[]", local_knowledge_only=True,
        force_manual_review=True, knowledge_review_auth_required=True,
        knowledge_review_secret=secrets.token_urlsafe(40), scrm_admin_public_key="",
        knowledge_broadcast_enabled=False, knowledge_broadcast_webhook="",
        knowledge_broadcast_app_id="", knowledge_broadcast_app_secret="",
    )
    config.get_settings = lambda: preview_settings
    from app import main as runtime
    from app.auth import require_review_identity

    async def preview_identity():
        return {"account_id": "preview-operator", "binding_id": "preview-binding"}

    runtime.app.dependency_overrides[require_review_identity] = preview_identity
    service = runtime.knowledge_gap_service
    source = "仅适用于虚构演示平台：进入工作台，点击「权益中心」查看已开通权益；具体权益以页面显示为准。"
    service.rag.search = lambda question: [] if "开票" in question else [
        {"document_id": "synthetic-guide", "title": "虚构演示操作手册", "content": source}]
    service.support_drafts.model.complete_json = lambda *args: {
        "reply_draft": source,
        "knowledge_draft": {"title": "查看演示平台权益", "scenario": "仅适用于虚构演示平台",
                            "standard_answer": source, "notes": "不适用于任何正式业务", "example_questions": ["演示权益在哪里查看？"]},
        "evidence": [{"document_id": "synthetic-guide", "quote": source}], "missing_facts": [],
    }
    original_lifespan = runtime.app.router.lifespan_context

    @asynccontextmanager
    async def preview_lifespan(app):
        async with original_lifespan(app):
            for question, high in [("演示权益在哪里查看？", False), ("演示开票流程是什么？", False),
                                   ("请核实我的退款金额（虚构个案）", True)]:
                trace = str(uuid.uuid4())
                service._insert_gap(
                    account_id="preview-operator", binding_id="preview-binding", trace_id=trace,
                    conversation_id="SIM:" + trace, conversation_type="simulation", event_id=trace,
                    question=question, resolved_query=question, message_ids=[], event={},
                    reason="虚构演示：原会话已转人工，草稿独立生成", context={"risk_level": "high" if high else "low", "support_case_only": high})
            while service.support_drafts.process_one():
                pass
            yield

    runtime.app.router.lifespan_context = preview_lifespan

    @runtime.app.middleware("http")
    async def restrict_preview(request, call_next):
        if request.method == "GET" and request.url.path == "/api/knowledge-review/source":
            return JSONResponse({"business_id": "synthetic-preview", "mode": "legacy", "can_switch": False,
                                 "options": [{"mode": "legacy", "label": "虚构演示资料", "ready": True}]})
        # Prevent changing settings or starting external delivery in the fixture server.
        if request.method not in {"GET", "HEAD"} and not (
            request.url.path.startswith("/api/knowledge-gaps/") or request.url.path.startswith("/api/knowledge-candidates/")):
            return JSONResponse({"detail": "虚构预览仅允许草稿判断与本地知识保存"}, status_code=403)
        return await call_next(request)

    @runtime.app.get("/preview", response_class=HTMLResponse)
    def preview():
        html = runtime.TEST_CONSOLE_PATH.read_text(encoding="utf-8")
        banner = '<div style="padding:12px;background:#fff2cd;color:#533b00">虚构演示 / Mock：只展示操作流程，不代表真实回答效果；不会发送客户或发布正式知识。请查看「草稿待确认」和「待补充事实」。</div>'
        html = html.replace("<body>", "<body>" + banner, 1)
        return HTMLResponse(html.replace("</body>", "<script>window.addEventListener('load',()=>{document.getElementById('reviewConversationFilter').value='all';openReview().then(()=>setReviewStage('candidate'));});</script></body>"))

    print(f"Synthetic preview: http://127.0.0.1:{args.port}/preview")
    try:
        uvicorn.run(runtime.app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False)
    finally:
        output.cleanup()
        with psycopg.connect(args.database_url, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    main()
