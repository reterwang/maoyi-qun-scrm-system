"""Durable, immutable WeKnora revisions with locally controlled activation.

Remote indexing never grants online visibility: readers use active_snapshot only.
All tables are additive; legacy candidates retain their original publish backend.
"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .config import Settings
from .weknora_client import WeKnoraClient
from .support_drafts import candidate_view


SCHEMA_SQL = """
ALTER TABLE knowledge_candidates ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'legacy';
ALTER TABLE knowledge_candidates ADD COLUMN IF NOT EXISTS business_id TEXT;
ALTER TABLE knowledge_candidates ADD COLUMN IF NOT EXISTS managed_knowledge_id TEXT;
ALTER TABLE knowledge_candidates ADD COLUMN IF NOT EXISTS revision_id TEXT;
ALTER TABLE knowledge_candidates ADD COLUMN IF NOT EXISTS replaces_legacy_document_ids JSONB NOT NULL DEFAULT '[]'::jsonb;
CREATE TABLE IF NOT EXISTS knowledge_managed (
    business_id TEXT NOT NULL,
    knowledge_id TEXT NOT NULL,
    active_revision_id TEXT,
    PRIMARY KEY (business_id, knowledge_id)
);
CREATE TABLE IF NOT EXISTS knowledge_revisions (
    revision_id TEXT PRIMARY KEY,
    operation_id TEXT UNIQUE NOT NULL,
    candidate_id TEXT NOT NULL REFERENCES knowledge_candidates(candidate_id),
    business_id TEXT NOT NULL,
    knowledge_id TEXT NOT NULL,
    knowledge_base_id TEXT NOT NULL,
    previous_revision_id TEXT,
    remote_document_id TEXT,
    phase TEXT NOT NULL DEFAULT 'prepared',
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    question TEXT NOT NULL,
    replaces_legacy_document_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    source_file TEXT,
    error TEXT,
    delete_task_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_knowledge_revisions_candidate ON knowledge_revisions(candidate_id);
CREATE INDEX IF NOT EXISTS idx_knowledge_revisions_pending ON knowledge_revisions(phase, updated_at);
ALTER TABLE knowledge_revisions ADD COLUMN IF NOT EXISTS approved_answer_json JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE knowledge_revisions ADD COLUMN IF NOT EXISTS answer_evaluation_json JSONB;
"""


class KnowledgeVersions:
    """Own publication state, preserving previous versions until verified activation."""

    def __init__(self, settings: Settings, client: WeKnoraClient | None = None, review_config: Any = None, *, answer_validator: Any = None):
        self.settings = settings
        self.client = client or WeKnoraClient(settings)
        self.review_config = review_config
        # Explicit dependency injection is for isolated tests, never an API flag.
        self.answer_validator = answer_validator

    def _connect(self):
        return psycopg.connect(self.settings.database_url, row_factory=dict_row)

    @staticmethod
    def initialize(conn) -> None:
        """Apply additive schema after the existing knowledge schema."""
        conn.execute(SCHEMA_SQL)

    def active_snapshot(self, business_id: str) -> dict[str, Any]:
        """Return only locally active remote versions and their legacy suppressions."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT r.* FROM knowledge_managed m JOIN knowledge_revisions r
                   ON r.revision_id=m.active_revision_id AND r.business_id=m.business_id
                   WHERE m.business_id=%s AND r.phase='active'""", (business_id,),
            ).fetchall()
        return {
            "knowledge_ids": [r["remote_document_id"] for r in rows],
            "versions": {r["remote_document_id"]: r["revision_id"] for r in rows},
            "managed_knowledge_ids": {r["remote_document_id"]: r["knowledge_id"] for r in rows},
            "suppressed_legacy_ids": sorted({value for r in rows for value in r["replaces_legacy_document_ids"]}),
            "knowledge_base_ids": sorted({r["knowledge_base_id"] for r in rows}),
        }

    @staticmethod
    def replacement_ids(value: Any) -> list[str]:
        """Validate explicit reviewer choices; generated suggestions are never used."""
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > 100:
            raise ValueError("replacement document IDs must be a list of at most 100 values")
        if any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in value):
            raise ValueError("invalid replacement document ID")
        return list(dict.fromkeys(v.strip() for v in value))

    def publish(self, candidate: dict[str, Any], edits: dict[str, Any], policy: Any) -> dict[str, Any]:
        """Prepare exactly one durable operation and attempt bounded progress."""
        self.settings.require_remote_knowledge_writes()
        business_id, kb_id = policy.business_id, policy.knowledge_base_id
        target = edits.get("target_managed_knowledge_id")
        if target is not None and (not isinstance(target, str) or not target.strip() or len(target) > 200):
            raise ValueError("invalid target managed knowledge ID")
        replacements = self.replacement_ids(edits.get("replaces_legacy_document_ids"))
        with self._connect() as conn:
            current = conn.execute(
                "SELECT * FROM knowledge_candidates WHERE candidate_id=%s AND account_id=%s AND binding_id=%s FOR UPDATE",
                (candidate["candidate_id"], candidate["account_id"], candidate["binding_id"]),
            ).fetchone()
            if not current:
                raise KeyError("candidate not found")
            # Serialize the privacy decision with operation creation. The outer
            # service read can become stale before this candidate lock is held.
            gap = conn.execute(
                "SELECT used_extra_data FROM knowledge_gaps WHERE gap_id=%s FOR UPDATE",
                (current["gap_id"],),
            ).fetchone()
            if not gap or gap["used_extra_data"] or current["status"] == "case_only":
                raise ValueError("case-only replies cannot be published as shared knowledge")
            if current["status"] in {"publishing", "awaiting_verification", "verification_failed", "published"} and current.get("provider") == "weknora":
                revision_id = current["revision_id"]
            else:
                if current["status"] not in {"pending_review", "publish_failed"}:
                    raise ValueError("candidate is not available for publishing")
                # A reviewer must explicitly identify a managed target. AI inferred
                # legacy identities are intentionally not reused here.
                knowledge_id = str(target or current.get("managed_knowledge_id") or f"WK-{uuid.uuid4().hex}")
                if target:
                    managed = conn.execute(
                        "SELECT * FROM knowledge_managed WHERE business_id=%s AND knowledge_id=%s FOR UPDATE",
                        (business_id, knowledge_id),
                    ).fetchone()
                    own_withdrawn_identity = current.get("provider") == "weknora" and current.get("managed_knowledge_id") == knowledge_id
                    if not managed or (not managed["active_revision_id"] and not own_withdrawn_identity):
                        raise ValueError("managed target is not active in this business")
                else:
                    conn.execute(
                        "INSERT INTO knowledge_managed(business_id,knowledge_id) VALUES(%s,%s) ON CONFLICT DO NOTHING",
                        (business_id, knowledge_id),
                    )
                    managed = conn.execute(
                        "SELECT * FROM knowledge_managed WHERE business_id=%s AND knowledge_id=%s FOR UPDATE",
                        (business_id, knowledge_id),
                    ).fetchone()
                revision_id, operation_id = str(uuid.uuid4()), str(uuid.uuid4())
                if managed["active_revision_id"]:
                    previous = conn.execute("SELECT replaces_legacy_document_ids FROM knowledge_revisions WHERE revision_id=%s", (managed["active_revision_id"],)).fetchone()
                    replacements = list(dict.fromkeys(previous["replaces_legacy_document_ids"] + replacements))
                # Explicitly encode stable identity without altering the approved body.
                content = candidate["markdown_content"].replace(f"知识ID：{candidate['knowledge_id']}", f"知识ID：{knowledge_id}").replace(f"ChunkID：{candidate['knowledge_id']}", f"ChunkID：{knowledge_id}")
                content += f"\n\n受管知识ID：{knowledge_id}\n业务：{business_id}\n版本：{revision_id}\n"
                content_hash = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
                conn.execute(
                    """INSERT INTO knowledge_revisions(revision_id,operation_id,candidate_id,business_id,
                       knowledge_id,knowledge_base_id,previous_revision_id,title,content,content_hash,question,
                       replaces_legacy_document_ids,approved_answer_json) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb)""",
                    (revision_id, operation_id, candidate["candidate_id"], business_id, knowledge_id, kb_id,
                     managed["active_revision_id"], candidate["title"], content, content_hash,
                     str(candidate.get("resolved_query") or candidate.get("question") or ""), json.dumps(replacements),
                     json.dumps({key: candidate.get(key) for key in ("knowledge_question", "standard_answer", "scenario", "steps", "notes",
                                "example_questions", "account_id", "binding_id")}, ensure_ascii=False)),
                )
                conn.execute(
                    """UPDATE knowledge_candidates SET provider='weknora',business_id=%s,managed_knowledge_id=%s,
                       revision_id=%s,knowledge_id=%s,replaces_legacy_document_ids=%s::jsonb,title=%s,scenario=%s,knowledge_question=%s,standard_answer=%s,
                       steps=%s,notes=%s,example_questions=%s::jsonb,business_line=%s,applicable_roles=%s::jsonb,
                       markdown_content=%s,content_hash=%s,status='awaiting_verification',publish_mode='remote_publish',
                       publish_error=NULL,verification_attempts=0,verification_next_at=NOW(),updated_at=NOW()
                       WHERE candidate_id=%s""",
                    (business_id, knowledge_id, revision_id, knowledge_id, json.dumps(replacements), candidate["title"],
                     candidate["scenario"], candidate.get("knowledge_question"), candidate["standard_answer"], candidate.get("steps") or "",
                     candidate.get("notes") or "", json.dumps(candidate.get("example_questions") or []),
                     candidate.get("business_line") or "common", json.dumps(candidate.get("applicable_roles") or ["all"]),
                     content, content_hash, candidate["candidate_id"]),
                )
            conn.commit()
        # Real answer replay is worker work, not a multi-minute HTTP publish call.
        return self.progress(revision_id, defer_answer_evaluation=self.answer_validator is None)

    def _source_path(self, revision: dict[str, Any]) -> Path:
        # Hash configured identifiers as well: filesystem scope must never depend
        # on title text or caller-supplied path characters.
        business = hashlib.sha256(revision["business_id"].encode()).hexdigest()[:24]
        knowledge = hashlib.sha256(revision["knowledge_id"].encode()).hexdigest()[:24]
        return Path(self.settings.knowledge_output_dir) / "weknora" / business / knowledge / f"{revision['revision_id']}.md"

    def progress(self, revision_id: str, *, defer_answer_evaluation: bool = False) -> dict[str, Any]:
        """Recover or advance an operation under a session advisory lock."""
        self.settings.require_remote_knowledge_writes()
        with self._connect() as conn:
            locked = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked", (revision_id,)).fetchone()["locked"]
            conn.commit()
            if not locked:
                raise ValueError("knowledge version operation is already running")
            try:
                revision = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s", (revision_id,)).fetchone()
                if not revision:
                    raise KeyError("knowledge revision not found")
                if revision["phase"] in {"active", "superseded", "revoked", "delete_pending", "deleted"}:
                    return self._result(conn, revision_id)
                try:
                    self._advance_remote(conn, revision, defer_answer_evaluation=defer_answer_evaluation)
                except Exception:
                    # Persist a generic error: HTTP bodies and approved content may
                    # contain sensitive data and must not enter error/audit fields.
                    conn.rollback()
                    self._pending(conn, revision_id, "WeKnora operation incomplete; retry verification", failure=True)
                return self._result(conn, revision_id)
            finally:
                conn.rollback()
                conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (revision_id,))
                conn.commit()

    def _advance_remote(self, conn, revision: dict[str, Any], *, defer_answer_evaluation: bool = False) -> None:
        revision_id = revision["revision_id"]
        if revision["phase"] == "prepared":
            path = self._source_path(revision)
            path.parent.mkdir(parents=True, exist_ok=True)
            # An immutable file is exclusively created; a retry can reuse identical bytes.
            if path.exists():
                if path.read_text(encoding="utf-8") != revision["content"]:
                    raise RuntimeError("immutable source content mismatch")
            else:
                with path.open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write(revision["content"])
            conn.execute("UPDATE knowledge_revisions SET phase='creating',source_file=%s,updated_at=NOW() WHERE revision_id=%s", (str(path), revision_id))
            conn.commit()  # Commit intent before the irreversible remote request.
            revision["phase"] = "creating"
            remote_id = self.client.create(revision["knowledge_base_id"], revision["title"], revision["content"], revision["operation_id"])
            conn.execute("UPDATE knowledge_revisions SET remote_document_id=%s,phase='indexing',updated_at=NOW() WHERE revision_id=%s", (remote_id, revision_id))
            conn.commit()
            revision["remote_document_id"], revision["phase"] = remote_id, "indexing"
        elif revision["phase"] in {"creating", "uncertain"}:
            matches = self.client.find_operation(revision["knowledge_base_id"], revision["operation_id"])
            if len(matches) != 1:
                conn.execute("UPDATE knowledge_revisions SET phase='uncertain',error=%s,updated_at=NOW() WHERE revision_id=%s",
                             ("Creation result is uncertain; reconcile the remote operation before retrying", revision_id))
                conn.commit()
                self._pending(conn, revision_id, "Creation result is uncertain; manual reconciliation required", terminal=True)
                return
            remote_id = matches[0]["id"]
            conn.execute("UPDATE knowledge_revisions SET remote_document_id=%s,phase='indexing',updated_at=NOW() WHERE revision_id=%s", (remote_id, revision_id))
            conn.commit()
            revision["remote_document_id"], revision["phase"] = remote_id, "indexing"
        elif revision["phase"] == "conflict":
            self._pending(conn, revision_id, "Active version changed; review and withdraw this version", terminal=True)
            return
        remote = self.client.get(revision["remote_document_id"])
        if remote.get("knowledge_base_id") != revision["knowledge_base_id"]:
            raise RuntimeError("remote knowledge scope mismatch")
        parse_status = remote.get("parse_status")
        if parse_status != "completed":
            self._pending(conn, revision_id, "Indexing failed" if parse_status == "failed" else "Waiting for WeKnora indexing", terminal=parse_status == "failed")
            return
        active = conn.execute(
            """SELECT r.remote_document_id FROM knowledge_managed m JOIN knowledge_revisions r
               ON r.revision_id=m.active_revision_id WHERE m.business_id=%s AND r.phase='active'
               AND r.knowledge_base_id=%s AND r.revision_id IS DISTINCT FROM %s""",
            (revision["business_id"], revision["knowledge_base_id"], revision["previous_revision_id"]),
        ).fetchall()
        allowlist = list(dict.fromkeys([r["remote_document_id"] for r in active] + [revision["remote_document_id"]]))
        docs = self.client.search(revision["knowledge_base_id"], revision["question"], allowlist)
        if not any(d.get("document_id") == revision["remote_document_id"] and str(d.get("content") or "").strip() for d in docs):
            self._pending(conn, revision_id, "Original question did not retrieve the new version")
            return
        if defer_answer_evaluation:
            conn.execute("""UPDATE knowledge_candidates SET status='awaiting_verification',
                         verification_next_at=NOW(),publish_error='Answer validation queued',updated_at=NOW()
                         WHERE candidate_id=%s AND revision_id=%s AND status<>'case_only'""",
                         (revision["candidate_id"], revision_id))
            conn.commit()
            return
        from .knowledge_answer_validation import KnowledgeAnswerValidator
        validator = self.answer_validator or KnowledgeAnswerValidator(self.settings, self.client)
        evaluation = validator.evaluate(revision, allowlist)
        if not isinstance(evaluation, dict):
            evaluation = {"passed": False, "mode": "weknora_answer", "error_code": "invalid_evaluation_report"}
        conn.execute("UPDATE knowledge_revisions SET answer_evaluation_json=%s::jsonb,updated_at=NOW() WHERE revision_id=%s",
                     (json.dumps(evaluation, ensure_ascii=False), revision_id))
        conn.commit()
        revision["answer_evaluation_json"] = evaluation
        if not self._answer_check_passed(revision):
            self._pending(conn, revision_id, "Answer validation did not pass; the previous version remains active", failure=True)
            return
        self._activate(conn, revision)

    def _answer_check_passed(self, revision: dict[str, Any]) -> bool:
        report = revision.get("answer_evaluation_json") or {}
        cases = report.get("cases") or []
        return (report.get("passed") is True and report.get("content_hash") == revision["content_hash"]
                and report.get("revision_id") == revision["revision_id"]
                and isinstance(cases, list) and len(cases) >= 3
                and all(isinstance(case, dict) and case.get("passed") is True for case in cases)
                and {"original", "unrelated", "private_case"}.issubset({case.get("case_id") for case in cases})
                and (report.get("simulation") is False or self.answer_validator is not None))

    def _activate(self, conn, revision: dict[str, Any]) -> None:
        if not self._answer_check_passed(revision):
            self._pending(conn, revision["revision_id"], "Answer validation is required before activation", terminal=True)
            return
        current = conn.execute("SELECT * FROM knowledge_managed WHERE business_id=%s AND knowledge_id=%s FOR UPDATE",
                               (revision["business_id"], revision["knowledge_id"])).fetchone()
        candidate = conn.execute("SELECT * FROM knowledge_candidates WHERE candidate_id=%s FOR UPDATE", (revision["candidate_id"],)).fetchone()
        gap = conn.execute("SELECT used_extra_data FROM knowledge_gaps WHERE gap_id=%s FOR UPDATE", (candidate["gap_id"],)).fetchone()
        if gap["used_extra_data"]:
            conn.rollback()
            self._pending(conn, revision["revision_id"], "Case-only replies cannot become shared knowledge", terminal=True)
            return
        if candidate.get("revision_id") != revision["revision_id"] or current["active_revision_id"] != revision["previous_revision_id"]:
            conn.execute("UPDATE knowledge_revisions SET phase='conflict',updated_at=NOW() WHERE revision_id=%s", (revision["revision_id"],))
            conn.commit()
            self._pending(conn, revision["revision_id"], "Active version changed; review and withdraw this version", terminal=True)
            return
        if revision["previous_revision_id"]:
            conn.execute("UPDATE knowledge_revisions SET phase='superseded',updated_at=NOW() WHERE revision_id=%s", (revision["previous_revision_id"],))
        conn.execute("UPDATE knowledge_managed SET active_revision_id=%s WHERE business_id=%s AND knowledge_id=%s",
                     (revision["revision_id"], revision["business_id"], revision["knowledge_id"]))
        conn.execute("UPDATE knowledge_revisions SET phase='active',error=NULL,updated_at=NOW() WHERE revision_id=%s", (revision["revision_id"],))
        conn.execute("""UPDATE knowledge_candidates SET status='published',published_document_id=%s,source_file=%s,
                     publish_error=NULL,regression_json=%s::jsonb,verification_attempts=verification_attempts+1,
                     verification_last_at=NOW(),verification_next_at=NULL,published_at=NOW(),updated_at=NOW() WHERE candidate_id=%s""",
                     (revision["remote_document_id"], str(self._source_path(revision)), json.dumps(revision["answer_evaluation_json"]), revision["candidate_id"]))
        conn.execute("UPDATE knowledge_gaps SET status='published',updated_at=NOW() WHERE gap_id=%s", (candidate["gap_id"],))
        conn.execute("INSERT INTO knowledge_review_events(candidate_id,account_id,binding_id,action) VALUES(%s,%s,%s,'published')",
                     (candidate["candidate_id"], candidate["account_id"], candidate["binding_id"]))
        conn.commit()

    def _pending(self, conn, revision_id: str, error: str, *, terminal: bool = False, failure: bool = False) -> None:
        revision = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s", (revision_id,)).fetchone()
        row = conn.execute("SELECT * FROM knowledge_candidates WHERE candidate_id=%s FOR UPDATE", (revision["candidate_id"],)).fetchone()
        if row.get("revision_id") != revision_id or row["status"] in {"pending_review", "case_only"}:
            conn.rollback()
            return
        attempts = int(row.get("verification_attempts") or 0) + 1
        exhausted = terminal or attempts >= getattr(self.review_config, "verification_max_attempts", 5)
        status = "verification_failed" if exhausted else "awaiting_verification"
        delay = self.review_config.retry_delay_seconds(attempts) if self.review_config else min(30 * 2 ** min(attempts - 1, 4), 3600)
        next_at = None if exhausted else datetime.now(timezone.utc) + timedelta(seconds=delay)
        conn.execute("""UPDATE knowledge_candidates SET status=%s,publish_error=%s,verification_attempts=%s,
                     verification_last_at=NOW(),verification_next_at=%s,published_document_id=%s,source_file=%s,
                     regression_json=%s::jsonb,updated_at=NOW() WHERE candidate_id=%s""",
                     (status, error, attempts, next_at, revision["remote_document_id"], revision["source_file"],
                      json.dumps({**(revision.get("answer_evaluation_json") or {}), "passed": False, "mode": "weknora_answer", "error": error}), revision["candidate_id"]))
        conn.execute("UPDATE knowledge_gaps SET status=CASE WHEN used_extra_data THEN 'case_only' ELSE %s END,updated_at=NOW() WHERE gap_id=%s", (status, row["gap_id"]))
        if failure:
            conn.execute("UPDATE knowledge_revisions SET error=%s,updated_at=NOW() WHERE revision_id=%s", (error, revision_id))
        conn.commit()

    def quarantine_case_only(
        self, gap_id: str, account_id: str, binding_id: str, reply: str,
        source_note: str = "", source_message_id: str = "",
    ) -> dict[str, Any]:
        """Persist privacy corrections before reuse, revoke locally, queue remote cleanup.

        Match the publisher's advisory lock before taking row locks, so an in-flight
        indexing/activation pass cannot undo the correction after it returns.
        """
        for _attempt in range(3):
            with self._connect() as conn:
                observed = conn.execute(
                    "SELECT revision_id FROM knowledge_candidates WHERE gap_id=%s AND account_id=%s AND binding_id=%s",
                    (gap_id, account_id, binding_id),
                ).fetchone()
                observed_revision = observed["revision_id"] if observed else None
                if observed_revision:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (observed_revision,))
                candidate = conn.execute(
                    "SELECT * FROM knowledge_candidates WHERE gap_id=%s AND account_id=%s AND binding_id=%s FOR UPDATE",
                    (gap_id, account_id, binding_id),
                ).fetchone()
                if candidate and candidate.get("revision_id") != observed_revision:
                    conn.rollback()
                    continue
                gap = conn.execute(
                    """UPDATE knowledge_gaps SET human_reply=%s,used_extra_data=TRUE,source_note=%s,
                       source_message_id=%s,status='case_only',updated_at=NOW()
                       WHERE gap_id=%s AND account_id=%s AND binding_id=%s RETURNING *""",
                    (reply, source_note, source_message_id, gap_id, account_id, binding_id),
                ).fetchone()
                if not gap:
                    raise KeyError("knowledge gap not found")
                if candidate:
                    active_rows = conn.execute(
                        """SELECT m.*,r.previous_revision_id FROM knowledge_managed m JOIN knowledge_revisions r
                           ON r.revision_id=m.active_revision_id WHERE r.candidate_id=%s FOR UPDATE OF m,r""",
                        (candidate["candidate_id"],),
                    ).fetchall()
                    for active in active_rows:
                        previous_id = active["previous_revision_id"]
                        previous = conn.execute(
                            """SELECT r.*,g.used_extra_data FROM knowledge_revisions r
                               JOIN knowledge_candidates c ON c.candidate_id=r.candidate_id
                               JOIN knowledge_gaps g ON g.gap_id=c.gap_id WHERE r.revision_id=%s FOR UPDATE OF r""",
                            (previous_id,),
                        ).fetchone() if previous_id else None
                        if previous and previous["candidate_id"] != candidate["candidate_id"] and previous["phase"] == "superseded" and not previous["used_extra_data"]:
                            conn.execute("UPDATE knowledge_revisions SET phase='active',updated_at=NOW() WHERE revision_id=%s", (previous_id,))
                        else:
                            previous_id = None
                        conn.execute(
                            "UPDATE knowledge_managed SET active_revision_id=%s WHERE business_id=%s AND knowledge_id=%s",
                            (previous_id, active["business_id"], active["knowledge_id"]),
                        )
                    conn.execute(
                        """UPDATE knowledge_revisions SET phase=CASE WHEN phase='delete_pending' THEN phase ELSE 'revoked' END,
                           error='Case-only correction; remote cleanup pending',updated_at=NOW()
                           WHERE candidate_id=%s AND phase<>'deleted'""", (candidate["candidate_id"],),
                    )
                    conn.execute(
                        """UPDATE knowledge_candidates SET status='case_only',published_document_id=NULL,
                           publish_error=NULL,verification_next_at=NULL,updated_at=NOW() WHERE candidate_id=%s""",
                        (candidate["candidate_id"],),
                    )
                    conn.execute(
                        "INSERT INTO knowledge_review_events(candidate_id,account_id,binding_id,action) VALUES(%s,%s,%s,'case_only')",
                        (candidate["candidate_id"], account_id, binding_id),
                    )
                conn.commit()
                return {"gap": dict(gap), "candidate": None, "revoked": bool(candidate), "cleanup": "pending" if candidate else None}
        raise ValueError("candidate changed during privacy correction; retry")

    def rollback(self, candidate: dict[str, Any], reason: str) -> dict[str, Any]:
        """Revoke locally first; remote deletion is recoverable asynchronous cleanup."""
        self.settings.require_remote_knowledge_writes()
        if candidate.get("status") == "case_only":
            raise ValueError("case-only knowledge cannot be reopened through rollback")
        revision_id = candidate["revision_id"]
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (revision_id,))
            revision = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s FOR UPDATE", (revision_id,)).fetchone()
            managed = conn.execute("SELECT * FROM knowledge_managed WHERE business_id=%s AND knowledge_id=%s FOR UPDATE",
                                   (revision["business_id"], revision["knowledge_id"])).fetchone()
            latest = conn.execute(
                """SELECT c.status,g.used_extra_data FROM knowledge_candidates c
                   JOIN knowledge_gaps g ON g.gap_id=c.gap_id WHERE c.candidate_id=%s FOR UPDATE OF c""",
                (candidate["candidate_id"],),
            ).fetchone()
            if latest["status"] == "case_only" or latest["used_extra_data"]:
                raise ValueError("case-only knowledge cannot be reopened through rollback")
            if revision["phase"] == "active":
                if managed["active_revision_id"] != revision_id:
                    raise ValueError("a newer knowledge version is active; rollback it first")
                previous = revision["previous_revision_id"]
                if previous:
                    restored = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s FOR UPDATE", (previous,)).fetchone()
                    if not restored or restored["phase"] != "superseded":
                        raise ValueError("previous version is unavailable for rollback")
                    conn.execute("UPDATE knowledge_revisions SET phase='active',updated_at=NOW() WHERE revision_id=%s", (previous,))
                conn.execute("UPDATE knowledge_managed SET active_revision_id=%s WHERE business_id=%s AND knowledge_id=%s",
                             (previous, revision["business_id"], revision["knowledge_id"]))
            elif revision["phase"] == "superseded":
                raise ValueError("a newer knowledge version is active; rollback it first")
            conn.execute("UPDATE knowledge_revisions SET phase='revoked',updated_at=NOW() WHERE revision_id=%s", (revision_id,))
            result = {"action": "restore" if revision["previous_revision_id"] else "revoke", "reason": reason,
                      "revision_id": revision_id, "previous_revision_id": revision["previous_revision_id"], "cleanup": "pending"}
            saved = conn.execute("""UPDATE knowledge_candidates SET status='pending_review',reviewer_note=%s,
                     rollback_json=%s::jsonb,rolled_back_at=NOW(),published_document_id=NULL,source_file=NULL,
                     regression_json=NULL,publish_error=NULL,verification_next_at=NULL,published_at=NULL,updated_at=NOW()
                     WHERE candidate_id=%s AND revision_id=%s RETURNING *""",
                     (reason, json.dumps(result), candidate["candidate_id"], revision_id)).fetchone()
            conn.execute("UPDATE knowledge_gaps SET status='candidate_ready',updated_at=NOW() WHERE gap_id=%s", (candidate["gap_id"],))
            conn.execute("INSERT INTO knowledge_review_events(candidate_id,account_id,binding_id,action) VALUES(%s,%s,%s,'rolled_back')",
                         (candidate["candidate_id"], candidate["account_id"], candidate["binding_id"]))
            conn.commit()
        self.cleanup(revision_id)
        return {"candidate": candidate_view(saved), "rollback": result}

    def cleanup(self, revision_id: str) -> None:
        """Queue deletion after revocation; never assert queued means deleted."""
        if not self.settings.allow_remote_knowledge_writes:
            return
        with self._connect() as conn:
            revision = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s FOR UPDATE", (revision_id,)).fetchone()
            if not revision or revision["phase"] not in {"revoked", "delete_pending"}:
                return
            try:
                if revision["phase"] == "delete_pending":
                    # Complete, KB-authorized listing distinguishes true absence
                    # from 404s caused by an unavailable endpoint or lost access.
                    matches = self.client.find_operation(revision["knowledge_base_id"], revision["operation_id"])
                    if not matches:
                        conn.execute("UPDATE knowledge_revisions SET phase='deleted',error=NULL,updated_at=NOW() WHERE revision_id=%s", (revision_id,))
                    else:
                        conn.execute("UPDATE knowledge_revisions SET error='Remote deletion queued; awaiting confirmation',updated_at=NOW() WHERE revision_id=%s", (revision_id,))
                    conn.commit()
                    return
                if not revision["remote_document_id"]:
                    # A timed-out create may still exist; reconcile without creating.
                    matches = self.client.find_operation(revision["knowledge_base_id"], revision["operation_id"])
                    if len(matches) != 1:
                        conn.execute("UPDATE knowledge_revisions SET error='Revoked locally; remote cleanup requires reconciliation' WHERE revision_id=%s", (revision_id,))
                        conn.commit()
                        return
                    revision["remote_document_id"] = matches[0]["id"]
                task = self.client.delete(revision["remote_document_id"])
                conn.execute("UPDATE knowledge_revisions SET phase='delete_pending',remote_document_id=%s,delete_task_id=%s,error=NULL,updated_at=NOW() WHERE revision_id=%s",
                             (revision["remote_document_id"], task["task_id"], revision_id))
            except Exception:
                conn.execute("UPDATE knowledge_revisions SET error='Revoked locally; remote deletion pending retry',updated_at=NOW() WHERE revision_id=%s", (revision_id,))
            conn.commit()

    def _result(self, conn, revision_id: str) -> dict[str, Any]:
        revision = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s", (revision_id,)).fetchone()
        candidate = conn.execute("SELECT * FROM knowledge_candidates WHERE candidate_id=%s", (revision["candidate_id"],)).fetchone()
        managed = conn.execute("SELECT active_revision_id FROM knowledge_managed WHERE business_id=%s AND knowledge_id=%s", (revision["business_id"], revision["knowledge_id"])).fetchone()
        candidate.update(version_phase=revision["phase"], is_active=managed["active_revision_id"] == revision_id,
                         version_error=revision["error"], delete_task_id=revision["delete_task_id"],
                         answer_evaluation_json=revision.get("answer_evaluation_json"))
        return {"candidate": candidate_view(candidate), "publish": {"document_id": revision["remote_document_id"], "provider": "weknora", "revision_id": revision_id, "phase": revision["phase"]},
                "regression": candidate.get("regression_json") or {"passed": False}}
