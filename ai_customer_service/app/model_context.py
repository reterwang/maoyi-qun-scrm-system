"""Pure projections of reference objects supplied to a model.

This module has no runtime/configuration dependencies and does not select the
current question or change workflow controls. Callers opt in explicitly.
"""

from copy import deepcopy
from typing import Any


_QA_FIELDS = frozenset({
    "field", "question", "answer", "quote", "source", "fact", "value", "asked", "answered",
})
_ACTIVE_FIELDS = frozenset({
    "summary", "resolved_query", "entities", "asked_clarification_fields",
    "clarification_questions", "clarification_answers", "clarification_history",
    "known_facts", "clarifications",
})
_SKILL_FIELDS = frozenset({"description", "intent", "answer", "boundary"})
_DOCUMENT_FIELDS = frozenset({"document_id", "chunk_id", "content", "title", "source", "evidence", "attachments"})
_EVALUATION_FIELDS = frozenset({
    "reason", "clarification_type", "clarification_field", "clarification_reason",
    "clarifying_question", "clarification_context", "clarification_evidence",
    "clarification_history", "field", "context", "evidence", "history",
})


def _prune(value: Any) -> Any:
    """Remove empty JSON values without stripping meaningful text or False/0."""
    if isinstance(value, dict):
        value = {key: cleaned for key, item in value.items()
                 if (cleaned := _prune(item)) is not None}
        return value or None
    if isinstance(value, list):
        value = [cleaned for item in value if (cleaned := _prune(item)) is not None]
        return value or None
    if value is None or isinstance(value, str) and not value.strip():
        return None
    return value


def _field_count(value: Any) -> int:
    """Count dictionary keys recursively; list positions are not fields."""
    if isinstance(value, dict):
        return len(value) + sum(_field_count(item) for item in value.values())
    if isinstance(value, list):
        return sum(_field_count(item) for item in value)
    return 0


class _Projection:
    def __init__(self) -> None:
        self.unknown_fields = 0

    def select(self, value: Any, allowed: frozenset[str]) -> dict:
        if not isinstance(value, dict):
            self.unknown_fields += _field_count(value)
            return {}
        self.unknown_fields += sum(
            1 + _field_count(item) for key, item in value.items() if key not in allowed
        )
        return {key: item for key, item in value.items() if key in allowed}

    def scalar(self, value: Any) -> Any:
        if isinstance(value, (dict, list)):
            self.unknown_fields += _field_count(value)
            return None
        return value

    def scalar_values(self, value: Any) -> Any:
        if isinstance(value, list):
            return [self.scalar_values(item) for item in value]
        return self.scalar(value)

    def qa(self, value: Any) -> Any:
        """Only agreed question/answer fields may occur in structured history."""
        if isinstance(value, dict):
            return {key: self.qa(item) for key, item in self.select(value, _QA_FIELDS).items()}
        if isinstance(value, list):
            return [self.qa(item) for item in value]
        return value

    def records(self, value: Any, allowed: frozenset[str]) -> Any:
        if isinstance(value, list):
            return [self.records(item, allowed) for item in value]
        return {key: self.scalar(item) for key, item in self.select(value, allowed).items()}

    def active_issue(self, value: Any) -> dict:
        result = self.select(value, _ACTIVE_FIELDS)
        for key in result:
            if key in {"summary", "resolved_query"}:
                result[key] = self.scalar(result[key])
            elif key == "known_facts" and isinstance(result[key], list):
                result[key] = self.qa(result[key])
            elif key not in {"entities", "known_facts"}:
                result[key] = self.qa(result[key])
        # Entity/fact dictionaries are business data, with semantic keys such
        # as order_id. Fact lists use the structured fact/value record contract.
        return result

    def skill(self, value: Any) -> dict:
        result = self.select(value, _SKILL_FIELDS)
        nested_fields = {
            "intent": frozenset({"include", "exclude"}),
            "answer": frozenset({"required_fields", "forbidden"}),
            "boundary": frozenset({"transfer_when"}),
        }
        for key, item in result.items():
            if key == "description":
                result[key] = self.scalar(item)
            else:
                result[key] = {
                    name: self.scalar_values(content)
                    for name, content in self.select(item, nested_fields[key]).items()
                }
        return result

    def supplementary(self, value: Any) -> list:
        if not isinstance(value, list):
            return []
        rows = []
        for item in value:
            selected = self.select(item, frozenset({"intent", "skill", "skill_id", "skill_version"}))
            rows.append({"intent": self.scalar(selected.get("intent")), "skill": self.skill(selected.get("skill"))})
        return rows

    def documents(self, value: Any) -> list:
        if not isinstance(value, list):
            self.unknown_fields += _field_count(value)
            return []
        documents = []
        for item in value:
            selected = self.select(item, _DOCUMENT_FIELDS)
            document = {key: self.scalar(content) for key, content in selected.items()
                        if key not in {"title", "source", "attachments", "evidence"}}
            for field, allowed in (("attachments", frozenset({"resource_id", "name", "parse_status", "url_status", "resource_status"})),
                                   ("evidence", frozenset({"type", "resource_id", "location", "resource_status"}))):
                values = selected.get(field) or []
                if isinstance(values, list):
                    for record in values:
                        self.select(record, allowed)
            evidence = selected.get("evidence") or []
            evidence = evidence if isinstance(evidence, list) else []
            references = [{key: self.scalar(value) for key, value in record.items()
                           if key in {"type", "resource_id", "location"}}
                          for record in evidence if isinstance(record, dict) and record.get("resource_status") == "resolved"]
            if references:
                document["evidence"] = references
                ids = {record.get("resource_id") for record in references if record.get("type") == "attachment"}
                attachments = selected.get("attachments") or []
                attachments = attachments if isinstance(attachments, list) else []
                document["attachments"] = [{"resource_id": self.scalar(item.get("resource_id")), "name": self.scalar(item.get("name"))}
                                           for item in attachments if isinstance(item, dict) and item.get("resource_id") in ids
                                           and item.get("resource_status") != "conflict"]
            titles = []
            for key in ("title", "source"):
                title = self.scalar(selected.get(key))
                if isinstance(title, str) and title.strip() and title.strip() not in titles:
                    titles.append(title.strip())
            if titles:
                document["title"] = " / ".join(titles)
            documents.append(document)
        return documents

    def evaluation(self, value: Any) -> dict:
        result = self.select(value, _EVALUATION_FIELDS)
        for key, item in result.items():
            if key in {"clarification_evidence", "evidence"}:
                result[key] = self.records(item, frozenset({"document_id", "chunk_id", "quote"}))
            elif key in {"clarification_context", "context"}:
                result[key] = self.records(item, frozenset({"source", "quote"}))
            elif key in {"clarification_history", "history"}:
                result[key] = self.qa(item)
            else:
                result[key] = self.scalar(item)
        return result


