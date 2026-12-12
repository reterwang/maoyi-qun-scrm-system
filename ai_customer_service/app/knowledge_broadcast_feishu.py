"""Application-bot group discovery and delivery; credentials stay on the server."""

import json
import re

import httpx


class BroadcastFeishuError(RuntimeError):
    pass


class BroadcastFeishuClient:
    BASE_URL = "https://open.feishu.cn/open-apis"

    def __init__(self, settings):
        self.settings = settings

    def _request(self, client, method: str, path: str, **kwargs) -> dict:
        try:
            response = client.request(method, self.BASE_URL + path, **kwargs)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("code") != 0:
                raise BroadcastFeishuError("飞书请求失败，请检查应用权限和机器人群成员身份")
            return payload
        except (httpx.HTTPError, ValueError):
            raise BroadcastFeishuError("飞书连接失败，请检查服务端网络及应用配置") from None

    def _authorize(self, client) -> None:
        if not (self.settings.knowledge_broadcast_app_id and self.settings.knowledge_broadcast_app_secret):
            raise BroadcastFeishuError("服务端未配置播报应用的 App ID 和 App Secret")
        payload = self._request(client, "POST", "/auth/v3/tenant_access_token/internal", json={
            "app_id": self.settings.knowledge_broadcast_app_id,
            "app_secret": self.settings.knowledge_broadcast_app_secret,
        })
        token = payload.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise BroadcastFeishuError("飞书应用授权失败")
        client.headers["Authorization"] = "Bearer " + token

    def groups(self) -> list[dict]:
        with httpx.Client(timeout=15) as client:
            self._authorize(client)
            result, seen, token = {}, set(), ""
            for _ in range(100):
                params = {"page_size": 100}
                if token:
                    params["page_token"] = token
                data = self._request(client, "GET", "/im/v1/chats", params=params).get("data") or {}
                for item in data.get("items") or []:
                    chat_id = str(item.get("chat_id") or "")
                    if re.fullmatch(r"oc_[A-Za-z0-9_-]{1,128}", chat_id):
                        result[chat_id] = {"chat_id": chat_id, "name": str(item.get("name") or chat_id)[:200]}
                if not data.get("has_more"):
                    return sorted(result.values(), key=lambda x: (x["name"], x["chat_id"]))
                token = str(data.get("page_token") or "")
                if not token or token in seen:
                    break
                seen.add(token)
        raise BroadcastFeishuError("群列表未完整读取，请稍后刷新")

    def check(self, chat_id: str) -> dict:
        if not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,128}", chat_id):
            raise ValueError("请选择有效的群聊")
        with httpx.Client(timeout=15) as client:
            self._authorize(client)
            data = self._request(client, "GET", f"/im/v1/chats/{chat_id}").get("data") or {}
            membership = self._request(client, "GET", f"/im/v1/chats/{chat_id}/members/is_in_chat").get("data") or {}
            if membership.get("is_in_chat") is not True:
                raise BroadcastFeishuError("播报机器人不在该群，请先将机器人加入群聊")
            return {"chat_id": chat_id, "name": str(data.get("name") or chat_id)[:200], "in_chat": True}

    def send(self, chat_id: str, text: str, report: dict) -> dict:
        with httpx.Client(timeout=15) as client:
            self._authorize(client)
            self._request(client, "POST", "/im/v1/messages", params={"receive_id_type": "chat_id"}, json={
                "receive_id": chat_id, "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            })
        return {"sent": True, "date": report["date"], "report": report, "text": text}
