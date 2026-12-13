"""Incrementally synchronize local SCRM business rows to the central server."""

import base64
import hashlib
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "tables": (
        "conversations",
        "conversation_scene_assignments",
        "messages",
        "reply_records",
        "reply_review_events",
        "reply_chain_annotations",
        "merchant_needs",
        "media_files",
        "group_members",
        "ai_evaluation_runs",
        "ai_reply_evaluations",
        "ai_improvement_suggestions",
        "quality_review_actions",
    ),
    "interval_seconds": 30,
    "batch_size": 100,
    "max_batches_per_pass": 20,
    "timeout_seconds": 20,
}
# ========================================================================


DELETED_HASH_PREFIX = "scrm-cloud-sync-deleted-v1"
EXCLUDED_COLUMNS = {
    # The first version uploads media metadata only. Local paths and media
    # decryption material stay on the workstation.
    "media_files": frozenset({"file_path", "aes_key"}),
}


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        return value
    return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class CloudSyncWorker:
    def __init__(
        self,
        *,
        database_path: Path,
        endpoint_url: str,
        token_provider: Callable[[], str],
        current_version: str,
        enabled: bool = True,
        interval_seconds: int | None = None,
        batch_size: int | None = None,
        timeout_seconds: int | None = None,
        transport: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        logger: Callable[[str, dict[str, Any]], None] | None = None,
        binding_id: str = "",
    ):
        self.database_path = Path(database_path)
        self.endpoint_url = str(endpoint_url or "").strip()
        self.token_provider = token_provider
        self.current_version = str(current_version or "")
        self.binding_id = str(binding_id or "").strip()
        self.binding_error = "binding_id is required" if not self.binding_id else ""
        self.enabled = bool(enabled) and not self.binding_error
        self.interval_seconds = max(10, int(interval_seconds or USER_CONFIG["interval_seconds"]))
        self.batch_size = min(200, max(1, int(batch_size or USER_CONFIG["batch_size"])))
        self.timeout_seconds = max(3, int(timeout_seconds or USER_CONFIG["timeout_seconds"]))
        self.transport = transport
        self.logger = logger
        self._status_lock = threading.RLock()
        self._status = {
            "enabled": self.enabled,
            "binding_id": self.binding_id,
            "endpoint": self.endpoint_url,
            "state": "configuration_error" if self.binding_error else ("waiting_for_login" if self.enabled else "disabled"),
            "last_attempt_at": None,
            "last_success_at": None,
            "last_error": self.binding_error,
            "last_rows_sent": 0,
            "last_rows_changed": 0,
        }

    def status(self) -> dict[str, Any]:
        with self._status_lock:
            return dict(self._status)

    def _set_status(self, **values: Any) -> None:
        with self._status_lock:
            self._status.update(values)

    def _log(self, event: str, payload: dict[str, Any]) -> None:
        if self.logger:
            try:
                self.logger(event, payload)
            except Exception:
                pass

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS cloud_sync_state (
                binding_id TEXT NOT NULL,
                table_name TEXT NOT NULL,
                row_key TEXT NOT NULL,
                row_hash TEXT NOT NULL,
                synced_at INTEGER NOT NULL,
                PRIMARY KEY (binding_id, table_name, row_key)
            )
            """
        )
        columns = [row[1] for row in connection.execute('PRAGMA table_info("cloud_sync_state")').fetchall()]
        if "binding_id" not in columns:
            connection.execute("ALTER TABLE cloud_sync_state RENAME TO cloud_sync_state_legacy")
            connection.execute(
                """CREATE TABLE cloud_sync_state (
                    binding_id TEXT NOT NULL, table_name TEXT NOT NULL, row_key TEXT NOT NULL,
                    row_hash TEXT NOT NULL, synced_at INTEGER NOT NULL,
                    PRIMARY KEY (binding_id, table_name, row_key)
                )"""
            )
            # Legacy state has no binding identity and cannot be safely assigned
            # to a tenant. Re-upload from the binding-isolated journal instead.
            connection.execute("DROP TABLE cloud_sync_state_legacy")
        connection.commit()
        return connection

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
        return bool(
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
        )

    @staticmethod
    def _table_columns(connection: sqlite3.Connection, table_name: str) -> tuple[list[str], list[str]]:
        columns = connection.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        names = [str(item["name"]) for item in columns]
        primary_keys = [
            str(item["name"])
            for item in sorted(columns, key=lambda item: int(item["pk"] or 0))
            if int(item["pk"] or 0) > 0
        ]
        return names, primary_keys

    @staticmethod
    def _source_updated_at(payload: dict[str, Any]) -> int | None:
        for key in ("updated_at", "created_at", "received_at", "send_time"):
            value = payload.get(key)
            if value is not None:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
        return None

    def _collect_changes(self, limit: int) -> list[dict[str, Any]]:
        changes: list[dict[str, Any]] = []
        with closing(self._connect()) as connection:
            for table_name in USER_CONFIG["tables"]:
                if not self._table_exists(connection, table_name):
                    continue
                columns, primary_keys = self._table_columns(connection, table_name)
                if not columns or not primary_keys:
                    continue
                synced = {
                    row["row_key"]: row["row_hash"]
                    for row in connection.execute(
                        "SELECT row_key, row_hash FROM cloud_sync_state WHERE binding_id=? AND table_name=?",
                        (self.binding_id, table_name),
                    ).fetchall()
                }
                current_keys: set[str] = set()
                excluded = EXCLUDED_COLUMNS.get(table_name, frozenset())
                rows = connection.execute(f'SELECT * FROM "{table_name}"').fetchall()
                for row in rows:
                    raw = dict(row)
                    row_key = _canonical_json([_json_value(raw.get(key)) for key in primary_keys])
                    current_keys.add(row_key)
                    payload = {
                        key: _json_value(value)
                        for key, value in raw.items()
                        if key not in excluded
                    }
                    row_hash = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
                    if synced.get(row_key) == row_hash:
                        continue
                    if len(changes) < limit:
                        changes.append(
                            {
                                "table_name": table_name,
                                "row_key": row_key,
                                "row_hash": row_hash,
                                "source_updated_at": self._source_updated_at(payload),
                                "deleted": False,
                                "payload": payload,
                            }
                        )
                for row_key, previous_hash in synced.items():
                    if row_key in current_keys:
                        continue
                    deleted_hash = hashlib.sha256(
                        f"{DELETED_HASH_PREFIX}|{table_name}|{row_key}".encode("utf-8")
                    ).hexdigest()
                    if previous_hash == deleted_hash:
                        continue
                    if len(changes) < limit:
                        changes.append(
                            {
                                "table_name": table_name,
                                "row_key": row_key,
                                "row_hash": deleted_hash,
                                "source_updated_at": int(time.time()),
                                "deleted": True,
                                "payload": {},
                            }
                        )
            return changes

    def _mark_synced(self, rows: list[dict[str, Any]]) -> None:
        current = int(time.time())
        with closing(self._connect()) as connection:
            connection.executemany(
                """
                INSERT INTO cloud_sync_state (binding_id, table_name, row_key, row_hash, synced_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(binding_id, table_name, row_key) DO UPDATE SET
                    row_hash=excluded.row_hash,
                    synced_at=excluded.synced_at
                """,
                [
                    (self.binding_id, row["table_name"], row["row_key"], row["row_hash"], current)
                    for row in rows
                ],
            )
            connection.commit()

    def _post(self, payload: dict[str, Any], token: str) -> dict[str, Any]:
        if self.transport:
            return self.transport(payload, token)
        request = urllib.request.Request(
            self.endpoint_url,
            data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"sync server returned HTTP {exc.code}: {detail}") from exc
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _probe(self, token: str) -> dict[str, Any]:
        if self.transport:
            return {"ok": True}
        status_url = (
            self.endpoint_url[: -len("/batch")] + "/status"
            if self.endpoint_url.endswith("/batch")
            else self.endpoint_url.rstrip("/") + "/status"
        )
        request = urllib.request.Request(
            status_url,
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            method="GET",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"sync status returned HTTP {exc.code}: {detail}") from exc
        result = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(result, dict) or not result.get("ok"):
            raise RuntimeError(f"invalid sync status response: {result!r}")
        return result

    def sync_once(self) -> dict[str, Any]:
        if self.binding_error:
            self._set_status(state="configuration_error", last_error=self.binding_error)
            return self.status()
        if not self.enabled:
            self._set_status(state="disabled")
            return self.status()
        if not self.endpoint_url:
            self._set_status(state="configuration_error", last_error="cloud sync URL is empty")
            return self.status()
        token = str(self.token_provider() or "").strip()
        if not token:
            self._set_status(state="waiting_for_login", last_error="")
            return self.status()

        total_sent = 0
        total_changed = 0
        self._set_status(state="syncing", last_attempt_at=int(time.time()), last_error="")
        try:
            for _ in range(int(USER_CONFIG["max_batches_per_pass"])):
                rows = self._collect_changes(self.batch_size)
                if not rows:
                    if total_sent == 0:
                        self._probe(token)
                    break
                payload = {
                    "batch_id": str(uuid.uuid4()),
                    "binding_id": self.binding_id,
                    "client_version": self.current_version,
                    "rows": rows,
                }
                result = self._post(payload, token)
                if not isinstance(result, dict) or not result.get("ok"):
                    raise RuntimeError(f"invalid sync response: {result!r}")
                if int(result.get("received") or 0) != len(rows):
                    raise RuntimeError("sync server did not acknowledge the complete batch")
                self._mark_synced(rows)
                total_sent += len(rows)
                total_changed += int(result.get("changed") or 0)
                if len(rows) < self.batch_size:
                    break
            self._set_status(
                state="online",
                last_success_at=int(time.time()),
                last_error="",
                last_rows_sent=total_sent,
                last_rows_changed=total_changed,
            )
            if total_sent:
                self._log(
                    "cloud_sync_completed",
                    {"rows_sent": total_sent, "rows_changed": total_changed},
                )
        except Exception as exc:
            error = str(exc)
            self._set_status(state="offline_retry", last_error=error, last_rows_sent=total_sent)
            self._log("cloud_sync_failed", {"error": error})
        return self.status()

    def loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            self.sync_once()
            if stop_event.wait(self.interval_seconds):
                break