def project_reference(reference: dict) -> tuple[dict, dict]:
    """Return an independent reference and count-only statistics per object.

    Only active_issue, skill, retrieved_documents and answer_evaluation are
    projected. Other top-level fields retain their exact deep-copied values.
    Empty values are pruned recursively from projected objects at the end.

    Counts include nested dictionary keys, including discarded subtrees.
    excluded_fields = input_fields - kept_fields; unknown_fields counts keys
    outside the applicable allowlists (including their discarded subtrees).
    Business entity/fact keys are recognized data. Title/source merging can
    reduce kept_fields without increasing unknown_fields. All four objects
    have a statistics entry, even when absent from the input.
    """
    projected = deepcopy(reference)
    stats = {}
    methods = {
        "active_issue": "active_issue",
        "skill": "skill",
        "retrieved_documents": "documents",
        "answer_evaluation": "evaluation",
    }
    for key, method in methods.items():
        projection = _Projection()
        original = projected.get(key)
        cleaned = _prune(getattr(projection, method)(original))
        input_fields = _field_count(original)
        kept_fields = _field_count(cleaned)
        stats[key] = {
            "input_fields": input_fields,
            "kept_fields": kept_fields,
            "excluded_fields": input_fields - kept_fields,
            "unknown_fields": projection.unknown_fields,
        }
        if key in projected:
            if cleaned is None:
                del projected[key]
            else:
                projected[key] = cleaned
    if "supplementary_skills" in projected:
        projection = _Projection()
        original = projected["supplementary_skills"]
        cleaned = _prune(projection.supplementary(original))
        stats["supplementary_skills"] = {
            "input_fields": _field_count(original), "kept_fields": _field_count(cleaned),
            "excluded_fields": _field_count(original) - _field_count(cleaned),
            "unknown_fields": projection.unknown_fields,
        }
        if cleaned is None:
            del projected["supplementary_skills"]
        else:
            projected["supplementary_skills"] = cleaned
    return projected, stats
