"""Local SCRM authentication/session bridge.

The server owns account state and leases.  This module only keeps a DPAPI
protected client token, a short-lived local browser session, and the offline
grace decision needed by the SCRM process.
"""

import http.cookies
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import re
import zipfile
from urllib.parse import urlparse
from pathlib import Path, PureWindowsPath

from scrm_client_auth import AuthClient, AuthClientError


COOKIE_NAME = "scrm_session"

RESTART_ENV_KEYS = (
    "SCRM_BASE_DIR", "SCRM_DB_PATH", "DB_PATH", "SCRM_LISTEN_HOST",
    "SCRM_LISTEN_PORT", "WECOM_API", "CALLBACK_URL", "SCRM_TENANT_ID",
    "SCRM_BINDING_ID", "SCRM_ACCOUNT_ID", "SCRM_CLIENT_ID",
    "SCRM_FEISHU_NAME", "SCRM_FEISHU_OPEN_ID", "SCRM_WELING_USER_ID",
    "SCRM_CLIENT_STATE_FILE", "SCRM_MANAGED_INSTANCE", "SCRM_ENV_FILE", "SCRM_CONTACT_GUARD_DB",
)

MANIFEST_RESTART_ENV = {
    "base_dir": "SCRM_BASE_DIR",
    "db_path": "SCRM_DB_PATH",
    "listen_host": "SCRM_LISTEN_HOST",
    "listen_port": "SCRM_LISTEN_PORT",
    "wecom_api": "WECOM_API",
    "callback_url": "CALLBACK_URL",
    "tenant_id": "SCRM_TENANT_ID",
    "binding_id": "SCRM_BINDING_ID",
    "account_id": "SCRM_ACCOUNT_ID",
    "client_id": "SCRM_CLIENT_ID",
    "feishu_name": "SCRM_FEISHU_NAME",
    "feishu_open_id": "SCRM_FEISHU_OPEN_ID",
}


