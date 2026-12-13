"""Read-only legacy single-instance migration and operations validation."""

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

# ============================== USER_CONFIG ==============================
USER_CONFIG = {"schema_version": 1, "v0_protocol": "v0-binding-readback"}
# ========================================================================


class LegacyMigrationService:
    """Deep migration interface: plan, apply, reconcile and rollback a legacy config."""

    def __init__(self, database_path: Path, *, transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.transport = transport
        self._paused = False
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS tenant_bindings (
                    tenant_id TEXT PRIMARY KEY, scrm_instance_id TEXT NOT NULL,
                    weling_instance_id TEXT NOT NULL, config_json TEXT NOT NULL,
                    manifest_id TEXT NOT NULL, updated_at INTEGER NOT NULL,
                    UNIQUE(scrm_instance_id), UNIQUE(weling_instance_id)
                );
                CREATE TABLE IF NOT EXISTS migration_manifests (
                    manifest_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                    source_hash TEXT NOT NULL, backup_json TEXT NOT NULL,
                    report_json TEXT NOT NULL, created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS migration_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, manifest_id TEXT NOT NULL,
                    event TEXT NOT NULL, detail_json TEXT NOT NULL, created_at INTEGER NOT NULL
                );
            """)

    @staticmethod
    def _normalise(config: dict[str, Any]) -> dict[str, str]:
        required = ("tenant_id", "scrm_instance_id", "weling_instance_id")
        missing = [k for k in required if not str(config.get(k) or "").strip()]
        if missing:
            raise ValueError("missing required legacy fields: " + ", ".join(missing))
        return {k: str(config[k]).strip() for k in required}

    def _current(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as c:
            return [dict(r) for r in c.execute("SELECT tenant_id,scrm_instance_id,weling_instance_id,config_json FROM tenant_bindings ORDER BY tenant_id")]

    def dry_run(self, config: dict[str, Any]) -> dict[str, Any]:
        item = self._normalise(config)
        existing = self._current()
        conflicts = [r for r in existing if any(r[k] == item[k] and r["tenant_id"] != item["tenant_id"] for k in ("scrm_instance_id", "weling_instance_id"))]
        same = next((r for r in existing if r["tenant_id"] == item["tenant_id"]), None)
        action = "noop" if same and all(same[k] == item[k] for k in item) else ("conflict" if conflicts or (same and any(same[k] != item[k] for k in item)) else "create")
        return {"action": action, "item": item, "conflicts": conflicts, "difference": {k: {"before": (same or {}).get(k), "after": v} for k, v in item.items() if (same or {}).get(k) != v}}

    def apply(self, config: dict[str, Any], *, dry_run: bool = True) -> dict[str, Any]:
        report = self.dry_run(config)
        if dry_run or report["action"] == "noop":
            return {**report, "state": "dry_run" if dry_run else "noop"}
        if self._paused:
            return {**report, "state": "paused"}
        if report["action"] == "conflict":
            return {**report, "state": "conflict"}
        item = report["item"]
        manifest_id = str(uuid.uuid4())
        source_hash = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        backup = self._current()
        with closing(self._connect()) as c:
            c.execute("INSERT INTO migration_manifests VALUES (?,?,?,?,?,?)", (manifest_id, "applied", source_hash, json.dumps(backup), json.dumps(report), int(time.time())))
            c.execute("INSERT INTO tenant_bindings VALUES (?,?,?,?,?,?)", (item["tenant_id"], item["scrm_instance_id"], item["weling_instance_id"], json.dumps(item), manifest_id, int(time.time())))
            c.execute("INSERT INTO migration_audit(manifest_id,event,detail_json,created_at) VALUES (?,?,?,?)", (manifest_id, "apply", json.dumps(report), int(time.time())))
            c.commit()
        return {**report, "state": "applied", "manifest_id": manifest_id, "side_effects": 0}

    def reconcile(self, config: dict[str, Any]) -> dict[str, Any]:
        return self.apply(config, dry_run=False)

    def rollback(self, manifest_id: str) -> dict[str, Any]:
        with closing(self._connect()) as c:
            row = c.execute("SELECT backup_json,state FROM migration_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()
            if not row:
                return {"state": "error", "error": "manifest_not_found"}
            backup = json.loads(row["backup_json"])
            c.execute("DELETE FROM tenant_bindings")
            for item in backup:
                c.execute("INSERT INTO tenant_bindings(tenant_id,scrm_instance_id,weling_instance_id,config_json,manifest_id,updated_at) VALUES (?,?,?,?,?,?)", (item["tenant_id"], item["scrm_instance_id"], item["weling_instance_id"], item.get("config_json", "{}"), manifest_id, int(time.time())))
            c.execute("UPDATE migration_manifests SET state='rolled_back' WHERE manifest_id=?", (manifest_id,))
            c.execute("INSERT INTO migration_audit(manifest_id,event,detail_json,created_at) VALUES (?,?,?,?)", (manifest_id, "rollback", "{}", int(time.time())))
            c.commit()
        return {"state": "rolled_back", "manifest_id": manifest_id, "side_effects": 0}

    def pause(self) -> dict[str, str]:
        self._paused = True
        return {"state": "paused"}

    def resume(self) -> dict[str, str]:
        self._paused = False
        return {"state": "resumed"}

    def v0_readback(self, binding: dict[str, Any]) -> dict[str, Any]:
        if self.transport is None:
            return {"state": "disabled", "error": "mock_transport_required", "calls": 0}
        payload = {"protocol": USER_CONFIG["v0_protocol"], "binding": self._normalise(binding), "read_only": True}
        result = self.transport(payload)
        return {"state": "ok", "response": result, "calls": 1}
