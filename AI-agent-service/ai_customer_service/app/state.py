from typing import Any, TypedDict


class CustomerServiceState(TypedDict, total=False):
    trace_id: str
    node_sequence: int
    request: dict[str, Any]
    query: str
    resolved_query: str
    session_id: str
    user_id: str
    history: list[dict[str, Any]]

    graph_version: str
    retrieval_version: str
    model_version: str
    prompt_versions: dict[str, str]
    skill_id: str
    skill_version: str
    skill: dict[str, Any]

    boundary_result: dict[str, Any]
    intents: list[str]
    entities: dict[str, Any]
    missing_slots: list[str]
    rewritten_queries: list[str]
    retrieval_scope: str
    retrieved_documents: list[dict[str, Any]]
    retrieval_evaluation: dict[str, Any]
    retrieval_diagnostics: list[dict[str, Any]]
    retrieval_retry_count: int
    knowledge_gap: bool
    knowledge_gap_reason: str

    draft_answer: str
    answer_evaluation: dict[str, Any]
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
    pick_action: str | None
    pick_only: bool
    pick_intent: dict[str, Any]
    error: dict[str, Any] | None
