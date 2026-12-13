"""Pure, bounded cross-round evidence selection and query provenance merging."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from hashlib import sha256

from .document_assets import merge_document_assets


_ID_FIELDS = ("backend", "document_id", "chunk_id")
_QUERY_FIELDS = ("query", "round", "branch", "branch_index")
_ASSET_VERSION = "document-assets.v1"


def _source_key(source: dict) -> tuple:
    return tuple(source.get(field) for field in _ID_FIELDS) + (source.get("content_sha256"),)


def _safe_query(value) -> dict | None:
    # Never copy asset URLs or other arbitrary source/query metadata into state.
    if not isinstance(value, dict):
        return None
    if not all(isinstance(value.get(field), str) for field in ("query", "branch")):
        return None
    if not all(type(value.get(field)) is int for field in ("round", "branch_index")):
        return None
    return {field: deepcopy(value[field]) for field in _QUERY_FIELDS}


def merge_evidence(
    previous: list[dict],
    current: list[dict],
    previous_sources: list[dict],
    current_sources: list[dict],
    limit: int = 10,
    *,
    query_pools: list[list[dict]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Return detached retained documents and their complete known query origins.

    Identity is exactly (backend, document_id, chunk_id, content), with no text
    truncation, ID rewriting, scoring or cross-chunk aggregation. Sources match
    all three identity fields and the SHA-256 of the exact UTF-8 content.

    With previous evidence, its retained documents form one pool, followed by
    current query pools ordered by (round, branch_index). Explicit query_pools
    preserve each query's own result order when supplied by the retriever.
    Each pool contributes one not-yet-selected document per turn. Current
    documents without usable sources form a final compatibility pool, without
    invented query origins.
    Without previous evidence or explicit query pools, current order is already
    authoritative. The integer limit is clamped to 1..10. Only retained sources
    are returned.
    """
    limit = max(1, min(10, limit))
    documents: dict[tuple, dict] = {}
    provenance: dict[tuple, dict] = {}
    source_index: dict[tuple, tuple] = {}
    previous_keys: list[tuple] = []
    current_keys: list[tuple] = []

    # Only the supplied document lists provide business data. In particular,
    # discarded historical source records cannot resurrect absent documents.
    for rows, order in ((previous, previous_keys), (current, current_keys)):
        ordered_keys = set()
        for document in rows:
            key = tuple(document.get(field) for field in (*_ID_FIELDS, "content"))
            if key not in ordered_keys:
                ordered_keys.add(key)
                order.append(key)
            if key not in documents:
                copied = deepcopy(document)
                if copied.get("schema_version") == _ASSET_VERSION:
                    # Keep even unique v1 metadata on the existing URL-free path.
                    merge_document_assets(copied, {})
                documents[key] = copied
                source = {field: deepcopy(document.get(field)) for field in _ID_FIELDS}
                source.update(content_sha256=sha256(document["content"].encode("utf-8")).hexdigest(),
                              queries=[], retained=True)
                provenance[key] = source
                source_index[_source_key(source)] = key
            elif (documents[key].get("schema_version") == _ASSET_VERSION
                  or document.get("schema_version") == _ASSET_VERSION):
                merge_document_assets(documents[key], document)
                if document.get("schema_version") == _ASSET_VERSION:
                    documents[key]["schema_version"] = _ASSET_VERSION

    branch_members: dict[tuple, set] = {}
    current_set = set(current_keys)
    for sources, is_current in ((previous_sources, False), (current_sources, True)):
        for source in sources:
            key = source_index.get(_source_key(source))
            if key is None:
                continue
            for value in source.get("queries") or []:
                query = _safe_query(value)
                if query is None:
                    continue
                if query not in provenance[key]["queries"]:
                    provenance[key]["queries"].append(query)
                if is_current and key in current_set:
                    branch = (query["round"], query["branch_index"], query["branch"], query["query"])
                    branch_members.setdefault(branch, set()).add(key)

    if previous_keys or query_pools is not None:
        pools = [previous_keys]
        assigned = set()
        ordered_pools = query_pools if query_pools is not None else (
            [documents[key] for key in current_keys if key in branch_members[branch]]
            for branch in sorted(branch_members)
        )
        for rows in ordered_pools:
            keys = [tuple(row.get(field) for field in (*_ID_FIELDS, "content")) for row in rows]
            members = [key for key in keys if key in current_set]
            pools.append(members)
            assigned.update(members)
        pools.append([key for key in current_keys if key not in assigned])
    else:
        pools = [current_keys]

    active = deque(deque(pool) for pool in pools if pool)
    retained: list[tuple] = []
    selected = set()
    while active and len(retained) < limit:
        pool = active.popleft()
        # Overlap must not consume a pool's turn or the bounded evidence slots.
        while pool and pool[0] in selected:
            pool.popleft()
        if not pool:
            continue
        key = pool.popleft()
        selected.add(key)
        retained.append(key)
        if pool:
            active.append(pool)

    return [documents[key] for key in retained], [provenance[key] for key in retained]
