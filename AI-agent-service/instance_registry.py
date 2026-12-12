"""Isolated one-to-one SCRM/Weling registry (THEB-5, Slice A).

Implemented here: the seven-table registry, resource/identity validation,
one-time validation tokens, authorization, audit redaction, conflict checks,
and the active/paused/error binding state machine.  ``pending_validation`` is
entered implicitly before ``bind`` and ``revoking`` is intentionally reserved
for the lifecycle slice.

Deferred to later slices: Slice B process start/stop and health checks; Slice C
message/callback routing and task execution; Slice D Runtime/cloud-sync
isolation; and Slice E legacy-data migration.  This module is a local,
SQLite-backed control-plane fixture and performs no production migration or
external Weling calls.
"""
from __future__ import annotations
import hashlib
import ipaddress
import json
import os
import socket
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol


class ErrorCode:
    BINDING_CONFLICT="BINDING_CONFLICT"; FORBIDDEN="FORBIDDEN"; INSTANCE_CONFLICT="INSTANCE_CONFLICT"
    INVALID_HOST="INVALID_HOST"; INVALID_PORT="INVALID_PORT"; INVALID_STATE="INVALID_STATE"
    NOT_FOUND="NOT_FOUND"; PATH_OUTSIDE_ALLOWED_ROOT="PATH_OUTSIDE_ALLOWED_ROOT"
    VALIDATION_REQUIRED="VALIDATION_REQUIRED"; WELING_CONFLICT="WELING_CONFLICT"


ROLES=("platform_operator", "tenant_admin", "business_user", "support_readonly")


class RegistryError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}"); self.code=code


class WelingIdentityProbe(Protocol):
    """Production adapters must challenge Weling without returning secrets."""
    def verify(self, weling: dict, validation_key: str) -> bool: ...


@dataclass(frozen=True)
class ValidationResult:
    validation_id: str; instance_id: str; endpoint: str; checks: dict[str, bool]
    @property
    def passed(self): return all(self.checks.values())


