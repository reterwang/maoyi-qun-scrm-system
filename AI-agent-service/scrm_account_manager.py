"""Desktop manager for SCRM accounts sharing one local Weiling process."""
from __future__ import annotations

import os
import ctypes
import json
import hashlib
import re
import shutil
import sqlite3
import subprocess
import sys
import webbrowser
import signal
import socket
import time
import urllib.request
import urllib.parse
import uuid
from contextlib import closing
from pathlib import Path

from instance_registry import InstanceRegistry
from scrm_feishu_settings import HandoffSettingsError, HandoffTargetStore
from scrm_high_intent_adapters import FeishuBaseClient, HighIntentAdapterError
from scrm_local_secrets import LocalSecretError, LocalSecretStore
from scrm_multi_tenant_runtime import MultiTenantRuntime
from scrm_shared_v0_router import SharedV0CallbackRouter
from scrm_personal_wechat import PersonalWeChatClient, PersonalWeChatError
from scrm_channel_continuity import ContinuityStore
from scrm_customer_ownership import CustomerOwnership
from scrm_weling_clients import (
    WelingDirectoryError,
    describe_directory,
    probe_client_directory,
)


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "registry_relative_path": "multi-account/registry.db",
    "instances_relative_path": "multi-account/instances",
    "weling_template_dir": "weiling",
    "scrm_executable": "SCRM.exe",
    "scrm_source_script": "wecom_customer_service_demo.py",
    "default_scrm_port": 18080,
    "default_weling_port": 18160,
    "shared_weling_endpoint": "http://127.0.0.1:18160/api/client/ExecCommand",
    "default_weling_tcp_port": 9090,
    "default_weling_websocket_port": 9067,
    "scrm_listen_host": "0.0.0.0",
    "weling_ready_timeout_seconds": 5,
    "weling_start_timeout_seconds": 2,
    "scrm_start_timeout_seconds": 15,
    "shared_v0_callback_port": 18079,
    "personal_callback_port": 18179,
    "weling_client_probe_limit": 20,
    "runtime_client_file": "state/runtime-client.json",
    "feishu_app_id_env": "SCRM_FEISHU_APP_ID",
    "feishu_app_secret_env": "SCRM_FEISHU_APP_SECRET",
}
# ========================================================================


class _LocalTransport:
    def send(self, context, payload):
        return {"ok": True, "binding_id": context.binding_id}


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


