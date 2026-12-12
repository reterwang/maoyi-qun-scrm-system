from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    database_url: str = "postgresql://ai_runtime:change-me@127.0.0.1:5432/ai_customer_service"

    scrm_admin_public_key: str = ""
    knowledge_review_auth_required: bool = True

    # Local test defaults deliberately avoid contacting hosted model/RAG services.
    model_api_url: str = "http://127.0.0.1:18101/v1/chat/completions"
    model_token: str = ""
    model_auth_header: str = "token"
    model_name: str = "qwen3.7-plus"
    model_timeout_seconds: float = 90
    model_max_retries: int = 3
    model_retry_base_seconds: float = 1.0
    model_max_concurrency: int = 1
    model_mock_mode: bool = True
    # Opt in only for gateways that support OpenAI JSON object mode.
    model_json_object_mode: bool = False
    # Requires a gateway supporting this intent schema, including its $defs.
    model_intent_schema_mode: bool = False
    model_bypass_proxy: bool = True
    # Background operator assistance; never changes the online handoff decision.
    support_drafts_enabled: bool = False
    support_draft_timeout_seconds: float = 120

    # Optional observability export. Credentials are environment-only and the
    # exporter is best-effort so it cannot block the customer reply path.
    langfuse_enabled: bool = False
    langfuse_host: str = "http://127.0.0.1:3000"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_environment: str = "production"
    langfuse_capture_content: bool = False
    # Export bounded question/knowledge excerpts for human quality review.
    langfuse_quality_content: bool = False
    langfuse_timeout_seconds: float = 3
    langfuse_flush_interval_seconds: float = 1
    langfuse_batch_size: int = 20
    langfuse_queue_size: int = 1000

    rag_api_url: str = "http://127.0.0.1:18102/rag/search"
    rag_token: str = ""
    rag_timeout_seconds: float = 30
    rag_max_retries: int = 2
    rag_mock_mode: bool = True
    rag_bypass_proxy: bool = True
    rag_upload_token: str = ""
    rag_upsert_url: str = "http://127.0.0.1:18102/rag/upsert"
    rag_delete_url: str = "http://127.0.0.1:18102/rag/delete"
    local_knowledge_only: bool = True
    knowledge_output_dir: Path = BASE_DIR / "outputs" / "approved_knowledge"

    # Explicit server-side memberships; content business_line is never an ACL.
    weknora_enabled: bool = False
    weknora_api_url: str = "http://127.0.0.1:18110/api/v1"
    weknora_api_key: str = ""
    weknora_timeout_seconds: float = 15
    knowledge_business_groups_json: str = "[]"
    # Explicit non-knowledge scope for active private smart-pick turns.
    smart_pick_scope_members_json: str = "[]"

    graph_version: str = "1.3.1"
    retrieval_version: str = "1.0.0"
    force_manual_review: bool = True
    generation_max_retries: int = 2
    knowledge_review_secret: str = "local-knowledge-review-secret"
    knowledge_review_token_ttl_seconds: int = 300

    # Environment defaults for daily broadcasts; non-secret page settings are
    # persisted separately. Credentials remain server-side.
    knowledge_broadcast_webhook: str = ""
    knowledge_broadcast_enabled: bool = False
    knowledge_broadcast_time: str = "11:00"
    knowledge_broadcast_timezone: str = "Asia/Shanghai"
    knowledge_broadcast_poll_seconds: int = 30
    knowledge_broadcast_names_json: str = "{}"
    knowledge_broadcast_app_id: str = ""
    knowledge_broadcast_app_secret: str = ""

    prompts_dir: Path = BASE_DIR / "prompts"
    skills_dir: Path = BASE_DIR / "skills"


@lru_cache
def get_settings() -> Settings:
    return Settings()