class InstanceRegistry:
    """Transactional registry, intentionally separate from every business DB."""
    def __init__(self, connect: Callable[[], sqlite3.Connection], *, allowed_root, identity_probe: WelingIdentityProbe|None=None):
        self.connect, self.allowed_root, self.identity_probe = connect, Path(allowed_root).resolve(), identity_probe
        with connect() as c: c.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS tenants(tenant_id TEXT PRIMARY KEY,display_name TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'active',created_at INTEGER NOT NULL DEFAULT(unixepoch()));
        CREATE TABLE IF NOT EXISTS scrm_instances(instance_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),base_dir TEXT NOT NULL UNIQUE,db_path TEXT NOT NULL UNIQUE,listen_host TEXT NOT NULL,listen_port INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'registered',created_at INTEGER NOT NULL DEFAULT(unixepoch()),UNIQUE(listen_host,listen_port));
        CREATE TABLE IF NOT EXISTS weling_instances(weling_id TEXT PRIMARY KEY,provider_subject TEXT NOT NULL UNIQUE,endpoint TEXT NOT NULL,credential_ref TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'registered',created_at INTEGER NOT NULL DEFAULT(unixepoch()));
        CREATE TABLE IF NOT EXISTS bindings(binding_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),instance_id TEXT NOT NULL UNIQUE REFERENCES scrm_instances(instance_id),weling_id TEXT NOT NULL REFERENCES weling_instances(weling_id),account_id TEXT NOT NULL,client_id TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL CHECK(state IN('pending_validation','active','paused','error','revoking')),validated_at INTEGER,created_at INTEGER NOT NULL DEFAULT(unixepoch()),updated_at INTEGER NOT NULL DEFAULT(unixepoch()),UNIQUE(weling_id,client_id));
        CREATE TABLE IF NOT EXISTS principals(principal_id TEXT PRIMARY KEY,tenant_id TEXT REFERENCES tenants(tenant_id),role TEXT NOT NULL CHECK(role IN('platform_operator','tenant_admin','business_user','support_readonly')),created_at INTEGER NOT NULL DEFAULT(unixepoch()));
        CREATE TABLE IF NOT EXISTS validations(validation_id TEXT PRIMARY KEY,instance_id TEXT NOT NULL REFERENCES scrm_instances(instance_id),weling_id TEXT NOT NULL REFERENCES weling_instances(weling_id),tenant_id TEXT NOT NULL,validation_key_hash TEXT NOT NULL UNIQUE,checks_json TEXT NOT NULL,passed INTEGER NOT NULL,consumed_at INTEGER,created_at INTEGER NOT NULL DEFAULT(unixepoch()));
        CREATE TABLE IF NOT EXISTS audit_events(event_id TEXT PRIMARY KEY,binding_id TEXT REFERENCES bindings(binding_id),actor_id TEXT,operation TEXT NOT NULL,result TEXT NOT NULL,reason TEXT NOT NULL,created_at INTEGER NOT NULL DEFAULT(unixepoch()));
        CREATE TABLE IF NOT EXISTS instance_tasks(task_id TEXT PRIMARY KEY,binding_id TEXT NOT NULL REFERENCES bindings(binding_id),kind TEXT NOT NULL,dedupe_key TEXT NOT NULL,state TEXT NOT NULL,created_at INTEGER NOT NULL DEFAULT(unixepoch()),UNIQUE(binding_id,dedupe_key));
        CREATE TABLE IF NOT EXISTS unrouted_callbacks(event_id TEXT PRIMARY KEY,weling_id TEXT,client_id TEXT,reason TEXT NOT NULL,payload_json TEXT NOT NULL,created_at INTEGER NOT NULL DEFAULT(unixepoch()));""")
        self._migrate_shared_weling_bindings()
        self._repair_task_payload_foreign_key()
        self._migrate_binding_identity()

    def _migrate_shared_weling_bindings(self):
        """Replace the legacy single-Weling binding constraint in-place.

        Older registries used ``UNIQUE(weling_id)``.  Rebuilding the three
        tables that reference bindings keeps existing rows while changing the
        contract to ``UNIQUE(weling_id, client_id)``.  This is intentionally
        local SQLite schema maintenance; no live/customer data is touched by
        this module itself.
        """
        with self.connect() as c:
            indexes = c.execute("PRAGMA index_list(bindings)").fetchall()
            legacy_weling_unique = False
            for row in indexes:
                # PRAGMA index_list columns: seq, name, unique, origin, partial
                if not row[2]:
                    continue
                columns = [item[2] for item in c.execute(f"PRAGMA index_info('{row[1]}')").fetchall()]
                if columns == ["weling_id"]:
                    legacy_weling_unique = True
                    break
            if not legacy_weling_unique:
                return

            c.execute("PRAGMA foreign_keys=OFF")
            try:
                c.execute("BEGIN")
                for table in ("audit_events", "instance_tasks", "bindings"):
                    c.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
                c.execute("""CREATE TABLE bindings(
                    binding_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
                    instance_id TEXT NOT NULL UNIQUE REFERENCES scrm_instances(instance_id),
                    weling_id TEXT NOT NULL REFERENCES weling_instances(weling_id),
                    account_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL CHECK(state IN('pending_validation','active','paused','error','revoking')),
                    validated_at INTEGER,
                    created_at INTEGER NOT NULL DEFAULT(unixepoch()),
                    updated_at INTEGER NOT NULL DEFAULT(unixepoch()),
                    UNIQUE(weling_id, client_id)
                )""")
                c.execute("""CREATE TABLE audit_events(
                    event_id TEXT PRIMARY KEY,
                    binding_id TEXT REFERENCES bindings(binding_id),
                    actor_id TEXT,
                    operation TEXT NOT NULL,
                    result TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT(unixepoch())
                )""")
                c.execute("""CREATE TABLE instance_tasks(
                    task_id TEXT PRIMARY KEY,
                    binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
                    kind TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT(unixepoch()),
                    UNIQUE(binding_id, dedupe_key)
                )""")
                c.execute(
                    "INSERT INTO bindings(binding_id,tenant_id,instance_id,weling_id,account_id,"
                    "client_id,version,state,validated_at,created_at,updated_at) "
                    "SELECT binding_id,tenant_id,instance_id,weling_id,account_id,client_id,"
                    "version,state,validated_at,created_at,updated_at FROM bindings_legacy"
                )
                c.execute("INSERT INTO audit_events SELECT * FROM audit_events_legacy")
                c.execute("INSERT INTO instance_tasks SELECT * FROM instance_tasks_legacy")
                for table in ("audit_events_legacy", "instance_tasks_legacy", "bindings_legacy"):
                    c.execute(f"DROP TABLE {table}")
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
            finally:
                c.execute("PRAGMA foreign_keys=ON")

    def _repair_task_payload_foreign_key(self):
        """Repair payload tables left pointing at a removed migration table.

        Some intermediate registry builds created ``binding_task_payloads``
        while ``instance_tasks`` was being rebuilt. SQLite then persisted its
        foreign key as ``instance_tasks_legacy``. The table remains readable,
        but any delete touching it fails once that legacy table is gone.
        Rebuild it against the live task table and retain only valid payloads.
        """
        with self.connect() as c:
            if not c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding_task_payloads'"
            ).fetchone():
                return
            foreign_keys = c.execute("PRAGMA foreign_key_list(binding_task_payloads)").fetchall()
            if not any(row[2] == "instance_tasks_legacy" for row in foreign_keys):
                return
            c.execute("PRAGMA foreign_keys=OFF")
            try:
                c.execute("BEGIN")
                c.execute("ALTER TABLE binding_task_payloads RENAME TO binding_task_payloads_legacy")
                c.execute(
                    "CREATE TABLE binding_task_payloads("
                    "task_id TEXT PRIMARY KEY REFERENCES instance_tasks(task_id),"
                    "payload_json TEXT NOT NULL)"
                )
                c.execute(
                    "INSERT INTO binding_task_payloads(task_id,payload_json) "
                    "SELECT p.task_id,p.payload_json FROM binding_task_payloads_legacy p "
                    "JOIN instance_tasks t ON t.task_id=p.task_id"
                )
                c.execute("DROP TABLE binding_task_payloads_legacy")
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
            finally:
                c.execute("PRAGMA foreign_keys=ON")

    def _migrate_binding_identity(self):
        """Add the stable 企微 identity column used to re-resolve Client IDs.

        ``client_id`` is a V0 runtime index and drifts on every re-login, so
        it cannot be the binding key.  ``weling_user_id`` holds the account's
        stable ``user_id``; it stays nullable so existing rows keep working
        until they are adopted by a directory sync.
        """
        with self.connect() as c:
            columns = [row[1] for row in c.execute("PRAGMA table_info(bindings)").fetchall()]
            if "weling_user_id" not in columns:
                c.execute("ALTER TABLE bindings ADD COLUMN weling_user_id TEXT")
            if "feishu_name" not in columns:
                c.execute("ALTER TABLE bindings ADD COLUMN feishu_name TEXT")
            if "feishu_open_id" not in columns:
                c.execute("ALTER TABLE bindings ADD COLUMN feishu_open_id TEXT")

    def set_feishu_identity(self, binding_id, *, feishu_name="", feishu_open_id="", actor_id=None):
        name = str(feishu_name or "").strip()
        open_id = str(feishu_open_id or "").strip()
        if open_id and not open_id.startswith("ou_"):
            raise RegistryError(ErrorCode.NOT_FOUND, "feishu_open_id must start with ou_")
        if not self.get_binding(binding_id):
            raise RegistryError(ErrorCode.NOT_FOUND, "binding not found")
        with self.connect() as c:
            c.execute(
                "UPDATE bindings SET feishu_name=?,feishu_open_id=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",
                (name or None, open_id or None, binding_id),
            )
            self._audit(c, binding_id, actor_id, "binding.feishu_identity", "success", "Feishu identity updated")
        return self.get_binding(binding_id)

    def set_binding_identity(self, binding_id, weling_user_id, *, username="", actor_id=None):
        """Attach the stable 企微 ``user_id`` that owns this binding."""
        weling_user_id = str(weling_user_id or "").strip()
        if not weling_user_id:
            raise RegistryError(ErrorCode.NOT_FOUND, "weling_user_id is required")
        binding = self.get_binding(binding_id)
        if not binding:
            raise RegistryError(ErrorCode.NOT_FOUND, "binding not found")
        with self.connect() as c:
            clash = c.execute(
                "SELECT binding_id FROM bindings WHERE weling_id=? AND weling_user_id=? AND binding_id<>?",
                (binding["weling_id"], weling_user_id, binding_id),
            ).fetchone()
            if clash:
                raise RegistryError(ErrorCode.BINDING_CONFLICT, "this 企微 account is already bound")
            c.execute(
                "UPDATE bindings SET weling_user_id=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",
                (weling_user_id, binding_id),
            )
            self._audit(c, binding_id, actor_id, "binding.identity", "success", f"identity set to {username or weling_user_id}")
        return self.get_binding(binding_id)

    def sync_client_ids(self, weling_id, directory, *, actor_id=None):
        """Re-point every binding of one V0 at its account's current Client ID.

        ``directory`` comes from a live V0 probe (``user_id -> client_id``).
        Two accounts can swap Client IDs between restarts, and
        ``UNIQUE(weling_id, client_id)`` would reject a direct update, so the
        affected rows are parked on a unique placeholder first and committed
        as one transaction.
        """
        current = {}
        client_owners = {}
        directory_conflicts = []
        for entry in directory or ():
            user_id = str(entry.get("user_id") or "").strip()
            client_id = str(entry.get("client_id") or "").strip()
            if not user_id or not client_id:
                continue
            if user_id in current and current[user_id] != client_id:
                directory_conflicts.append({
                    "reason": f"企微账号 {user_id} 同时出现在 Client {current[user_id]} 和 {client_id}",
                    "weling_user_id": user_id,
                })
            if client_id in client_owners and client_owners[client_id] != user_id:
                directory_conflicts.append({
                    "reason": f"Client {client_id} 同时对应多个企微账号",
                    "client_id": client_id,
                })
            current[user_id] = client_id
            client_owners[client_id] = user_id
        updated, unchanged, unmatched, adopted, conflicts = [], [], [], [], []
        with self.connect() as c:
            c.row_factory = sqlite3.Row
            rows = [dict(row) for row in c.execute(
                "SELECT binding_id,account_id,client_id,weling_user_id FROM bindings WHERE weling_id=?",
                (str(weling_id),),
            )]
            if directory_conflicts:
                return {
                    "updated": updated, "unchanged": unchanged,
                    "unmatched": unmatched, "adopted": adopted,
                    "conflicts": directory_conflicts,
                }

            # Registries created before stable user_id support only know their
            # last Client ID. Adopt that identity only when it is unambiguous
            # and is not already owned by another binding. This repairs the
            # common legacy case without guessing or stealing an account.
            identity_owner = {}
            for row in rows:
                identity = str(row.get("weling_user_id") or "").strip()
                if not identity:
                    continue
                previous = identity_owner.get(identity)
                if previous and previous["binding_id"] != row["binding_id"]:
                    conflicts.append({
                        "binding_id": row["binding_id"],
                        "account_id": row["account_id"],
                        "weling_user_id": identity,
                        "reason": f"企微账号 {identity} 已被多个本地账号绑定",
                    })
                else:
                    identity_owner[identity] = row

            effective_identity = {}
            for row in rows:
                identity = str(row.get("weling_user_id") or "").strip()
                if not identity:
                    candidate = client_owners.get(str(row["client_id"]))
                    if candidate and candidate not in identity_owner:
                        identity = candidate
                        identity_owner[candidate] = row
                        adopted.append({
                            "binding_id": row["binding_id"],
                            "account_id": row["account_id"],
                            "weling_user_id": candidate,
                            "client_id": str(row["client_id"]),
                        })
                effective_identity[row["binding_id"]] = identity

            changes = []
            offline = []
            for row in rows:
                identity = effective_identity[row["binding_id"]]
                target = current.get(identity) if identity else None
                if not identity or not target:
                    unmatched.append({
                        "binding_id": row["binding_id"], "account_id": row["account_id"],
                        "client_id": row["client_id"], "weling_user_id": identity,
                        "reason": "缺少 user_id 绑定" if not identity else "该企微账号当前未登录 V0",
                    })
                    # A verified different live identity has reused this index.
                    # Keep the offline account and its stable identity, releasing
                    # only the transient route so another account can claim it.
                    live_owner = client_owners.get(str(row["client_id"]))
                    if identity and live_owner and live_owner != identity:
                        target = "offline:" + row["binding_id"]
                        changes.append((row, target))
                        offline.append({"binding_id": row["binding_id"], "client_id": target,
                                        "weling_user_id": identity})
                elif target == str(row["client_id"]):
                    unchanged.append({"binding_id": row["binding_id"], "client_id": target})
                else:
                    changes.append((row, target))

            # A target may still be occupied by an unidentified legacy row.
            # Never park or overwrite that row: report the exact collision and
            # leave the whole registry untouched for manual identification.
            moving_ids = {row["binding_id"] for row, _target in changes}
            occupied = {str(row["client_id"]): row for row in rows}
            for row, target in changes:
                owner = occupied.get(target)
                if owner and owner["binding_id"] != row["binding_id"] and owner["binding_id"] not in moving_ids:
                    conflicts.append({
                        "binding_id": row["binding_id"],
                        "account_id": row["account_id"],
                        "client_id": target,
                        "occupied_by_binding_id": owner["binding_id"],
                        "occupied_by_account_id": owner["account_id"],
                        "reason": (
                            f"目标 Client {target} 仍被旧账号 {owner['account_id']} 占用；"
                            "请先在多账户管理器中确认该账号的企微 user_id"
                        ),
                    })
            if conflicts:
                # No UPDATE has happened yet, so returning here guarantees an
                # all-or-nothing sync and preserves production routing.
                return {
                    "updated": [], "unchanged": unchanged,
                    "unmatched": unmatched, "adopted": [],
                    "conflicts": conflicts,
                }

            for item in adopted:
                c.execute(
                    "UPDATE bindings SET weling_user_id=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",
                    (item["weling_user_id"], item["binding_id"]),
                )
                self._audit(
                    c, item["binding_id"], actor_id, "binding.identity_adopt", "success",
                    f"legacy identity adopted as {item['weling_user_id']}",
                )
            for row, _target in changes:
                c.execute(
                    "UPDATE bindings SET client_id=? WHERE binding_id=?",
                    (f"pending:{uuid.uuid4().hex}:{row['binding_id']}", row["binding_id"]),
                )
            for row, target in changes:
                c.execute(
                    "UPDATE bindings SET client_id=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",
                    (target, row["binding_id"]),
                )
                self._audit(
                    c, row["binding_id"], actor_id, "binding.client_sync", "success",
                    f"client_id {row['client_id']} -> {target}",
                )
                updated.append({
                    "binding_id": row["binding_id"], "account_id": row["account_id"],
                    "previous_client_id": str(row["client_id"]), "client_id": target,
                })
        return {
            "updated": updated, "unchanged": unchanged,
            "unmatched": unmatched, "adopted": adopted, "conflicts": conflicts,
            "offline": offline,
        }

    def binding_for_client(self, weling_id, client_id):
        with self.connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM bindings WHERE weling_id=? AND client_id=? AND state='active'",
                (str(weling_id), str(client_id)),
            ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def record_unrouted_callback(self, *, weling_id, client_id, reason, payload, keep=200):
        """Persist a callback that matched no binding instead of dropping it.

        A silently dropped callback is indistinguishable from "V0 never
        called", which is exactly what made the 18079 outage hard to read.
        """
        event_id = uuid.uuid4().hex
        body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.connect() as c:
            c.execute(
                "INSERT INTO unrouted_callbacks(event_id,weling_id,client_id,reason,payload_json) VALUES(?,?,?,?,?)",
                (event_id, str(weling_id or ""), str(client_id or ""), str(reason), body[:8192]),
            )
            c.execute(
                "DELETE FROM unrouted_callbacks WHERE event_id NOT IN "
                "(SELECT event_id FROM unrouted_callbacks ORDER BY created_at DESC,event_id DESC LIMIT ?)",
                (int(keep),),
            )
        return self._get("unrouted_callbacks", "event_id", event_id)

    def list_unrouted_callbacks(self, *, limit=20):
        with self.connect() as c:
            c.row_factory = sqlite3.Row
            return [dict(row) for row in c.execute(
                "SELECT * FROM unrouted_callbacks ORDER BY created_at DESC,event_id DESC LIMIT ?",
                (int(limit),),
            )]

    def _get(self, table, column, value):
        with self.connect() as c:
            c.row_factory=sqlite3.Row; row=c.execute(f"SELECT * FROM {table} WHERE {column}=?",(value,)).fetchone()
            return dict(row) if row else None
    def register_tenant(self, tenant_id, display_name):
        with self.connect() as c: c.execute("INSERT INTO tenants(tenant_id,display_name) VALUES(?,?)",(tenant_id,display_name))
        return self._get("tenants","tenant_id",tenant_id)
    def register_principal(self, tenant_id, role):
        if role not in ROLES: raise RegistryError(ErrorCode.FORBIDDEN,"unknown role")
        pid=uuid.uuid4().hex
        with self.connect() as c: c.execute("INSERT INTO principals VALUES(?,?,?,unixepoch())",(pid,tenant_id,role))
        return self._get("principals","principal_id",pid)
    def register_scrm(self, tenant_id, *, base_dir, db_path, listen_host="127.0.0.1", listen_port):
        base, db=Path(base_dir).resolve(),Path(db_path).resolve()
        if self.allowed_root not in base.parents and base!=self.allowed_root: raise RegistryError(ErrorCode.PATH_OUTSIDE_ALLOWED_ROOT,"base_dir must be under allowed root")
        if self.allowed_root not in db.parents and db!=self.allowed_root: raise RegistryError(ErrorCode.PATH_OUTSIDE_ALLOWED_ROOT,"db_path must be under allowed root")
        if base == self.allowed_root: raise RegistryError(ErrorCode.INSTANCE_CONFLICT,"base_dir must be instance-specific")
        if not 1<=listen_port<=65535: raise RegistryError(ErrorCode.INVALID_PORT,"listen_port must be 1..65535")
        if listen_host not in("localhost","127.0.0.1"):
            try: ipaddress.ip_address(listen_host)
            except ValueError as exc: raise RegistryError(ErrorCode.INVALID_HOST,"listen_host must be an IP address") from exc
        with self.connect() as c:
            rows=c.execute("SELECT base_dir FROM scrm_instances").fetchall()
        if any(base == Path(row[0]) or base in Path(row[0]).parents or Path(row[0]) in base.parents for row in rows):
            raise RegistryError(ErrorCode.INSTANCE_CONFLICT,"base_dir overlaps another instance")
        iid=uuid.uuid4().hex
        try:
            with self.connect() as c: c.execute("INSERT INTO scrm_instances(instance_id,tenant_id,base_dir,db_path,listen_host,listen_port) VALUES(?,?,?,?,?,?)",(iid,tenant_id,str(base),str(db),listen_host,listen_port))
        except sqlite3.IntegrityError as exc: raise RegistryError(ErrorCode.INSTANCE_CONFLICT,"base_dir, db_path, or port already registered") from exc
        return self.get_scrm(iid)
    def register_weling(self, provider_subject, *, endpoint, credential_ref):
        wid=uuid.uuid4().hex
        try:
            with self.connect() as c: c.execute("INSERT INTO weling_instances(weling_id,provider_subject,endpoint,credential_ref) VALUES(?,?,?,?)",(wid,provider_subject,endpoint,credential_ref))
        except sqlite3.IntegrityError as exc: raise RegistryError(ErrorCode.WELING_CONFLICT,"provider_subject already registered") from exc
        return self.get_weling(wid)
    def validate(self, *, instance_id, weling_id, tenant_id, validation_key):
        s,w=self.get_scrm(instance_id),self.get_weling(weling_id)
        if not validation_key: raise RegistryError(ErrorCode.VALIDATION_REQUIRED,"validation_key is required")
        if not s or not w or s["tenant_id"]!=tenant_id: raise RegistryError(ErrorCode.NOT_FOUND,"instance or tenant is not accessible")
        base,db=Path(s["base_dir"]),Path(s["db_path"])
        directory=not(base.exists() and any(base.iterdir()))
        database=not(db.exists() and db.stat().st_size) and db.parent.exists() and os.access(db.parent,os.W_OK)
        if database and db.exists():
            try: sqlite3.connect(f"file:{db.as_posix()}?mode=rw",uri=True).close()
            except sqlite3.Error: database=False
        try:
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as probe:
                probe.bind((s["listen_host"],s["listen_port"]))
            port=True
        except OSError: port=False
        checks={"directory_isolated":directory,"db_isolated":database,"port_available":port,"identity":bool(self.identity_probe and self.identity_probe.verify(w,validation_key)),"credential_ref":bool(w["credential_ref"])}
        result=ValidationResult(uuid.uuid4().hex,instance_id,w["endpoint"],checks)
        try:
            with self.connect() as c: c.execute("INSERT INTO validations(validation_id,instance_id,weling_id,tenant_id,validation_key_hash,checks_json,passed) VALUES(?,?,?,?,?,?,?)",(result.validation_id,instance_id,weling_id,tenant_id,hashlib.sha256(validation_key.encode()).hexdigest(),json.dumps(checks,sort_keys=True),int(result.passed)))
        except sqlite3.IntegrityError as exc: raise RegistryError(ErrorCode.VALIDATION_REQUIRED,"validation_key has already been used") from exc
        return result
    def bind(self, *, tenant_id, instance_id, weling_id, account_id, client_id, validation, actor_id=None, weling_user_id="", feishu_name="", feishu_open_id=""):
        saved=self._get("validations","validation_id",validation.validation_id); s=self.get_scrm(instance_id)
        if not s or s["tenant_id"]!=tenant_id or not saved or saved["instance_id"]!=instance_id or saved["weling_id"]!=weling_id or not saved["passed"] or saved["consumed_at"]: raise RegistryError(ErrorCode.VALIDATION_REQUIRED,"binding requires an unused passed validation")
        bid=uuid.uuid4().hex
        try:
            with self.connect() as c:
                c.execute("INSERT INTO bindings(binding_id,tenant_id,instance_id,weling_id,account_id,client_id,weling_user_id,feishu_name,feishu_open_id,state,validated_at) VALUES(?,?,?,?,?,?,?,?,?,?,unixepoch())",(bid,tenant_id,instance_id,weling_id,account_id,client_id,str(weling_user_id or "").strip() or None,str(feishu_name or "").strip() or None,str(feishu_open_id or "").strip() or None,"active")); c.execute("UPDATE validations SET consumed_at=unixepoch() WHERE validation_id=?",(validation.validation_id,)); self._audit(c,bid,actor_id,"binding.create","success","validated binding created")
        except sqlite3.IntegrityError as exc: raise RegistryError(ErrorCode.BINDING_CONFLICT,"instance or Weling/Client ID combination already has a binding") from exc
        return self.get_binding(bid)
    def _transition(self,bid,actor,states,target,operation,reason="state changed"):
        binding=self.get_binding(bid); principal=self._get("principals","principal_id",actor)
        if not binding or not principal or principal["role"] not in("platform_operator","tenant_admin") or (principal["role"]!="platform_operator" and principal["tenant_id"]!=binding["tenant_id"]): raise RegistryError(ErrorCode.FORBIDDEN,"principal cannot access this binding")
        if binding["state"] not in states: raise RegistryError(ErrorCode.INVALID_STATE,f"cannot transition to {target}")
        with self.connect() as c: c.execute("UPDATE bindings SET state=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",(target,bid)); self._audit(c,bid,actor,operation,"success",reason)
        return self.get_binding(bid)
    def pause(self,binding_id,actor_id): return self._transition(binding_id,actor_id,("active",),"paused","binding.pause")
    def resume(self,binding_id,actor_id): return self._transition(binding_id,actor_id,("paused",),"active","binding.resume")
    def mark_error(self,binding_id,actor_id,reason): return self._transition(binding_id,actor_id,("pending_validation","active","paused"),"error","binding.error",reason)
    def delete_binding(self, binding_id, actor_id, *, purge_resources=False):
        """Delete one binding and its binding-scoped records transactionally.

        ``purge_resources`` is intentionally opt-in.  When enabled, the
        binding's SCRM instance, tenant/principals, validations, and Weling
        row are removed only when they are no longer referenced by another
        binding.  The caller remains responsible for stopping processes and
        deleting the instance directory/database on disk.
        """
        binding = self.get_binding(binding_id)
        principal = self._get("principals", "principal_id", actor_id)
        if not binding or not principal or (
            principal["role"] != "platform_operator"
            and principal["tenant_id"] != binding["tenant_id"]
        ):
            raise RegistryError(ErrorCode.FORBIDDEN, "principal cannot delete this binding")
        with self.connect() as c:
            c.row_factory = sqlite3.Row
            current = c.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
            if not current:
                raise RegistryError(ErrorCode.NOT_FOUND, "binding not found")
            current = dict(current)
            instance_id, weling_id, tenant_id = current["instance_id"], current["weling_id"], current["tenant_id"]
            if c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding_task_payloads'"
            ).fetchone():
                c.execute(
                    "DELETE FROM binding_task_payloads WHERE task_id IN (SELECT task_id FROM instance_tasks WHERE binding_id=?)",
                    (binding_id,),
                )
            c.execute("DELETE FROM instance_tasks WHERE binding_id=?", (binding_id,))
            c.execute("DELETE FROM audit_events WHERE binding_id=?", (binding_id,))
            c.execute("DELETE FROM bindings WHERE binding_id=?", (binding_id,))
            purged = {"instance_id": None, "weling_id": None, "tenant_id": None}
            if purge_resources:
                # Validations reference instances/Welings but are not binding
                # scoped, so remove only rows that can no longer be used.
                if not c.execute("SELECT 1 FROM bindings WHERE instance_id=?", (instance_id,)).fetchone():
                    c.execute("DELETE FROM validations WHERE instance_id=?", (instance_id,))
                    c.execute("DELETE FROM scrm_instances WHERE instance_id=?", (instance_id,))
                    purged["instance_id"] = instance_id
                if not c.execute("SELECT 1 FROM bindings WHERE weling_id=?", (weling_id,)).fetchone():
                    c.execute("DELETE FROM validations WHERE weling_id=?", (weling_id,))
                    c.execute("DELETE FROM weling_instances WHERE weling_id=?", (weling_id,))
                    purged["weling_id"] = weling_id
                if not c.execute("SELECT 1 FROM bindings WHERE tenant_id=?", (tenant_id,)).fetchone():
                    c.execute("DELETE FROM principals WHERE tenant_id=?", (tenant_id,))
                    c.execute("DELETE FROM tenants WHERE tenant_id=?", (tenant_id,))
                    purged["tenant_id"] = tenant_id
            return {"binding": current, "purged": purged}
    def get_binding_for_principal(self,binding_id,actor_id):
        binding=self.get_binding(binding_id); p=self._get("principals","principal_id",actor_id)
        if not binding or not p or (p["role"]!="platform_operator" and p["tenant_id"]!=binding["tenant_id"]): raise RegistryError(ErrorCode.FORBIDDEN,"principal cannot access this binding")
        return binding
    def list_audit(self,binding_id,actor_id):
        self.get_binding_for_principal(binding_id,actor_id)
        with self.connect() as c: c.row_factory=sqlite3.Row; return [dict(x) for x in c.execute("SELECT * FROM audit_events WHERE binding_id=? ORDER BY created_at,event_id",(binding_id,))]
    def enqueue_task(self,binding_id,kind,dedupe_key):
        # Tasks/callbacks are recorded with binding-scoped dedupe keys here;
        # execution, retries and claim isolation are deferred to Slice C.
        tid=uuid.uuid4().hex
        with self.connect() as c: c.execute("INSERT INTO instance_tasks(task_id,binding_id,kind,dedupe_key,state) VALUES(?,?,?,?,?)",(tid,binding_id,kind,dedupe_key,"pending"))
        return self._get("instance_tasks","task_id",tid)
    def get_scrm(self,i): return self._get("scrm_instances","instance_id",i)
    def get_weling(self,i): return self._get("weling_instances","weling_id",i)
    def get_binding(self,i): return self._get("bindings","binding_id",i)
    @staticmethod
    def _audit(c,bid,actor,op,result,reason):
        for term in ("credential","secret","token"): reason=reason.replace(term,"[redacted]")
        c.execute("INSERT INTO audit_events(event_id,binding_id,actor_id,operation,result,reason) VALUES(?,?,?,?,?,?)",(uuid.uuid4().hex,bid,actor,op,result,reason))
