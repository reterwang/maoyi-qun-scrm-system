"""Discover which 企微 account currently sits behind each V0 Client ID.

V0 assigns ``Client ID`` at runtime: it changes with login order, a
re-login, or a new instance.  Only ``user_id`` is stable per 企微 account,
so every binding must be resolved through this directory instead of a
stored Client ID.

``11035`` answers for one client at a time (``code=200`` with the account
payload when that client is logged in, ``403`` otherwise), so the
directory is built by probing a small contiguous Client ID range.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "probe_command": 11035,
    "max_client_id": 10,
    "probe_timeout_seconds": 4,
    "probe_workers": 4,
}
# ========================================================================

_SUCCESS_CODES = (None, "", 0, "0", 200, "200")


class WelingDirectoryError(Exception):
    pass


def _post(endpoint: str, payload: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        endpoint, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, */*"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8-sig", errors="replace")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise WelingDirectoryError("V0 返回了无法识别的账号状态") from exc
    return parsed if isinstance(parsed, dict) else {}


def probe_client(endpoint: str, client_id: int, *, timeout=None, post=_post) -> dict | None:
    """Return one logged-in client's identity, or ``None`` when unusable.

    A ``403``/``执行失败`` answer means that Client ID has no 企微 account
    attached right now; that is an expected, non-fatal probe result.
    """
    try:
        result = post(
            endpoint,
            {"client": int(client_id), "type": USER_CONFIG["probe_command"], "data": {}, "getData": True},
            float(timeout or USER_CONFIG["probe_timeout_seconds"]),
        )
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise WelingDirectoryError(f"V0 endpoint 不可连接：{endpoint}") from exc
    if result.get("code") not in _SUCCESS_CODES:
        return None
    data = result.get("data")
    if not isinstance(data, dict) or not str(data.get("user_id") or "").strip():
        return None
    return {
        "client_id": str(int(client_id)),
        "user_id": str(data["user_id"]).strip(),
        "username": str(data.get("username") or "").strip(),
        "acctid": str(data.get("acctid") or "").strip(),
        "corp_name": str(data.get("corp_name") or "").strip(),
    }


def probe_client_directory(endpoint: str, *, max_client_id=None, timeout=None, post=_post) -> list[dict]:
    """Probe Client IDs 1..N and return every logged-in 企微 account."""
    endpoint = str(endpoint).strip()
    if not endpoint:
        raise WelingDirectoryError("V0 endpoint 不能为空")
    limit = int(max_client_id or USER_CONFIG["max_client_id"])
    def read(client_id):
        try:
            return probe_client(endpoint, client_id, timeout=timeout, post=post), None
        except WelingDirectoryError as exc:
            return None, exc

    # An unused/old Client ID can hang while other logged-in clients answer.
    # Probe independently and keep stable Client ID order for the account picker.
    count = max(1, limit)
    with ThreadPoolExecutor(max_workers=min(USER_CONFIG["probe_workers"], count)) as workers:
        results = list(workers.map(read, range(1, count + 1)))
    reachable = any(error is None for _entry, error in results)
    if not reachable:
        raise WelingDirectoryError(f"V0 账号查询全部失败或超时：{endpoint}") from next(error for _entry, error in results if error)
    directory = [entry for entry, error in results if error is None and entry]
    return directory


def describe_directory(directory) -> str:
    if not directory:
        return "V0 当前没有已登录的企微账号"
    return "；".join(
        f"Client {entry['client_id']} -> {entry['username'] or entry['user_id']}({entry['user_id']})"
        for entry in directory
    )
