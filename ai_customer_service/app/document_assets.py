"""Pure document-assets.v1 metadata handling; source URLs are transient only."""
from __future__ import annotations

from copy import deepcopy
import re
from urllib.parse import unquote, urlsplit


MAX_METADATA_ITEMS = 24
_ASSET_FIELDS = ("image", "attachments", "evidence", "asset_diagnostics")
_RESOURCE_FIELDS = (("image", "image", ("caption", "status")),
                    ("attachments", "attachment", ("name", "parse_status")))
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


def _has_control(value: str) -> bool:
    return any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)


def _identity(value) -> str | None:
    if isinstance(value, str) and value.strip() and not _has_control(value):
        # Resource identities must never turn a source URL into a diagnostic.
        if "://" not in value and value != "unknown":
            return value
    return None


def _diagnose(diagnostics: list[dict], kind: str, reason: str, resource_id="unknown") -> None:
    diagnostic = {"kind": kind, "resource_id": _identity(resource_id) or "unknown", "reason": reason}
    if diagnostic not in diagnostics:
        diagnostics.append(diagnostic)


def _url_status(value) -> str:
    if value is None or value == "":
        return "missing"
    if not isinstance(value, str):
        return "invalid"
    if (_has_control(value) or _has_control(unquote(value))
            or any(char.isspace() for char in value) or "#" in value or "\\" in value):
        return "invalid"
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return "invalid"
        parsed.port  # Validate malformed and out-of-range ports without network I/O.
    except ValueError:
        return "invalid"
    return "available"


def _items(row: dict, field: str, kind: str, diagnostics: list[dict]) -> list:
    value = row.get(field, [])
    if not isinstance(value, list):
        _diagnose(diagnostics, kind, "invalid_list")
        return []
    if len(value) > MAX_METADATA_ITEMS:
        _diagnose(diagnostics, kind, "metadata_limit")
    return value[:MAX_METADATA_ITEMS]


def _text(item: dict, field: str, kind: str, resource_id: str,
          diagnostics: list[dict]) -> str:
    if field not in item:
        return "unknown"
    value = item[field]
    if isinstance(value, str):
        return value
    _diagnose(diagnostics, kind, "invalid_" + field, resource_id)
    return "unknown"


def _copy_metadata(row: dict) -> dict:
    # Copy only metadata, leaving content/title/IDs and other document data alone.
    return deepcopy({field: row[field] for field in _ASSET_FIELDS if field in row})


