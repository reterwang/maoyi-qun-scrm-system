"""Process and configuration lifecycle for an isolated SCRM instance.

The public seam is :class:`InstanceRuntime`; all filesystem and process
effects are scoped by the instance manifest returned by ``InstanceRegistry``.
"""
from __future__ import annotations

import json
import os
import ctypes
import socket
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from instance_registry import ErrorCode, InstanceRegistry, RegistryError


@dataclass(frozen=True)
class InstanceManifest:
    instance_id: str
    base_dir: Path
    db_path: Path
    listen_host: str
    listen_port: int
    wecom_api: str
    callback_url: str
    tenant_id: str = ""
    binding_id: str = ""
    account_id: str = ""
    client_id: str = ""
    feishu_name: str = ""
    feishu_open_id: str = ""

    @property
    def state_dir(self): return self.base_dir / "state"
    @property
    def logs_dir(self): return self.base_dir / "logs"
    @property
    def uploads_dir(self): return self.base_dir / "uploads"
    @property
    def secrets_dir(self): return self.base_dir / "secrets"
    @property
    def manifest_path(self): return self.base_dir / "instance-manifest.json"
    @property
    def pid_path(self): return self.state_dir / "scrm.pid"

    def as_dict(self):
        return {"instance_id": self.instance_id, "base_dir": str(self.base_dir),
                "db_path": str(self.db_path), "listen_host": self.listen_host,
                "listen_port": self.listen_port, "wecom_api": self.wecom_api,
                "callback_url": self.callback_url, "tenant_id": self.tenant_id,
                "binding_id": self.binding_id,
                "account_id": self.account_id, "client_id": self.client_id,
                "feishu_name": self.feishu_name, "feishu_open_id": self.feishu_open_id}


