"""Windows-local secret storage for the SCRM desktop application.

Secrets are never stored in ``customer_service_config.json``.  Environment
variables may override the encrypted values for deployment diagnostics, while
the normal desktop flow writes a single DPAPI-protected blob below the local
application data directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Mapping

from scrm_client_auth import _dpapi_protect, _dpapi_unprotect


SECRET_ENVIRONMENT = {
    "knowledge_review_secret": "KNOWLEDGE_REVIEW_SECRET",
    "image_recognition_token": "SCRM_IMAGE_RECOGNITION_TOKEN_UI",
    "feishu_handoff_app_secret": "FEISHU_HANDOFF_APP_SECRET",
    "feishu_verification_token": "SCRM_FEISHU_VERIFICATION_TOKEN",
    "feishu_app_secret": "FEISHU_APP_SECRET",
    "doris_password": "HIGH_INTENT_DORIS_PASSWORD",
    "oneservice_oa": "ONESERVICE_OA",
    "oneservice_ak": "ONESERVICE_AK",
    "smart_pick_agent_api_key": "SMART_PICK_AGENT_API_KEY",
}


def load_secret_env_file(path: Path) -> dict[str, str]:
    """Read only the allow-listed secret variables from a local dotenv file.

    This intentionally supports the small ``KEY=value`` subset needed by the
    desktop client. It does not expand variables or execute shell syntax.
    """
    path = Path(path)
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    allowed = set(SECRET_ENVIRONMENT.values())
    # The vision token is consumed directly by the image-recognition client,
    # but it still belongs to the same tightly allow-listed local dotenv file.
    allowed.update({"ZHUAN_AI_TOKEN", "TOKENHUB_CHAT_API_KEY"})
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise LocalSecretError("local credential env file cannot be read") from exc
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        if name not in allowed:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value.strip()
    return values


class LocalSecretError(RuntimeError):
    pass


class LocalSecretStore:
    """Persist a small allow-listed mapping using the current Windows user.

    ``protect`` and ``unprotect`` are injectable solely to keep the storage
    contract testable on non-Windows development hosts.  Production callers
    use DPAPI from :mod:`scrm_client_auth`.
    """

    def __init__(
        self,
        path: Path,
        *,
        environment: Mapping[str, str] | None = None,
        env_file: Path | None = None,
        protect: Callable[[bytes], bytes] = _dpapi_protect,
        unprotect: Callable[[bytes], bytes] = _dpapi_unprotect,
    ):
        self.path = Path(path)
        if environment is not None:
            self.environment = environment
        else:
            merged_environment: dict[str, str] = {}
            selected_env_file = env_file or os.environ.get("SCRM_ENV_FILE")
            if selected_env_file:
                merged_environment.update(load_secret_env_file(Path(selected_env_file)))
            # Explicit process variables remain the highest-precedence
            # deployment override, followed by the local env file.
            merged_environment.update(os.environ)
            self.environment = merged_environment
        self.protect = protect
        self.unprotect = unprotect

    @staticmethod
    def _validate_name(name: str) -> str:
        name = str(name or "").strip()
        if name not in SECRET_ENVIRONMENT:
            raise LocalSecretError("unsupported local secret name")
        return name

    def _load_file(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            payload = json.loads(self.unprotect(self.path.read_bytes()).decode("utf-8"))
        except Exception as exc:
            raise LocalSecretError("local credential store cannot be decrypted") from exc
        if not isinstance(payload, dict):
            raise LocalSecretError("local credential store is invalid")
        return {
            name: str(value)
            for name, value in payload.items()
            if name in SECRET_ENVIRONMENT and isinstance(value, str) and value
        }

    def get(self, name: str) -> str:
        name = self._validate_name(name)
        override = str(self.environment.get(SECRET_ENVIRONMENT[name]) or "").strip()
        if override:
            return override
        return self._load_file().get(name, "")

    def configured(self) -> dict[str, bool]:
        try:
            stored = self._load_file()
        except LocalSecretError:
            stored = {}
        return {
            name: bool(str(self.environment.get(env_name) or "").strip() or stored.get(name))
            for name, env_name in SECRET_ENVIRONMENT.items()
        }

    def update(self, values: Mapping[str, object], *, clear: list[str] | None = None) -> dict[str, bool]:
        if os.name != "nt" and self.protect is _dpapi_protect:
            raise LocalSecretError("local credentials can only be saved by the Windows SCRM client")
        current = self._load_file()
        for name, value in values.items():
            name = self._validate_name(name)
            text = str(value or "").strip()
            if text:
                current[name] = text
        for name in clear or []:
            current.pop(self._validate_name(name), None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        encoded = json.dumps(current, ensure_ascii=False, sort_keys=True).encode("utf-8")
        temporary.write_bytes(self.protect(encoded))
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)
        return self.configured()
