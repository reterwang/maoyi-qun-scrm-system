"""Incrementally sync local SCRM accounts and create one daily badcase run."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time as datetime_time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scrm_client_auth import AuthClient, AuthClientError  # noqa: E402
from scrm_cloud_sync import CloudSyncWorker  # noqa: E402


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "server_url": "http://127.0.0.1:18880",
    "data_root": str(
        Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        / "AI-SCRM"
    ),
    "timezone": "Asia/Shanghai",
    "analysis_days": 1,
    "batch_size": 100,
    "timeout_seconds": 20,
    "analysis_wait_seconds": 600,
    "auth_state_relative_path": "state/badcase-sync-auth.bin",
    "log_relative_path": "logs/badcase-daily-sync.log",
}
# ========================================================================


@dataclass(frozen=True)
class AccountSource:
    account_id: str
    account_name: str
    tenant_id: str
    client_id: str
    binding_id: str
    database_path: Path
    auth_state_path: Path
    app_version: str


def discover_accounts(data_root: Path) -> list[AccountSource]:
    """Discover managed account databases without reading backup directories."""
    instances_root = data_root / "multi-account" / "instances"
    accounts: list[AccountSource] = []
    seen_bindings: set[str] = set()
    for database_path in sorted(instances_root.glob("*/scrm-*/customer_service.db")):
        base_dir = database_path.parent
        config_path = base_dir / "customer_service_config.json"
        if not config_path.is_file():
            continue
        try:
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"无法读取账号配置：{config_path}") from exc
        binding_id = str(config.get("binding_id") or "").strip()
        if not binding_id:
            raise RuntimeError(f"账号缺少 binding_id：{base_dir}")
        if binding_id in seen_bindings:
            raise RuntimeError(f"发现重复 binding_id：{binding_id}")
        seen_bindings.add(binding_id)
        accounts.append(
            AccountSource(
                account_id=str(config.get("account_id") or base_dir.parent.name),
                account_name=str(config.get("feishu_name") or "").strip(),
                tenant_id=str(config.get("tenant_id") or "").strip(),
                client_id=str(config.get("client_id") or "").strip(),
                binding_id=binding_id,
                database_path=database_path,
                auth_state_path=base_dir / USER_CONFIG["auth_state_relative_path"],
                app_version=str(config.get("app_version") or "unknown"),
            )
        )
    return accounts


def completed_day_range(now: datetime, days: int = 1) -> tuple[int, int]:
    """Return the previous complete natural-day range in the supplied timezone."""
    count = max(1, int(days))
    end = datetime.combine(now.date(), datetime_time.min, tzinfo=now.tzinfo)
    start = end - timedelta(days=count)
    return int(start.timestamp()), int(end.timestamp())


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request_json(
    server_url: str,
    path: str,
    *,
    token: str = "",
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    body = None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        server_url.rstrip("/") + path,
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with _opener().open(request, timeout=max(3, timeout_seconds)) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"中央服务返回 HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"无法连接中央服务：{exc}") from exc
    result = json.loads(raw.decode("utf-8")) if raw else {}
    if not isinstance(result, dict):
        raise RuntimeError("中央服务返回了无效 JSON")
    return result


def auth_client(account: AccountSource, server_url: str, timeout_seconds: int) -> AuthClient:
    return AuthClient(
        server_url=server_url,
        state_path=account.auth_state_path,
        timeout_seconds=timeout_seconds,
        binding_id=account.binding_id,
    )


def provision_accounts(
    accounts: list[AccountSource],
    server_url: str,
    username: str,
    password: str,
    timeout_seconds: int,
) -> None:
    """Create DPAPI-protected per-binding sync sessions."""
    for account in accounts:
        client = auth_client(account, server_url, timeout_seconds)
        result = client.login(username, password)
        role = str((result.get("user") or {}).get("role") or "")
        if role != "admin":
            client.clear_local_state()
            raise RuntimeError("每日 Badcase 任务需要管理员同步身份")


def sync_account(account: AccountSource, server_url: str, batch_size: int, timeout_seconds: int) -> tuple[dict[str, Any], AuthClient]:
    client = auth_client(account, server_url, timeout_seconds)
    if not client.access_token():
        raise RuntimeError(f"账号 {account.account_id} 尚未初始化每日同步身份")
    try:
        client.renew_if_due()
    except AuthClientError as exc:
        raise RuntimeError(f"账号 {account.account_id} 的中央访问状态无效：{exc.message}") from exc
    request_json(
        server_url,
        "/api/sync/source",
        token=client.access_token(),
        method="POST",
        payload={
            "binding_id": account.binding_id,
            "account_id": account.account_id,
            "account_name": account.account_name,
            "tenant_id": account.tenant_id,
            "client_id": account.client_id,
        },
        timeout_seconds=timeout_seconds,
    )
    worker = CloudSyncWorker(
        database_path=account.database_path,
        endpoint_url=server_url.rstrip("/") + "/api/sync/batch",
        token_provider=client.access_token,
        current_version=account.app_version,
        enabled=True,
        interval_seconds=86400,
        batch_size=max(1, int(batch_size)),
        timeout_seconds=max(3, int(timeout_seconds)),
        binding_id=account.binding_id,
    )
    status = worker.sync_once()
    if status.get("state") != "online":
        raise RuntimeError(
            f"账号 {account.account_id} 同步失败：{status.get('last_error') or status.get('state')}"
        )
    return status, client


def ensure_analysis_run(
    server_url: str,
    token: str,
    range_start: int,
    range_end: int,
    timeout_seconds: int,
    wait_seconds: int,
) -> dict[str, Any]:
    runs = request_json(
        server_url,
        "/api/badcases/runs?limit=100",
        timeout_seconds=timeout_seconds,
    ).get("items") or []
    matching = next(
        (
            run
            for run in runs
            if int(run.get("range_start") or 0) == range_start
            and int(run.get("range_end") or 0) == range_end
        ),
        None,
    )
    if matching is None:
        matching = request_json(
            server_url,
            "/api/admin/badcases/runs",
            token=token,
            method="POST",
            payload={"start_at": range_start, "end_at": range_end},
            timeout_seconds=timeout_seconds,
        )
    run_id = int(matching.get("id") or 0)
    deadline = time.monotonic() + max(1, int(wait_seconds))
    while time.monotonic() < deadline:
        runs = request_json(
            server_url,
            "/api/badcases/runs?limit=100",
            timeout_seconds=timeout_seconds,
        ).get("items") or []
        current = next((run for run in runs if int(run.get("id") or 0) == run_id), matching)
        status = str(current.get("status") or "")
        if status in {"completed", "partial"}:
            return current
        if status == "failed":
            raise RuntimeError(f"Badcase 分析批次 {run_id} 失败：{current.get('error') or '未知原因'}")
        time.sleep(2)
    raise RuntimeError(f"等待 Badcase 分析批次 {run_id} 完成超时")


def configure_logging(data_root: Path) -> logging.Logger:
    log_path = data_root / USER_CONFIG["log_relative_path"]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("badcase-daily-sync")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="每日同步本地 SCRM 数据并生成 Badcase 分析批次")
    parser.add_argument("--server-url", default=USER_CONFIG["server_url"])
    parser.add_argument("--data-root", type=Path, default=Path(USER_CONFIG["data_root"]))
    parser.add_argument("--timezone", default=USER_CONFIG["timezone"])
    parser.add_argument("--analysis-days", type=int, default=USER_CONFIG["analysis_days"])
    parser.add_argument("--batch-size", type=int, default=USER_CONFIG["batch_size"])
    parser.add_argument("--timeout-seconds", type=int, default=USER_CONFIG["timeout_seconds"])
    parser.add_argument("--analysis-wait-seconds", type=int, default=USER_CONFIG["analysis_wait_seconds"])
    parser.add_argument("--provision", action="store_true", help="交互式初始化加密同步身份")
    parser.add_argument("--provision-from-env", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    data_root = args.data_root.expanduser().resolve()
    logger = configure_logging(data_root)
    accounts = discover_accounts(data_root)
    if not accounts:
        raise RuntimeError("未找到可同步的多账号 SCRM 数据库")

    if args.provision or args.provision_from_env:
        if args.provision_from_env:
            username = str(os.environ.get("SCRM_DAILY_SYNC_USERNAME") or "").strip()
            password = str(os.environ.get("SCRM_DAILY_SYNC_PASSWORD") or "")
        else:
            username = input("中央管理员账号：").strip()
            password = getpass.getpass("中央管理员密码：")
        if not username or not password:
            raise RuntimeError("中央管理员账号或密码为空")
        provision_accounts(accounts, args.server_url, username, password, args.timeout_seconds)
        logger.info("provisioned accounts=%d", len(accounts))
        print(json.dumps({"ok": True, "provisioned_accounts": len(accounts)}, ensure_ascii=False))
        return 0

    sync_results = []
    analysis_client: AuthClient | None = None
    for account in accounts:
        status, client = sync_account(account, args.server_url, args.batch_size, args.timeout_seconds)
        analysis_client = analysis_client or client
        sync_results.append(
            {
                "account_id": account.account_id,
                "rows_sent": int(status.get("last_rows_sent") or 0),
                "rows_changed": int(status.get("last_rows_changed") or 0),
            }
        )
    if analysis_client is None:
        raise RuntimeError("没有可用于创建分析批次的同步身份")
    user = analysis_client.user()
    if str(user.get("role") or "") != "admin":
        raise RuntimeError("同步身份没有创建 Badcase 批次的管理员权限")
    request_json(
        args.server_url,
        "/api/admin/sync/sources/reconcile",
        token=analysis_client.access_token(),
        method="POST",
        payload={"binding_ids": [account.binding_id for account in accounts]},
        timeout_seconds=args.timeout_seconds,
    )

    now = datetime.now(ZoneInfo(args.timezone))
    range_start, range_end = completed_day_range(now, args.analysis_days)
    run = ensure_analysis_run(
        args.server_url,
        analysis_client.access_token(),
        range_start,
        range_end,
        args.timeout_seconds,
        args.analysis_wait_seconds,
    )
    result = {
        "ok": True,
        "accounts": sync_results,
        "run": {
            "id": run.get("id"),
            "status": run.get("status"),
            "range_start": range_start,
            "range_end": range_end,
            "scanned": (run.get("coverage") or {}).get("reply_rows_in_range"),
            "analyzed": run.get("analyzed_replies"),
            "failed": run.get("failed_replies"),
        },
    }
    logger.info("daily sync completed %s", json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        try:
            root = Path(USER_CONFIG["data_root"])
            configure_logging(root).exception("daily sync failed: %s", exc)
        except Exception:
            pass
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
