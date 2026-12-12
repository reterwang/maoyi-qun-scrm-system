"""Personal WeChat HTTP transport for Weiling (separate from WeCom commands).

This module does not enable callbacks or automatic replies. Callers must bind a
stable wxid and re-resolve its online client before each send.
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request


class PersonalWeChatError(RuntimeError):
    """The personal channel could not safely complete a request."""


def personal_endpoint(endpoint: str, operation: str) -> str:
    """Build a personal endpoint from the configured Weiling HTTP address."""
    parsed = urllib.parse.urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("微灵地址必须是无凭据和查询参数的 HTTP(S) 地址")
    if operation not in {"Clients", "ExecCommand"}:
        raise ValueError("不支持的个人微信接口")
    return urllib.parse.urlunsplit((
        parsed.scheme, parsed.netloc, f"/api/PersonalWeChat/{operation}", "", "",
    ))


def _identifier(value: object, label: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise PersonalWeChatError(f"{label} 无效")
    text = str(value).strip()
    if not text or len(text) > 256 or any(c.isspace() or ord(c) < 32 for c in text):
        raise PersonalWeChatError(f"{label} 无效")
    return text


class PersonalWeChatClient:
    """Use the documented personal HTTP protocol without automatic retries."""

    def __init__(self, endpoint: str, *, timeout: float = 4, opener=None):
        self.clients_url = personal_endpoint(endpoint, "Clients")
        self.command_url = personal_endpoint(endpoint, "ExecCommand")
        if not 0 < timeout <= 30:
            raise ValueError("timeout 必须在 0 到 30 秒之间")
        self.timeout = timeout
        self.opener = opener or urllib.request.urlopen

    def _request(self, url: str, payload: dict | None = None) -> dict:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url, data=body, method="GET" if payload is None else "POST",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise PersonalWeChatError("个人微信响应过大")
            result = json.loads(raw.decode("utf-8-sig"))
        except (OSError, http.client.HTTPException, urllib.error.URLError, UnicodeError, ValueError):
            # Avoid exposing URLs, remote messages, or customer payloads.
            raise PersonalWeChatError("个人微信接口请求失败，未自动重试") from None
        if not isinstance(result, dict) or str(result.get("code")) != "200":
            raise PersonalWeChatError("微灵个人微信接口未返回成功状态")
        return result

    def online_clients(self) -> list[dict]:
        """Return validated online identities from PersonalWeChat/Clients."""
        rows = self._request(self.clients_url).get("data")
        if not isinstance(rows, list):
            raise PersonalWeChatError("个人微信账号目录格式不受支持")
        clients = []
        for row in rows:
            if not isinstance(row, dict):
                raise PersonalWeChatError("个人微信账号目录条目无效")
            if row.get("isOnline") not in (True, 1, "true", "1"):
                continue
            clients.append({
                "channel": "personal",
                "client_id": _identifier(row.get("clientId"), "Client ID"),
                "user_id": _identifier(row.get("wxId"), "微信账号"),
                "username": str(row.get("nickname") or ""),
            })
        return clients

    def send_text(self, *, account_wxid: str, recipient_wxid: str, text: str) -> dict:
        """Resolve one online account and send text once; timeout is ambiguous.

        Both private wxids and group @chatroom identifiers are supported. The
        caller owns authorization, conversation binding and delivery policy.
        """
        account = _identifier(account_wxid, "绑定微信账号")
        recipient = _identifier(recipient_wxid, "接收微信账号")
        if recipient.startswith(("S:", "R:", "SIM:")):
            raise PersonalWeChatError("个人微信不能使用企微或模拟会话 ID")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("发送文本不能为空")
        directory = self.online_clients()
        matches = [row for row in directory if row["user_id"] == account]
        if len(matches) != 1:
            raise PersonalWeChatError("绑定微信账号离线或存在多个匹配，拒绝发送")
        client_id = matches[0]["client_id"]
        if sum(row["client_id"] == client_id for row in directory) != 1:
            raise PersonalWeChatError("个人微信 Client ID 存在冲突，拒绝发送")
        result = self._request(self.command_url, {
            # wxid is explicitly supported by Weiling. Use the stable identity
            # so a recycled port between discovery and send cannot switch accounts.
            "client": account, "action": "send_text_msg",
            "data": {"wxid": recipient, "msg": text},
        })
        inner = result.get("data")
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                inner = None
        confirmed = isinstance(inner, dict)
        if confirmed:
            # v1.10.1 uses errCode=1; it is not a zero-based error code.
            # If both dialects occur, neither may contradict success.
            confirmed = "code" in inner or "errCode" in inner
            if "code" in inner:
                confirmed = confirmed and not isinstance(inner["code"], bool) and str(inner["code"]) in {"0", "1", "200"}
            if "errCode" in inner:
                confirmed = confirmed and not isinstance(inner["errCode"], bool) and str(inner["errCode"]) == "1"
            if "account_wxid" in inner:
                confirmed = confirmed and inner["account_wxid"] == account
        if not confirmed:
            raise PersonalWeChatError("个人微信未确认指令成功，请核对结果后再决定是否重发")
        return result
