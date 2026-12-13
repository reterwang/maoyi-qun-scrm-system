from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    database_url: str = "postgresql://ai_runtime:change-me@127.0.0.1:5432/ai_customer_service"

    scrm_admin_public_key: str = ""
    knowledge_review_auth_required: bool = True

    # Local test defaults deliberately avoid contacting hosted model/RAG services.
    model_api_url: str = "http://127.0.0.1:18101/v1/chat/completions"
    model_token: str = Field(default="", repr=False)
    model_auth_header: str = "token"
    model_name: str = "qwen3.7-plus"
    model_timeout_seconds: float = 90
    model_max_retries: int = 3
    model_json_max_retries: int = Field(default=1, ge=0, le=2)
    model_retry_base_seconds: float = 1.0
    model_max_concurrency: int = 1
    model_mock_mode: bool = True
    model_bypass_proxy: bool = True

    # Unset verification options inherit the generation model configuration.
    verification_model_name: str | None = None
    verification_model_api_url: str | None = None
    verification_model_token: str | None = Field(default=None, repr=False)
    verification_model_auth_header: str | None = None
    verification_model_timeout_seconds: float | None = None
    verification_model_max_retries: int | None = None
    verification_model_json_max_retries: int | None = Field(default=None, ge=0, le=2)
    verification_model_retry_base_seconds: float | None = None
    verification_model_max_concurrency: int | None = None
    verification_model_mock_mode: bool | None = None
    verification_model_bypass_proxy: bool | None = None
    answer_verification_enabled: bool = True
    intent_confidence_threshold: float = Field(default=0.75, ge=0, le=1)

    input_image_max_count: int = Field(default=5, ge=1, le=10)
    input_image_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1, le=16 * 1024 * 1024)
    input_images_total_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=40 * 1024 * 1024)
    input_images_request_max_bytes: int = Field(default=32 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)
    input_media_dir: Path = BASE_DIR / "data" / "input-media"
    # Background operator assistance; never changes the online handoff decision.
    support_drafts_enabled: bool = False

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

    rag_backend: Literal["http", "mcp"] = "http"
    rag_mcp_url: str = ""
    rag_mcp_token: str = Field(default="", repr=False)
    rag_mcp_timeout_seconds: float = Field(default=30, gt=0, le=120)
    rag_mcp_ask_timeout_seconds: float = Field(default=180, gt=0, le=600)
    rag_mcp_limit: int = Field(default=6, ge=1, le=30)
    rag_mcp_mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    rag_mcp_images_enabled: bool = True
    rag_mcp_image_timeout_seconds: float = Field(default=60, gt=0, le=60)
    rag_mcp_image_response_mb: int = Field(default=8, ge=1, le=32)
    retrieval_media_dir: Path = BASE_DIR / "data" / "retrieval-media"
    rag_hyde_enabled: bool = False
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
    # Independent of retrieval and page settings; remote writes require explicit opt-in.
    allow_remote_knowledge_writes: bool = False
    knowledge_output_dir: Path = BASE_DIR / "outputs" / "approved_knowledge"

    # Explicit server-side memberships; content business_line is never an ACL.
    weknora_enabled: bool = False
    weknora_api_url: str = "http://127.0.0.1:18110/api/v1"
    weknora_api_key: str = ""
    weknora_timeout_seconds: float = 15
    knowledge_business_groups_json: str = "[]"

    graph_version: str = "3.0.0"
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

    @field_validator(
        "verification_model_name", "verification_model_api_url", "verification_model_token",
        "verification_model_auth_header", "verification_model_timeout_seconds",
        "verification_model_max_retries", "verification_model_json_max_retries",
        "verification_model_retry_base_seconds", "verification_model_max_concurrency",
        "verification_model_mock_mode", "verification_model_bypass_proxy", mode="before",
    )
    @classmethod
    def _empty_verification_override(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    def model_for_role(self, role: Literal["generation", "verification"]) -> "Settings":
        if role == "generation":
            return self.model_copy()
        if role != "verification":
            raise ValueError("Unsupported model role")
        overrides = {}
        for name in type(self).model_fields:
            if name.startswith("verification_model_"):
                value = getattr(self, name)
                if value is not None and not (isinstance(value, str) and not value.strip()):
                    overrides[name.removeprefix("verification_")] = value
        if (overrides.get("model_api_url", self.model_api_url) != self.model_api_url
                and "model_token" not in overrides):
            raise ValueError("A different verification model API requires VERIFICATION_MODEL_TOKEN")
        return self.model_copy(update=overrides)

    def require_remote_knowledge_writes(self) -> None:
        if not self.allow_remote_knowledge_writes:
            raise RuntimeError("测试模式：禁止写入、修改或删除线上知识库")


@lru_cache
def get_settings() -> Settings:
    return Settings()