class InstanceRuntime:
    """Own one target process; never discovers or controls other instances."""
    def __init__(self, registry: InstanceRegistry, *, popen: Callable = subprocess.Popen,
                 terminate_timeout: float = 3.0):
        self.registry, self.popen, self.terminate_timeout = registry, popen, terminate_timeout
        self._processes: dict[str, object] = {}

    @staticmethod
    def _saved_config(base_dir: Path) -> dict:
        path = base_dir / "instance-manifest.json"
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            return saved if isinstance(saved, dict) else {}
        except (OSError, ValueError):
            return {}

    def _manifest_from_row(
        self,
        row: dict,
        *,
        wecom_api: str = "",
        callback_url: str = "",
        tenant_id: str = "",
        binding_id: str = "",
        account_id: str = "",
        client_id: str = "",
        feishu_name: str = "",
        feishu_open_id: str = "",
    ) -> InstanceManifest:
        base = Path(row["base_dir"]).resolve()
        saved = self._saved_config(base)
        return InstanceManifest(row["instance_id"], base, Path(row["db_path"]).resolve(), row["listen_host"],
                                int(row["listen_port"]), wecom_api or saved.get("wecom_api", ""),
                                callback_url or saved.get("callback_url", ""),
                                tenant_id or str(row.get("tenant_id") or saved.get("tenant_id", "")),
                                binding_id or str(saved.get("binding_id", "")),
                                account_id or str(saved.get("account_id", "")),
                                client_id or str(saved.get("client_id", "")),
                                feishu_name or str(saved.get("feishu_name", "")),
                                feishu_open_id or str(saved.get("feishu_open_id", "")))

    def manifest(
        self,
        instance_id: str,
        *,
        wecom_api: str = "",
        callback_url: str = "",
        tenant_id: str = "",
        binding_id: str = "",
        account_id: str = "",
        client_id: str = "",
        feishu_name: str = "",
        feishu_open_id: str = "",
    ) -> InstanceManifest:
        row = self.registry.get_scrm(instance_id)
        if not row: raise RegistryError(ErrorCode.NOT_FOUND, "instance not found")
        m = self._manifest_from_row(
            row,
            wecom_api=wecom_api,
            callback_url=callback_url,
            tenant_id=tenant_id,
            binding_id=binding_id,
            account_id=account_id,
            client_id=client_id,
            feishu_name=feishu_name,
            feishu_open_id=feishu_open_id,
        )
        for d in (m.state_dir, m.logs_dir, m.uploads_dir, m.secrets_dir): d.mkdir(parents=True, exist_ok=True)
        m.manifest_path.write_text(json.dumps(m.as_dict(), sort_keys=True, indent=2), encoding="utf-8")
        return m

    def _port_free(self, m: InstanceManifest) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try: s.bind((m.listen_host, m.listen_port)); return True
            except OSError: return False

    def start(
        self,
        instance_id: str,
        command: Sequence[str],
        *,
        wecom_api: str = "",
        callback_url: str = "",
        tenant_id: str = "",
        binding_id: str = "",
        account_id: str = "",
        client_id: str = "",
        feishu_name: str = "",
        feishu_open_id: str = "",
        weling_user_id: str = "",
    ) -> dict:
        m = self.manifest(
            instance_id,
            wecom_api=wecom_api,
            callback_url=callback_url,
            tenant_id=tenant_id,
            binding_id=binding_id,
            account_id=account_id,
            client_id=client_id,
            feishu_name=feishu_name,
            feishu_open_id=feishu_open_id,
        )
        existing = self._processes.get(instance_id)
        if existing is not None and existing.poll() is None: return self.health(instance_id)
        persisted = self.health(instance_id)
        if persisted["healthy"]:
            # The persisted PID is scoped to this instance manifest.  On
            # Windows, executable-path inspection can be denied across
            # elevation boundaries, so do not reject an otherwise healthy
            # instance merely because that optional check is unavailable.
            return persisted
        if not self._port_free(m): raise RegistryError(ErrorCode.INSTANCE_CONFLICT, "listen port is occupied")
        from scrm_channel_continuity import ContinuityStore
        ContinuityStore(self.registry.allowed_root.parent / "channel-continuity.db", allowed_root=self.registry.allowed_root)
        env = os.environ.copy(); env.update(SCRM_BASE_DIR=str(m.base_dir), SCRM_DB_PATH=str(m.db_path), DB_PATH=str(m.db_path),
                                               SCRM_LISTEN_HOST=m.listen_host, SCRM_LISTEN_PORT=str(m.listen_port),
                                               WECOM_API=m.wecom_api, CALLBACK_URL=m.callback_url,
                                               SCRM_TENANT_ID=m.tenant_id, SCRM_BINDING_ID=m.binding_id,
                                               SCRM_ACCOUNT_ID=m.account_id,
                                               SCRM_CLIENT_ID=m.client_id,
                                               SCRM_FEISHU_NAME=m.feishu_name,
                                               SCRM_FEISHU_OPEN_ID=m.feishu_open_id,
                                               SCRM_WELING_USER_ID=str(weling_user_id or ""),
                                               # Client ID drifts while SCRM runs, so the process is
                                               # also told where to re-read it instead of caching the
                                               # value it was started with.
                                               SCRM_CLIENT_STATE_FILE=str(m.state_dir / "runtime-client.json"),
                                               SCRM_MANAGED_INSTANCE="1",
                                                SCRM_CONTINUITY_DB=str(self.registry.allowed_root.parent / "channel-continuity.db"),
                                                SCRM_CONTACT_GUARD_DB=str(self.registry.allowed_root.parent / "contact-guard.sqlite"),
                                                SCRM_CUSTOMER_OWNERSHIP_DB=str(self.registry.allowed_root.parent / "customer-ownership.sqlite"))
        marker_path = m.base_dir / "shared-v0.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8-sig")) if marker_path.exists() else {}
        channel = str(marker.get("messaging_channel") or "wecom")
        if channel not in {"wecom", "personal"}:
            raise ValueError("unsupported messaging channel")
        env["SCRM_MESSAGING_CHANNEL"] = channel
        if channel == "personal":
            identity = str(weling_user_id or marker.get("weling_user_id") or "").strip()
            if not identity:
                raise ValueError("personal WeChat binding requires stable wxid")
            env["SCRM_PERSONAL_WECHAT_ACCOUNT_WXID"] = identity
            env.pop("SCRM_CUSTOMER_OWNERSHIP_DB", None)
            env.pop("SCRM_CONTACT_GUARD_DB", None)
        else:
            env.pop("SCRM_PERSONAL_WECHAT_ACCOUNT_WXID", None)
        try:
            proc = self.popen(list(command), cwd=str(m.base_dir), env=env)
        except OSError:
            with self.registry.connect() as c:
                c.execute("UPDATE scrm_instances SET status='error' WHERE instance_id=?", (instance_id,))
            raise
        self._processes[instance_id] = proc
        saved_manifest = m.as_dict()
        saved_manifest["process_executable"] = str(Path(command[0]).resolve())
        m.manifest_path.write_text(json.dumps(saved_manifest, sort_keys=True, indent=2), encoding="utf-8")
        m.pid_path.write_text(str(proc.pid), encoding="ascii")
        with self.registry.connect() as c: c.execute("UPDATE scrm_instances SET status='running' WHERE instance_id=?", (instance_id,))
        deadline = time.monotonic() + self.terminate_timeout
        health = self.health(instance_id)
        while health["alive"] and not health["listening"] and time.monotonic() < deadline:
            time.sleep(0.05)
            health = self.health(instance_id)
        if not health["healthy"]:
            with self.registry.connect() as c:
                c.execute("UPDATE scrm_instances SET status='error' WHERE instance_id=?", (instance_id,))
        return health

    def stop(self, instance_id: str, *, expected_executable: str = "") -> dict:
        row = self.registry.get_scrm(instance_id)
        if not row:
            raise RegistryError(ErrorCode.NOT_FOUND, "instance not found")
        saved = self._saved_config(Path(row["base_dir"]).resolve())
        expected_executable = expected_executable or str(saved.get("process_executable") or "")
        m = self.manifest(instance_id)
        proc = self._processes.get(instance_id)
        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                self._terminate_process_tree(proc.pid, expected_executable or None)
            else:
                proc.terminate()
                try: proc.wait(timeout=self.terminate_timeout)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        elif m.pid_path.exists():
            try:
                pid = int(m.pid_path.read_text(encoding="ascii").strip())
                if self._pid_alive(pid):
                    if os.name == "nt" and expected_executable:
                        self._terminate_process_tree(pid, expected_executable)
                    else:
                        os.kill(pid, signal.SIGTERM)
                        self._wait_for_exit(pid)
            except (OSError, ValueError):
                pass
        self._processes.pop(instance_id, None)
        if m.pid_path.exists(): m.pid_path.unlink()
        with self.registry.connect() as c: c.execute("UPDATE scrm_instances SET status='stopped' WHERE instance_id=?", (instance_id,))
        return self.health(instance_id)

    def resume(self, instance_id: str, command: Sequence[str], **kwargs) -> dict:
        return self.start(instance_id, command, **kwargs)

    def health(self, instance_id: str) -> dict:
        row = self.registry.get_scrm(instance_id)
        if not row: raise RegistryError(ErrorCode.NOT_FOUND, "instance not found")
        m = self._manifest_from_row(row)
        proc = self._processes.get(instance_id)
        alive = proc is not None and proc.poll() is None
        pid = getattr(proc, "pid", None) if alive else None
        if not alive and m.pid_path.exists():
            try:
                saved_pid = int(m.pid_path.read_text(encoding="ascii").strip())
                alive = self._pid_alive(saved_pid)
                pid = saved_pid if alive else None
            except (OSError, ValueError):
                alive = False
        listening = False
        if alive:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                try:
                    probe_host = "127.0.0.1" if m.listen_host in ("0.0.0.0", "", "*") else m.listen_host
                    listening = probe.connect_ex((probe_host, m.listen_port)) == 0
                except OSError:
                    listening = False
        return {"instance_id": instance_id, "pid": pid,
                "alive": alive, "listening": listening, "healthy": alive and listening,
                "manifest": m.as_dict(), "isolated": m.base_dir != self.registry.allowed_root}

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            finally:
                kernel.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _wait_for_exit(self, pid: int) -> bool:
        deadline = time.monotonic() + self.terminate_timeout
        while self._pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self._pid_alive(pid)

    @staticmethod
    def _windows_process_executable(pid: int) -> str:
        if os.name != "nt":
            return ""
        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not process:
            return ""
        try:
            size = ctypes.c_ulong(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                return buffer.value
            return ""
        finally:
            ctypes.windll.kernel32.CloseHandle(process)

    def _terminate_process_tree(self, pid: int, expected_executable: str | None) -> bool:
        if expected_executable:
            actual = self._windows_process_executable(pid)
            if not actual or Path(actual).resolve() != Path(expected_executable).resolve():
                return False
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        return self._wait_for_exit(pid)
