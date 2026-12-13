import base64
import hmac
import json
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import Header, HTTPException, Request

from .config import Settings


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def signed_claims(token: str, public_key: str) -> dict[str, Any]:
    try:
        version, payload_encoded, signature_encoded = token.split(".", 2)
        if version != "v1":
            raise ValueError("unsupported token version")
        key = Ed25519PublicKey.from_public_bytes(_decode(public_key))
        key.verify(_decode(signature_encoded), f"v1.{payload_encoded}".encode("ascii"))
        claims = json.loads(_decode(payload_encoded).decode("utf-8"))
        if claims.get("iss") != "scrm-admin" or int(claims.get("exp") or 0) <= int(time.time()):
            raise ValueError("expired or invalid token")
        if not str(claims.get("binding_id") or "").strip() or not str(claims.get("username") or "").strip():
            raise ValueError("missing account scope")
        return claims
    except Exception as exc:
        raise HTTPException(status_code=401, detail="登录凭证无效或已过期") from exc


def signed_scope(token: str, settings: Settings) -> dict[str, str]:
    """Validate the short-lived scope token issued by the SCRM workbench."""
    if (settings.weknora_enabled or settings.knowledge_business_groups_json != "[]") and (
        len(settings.knowledge_review_secret) < 32 or settings.knowledge_review_secret == "local-knowledge-review-secret"
    ):
        raise HTTPException(status_code=503, detail="共享知识范围凭证需要配置独立强密钥")
    try:
        encoded, signature = str(token or "").split(".", 1)
        expected = hmac.new(
            settings.knowledge_review_secret.encode("utf-8"), encoded.encode("ascii"), "sha256"
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        payload = json.loads(_decode(encoded).decode("utf-8"))
        if float(payload.get("exp") or 0) <= time.time():
            raise ValueError("expired token")
        account_id = str(payload.get("account_id") or "").strip()
        binding_id = str(payload.get("binding_id") or "").strip()
        if not account_id or not binding_id:
            raise ValueError("missing account scope")
        return {"account_id": account_id, "binding_id": binding_id}
    except Exception as exc:
        raise HTTPException(status_code=401, detail="知识审核范围凭证无效或已过期") from exc


def record_context(account_id: str = "", binding_id: str = "", token: str = "") -> dict[str, str]:
    """Read optional legacy labels without treating the token as authorization."""
    labels = {}
    try:
        encoded = token.split(".", 1)[0]
        if encoded and len(encoded) <= 16384:
            payload = json.loads(_decode(encoded))
            if isinstance(payload, dict):
                labels = payload
    except (ValueError, TypeError, UnicodeError):
        pass
    return {
        "account_id": str(account_id or labels.get("account_id") or "anonymous").strip() or "anonymous",
        "binding_id": str(binding_id or labels.get("binding_id") or "public").strip() or "public",
    }


async def generation_context(request: Request) -> dict[str, str]:
    """Optional record labels; absent or expired credentials never block access."""
    return record_context(
        request.query_params.get("account_id", ""),
        request.query_params.get("binding_id", ""),
        request.query_params.get("review_token", "") or request.headers.get("X-Knowledge-Review-Token", ""),
    )


async def require_review_identity(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    review_token = request.query_params.get("review_token", "") or request.headers.get(
        "X-Knowledge-Review-Token", ""
    )
    if settings.weknora_enabled or settings.knowledge_business_groups_json != "[]":
        return chat_identity(settings, authorization, review_token)
    if review_token:
        return signed_scope(review_token, settings)
    if not settings.knowledge_review_auth_required:
        # Local test mode intentionally exposes the local fixture queue, including
        # records created before account-scoped review was enabled.
        return {"account_id": "", "binding_id": ""}
    if not settings.scrm_admin_public_key.strip():
        raise HTTPException(status_code=503, detail="知识审核账号隔离未配置 SCRM Admin 公钥")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="请先登录")
    claims = signed_claims(authorization[7:].strip(), settings.scrm_admin_public_key.strip())
    return {
        "account_id": str(claims["username"]).strip(),
        "binding_id": str(claims["binding_id"]).strip(),
    }


def chat_identity(settings: Settings, authorization: str | None, review_token: str) -> dict[str, str]:
    """Require a verified principal before resolving shared knowledge memberships."""
    if review_token:
        # The short-lived scope token is the authoritative credential for
        # Runtime chat and knowledge-review calls. A cloud-sync Bearer may be
        # stale or belong to another auth contract; validating it here would
        # turn an otherwise valid scoped request into a misleading 401.
        return signed_scope(review_token, settings)
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="共享知识检索需要登录")
    if not settings.scrm_admin_public_key.strip():
        raise HTTPException(status_code=503, detail="共享知识身份校验未配置")
    claims = signed_claims(authorization[7:].strip(), settings.scrm_admin_public_key.strip())
    return {"account_id": str(claims["username"]).strip(), "binding_id": str(claims["binding_id"]).strip()}
