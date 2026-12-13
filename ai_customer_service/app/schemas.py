import re
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    conversation: dict[str, Any]
    sender: dict[str, Any]
    current_message: dict[str, Any]
    input_format: Literal["multimodal_v1"] | None = None
    active_issue: dict[str, Any] | None = None
    recent_messages: list[dict[str, Any]] = Field(default_factory=list)
    recent_reply_records: list[dict[str, Any]] = Field(default_factory=list)
    safety: dict[str, Any] = Field(default_factory=dict)
    prompt_context: str = ""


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
    knowledge_gap: bool = False
    knowledge_gap_reason: str = ""
    knowledge_review_status: Literal["not_needed", "captured", "failed"] = "not_needed"
    knowledge_gap_id: str = ""
    confidence: float = 0.0
    risk_level: Literal["low", "medium", "high"] = "low"
    reason: str = ""
    skill_id: str = ""
    skill_version: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    decision_summary: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, Any] = Field(default_factory=dict)


FeedbackId = Annotated[str, Field(strict=True, min_length=1, max_length=256)]
FeedbackOptionalId = Annotated[str, Field(strict=True, max_length=256)]


class ReplyFeedbackAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(strict=True, min_length=1, max_length=255)
    content_type: str = Field(strict=True, min_length=3, max_length=127,
                              pattern=r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")

    @field_validator("name")
    @classmethod
    def require_display_name(cls, value: str) -> str:
        if value != value.strip() or value in {".", ".."} or any(
            char in "/\\:" or ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise ValueError("attachment name must be a display name, not a path")
        return value


class ReplyFeedbackEvent(BaseModel):
    """Self-reported record labels and delivery evidence, not verified identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feedback_id: str = Field(strict=True, min_length=1, max_length=128,
                             pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    source_instance_id: str = Field(strict=True, min_length=1, max_length=128)
    reply_record_id: FeedbackId
    trace_id: FeedbackOptionalId = ""
    event_id: FeedbackOptionalId = ""
    account_id: FeedbackId
    binding_id: FeedbackId
    conversation_id: FeedbackId
    conversation_type: Literal["real", "simulation"]
    event_type: Literal["received", "decision", "send_result", "channel_echo"]
    adoption: Literal["pending", "approved_unchanged", "approved_edited", "manual_reply", "rejected", "auto_send"]
    send_status: Literal["not_sent", "sending", "api_accepted", "echo_confirmed", "failed", "partial", "unknown", "simulated"]
    final_content: str = Field(default="", strict=True, max_length=12000)
    source_message_ids: list[FeedbackId] = Field(default_factory=list, max_length=100)
    outbound_message_ids: list[FeedbackId] = Field(default_factory=list, max_length=100)
    occurred_at: AwareDatetime
    sequence: int = Field(strict=True, ge=1, le=2147483647)
    operation_id: FeedbackId
    suggestion_revision: str = Field(default="", strict=True, max_length=128)
    attachments: list[ReplyFeedbackAttachment] = Field(default_factory=list, max_length=20)
    error_code: str = Field(default="", strict=True, max_length=64, pattern=r"^([A-Za-z][A-Za-z0-9_.-]{0,63})?$")

    @field_validator("feedback_id", "source_instance_id", "reply_record_id", "trace_id", "event_id",
                     "account_id", "binding_id", "conversation_id", "operation_id", "suggestion_revision")
    @classmethod
    def require_clean_label(cls, value: str) -> str:
        if value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("feedback labels must not contain surrounding whitespace or control characters")
        return value

    @field_validator("source_message_ids", "outbound_message_ids")
    @classmethod
    def require_clean_message_ids(cls, values: list[str]) -> list[str]:
        for value in values:
            cls.require_clean_label(value)
        if len(set(values)) != len(values):
            raise ValueError("message IDs must be unique within an event")
        return values

    @field_validator("occurred_at", mode="before")
    @classmethod
    def require_timestamp(cls, value: Any) -> Any:
        if not isinstance(value, (str, datetime)) or isinstance(value, str) and (
            len(value) > 64 or re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-]\d{2}:\d{2})", value) is None
        ):
            raise ValueError("occurred_at must be a timezone-aware ISO timestamp")
        return value

    @field_validator("occurred_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)

    @field_serializer("occurred_at", when_used="json")
    def serialize_timestamp(self, value: datetime) -> str:
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")

    @model_validator(mode="after")
    def require_evidence_scope(self):
        if not self.trace_id and self.adoption != "manual_reply":
            raise ValueError("only unassociated manual replies may omit trace_id")
        if self.send_status == "echo_confirmed" and (self.event_type != "channel_echo" or not self.outbound_message_ids):
            raise ValueError("echo_confirmed requires channel_echo message evidence")
        if self.conversation_type == "simulation" and self.send_status in {"api_accepted", "echo_confirmed"}:
            raise ValueError("simulation cannot claim real delivery evidence")
        return self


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


class CandidateEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(min_length=1, max_length=100)
    knowledge_question: str = Field(min_length=1, max_length=4000)
    standard_answer: str = Field(min_length=1, max_length=12000)
    notes: str = Field(default="", max_length=12000)


class CandidatePublishRequest(BaseModel):
    confirm: Literal["PUBLISH_KNOWLEDGE"]
    knowledge_question: str | None = Field(default=None, min_length=1, max_length=4000)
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
    knowledge_question: str | None = Field(default=None, min_length=1, max_length=4000)
    knowledge_notes: str | None = Field(default=None, max_length=12000)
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


class ScoredIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)

    @field_validator("name")
    @classmethod
    def require_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("intent name must not be blank")
        return value


class DecisionResult(BaseModel):
    """One understanding and boundary decision; workflow is chosen by code."""

    model_config = ConfigDict(extra="forbid")

    resolved_query: str = Field(min_length=1)
    primary_intent: ScoredIntent
    secondary_intents: list[ScoredIntent] = Field(default_factory=list)
    entities: dict[str, Any] = Field(default_factory=dict)
    missing_slots: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    decision: Literal["answer", "limited_answer", "clarify", "transfer", "reject"]
    risk_level: Literal["low", "medium", "high"]
    reason_code: str
    allowed_scope: Literal["full", "general_only", "none"] = "full"
    clarifying_question: str = ""
    clarification_type: Literal["none", "request", "business_condition"] = "none"
    clarification_field: str = ""
    clarification_reason: str = ""
    clarification_history: Literal["new", "asked", "answered"] = "new"
    clarification_context: list[dict[str, str]] = Field(default_factory=list, max_length=3)

    @field_validator("resolved_query", "reason_code")
    @classmethod
    def require_nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("decision text must not be blank")
        return value


class BoundaryResult(BaseModel):
    decision: Literal["answer", "limited_answer", "clarify", "transfer", "reject"]
    risk_level: Literal["low", "medium", "high"]
    reason_code: str
    confidence: float = Field(ge=0, le=1)
    allowed_scope: Literal["full", "general_only", "none"] = "full"
    clarifying_question: str = ""


class IntentResult(BaseModel):
    resolved_query: str = Field(min_length=1)
    primary_intent: str
    secondary_intents: list[str] = Field(default_factory=list)
    entities: dict[str, Any] = Field(default_factory=dict)
    missing_slots: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)


class SkillRouteResult(BaseModel):
    skill_id: str
    confidence: float = Field(ge=0, le=1)
    reason: str


class QueryPlanResult(BaseModel):
    rewritten_queries: list[str] = Field(min_length=1, max_length=3)
    hypothetical_answer: str = Field(default="", max_length=600)
    filters: dict[str, Any] = Field(default_factory=dict)
    top_k: int = Field(default=10, ge=1, le=30)

    @field_validator("hypothetical_answer", mode="before")
    @classmethod
    def normalize_hypothetical_answer(cls, value: Any) -> str:
        return value.strip()[:600] if isinstance(value, str) else ""


class RetrievalGradeResult(BaseModel):
    sufficient: bool
    conflict: bool
    retry: bool
    requires_human: bool = False
    reason: str
    coverage: Literal["full", "partial", "none"] = "full"
    recommended_action: Literal["answer", "limited_answer", "clarify", "transfer", "retry"] = "answer"
    clarifying_question: str = ""
    clarification_field: str = ""
    clarification_evidence: list[dict[str, str]] = Field(default_factory=list)
    clarification_type: Literal["none", "request", "business_condition"] = "none"
    clarification_reason: str = ""
    clarification_history: Literal["new", "asked", "answered"] = "new"
    clarification_context: list[dict[str, str]] = Field(default_factory=list, max_length=3)


class AnswerGenerationResult(BaseModel):
    reply: str
    confidence: float = Field(ge=0, le=1)
    evidence_ids: list[str] = Field(default_factory=list)
    clarifying_question: str = ""
    clarification_field: str = ""
    clarification_evidence: list[dict[str, str]] = Field(default_factory=list)
    clarification_type: Literal["none", "request", "business_condition"] = "none"
    clarification_reason: str = ""
    clarification_history: Literal["new", "asked", "answered"] = "new"
    clarification_context: list[dict[str, str]] = Field(default_factory=list, max_length=3)


class AnswerVerificationResult(BaseModel):
    decision: Literal["publish", "limited_answer", "clarify", "transfer", "retry"] = "publish"
    passed: bool | None = None
    risk_level: Literal["low", "medium", "high"]
    needs_handoff: bool = False
    reason: str
    clarifying_question: str = ""
    clarification_field: str = ""
    clarification_evidence: list[dict[str, str]] = Field(default_factory=list)
    clarification_type: Literal["none", "request", "business_condition"] = "none"
    clarification_reason: str = ""
    clarification_history: Literal["new", "asked", "answered"] = "new"
    clarification_context: list[dict[str, str]] = Field(default_factory=list, max_length=3)