class LocalAuthController:
    def __init__(
        self,
        *,
        enabled: bool,
        server_url: str,
        state_path: Path,
        public_key_b64: str = "",
        timeout_seconds: int = 15,
        current_version: str = "1.0.0",
        channel: str = "stable",
        update_dir: Path | None = None,
        binding_id: str = "",
        update_source: str = "server",
        update_share_path: str = "",
        update_share_username: str = "",
        update_share_password: str = "",
    ):
        self.enabled = bool(enabled)
        self.binding_id = str(binding_id or "").strip()
        self.configuration_error = "binding_id is required" if self.enabled and not self.binding_id else ""
        self.current_version = str(current_version or "0.0.0")
        self.channel = str(channel or "stable")
        self.update_dir = Path(update_dir) if update_dir else Path(state_path).parent / "updates"
        self.update_source = str(update_source or "server").strip().lower()
        self.update_share_path = str(update_share_path or "").strip()
        self.update_share_username = str(update_share_username or "").strip()
        self.update_share_password = str(update_share_password or "")
        self._sessions: set[str] = set()
        self._lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._update_started = False
        self._last_renew_result: dict = {}
        self.client = AuthClient(
            server_url=server_url,
            state_path=Path(state_path),
            public_key_b64=public_key_b64,
            timeout_seconds=timeout_seconds,
            binding_id=self.binding_id,
        )

    def _configured_client(self) -> AuthClient:
        if self.configuration_error or not self.client:
            raise AuthClientError("configuration_error", self.configuration_error or "authentication client is unavailable")
        return self.client

    @property
    def device_id(self) -> str:
        return self.client.device_id if self.client else "disabled"

    def _new_session(self) -> str:
        value = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions.add(value)
        return value

    def _drop_sessions(self):
        with self._lock:
            self._sessions.clear()

    def _session_valid(self, value: str) -> bool:
        with self._lock:
            return bool(value and value in self._sessions)

    def parse_cookie(self, header: str | None) -> str:
        if not header:
            return ""
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(header)
        except http.cookies.CookieError:
            return ""
        morsel = jar.get(COOKIE_NAME)
        return str(morsel.value) if morsel else ""

    def set_cookie_header(self, value: str, *, max_age: int = 86400) -> str:
        return f"{COOKIE_NAME}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Strict"

    def clear_cookie_header(self) -> str:
        return f"{COOKIE_NAME}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"

    def _lease_valid(self) -> bool:
        return not self.enabled or bool(self.client and self.client.has_valid_lease())

    def _user(self) -> dict:
        return self.client.user() if self.client else {"role": "local"}

    def status(self, cookie_header: str | None = None) -> dict:
        if self.configuration_error:
            return {
                "enabled": True,
                "authenticated": False,
                "lease_valid": False,
                "offline_grace": False,
                "user": {},
                "device_id": "unconfigured",
                "state": "configuration_error",
                "last_error": self.configuration_error,
            }
        if not self.enabled:
            return {
                "enabled": False,
                "authenticated": True,
                "lease_valid": True,
                "offline_grace": False,
                "user": {"role": "local", "status": "active"},
                "device_id": self.device_id,
            }
        token = self.parse_cookie(cookie_header)
        lease_valid = self._lease_valid()
        authenticated = self._session_valid(token) and lease_valid
        if not authenticated and token:
            with self._lock:
                self._sessions.discard(token)
        result = {
            "enabled": True,
            "authenticated": authenticated,
            "lease_valid": lease_valid,
            "offline_grace": self._last_renew_result.get("status") == "offline_grace",
            "user": self._user() if lease_valid else {},
            "device_id": self.device_id,
        }
        try:
            result["claims"] = self.client.claims() if lease_valid else {}
        except AuthClientError:
            result["claims"] = {}
        return result

    def apply(self, username: str, password: str, feishu_name: str = "") -> dict:
        if not self.enabled:
            return {"ok": False, "code": "auth_disabled", "message": "本地开发模式未启用登录"}
        return self._configured_client().apply(username, password, feishu_name)

    def login(self, username: str, password: str) -> tuple[dict, str]:
        if not self.enabled:
            return self.status(), ""
        response = self._configured_client().login(username, password)
        return response, self.set_cookie_header(self._new_session())

    def continue_session(self) -> tuple[dict, str]:
        if not self.enabled:
            return self.status(), ""
        if not self._lease_valid():
            raise AuthClientError("not_logged_in", "请先登录")
        header = self.set_cookie_header(self._new_session())
        return self.status(header), header

    def logout(self, cookie_header: str | None = None) -> str:
        token = self.parse_cookie(cookie_header)
        if self.enabled and self.client and self.client.access_token():
            self.client.logout()
        self._drop_sessions()
        return self.clear_cookie_header()

    def renew(self, cookie_header: str | None = None, *, force: bool = False) -> tuple[dict, str]:
        if not self.enabled:
            return self.status(cookie_header), ""
        token = self.parse_cookie(cookie_header)
        if not self._session_valid(token):
            raise AuthClientError("not_authenticated", "请先登录")
        result = self._configured_client().renew_if_due(force=force)
        self._last_renew_result = result
        return self.status(self.set_cookie_header(token)), self.set_cookie_header(token)

    def check_update(self) -> dict:
        if self.update_source == "share":
            return self._check_share_update()
        if not self.enabled:
            if self.client:
                return self.client.check_update_public(self.current_version, self.channel)
            return {"has_update": False, "current_version": self.current_version, "reason": "update_client_unavailable"}
        return self._configured_client().check_update(self.current_version, self.channel)

    @staticmethod
    def _version_key(value: str) -> tuple[int, ...]:
        text = str(value or "").strip()
        if not re.fullmatch(r"\d+(?:\.\d+){1,3}", text):
            return ()
        return tuple(int(part) for part in text.split("."))

    def _check_share_update(self) -> dict:
        if not self.update_share_path:
            raise AuthClientError("update_share_unconfigured", "共享更新目录未配置")
        root = Path(self.update_share_path)
        try:
            packages = list(root.glob("scrm-update-*.zip"))
        except OSError as exc:
            # A production desktop may already have an authenticated SMB
            # session.  Do not replace that session with a second WNet login:
            # Windows can reject the reconnect (often error 5/1219) even
            # though the UNC path is readable.  Only fall back to configured
            # credentials when the direct read really failed.
            try:
                self._connect_share()
                packages = list(root.glob("scrm-update-*.zip"))
            except (OSError, AuthClientError) as reconnect_error:
                raise AuthClientError(
                    "update_share_unavailable",
                    f"无法访问共享更新目录：{reconnect_error}",
                ) from reconnect_error
        candidates = []
        for package in packages:
            match = re.fullmatch(r"scrm-update-(\d+(?:\.\d+){1,3})\.zip", package.name, re.IGNORECASE)
            if not match:
                continue
            version = match.group(1)
            try:
                with zipfile.ZipFile(package) as archive:
                    names = [item.filename.replace("\\", "/") for item in archive.infolist() if not item.is_dir()]
                    if len(names) != len(set(names)) or set(names) != {"SCRM.exe", "manifest.json"}:
                        continue
                    manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
                    if manifest.get("product") != "AI-SCRM" or manifest.get("update_scope") != ["SCRM.exe"] or str(manifest.get("version") or "").strip() != version:
                        continue
            except (OSError, zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            candidates.append((self._version_key(version), version, package, manifest))
        if not candidates:
            return {"has_update": False, "current_version": self.current_version, "reason": "share_has_no_valid_package"}
        _key, version, package, manifest = max(candidates, key=lambda item: item[0])
        if self._version_key(version) <= self._version_key(self.current_version):
            return {"has_update": False, "current_version": self.current_version, "latest_version": version}
        digest = hashlib.sha256()
        try:
            with package.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise AuthClientError("update_share_unavailable", f"读取共享更新包失败：{exc}") from exc
        return {"has_update": True, "current_version": self.current_version, "latest_version": version, "package_path": str(package), "sha256": digest.hexdigest(), "release_notes": str(manifest.get("release_notes") or "共享目录中的 SCRM 更新"), "required": bool(manifest.get("required", False)), "source": "share"}

    @staticmethod
    def _share_connection_path(path: str) -> str:
        share_root = PureWindowsPath(path).anchor.rstrip("\\")
        return share_root if share_root.startswith("\\\\") else path

    def _connect_share(self) -> None:
        if not self.update_share_username or not self.update_share_password or not self.update_share_path:
            return
        if not sys.platform.startswith("win"):
            return
        try:
            import ctypes
            from ctypes import wintypes

            class NETRESOURCE(ctypes.Structure):
                _fields_ = [("dwScope", wintypes.DWORD), ("dwType", wintypes.DWORD), ("dwDisplayType", wintypes.DWORD), ("dwUsage", wintypes.DWORD), ("lpLocalName", wintypes.LPWSTR), ("lpRemoteName", wintypes.LPWSTR), ("lpComment", wintypes.LPWSTR), ("lpProvider", wintypes.LPWSTR)]

            remote_name = self._share_connection_path(self.update_share_path)
            resource = NETRESOURCE(0, 1, 0, 0, None, remote_name, None, None)
            result = ctypes.windll.mpr.WNetAddConnection2W(ctypes.byref(resource), self.update_share_password, self.update_share_username, 0)
            if result not in (0, 85, 1219):
                raise OSError(f"WNetAddConnection2W failed: {result}")
        except Exception as exc:
            raise AuthClientError("update_share_unavailable", f"无法连接共享更新目录：{exc}") from exc

    def browser_authorized(self, cookie_header: str | None) -> bool:
        if not self.enabled:
            return True
        token = self.parse_cookie(cookie_header)
        return self._session_valid(token) and self._lease_valid()

    def device_lease_authorized(self) -> bool:
        return self._lease_valid()

    def _restart_environment(self, install_dir: Path) -> tuple[Path, dict[str, str]]:
        """Recover managed-instance coordinates even if launcher env was lost."""
        environment = {
            key: str(os.environ[key])
            for key in RESTART_ENV_KEYS
            if key in os.environ and str(os.environ[key])
        }
        configured_base = environment.get("SCRM_BASE_DIR")
        candidates = []
        if configured_base:
            candidates.append(Path(configured_base))
        # A managed instance always keeps updates and its manifest under the
        # same base directory. This remains available even when the process
        # was started manually without the launcher's environment block.
        candidates.append(self.update_dir.parent)
        candidates.append(Path(install_dir))

        base_dir = Path(configured_base or install_dir).resolve()
        manifest = {}
        for candidate in candidates:
            path = candidate / "instance-manifest.json"
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(loaded, dict):
                manifest = loaded
                base_dir = Path(str(loaded.get("base_dir") or candidate)).resolve()
                break

        if manifest:
            recovered = {
                env_key: str(manifest.get(field) or "")
                for field, env_key in MANIFEST_RESTART_ENV.items()
            }
            recovered["SCRM_BASE_DIR"] = str(base_dir)
            db_path = recovered.get("SCRM_DB_PATH")
            if db_path:
                recovered["DB_PATH"] = db_path
            recovered["SCRM_CLIENT_STATE_FILE"] = str(base_dir / "state" / "runtime-client.json")
            recovered["SCRM_MANAGED_INSTANCE"] = "1"

            try:
                runtime_client = json.loads(
                    (base_dir / "state" / "runtime-client.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                runtime_client = {}
            if isinstance(runtime_client, dict):
                for field, env_key in {
                    "binding_id": "SCRM_BINDING_ID",
                    "client_id": "SCRM_CLIENT_ID",
                    "weling_user_id": "SCRM_WELING_USER_ID",
                    "feishu_name": "SCRM_FEISHU_NAME",
                    "feishu_open_id": "SCRM_FEISHU_OPEN_ID",
                }.items():
                    value = runtime_client.get(field)
                    if value not in (None, ""):
                        recovered[env_key] = str(value)

            # Explicit process environment is authoritative; recovered data
            # only fills coordinates that a manual launch omitted.
            environment = {**{k: v for k, v in recovered.items() if v}, **environment}
        return base_dir, environment

    def start_update(self, update: dict, *, install_dir: Path, updater_path: Path, pid: int) -> dict:
        """Download and verify an update, then start Update.exe.

        The caller should shut down the SCRM HTTP server after this returns.
        """
        if not update.get("has_update"):
            return update
        if not self._update_lock.acquire(blocking=False):
            raise AuthClientError("update_in_progress", "更新正在进行中，请勿重复操作")
        try:
            if self._update_started:
                raise AuthClientError("update_in_progress", "更新正在进行中，请勿重复操作")
            # The confirmation click may happen long after the initial check;
            # always resolve the newest approved package again.
            update = self.check_update()
            if not update.get("has_update"):
                return update
            from scrm_updater import download_verified_package, sha256_file

            url = str(update.get("download_url") or "").strip()
            sha256 = str(update.get("sha256") or "").strip().lower()
            version = str(update.get("latest_version") or "").strip()
            source_package = Path(str(update.get("package_path") or ""))
            parsed_url = urlparse(url)
            is_share = update.get("source") == "share" and bool(str(source_package))
            if len(sha256) != 64 or not re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
                raise AuthClientError("invalid_update", "更新包信息不完整")
            if not is_share and (parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc):
                raise AuthClientError("invalid_update", "更新包地址无效")
            self.update_dir.mkdir(parents=True, exist_ok=True)
            package_path = self.update_dir / f"scrm-update-{version}.zip"
            if is_share:
                temporary = package_path.with_suffix(".zip.part")
                try:
                    shutil.copyfile(source_package, temporary)
                    if sha256_file(temporary).lower() != sha256:
                        raise AuthClientError("invalid_update", "共享更新包校验失败")
                    temporary.replace(package_path)
                finally:
                    temporary.unlink(missing_ok=True)
            else:
                download_verified_package(url, sha256, package_path)
            # Update.exe must restart the exact runtime that requested the
            # update. In multi-account mode a bare SCRM.exe launch loses the
            # instance database, port, binding and PID ownership. Persist only
            # the non-secret runtime coordinates needed for an identical
            # restart; model and Feishu credentials remain in the packaged
            # config/local secret store and are never written here.
            base_dir, restart_env = self._restart_environment(install_dir)
            listen_host = str(restart_env.get("SCRM_LISTEN_HOST") or "127.0.0.1")
            probe_host = "127.0.0.1" if listen_host in {"", "0.0.0.0", "*"} else listen_host
            listen_port = int(restart_env.get("SCRM_LISTEN_PORT") or 18080)
            restart_state = {
                "cwd": str(base_dir),
                "env": restart_env,
                "health_url": f"http://{probe_host}:{listen_port}/api/auth/status",
                "pid_file": str(base_dir / "state" / "scrm.pid") if restart_env.get("SCRM_MANAGED_INSTANCE") == "1" else "",
            }
            restart_state_path = self.update_dir / f"restart-{pid}.json"
            restart_state_path.write_text(
                json.dumps(restart_state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            updater = Path(updater_path)
            if updater.exists() and updater.suffix.lower() == ".exe":
                command = [str(updater)]
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                command = [sys.executable, str(updater)]
                creationflags = 0
            command.extend(
                [
                    "--package",
                    str(package_path),
                    "--target-dir",
                    str(install_dir),
                    "--wait-pid",
                    str(pid),
                    "--expected-version",
                    version,
                    "--force-wait-seconds",
                    "10",
                    "--launch",
                    str(install_dir / "SCRM.exe"),
                    "--restart-state",
                    str(restart_state_path),
                ]
            )
            subprocess.Popen(command, cwd=str(install_dir), creationflags=creationflags)
            self._update_started = True
            return {**update, "package_path": str(package_path), "started": True}
        finally:
            self._update_lock.release()

    def renewal_loop(self, stop_event: threading.Event, interval_seconds: int = 300):
        while not stop_event.wait(max(30, int(interval_seconds))):
            if not self.enabled or not self.client or not self.client.access_token():
                continue
            try:
                self._last_renew_result = self.client.renew_if_due()
            except AuthClientError as exc:
                if exc.code == "network_unavailable":
                    self._last_renew_result = {"status": "offline_grace"}
                    continue
                self.client.clear_local_state()
                self._drop_sessions()
                self._last_renew_result = {"status": "revoked", "code": exc.code}
