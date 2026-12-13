import base64
import ctypes
import hashlib
import json
import os
import platform
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "request_timeout_seconds": 15,
    "state_file_name": "auth_state.bin",
    "default_server_url": "http://192.168.24.70:18880",
}
# ========================================================================


class AuthClientError(RuntimeError):
    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data: bytes):
    buffer = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _dpapi_protect(data: bytes) -> bytes:
    if os.name != "nt":
        return b"plain-v1:" + data
    input_blob, input_buffer = _blob(data)
    output_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        "AI-SCRM auth state",
        None,
        None,
        None,
        0,
        ctypes.byref(output_blob),
    ):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    if data.startswith(b"plain-v1:"):
        return data[len(b"plain-v1:") :]
    if os.name != "nt":
        raise OSError("protected auth state is only supported on Windows")
    input_blob, input_buffer = _blob(data)
    output_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(output_blob),
    ):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def get_device_id() -> str:
    machine_guid = ""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                machine_guid = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except OSError:
            pass
    source = "|".join(
        [
            machine_guid,
            platform.node(),
            platform.machine(),
            os.environ.get("USERNAME", ""),
        ]
    )
    return "win-" + hashlib.sha256(source.encode("utf-8", "ignore")).hexdigest()


def _error_from_payload(payload, status=None):
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        return AuthClientError(str(detail.get("code") or "request_failed"), str(detail.get("message") or "请求失败"), status)
    if isinstance(payload, dict):
        return AuthClientError(str(payload.get("code") or "request_failed"), str(payload.get("message") or "请求失败"), status)
    return AuthClientError("request_failed", "请求失败", status)


