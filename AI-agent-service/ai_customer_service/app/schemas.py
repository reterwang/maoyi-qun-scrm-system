from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PickContext(BaseModel):
    """Optional SCRM routing hints; these never authorize a customer send."""

    enabled: bool = False
    active: bool = False
    intent_candidate: bool = False
    intent_min_confidence: float = Field(default=0.75, ge=0, le=1)
    ai_enabled: bool = True
    human_takeover: bool = False
    operations_paused: bool = False
    customer_ref: str = Field(default="", max_length=128)
    demand_version: int = Field(default=0, ge=0)
    handoff_to_customer_service: bool = False
    decision_id: str = Field(default="", max_length=128)
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=3)
    message: str = Field(default="", max_length=4000)
    demand: dict[str, Any] = Field(default_factory=dict)
    clarification_question: str = Field(default="", max_length=500)


class PickIntent(BaseModel):
    """Runtime-owned intent decision; SCRM still applies its local safety gates."""

    action: Literal["start", "refine", "inquiry", "none"] = "none"
    confidence: float = Field(default=0.0, ge=0, le=1)
    reason: str = Field(default="", max_length=500)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    conversation: dict[str, Any]
    sender: dict[str, Any]
    current_message: dict[str, Any]
    active_issue: dict[str, Any] | None = None
    recent_messages: list[dict[str, Any]] = Field(default_factory=list)
    recent_reply_records: list[dict[str, Any]] = Field(default_factory=list)
    safety: dict[str, Any] = Field(default_factory=dict)
    prompt_context: str = ""
    pick_context: PickContext | None = None


class Evidence(BaseModel):
    document_id: str | None = None
    chunk_id: str | None = None
    score: float | None = None
    source: str | None = None
    version: str | None = None
    backend: str | None = None
    business_id: str | None = None
    knowledge_id: str | None = None


class ChatResponse(BaseModel):
    trace_id: str
    event_id: str = ""
    reply: str = ""
    final_action: Literal["reply", "clarify", "transfer", "reject", "no_reply"]
    control_state: Literal[
        "entry_received",
        "reply_ready",
        "clarification_required",
        "human_operator_required",
        "rejected",
        "no_action",
    ]
    answer_level: Literal["direct", "limited", "clarification", "human", "entry", "none"] = "none"
    auto_send: bool = False
    needs_handoff: bool = False
    needs_human_operator: bool = False
    confidence: float = 0.0
    risk_level: Literal["low", "medium", "high"] = "low"
    reason: str = ""
    skill_id: str = ""
    skill_version: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    decision_summary: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, Any] = Field(default_factory=dict)
    pick_action: Literal["clarify", "recommend", "wait", "handoff", "close"] | None = None
    pick_intent: PickIntent = Field(default_factory=PickIntent)


class KnowledgeGapCaptureRequest(BaseModel):
    trace_id: str
    reason: str = "manual knowledge gap"


class HumanReplySubmission(BaseModel):
    reply: str = Field(min_length=1)
    used_extra_data: bool = False
    source_note: str = ""
    source_message_id: str = ""


class ConversationHumanReplySubmission(HumanReplySubmission):
    conversation_id: str = Field(min_length=1)
    gap_id: str = ""
    event_id: str = ""
    trace_id: str = ""


class CandidatePublishRequest(BaseModel):
    confirm: Literal["PUBLISH_KNOWLEDGE"]
    title: str | None = None
    scenario: str | None = None
    standard_answer: str | None = None
    steps: str | None = None
    notes: str | None = None
    example_questions: list[str] | None = None
    business_line: str | None = None
    applicable_roles: list[str] | None = None
    replaces_legacy_document_ids: list[str] = Field(default_factory=list, max_length=50)
    target_managed_knowledge_id: str | None = Field(default=None, max_length=200)


class CandidateRejectRequest(BaseModel):
    reason: str = ""


class SupportDraftDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accept", "case_only", "reject"]
    revision: str = Field(min_length=1, max_length=100)
    reply: str = Field(default="", max_length=12000)
    knowledge_answer: str = Field(default="", max_length=12000)
    facts_confirmed: bool = False
    reason: str = Field(default="", max_length=1000)


class SupportDraftRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(min_length=1, max_length=100)


class CandidateRollbackRequest(BaseModel):
    confirm: Literal["ROLLBACK_KNOWLEDGE"]
    reason: str = ""


class KnowledgeSourceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["SWITCH_KNOWLEDGE_SOURCE"]
    mode: Literal["legacy", "weknora", "hybrid"]


class KnowledgeReviewSettingsUpdate(BaseModel):
    confirm: Literal["UPDATE_KNOWLEDGE_SETTINGS"]
    publish_mode: Literal["local_test", "remote_publish"]
    rag_api_url: str = Field(min_length=1, max_length=500)
    rag_upsert_url: str = Field(min_length=1, max_length=500)
    rag_delete_url: str = Field(min_length=1, max_length=500)
    rag_timeout_seconds: float = Field(ge=1, le=120)
    verification_max_attempts: int = Field(ge=1, le=10)
    verification_retry_seconds: int = Field(ge=10, le=3600)


class KnowledgeBroadcastSettingsUpdate(BaseModel):
    confirm: Literal["UPDATE_BROADCAST_SETTINGS"]
    enabled: bool
    delivery_mode: Literal["group", "webhook"]
    chat_id: str = Field(default="", max_length=132)
    time: str = Field(max_length=5)
    timezone: str = Field(max_length=100)
    send_empty: bool = True


class BoundaryResult(BaseModel):
    decision: Literal["answer", "limited_answer", "clarify", "transfer", "reject"]
    risk_level: Literal["low", "medium", "high"]
    reason_code: str
    confidence: float = Field(ge=0, le=1)
    allowed_scope: Literal["full", "general_only", "none"] = "full"
    clarifying_question: str = ""

    @field_validator("clarifying_question", mode="before")
    @classmethod
    def normalize_absent_question(cls, value: Any) -> Any:
        """Models may emit JSON null when no clarification is needed."""
        return "" if value is None else value


class IntentResult(BaseModel):
    resolved_query: str = Field(min_length=1)
    primary_intent: str
    secondary_intents: list[str] = Field(default_factory=list)
    entities: dict[str, Any] = Field(default_factory=dict)
    missing_slots: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    pick_intent: PickIntent = Field(default_factory=PickIntent)


class SkillRouteResult(BaseModel):
    skill_id: str
    confidence: float = Field(ge=0, le=1)
    reason: str


class QueryPlanResult(BaseModel):
    rewritten_queries: list[str] = Field(min_length=1, max_length=3)
    filters: dict[str, Any] = Field(default_factory=dict)
    top_k: int = Field(default=10, ge=1, le=30)


class RetrievalGradeResult(BaseModel):
    sufficient: bool
    conflict: bool
    retry: bool
    reason: str
    coverage: Literal["full", "partial", "none"] = "full"
    recommended_action: Literal["answer", "limited_answer", "clarify", "transfer", "retry"] = "answer"
    clarifying_question: str = ""


class AnswerGenerationResult(BaseModel):
    reply: str
    confidence: float = Field(ge=0, le=1)
    evidence_ids: list[str] = Field(default_factory=list)
    clarifying_question: str = ""


class AnswerVerificationResult(BaseModel):
    decision: Literal["publish", "limited_answer", "clarify", "transfer", "retry"] = "publish"
    passed: bool | None = None
    risk_level: Literal["low", "medium", "high"]
    needs_handoff: bool = False
    reason: str
    clarifying_question: str = ""