class AccountManager:
    def continuity_store(self) -> ContinuityStore:
        """Keep manual channel links separate from native account databases."""
        return ContinuityStore(self.registry_path.parent / "channel-continuity.db", allowed_root=self.allowed_root)

    def continuity_contacts(self, binding_id: str) -> list[dict]:
        return self.continuity_store().list_contacts(self._account(binding_id))

    def link_continuity_accounts(self, source_id: str, target_id: str, *, confirmed: bool = False) -> dict:
        return self.continuity_store().link_accounts(self._account(source_id), self._account(target_id), confirmed=confirmed)

    def _continuity_capability(self, account: dict) -> None:
        """Refuse a switch if either running client cannot enforce send isolation."""
        request = urllib.request.Request(f"http://127.0.0.1:{int(account['listen_port'])}/api/local/channel-continuity-capability")
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
                config = json.loads(response.read(2 * 1024 * 1024))
        except (OSError, ValueError):
            raise RuntimeError("请先启动两侧源码工作台，再确认接续") from None
        if not isinstance(config, dict) or config.get("binding_id") != account["binding_id"] or not config.get("channel_continuity_ready"):
            raise RuntimeError("工作台版本未加载接续保护，请重启该账号的源码工作台")
        expected_store = hashlib.sha256(str((self.registry_path.parent / "channel-continuity.db").resolve()).casefold().encode()).hexdigest()
        if config.get("store_id") != expected_store:
            raise RuntimeError("两侧工作台必须使用同一个接续记录库")
        if not config.get("manual_review_before_send"):
            raise RuntimeError("接续前请将两侧工作台设为人工审核，避免旧自动任务发送")

    def switch_continuity(self, source_id: str, source_conversation: str, target_id: str,
                          target_conversation: str, *, confirmed: bool = False) -> dict:
        source, target = self._account(source_id), self._account(target_id)
        if not confirmed:
            raise ValueError("请先确认两侧联系人是同一客户")
        self._continuity_capability(source)
        self._continuity_capability(target)
        return self.continuity_store().switch(source, source_conversation, target, target_conversation, confirmed=True)

    def __init__(self, install_dir: Path, data_root: Path):
        self.install_dir = Path(install_dir).resolve()
        self.data_root = Path(data_root).resolve()
        self.registry_path = self.data_root / USER_CONFIG["registry_relative_path"]
        self.allowed_root = self.data_root / USER_CONFIG["instances_relative_path"]
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        self.allowed_root.mkdir(parents=True, exist_ok=True)

        def connect():
            connection = sqlite3.connect(self.registry_path, factory=_ClosingConnection)
            connection.execute("PRAGMA foreign_keys=ON")
            return connection

        self.registry = InstanceRegistry(connect, allowed_root=self.allowed_root)
        self.registry.identity_probe = type("LocalProbe", (), {"verify": lambda *_: True})()
        self.runtime = MultiTenantRuntime(self.registry, _LocalTransport(), lambda _binding: "local")
        self.runtime.processes.terminate_timeout = USER_CONFIG["scrm_start_timeout_seconds"]
        # Injectable so tests never depend on a live V0 on this machine.
        self.probe_directory = probe_client_directory
        self._weling_processes: dict[str, subprocess.Popen] = {}
        self._shared_routers: dict[str, SharedV0CallbackRouter] = {}
        self._cleanup_deleting_directories()

    def _cleanup_deleting_directories(self) -> None:
        """Best-effort cleanup of directories quarantined by an earlier delete."""
        for candidate in self.allowed_root.glob(".*.deleting-*"):
            if candidate.is_dir():
                self._remove_tree_with_retry(candidate, attempts=2)

    @staticmethod
    def _remove_tree_with_retry(path: Path, *, attempts: int = 5) -> bool:
        for attempt in range(max(1, attempts)):
            if not path.exists():
                return True
            try:
                shutil.rmtree(path)
                return not path.exists()
            except (PermissionError, OSError) as exc:
                if getattr(exc, "winerror", None) != 32 and not isinstance(exc, PermissionError):
                    raise
                if attempt + 1 < attempts:
                    time.sleep(0.15 * (attempt + 1))
        return not path.exists()

    @staticmethod
    def _rename_with_retry(source: Path, target: Path, *, attempts: int = 5) -> None:
        for attempt in range(max(1, attempts)):
            try:
                source.rename(target)
                return
            except (PermissionError, OSError) as exc:
                retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 32
                if not retryable or attempt + 1 >= attempts:
                    raise
                time.sleep(0.15 * (attempt + 1))

    @staticmethod
    def _port_is_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                # The workbench listens on every interface. Checking only
                # loopback can select a port already occupied on another
                # local address, then fail during registry validation.
                probe.bind((USER_CONFIG["scrm_listen_host"], int(port)))
                return True
            except OSError:
                return False

    @staticmethod
    def _endpoint_is_listening(endpoint: str) -> bool:
        parsed = urllib.parse.urlparse(endpoint)
        if not parsed.hostname or not parsed.port:
            return False
        try:
            with socket.create_connection((parsed.hostname, parsed.port), timeout=0.25):
                return True
        except OSError:
            return False

    @staticmethod
    def _lan_host() -> str:
        """Return the address other devices should use for this computer."""
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 80))
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"
        finally:
            probe.close()

    @classmethod
    def _access_url(cls, host: str, port: int) -> str:
        display_host = cls._lan_host() if host in ("0.0.0.0", "", "*") else host
        return f"http://{display_host}:{int(port)}"

    def _registered_ports(self) -> set[int]:
        with self.registry.connect() as connection:
            ports = {int(row[0]) for row in connection.execute("SELECT listen_port FROM scrm_instances")}
            ports.update(
                int(str(row[0]).split(":")[-1].split("/")[0])
                for row in connection.execute("SELECT endpoint FROM weling_instances")
            )
        for config_path in self.allowed_root.glob("**/weiling/instance.json"):
            try:
                settings = json.loads(config_path.read_text(encoding="utf-8"))
                ports.update((int(settings["tcp_port"]), int(settings["websocket_port"])))
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
        return ports

    def suggest_ports(self) -> dict[str, int]:
        used = self._registered_ports()

        def choose(start: int, stop: int = 65535) -> int:
            for port in range(start, stop + 1):
                if port not in used and self._port_is_available(port):
                    used.add(port)
                    return port
            raise ValueError(f"从 {start} 开始没有可用端口")

        return {
            "scrm_port": choose(USER_CONFIG["default_scrm_port"]),
            "weling_port": choose(USER_CONFIG["default_weling_port"]),
            "weling_tcp_port": choose(USER_CONFIG["default_weling_tcp_port"]),
            "weling_websocket_port": choose(USER_CONFIG["default_weling_websocket_port"], 9999),
        }

    def next_workbench_port(self) -> int:
        """Allocate only the per-account workbench port in shared mode."""
        with self.registry.connect() as connection:
            used = {int(row[0]) for row in connection.execute("SELECT listen_port FROM scrm_instances")}
        for port in range(USER_CONFIG["default_scrm_port"], 65536):
            if port not in used and self._port_is_available(port):
                return port
        raise ValueError("没有可用的工作台端口")

    def shared_weling(self) -> dict:
        """Return the single fixed local API registration, without allocating a port."""
        rows = self._weling_rows()
        existing = next((row for row in rows if row["provider_subject"] == "shared-local-v0"), None)
        endpoint = USER_CONFIG["shared_weling_endpoint"]
        if existing:
            if existing["endpoint"] != endpoint:
                raise ValueError("已有共享微灵地址不同，请先检查旧绑定")
            return existing
        return self.registry.register_weling(
            "shared-local-v0", endpoint=endpoint, credential_ref="local-windows-session",
        )

    def logged_in_accounts(self) -> list[dict]:
        """Read stable identities from the one shared API; Client IDs are session details."""
        return self.probe_directory(
            USER_CONFIG["shared_weling_endpoint"], max_client_id=USER_CONFIG["weling_client_probe_limit"],
        )

    def personal_weling(self) -> dict:
        """Keep personal client IDs in a separate registry routing namespace."""
        existing = next((row for row in self._weling_rows()
                         if row["provider_subject"] == "shared-personal-wechat"), None)
        return existing or self.registry.register_weling(
            "shared-personal-wechat", endpoint=USER_CONFIG["shared_weling_endpoint"],
            credential_ref="local-windows-session",
        )

    def personal_logged_in_accounts(self) -> list[dict]:
        """Read the personal directory without probing enterprise commands."""
        return PersonalWeChatClient(USER_CONFIG["shared_weling_endpoint"]).online_clients()

    def selectable_accounts(self) -> list[dict]:
        """Offer both channels even when only one API is available."""
        entries, errors = [], []
        for read in (self.logged_in_accounts, self.personal_logged_in_accounts):
            try:
                entries.extend(read())
            except (WelingDirectoryError, PersonalWeChatError) as exc:
                errors.append(str(exc))
        if not entries and errors:
            raise ValueError("；".join(errors))
        return entries

    def configure_shared_weling(self) -> dict:
        """Pin the bundled API and callback ports, preserving other Weiling settings."""
        path = self._weling_template_dir() / "config.ini"
        text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        expected = {"port": "18160", "callbackurl": "http://127.0.0.1:18079/wecom"}
        lines, seen = [], set()
        for line in text.splitlines():
            key = line.split("=", 1)[0].strip().lower()
            if key in expected:
                lines.append(("Port" if key == "port" else "CallbackUrl") + "=" + expected[key])
                seen.add(key)
            else:
                lines.append(line)
        for key in expected.keys() - seen:
            lines.append(("Port" if key == "port" else "CallbackUrl") + "=" + expected[key])
        changed = "\n".join(lines) != "\n".join(text.splitlines())
        if changed:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"callback_url": expected["callbackurl"], "restart_required": changed}

    def prepare_shared_runtime(self) -> dict:
        """Keep the callback router alive before accounts are created or started."""
        weling = self.shared_weling()
        self.seed_customer_ownership()
        if self._endpoint_is_listening(weling["endpoint"]):
            synced = self.sync_client_directory(weling["weling_id"])
            if synced["errors"]:
                raise ValueError(synced["errors"][0]["error"])
            for item in synced["synced"]:
                if item["conflicts"]:
                    raise ValueError(item["conflicts"][0]["reason"])
        route = self.shared_router(weling["weling_id"]).start()
        callback = self.configure_shared_weling()
        return {"route": route, "callback": callback}

    def seed_customer_ownership(self) -> dict:
        """Adopt verified legacy execution histories before any account runs."""
        ledger = CustomerOwnership(self.allowed_root.parent / "customer-ownership.sqlite")
        with closing(ledger.connect()) as connection:
            connection.commit()
        report = {"adopted": 0, "conflicts": 0}
        for account in self.list_accounts():
            if account["channel"] == "personal":
                continue
            base = Path(account["base_dir"])
            path = base / "customer_service.db"
            config_path = base / "customer_service_config.json"
            if not path.exists() or not config_path.exists():
                continue
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proactive_customers'").fetchone():
                    continue
                columns = {row[1] for row in connection.execute("PRAGMA table_info(proactive_customers)")}
                evidence = ["wechat_status IN ('搜索中','申请已提交','已添加','添加失败','待人工确认')"]
                evidence.extend(key + " > 0" for key in ("requested_at", "message_count") if key in columns)
                rows = [dict(row) for row in connection.execute("SELECT * FROM proactive_customers WHERE " + " OR ".join(evidence))]
            if not rows:
                continue
            user_id = str(account.get("weling_user_id") or "")
            scope = ledger.scope(str(config.get("high_intent_dimension_base_token") or ""), str(config.get("high_intent_dimension_table_id") or ""))
            if not user_id:
                for row in rows:
                    ledger.block(scope, str(row["uid"]))
                    report["conflicts"] += 1
                continue
            sender = {"user_id": user_id, "binding_id": account["binding_id"], "name": account["display_name"]}
            for row in rows:
                adopted = ledger.claim(scope, str(row["uid"]), sender, source="legacy_history", historical=True)
                report["adopted" if adopted else "conflicts"] += 1
        return report

    def start_shared_weling(self) -> dict:
        """Start or reuse one bundled Weiling, independently of account selection."""
        prepared = self.prepare_shared_runtime()
        if self._endpoint_is_listening(USER_CONFIG["shared_weling_endpoint"]):
            return {**prepared, "reused": True}
        process = self._weling_processes.get("shared-local-v0")
        if process is not None and process.poll() is None:
            return {**prepared, "reused": True, "starting": True}
        executable = self._weling_template_dir() / "Weiling.exe"
        if not executable.is_file():
            raise FileNotFoundError("共享微灵程序不存在，请检查完整运行包")
        self._weling_processes["shared-local-v0"] = subprocess.Popen(
            [str(executable)], cwd=str(executable.parent),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0),
        )
        return {**prepared, "reused": False}

    def create_shared_account(self, user_id: str, *, display_name: str = "", feishu_name: str = "", channel: str = "wecom") -> dict:
        """Create a workbench from a selected live identity, with no editable API ports."""
        user_id = str(user_id).strip()
        if channel not in {"wecom", "personal"}:
            raise ValueError("不支持的消息渠道")
        directory = self.personal_logged_in_accounts() if channel == "personal" else self.logged_in_accounts()
        entries = [item for item in directory if item["user_id"] == user_id]
        if len(entries) != 1:
            raise ValueError("所选企微账号已离线或重复登录，请刷新账号列表")
        if any(str(row.get("weling_user_id") or "") == user_id and row["channel"] == channel for row in self.list_accounts()):
            raise ValueError("该企微账号已有工作台，请直接进入或编辑现有账户")
        entry = entries[0]
        name = str(display_name).strip() or entry["username"] or "企微账号"
        account_id = channel + "-" + hashlib.sha256(user_id.encode()).hexdigest()[:12]
        mention, warning = self.resolve_feishu_name(feishu_name) if feishu_name.strip() else ("", "")
        if channel == "personal":
            self.shared_router(self.personal_weling()["weling_id"]).start()
        else:
            self.prepare_shared_runtime()
        binding = self.provision_shared_account(
            display_name=name, account_id=account_id, client_id=entry["client_id"],
            scrm_port=self.next_workbench_port(), weling_endpoint=USER_CONFIG["shared_weling_endpoint"],
            weling_user_id=user_id, feishu_name=feishu_name.strip(), feishu_open_id=mention,
            channel=channel,
        )
        return {**binding, "feishu_warning": warning if not mention else ""}

    def bind_account_to_shared(self, binding_id: str, user_id: str) -> dict:
        """Move a stopped legacy binding onto shared Weiling while retaining its data."""
        account = self._account(binding_id)
        if account["channel"] == "personal":
            if str(user_id).strip() != account.get("weling_user_id"):
                raise ValueError("个人微信工作台不能改绑其他账号，请新建独立工作台")
            return {"binding_id": binding_id, "account": account}

        if self.runtime.processes.health(account["instance_id"])["alive"]:
            raise ValueError("请先停止该账户的后台服务，再调整企微绑定")
        entries = [item for item in self.logged_in_accounts() if item["user_id"] == str(user_id).strip()]
        if len(entries) != 1:
            raise ValueError("所选企微账号未登录或重复登录，请刷新后重试")
        entry = entries[0]
        if any(row["binding_id"] != binding_id and str(row.get("weling_user_id") or "") == entry["user_id"]
               for row in self.list_accounts()):
            raise ValueError("该企微账号已绑定到另一个工作台")
        weling = self.shared_weling()
        result = self._sync_live_directory(weling["weling_id"], self.logged_in_accounts())
        if result["conflicts"]:
            raise ValueError(result["conflicts"][0]["reason"])
        with self.registry.connect() as connection:
            clash = connection.execute(
                "SELECT binding_id FROM bindings WHERE weling_id=? AND client_id=? AND binding_id<>?",
                (weling["weling_id"], entry["client_id"], binding_id),
            ).fetchone()
        if clash:
            raise ValueError("当前 Client ID 仍被旧绑定占用，请先同步账号或调整旧绑定")
        base = Path(account["base_dir"])
        config_path = base / "customer_service_config.json"
        files = {base / "shared-v0.json": {
            "endpoint": weling["endpoint"], "client_id": entry["client_id"], "weling_user_id": entry["user_id"],
        }, base / USER_CONFIG["runtime_client_file"]: {
            "client_id": str(entry["client_id"]), "weling_user_id": entry["user_id"], "binding_id": binding_id,
            "feishu_name": str(account.get("feishu_name") or ""),
            "feishu_open_id": str(account.get("feishu_open_id") or ""), "updated_at": int(time.time()),
        }}
        if config_path.exists():
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            config.update(wecom_api=weling["endpoint"], callback_url="http://127.0.0.1:18079/wecom", client_id=int(entry["client_id"]))
            files[config_path] = config
        original_files = {path: path.read_bytes() if path.exists() else None for path in files}
        backup = self.registry_path.with_name(self.registry_path.name + ".before-shared-" + uuid.uuid4().hex[:8] + ".bak")
        with closing(sqlite3.connect(self.registry_path)) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        changed_files = []
        try:
            with self.registry.connect() as connection:
                connection.execute(
                    "UPDATE bindings SET weling_id=?,client_id=?,weling_user_id=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",
                    (weling["weling_id"], entry["client_id"], entry["user_id"], binding_id),
                )
                connection.execute("UPDATE validations SET weling_id=? WHERE instance_id=?", (weling["weling_id"], account["instance_id"]))
                self.registry._audit(connection, binding_id, account["principal_id"], "binding.shared_switch", "success", "shared Weiling identity verified")
                for path, value in files.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    changed_files.append(path)
                    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            try:
                for path in reversed(changed_files):
                    if original_files[path] is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(original_files[path])
            except OSError as exc:
                raise RuntimeError(f"账户绑定已回滚，但配置文件恢复失败；注册表备份：{backup}") from exc
            raise
        return {"binding_id": binding_id, "backup_path": str(backup), "account": self._account(binding_id)}

    # ---------------------------------------------------------------- V0 identity
    def shared_router(self, weling_id: str) -> SharedV0CallbackRouter:
        """Return the one callback router serving a shared V0.

        The router is given a resync hook so a callback carrying a freshly
        re-assigned Client ID repairs the mapping instead of being dropped.
        """
        registration = self.registry.get_weling(weling_id)
        personal = bool(registration and registration["provider_subject"] == "shared-personal-wechat")
        router = self._shared_routers.get(weling_id)
        if router is None:
            router = SharedV0CallbackRouter(
                self.registry, "" if personal else weling_id,
                port=USER_CONFIG["personal_callback_port" if personal else "shared_v0_callback_port"],
                resync=None if personal else lambda: self.sync_client_directory(weling_id),
                personal_weling_id=weling_id if personal else None,
                personal_resync=(lambda: self.sync_client_directory(weling_id)) if personal else None,
            )
            self._shared_routers[weling_id] = router
        return router

    @staticmethod
    def _normalized_weling_endpoint(endpoint: str) -> str:
        parsed = urllib.parse.urlparse(str(endpoint or "").strip())
        if not parsed.scheme or not parsed.hostname or not parsed.port:
            return str(endpoint or "").strip().rstrip("/")
        path = (parsed.path or "/").rstrip("/") or "/"
        return f"{parsed.scheme.lower()}://{parsed.hostname.lower()}:{parsed.port}{path}"

    def repair_shared_endpoint_bindings(self, binding_id: str) -> dict:
        """Merge legacy bindings that point at the same physical V0 endpoint."""
        account = self._account(binding_id)
        if account["channel"] == "personal":
            return {"repaired": False, "weling_id": account["weling_id"],
                    "binding_count": sum(item["weling_id"] == account["weling_id"] for item in self.list_accounts()),
                    "backup_path": None}
        endpoint_key = self._normalized_weling_endpoint(account["endpoint"])
        candidates = [
            item for item in self.list_accounts()
            if self._normalized_weling_endpoint(item["endpoint"]) == endpoint_key
            and item["channel"] == account["channel"]
        ]
        weling_ids = {str(item["weling_id"]) for item in candidates}
        if len(candidates) < 2:
            return {
                "repaired": False,
                "weling_id": account["weling_id"],
                "binding_count": len(candidates),
                "backup_path": None,
            }

        markers_missing = any(
            not (Path(item["base_dir"]) / "shared-v0.json").is_file()
            for item in candidates
        )
        if len(weling_ids) == 1:
            if markers_missing:
                for item in candidates:
                    marker = Path(item["base_dir"]) / "shared-v0.json"
                    marker.write_text(json.dumps({
                        "endpoint": account["endpoint"],
                        "client_id": str(item["client_id"]),
                        "weling_user_id": str(item.get("weling_user_id") or ""),
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
                    self._write_runtime_client(item["binding_id"])
            return {
                "repaired": markers_missing,
                "weling_id": account["weling_id"],
                "binding_count": len(candidates),
                "backup_path": None,
            }

        client_owners = {}
        identity_owners = {}
        for item in candidates:
            client_id = str(item["client_id"])
            if client_id in client_owners:
                raise RuntimeError(
                    f"同一微灵 endpoint 中 Client ID {client_id} 被多个账号占用，请先修正绑定"
                )
            client_owners[client_id] = item["binding_id"]
            identity = str(item.get("weling_user_id") or "").strip()
            if identity and identity in identity_owners:
                raise RuntimeError("同一企微账号被多个 binding 重复绑定，请先修正账号关系")
            if identity:
                identity_owners[identity] = item["binding_id"]

        marked = [
            item for item in candidates
            if (Path(item["base_dir"]) / "shared-v0.json").is_file()
        ]
        canonical = sorted(marked or candidates, key=lambda item: str(item["binding_id"]))[0]
        canonical_weling_id = str(canonical["weling_id"])
        source_weling_ids = sorted(weling_ids - {canonical_weling_id})

        backup_path = self.registry_path.with_name(
            f"{self.registry_path.name}.before-shared-v0-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.bak"
        )
        with closing(sqlite3.connect(self.registry_path)) as source, \
             closing(sqlite3.connect(backup_path)) as target:
            source.backup(target)

        try:
            with self.registry.connect() as connection:
                for source_weling_id in source_weling_ids:
                    moved = connection.execute(
                        "SELECT binding_id FROM bindings WHERE weling_id=?",
                        (source_weling_id,),
                    ).fetchall()
                    connection.execute(
                        "UPDATE validations SET weling_id=? WHERE weling_id=?",
                        (canonical_weling_id, source_weling_id),
                    )
                    connection.execute(
                        "UPDATE unrouted_callbacks SET weling_id=? WHERE weling_id=?",
                        (canonical_weling_id, source_weling_id),
                    )
                    connection.execute(
                        "UPDATE bindings SET weling_id=?,version=version+1,updated_at=unixepoch() WHERE weling_id=?",
                        (canonical_weling_id, source_weling_id),
                    )
                    connection.execute(
                        "DELETE FROM weling_instances WHERE weling_id=?",
                        (source_weling_id,),
                    )
                    for row in moved:
                        self.registry._audit(
                            connection, row[0], None, "binding.shared_v0_repair", "success",
                            "legacy endpoint binding moved into shared V0 routing domain",
                        )
        except Exception:
            # Keep the pre-migration backup available for manual recovery.
            raise

        for item in candidates:
            marker = Path(item["base_dir"]) / "shared-v0.json"
            marker.write_text(json.dumps({
                "endpoint": account["endpoint"],
                "client_id": str(item["client_id"]),
                "weling_user_id": str(item.get("weling_user_id") or ""),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            self._write_runtime_client(item["binding_id"])

        for source_weling_id in source_weling_ids:
            stale_router = self._shared_routers.pop(source_weling_id, None)
            if stale_router is not None:
                stale_router.stop()
        return {
            "repaired": True,
            "weling_id": canonical_weling_id,
            "binding_count": len(candidates),
            "backup_path": str(backup_path),
        }

    def _weling_rows(self, weling_id: str | None = None) -> list[dict]:
        with self.registry.connect() as connection:
            connection.row_factory = sqlite3.Row
            if weling_id:
                rows = connection.execute(
                    "SELECT * FROM weling_instances WHERE weling_id=?", (str(weling_id),)
                ).fetchall()
            else:
                rows = connection.execute("SELECT * FROM weling_instances").fetchall()
        return [dict(row) for row in rows]

    def _write_runtime_client(self, binding_id: str) -> Path | None:
        """Publish the current Client ID where a running SCRM can re-read it.

        SCRM receives ``SCRM_CLIENT_ID`` once at startup, so a Client ID that
        drifts while SCRM runs would otherwise require a restart.  The file is
        read per call by the SCRM process, which makes the repair hot.
        """
        account = next((row for row in self.list_accounts() if row["binding_id"] == binding_id), None)
        if not account:
            return None
        path = Path(account["base_dir"]) / USER_CONFIG["runtime_client_file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        online = str(account["client_id"]).isdigit() and int(account["client_id"]) > 0
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        temporary.write_text(json.dumps({
            "client_id": str(account["client_id"]) if online else "0",
            "online": online,
            "weling_user_id": str(account.get("weling_user_id") or ""),
            "binding_id": binding_id,
            "feishu_name": str(account.get("feishu_name") or ""),
            "feishu_open_id": str(account.get("feishu_open_id") or ""),
            "updated_at": int(time.time()),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
        return path

    def client_directory(self, weling_id: str) -> list[dict]:
        rows = self._weling_rows(weling_id)
        if not rows:
            raise ValueError("共享 V0 记录不存在")
        if rows[0]["provider_subject"] == "shared-personal-wechat":
            return PersonalWeChatClient(rows[0]["endpoint"]).online_clients()
        return self.probe_directory(
            rows[0]["endpoint"], max_client_id=USER_CONFIG["weling_client_probe_limit"],
        )

    def sync_client_directory(self, weling_id: str | None = None) -> dict:
        """Re-resolve every binding's Client ID from the live V0 directory."""
        report = {"synced": [], "errors": [], "directory": {}}
        for weling in self._weling_rows(weling_id):
            try:
                directory = self.client_directory(weling["weling_id"])
            except (WelingDirectoryError, PersonalWeChatError) as exc:
                report["errors"].append({"weling_id": weling["weling_id"], "error": str(exc)})
                continue
            result = self._sync_live_directory(weling["weling_id"], directory)
            report["directory"][weling["weling_id"]] = directory
            report["synced"].append({"weling_id": weling["weling_id"], **result})
        return report

    def _sync_live_directory(self, weling_id: str, directory: list[dict]) -> dict:
        result = self.registry.sync_client_ids(weling_id, directory)
        if not result["conflicts"]:
            for item in result["updated"] + result["unchanged"]:
                self._write_runtime_client(item["binding_id"])
        return result

    def adopt_client_identity(self, binding_id: str, *, client_id: str | None = None) -> dict:
        """Learn the stable ``user_id`` behind a binding's current Client ID."""
        account = self._account(binding_id)
        directory = self.client_directory(account["weling_id"])
        wanted = str(client_id or account["client_id"])
        entry = next((item for item in directory if item["client_id"] == wanted), None)
        if entry is None:
            raise ValueError(
                f"V0 当前没有 Client {wanted} 的已登录企微账号。当前状态：{describe_directory(directory)}"
            )
        self.registry.set_binding_identity(
            binding_id, entry["user_id"], username=entry["username"],
            actor_id=account["principal_id"],
        )
        self.sync_client_directory(account["weling_id"])
        return {"binding_id": binding_id, **entry}

    # ------------------------------------------------------------ V0 callback
    def shared_callback_url(self) -> str:
        """Return the shared router URL whenever any shared binding exists."""
        router_port = int(USER_CONFIG["shared_v0_callback_port"])
        has_shared_binding = any(
            (Path(account["base_dir"]) / "shared-v0.json").is_file()
            for account in self.list_accounts()
        )
        router_listening = not self._port_is_available(router_port)
        callback_port = (
            router_port
            if has_shared_binding or router_listening
            else int(USER_CONFIG["default_scrm_port"])
        )
        return f"http://127.0.0.1:{callback_port}/wecom"

    def _weling_config_paths(self) -> list[Path]:
        candidates = [self.install_dir / USER_CONFIG["weling_template_dir"] / "config.ini"]
        candidates.extend(
            Path(account["base_dir"]) / "weiling" / "config.ini"
            for account in self.list_accounts()
        )
        result = []
        seen = set()
        for path in candidates:
            resolved = path.resolve()
            if resolved not in seen and resolved.is_file():
                seen.add(resolved)
                result.append(resolved)
        return result

    @staticmethod
    def _read_callback_url(config_path: Path) -> str:
        try:
            text = config_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        for line in text.splitlines():
            if line.strip().lower().startswith("callbackurl"):
                return line.split("=", 1)[-1].strip()
        return ""

    def converge_shared_callback(self) -> dict:
        """Point V0 at a live router, or fall back to the local SCRM port.

        The packaged V0 ships ``CallbackUrl=http://127.0.0.1:18080/wecom``,
        which bypasses the router and delivers every account's messages to
        whichever SCRM happens to own 18080.  Rewriting the file removes the
        manual step that kept re-introducing the fault; V0 reads it at
        startup, so a mismatch also reports that a restart is required.
        """
        expected = self.shared_callback_url()
        results = []
        for config_path in self._weling_config_paths():
            previous = self._read_callback_url(config_path)
            if previous == expected:
                results.append({"path": str(config_path), "previous": previous, "changed": False})
                continue
            text = config_path.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()
            replaced = False
            for index, line in enumerate(lines):
                if line.strip().lower().startswith("callbackurl"):
                    lines[index] = f"CallbackUrl={expected}"
                    replaced = True
            if not replaced:
                lines.append(f"CallbackUrl={expected}")
            try:
                config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except OSError as exc:
                # The install directory can be read-only for this user.  A
                # failed rewrite must stay visible instead of aborting startup.
                results.append({
                    "path": str(config_path), "previous": previous, "changed": False,
                    "error": f"无法写入（{exc}），请手动把 CallbackUrl 改为 {expected}",
                })
                continue
            written = self._read_callback_url(config_path)
            if written != expected:
                raise RuntimeError(f"回调地址写入失败：{config_path}")
            results.append({"path": str(config_path), "previous": previous, "changed": True})
        return {
            "callback_url": expected,
            "files": results,
            "errors": [item["error"] for item in results if item.get("error")],
            "restart_required": any(item["changed"] for item in results),
            "note": (
                "已把共享 V0 的 CallbackUrl 校正为 " + expected +
                "。共享账号必须保持 Launcher 和共享路由器在线。"
                "若刚刚发生改写，请重启 V0 后再测试。"
            ),
        }

    def activate_shared_routes(self) -> dict:
        """Repair legacy shared bindings and restore the callback router."""
        accounts = self.list_accounts()
        groups = {}
        for account in accounts:
            key = (account["channel"], self._normalized_weling_endpoint(account["endpoint"]))
            groups.setdefault(key, []).append(account)
        candidates = [
            group for group in groups.values()
            if len(group) > 1 or any(
                (Path(item["base_dir"]) / "shared-v0.json").is_file()
                for item in group
            )
        ]
        repairs = []
        routes = []
        for group in candidates:
            repair = self.repair_shared_endpoint_bindings(group[0]["binding_id"])
            repairs.append(repair)
            refreshed = self._account(group[0]["binding_id"])
            routes.append(self.shared_router(refreshed["weling_id"]).start())
        callback = self.converge_shared_callback() if routes else None
        return {"repairs": repairs, "routes": routes, "callback": callback}

    def diagnose(self) -> dict:
        """One-shot readout of everything that broke the shared链路 before."""
        accounts = self.list_accounts()
        report = {
            "callback_url": self.shared_callback_url(),
            "callback_files": [
                {"path": str(path), "callback_url": self._read_callback_url(path)}
                for path in self._weling_config_paths()
            ],
            "router_listening": not self._port_is_available(USER_CONFIG["shared_v0_callback_port"]),
            "accounts": [],
            "directory": {},
            "unrouted": self.registry.list_unrouted_callbacks(limit=10),
        }
        for weling in self._weling_rows():
            try:
                report["directory"][weling["weling_id"]] = self.probe_directory(
                    weling["endpoint"], max_client_id=USER_CONFIG["weling_client_probe_limit"],
                )
            except WelingDirectoryError as exc:
                report["directory"][weling["weling_id"]] = {"error": str(exc)}
        for account in accounts:
            directory = report["directory"].get(account["weling_id"])
            live = None
            if isinstance(directory, list):
                live = next(
                    (item for item in directory
                     if item["user_id"] == str(account.get("weling_user_id") or "")),
                    None,
                )
            report["accounts"].append({
                "display_name": account["display_name"],
                "account_id": account["account_id"],
                "weling_user_id": account.get("weling_user_id") or "",
                "client_id": account["client_id"],
                "live_client_id": (live or {}).get("client_id", ""),
                "client_id_matches": bool(live and live["client_id"] == str(account["client_id"])),
                "identity_bound": bool(account.get("weling_user_id")),
                "scrm_url": account["scrm_url"],
                "running": account["running"],
            })
        return report

    def list_accounts(self) -> list[dict]:
        with self.registry.connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT b.binding_id, b.tenant_id, t.display_name, b.account_id,
                       b.client_id, b.weling_user_id, b.feishu_name, b.feishu_open_id, b.state, s.instance_id, s.listen_host,
                       s.listen_port, s.base_dir, w.weling_id, w.endpoint, w.provider_subject,
                       (SELECT principal_id FROM principals p
                        WHERE p.tenant_id=b.tenant_id
                          AND p.role IN ('tenant_admin','platform_operator')
                        ORDER BY p.created_at LIMIT 1) AS principal_id
                FROM bindings b
                JOIN tenants t ON t.tenant_id=b.tenant_id
                JOIN scrm_instances s ON s.instance_id=b.instance_id
                JOIN weling_instances w ON w.weling_id=b.weling_id
                ORDER BY t.display_name, b.created_at
                """
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["channel"] = "personal" if item.pop("provider_subject") == "shared-personal-wechat" else "wecom"
            try:
                target = HandoffTargetStore(Path(item["base_dir"])).read()
                if target is not None:
                    item["feishu_name"] = target["mention_name"]
                    item["feishu_open_id"] = target["mention_open_id"]
                    item["feishu_notification_chat_id"] = target["chat_id"]
            except HandoffSettingsError:
                item["feishu_notification_error"] = "通知配置异常，请在工作台重新保存"
            health = self.runtime.processes.health(item["instance_id"])
            shared_instance = (Path(item["base_dir"]) / "shared-v0.json").is_file()
            untracked_listener = (
                shared_instance
                and not health["healthy"]
                and self._endpoint_is_listening(
                    f"http://127.0.0.1:{int(item['listen_port'])}"
                )
            )
            # A lost PID file must not let Launcher exit while a shared SCRM
            # is still receiving through the router hosted by this process.
            item["running"] = health["healthy"] or untracked_listener
            item["runtime_state_untracked"] = untracked_listener
            item["scrm_url"] = self._access_url(item["listen_host"], item["listen_port"])
            item["scrm_lan_url"] = item["scrm_url"]
            item["weling_dir"] = str(Path(item["base_dir"]) / "weiling")
            result.append(item)
        return result

    def provision_account(
        self, *, display_name: str, account_id: str, client_id: str,
        scrm_port: int, weling_port: int, weling_tcp_port: int, weling_websocket_port: int,
        feishu_name: str = "", feishu_open_id: str = "",
    ) -> dict:
        display_name = str(display_name).strip()
        account_id = str(account_id).strip()
        client_id = str(client_id).strip()
        if not all((display_name, account_id, client_id)):
            raise ValueError("账户名称、account_id 和 client_id 均不能为空")
        if (
            account_id in {".", ".."}
            or account_id.endswith(".")
            or any(character in account_id for character in '<>:"/\\|?*')
            or any(ord(character) < 32 for character in account_id)
        ):
            raise ValueError("account_id 包含不能用于本机实例目录的字符")
        try:
            parsed_client_id = int(client_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("微灵 Client ID 必须是正整数") from exc
        if parsed_client_id < 1:
            raise ValueError("微灵 Client ID 必须是正整数")
        ports = (int(scrm_port), int(weling_port), int(weling_tcp_port), int(weling_websocket_port))
        if any(port < 1 or port > 65535 for port in ports) or len(set(ports)) != 4:
            raise ValueError("SCRM 与微灵 HTTP、TCP、WebSocket 必须是四个不同的有效端口")
        if not 1000 <= int(weling_websocket_port) <= 9999:
            raise ValueError("微灵 WebSocket 端口必须是四位数")
        used_ports = self._registered_ports()
        if any(port in used_ports for port in ports):
            raise ValueError("端口已被其他账户 binding 使用")
        for port in ports:
            if not self._port_is_available(port):
                raise ValueError(f"端口 {port} 已被本机其他程序占用")
        self._weling_patch(int(weling_websocket_port))
        tenant_id = "local-" + account_id
        base_dir = (self.allowed_root / tenant_id / f"scrm-{int(scrm_port)}").resolve()
        if self.allowed_root not in base_dir.parents:
            raise ValueError("账户实例目录必须位于多账户数据目录内")
        if base_dir.exists():
            raise ValueError(f"账户实例目录已存在：{base_dir}")
        with self.registry.connect() as connection:
            if connection.execute("SELECT 1 FROM bindings WHERE account_id=?", (account_id,)).fetchone():
                raise ValueError("account_id 已绑定到其他账户")
        created = {
            "tenant": False, "base_dir": False, "instance_id": None,
            "weling_id": None, "binding_id": None,
        }
        try:
            tenant = self.registry.register_tenant(tenant_id, display_name)
            created["tenant"] = True
            principal = self.registry.register_principal(tenant["tenant_id"], "tenant_admin")
            base_dir.mkdir(parents=True, exist_ok=False)
            created["base_dir"] = True
            scrm = self.registry.register_scrm(
                tenant_id, base_dir=base_dir, db_path=base_dir / "customer_service.db",
                listen_host=USER_CONFIG["scrm_listen_host"], listen_port=int(scrm_port),
            )
            created["instance_id"] = scrm["instance_id"]
            endpoint = f"http://127.0.0.1:{int(weling_port)}/api/client/ExecCommand"
            weling = self.registry.register_weling(
                "local-weling-" + account_id, endpoint=endpoint,
                credential_ref="local-windows-session",
            )
            created["weling_id"] = weling["weling_id"]
            validation = self.registry.validate(
                instance_id=scrm["instance_id"], weling_id=weling["weling_id"],
                tenant_id=tenant_id, validation_key=f"{tenant_id}:{scrm_port}:{weling_port}",
            )
            if not validation.passed:
                raise ValueError("账户实例校验失败：" + ", ".join(k for k, ok in validation.checks.items() if not ok))
            binding = self.registry.bind(
                tenant_id=tenant_id, instance_id=scrm["instance_id"], weling_id=weling["weling_id"],
                account_id=account_id, client_id=str(parsed_client_id), validation=validation,
                actor_id=principal["principal_id"], feishu_name=feishu_name, feishu_open_id=feishu_open_id,
            )
            created["binding_id"] = binding["binding_id"]
            self._copy_weling_instance(
                base_dir, int(weling_port), int(weling_tcp_port),
                int(weling_websocket_port), int(scrm_port),
            )
            return binding
        except Exception:
            self._rollback_provision(tenant_id, base_dir, created)
            raise

    def _initialize_personal_config(self, base_dir: Path, identity: str) -> None:
        """Seed a new personal workbench with only public installation defaults."""
        config = {}
        defaults = self.install_dir / "customer_service_config.packaged.json"
        if defaults.is_file():
            packaged = json.loads(defaults.read_text(encoding="utf-8-sig"))
            for key in ("ai_runtime_url", "ai_runtime_timeout_seconds", "auth_enabled",
                        "auth_server_url", "auth_public_key"):
                if key in packaged:
                    config[key] = packaged[key]
        config.update(
            messaging_channel="personal", self_user_id=identity,
            personal_wechat_account_wxid=identity, auto_reply_enabled=True,
            ai_reply_enabled=True, manual_review_before_send=True, send_mode="dry_run",
            proactive_contacts_enabled=False, proactive_action_dry_run=True,
            high_intent_auto_execute=False, high_intent_pipeline_paused=True,
            high_intent_contact_dispatch_enabled=False, smart_pick_rollout_enabled=False,
            smart_pick_clarification_enabled=False, smart_pick_notification_enabled=False,
            smart_pick_delivery_mode="manual", feishu_handoff_enabled=False,
        )
        (base_dir / "customer_service_config.json").write_text(
            json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8",
        )

    def provision_shared_account(
        self, *, display_name: str, account_id: str, client_id: str,
        scrm_port: int, weling_endpoint: str, feishu_name: str = "", feishu_open_id: str = "",
        weling_subject: str = "shared-local-v0",
        weling_credential_ref: str = "local-windows-session",
        weling_user_id: str = "", channel: str = "wecom",
    ) -> dict:
        """Register a SCRM binding against an already-running shared V0.

        Shared mode deliberately creates no V0 copy and allocates no V0
        ports.  The endpoint is shared by multiple bindings; ``client_id``
        is the routing key used for readiness and outbound commands.  Each
        binding still receives its own SCRM directory, database and HTTP
        port.
        """
        if channel not in {"wecom", "personal"}:
            raise ValueError("不支持的消息渠道")
        if channel == "personal":
            weling_subject = "shared-personal-wechat"
        display_name, account_id, client_id = (str(value).strip() for value in (display_name, account_id, client_id))
        if not all((display_name, account_id, client_id, str(weling_endpoint).strip())):
            raise ValueError("账户名称、account_id、client_id 和 V0 endpoint 均不能为空")
        try:
            parsed_client_id = int(client_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("微灵 Client ID 必须是正整数") from exc
        if parsed_client_id < 1:
            raise ValueError("微灵 Client ID 必须是正整数")
        scrm_port = int(scrm_port)
        if not 1 <= scrm_port <= 65535 or not self._port_is_available(scrm_port):
            raise ValueError("SCRM 端口无效或已被本机其他程序占用")
        if self._endpoint_is_listening(str(weling_endpoint)) is False:
            raise ValueError("共享 V0 endpoint 当前不可连接，请先启动 V0")
        # Resolve the Client ID the operator typed into the 企微 account's
        # stable ``user_id`` immediately.  The typed number is only a pointer
        # into V0's current session list and is worthless after a re-login.
        try:
            directory = (PersonalWeChatClient(str(weling_endpoint)).online_clients()
                         if channel == "personal" else self.probe_directory(
                             str(weling_endpoint), max_client_id=USER_CONFIG["weling_client_probe_limit"],
                         ))
        except (WelingDirectoryError, PersonalWeChatError) as exc:
            raise ValueError(f"无法读取 V0 账号目录：{exc}") from exc
        identity = str(weling_user_id).strip()
        if identity:
            entry = next((item for item in directory if item["user_id"] == identity), None)
            if entry is None:
                raise ValueError(
                    f"V0 当前没有登录 user_id={identity} 的企微账号。当前状态：{describe_directory(directory)}"
                )
        else:
            entry = next((item for item in directory if item["client_id"] == str(parsed_client_id)), None)
            if entry is None:
                raise ValueError(
                    f"V0 当前没有 Client {parsed_client_id} 的已登录企微账号。"
                    f"当前状态：{describe_directory(directory)}"
                )
        parsed_client_id = int(entry["client_id"])
        identity = entry["user_id"]
        tenant_id = "local-" + account_id
        base_dir = (self.allowed_root / tenant_id / f"scrm-{scrm_port}").resolve()
        if base_dir.exists():
            raise ValueError(f"账户实例目录已存在：{base_dir}")
        with self.registry.connect() as connection:
            if connection.execute("SELECT 1 FROM bindings WHERE account_id=?", (account_id,)).fetchone():
                raise ValueError("account_id 已绑定到其他账户")
            existing = connection.execute(
                "SELECT * FROM weling_instances WHERE provider_subject=?", (weling_subject,)
            ).fetchone()
        created = {"tenant": False, "base_dir": False, "instance_id": None, "weling_id": None, "binding_id": None}
        try:
            tenant = self.registry.register_tenant(tenant_id, display_name)
            created["tenant"] = True
            principal = self.registry.register_principal(tenant_id, "tenant_admin")
            base_dir.mkdir(parents=True, exist_ok=False)
            created["base_dir"] = True
            scrm = self.registry.register_scrm(
                tenant_id, base_dir=base_dir, db_path=base_dir / "customer_service.db",
                listen_host=USER_CONFIG["scrm_listen_host"], listen_port=scrm_port,
            )
            created["instance_id"] = scrm["instance_id"]
            if existing:
                with self.registry.connect() as connection:
                    connection.row_factory = sqlite3.Row
                    weling = dict(connection.execute(
                        "SELECT * FROM weling_instances WHERE provider_subject=?", (weling_subject,)
                    ).fetchone())
                if weling["endpoint"] != str(weling_endpoint):
                    raise ValueError("共享 V0 subject 已绑定到另一个 endpoint")
            else:
                weling = self.registry.register_weling(
                    weling_subject, endpoint=str(weling_endpoint), credential_ref=weling_credential_ref,
                )
                created["weling_id"] = weling["weling_id"]
            result = self._sync_live_directory(weling["weling_id"], directory)
            if result["conflicts"]:
                raise ValueError(result["conflicts"][0]["reason"])
            validation = self.registry.validate(
                instance_id=scrm["instance_id"], weling_id=weling["weling_id"], tenant_id=tenant_id,
                validation_key=f"{tenant_id}:{scrm_port}:shared",
            )
            if not validation.passed:
                raise ValueError("账户实例校验失败：" + ", ".join(k for k, ok in validation.checks.items() if not ok))
            binding = self.registry.bind(
                tenant_id=tenant_id, instance_id=scrm["instance_id"], weling_id=weling["weling_id"],
                account_id=account_id, client_id=str(parsed_client_id), validation=validation,
                actor_id=principal["principal_id"], weling_user_id=identity,
                feishu_name=feishu_name, feishu_open_id=feishu_open_id,
            )
            created["binding_id"] = binding["binding_id"]
            (base_dir / "shared-v0.json").write_text(json.dumps({
                "endpoint": str(weling_endpoint), "client_id": str(parsed_client_id),
                "weling_user_id": identity, "username": entry["username"],
                "messaging_channel": channel,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            if channel == "personal":
                self._initialize_personal_config(base_dir, identity)
            self._write_runtime_client(binding["binding_id"])
            return binding
        except Exception:
            self._rollback_provision(tenant_id, base_dir, created)
            raise

    def _rollback_provision(self, tenant_id: str, base_dir: Path, created: dict) -> None:
        if created["tenant"]:
            with self.registry.connect() as connection:
                if created["binding_id"]:
                    connection.execute("DELETE FROM instance_tasks WHERE binding_id=?", (created["binding_id"],))
                    connection.execute("DELETE FROM audit_events WHERE binding_id=?", (created["binding_id"],))
                    connection.execute("DELETE FROM bindings WHERE binding_id=?", (created["binding_id"],))
                if created["instance_id"]:
                    connection.execute("DELETE FROM validations WHERE instance_id=?", (created["instance_id"],))
                connection.execute("DELETE FROM principals WHERE tenant_id=?", (tenant_id,))
                if created["weling_id"]:
                    connection.execute("DELETE FROM weling_instances WHERE weling_id=?", (created["weling_id"],))
                if created["instance_id"]:
                    connection.execute("DELETE FROM scrm_instances WHERE instance_id=?", (created["instance_id"],))
                connection.execute("DELETE FROM tenants WHERE tenant_id=?", (tenant_id,))
        if created["base_dir"] and base_dir.exists():
            shutil.rmtree(base_dir, ignore_errors=True)

    def _weling_patch(self, weling_websocket_port: int) -> tuple[bytes, bytes]:
        executable = self._weling_template_dir() / "Weiling.exe"
        if not executable.is_file():
            raise FileNotFoundError(f"微灵模板不存在：{executable}")
        config_path = executable.parent / "config.ini"
        if (executable.parent / "dll").is_dir() and config_path.is_file() and re.search(
            r"(?im)^WeComVersion\s*=", config_path.read_text(encoding="utf-8-sig")
        ):
            raise ValueError("新版微灵请使用共享模式：先启动微灵，再从已登录企微账号添加账户；不支持旧版独立进程端口隔离")
        executable_bytes = executable.read_bytes()
        replacement = f"http://*:{weling_websocket_port}/message/".encode("utf-16-le")
        candidates = (
            "http://*:9067/message/".encode("utf-16-le"),
            "http://*:8061/message/".encode("utf-16-le"),
        )
        marker = next((value for value in candidates if executable_bytes.count(value) == 1), None)
        if marker is None or len(marker) != len(replacement):
            raise ValueError("微灵 WebSocket 固定端口无法安全隔离")
        return marker, replacement

    def _copy_weling_instance(
        self, base_dir: Path, weling_port: int, weling_tcp_port: int,
        weling_websocket_port: int, scrm_port: int,
    ) -> Path:
        source = self._weling_template_dir()
        target = Path(base_dir) / "weiling"
        executable = source / "Weiling.exe"
        if not executable.is_file():
            raise FileNotFoundError(f"微灵模板不存在：{executable}")
        shutil.copytree(source, target, dirs_exist_ok=False)
        target_executable = target / "Weiling.exe"
        executable_bytes = target_executable.read_bytes()
        marker, replacement = self._weling_patch(weling_websocket_port)
        target_executable.write_bytes(executable_bytes.replace(marker, replacement, 1))
        config_path = target / "config.ini"
        config_path.write_text(
            "# WeComServer配置文件\n"
            "# 由 AI-SCRM 多账户管理器生成，请勿与其他账户共用目录\n\n"
            f"Port={weling_port}\n"
            f"CallbackUrl=http://127.0.0.1:{scrm_port}/wecom\n"
            f"TcpPort={weling_tcp_port}\n",
            encoding="utf-8",
        )
        (target / "instance.json").write_text(json.dumps({
            "http_port": weling_port,
            "tcp_port": weling_tcp_port,
            "websocket_port": weling_websocket_port,
            "callback_port": scrm_port,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        return target_executable

    def _weling_template_dir(self) -> Path:
        """Locate the bundled Weiling template in source and packaged layouts."""
        candidates = (
            self.install_dir / USER_CONFIG["weling_template_dir"],
            self.install_dir.parent / "AI-SCRM-1.0.56-侠客汇小二迁移包" / "程序" / "weiling",
        )
        for candidate in candidates:
            if (candidate / "Weiling.exe").is_file():
                return candidate
        raise FileNotFoundError("未找到微灵模板，请将 weiling\\Weiling.exe 放在 SCRM 程序目录下")

    def _account(self, binding_id: str) -> dict:
        account = next((row for row in self.list_accounts() if row["binding_id"] == binding_id), None)
        if not account or not account.get("principal_id"):
            raise ValueError("账户 binding 或管理员身份不存在")
        return account

    def _feishu_settings(self) -> tuple[str, str, str]:
        """Load Feishu app credentials without putting the secret in config."""
        config_candidates = (
            self.data_root / "customer_service_config.json",
            self.install_dir / "customer_service_config.json",
            self.install_dir.parent / ".local-sandbox" / "scrm" / "customer_service_config.json",
            Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "customer_service_config.packaged.json",
        )
        app_id = os.environ.get(USER_CONFIG["feishu_app_id_env"], "").strip()
        app_secret = os.environ.get(USER_CONFIG["feishu_app_secret_env"], "").strip()
        app_secret = app_secret or os.environ.get("FEISHU_HANDOFF_APP_SECRET", "").strip()
        app_secret = app_secret or os.environ.get("FEISHU_APP_SECRET", "").strip()
        app_secret = app_secret or LocalSecretStore(
            self.data_root / "feishu_handoff_secrets.bin", env_file=self.install_dir / ".env",
        ).get("feishu_handoff_app_secret")
        chat_id = os.environ.get("SCRM_FEISHU_HANDOFF_CHAT_ID", "").strip()
        settings_path = self.data_root / "feishu_settings.json"
        try:
            saved_settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            saved_settings = {}
        if not app_id:
            app_id = str(saved_settings.get("app_id") or "").strip()
        if not chat_id:
            chat_id = str(saved_settings.get("chat_id") or "").strip()
        for config_path in config_candidates:
            if not config_path.is_file():
                continue
            try:
                config = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not app_id:
                app_id = str(config.get("feishu_handoff_app_id") or "").strip()
            if not chat_id:
                chat_id = str(config.get("feishu_handoff_chat_id") or "").strip()
            if app_id and chat_id:
                break
        secret_paths = (
            self.data_root / "feishu_handoff_secrets.bin",
            self.install_dir / "feishu_handoff_secrets.bin",
            self.install_dir.parent / ".local-sandbox" / "scrm" / "feishu_handoff_secrets.bin",
        )
        for secret_path in secret_paths:
            if not secret_path.is_file():
                continue
            try:
                app_secret = app_secret or LocalSecretStore(secret_path).get("feishu_handoff_app_secret")
            except LocalSecretError:
                continue
            if app_secret:
                break
        return app_id, app_secret, chat_id

    def configure_feishu_credentials(self, app_id: str, app_secret: str, chat_id: str) -> None:
        app_id, app_secret, chat_id = (str(value or "").strip() for value in (app_id, app_secret, chat_id))
        if not app_id or not app_secret or not chat_id:
            raise ValueError("飞书 App ID、App Secret 和通知群会话 ID 都不能为空")
        settings_path = self.data_root / "feishu_settings.json"
        settings_path.write_text(
            json.dumps({"app_id": app_id, "chat_id": chat_id}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        LocalSecretStore(self.data_root / "feishu_handoff_secrets.bin").update(
            {"feishu_handoff_app_secret": app_secret}
        )

    def _feishu_credentials(self) -> tuple[str, str]:
        app_id, app_secret, _chat_id = self._feishu_settings()
        return app_id, app_secret

    @staticmethod
    def _matching_feishu_members(client: FeishuBaseClient, chat_id: str, name: str) -> list[dict]:
        matches = []
        page_token = ""
        while True:
            query = {"member_id_type": "open_id", "page_size": "100"}
            if page_token:
                query["page_token"] = page_token
            path = (
                f"/im/v1/chats/{urllib.parse.quote(chat_id, safe='')}/members?"
                + urllib.parse.urlencode(query)
            )
            payload = client.request("GET", path)
            data = payload.get("data") or {}
            for item in data.get("items") or []:
                member_name = str(item.get("name") or "").strip()
                member_id = str(item.get("member_id") or "").strip()
                if member_name == name and member_id.startswith("ou_"):
                    matches.append({"name": member_name, "open_id": member_id})
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token") or "").strip()
            if not page_token:
                break
        return matches

    def account_notification_chat(self, account: dict) -> str:
        """Read the same per-instance notification group as the workbench."""
        target = HandoffTargetStore(Path(account["base_dir"])).read()
        if target is not None:
            return target["chat_id"]
        config_path = Path(account["base_dir"]) / "customer_service_config.json"
        if config_path.is_file():
            config = json.loads(config_path.read_text(encoding="utf-8"))
            if config.get("feishu_handoff_chat_id"):
                return str(config["feishu_handoff_chat_id"])
        return self._feishu_settings()[2]

    def resolve_feishu_name(self, name: str, *, chat_id: str | None = None) -> tuple[str, str]:
        """Resolve one exact Feishu contact using the configured app."""
        name = str(name or "").strip()
        app_id, app_secret, default_chat_id = self._feishu_settings()
        chat_id = default_chat_id if chat_id is None else chat_id
        if not name or not app_id or not app_secret:
            return "", "飞书应用凭据未配置，请检查飞书 App ID 和本机安全凭据"
        try:
            client = FeishuBaseClient(app_id, app_secret, timeout_seconds=10)
            if chat_id:
                matches = self._matching_feishu_members(client, chat_id, name)
            else:
                payload = client.request(
                    "POST", "/contact/v3/users/search?user_id_type=open_id",
                    {"query": name, "page_size": 50},
                )
                items = (payload.get("data") or {}).get("items") or []
                matches = [
                    {"name": item.get("name"), "open_id": item.get("open_id")}
                    for item in items
                    if str(item.get("name") or "").strip() == name and item.get("open_id")
                ]
            if len(matches) == 1:
                return str(matches[0]["open_id"]), ""
            if not matches:
                location = "通知群成员" if chat_id else "飞书通讯录"
                return "", f"{location}中没有找到姓名完全一致的用户"
            return "", f"飞书姓名匹配到 {len(matches)} 个群成员，无法自动确定"
        except HighIntentAdapterError as exc:
            return "", str(exc)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return "", f"飞书通讯录暂时无法查询：{exc}"

    def resolve_account_feishu(self, binding_id: str) -> dict:
        account = self._account(binding_id)
        name = str(account.get("feishu_name") or "").strip()
        if not name:
            raise ValueError("当前账户还没有填写飞书姓名")
        open_id, reason = self.resolve_feishu_name(name, chat_id=self.account_notification_chat(account))
        if not open_id:
            raise ValueError(reason)
        self.registry.set_feishu_identity(
            binding_id, feishu_name=name, feishu_open_id=open_id,
            actor_id=account["principal_id"],
        )
        store = HandoffTargetStore(Path(account["base_dir"]))
        target = store.read()
        if target is not None:
            store.save({**target, "mention_name": name, "mention_open_id": open_id})
        self._write_runtime_client(binding_id)
        return self._account(binding_id)

    def update_account(
        self, binding_id: str, *, display_name: str, client_id: str,
        weling_user_id: str | None = None, feishu_name: str | None = None,
        feishu_open_id: str | None = None,
    ) -> dict:
        """Update account metadata without moving its directory or database.

        ``client_id`` stays editable for the manual recovery path, but the
        binding key is ``weling_user_id``; when it is supplied the Client ID
        is re-resolved from the live V0 directory instead of trusted.
        """
        account = self._account(binding_id)
        if account["channel"] == "personal":
            if weling_user_id is not None and str(weling_user_id).strip() != account.get("weling_user_id"):
                raise ValueError("个人微信工作台不能改绑其他账号，请新建独立工作台")
            if str(client_id).strip() != str(account["client_id"]):
                raise ValueError("个人微信 Client ID 请使用同步账号更新")
        if feishu_name is not None or feishu_open_id is not None:
            self.registry.set_feishu_identity(
                binding_id,
                feishu_name=feishu_name if feishu_name is not None else account.get("feishu_name"),
                feishu_open_id=feishu_open_id if feishu_open_id is not None else account.get("feishu_open_id"),
                actor_id=account["principal_id"],
            )
            store = HandoffTargetStore(Path(account["base_dir"]))
            target = store.read()
            if target is not None:
                store.save({**target,
                            "mention_name": feishu_name if feishu_name is not None else account.get("feishu_name"),
                            "mention_open_id": feishu_open_id if feishu_open_id is not None else account.get("feishu_open_id")})
            account = self._account(binding_id)
        display_name, client_id = str(display_name).strip(), str(client_id).strip()
        if not display_name:
            raise ValueError("账户名称不能为空")
        if weling_user_id is not None and str(weling_user_id).strip():
            with self.registry.connect() as connection:
                connection.execute(
                    "UPDATE tenants SET display_name=? WHERE tenant_id=?",
                    (display_name, account["tenant_id"]),
                )
            self.registry.set_binding_identity(
                binding_id, str(weling_user_id).strip(), actor_id=account["principal_id"],
            )
            self.sync_client_directory(account["weling_id"])
            return self._account(binding_id)
        try:
            parsed_client_id = int(client_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("V0 Client ID 必须是正整数") from exc
        if parsed_client_id < 1:
            raise ValueError("V0 Client ID 必须是正整数")
        if self.runtime.processes.health(account["instance_id"])["alive"]:
            raise ValueError("请先停止该账户的 SCRM，再修改 Client ID")
        try:
            with self.registry.connect() as connection:
                connection.execute(
                    "UPDATE tenants SET display_name=? WHERE tenant_id=?",
                    (display_name, account["tenant_id"]),
                )
                connection.execute(
                    "UPDATE bindings SET client_id=?,version=version+1,updated_at=unixepoch() WHERE binding_id=?",
                    (str(parsed_client_id), binding_id),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("这个 V0 Client ID 已绑定到同一共享 V0 的其他账户") from exc
        marker = Path(account["base_dir"]) / "shared-v0.json"
        if marker.is_file():
            settings = json.loads(marker.read_text(encoding="utf-8"))
            settings["client_id"] = str(parsed_client_id)
            marker.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        self._write_runtime_client(binding_id)
        return self._account(binding_id)

    def delete_account(self, binding_id: str) -> dict:
        """Permanently remove one binding and all of its local instance data."""
        account = self._account(binding_id)
        continuity_path = self.registry_path.parent / "channel-continuity.db"
        if continuity_path.exists():
            with closing(sqlite3.connect(continuity_path)) as connection:
                if connection.execute("SELECT 1 FROM endpoints WHERE binding_id=? LIMIT 1", (binding_id,)).fetchone():
                    raise ValueError("该账号包含跨渠道接续记录，不能删除原始数据")
        self.stop(binding_id)
        base_dir = Path(account["base_dir"]).resolve()
        if self.allowed_root not in base_dir.parents or base_dir == self.allowed_root:
            raise ValueError("拒绝删除多账户数据目录之外的路径")
        quarantine = base_dir.with_name(f".{base_dir.name}.deleting-{uuid.uuid4().hex}")
        moved = False
        if base_dir.exists():
            try:
                self._rename_with_retry(base_dir, quarantine)
            except (PermissionError, OSError) as exc:
                raise RuntimeError(
                    "该账户的 V0/SCRM 进程仍在占用本地目录，暂未删除账户。"
                    "请关闭该账户的 V0 和 SCRM 后重试。"
                ) from exc
            moved = True
        try:
            result = self.registry.delete_binding(
                binding_id, account["principal_id"], purge_resources=True,
            )
            remaining = bool(result["purged"]["weling_id"] is None)
        except Exception:
            if moved and quarantine.exists() and not base_dir.exists():
                quarantine.rename(base_dir)
            raise
        cleanup_pending = None
        if moved and not self._remove_tree_with_retry(quarantine):
            cleanup_pending = str(quarantine)
        if result["purged"]["weling_id"]:
            router = self._shared_routers.pop(account["weling_id"], None)
            if router is not None:
                router.stop()
        return {
            "deleted": True,
            "binding_id": binding_id,
            "account_id": account["account_id"],
            "data_deleted": not cleanup_pending,
            "cleanup_pending": cleanup_pending,
            "shared_weling_preserved": remaining,
        }

    def start_weling(self, binding_id: str) -> dict:
        self.repair_shared_endpoint_bindings(binding_id)
        account = self._account(binding_id)
        if account["channel"] == "personal":
            sync = self.sync_client_directory(account["weling_id"])
            if sync["errors"] or any(item["conflicts"] for item in sync["synced"]):
                raise ValueError("个人微信账号目录不可用或有冲突")
            route = self.shared_router(account["weling_id"]).start()
            return {"binding_id": binding_id, "shared": True, "client_sync": sync,
                    "callback_url": f"http://{route['host']}:{route['port']}/personal-wx/callback",
                    "next_step": "在微灵个人微信页填写此事件通知 URL，再打开工作台"}
        shared_marker = Path(account["base_dir"]) / "shared-v0.json"
        weling_executable = Path(account["weling_dir"]) / "Weiling.exe"
        if shared_marker.is_file():
            # Shared-V0 bindings intentionally have no local executable.
            # Keep the same two-step UX while reusing the external endpoint.
            if self._endpoint_is_listening(account["endpoint"]):
                route = self.shared_router(account["weling_id"]).start()
                callback = self.converge_shared_callback()
                sync = self.sync_client_directory(account["weling_id"])
                return {
                    "binding_id": binding_id,
                    "shared": True,
                    "callback_url": f"http://{route['host']}:{route['port']}/wecom",
                    "callback": callback,
                    "client_sync": sync,
                    "next_step": (
                        "共享 V0 已在运行，回调地址已固定为 "
                        f"http://{route['host']}:{route['port']}/wecom"
                        + ("（刚刚改写，请重启 V0 后再测试）" if callback["restart_required"] else "")
                        + "。Client ID 已按 user_id 自动同步，可直接点击启动 SCRM"
                    ),
                }
            raise RuntimeError(f"共享微灵未连接：{account['endpoint']}")
        if not weling_executable.is_file():
            raise FileNotFoundError(f"该账户的微灵实例不存在：{weling_executable}")
        state_dir = Path(account["base_dir"]) / "state"
        state_dir.mkdir(parents=True, exist_ok=True)

        # The manager can be reopened while an account's V0 is still running.
        # Recover its persisted PID instead of launching a second copy against
        # the same per-account ports.
        current = self._weling_processes.get(binding_id)
        if current is None:
            pid_path = state_dir / "weling.pid"
            try:
                persisted_pid = int(pid_path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                persisted_pid = 0
            if persisted_pid:
                try:
                    os.kill(persisted_pid, 0)
                except OSError:
                    persisted_pid = 0
                if persisted_pid and self._endpoint_is_listening(account["endpoint"]):
                    return {
                        "binding_id": binding_id,
                        "weling_pid": persisted_pid,
                        "reused": True,
                    "next_step": "V0/微灵已在运行，请连接对应企微账号，然后点击启动 SCRM",
                    }
        if current is None or current.poll() is not None:
            try:
                self._weling_processes[binding_id] = subprocess.Popen(
                    [str(weling_executable)], cwd=str(weling_executable.parent),
                    creationflags=(
                        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
                        | getattr(subprocess, "DETACHED_PROCESS", 0)
                    ),
                )
            except OSError as exc:
                # Per-account Weiling copies may require elevation even when
                # the manager itself is running unelevated.  Use the same
                # Windows UAC fallback as the packaged client instead of
                # reporting a generic startup failure.
                if os.name == "nt" and getattr(exc, "winerror", None) == 740:
                    result = ctypes.windll.shell32.ShellExecuteW(
                        None, "runas", str(weling_executable), None,
                        str(weling_executable.parent), 1,
                    )
                    if int(result) > 32:
                        self._weling_processes[binding_id] = None
                        deadline = time.monotonic() + max(
                            1.0, float(USER_CONFIG["weling_start_timeout_seconds"])
                        )
                        while time.monotonic() < deadline:
                            if self._endpoint_is_listening(account["endpoint"]):
                                return {
                                    "binding_id": binding_id,
                                    "weling_pid": 0,
                                    "elevated": True,
                                    "next_step": "V0/微灵已启动，请连接对应企微账号，然后点击启动 SCRM",
                                }
                            time.sleep(0.25)
                        raise RuntimeError(
                            f"V0/微灵已请求管理员启动，但端口未就绪：{account['endpoint']}"
                        ) from exc
                raise RuntimeError(f"V0/微灵启动失败：{exc}") from exc
            # Catch the common failure mode (V0 exits immediately) without
            # making startup wait for the HTTP server's full initialization.
            time.sleep(min(0.25, float(USER_CONFIG["weling_start_timeout_seconds"])))
            if self._weling_processes[binding_id].poll() is not None:
                log_path = Path(account["weling_dir"]) / "logs"
                latest = next(iter(sorted(log_path.glob("*.log"), reverse=True)), None)
                detail = ""
                if latest:
                    try:
                        detail = latest.read_text(encoding="utf-8", errors="replace")[-1200:].strip()
                    except OSError:
                        pass
                raise RuntimeError(
                    "V0/微灵进程启动后立即退出，请检查该账户的端口配置和微灵日志。"
                    + (f"\n日志末尾：{detail}" if detail else "")
                )
            (state_dir / "weling.pid").write_text(str(self._weling_processes[binding_id].pid), encoding="ascii")
        return {
            "binding_id": binding_id,
            "weling_pid": self._weling_processes[binding_id].pid,
            "next_step": "请在 V0/微灵中连接对应企微账号，然后点击启动 SCRM",
        }

    def check_weling_ready(self, binding_id: str) -> dict:
        account = self._account(binding_id)
        if account["channel"] == "personal":
            directory = self.client_directory(account["weling_id"])
            matches = [item for item in directory if item["user_id"] == account.get("weling_user_id")]
            if len(matches) != 1:
                raise RuntimeError("个人微信账号离线或重复登录")
            result = self._sync_live_directory(account["weling_id"], directory)
            if result["conflicts"]:
                raise RuntimeError("个人微信账号目录冲突")
            return {"ready": True, "client_id": matches[0]["client_id"], "channel": "personal"}
        expected_user_id = str(account.get("weling_user_id") or "").strip()
        unreachable = []
        not_ready = []
        identity_mismatches = []
        for endpoint in self._weling_endpoint_candidates(account):
            payload = json.dumps({
                "client": int(account["client_id"]),
                "type": 11035,
                "data": {},
                "getData": True,
            }).encode("utf-8")
            request = urllib.request.Request(
                endpoint, data=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json, */*"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=float(USER_CONFIG["weling_ready_timeout_seconds"])
                ) as response:
                    body = response.read().decode("utf-8", errors="replace")
            except Exception as exc:
                unreachable.append((endpoint, exc))
                continue
            try:
                result = json.loads(body)
            except json.JSONDecodeError as exc:
                not_ready.append((endpoint, "返回了无法识别的账号状态", exc))
                continue
            code = result.get("code") if isinstance(result, dict) else None
            if code not in (None, "", 0, "0", 200, "200"):
                detail = result.get("msg") or result.get("message") or result.get("error") or code
                not_ready.append((endpoint, str(detail), None))
                continue
            data = result.get("data") if isinstance(result, dict) else None
            actual_user_id = ""
            if isinstance(data, dict):
                actual_user_id = str(data.get("user_id") or data.get("userId") or "").strip()
            if expected_user_id and actual_user_id != expected_user_id:
                identity_mismatches.append((endpoint, actual_user_id or "未登录"))
                continue
            recovered = endpoint != account["endpoint"]
            if recovered:
                # A V0 that was already running can keep its old HTTP port
                # after an account is recreated or upgraded.  Persist the
                # verified endpoint so the SCRM child process receives the
                # same working address through WECOM_API.
                with self.registry.connect() as connection:
                    connection.execute(
                        "UPDATE weling_instances SET endpoint=? WHERE weling_id=?",
                        (endpoint, account["weling_id"]),
                    )
            return {
                "ready": True,
                "client_id": int(account["client_id"]),
                "endpoint": endpoint,
                "endpoint_recovered": recovered,
                "response": result,
            }
        if identity_mismatches:
            actual = "、".join(f"{endpoint}={identity}" for endpoint, identity in identity_mismatches)
            raise RuntimeError(
                f"V0/微灵已启动，但当前登录账号与绑定的企微账号不一致（{actual}）。"
            )
        if not_ready:
            raise RuntimeError(f"V0/微灵中的企微账号尚未就绪：{not_ready[0][1]}")
        cause = unreachable[0][1] if unreachable else None
        error = RuntimeError(
            "V0/微灵尚未就绪。已自动检查当前配置和最近运行端口；"
            "请先启动 V0，并在其中连接对应企微账号后重试。"
        )
        if cause is not None:
            raise error from cause
        raise error

    @staticmethod
    def _endpoint_on_port(endpoint: str, port: int) -> str:
        parsed = urllib.parse.urlparse(endpoint)
        host = parsed.hostname or "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{int(port)}"
        return urllib.parse.urlunparse(parsed._replace(netloc=netloc))

    def _weling_endpoint_candidates(self, account: dict) -> list[str]:
        """Return safe local endpoints, including a still-running stale port."""
        configured = str(account["endpoint"])
        candidates = [configured]
        parsed = urllib.parse.urlparse(configured)
        if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            return candidates
        weling_dir = Path(account["weling_dir"])
        ports = []
        try:
            settings = json.loads((weling_dir / "instance.json").read_text(encoding="utf-8"))
            ports.append(int(settings["http_port"]))
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass
        try:
            for line in (weling_dir / "config.ini").read_text(encoding="utf-8-sig").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip().lower() == "port":
                    ports.append(int(value.strip()))
                    break
        except (OSError, ValueError):
            pass
        try:
            logs = sorted((weling_dir / "logs").glob("*.log"), reverse=True)
            if logs:
                text = logs[0].read_text(encoding="utf-8", errors="replace")[-65536:]
                matches = re.findall(r"服务已启动，监听地址:\s*http://[^:]+:(\d+)/", text)
                if matches:
                    ports.append(int(matches[-1]))
        except OSError:
            pass
        ports.append(int(USER_CONFIG["default_weling_port"]))
        for port in ports:
            endpoint = self._endpoint_on_port(configured, port)
            if endpoint not in candidates:
                candidates.append(endpoint)
        return candidates

    def start_scrm(self, binding_id: str) -> dict:
        if self._account(binding_id)["channel"] != "personal":
            self.seed_customer_ownership()
        self.repair_shared_endpoint_bindings(binding_id)
        account = self._account(binding_id)
        if account["listen_host"] != USER_CONFIG["scrm_listen_host"]:
            health = self.runtime.processes.health(account["instance_id"])
            if health["alive"]:
                raise RuntimeError("请先停止该账户的 SCRM，再重新启动以启用局域网访问")
            with self.registry.connect() as connection:
                connection.execute(
                    "UPDATE scrm_instances SET listen_host=? WHERE instance_id=?",
                    (USER_CONFIG["scrm_listen_host"], account["instance_id"]),
                )
            account = self._account(binding_id)
        shared_marker = Path(account["base_dir"]) / "shared-v0.json"
        is_shared = shared_marker.is_file()
        if is_shared:
            # A shared V0 already multiplexes several Client IDs.  The
            # per-instance 11035 probe is intentionally skipped because it
            # can report a false negative for a shared endpoint.  Reachability
            # was validated when the binding was created; re-check it here so
            # the error clearly points to the configured shared endpoint.
            if not self._endpoint_is_listening(account["endpoint"]):
                raise RuntimeError(
                    f"共享 V0 未连接：{account['endpoint']}。请确认 V0 HTTP 端口与共享账号配置一致。"
                )
        else:
            self.check_weling_ready(binding_id)
            # Client IDs are reassigned by 微灵 after every login.  The
            # readiness probe validates the live identity, but the SCRM child
            # reads its runtime-client.json file rather than the registry.
            # Refresh that file before launch so it cannot keep routing media
            # requests through a stale Client ID.
            self._write_runtime_client(binding_id)
        callback_path = "/personal-wx/callback" if account["channel"] == "personal" else "/wecom"
        callback_url = f"http://127.0.0.1:{account['listen_port']}{callback_path}"
        if is_shared:
            route = self.shared_router(account["weling_id"]).start()
            callback_url = f"http://{route['host']}:{route['port']}{callback_path}"
            if account["channel"] != "personal":
                self.converge_shared_callback()
            # Adopt the identity of a legacy binding that predates user_id
            # storage, then refresh so SCRM starts on the live Client ID.
            if not account.get("weling_user_id"):
                self.adopt_client_identity(binding_id)
            else:
                sync = self.sync_client_directory(account["weling_id"])
                if account["channel"] == "personal" and (
                    sync["errors"] or any(item["conflicts"] or any(
                        row["binding_id"] == binding_id for row in item["unmatched"]
                    ) for item in sync["synced"])
                ):
                    raise RuntimeError("个人微信账号离线或目录有冲突，请重新登录后同步账号")
            account = self._account(binding_id)
            self._write_runtime_client(binding_id)
        if account["channel"] == "personal" and not getattr(sys, "frozen", False):
            source = self.install_dir / USER_CONFIG["scrm_source_script"]
            if not source.is_file():
                raise RuntimeError("个人微信工作台需要当前源码入口，不能启动旧版 SCRM.exe")
        command = self._scrm_command()
        result = self.runtime.start(
            account["principal_id"], binding_id, command,
            callback_url=callback_url,
        )
        if not result.get("healthy"):
            raise RuntimeError(
                f"SCRM 进程未能在 {account['scrm_url']} 启动，请停止后重试"
            )
        result["scrm_url"] = account["scrm_url"]
        return result

    def start(self, binding_id: str) -> dict:
        """Compatibility entrypoint for callers that already have a ready V0."""
        self.start_weling(binding_id)
        return self.start_scrm(binding_id)

    def open_scrm(self, binding_id: str) -> bool:
        account = self._account(binding_id)
        health = self.runtime.processes.health(account["instance_id"])
        if not health["healthy"]:
            raise RuntimeError("该账户的 SCRM 尚未启动，请先连接 V0/企微并点击启动 SCRM")
        return bool(webbrowser.open(f"http://127.0.0.1:{account['listen_port']}/"))

    def stop(self, binding_id: str) -> dict:
        account = self._account(binding_id)
        result = self.runtime.stop(
            account["principal_id"], binding_id,
            expected_executable=str(self._scrm_command()[0]),
        )
        process = self._weling_processes.pop(binding_id, None)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        elif process is None:
            pid_path = Path(account["base_dir"]) / "state" / "weling.pid"
            try:
                pid = int(pid_path.read_text(encoding="ascii").strip())
                expected = Path(account["weling_dir"]) / "Weiling.exe"
                if os.name == "nt":
                    self.runtime.processes._terminate_process_tree(pid, str(expected))
                else:
                    os.kill(pid, signal.SIGTERM)
            except (OSError, ValueError):
                pass
        pid_path = Path(account["base_dir"]) / "state" / "weling.pid"
        if pid_path.exists():
            pid_path.unlink()
        return result

    def _scrm_command(self) -> list[str]:
        """Build the managed SCRM command for source and packaged layouts."""
        executable = self.install_dir / USER_CONFIG["scrm_executable"]
        source_script = self.install_dir / USER_CONFIG["scrm_source_script"]
        if not getattr(sys, "frozen", False) and source_script.is_file():
            return [sys.executable, str(source_script)]
        if executable.is_file():
            return [str(executable)]
        source_script = self.install_dir / USER_CONFIG["scrm_source_script"]
        if source_script.is_file():
            return [sys.executable, str(source_script)]
        raise FileNotFoundError(
            f"未找到 SCRM 启动入口：{executable} 或 {source_script}"
        )


def show_account_setup(manager: AccountManager, parent, account: dict | None = None) -> dict | None:
    """Select a live WeCom identity; API, Client ID and workbench port stay automatic."""
    from tkinter import simpledialog, ttk
    directory = manager.selectable_accounts()
    bound = {(row["channel"], str(row.get("weling_user_id") or "")) for row in manager.list_accounts()
             if not account or row["binding_id"] != account["binding_id"]}
    available = [row for row in directory if (row.get("channel", "wecom"), row["user_id"]) not in bound
                 and (not account or row.get("channel", "wecom") == account["channel"]) ]
    if not available:
        raise ValueError("没有可绑定的已登录账号。请在共享微灵中登录企微或个人微信，再点新建账户。")

    class AccountDialog(simpledialog.Dialog):
        def body(self, frame):
            ttk.Label(frame, text="微信 / 企微账号").grid(row=1, column=0, sticky="w", padx=(0, 12))
            labels = [f"[{'个人微信' if row.get('channel') == 'personal' else '企业微信'}] {row['username'] or '未命名账号'} · {row.get('corp_name') or row['user_id']}" for row in available]
            self.choice = ttk.Combobox(frame, values=labels, state="readonly", width=42)
            index = next((i for i, row in enumerate(available) if account and row["user_id"] == account.get("weling_user_id")), 0)
            self.choice.current(index)
            self.choice.grid(row=1, column=1, sticky="ew", pady=5)
            ttk.Label(frame, text="显示名称").grid(row=2, column=0, sticky="w")
            self.name = ttk.Entry(frame, width=44)
            self.name.insert(0, (account or {}).get("display_name") or available[index]["username"])
            self.name.grid(row=2, column=1, sticky="ew", pady=5)
            ttk.Label(frame, text="飞书姓名（可选）").grid(row=3, column=0, sticky="w")
            self.feishu = ttk.Entry(frame, width=44)
            self.feishu.insert(0, (account or {}).get("feishu_name") or "")
            self.feishu.grid(row=3, column=1, sticky="ew", pady=5)
            if not account:
                def fill_name(_event):
                    self.name.delete(0, "end")
                    self.name.insert(0, available[self.choice.current()]["username"])
                self.choice.bind("<<ComboboxSelected>>", fill_name)
            return self.choice

        def apply(self):
            self.result = {"user_id": available[self.choice.current()]["user_id"],
                           "channel": available[self.choice.current()].get("channel", "wecom"),
                           "display_name": self.name.get().strip(), "feishu_name": self.feishu.get().strip()}

    return AccountDialog(parent, title="编辑账户绑定" if account else "新建账户").result


def show_manager(manager: AccountManager, *, initialize_wecom: bool = True) -> int:
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk

    root = tk.Tk()
    root.title("AI-SCRM 多账户管理器")
    root.geometry("1000x540")
    root.minsize(900, 440)
    try:
        activation = manager.prepare_shared_runtime() if initialize_wecom else {"callback": {}}
    except Exception as exc:
        root.after(0, lambda error=str(exc): messagebox.showerror(
            "共享路由启动失败",
            "多账号回调路由未能安全启动，工作台暂不会接收共享微灵消息。\n\n" + error,
            parent=root,
        ))
    else:
        if activation["callback"].get("restart_required") and manager._endpoint_is_listening(USER_CONFIG["shared_weling_endpoint"]):
            root.after(0, lambda: messagebox.showwarning(
                "请重启微灵",
                "共享回调已修正为 http://127.0.0.1:18079/wecom。"
                "请重启微灵，使新的回调地址生效。",
                parent=root,
            ))

    toolbar = ttk.Frame(root, padding=(12, 12, 12, 8))
    toolbar.pack(fill="x")
    table = ttk.Treeview(
        root, columns=("name", "feishu", "scrm", "status"), show="headings", height=14,
    )
    for key, title, width in (
        ("name", "微信 / 企微账号", 210), ("feishu", "飞书通知负责人", 150),
        ("scrm", "局域网工作台地址", 330), ("status", "后台服务", 130),
    ):
        table.heading(key, text=title)
        table.column(key, width=width, anchor="w")
    table.pack(fill="both", expand=True, padx=12, pady=(0, 12))
    status = tk.StringVar(value="就绪")
    ttk.Label(root, textvariable=status, padding=(12, 0, 12, 10)).pack(fill="x")

    def selected_binding():
        selected = table.selection()
        if not selected:
            raise ValueError("请先选择一个账户")
        return selected[0]

    def refresh():
        selected = table.selection()
        for item in table.get_children():
            table.delete(item)
        for account in manager.list_accounts():
            table.insert("", "end", iid=account["binding_id"], values=(
                account["display_name"],
                account.get("feishu_name") or "未设置",
                account["scrm_url"],
                "企微未登录" if str(account["client_id"]).startswith("offline:") else "运行中" if account["running"] else (
                    "已停止" if account.get("weling_user_id") and account["endpoint"] == USER_CONFIG["shared_weling_endpoint"]
                    and (Path(account["base_dir"]) / "shared-v0.json").is_file() else "待重新绑定企微"
                ),
            ))
        for binding in selected:
            if table.exists(binding):
                table.selection_set(binding)

    def run_action(action, success_text="操作完成"):
        try:
            binding_id = selected_binding()
            result = action(binding_id)
            status.set(f"{success_text}：{binding_id[:8]}")
            refresh()
            return result
        except Exception as exc:
            messagebox.showerror("操作失败", str(exc))

    def edit_account():
        try:
            account = manager._account(selected_binding())
            values = show_account_setup(manager, root, account)
            if not values:
                return
            manager.bind_account_to_shared(account["binding_id"], values["user_id"])
            mention, warning = manager.resolve_feishu_name(values["feishu_name"], chat_id=manager.account_notification_chat(account)) if values["feishu_name"] else ("", "")
            manager.update_account(
                account["binding_id"], display_name=values["display_name"] or account["display_name"],
                client_id=manager._account(account["binding_id"])["client_id"],
                feishu_name=values["feishu_name"], feishu_open_id=mention,
            )
            status.set("账户已绑定共享微灵，原工作台与数据保留")
            refresh()
            if warning and not mention:
                messagebox.showwarning("飞书身份待确认", warning, parent=root)
        except Exception as exc:
            messagebox.showerror("编辑失败", str(exc), parent=root)

    def resolve_selected_feishu():
        try:
            try:
                account = manager.resolve_account_feishu(selected_binding())
            except ValueError as exc:
                if "凭据未配置" not in str(exc) and "凭据" not in str(exc):
                    raise
                app_id = simpledialog.askstring(
                    "配置飞书应用", "飞书 App ID：", parent=root,
                    initialvalue=manager._feishu_settings()[0],
                )
                if app_id is None:
                    return
                app_secret = simpledialog.askstring(
                    "配置飞书应用", "飞书 App Secret（仅本机加密保存）：", parent=root,
                    show="*",
                )
                if app_secret is None:
                    return
                chat_id = simpledialog.askstring(
                    "配置飞书应用", "转人工通知群会话 ID：", parent=root,
                    initialvalue=manager._feishu_settings()[2],
                )
                if chat_id is None:
                    return
                manager.configure_feishu_credentials(app_id, app_secret, chat_id)
                account = manager.resolve_account_feishu(selected_binding())
            status.set(f"飞书身份已解析：{account.get('feishu_name')}")
            refresh()
            messagebox.showinfo(
                "解析成功",
                f"飞书姓名：{account.get('feishu_name')}\n"
                f"飞书 Open ID：{account.get('feishu_open_id')}",
                parent=root,
            )
        except Exception as exc:
            messagebox.showerror("解析失败", str(exc), parent=root)

    def sync_clients():
        try:
            report = manager.sync_client_directory()
            callback = manager.configure_shared_weling()
            lines = []
            for item in report["synced"]:
                for adopted in item.get("adopted", []):
                    lines.append(
                        f"{adopted['account_id']}：已安全补齐企微 user_id {adopted['weling_user_id']}"
                    )
                for updated in item["updated"]:
                    lines.append(
                        f"{updated['account_id']}：Client {updated['previous_client_id']} -> {updated['client_id']}"
                    )
                for pending in item["unmatched"]:
                    lines.append(f"{pending['account_id']}：{pending['reason']}")
                for conflict in item.get("conflicts", []):
                    lines.append(f"未修改：{conflict['reason']}")
            for error in report["errors"]:
                lines.append(f"V0 不可读：{error['error']}")
            has_conflict = any(item.get("conflicts") for item in report["synced"])
            status.set(
                "已安全停止，请确认冲突账号"
                if has_conflict else
                ("Client ID 已按 user_id 同步" if not report["errors"] else "同步完成，但有 V0 无法读取")
            )
            refresh()
            messagebox.showinfo(
                "同步需要确认" if has_conflict else "同步完成",
                (f"回调地址：{callback['callback_url']}\n"
                 + ("（刚刚改写，需重启 V0 生效）\n" if callback["restart_required"] else "")
                 + "\n".join(lines or ["所有账户的 Client ID 均已是最新"])),
                parent=root,
            )
        except Exception as exc:
            messagebox.showerror("同步失败", str(exc))

    def show_diagnosis():
        try:
            report = manager.diagnose()
            lines = [
                f"共享回调地址：{report['callback_url']}",
                f"回调路由监听中：{'是' if report['router_listening'] else '否'}",
            ]
            for item in report["callback_files"]:
                flag = "一致" if item["callback_url"] == report["callback_url"] else "不一致，请点同步"
                lines.append(f"V0 配置 {item['path']}：{item['callback_url'] or '未设置'}（{flag}）")
            for account in report["accounts"]:
                lines.append(
                    f"{account['display_name']}（{account['account_id']}）："
                    f"user_id={account['weling_user_id'] or '未绑定'}，"
                    f"登记 Client={account['client_id']}，实时 Client={account['live_client_id'] or '未登录'}，"
                    f"{'匹配' if account['client_id_matches'] else '不匹配'}，"
                    f"SCRM {'运行中' if account['running'] else '未启动'} {account['scrm_url']}"
                )
            if report["unrouted"]:
                lines.append(f"最近有 {len(report['unrouted'])} 条回调没能分流：")
                for item in report["unrouted"][:5]:
                    lines.append(f"  Client {item['client_id'] or '?'}：{item['reason']}")
            messagebox.showinfo("链路自检", "\n".join(lines), parent=root)
        except Exception as exc:
            messagebox.showerror("自检失败", str(exc))

    def delete_account():
        try:
            binding_id = selected_binding()
            account = manager._account(binding_id)
            confirmed = messagebox.askyesno(
                "永久删除账户",
                f"确定删除“{account['display_name']}”吗？\n\n"
                "这会停止 SCRM，并永久删除该账户的数据库、配置、日志和本地目录。\n"
                "共享 V0 本身不会删除，除非它已没有其他账户绑定。此操作不可恢复。",
                parent=root,
                default=messagebox.NO,
            )
            if not confirmed:
                return
            result = manager.delete_account(binding_id)
            if result.get("cleanup_pending"):
                status.set("账户已删除；残留目录将在下次启动时继续清理")
                messagebox.showwarning(
                    "账户已删除",
                    "账户绑定已经删除，但有程序仍占用部分本地文件。"
                    "残留目录将在下次启动管理器时继续清理。\n\n"
                    f"残留目录：{result['cleanup_pending']}",
                    parent=root,
                )
            else:
                status.set("账户及其本地数据已永久删除")
            refresh()
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc))

    def add_account():
        try:
            values = show_account_setup(manager, root)
            if not values:
                return
            result = manager.create_shared_account(**values)
            status.set("账户已创建，工作台端口已自动分配")
            refresh()
            table.selection_set(result["binding_id"])
            if values.get("channel") == "personal":
                messagebox.showinfo("个人微信工作台已创建",
                    "请在微灵 → 个人微信 → HTTP → 事件通知 URL 中填写：\n"
                    f"http://127.0.0.1:{USER_CONFIG['personal_callback_port']}/personal-wx/callback\n\n"
                    "然后选择此账号，点击打开工作台。AI 回复先生成草稿，需人工确认发送。", parent=root)
            if result.get("feishu_warning"):
                messagebox.showwarning("飞书身份待确认", result["feishu_warning"], parent=root)
        except Exception as exc:
            messagebox.showerror("新建失败", str(exc), parent=root)

    def start_scrm_and_open(binding_id):
        account = manager._account(binding_id)
        if manager.runtime.processes.health(account["instance_id"])["healthy"]:
            manager.open_scrm(binding_id)
            return {"healthy": True, "scrm_url": account["scrm_url"]}
        shared = (Path(account["base_dir"]) / "shared-v0.json").is_file()
        if not shared or account["endpoint"] != USER_CONFIG["shared_weling_endpoint"]:
            if not account.get("weling_user_id"):
                raise ValueError("这是旧的独立实例，请从更多设置 → 编辑账户绑定选择真实企微账号，原数据会保留。")
            manager.bind_account_to_shared(binding_id, account["weling_user_id"])
        result = manager.start_scrm(binding_id)
        manager.open_scrm(binding_id)
        return result

    def start_weling_instance():
        try:
            result = manager.start_shared_weling()
            status.set("共享微灵已在运行" if result["reused"] else "共享微灵已启动，请登录企微账号")
            if result["callback"].get("restart_required") and result["reused"]:
                messagebox.showinfo("请重启微灵", "回调地址已更新，请重启当前微灵后继续。", parent=root)
        except Exception as exc:
            messagebox.showerror("微灵启动失败", str(exc), parent=root)

    def stop_receiving(binding_id):
        account = manager._account(binding_id)
        if not messagebox.askyesno(
            "停止后台服务",
            f"停止“{account['display_name']}”的后台服务？\n\n"
            "停止期间无法接收或发送消息，期间的消息不保证补回。\n"
            "不会退出企微或共享微灵，不会删除聊天记录。",
            parent=root, default=messagebox.NO,
        ):
            return
        return manager.runtime.stop(
            account["principal_id"], binding_id,
            expected_executable=str(manager.install_dir / USER_CONFIG["scrm_executable"]),
        )

    def show_continuity():
        try:
            source = manager._account(selected_binding())
            targets = [a for a in manager.list_accounts() if a["channel"] != source["channel"]]
            if not targets:
                raise ValueError("请先新建或绑定一个另一渠道的账号")
            source_contacts = manager.continuity_contacts(source["binding_id"])
        except Exception as exc:
            messagebox.showerror("跨渠道接续", str(exc), parent=root)
            return
        dialog = tk.Toplevel(root)
        dialog.title("企业微信 ↔ 微信 · 手动接续")
        dialog.geometry("760x540")
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"当前账号：{source['display_name']}（{'微信' if source['channel']=='personal' else '企业微信'}）").pack(anchor="w")
        ttk.Label(body, text="先确认备用账号，再确认两侧联系人属于同一客户。仅接续选中的两个已有私聊，群聊及其他会话不变。\n已收到的消息保留，封禁期间未收到的消息无法补回；已关联的会话暂不支持更换 ID。", wraplength=710).pack(anchor="w", pady=10)
        ttk.Label(body, text="备用账号").pack(anchor="w")
        target_box = ttk.Combobox(body, state="readonly", width=85,
            values=[f"{a['display_name']} · {a['weling_user_id']} · {a['listen_port']}" for a in targets])
        target_box.pack(fill="x"); target_box.current(0)
        ttk.Label(body, text="原渠道客户（请核对 ID，不按昵称自动匹配）").pack(anchor="w", pady=(12, 0))
        source_box = ttk.Combobox(body, state="readonly", width=85)
        source_box.pack(fill="x")
        ttk.Label(body, text="备用渠道中的对应客户").pack(anchor="w", pady=(12, 0))
        target_contact_box = ttk.Combobox(body, state="readonly", width=85)
        target_contact_box.pack(fill="x")
        target_contacts = []
        def labels(rows):
            return [f"{r.get('display_name') or '未命名'} · {r['conversation_id']}" for r in rows]
        source_box.configure(values=labels(source_contacts))
        if source_contacts: source_box.current(0)
        def change_target(_event=None):
            nonlocal target_contacts
            try:
                target_contacts = manager.continuity_contacts(targets[target_box.current()]["binding_id"])
                target_contact_box.set("")
                target_contact_box.configure(values=labels(target_contacts))
                if target_contacts: target_contact_box.current(0)
            except Exception as exc:
                target_contacts = []
                messagebox.showerror("联系人读取失败", str(exc), parent=dialog)
        target_box.bind("<<ComboboxSelected>>", change_target)
        change_target()
        ttk.Label(body, text="找不到联系人时，先让客户在备用微信发一条私聊消息，再重新打开此窗口。\n切换后原渠道继续收信并保留记录，但禁止发送；待审核和失败消息不自动重发。\n备用工作台内可展开“跨渠道接续记录”查看原消息和回复状态。", wraplength=710).pack(anchor="w", pady=12)
        confirmed = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text="我已核对两个账号和联系人，确认是同一客户，由备用渠道接续", variable=confirmed).pack(anchor="w")
        def commit():
            try:
                if not confirmed.get() or source_box.current() < 0 or target_contact_box.current() < 0:
                    raise ValueError("请选择两侧联系人并勾选确认")
                target = targets[target_box.current()]
                src = source_contacts[source_box.current()]["conversation_id"]
                dst = target_contacts[target_contact_box.current()]["conversation_id"]
                # Check running versions before storing the account relationship.
                manager._continuity_capability(source)
                manager._continuity_capability(target)
                manager.link_continuity_accounts(source["binding_id"], target["binding_id"], confirmed=True)
                manager.switch_continuity(source["binding_id"], src, target["binding_id"], dst, confirmed=True)
                webbrowser.open(target["scrm_url"] + "/dashboard")
                status.set("已接续到备用渠道，请选择刚确认的联系人；原记录保留，未自动发送消息")
                dialog.destroy()
                refresh()
            except Exception as exc:
                messagebox.showerror("接续未完成", str(exc), parent=dialog)
        ttk.Button(body, text="确认联系人并切换", command=commit).pack(anchor="e", pady=16)

    ttk.Button(toolbar, text="启动微灵", command=start_weling_instance).pack(side="left")
    ttk.Button(toolbar, text="新建账户", command=add_account).pack(side="left", padx=(8, 0))
    ttk.Button(toolbar, text="进入工作台", command=lambda: run_action(start_scrm_and_open, "工作台已打开")).pack(side="left", padx=(8, 0))
    ttk.Button(toolbar, text="停止服务", command=lambda: run_action(stop_receiving)).pack(side="left", padx=(8, 0))
    ttk.Button(toolbar, text="同步账号", command=sync_clients).pack(side="left", padx=(8, 0))
    ttk.Button(toolbar, text="企微 / 微信接续", command=show_continuity).pack(side="left", padx=(8, 0))
    more = ttk.Menubutton(toolbar, text="更多设置")
    menu = tk.Menu(more, tearoff=False)
    menu.add_command(label="编辑账户绑定", command=edit_account)
    menu.add_command(label="飞书设置与身份解析", command=resolve_selected_feishu)
    menu.add_command(label="连接诊断", command=show_diagnosis)
    menu.add_command(label="刷新列表", command=refresh)
    menu.add_separator()
    menu.add_command(label="删除账户及数据", command=delete_account)
    more.configure(menu=menu)
    more.pack(side="right")

    def close_manager():
        shared_running = [
            account for account in manager.list_accounts()
            if account["running"] and (Path(account["base_dir"]) / "shared-v0.json").is_file()
        ]
        if shared_running:
            root.iconify()
            messagebox.showwarning(
                "共享路由仍在运行",
                "共享账号正在接收消息，管理器已最小化。停止这些账号的后台服务后才能退出，"
                "否则 18079 回调路由会中断。",
                parent=root,
            )
            return
        for router in list(manager._shared_routers.values()):
            router.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close_manager)
    refresh()
    root.mainloop()
    return 0


def main(argv=None) -> int:
    is_frozen = bool(getattr(sys, "frozen", False))
    install_dir = Path(sys.executable).resolve().parent if is_frozen else Path(__file__).resolve().parent
    if is_frozen and not (install_dir / USER_CONFIG["scrm_executable"]).is_file():
        package_roots = sorted(
            install_dir.parent.glob("新建文件夹/AI-SCRM-*-迁移包/程序"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if package_roots and (package_roots[0] / USER_CONFIG["scrm_executable"]).is_file():
            install_dir = package_roots[0]
    data_root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "AI-SCRM"
    return show_manager(AccountManager(install_dir, data_root))


if __name__ == "__main__":
    raise SystemExit(main())