class AuthClient:
    def __init__(
        self,
        server_url: str,
        state_path: Path,
        public_key_b64: str = "",
        timeout_seconds: int = USER_CONFIG["request_timeout_seconds"],
        bypass_proxy: bool = True,
        transport=None,
        device_id: str = "",
        binding_id: str = "",
    ):
        self.server_url = str(server_url or USER_CONFIG["default_server_url"]).strip().rstrip("/")
        self.state_path = Path(state_path)
        self.configured_public_key = str(public_key_b64 or "").strip()
        self.timeout_seconds = max(3, int(timeout_seconds))
        self.bypass_proxy = bool(bypass_proxy)
        self.transport = transport
        self.device_id = str(device_id or get_device_id())
        self.binding_id = str(binding_id or "").strip()
        self.state = self._load_state()

    def _opener(self):
        if self.bypass_proxy:
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener()

    def _request(self, path: str, method="GET", payload=None, token=""):
        if self.transport is not None:
            return self.transport(path=path, method=method, payload=payload, token=token)
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            self.server_url + path,
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with self._opener().open(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                payload = {}
            raise _error_from_payload(payload, exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AuthClientError("network_unavailable", f"鉴权服务暂时不可访问：{exc}") from exc

    def _load_state(self):
        if not self.state_path.exists():
            return {}
        try:
            return json.loads(_dpapi_unprotect(self.state_path.read_bytes()).decode("utf-8"))
        except Exception:
            return {}

    def _save_state(self, state):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.state_path.with_suffix(".tmp")
        temp_path.write_bytes(_dpapi_protect(json.dumps(state, ensure_ascii=False).encode("utf-8")))
        os.replace(temp_path, self.state_path)

    def _public_key(self):
        configured = self.configured_public_key or str(self.state.get("server_public_key") or "")
        response = self._request("/api/auth/public-key")
        received = str(response.get("public_key") or "").strip()
        if not received:
            raise AuthClientError("missing_public_key", "鉴权服务没有返回签名公钥")
        if configured and not secrets.compare_digest(configured, received):
            raise AuthClientError("public_key_mismatch", "鉴权服务签名公钥不匹配")
        if not configured:
            self.state["server_public_key"] = received
            self._save_state(self.state)
        return received

    def _verify_token(self, token: str):
        parts = str(token or "").split(".")
        if len(parts) != 3 or parts[0] != "v1":
            raise AuthClientError("invalid_token", "登录凭证格式无效")
        try:
            public_key_b64 = self.configured_public_key or self.state.get("server_public_key") or self._public_key()
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            public_key = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(public_key_b64 + "=" * (-len(public_key_b64) % 4)))
            public_key.verify(
                base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4)),
                f"v1.{parts[1]}".encode("ascii"),
            )
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8"))
        except AuthClientError:
            raise
        except Exception as exc:
            raise AuthClientError("invalid_token", "登录凭证签名无效") from exc
        if int(claims.get("exp") or 0) <= int(time.time()):
            raise AuthClientError("token_expired", "登录凭证已过期")
        if claims.get("device_id") != self.device_id:
            raise AuthClientError("device_mismatch", "当前电脑不是绑定设备")
        if claims.get("binding_id") != self.binding_id:
            raise AuthClientError("binding_mismatch", "当前实例不是绑定空间")
        return claims

    def apply(self, username: str, password: str, feishu_name: str = ""):
        if not self.binding_id:
            raise AuthClientError("binding_required", "实例绑定空间不能为空")
        return self._request(
            "/api/auth/apply",
            method="POST",
            payload={
                "username": username,
                "password": password,
                "device_id": self.device_id,
                "binding_id": self.binding_id,
                "device_name": platform.node(),
                "feishu_name": str(feishu_name or "").strip(),
            },
        )

    def login(self, username: str, password: str):
        if not self.binding_id:
            raise AuthClientError("binding_required", "实例绑定空间不能为空")
        public_key = self._public_key()
        response = self._request(
            "/api/auth/login",
            method="POST",
            payload={
                "username": username,
                "password": password,
                "device_id": self.device_id,
                "binding_id": self.binding_id,
                "device_name": platform.node(),
            },
        )
        self.state.update(
            {
                "access_token": response["access_token"],
                "user": response.get("user") or {},
                "server_public_key": public_key,
                "saved_at": int(time.time()),
            }
        )
        self._save_state(self.state)
        self._verify_token(response["access_token"])
        return response

    def logout(self):
        token = str(self.state.get("access_token") or "")
        if token:
            try:
                self._request("/api/auth/logout", method="POST", payload={}, token=token)
            except AuthClientError:
                pass
        self.clear_local_state()

    def clear_local_state(self):
        self.state = {}
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass

    def renew_if_due(self, force: bool = False):
        token = str(self.state.get("access_token") or "")
        if not token:
            raise AuthClientError("not_logged_in", "尚未登录")
        claims = self._verify_token(token)
        if not force and int(claims.get("refresh_after") or 0) > int(time.time()):
            return {"status": "online", "user": self.state.get("user") or {}, "claims": claims}
        try:
            response = self._request("/api/auth/renew", method="POST", payload={}, token=token)
            self.state["access_token"] = response["access_token"]
            self.state["user"] = response.get("user") or self.state.get("user") or {}
            self.state["saved_at"] = int(time.time())
            self._save_state(self.state)
            return {"status": "renewed", "user": self.state["user"], "claims": self._verify_token(response["access_token"])}
        except AuthClientError as exc:
            if exc.code == "network_unavailable" and int(claims.get("exp") or 0) > int(time.time()):
                return {"status": "offline_grace", "user": self.state.get("user") or {}, "claims": claims}
            raise

    def has_valid_lease(self) -> bool:
        token = str(self.state.get("access_token") or "")
        if not token:
            return False
        try:
            self._verify_token(token)
            return True
        except AuthClientError:
            return False

    def user(self):
        return self.state.get("user") or {}

    def access_token(self):
        return str(self.state.get("access_token") or "")

    def claims(self):
        token = self.access_token()
        if not token:
            raise AuthClientError("not_logged_in", "尚未登录")
        return self._verify_token(token)

    def check_update(self, current_version: str, channel: str = "stable"):
        token = self.access_token()
        if not token:
            raise AuthClientError("not_logged_in", "尚未登录")
        return self._request(
            f"/api/update/check?current_version={urllib.parse.quote(current_version)}&channel={urllib.parse.quote(channel)}",
            token=token,
        )

    def check_update_public(self, current_version: str, channel: str = "stable"):
        return self._request(
            f"/api/update/check-public?current_version={urllib.parse.quote(current_version)}&channel={urllib.parse.quote(channel)}"
        )
