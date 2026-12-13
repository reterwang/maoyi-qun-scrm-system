import base64
import json
import os
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import BackgroundTasks, Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

try:
    from scrm_admin.badcases import BadcaseScheduler, BadcaseService, OpenAICompatibleBadcaseJudge, register_badcase_routes
    from scrm_admin.handoff_cards import register_handoff_card_routes
except ModuleNotFoundError:  # Docker bundle loads app.py as a top-level module.
    from badcases import BadcaseScheduler, BadcaseService, OpenAICompatibleBadcaseJudge, register_badcase_routes
    from handoff_cards import register_handoff_card_routes


BASE_DIR = Path(__file__).resolve().parent


def _badcase_public_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail="案例不存在")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=503, detail=str(exc))

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "database_path": str(BASE_DIR / "data" / "scrm_admin.db"),
    "signing_key_path": str(BASE_DIR / "data" / "lease-signing-key.pem"),
    "bootstrap_file_path": str(BASE_DIR / "data" / "bootstrap-admin.txt"),
    "bootstrap_admin_username": "admin",
    "lease_hours": 72,
    "renew_after_hours": 24,
    "min_password_length": 8,
    "feishu_app_id": "",
    "feishu_app_secret": "",
    "feishu_verification_token": "",
    "badcase_schedule_enabled": False,
    "badcase_scope_rules_json": "{}",
    "badcase_feishu_base_token": "",
    "badcase_feishu_table_id": "",
    "badcase_model_endpoint": "",
    "badcase_model_name": "",
    "badcase_model_api_key": "",
    "badcase_model_timeout": 20.0,
}
# ========================================================================

APP_VERSION = "0.3.0"
PASSWORD_HASHER = PasswordHasher()

SYNC_TABLES = frozenset(
    {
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
    }
)


@dataclass(frozen=True)
class Settings:
    database_path: Path
    signing_key_path: Path
    bootstrap_file_path: Path
    bootstrap_admin_username: str
    bootstrap_admin_password: str
    lease_seconds: int
    renew_after_seconds: int
    min_password_length: int
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_verification_token: str = ""
    badcase_schedule_enabled: bool = False
    badcase_scope_rules_json: str = "{}"
    badcase_feishu_base_token: str = ""
    badcase_feishu_table_id: str = ""
    badcase_model_endpoint: str = ""
    badcase_model_name: str = ""
    badcase_model_api_key: str = ""
    badcase_model_timeout: float = 20.0


def load_settings() -> Settings:
    return Settings(
        database_path=Path(os.environ.get("SCRM_ADMIN_DATABASE_PATH", USER_CONFIG["database_path"])),
        signing_key_path=Path(os.environ.get("SCRM_ADMIN_SIGNING_KEY_PATH", USER_CONFIG["signing_key_path"])),
        bootstrap_file_path=Path(
            os.environ.get("SCRM_ADMIN_BOOTSTRAP_FILE_PATH", USER_CONFIG["bootstrap_file_path"])
        ),
        bootstrap_admin_username=os.environ.get(
            "SCRM_ADMIN_BOOTSTRAP_USERNAME", USER_CONFIG["bootstrap_admin_username"]
        ).strip(),
        bootstrap_admin_password=os.environ.get("SCRM_ADMIN_BOOTSTRAP_PASSWORD", ""),
        lease_seconds=max(
            3600,
            int(os.environ.get("SCRM_ADMIN_LEASE_HOURS", USER_CONFIG["lease_hours"])) * 3600,
        ),
        renew_after_seconds=max(
            3600,
            int(os.environ.get("SCRM_ADMIN_RENEW_AFTER_HOURS", USER_CONFIG["renew_after_hours"])) * 3600,
        ),
        min_password_length=max(
            8,
            int(os.environ.get("SCRM_ADMIN_MIN_PASSWORD_LENGTH", USER_CONFIG["min_password_length"])),
        ),
        feishu_app_id=os.environ.get("SCRM_FEISHU_APP_ID", USER_CONFIG["feishu_app_id"]).strip(),
        feishu_app_secret=os.environ.get("SCRM_FEISHU_APP_SECRET", USER_CONFIG["feishu_app_secret"]).strip(),
        feishu_verification_token=os.environ.get(
            "SCRM_FEISHU_VERIFICATION_TOKEN", USER_CONFIG["feishu_verification_token"]
        ).strip(),
        badcase_schedule_enabled=os.environ.get(
            "SCRM_BADCASE_SCHEDULE_ENABLED", str(USER_CONFIG["badcase_schedule_enabled"])
        ).strip().lower() in {"1", "true", "yes", "on"},
        badcase_scope_rules_json=os.environ.get(
            "SCRM_BADCASE_SCOPE_RULES_JSON", USER_CONFIG["badcase_scope_rules_json"]
        ).strip() or "{}",
        badcase_feishu_base_token=os.environ.get(
            "SCRM_BADCASE_FEISHU_BASE_TOKEN", USER_CONFIG["badcase_feishu_base_token"]
        ).strip(),
        badcase_feishu_table_id=os.environ.get(
            "SCRM_BADCASE_FEISHU_TABLE_ID", USER_CONFIG["badcase_feishu_table_id"]
        ).strip(),
        badcase_model_endpoint=os.environ.get("SCRM_BADCASE_MODEL_ENDPOINT", USER_CONFIG["badcase_model_endpoint"]).strip(),
        badcase_model_name=os.environ.get("SCRM_BADCASE_MODEL_NAME", USER_CONFIG["badcase_model_name"]).strip(),
        badcase_model_api_key=os.environ.get("SCRM_BADCASE_MODEL_API_KEY", USER_CONFIG["badcase_model_api_key"]).strip(),
        badcase_model_timeout=float(os.environ.get("SCRM_BADCASE_MODEL_TIMEOUT", USER_CONFIG["badcase_model_timeout"])),
    )


def now_ts() -> int:
    return int(time.time())


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def validate_username(value: str) -> str:
    username = str(value or "").strip()
    if len(username) < 2 or len(username) > 64:
        raise HTTPException(status_code=400, detail={"code": "invalid_username", "message": "用户名长度需要为 2-64 个字符"})
    if any(ord(char) < 32 for char in username) or "/" in username or "\\" in username:
        raise HTTPException(status_code=400, detail={"code": "invalid_username", "message": "用户名包含不支持的字符"})
    return username


def validate_password(value: str, settings: Settings) -> str:
    password = str(value or "")
    if len(password) < settings.min_password_length or len(password) > 256:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_password",
                "message": f"密码长度需要为 {settings.min_password_length}-256 个字符",
            },
        )
    return password


class ApplyRequest(BaseModel):
    username: str
    password: str
    device_id: str
    device_name: str = ""
    binding_id: str = Field(min_length=1, max_length=128)
    feishu_name: str = Field(default="", max_length=128)


