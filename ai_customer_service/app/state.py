from typing import Any, Literal, TypedDict


class CustomerServiceState(TypedDict, total=False):
    trace_id: str
    node_sequence: int
    request: dict[str, Any]
    query: str
    resolved_query: str
    session_id: str
    user_id: str
    history: list[dict[str, Any]]
    context_cleanup: dict[str, Any]
    reference_projection: dict[str, Any]

    graph_version: str
    retrieval_version: str
    model_version: str
    prompt_versions: dict[str, str]
    skill_id: str
    skill_version: str
    skill: dict[str, Any]
    supplementary_skills: list[dict[str, Any]]
    model_execution: list[dict[str, Any]]
    verification_model_version: str

    workflow: Literal["direct", "rag", "ask", "stop"]
    answer_source: str
    mcp_ask_request: dict[str, Any]
    mcp_ask_result: dict[str, Any]
    decision_source: Literal["fixed", "model"]
    decision_result: dict[str, Any]
    boundary_result: dict[str, Any]
    intents: list[str]
    intent_assessment: dict[str, Any]
    intent_confidence: float | None
    generation_confidence: float
    entities: dict[str, Any]
    missing_slots: list[str]
    clarification_result: dict[str, Any]
    rewritten_queries: list[str]
    hypothetical_answer: str
    query_planner_diagnostics: dict[str, Any]
    retrieval_scope: str
    retrieved_documents: list[dict[str, Any]]
    retrieval_evaluation: dict[str, Any]
    retrieval_diagnostics: list[dict[str, Any]]
    evidence_images: list[dict[str, Any]]
    evidence_image_diagnostics: list[dict[str, Any]]
    evidence_image_references: list[dict[str, Any]]
    retrieval_retry_count: int
    queried_queries: list[str]
    retrieval_query_history: list[dict[str, Any]]
    retrieval_evidence_sources: list[dict[str, Any]]
    retrieval_rounds: list[dict[str, Any]]
    retrieval_supplement_reason: str
    knowledge_gap: bool
    knowledge_gap_reason: str

    draft_answer: str
    answer_evaluation: dict[str, Any]
    answer_verification_enabled: bool
    answer_review_required: bool
    generation_retry_count: int

    final_action: str
    control_state: str
    answer_level: str
    final_answer: str
    auto_send: bool
    needs_handoff: bool
    needs_human_operator: bool
    confidence: float
    risk_level: str
    reason: str
    error: dict[str, Any] | None