def _normalize(rows: list[dict], *, safe_only: bool) -> tuple[dict, list[dict]]:
    safe = {field: [] for field in _ASSET_FIELDS}
    diagnostics = safe["asset_diagnostics"]
    # One representative per ID, including cross-kind collisions.
    resources: dict[str, tuple[str, dict, dict]] = {}
    conflicts: set[str] = set()
    sources: dict[str, dict] = {}

    if safe_only:
        for row in rows:
            existing = row.get("asset_diagnostics", [])
            if not isinstance(existing, list):
                _diagnose(diagnostics, "asset_diagnostics", "invalid_list")
                continue
            for item in existing:
                if not isinstance(item, dict):
                    _diagnose(diagnostics, "asset_diagnostics", "invalid_item")
                    continue
                reason, kind = item.get("reason"), item.get("kind")
                if not isinstance(reason, str) or not _REASON.fullmatch(reason):
                    _diagnose(diagnostics, "asset_diagnostics", "invalid_diagnostic")
                    continue
                if kind not in ("image", "attachment", "evidence", "asset_diagnostics"):
                    kind = "asset_diagnostics"
                resource_id = _identity(item.get("resource_id")) or "unknown"
                _diagnose(diagnostics, kind, reason, resource_id)
                if reason == "resource_conflict" and resource_id != "unknown":
                    conflicts.add(resource_id)

    for field, kind, text_fields in _RESOURCE_FIELDS:
        for row in rows:
            for item in _items(row, field, kind, diagnostics):
                if not isinstance(item, dict):
                    _diagnose(diagnostics, kind, "invalid_item")
                    continue
                identity = _identity(item.get("resource_id"))
                resource_id = identity or "unknown"
                if identity is None:
                    _diagnose(diagnostics, kind, "invalid_resource_id")
                asset = {"resource_id": resource_id}
                for text_field in text_fields:
                    asset[text_field] = _text(item, text_field, kind, resource_id, diagnostics)
                if safe_only:
                    status = item.get("url_status", "missing")
                    if not isinstance(status, str) or status not in {"available", "missing", "invalid"}:
                        _diagnose(diagnostics, kind, "invalid_url_status", resource_id)
                        status = "invalid"
                else:
                    status = _url_status(item.get("url"))
                    if status == "invalid":
                        _diagnose(diagnostics, kind, "invalid_url", resource_id)
                asset["url_status"] = status
                explicit_conflict = (asset.get("status") == "conflict"
                                     or item.get("resource_status") == "conflict")
                # Capture compares raw payloads, including URLs. Merge compares
                # only the safe projection and never reads the original URL.
                payload = asset.copy() if safe_only else item
                if identity is not None and identity in resources:
                    previous_kind, _, previous_payload = resources[identity]
                    if previous_kind != kind or previous_payload != payload or explicit_conflict:
                        conflicts.add(identity)
                        _diagnose(diagnostics, kind, "resource_conflict", identity)
                    continue
                if len(safe[field]) >= MAX_METADATA_ITEMS:
                    _diagnose(diagnostics, kind, "metadata_limit")
                    continue
                safe[field].append(asset)
                if identity is None:
                    continue
                resources[identity] = (kind, asset, payload)
                if explicit_conflict:
                    conflicts.add(identity)
                    _diagnose(diagnostics, kind, "resource_conflict", identity)
                if not safe_only and status == "available":
                    sources[identity] = {"kind": kind, "resource_id": identity, "url": item["url"]}

    for identity in conflicts:
        sources.pop(identity, None)
        if identity in resources:
            kind, asset, _ = resources[identity]
            asset["status" if kind == "image" else "resource_status"] = "conflict"

    for row in rows:
        for item in _items(row, "evidence", "evidence", diagnostics):
            if not isinstance(item, dict):
                _diagnose(diagnostics, "evidence", "invalid_item")
                continue
            resource_id = _identity(item.get("resource_id")) or "unknown"
            evidence_type = _text(item, "type", "evidence", resource_id, diagnostics)
            if evidence_type not in {"image", "attachment"}:
                status = "invalid_type"
            elif resource_id in conflicts:
                status = "conflict"
            elif resource_id not in resources:
                status = "missing"
            elif resources[resource_id][0] != evidence_type:
                status = "type_mismatch"
            else:
                status = "resolved"
            evidence = {"type": evidence_type, "resource_id": resource_id,
                        "location": _text(item, "location", "evidence", resource_id, diagnostics),
                        "resource_status": status}
            if status != "resolved":
                _diagnose(diagnostics, "evidence", status, resource_id)
            if evidence in safe["evidence"]:
                continue
            if len(safe["evidence"]) >= MAX_METADATA_ITEMS:
                _diagnose(diagnostics, "evidence", "metadata_limit")
                continue
            safe["evidence"].append(evidence)
    return safe, list(sources.values())


def normalize_document_assets(row: dict) -> tuple[dict, list[dict]]:
    """Return safe metadata and transient, syntax-checked HTTP(S) sources.

    ``available`` describes URL syntax, not reachability or trusted content.
    Only the first result belongs in document/model state. Never persist or
    forward the source list there. No requests, configuration or I/O are used.
    """
    return _normalize([_copy_metadata(row)], safe_only=False)


def merge_document_assets(target: dict, incoming: dict) -> None:
    """Merge safe metadata for the same parent document, changing only target.

    Source URL conflicts belong to the capture layer; this function ignores all
    raw URLs. Evidence is resolved again against the combined resource registry.
    """
    safe, _ = _normalize([_copy_metadata(target), _copy_metadata(incoming)], safe_only=True)
    target.update(safe)