class LoginRequest(BaseModel):
    username: str
    password: str
    device_id: str
    device_name: str = ""
    binding_id: str = Field(min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class RejectRequest(BaseModel):
    reason: str = ""


class ResetPasswordRequest(BaseModel):
    new_password: str


class FeishuOpenIdRequest(BaseModel):
    feishu_open_id: str = Field(default="", max_length=128)


class ReleaseRequest(BaseModel):
    version: str
    channel: str = "stable"
    download_url: str
    sha256: str
    release_notes: str = ""
    required: bool = False


class SyncRowRequest(BaseModel):
    table_name: str = Field(min_length=1, max_length=64)
    row_key: str = Field(min_length=1, max_length=512)
    row_hash: str = Field(min_length=64, max_length=64)
    source_updated_at: int | None = None
    deleted: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)


class SyncBatchRequest(BaseModel):
    batch_id: str = Field(min_length=8, max_length=128)
    client_version: str = Field(default="", max_length=64)
    rows: list[SyncRowRequest] = Field(min_length=1, max_length=200)
    binding_id: str = Field(default="", min_length=1, max_length=128)


class SyncSourceRequest(BaseModel):
    binding_id: str = Field(min_length=1, max_length=128)
    account_id: str = Field(min_length=1, max_length=128)
    account_name: str = Field(default="", max_length=128)
    tenant_id: str = Field(default="", max_length=128)
    client_id: str = Field(default="", max_length=128)


class SyncSourcesReconcileRequest(BaseModel):
    binding_ids: list[str] = Field(default_factory=list, max_length=500)


class AdminStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.private_key = self._load_or_create_signing_key()
        self.public_key = self.private_key.public_key()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.settings.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @contextmanager
    def connection(self):
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode = WAL;

                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    status TEXT NOT NULL DEFAULT 'pending',
                    device_id TEXT,
                    device_name TEXT,
                    binding_id TEXT,
                    feishu_name TEXT,
                    feishu_open_id TEXT,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    rejection_reason TEXT,
                    created_at INTEGER NOT NULL,
                    approved_at INTEGER,
                    last_login_at INTEGER,
                    lease_renewed_at INTEGER,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    jti TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    binding_id TEXT NOT NULL,
                    issued_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked_at INTEGER,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );

                CREATE TABLE IF NOT EXISTS releases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'stable',
                    download_url TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    release_notes TEXT,
                    required INTEGER NOT NULL DEFAULT 0,
                    published_by INTEGER NOT NULL,
                    published_at INTEGER NOT NULL,
                    UNIQUE(version, channel),
                    FOREIGN KEY (published_by) REFERENCES users(id)
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_user_id INTEGER,
                    action TEXT NOT NULL,
                    target_type TEXT,
                    target_id TEXT,
                    details_json TEXT,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY (actor_user_id) REFERENCES users(id)
                );

                CREATE TABLE IF NOT EXISTS scrm_sync_rows (
                    user_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    binding_id TEXT NOT NULL,
                    table_name TEXT NOT NULL,
                    row_key TEXT NOT NULL,
                    row_hash TEXT NOT NULL,
                    source_updated_at INTEGER,
                    payload_json TEXT NOT NULL,
                    deleted_at INTEGER,
                    first_received_at INTEGER NOT NULL,
                    last_received_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, device_id, binding_id, table_name, row_key),
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );

                CREATE TABLE IF NOT EXISTS scrm_sync_batches (
                    batch_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    binding_id TEXT NOT NULL,
                    client_version TEXT,
                    rows_received INTEGER NOT NULL,
                    rows_changed INTEGER NOT NULL,
                    received_at INTEGER NOT NULL,
                    PRIMARY KEY (binding_id, batch_id),
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );

                CREATE TABLE IF NOT EXISTS scrm_sync_sources (
                    user_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    binding_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT NOT NULL DEFAULT '',
                    tenant_id TEXT NOT NULL DEFAULT '',
                    client_id TEXT NOT NULL DEFAULT '',
                    last_seen_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, device_id, binding_id),
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );

                CREATE INDEX IF NOT EXISTS idx_users_status ON users(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, expires_at);
                CREATE INDEX IF NOT EXISTS idx_releases_channel ON releases(channel, published_at);
                CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);
                CREATE INDEX IF NOT EXISTS idx_scrm_sync_rows_table
                    ON scrm_sync_rows(table_name, last_received_at);
                CREATE INDEX IF NOT EXISTS idx_scrm_sync_rows_user
                    ON scrm_sync_rows(user_id, device_id, last_received_at);
                CREATE INDEX IF NOT EXISTS idx_scrm_sync_batches_user
                    ON scrm_sync_batches(user_id, device_id, received_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_scrm_sync_sources_account
                    ON scrm_sync_sources(user_id, device_id, account_id);
                """
            )
            self._ensure_binding_scoped_schema(connection)
        self._bootstrap_admin()

    @staticmethod
    def _column_names(connection: sqlite3.Connection, table_name: str) -> set[str]:
        return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table_name})")}

    def _ensure_binding_scoped_schema(self, connection: sqlite3.Connection) -> None:
        """Upgrade pre-1.0.53 admin databases without mixing legacy tenant data."""
        if "binding_id" not in self._column_names(connection, "users"):
            connection.execute("ALTER TABLE users ADD COLUMN binding_id TEXT")
        if "feishu_open_id" not in self._column_names(connection, "users"):
            connection.execute("ALTER TABLE users ADD COLUMN feishu_open_id TEXT")
        if "feishu_name" not in self._column_names(connection, "users"):
            connection.execute("ALTER TABLE users ADD COLUMN feishu_name TEXT")
        if "binding_id" not in self._column_names(connection, "sessions"):
            connection.execute("ALTER TABLE sessions ADD COLUMN binding_id TEXT NOT NULL DEFAULT ''")

        if "binding_id" not in self._column_names(connection, "scrm_sync_rows"):
            connection.executescript(
                """
                ALTER TABLE scrm_sync_rows RENAME TO scrm_sync_rows_legacy;
                CREATE TABLE scrm_sync_rows (
                    user_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    binding_id TEXT NOT NULL,
                    table_name TEXT NOT NULL,
                    row_key TEXT NOT NULL,
                    row_hash TEXT NOT NULL,
                    source_updated_at INTEGER,
                    payload_json TEXT NOT NULL,
                    deleted_at INTEGER,
                    first_received_at INTEGER NOT NULL,
                    last_received_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, device_id, binding_id, table_name, row_key),
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );
                INSERT INTO scrm_sync_rows (
                    user_id, device_id, binding_id, table_name, row_key, row_hash,
                    source_updated_at, payload_json, deleted_at, first_received_at, last_received_at
                )
                SELECT user_id, device_id, '__legacy_unscoped__', table_name, row_key, row_hash,
                       source_updated_at, payload_json, deleted_at, first_received_at, last_received_at
                FROM scrm_sync_rows_legacy;
                DROP TABLE scrm_sync_rows_legacy;
                """
            )

        if "binding_id" not in self._column_names(connection, "scrm_sync_batches"):
            connection.executescript(
                """
                ALTER TABLE scrm_sync_batches RENAME TO scrm_sync_batches_legacy;
                CREATE TABLE scrm_sync_batches (
                    batch_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    binding_id TEXT NOT NULL,
                    client_version TEXT,
                    rows_received INTEGER NOT NULL,
                    rows_changed INTEGER NOT NULL,
                    received_at INTEGER NOT NULL,
                    PRIMARY KEY (binding_id, batch_id),
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );
                INSERT INTO scrm_sync_batches (
                    batch_id, user_id, device_id, binding_id, client_version,
                    rows_received, rows_changed, received_at
                )
                SELECT batch_id, user_id, device_id, '__legacy_unscoped__', client_version,
                       rows_received, rows_changed, received_at
                FROM scrm_sync_batches_legacy;
                DROP TABLE scrm_sync_batches_legacy;
                """
            )

        connection.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_scrm_sync_rows_binding
                ON scrm_sync_rows(binding_id, user_id, device_id, last_received_at);
            CREATE INDEX IF NOT EXISTS idx_scrm_sync_batches_binding
                ON scrm_sync_batches(binding_id, user_id, device_id, received_at);
            """
        )

    def sync_batch(self, user: sqlite3.Row, binding_id: str, body: SyncBatchRequest) -> dict[str, Any]:
        device_id = str(user["device_id"] or "").strip()
        if not device_id:
            raise auth_error("device_not_bound", "账号尚未绑定设备", 409)
        if not binding_id or body.binding_id != binding_id:
            raise auth_error("binding_mismatch", "同步绑定空间无效", 403)
        for row in body.rows:
            if row.table_name not in SYNC_TABLES:
                raise auth_error("invalid_sync_table", f"不允许同步数据表：{row.table_name}", 400)
            if any(char not in "0123456789abcdefABCDEF" for char in row.row_hash):
                raise auth_error("invalid_row_hash", "同步数据哈希格式无效", 400)
            encoded = json.dumps(row.payload, ensure_ascii=False, separators=(",", ":"), default=str)
            if len(encoded.encode("utf-8")) > 1024 * 1024:
                raise auth_error("sync_row_too_large", "单条同步数据不能超过 1 MiB", 413)

        current = now_ts()
        changed = 0
        with self.connection() as connection:
            existing_batch = connection.execute(
                "SELECT * FROM scrm_sync_batches WHERE binding_id=? AND batch_id=?",
                (binding_id, body.batch_id),
            ).fetchone()
            if existing_batch:
                if int(existing_batch["user_id"]) != int(user["id"]) or existing_batch["device_id"] != device_id:
                    raise auth_error("batch_id_conflict", "同步批次标识冲突", 409)
                return {
                    "ok": True,
                    "duplicate": True,
                    "batch_id": body.batch_id,
                    "received": int(existing_batch["rows_received"]),
                    "changed": int(existing_batch["rows_changed"]),
                }

            for row in body.rows:
                previous = connection.execute(
                    """
                    SELECT row_hash, deleted_at
                    FROM scrm_sync_rows
                    WHERE user_id=? AND device_id=? AND binding_id=? AND table_name=? AND row_key=?
                    """,
                    (user["id"], device_id, binding_id, row.table_name, row.row_key),
                ).fetchone()
                deleted_at = current if row.deleted else None
                if not previous or previous["row_hash"] != row.row_hash or bool(previous["deleted_at"]) != row.deleted:
                    changed += 1
                payload_json = json.dumps(
                    {} if row.deleted else row.payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                )
                connection.execute(
                    """
                    INSERT INTO scrm_sync_rows (
                        user_id, device_id, binding_id, table_name, row_key, row_hash,
                        source_updated_at, payload_json, deleted_at,
                        first_received_at, last_received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, device_id, binding_id, table_name, row_key) DO UPDATE SET
                        row_hash=excluded.row_hash,
                        source_updated_at=excluded.source_updated_at,
                        payload_json=excluded.payload_json,
                        deleted_at=excluded.deleted_at,
                        last_received_at=excluded.last_received_at
                    """,
                    (
                        user["id"],
                        device_id,
                        binding_id,
                        row.table_name,
                        row.row_key,
                        row.row_hash.lower(),
                        row.source_updated_at,
                        payload_json,
                        deleted_at,
                        current,
                        current,
                    ),
                )
            connection.execute(
                """
                INSERT INTO scrm_sync_batches (
                    batch_id, user_id, device_id, binding_id, client_version,
                    rows_received, rows_changed, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    body.batch_id,
                    user["id"],
                    device_id,
                    binding_id,
                    str(body.client_version or "")[:64],
                    len(body.rows),
                    changed,
                    current,
                ),
            )
            connection.commit()
        return {
            "ok": True,
            "duplicate": False,
            "batch_id": body.batch_id,
            "received": len(body.rows),
            "changed": changed,
        }

    def register_sync_source(
        self,
        user: sqlite3.Row,
        binding_id: str,
        body: SyncSourceRequest,
    ) -> dict[str, Any]:
        device_id = str(user["device_id"] or "").strip()
        if not device_id:
            raise auth_error("device_not_bound", "账号尚未绑定设备", 409)
        if not binding_id or body.binding_id != binding_id:
            raise auth_error("binding_mismatch", "同步绑定空间无效", 403)
        current = now_ts()
        with self.connection() as connection:
            connection.execute(
                """
                INSERT INTO scrm_sync_sources (
                    user_id, device_id, binding_id, account_id, account_name,
                    tenant_id, client_id, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, device_id, binding_id) DO UPDATE SET
                    account_id=excluded.account_id,
                    account_name=excluded.account_name,
                    tenant_id=excluded.tenant_id,
                    client_id=excluded.client_id,
                    last_seen_at=excluded.last_seen_at
                """,
                (
                    int(user["id"]),
                    device_id,
                    binding_id,
                    body.account_id.strip(),
                    body.account_name.strip(),
                    body.tenant_id.strip(),
                    body.client_id.strip(),
                    current,
                ),
            )
            connection.commit()
        return {
            "ok": True,
            "account_id": body.account_id.strip(),
            "account_name": body.account_name.strip(),
            "last_seen_at": current,
        }

    def reconcile_sync_sources(
        self,
        user: sqlite3.Row,
        binding_ids: list[str],
    ) -> dict[str, Any]:
        device_id = str(user["device_id"] or "").strip()
        normalized = sorted(
            {
                str(value or "").strip()
                for value in binding_ids
                if str(value or "").strip()
            }
        )
        if any(len(value) > 128 for value in normalized):
            raise auth_error("invalid_binding", "同步绑定空间无效", 400)
        with self.connection() as connection:
            if normalized:
                placeholders = ",".join("?" for _ in normalized)
                cursor = connection.execute(
                    f"""
                    DELETE FROM scrm_sync_sources
                    WHERE user_id=? AND device_id=?
                      AND binding_id NOT IN ({placeholders})
                    """,
                    (int(user["id"]), device_id, *normalized),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM scrm_sync_sources WHERE user_id=? AND device_id=?",
                    (int(user["id"]), device_id),
                )
            connection.commit()
        return {"ok": True, "removed": int(cursor.rowcount), "active": len(normalized)}

    def _load_or_create_signing_key(self) -> Ed25519PrivateKey:
        path = self.settings.signing_key_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            return serialization.load_pem_private_key(path.read_bytes(), password=None)
        private_key = Ed25519PrivateKey.generate()
        pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        path.write_bytes(pem)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return private_key

    def public_key_b64(self) -> str:
        raw = self.public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return b64url_encode(raw)

    def _bootstrap_admin(self) -> None:
        username = validate_username(self.settings.bootstrap_admin_username)
        with self.connection() as connection:
            existing = connection.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
            if existing:
                return
            password = self.settings.bootstrap_admin_password or secrets.token_urlsafe(18)
            current = now_ts()
            connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, status, must_change_password,
                    created_at, approved_at, updated_at
                ) VALUES (?, ?, 'admin', 'active', 1, ?, ?, ?)
                """,
                (username, PASSWORD_HASHER.hash(password), current, current, current),
            )
            connection.commit()
        if not self.settings.bootstrap_admin_password:
            self.settings.bootstrap_file_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings.bootstrap_file_path.write_text(
                f"username={username}\npassword={password}\n",
                encoding="utf-8",
            )
            try:
                os.chmod(self.settings.bootstrap_file_path, 0o600)
            except OSError:
                pass

    def audit(
        self,
        actor_user_id: int | None,
        action: str,
        target_type: str = "",
        target_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                """
                INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    actor_user_id,
                    action,
                    target_type,
                    target_id,
                    json.dumps(details or {}, ensure_ascii=False, separators=(",", ":")),
                    now_ts(),
                ),
            )
            connection.commit()

    def issue_token(self, user: sqlite3.Row, device_id: str, binding_id: str) -> dict[str, Any]:
        if not binding_id:
            raise auth_error("binding_required", "实例绑定空间不能为空", 400)
        current = now_ts()
        expires_at = current + self.settings.lease_seconds
        jti = secrets.token_urlsafe(24)
        payload = {
            "iss": "scrm-admin",
            "sub": int(user["id"]),
            "username": user["username"],
            "role": user["role"],
            "device_id": device_id,
            "binding_id": binding_id,
            "jti": jti,
            "iat": current,
            "refresh_after": current + self.settings.renew_after_seconds,
            "exp": expires_at,
        }
        payload_encoded = b64url_encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        signed = f"v1.{payload_encoded}".encode("ascii")
        token = f"v1.{payload_encoded}.{b64url_encode(self.private_key.sign(signed))}"
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO sessions (jti, user_id, device_id, binding_id, issued_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (jti, user["id"], device_id, binding_id, current, expires_at),
            )
            connection.execute(
                "UPDATE users SET last_login_at=?, lease_renewed_at=?, updated_at=? WHERE id=?",
                (current, current, current, user["id"]),
            )
            connection.commit()
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_at": expires_at,
            "refresh_after": payload["refresh_after"],
            "renew_after_seconds": self.settings.renew_after_seconds,
            "lease_seconds": self.settings.lease_seconds,
        }

    def decode_token(self, token: str, require_session: bool = True) -> tuple[dict[str, Any], sqlite3.Row]:
        try:
            version, payload_encoded, signature_encoded = token.split(".", 2)
            if version != "v1":
                raise ValueError("unsupported token version")
            self.public_key.verify(b64url_decode(signature_encoded), f"v1.{payload_encoded}".encode("ascii"))
            payload = json.loads(b64url_decode(payload_encoded).decode("utf-8"))
            if int(payload.get("exp") or 0) <= now_ts():
                raise ValueError("token expired")
        except Exception as exc:
            raise HTTPException(
                status_code=401,
                detail={"code": "invalid_token", "message": "登录凭证无效或已过期"},
            ) from exc
        with self.connection() as connection:
            user = connection.execute("SELECT * FROM users WHERE id=?", (payload.get("sub"),)).fetchone()
            session = connection.execute("SELECT * FROM sessions WHERE jti=?", (payload.get("jti"),)).fetchone()
        if not user or user["status"] != "active":
            raise HTTPException(status_code=403, detail={"code": "account_disabled", "message": "账号不可用"})
        if user["device_id"] and user["device_id"] != payload.get("device_id"):
            raise HTTPException(status_code=403, detail={"code": "device_mismatch", "message": "账号已绑定其他电脑"})
        if not str(payload.get("binding_id") or "").strip():
            raise HTTPException(status_code=403, detail={"code": "binding_mismatch", "message": "实例绑定空间无效"})
        if session and session["binding_id"] != payload.get("binding_id"):
            raise HTTPException(status_code=403, detail={"code": "binding_mismatch", "message": "实例绑定空间无效"})
        if require_session and (
            not session or session["revoked_at"] is not None or int(session["expires_at"]) <= now_ts()
        ):
            raise HTTPException(status_code=401, detail={"code": "session_revoked", "message": "登录已失效"})
        return payload, user

    def revoke_user_sessions(self, user_id: int) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                (now_ts(), user_id),
            )
            connection.commit()


def auth_error(code: str, message: str, status: int = 403) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def bearer_token(authorization: str | None) -> str:
    value = str(authorization or "").strip()
    if not value.lower().startswith("bearer "):
        raise auth_error("missing_token", "请先登录", 401)
    return value[7:].strip()


def public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "status": row["status"],
        "device_id": row["device_id"] or "",
        "device_name": row["device_name"] or "",
        "feishu_name": row["feishu_name"] or "",
        "feishu_open_id": row["feishu_open_id"] or "",
        "must_change_password": bool(row["must_change_password"]),
        "rejection_reason": row["rejection_reason"] or "",
        "created_at": row["created_at"],
        "approved_at": row["approved_at"],
        "last_login_at": row["last_login_at"],
        "lease_renewed_at": row["lease_renewed_at"],
    }


def resolve_feishu_open_id(settings: Settings, feishu_name: str) -> tuple[str, str]:
    """Resolve one exact Feishu display name without failing account signup."""
    name = str(feishu_name or "").strip()
    if not name or not settings.feishu_app_id or not settings.feishu_app_secret:
        return "", ""
    try:
        token_request = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": settings.feishu_app_id, "app_secret": settings.feishu_app_secret}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(token_request, timeout=10) as response:
            token_payload = json.loads(response.read().decode("utf-8"))
        token = str(token_payload.get("tenant_access_token") or "").strip()
        if not token:
            return "", ""
        search_request = urllib.request.Request(
            "https://open.feishu.cn/open-apis/contact/v3/users/search?user_id_type=open_id",
            data=json.dumps({"page_size": 50, "filter": {"query": name}}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        with urllib.request.urlopen(search_request, timeout=10) as response:
            search_payload = json.loads(response.read().decode("utf-8"))
        if int(search_payload.get("code") or 0) != 0:
            return "", ""
        items = (search_payload.get("data") or {}).get("items") or []
        matches = [
            item for item in items
            if isinstance(item, dict)
            and str(item.get("name") or item.get("en_name") or "").strip() == name
            and str(item.get("open_id") or "").strip()
        ]
        if len(matches) == 1:
            return str(matches[0]["open_id"]).strip(), ""
        if len(matches) > 1:
            return "", "飞书姓名存在多个匹配，请由管理员确认"
        return "", "飞书通讯录中未找到该姓名"
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
        return "", "飞书通讯录暂时无法查询"


def version_key(value: str) -> tuple[int, ...]:
    parts = []
    for item in str(value or "").strip().lstrip("vV").split("."):
        digits = "".join(char for char in item if char.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts or [0])


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or load_settings()
    store = AdminStore(resolved)
    store.initialize()
    application = FastAPI(title="SCRM Admin Service", version=APP_VERSION)
    application.state.settings = resolved
    application.state.store = store

    def current_user(authorization: str | None = Header(default=None)) -> sqlite3.Row:
        _, user = store.decode_token(bearer_token(authorization))
        return user

    def current_identity(authorization: str | None = Header(default=None)) -> tuple[dict[str, Any], sqlite3.Row]:
        return store.decode_token(bearer_token(authorization))

    def current_admin(user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
        if user["role"] != "admin":
            raise auth_error("admin_required", "需要管理员权限")
        return user

    try:
        badcase_scope_rules = json.loads(resolved.badcase_scope_rules_json or "{}")
        if not isinstance(badcase_scope_rules, dict):
            raise ValueError("scope rules must be a JSON object")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("SCRM_BADCASE_SCOPE_RULES_JSON 必须是 JSON 对象") from exc

    badcase_feishu_adapter = None
    if resolved.badcase_feishu_base_token and resolved.badcase_feishu_table_id:
        try:
            try:
                from scrm_admin.badcase_feishu import FeishuBadcaseAdapter, FeishuBadcaseConfig
            except ModuleNotFoundError:
                from badcase_feishu import FeishuBadcaseAdapter, FeishuBadcaseConfig
            badcase_feishu_adapter = FeishuBadcaseAdapter(
                FeishuBadcaseConfig(
                    app_id=resolved.feishu_app_id,
                    app_secret=resolved.feishu_app_secret,
                    base_token=resolved.badcase_feishu_base_token,
                    table_id=resolved.badcase_feishu_table_id,
                )
            )
        except ImportError:
            badcase_feishu_adapter = None
    direct_judge = None
    if all((resolved.badcase_model_endpoint, resolved.badcase_model_name, resolved.badcase_model_api_key)):
        direct_judge = OpenAICompatibleBadcaseJudge(
            resolved.badcase_model_endpoint, resolved.badcase_model_name,
            resolved.badcase_model_api_key, resolved.badcase_model_timeout,
        )
    badcase_service = BadcaseService(
        store,
        scope_rules=badcase_scope_rules,
        feishu_adapter=badcase_feishu_adapter,
        direct_judge=direct_judge,
    )
    badcase_scheduler = BadcaseScheduler(
        badcase_service,
        enabled=resolved.badcase_schedule_enabled,
    )
    application.state.badcase_service = badcase_service
    application.state.badcase_scheduler = badcase_scheduler
    register_badcase_routes(application, badcase_service, current_admin, store.audit)
    register_handoff_card_routes(
        application,
        store,
        current_identity,
        resolved.feishu_verification_token,
    )

    @application.on_event("startup")
    def start_badcase_scheduler() -> None:
        badcase_scheduler.start()

    @application.on_event("shutdown")
    def stop_badcase_scheduler() -> None:
        badcase_scheduler.stop()

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @application.get("/health")
    def health():
        with store.connection() as connection:
            connection.execute("SELECT 1").fetchone()
        return {"status": "ok", "version": APP_VERSION, "database": "sqlite"}

    @application.get("/api/auth/public-key")
    def public_key():
        return {"algorithm": "Ed25519", "version": "v1", "public_key": store.public_key_b64()}

    @application.post("/api/auth/apply")
    def apply(body: ApplyRequest):
        username = validate_username(body.username)
        password = validate_password(body.password, resolved)
        feishu_name = str(body.feishu_name or "").strip()
        feishu_open_id, feishu_lookup_message = resolve_feishu_open_id(resolved, feishu_name)
        device_id = str(body.device_id or "").strip()
        if len(device_id) < 16 or len(device_id) > 128:
            raise auth_error("invalid_device", "设备标识无效", 400)
        current = now_ts()
        try:
            with store.connection() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO users (
                        username, password_hash, role, status, device_id, device_name,
                        feishu_name, feishu_open_id, created_at, updated_at
                    ) VALUES (?, ?, 'user', 'pending', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        username,
                        PASSWORD_HASHER.hash(password),
                        device_id,
                        str(body.device_name or "")[:128],
                        feishu_name,
                        feishu_open_id or None,
                        current,
                        current,
                    ),
                )
                user_id = int(cursor.lastrowid)
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise auth_error("username_exists", "用户名已存在", 409) from exc
        store.audit(user_id, "account_applied", "user", str(user_id), {"username": username})
        message = "申请已提交，等待管理员审核"
        if feishu_lookup_message:
            message += f"；{feishu_lookup_message}，审核时可在账号列表补充飞书 ID"
        return {"ok": True, "status": "pending", "message": message, "feishu_bound": bool(feishu_open_id)}

    @application.post("/api/auth/login")
    def login(body: LoginRequest):
        username = validate_username(body.username)
        device_id = str(body.device_id or "").strip()
        with store.connection() as connection:
            user = connection.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
        if not user:
            raise auth_error("invalid_credentials", "用户名或密码错误", 401)
        try:
            PASSWORD_HASHER.verify(user["password_hash"], str(body.password or ""))
        except (VerifyMismatchError, InvalidHashError):
            raise auth_error("invalid_credentials", "用户名或密码错误", 401)
        if user["status"] == "pending":
            raise auth_error("pending", "账号正在等待管理员审核")
        if user["status"] == "rejected":
            raise auth_error("rejected", user["rejection_reason"] or "账号申请未通过")
        if user["status"] != "active":
            raise auth_error("disabled", "账号已停用")
        if len(device_id) < 16 or len(device_id) > 128:
            raise auth_error("invalid_device", "设备标识无效", 400)
        if user["device_id"] and user["device_id"] != device_id:
            raise auth_error("device_mismatch", "账号已绑定其他电脑")
        if not user["device_id"]:
            with store.connection() as connection:
                connection.execute(
                    "UPDATE users SET device_id=?, device_name=?, updated_at=? WHERE id=?",
                    (device_id, str(body.device_name or "")[:128], now_ts(), user["id"]),
                )
                connection.commit()
                user = connection.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        result = store.issue_token(user, device_id, body.binding_id)
        store.audit(user["id"], "login", "device", device_id)
        return {**result, "user": public_user(user)}

    @application.post("/api/auth/renew")
    def renew(authorization: str | None = Header(default=None)):
        token = bearer_token(authorization)
        payload, user = store.decode_token(token)
        with store.connection() as connection:
            connection.execute("UPDATE sessions SET revoked_at=? WHERE jti=?", (now_ts(), payload["jti"]))
            connection.commit()
        result = store.issue_token(user, payload["device_id"], payload.get("binding_id", ""))
        store.audit(user["id"], "lease_renewed", "device", payload["device_id"])
        return {**result, "user": public_user(user)}

    @application.post("/api/auth/logout")
    def logout(authorization: str | None = Header(default=None)):
        token = bearer_token(authorization)
        payload, user = store.decode_token(token)
        with store.connection() as connection:
            connection.execute("UPDATE sessions SET revoked_at=? WHERE jti=?", (now_ts(), payload["jti"]))
            connection.commit()
        store.audit(user["id"], "logout", "device", payload["device_id"])
        return {"ok": True}

    @application.get("/api/auth/me")
    def me(user: sqlite3.Row = Depends(current_user)):
        return {"user": public_user(user)}

    @application.post("/api/sync/batch")
    def sync_batch(body: SyncBatchRequest, identity: tuple[dict[str, Any], sqlite3.Row] = Depends(current_identity)):
        payload, user = identity
        return store.sync_batch(user, str(payload.get("binding_id") or ""), body)

    @application.post("/api/sync/source")
    def register_sync_source(
        body: SyncSourceRequest,
        identity: tuple[dict[str, Any], sqlite3.Row] = Depends(current_identity),
    ):
        payload, user = identity
        return store.register_sync_source(user, str(payload.get("binding_id") or ""), body)

    @application.post("/api/admin/sync/sources/reconcile")
    def reconcile_sync_sources(
        body: SyncSourcesReconcileRequest,
        admin: sqlite3.Row = Depends(current_admin),
    ):
        return store.reconcile_sync_sources(admin, body.binding_ids)

    @application.get("/api/sync/status")
    def sync_status(identity: tuple[dict[str, Any], sqlite3.Row] = Depends(current_identity)):
        payload, user = identity
        binding_id = str(payload.get("binding_id") or "")
        device_id = str(user["device_id"] or "")
        with store.connection() as connection:
            rows = connection.execute(
                """
                SELECT table_name,
                       SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END) AS active_rows,
                       SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS deleted_rows,
                       MAX(last_received_at) AS last_received_at
                FROM scrm_sync_rows
                WHERE user_id=? AND device_id=? AND binding_id=?
                GROUP BY table_name
                ORDER BY table_name
                """,
                (user["id"], device_id, binding_id),
            ).fetchall()
            latest = connection.execute(
                """
                SELECT batch_id, client_version, rows_received, rows_changed, received_at
                FROM scrm_sync_batches
                WHERE user_id=? AND device_id=? AND binding_id=?
                ORDER BY received_at DESC
                LIMIT 1
                """,
                (user["id"], device_id, binding_id),
            ).fetchone()
        return {
            "ok": True,
            "binding_id": binding_id,
            "tables": [dict(row) for row in rows],
            "latest_batch": dict(latest) if latest else None,
        }

    @application.post("/api/auth/change-password")
    def change_password(body: ChangePasswordRequest, user: sqlite3.Row = Depends(current_user)):
        try:
            PASSWORD_HASHER.verify(user["password_hash"], body.current_password)
        except (VerifyMismatchError, InvalidHashError):
            raise auth_error("invalid_credentials", "当前密码错误", 400)
        new_password = validate_password(body.new_password, resolved)
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET password_hash=?, must_change_password=0, updated_at=? WHERE id=?",
                (PASSWORD_HASHER.hash(new_password), now_ts(), user["id"]),
            )
            connection.commit()
        if user["role"] == "admin" and resolved.bootstrap_file_path.exists():
            try:
                resolved.bootstrap_file_path.unlink()
            except OSError:
                pass
        store.audit(user["id"], "password_changed", "user", str(user["id"]))
        return {"ok": True}

    @application.get("/api/admin/applications")
    def applications(status: str = "pending", admin: sqlite3.Row = Depends(current_admin)):
        allowed = {"pending", "rejected", "active", "disabled"}
        if status not in allowed:
            raise auth_error("invalid_status", "状态无效", 400)
        with store.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM users WHERE role='user' AND status=? ORDER BY created_at",
                (status,),
            ).fetchall()
        return {"items": [public_user(row) for row in rows]}

    @application.get("/api/admin/users")
    def users(admin: sqlite3.Row = Depends(current_admin)):
        with store.connection() as connection:
            rows = connection.execute("SELECT * FROM users ORDER BY created_at").fetchall()
        return {"items": [public_user(row) for row in rows]}

    def target_user_or_404(user_id: int) -> sqlite3.Row:
        with store.connection() as connection:
            user = connection.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            raise auth_error("user_not_found", "账号不存在", 404)
        return user

    @application.post("/api/admin/applications/{user_id}/approve")
    def approve(user_id: int, admin: sqlite3.Row = Depends(current_admin)):
        target = target_user_or_404(user_id)
        if target["role"] != "user" or target["status"] != "pending":
            raise auth_error("invalid_state", "账号当前状态不能批准", 409)
        current = now_ts()
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET status='active', approved_at=?, rejection_reason=NULL, updated_at=? WHERE id=?",
                (current, current, user_id),
            )
            connection.commit()
        store.audit(admin["id"], "account_approved", "user", str(user_id))
        return {"ok": True}

    @application.post("/api/admin/applications/{user_id}/reject")
    def reject(user_id: int, body: RejectRequest, admin: sqlite3.Row = Depends(current_admin)):
        target = target_user_or_404(user_id)
        if target["role"] != "user" or target["status"] != "pending":
            raise auth_error("invalid_state", "账号当前状态不能拒绝", 409)
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET status='rejected', rejection_reason=?, updated_at=? WHERE id=?",
                (str(body.reason or "")[:500], now_ts(), user_id),
            )
            connection.commit()
        store.revoke_user_sessions(user_id)
        store.audit(admin["id"], "account_rejected", "user", str(user_id), {"reason": body.reason[:500]})
        return {"ok": True}

    @application.post("/api/admin/users/{user_id}/disable")
    def disable(user_id: int, admin: sqlite3.Row = Depends(current_admin)):
        target = target_user_or_404(user_id)
        if target["role"] == "admin" and target["id"] == admin["id"]:
            raise auth_error("self_disable", "不能停用当前管理员", 409)
        with store.connection() as connection:
            connection.execute("UPDATE users SET status='disabled', updated_at=? WHERE id=?", (now_ts(), user_id))
            connection.commit()
        store.revoke_user_sessions(user_id)
        store.audit(admin["id"], "account_disabled", "user", str(user_id))
        return {"ok": True}

    @application.post("/api/admin/users/{user_id}/enable")
    def enable(user_id: int, admin: sqlite3.Row = Depends(current_admin)):
        target_user_or_404(user_id)
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET status='active', rejection_reason=NULL, updated_at=? WHERE id=?",
                (now_ts(), user_id),
            )
            connection.commit()
        store.audit(admin["id"], "account_enabled", "user", str(user_id))
        return {"ok": True}

    @application.post("/api/admin/users/{user_id}/unbind-device")
    def unbind_device(user_id: int, admin: sqlite3.Row = Depends(current_admin)):
        target_user_or_404(user_id)
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET device_id=NULL, device_name=NULL, updated_at=? WHERE id=?",
                (now_ts(), user_id),
            )
            connection.commit()
        store.revoke_user_sessions(user_id)
        store.audit(admin["id"], "device_unbound", "user", str(user_id))
        return {"ok": True}

    @application.put("/api/admin/users/{user_id}/feishu-open-id")
    def update_feishu_open_id(user_id: int, body: FeishuOpenIdRequest, admin: sqlite3.Row = Depends(current_admin)):
        target_user_or_404(user_id)
        open_id = str(body.feishu_open_id or "").strip()
        if open_id and (len(open_id) > 128 or not open_id.startswith("ou_")):
            raise auth_error("invalid_feishu_open_id", "飞书 Open ID 格式无效", 400)
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET feishu_open_id=?, updated_at=? WHERE id=?",
                (open_id or None, now_ts(), user_id),
            )
            connection.commit()
        store.audit(admin["id"], "feishu_open_id_updated", "user", str(user_id), {"configured": bool(open_id)})
        return {"ok": True, "user": public_user(target_user_or_404(user_id))}

    @application.post("/api/admin/users/{user_id}/reset-password")
    def reset_password(user_id: int, body: ResetPasswordRequest, admin: sqlite3.Row = Depends(current_admin)):
        target_user_or_404(user_id)
        new_password = validate_password(body.new_password, resolved)
        with store.connection() as connection:
            connection.execute(
                "UPDATE users SET password_hash=?, must_change_password=1, updated_at=? WHERE id=?",
                (PASSWORD_HASHER.hash(new_password), now_ts(), user_id),
            )
            connection.commit()
        store.revoke_user_sessions(user_id)
        store.audit(admin["id"], "password_reset", "user", str(user_id))
        return {"ok": True}

    @application.get("/api/admin/releases")
    def releases(admin: sqlite3.Row = Depends(current_admin)):
        with store.connection() as connection:
            rows = connection.execute("SELECT * FROM releases ORDER BY published_at DESC").fetchall()
        return {"items": [dict(row) for row in rows]}

    @application.get("/api/admin/sync/summary")
    def sync_summary(_: sqlite3.Row = Depends(current_admin)):
        with store.connection() as connection:
            rows = connection.execute(
                """
                SELECT r.user_id, u.username, r.device_id, r.binding_id, r.table_name,
                       SUM(CASE WHEN r.deleted_at IS NULL THEN 1 ELSE 0 END) AS active_rows,
                       SUM(CASE WHEN r.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS deleted_rows,
                       MAX(r.last_received_at) AS last_received_at
                FROM scrm_sync_rows r
                JOIN users u ON u.id = r.user_id
                GROUP BY r.user_id, u.username, r.device_id, r.binding_id, r.table_name
                ORDER BY u.username, r.device_id, r.binding_id, r.table_name
                """
            ).fetchall()
        return {"items": [dict(row) for row in rows]}

    @application.get("/api/admin/sync/rows")
    def sync_rows(
        table_name: str = "",
        user_id: int = 0,
        binding_id: str = "",
        include_deleted: bool = False,
        limit: int = 100,
        offset: int = 0,
        _: sqlite3.Row = Depends(current_admin),
    ):
        if table_name and table_name not in SYNC_TABLES:
            raise auth_error("invalid_sync_table", f"不允许查询数据表：{table_name}", 400)
        clauses = []
        params: list[Any] = []
        if table_name:
            clauses.append("r.table_name=?")
            params.append(table_name)
        if user_id:
            clauses.append("r.user_id=?")
            params.append(user_id)
        if binding_id:
            clauses.append("r.binding_id=?")
            params.append(binding_id)
        if not include_deleted:
            clauses.append("r.deleted_at IS NULL")
        where_sql = "WHERE " + " AND ".join(clauses) if clauses else ""
        safe_limit = min(max(int(limit), 1), 500)
        safe_offset = max(int(offset), 0)
        with store.connection() as connection:
            total = connection.execute(
                f"SELECT COUNT(*) AS total FROM scrm_sync_rows r {where_sql}",
                params,
            ).fetchone()["total"]
            rows = connection.execute(
                f"""
                SELECT r.*, u.username
                FROM scrm_sync_rows r
                JOIN users u ON u.id = r.user_id
                {where_sql}
                ORDER BY r.last_received_at DESC, r.table_name, r.row_key
                LIMIT ? OFFSET ?
                """,
                (*params, safe_limit, safe_offset),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.pop("payload_json"))
            except (TypeError, json.JSONDecodeError):
                item["payload"] = {}
                item.pop("payload_json", None)
            items.append(item)
        return {"items": items, "total": int(total), "limit": safe_limit, "offset": safe_offset}

    @application.post("/api/admin/releases")
    def publish_release(body: ReleaseRequest, admin: sqlite3.Row = Depends(current_admin)):
        version = str(body.version or "").strip()
        channel = str(body.channel or "stable").strip().lower()
        sha256 = str(body.sha256 or "").strip().lower()
        download_url = str(body.download_url or "").strip()
        if not version or channel not in {"stable", "beta"}:
            raise auth_error("invalid_release", "版本号或发布通道无效", 400)
        if len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
            raise auth_error("invalid_sha256", "SHA-256 无效", 400)
        if not download_url.startswith(("http://", "https://")):
            raise auth_error("invalid_download_url", "下载地址无效", 400)
        try:
            with store.connection() as connection:
                connection.execute(
                    """
                    INSERT INTO releases (
                        version, channel, download_url, sha256, release_notes,
                        required, published_by, published_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version,
                        channel,
                        download_url,
                        sha256,
                        str(body.release_notes or "")[:4000],
                        1 if body.required else 0,
                        admin["id"],
                        now_ts(),
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise auth_error("release_exists", "该版本已经发布", 409) from exc
        store.audit(admin["id"], "release_published", "release", version, {"channel": channel})
        return {"ok": True}

    @application.get("/api/update/check")
    def check_update(
        current_version: str,
        channel: str = "stable",
        user: sqlite3.Row = Depends(current_user),
    ):
        if channel not in {"stable", "beta"}:
            raise auth_error("invalid_channel", "更新通道无效", 400)
        with store.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM releases WHERE channel=? ORDER BY published_at DESC",
                (channel,),
            ).fetchall()
        if not rows:
            return {"has_update": False, "current_version": current_version}
        latest = max(rows, key=lambda row: version_key(row["version"]))
        has_update = version_key(latest["version"]) > version_key(current_version)
        return {
            "has_update": has_update,
            "current_version": current_version,
            "latest_version": latest["version"],
            "download_url": latest["download_url"] if has_update else "",
            "sha256": latest["sha256"] if has_update else "",
            "release_notes": latest["release_notes"] if has_update else "",
            "required": bool(latest["required"]) if has_update else False,
        }

    @application.get("/api/update/check-public")
    def check_update_public(current_version: str, channel: str = "stable"):
        """Public version metadata only; no customer or account data is exposed."""
        if channel not in {"stable", "beta"}:
            raise auth_error("invalid_channel", "更新通道无效", 400)
        with store.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM releases WHERE channel=? ORDER BY published_at DESC",
                (channel,),
            ).fetchall()
        if not rows:
            return {"has_update": False, "current_version": current_version}
        latest = max(rows, key=lambda row: version_key(row["version"]))
        has_update = version_key(latest["version"]) > version_key(current_version)
        return {
            "has_update": has_update,
            "current_version": current_version,
            "latest_version": latest["version"],
            "download_url": latest["download_url"] if has_update else "",
            "sha256": latest["sha256"] if has_update else "",
            "release_notes": latest["release_notes"] if has_update else "",
            "required": bool(latest["required"]) if has_update else False,
        }

    @application.get("/admin", response_class=HTMLResponse)
    def admin_page():
        path = BASE_DIR / "static" / "admin.html"
        if not path.exists():
            return HTMLResponse("<h1>SCRM Admin</h1><p>admin.html is missing</p>", status_code=500)
        return FileResponse(path)

    @application.get("/admin/badcases", response_class=HTMLResponse)
    def badcase_page():
        return RedirectResponse(url="/badcases", status_code=307)

    @application.get("/badcases", response_class=HTMLResponse)
    def public_badcase_page():
        """Shared Badcase workspace; no account or administrator role is required."""
        path = BASE_DIR / "static" / "badcases.html"
        if not path.exists():
            return HTMLResponse("<h1>典型案例</h1><p>badcases.html is missing</p>", status_code=500)
        return FileResponse(path)

    @application.get("/api/badcases/groups")
    def public_badcase_groups(
        status: str = Query(default=""), account_id: str = Query(default=""),
        business_scope: str = Query(default=""), test_label: str = Query(default=""), start_at: int | None = Query(default=None),
        end_at: int | None = Query(default=None), case_pool: str = Query(default=""),
    ):
        items = badcase_service.list_groups(status, account_id, business_scope, start_at, end_at, test_label, case_pool)
        options = badcase_service.list_filter_options()
        counts = {
            "pending_selection": len(badcase_service.list_groups("pending_selection", account_id, business_scope, start_at, end_at, test_label, case_pool)),
            "pending_feedback": len(badcase_service.list_groups("pending_feedback", account_id, business_scope, start_at, end_at, test_label, case_pool)),
            "library": len(badcase_service.list_groups("library", account_id, business_scope, start_at, end_at, test_label, case_pool)),
        }
        return {"items": items, "counts": counts, **options}

    @application.get("/api/badcases/groups/{group_id}")
    def public_badcase_group(group_id: int):
        try:
            return badcase_service.get_group(group_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="案例不存在") from exc

    @application.get("/api/badcases/runs")
    def public_badcase_runs(limit: int = Query(default=20, ge=1, le=100)):
        return {"items": badcase_service.list_runs(limit)}

    @application.post("/api/badcases/runs")
    def create_shared_badcase_run(
        background_tasks: BackgroundTasks,
        body: dict[str, Any] = Body(default_factory=dict),
    ):
        try:
            start_at = int(body.get("start_at") or 0)
            end_at = int(body.get("end_at") or 0)
            accounts = body.get("account_ids") or ([body["account_id"]] if body.get("account_id") else [])
            queued = badcase_service.queue_run(
                start_at,
                end_at,
                None,
                accounts,
                str(body.get("business_scope") or "")[:128],
            )
            background_tasks.add_task(badcase_service.process_run, int(queued["id"]))
            return queued
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.get("/api/badcases/filters")
    def public_badcase_filters():
        return badcase_service.list_filter_options()

    # Badcase review is a shared workspace. These endpoints intentionally do
    # not use the account/admin identity used by the rest of the central app.
    @application.patch("/api/badcases/groups/{group_id}")
    def update_shared_badcase(group_id: int, body: dict[str, Any]):
        try:
            return badcase_service.update_group(group_id, body)
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/groups/{group_id}/exclude")
    def exclude_shared_badcase(group_id: int):
        try:
            return badcase_service.exclude(group_id)
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/groups/{group_id}/representative")
    def set_shared_badcase_representative(group_id: int, body: dict[str, Any]):
        try:
            return badcase_service.set_representative(group_id, int(body.get("sample_id")))
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/merge")
    def merge_shared_badcases(body: dict[str, Any]):
        try:
            return badcase_service.merge([int(value) for value in body.get("group_ids", [])])
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/groups/{group_id}/split")
    def split_shared_badcase(group_id: int, body: dict[str, Any]):
        try:
            return badcase_service.split(
                group_id,
                [int(value) for value in body.get("sample_ids", [])],
                str(body.get("title") or "")[:200],
            )
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/submit/preview")
    def preview_shared_badcases(body: dict[str, Any]):
        try:
            return badcase_service.preview([int(value) for value in body.get("group_ids", [])], local=True)
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/submit")
    def submit_shared_badcases(body: dict[str, Any]):
        try:
            return badcase_service.submit_local(
                [int(value) for value in body.get("group_ids", [])],
                bool(body.get("redaction_confirmed")),
            )
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/groups/{group_id}/feedback")
    def save_shared_badcase_feedback(group_id: int, body: dict[str, Any]):
        try:
            return badcase_service.save_feedback(group_id, body)
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.post("/api/badcases/groups/{group_id}/finalize")
    def finalize_shared_badcase(group_id: int, body: dict[str, Any]):
        try:
            return badcase_service.finalize_feedback(
                group_id,
                str(body.get("decision") or ""),
                str(body.get("reviewer") or ""),
                str(body.get("note") or ""),
            )
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.get("/api/badcases/export")
    def export_shared_badcases(
        format: str = "csv", category: str = "", business_scope: str = "",
        account_id: str = "", test_label: str = "", case_pool: str = "", version: str = "",
    ):
        try:
            return badcase_service.export(format, {
                "category": category, "business_scope": business_scope, "account_id": account_id,
                "test_label": test_label, "case_pool": case_pool, "version": version,
            })
        except Exception as exc:
            raise _badcase_public_error(exc) from exc

    @application.get("/admin/badcases.js")
    def badcase_script():
        path = BASE_DIR / "static" / "badcases.js"
        if not path.exists():
            return Response("", status_code=404)
        return FileResponse(path, media_type="application/javascript")

    application.state.current_user = current_user
    application.state.current_admin = current_admin
    return application
