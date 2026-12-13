"""Per-instance Feishu notification targets and read-only group discovery."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from urllib.parse import quote, urlencode

from scrm_high_intent_adapters import HighIntentAdapterError

TARGET_FILENAME = "feishu_handoff_target.json"


class HandoffSettingsError(ValueError):
    """A notification target could not be read or validated."""


class HandoffTargetStore:
    def __init__(self, base_dir: Path):
        self.path = Path(base_dir) / TARGET_FILENAME

    def read(self) -> dict[str, str] | None:
        if not self.path.exists():
            return None
        try:
            target = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(target, dict) or not isinstance(target.get("chat_id"), str) or not target["chat_id"]:
                raise ValueError("invalid target")
            return {key: str(target.get(key) or "") for key in ("chat_id", "chat_name", "mention_open_id", "mention_name")}
        except (OSError, ValueError, TypeError) as exc:
            raise HandoffSettingsError("飞书通知配置无法读取，请重新选择群和通知人后保存") from exc

    def effective(self, config: dict) -> dict[str, Any]:
        saved = self.read()
        if saved is not None:
            return {**saved, "source": "instance"}
        return {
            "chat_id": str(config.get("feishu_handoff_chat_id") or ""),
            "chat_name": "当前通知群（点击刷新查看名称）",
            "mention_open_id": str(config.get("feishu_open_id") or config.get("feishu_handoff_mention_open_id") or ""),
            "mention_name": str(config.get("feishu_name") or ""),
            "source": "legacy",
        }

    def save(self, target: dict) -> dict[str, str]:
        value = {key: str(target.get(key) or "").strip() for key in ("chat_id", "chat_name", "mention_open_id", "mention_name")}
        if not re.fullmatch(r"oc_[A-Za-z0-9_-]+", value["chat_id"]):
            raise HandoffSettingsError("请选择有效的通知群")
        if value["mention_open_id"] and not re.fullmatch(r"ou_[A-Za-z0-9_-]+", value["mention_open_id"]):
            raise HandoffSettingsError("请选择有效的通知人")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, prefix=".feishu-target-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(value, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return value


class HandoffDirectory:
    """Use the notification app bot identity; never send or join a chat."""
    def __init__(self, client):
        self.client = client

    def _request(self, path: str) -> dict:
        try:
            return self.client.request("GET", path).get("data") or {}
        except HighIntentAdapterError as exc:
            code = str(exc.remote_code or "")
            suffix = f"（飞书错误码 {code}）" if code.isdigit() else ""
            raise HandoffSettingsError(
                "飞书读取失败，请检查机器人是否已入群，以及应用的群列表、群信息和群成员读取权限" + suffix
            ) from exc

    def _pages(self, path: str, params: dict):
        tokens = set()
        for _ in range(100):
            data = self._request(path + "?" + urlencode(params))
            yield from data.get("items") or []
            if not data.get("has_more"):
                return
            token = str(data.get("page_token") or "")
            if not token or token in tokens:
                raise HandoffSettingsError("飞书分页信息异常，请稍后刷新")
            tokens.add(token)
            params = {**params, "page_token": token}
        raise HandoffSettingsError("飞书列表过长，请检查应用群配置")

    def groups(self) -> list[dict[str, str]]:
        groups = {}
        for item in self._pages("/im/v1/chats", {"page_size": 100}):
            chat_id = str(item.get("chat_id") or "")
            if re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id):
                groups[chat_id] = {"chat_id": chat_id, "name": str(item.get("name") or "未命名群")}
        return sorted(groups.values(), key=lambda item: (item["name"], item["chat_id"]))

    @staticmethod
    def _chat_path(chat_id: str) -> str:
        if not re.fullmatch(r"oc_[A-Za-z0-9_-]+", str(chat_id)):
            raise HandoffSettingsError("请选择有效的通知群")
        return "/im/v1/chats/" + quote(chat_id, safe="")

    def members(self, chat_id: str) -> list[dict[str, str]]:
        path = self._chat_path(chat_id)
        members = {}
        for item in self._pages(path + "/members", {"member_id_type": "open_id", "page_size": 100}):
            member_id = str(item.get("member_id") or "")
            if re.fullmatch(r"ou_[A-Za-z0-9_-]+", member_id):
                members[member_id] = {"open_id": member_id, "name": str(item.get("name") or "未命名成员")}
        return sorted(members.values(), key=lambda item: (item["name"], item["open_id"]))

    def check(self, chat_id: str, open_id: str) -> dict[str, str]:
        path = self._chat_path(chat_id)
        if not re.fullmatch(r"ou_[A-Za-z0-9_-]+", str(open_id)):
            raise HandoffSettingsError("请选择通知人；通知人需要在所选群内")
        chat = self._request(path)
        membership = self._request(path + "/members/is_in_chat")
        if membership.get("is_in_chat") is not True:
            raise HandoffSettingsError("机器人不在这个群内，请先将同一个应用机器人加入该群")
        person = next((item for item in self.members(chat_id) if item["open_id"] == open_id), None)
        if person is None:
            raise HandoffSettingsError("通知人不在所选群内，请刷新成员列表后重新选择")
        return {"chat_id": chat_id, "chat_name": str(chat.get("name") or "未命名群"),
                "mention_open_id": open_id, "mention_name": person["name"]}
