"""Concrete Windows adapters for the high-intent proactive pipeline.

The module contains fixed, reviewable integrations only.  Feishu rules may
change validated values, but cannot supply SQL, URLs, table names, credentials
or Weiling command types.
"""
from __future__ import annotations

import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping


ONESERVICE_BASE_URL = "https://oneservice.zhuanspirit.com/sqlTask"
ONESERVICE_PHONE_TABLE = "hdp_zhuanzhuan_rawdb_global.raw_mysql_dbzz_hero_hero_user_info_full_1h"
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
UID_RE = re.compile(r"^\d+$")


class HighIntentAdapterError(RuntimeError):
    def __init__(self, message: str, status: int = 502, remote_code: str = ""):
        super().__init__(message)
        self.status = status
        self.remote_code = str(remote_code or "")


def _feishu_tls_context() -> ssl.SSLContext:
    """Use TLS 1.2 for Feishu because some local network paths reject newer negotiation."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


def feishu_cell_text(value: object) -> str:
    if isinstance(value, list):
        return ",".join(feishu_cell_text(item) for item in value)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or value.get("id") or "").strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    # Feishu returns numeric zero and boolean false as real JSON scalars;
    # using ``value or ''`` would erase legitimate rule values and flags.
    if value is None:
        return ""
    return str(value).strip()


class FeishuBaseClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        timeout_seconds: int = 20,
        transport: Callable[..., object] | None = None,
    ):
        self.app_id = str(app_id or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self.timeout_seconds = max(3, int(timeout_seconds))
        self.transport = transport
        self._token = ""
        self._token_expires_at = 0.0
        if not self.app_id or not self.app_secret:
            raise HighIntentAdapterError("飞书应用凭据未配置", 503)

    def _raw_request(self, method: str, url: str, payload: object = None, headers: Mapping[str, str] | None = None) -> object:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        request_headers = {"Accept": "application/json", **dict(headers or {})}
        if payload is not None:
            request_headers["Content-Type"] = "application/json; charset=utf-8"
        if self.transport is not None:
            return self.transport(method=method, url=url, body=body, headers=request_headers, timeout=self.timeout_seconds)
        request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
        for attempt in range(3):
            try:
                with urllib.request.urlopen(
                    request,
                    timeout=self.timeout_seconds,
                    context=_feishu_tls_context(),
                ) as response:
                    raw = response.read()
                break
            except urllib.error.HTTPError as exc:
                feishu_code = ""
                feishu_message = ""
                try:
                    error_payload = json.loads(exc.read().decode("utf-8", "replace"))
                    feishu_code = str(error_payload.get("code") or "") if isinstance(error_payload, dict) else ""
                    feishu_message = str(error_payload.get("msg") or error_payload.get("message") or "") if isinstance(error_payload, dict) else ""
                except (OSError, json.JSONDecodeError):
                    pass
                suffix = f"，飞书错误码 {feishu_code}" if feishu_code else ""
                detail = f"：{feishu_message}" if feishu_message else ""
                raise HighIntentAdapterError(f"飞书接口请求失败（HTTP {exc.code}{suffix}）{detail}", 502, feishu_code) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == 2:
                    raise HighIntentAdapterError("飞书接口暂时不可访问", 503) from exc
                # The local network occasionally ends a TLS handshake early.
                # Retry only transport failures; an HTTP response is final.
                time.sleep(0.4 * (attempt + 1))
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HighIntentAdapterError("飞书接口返回了无效数据", 502) from exc

    @staticmethod
    def _check(payload: object, operation: str) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise HighIntentAdapterError(f"{operation}返回格式无效", 502)
        if int(payload.get("code") or 0) != 0:
            code = str(payload.get("code") or "unknown")
            message = str(payload.get("msg") or payload.get("message") or "").strip()
            detail = f"：{message}" if message else ""
            raise HighIntentAdapterError(f"{operation}失败（飞书错误码 {code}）{detail}", 502, code)
        return payload

    def tenant_token(self) -> str:
        if self._token and self._token_expires_at > time.time() + 60:
            return self._token
        payload = self._check(
            self._raw_request(
                "POST",
                "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                {"app_id": self.app_id, "app_secret": self.app_secret},
            ),
            "获取飞书访问令牌",
        )
        token = str(payload.get("tenant_access_token") or "").strip()
        if not token:
            raise HighIntentAdapterError("飞书没有返回访问令牌", 502)
        self._token = token
        self._token_expires_at = time.time() + max(120, int(payload.get("expire") or 7200))
        return token

    def request(self, method: str, path: str, payload: object = None) -> dict[str, Any]:
        token = self.tenant_token()
        result = self._raw_request(
            method,
            "https://open.feishu.cn/open-apis" + path,
            payload,
            {"Authorization": f"Bearer {token}"},
        )
        return self._check(result, "飞书 Base 操作")

    def download_media(self, file_token: str, *, max_bytes: int = 25 * 1024 * 1024) -> bytes:
        """Download one Base attachment with the same app identity."""
        token = str(file_token or "").strip()
        if not token:
            raise HighIntentAdapterError("飞书附件缺少 file_token", 400)
        limit = max(1, int(max_bytes))
        request = urllib.request.Request(
            "https://open.feishu.cn/open-apis/drive/v1/medias/"
            + urllib.parse.quote(token, safe="")
            + "/download",
            headers={"Authorization": f"Bearer {self.tenant_token()}"},
            method="GET",
        )
        for attempt in range(3):
            try:
                with urllib.request.urlopen(
                    request,
                    timeout=self.timeout_seconds,
                    context=_feishu_tls_context(),
                ) as response:
                    declared = int(response.headers.get("Content-Length") or 0)
                    if declared > limit:
                        raise HighIntentAdapterError("飞书附件超过允许大小", 413)
                    raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise HighIntentAdapterError("飞书附件超过允许大小", 413)
                if not raw:
                    raise HighIntentAdapterError("飞书附件内容为空", 502)
                return raw
            except urllib.error.HTTPError as exc:
                raise HighIntentAdapterError(f"下载飞书附件失败（HTTP {exc.code}）", 502) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == 2:
                    raise HighIntentAdapterError("飞书附件暂时无法下载", 503) from exc
                time.sleep(0.4 * (attempt + 1))
        raise HighIntentAdapterError("飞书附件暂时无法下载", 503)

    def records(self, base_token: str, table_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = ""
        while True:
            query = {"page_size": "500"}
            if page_token:
                query["page_token"] = page_token
            suffix = urllib.parse.urlencode(query)
            payload = self.request("GET", f"/bitable/v1/apps/{base_token}/tables/{table_id}/records?{suffix}")
            data = payload.get("data") or {}
            rows = data.get("items") or []
            items.extend(row for row in rows if isinstance(row, dict))
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise HighIntentAdapterError("飞书分页响应缺少 page_token", 502)

    def fields(self, base_token: str, table_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = ""
        while True:
            query = {"page_size": "100"}
            if page_token:
                query["page_token"] = page_token
            payload = self.request(
                "GET",
                f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields?{urllib.parse.urlencode(query)}",
            )
            data = payload.get("data") or {}
            items.extend(item for item in (data.get("items") or []) if isinstance(item, dict))
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise HighIntentAdapterError("飞书字段分页响应缺少 page_token", 502)

    def tables(self, base_token: str) -> list[dict[str, Any]]:
        """Return the tables in one Base app, following Feishu pagination."""
        items: list[dict[str, Any]] = []
        page_token = ""
        while True:
            query = {"page_size": "100"}
            if page_token:
                query["page_token"] = page_token
            payload = self.request("GET", f"/bitable/v1/apps/{base_token}/tables?{urllib.parse.urlencode(query)}")
            data = payload.get("data") or {}
            items.extend(item for item in (data.get("items") or []) if isinstance(item, dict))
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise HighIntentAdapterError("飞书表分页响应缺少 page_token", 502)

    def create_table(self, base_token: str, table_name: str, fields: list[Mapping[str, Any]]) -> str:
        """Create an operational table with a deliberately small text schema."""
        payload = self.request(
            "POST",
            f"/bitable/v1/apps/{base_token}/tables",
            {"table": {"name": str(table_name), "fields": [dict(field) for field in fields]}},
        )
        data = payload.get("data") or {}
        # The current App Table API returns ``data.table_id``.  Keep the
        # nested fallback solely for older compatible transports used by
        # existing callers; do not mistake a successfully-created table for a
        # failed request just because its response has the current shape.
        table_id = str(data.get("table_id") or ((data.get("table") or {}).get("table_id")) or "")
        if not table_id:
            raise HighIntentAdapterError("飞书创建数据表未返回 table_id", 502)
        return table_id

    def batch_create(self, base_token: str, table_id: str, records: list[dict[str, Any]]) -> None:
        for offset in range(0, len(records), 200):
            self.request(
                "POST",
                f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_create",
                {"records": records[offset : offset + 200]},
            )

    def batch_update(self, base_token: str, table_id: str, records: list[dict[str, Any]]) -> None:
        for offset in range(0, len(records), 200):
            self.request(
                "POST",
                f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_update",
                {"records": records[offset : offset + 200]},
            )

    def batch_delete(self, base_token: str, table_id: str, record_ids: list[str]) -> None:
        for offset in range(0, len(record_ids), 200):
            self.request(
                "POST",
                f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_delete",
                {"records": [str(value) for value in record_ids[offset : offset + 200] if value]},
            )

    def create_field(self, base_token: str, table_id: str, field_name: str, field_type: int = 1, property: Mapping[str, Any] | None = None) -> None:
        self.request(
            "POST", f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields",
            {"field_name": str(field_name), "type": int(field_type), **({"property": property} if property else {})},
        )

    def rename_field(self, base_token: str, table_id: str, field_id: str, field_name: str, field: Mapping[str, Any] | None = None) -> None:
        """Rename an existing Base field without altering values or type."""
        payload: dict[str, Any] = {"field_name": str(field_name)}
        if field:
            payload["type"] = int(field.get("type") or 1)
            if isinstance(field.get("property"), Mapping):
                payload["property"] = dict(field["property"])
        self.request(
            "PUT", f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields/{urllib.parse.quote(str(field_id), safe='')}",
            payload,
        )

    def delete_field(self, base_token: str, table_id: str, field_id: str) -> None:
        self.request(
            "DELETE",
            f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields/{urllib.parse.quote(str(field_id), safe='')}",
        )

    def check_record_write_permissions(self, base_token: str, table_id: str) -> None:
        """Check create/update scopes with empty batches; no records are changed."""
        operations = (
            ("create", "base:record:create", "batch_create"),
            ("update", "base:record:update", "batch_update"),
        )
        for _operation, scope, endpoint in operations:
            try:
                self.request(
                    "POST",
                    f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/{endpoint}",
                    {"records": []},
                )
            except HighIntentAdapterError as exc:
                if exc.remote_code == "99991672":
                    raise HighIntentAdapterError(f"客户维表 Base 缺少飞书应用权限 {scope}", 403, exc.remote_code) from exc
                # A business-validation error for an empty batch means the
                # request passed the scope gate, which is all this probe tests.
                if exc.remote_code:
                    continue
                raise


class DorisQueryAdapter:
    def __init__(
        self,
        config: Mapping[str, object],
        password: str,
        *,
        connector: Callable[..., object] | None = None,
    ):
        self.config = config
        self.password = str(password or "")
        self.connector = connector

    def query(self, sql: str) -> list[dict[str, Any]]:
        host = str(self.config.get("high_intent_doris_host") or "").strip()
        user = str(self.config.get("high_intent_doris_user") or "").strip()
        database = str(self.config.get("high_intent_doris_database") or "").strip()
        if not host or not user or not self.password:
            raise HighIntentAdapterError("Doris 本地连接信息未配置", 503)
        try:
            port = int(self.config.get("high_intent_doris_port") or 9030)
            timeout = max(5, int(self.config.get("high_intent_doris_timeout_seconds") or 120))
        except (TypeError, ValueError) as exc:
            raise HighIntentAdapterError("Doris 端口或超时配置无效", 400) from exc
        connector = self.connector
        if connector is None:
            try:
                import pymysql
            except ImportError as exc:
                raise HighIntentAdapterError("Windows 安装包缺少 PyMySQL", 503) from exc
            connector = pymysql.connect
        kwargs = {
            "host": host,
            "port": port,
            "user": user,
            "password": self.password,
            "charset": "utf8mb4",
            "connect_timeout": min(timeout, 30),
            "read_timeout": timeout,
            "write_timeout": min(timeout, 30),
            "autocommit": True,
        }
        if database:
            kwargs["database"] = database
        try:
            connection = connector(**kwargs)
            try:
                cursor = connection.cursor()
                try:
                    cursor.execute(sql)
                    columns = [str(item[0]) for item in (cursor.description or [])]
                    rows = cursor.fetchall()
                finally:
                    cursor.close()
            finally:
                connection.close()
        except HighIntentAdapterError:
            raise
        except Exception as exc:
            raise HighIntentAdapterError("Doris 查询失败，请检查本地连接和 SQL 权限", 502) from exc
        return [dict(zip(columns, row)) for row in rows]


class OneServicePhoneResolver:
    def __init__(
        self,
        oa: str,
        access_key: str,
        *,
        timeout_seconds: int = 120,
        poll_interval_seconds: float = 3,
        max_polls: int = 40,
        transport: Callable[..., object] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        before_request: Callable[[], None] | None = None,
    ):
        self.oa = str(oa or "").strip()
        self.access_key = str(access_key or "").strip()
        self.timeout_seconds = max(5, int(timeout_seconds))
        self.poll_interval_seconds = max(0, float(poll_interval_seconds))
        self.max_polls = max(1, int(max_polls))
        self.transport = transport
        self.sleeper = sleeper
        self.before_request = before_request

    def _request(self, method: str, url: str, form: Mapping[str, str] | None = None) -> object:
        if self.before_request is not None:
            self.before_request()
        body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
        if self.transport is not None:
            return self.transport(method=method, url=url, body=body, headers=headers, timeout=self.timeout_seconds)
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise HighIntentAdapterError(f"One-Service 请求失败（HTTP {exc.code}）", 502) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, socket.gaierror) or getattr(reason, "winerror", None) == 11001:
                raise HighIntentAdapterError("One-Service 域名无法解析，请连接公司网络并使用内网 DNS", 503) from exc
            raise HighIntentAdapterError("One-Service 暂时不可访问", 503) from exc
        except (TimeoutError, OSError) as exc:
            raise HighIntentAdapterError("One-Service 暂时不可访问", 503) from exc
        text = raw.decode("utf-8", "replace")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    @staticmethod
    def _phone_sql(uids: Iterable[str]) -> str:
        values = [str(uid) for uid in uids]
        if not values or any(not UID_RE.fullmatch(uid) for uid in values):
            raise HighIntentAdapterError("One-Service UID 列表无效", 400)
        return (
            "add jar viewfs://58-cluster/home/hdp_58dp/udf/B2BDecUDF.jar;\n"
            "create temporary function decryptPhone as 'ColaUDF.B2BHeroDecryptUDF';\n"
            "select uid, decryptPhone(mobile) as mobile\n"
            f"from {ONESERVICE_PHONE_TABLE}\n"
            "where dt = current_date\n"
            f"  and uid in ({','.join(values)});\n"
        )

    @staticmethod
    def _task_id(payload: object) -> str:
        if not isinstance(payload, dict):
            return ""
        data = ((payload.get("respData") or {}).get("data") or {}) if isinstance(payload.get("respData"), dict) else {}
        task_id = str(
            (data.get("execute_id") if isinstance(data, dict) else "")
            or payload.get("taskId")
            or payload.get("id")
            or ""
        ).strip()
        if task_id:
            return task_id
        # The existing One-Service skill can receive its task ID in ``msg``.
        # Restrict this fallback to a compact ID so a human error message can
        # never be inserted into a follow-up request URL.
        message = str(payload.get("msg") or "").strip()
        return message if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", message) else ""

    @staticmethod
    def _task_status(payload: object) -> str:
        if not isinstance(payload, dict):
            return ""
        response = payload.get("respData") or {}
        tasks = response.get("data") if isinstance(response, dict) else None
        if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict):
            return str(tasks[0].get("status") or "")
        return str(response.get("taskStatus") or "") if isinstance(response, dict) else ""

    def _resolve_group(self, uids: list[str]) -> dict[str, str]:
        submit = self._request(
            "POST",
            ONESERVICE_BASE_URL + "/submit",
            {"sql": self._phone_sql(uids), "oaName58": self.oa, "accessKey": self.access_key},
        )
        task_id = self._task_id(submit)
        if not task_id:
            raise HighIntentAdapterError("One-Service 未返回任务 ID", 502)
        status = ""
        for attempt in range(self.max_polls):
            progress = self._request("GET", ONESERVICE_BASE_URL + "/queryTaskProgress/" + urllib.parse.quote(task_id))
            status = self._task_status(progress)
            if re.search(r"UNSUCCESS|FAIL|ERROR", status, re.I):
                raise HighIntentAdapterError("One-Service 手机号任务执行失败", 502)
            if re.search(r"SUCCESS", status, re.I):
                break
            if attempt + 1 < self.max_polls:
                self.sleeper(self.poll_interval_seconds)
        else:
            raise HighIntentAdapterError("One-Service 手机号任务超时", 504)
        downloaded = self._request("GET", ONESERVICE_BASE_URL + "/downloadTaskResult/" + urllib.parse.quote(task_id))
        lines = downloaded.get("respData") if isinstance(downloaded, dict) else None
        if not isinstance(lines, list):
            raise HighIntentAdapterError("One-Service 手机号结果格式无效", 502)
        expected = set(uids)
        result: dict[str, str] = {}
        for line in lines:
            text = str(line or "").strip()
            if not text or re.fullmatch(r"uid\s+mobile", text, re.I):
                continue
            parts = text.split("\t") if "\t" in text else re.split(r"\s+", text)
            if len(parts) >= 2 and parts[0] in expected and PHONE_RE.fullmatch(parts[1]):
                result[parts[0]] = parts[1]
        return result

    def probe(self) -> None:
        """Verify DNS/TLS/HTTP reachability without submitting a SQL task."""
        self._request("GET", ONESERVICE_BASE_URL + "/queryTaskProgress/scrm-connectivity-probe")

    def resolve(self, uids: Iterable[str]) -> dict[str, str]:
        if not self.oa or not self.access_key:
            raise HighIntentAdapterError("One-Service OA/AK 未配置", 503)
        unique = list(dict.fromkeys(str(uid).strip() for uid in uids if UID_RE.fullmatch(str(uid).strip())))
        result: dict[str, str] = {}
        for offset in range(0, len(unique), 200):
            result.update(self._resolve_group(unique[offset : offset + 200]))
        return result


class FeishuCustomerDimensionSink:
    """Strict projection of local customer lifecycle state to ``客户维表``.

    The Base table is intentionally small and human-readable.  It is not a
    second execution database: SQLite remains responsible for locks, retries,
    rule snapshots and contact identifiers.  Runtime code validates the exact
    approved schema before every read or write and will never add a column,
    rename a field, migrate a legacy table, or create a select option.
    """

    CONNECTION_STATUS_OPTIONS = (
        "待建联",
        "搜索中",
        "申请已提交",
        "已建联",
        "待人工确认",
        "建联失败",
        "手机号异常",
        "已停用",
    )
    # ``wechat_status`` remains an input-only bridge while callers move to
    # ``connection_status``.  These aliases are never looked up in Feishu.
    CONNECTION_STATUS_DISPLAY = {
        "未添加": "待建联",
        "已添加": "已建联",
        "添加失败": "建联失败",
    }
    TOUCH_STAGE_OPTIONS = (
        "未建联",
        "待触达",
        "T",
        "T+1",
        "T+2",
        "T+3~6",
        "T+7~13 唤醒",
        "T+14~20 沉默",
        "T+21~30 低活",
        "T+30+ 流失",
        "已停止（客户回复）",
        "流程完成",
        "异常待处理",
        "已停用",
    )
    DELIVERY_CHANNEL_OPTIONS = ("私聊", "群聊")
    FIELD_SPECS: tuple[tuple[str, str, int], ...] = (
        ("uid", "UID", 1),
        ("nickname", "买家昵称", 1),
        ("phone", "手机号", 1),
        ("wechat_id", "微信id", 1),
        ("delivery_channel", "发送渠道", 3),
        ("group_conversation_id", "群聊ID", 1),
        ("customer_tags", "客户标签", 4),
        ("connection_status", "建联状态", 3),
        ("last_interaction_at", "最近互动时间", 5),
        ("touch_stage_status", "触达阶段状态", 3),
        ("batch_id", "加人批次ID", 1),
        ("connected_at", "建联确认时间", 5),
        ("status_updated_at", "状态更新时间", 5),
        ("sync_status", "同步状态", 1),
        ("error_summary", "异常摘要", 1),
        ("synced_at", "最后同步时间", 5),
    )
    FIELD_KEYS = tuple(spec[0] for spec in FIELD_SPECS)
    FIELD_NAMES = tuple(spec[1] for spec in FIELD_SPECS)
    FIELD_TYPES = {key: field_type for key, _name, field_type in FIELD_SPECS}
    DATETIME_KEYS = frozenset({"last_interaction_at", "connected_at", "status_updated_at", "synced_at"})
    DATETIME_PROPERTY = {
        "date_formatter": "yyyy-MM-dd HH:mm",
        "auto_fill": False,
    }
    WRITE_KEYS = frozenset(FIELD_KEYS) - {"uid"}

    def __init__(self, client: FeishuBaseClient, base_token: str, table_id: str):
        self.client = client
        self.base_token = str(base_token or "").strip()
        self.table_id = str(table_id or "").strip()
        if not self.base_token or not self.table_id:
            raise HighIntentAdapterError("客户维表 Base 未配置", 503)

    @classmethod
    def schema_definition(cls) -> list[dict[str, Any]]:
        """Return the only schema an explicit ``客户维表`` provision may use.

        Feishu makes the first field of a newly-created table its primary
        field, so ``UID`` must remain first in this list.
        """
        result: list[dict[str, Any]] = []
        for key, name, field_type in cls.FIELD_SPECS:
            field: dict[str, Any] = {"field_name": name, "type": field_type}
            if key == "customer_tags":
                # Tags are deliberately operator-defined.  Runtime only
                # validates existing options and never publishes new ones.
                field["property"] = {"options": []}
            elif key == "connection_status":
                field["property"] = {
                    "options": [
                        {"name": value, "color": index}
                        for index, value in enumerate(cls.CONNECTION_STATUS_OPTIONS)
                    ]
                }
            elif key == "touch_stage_status":
                field["property"] = {
                    "options": [
                        {"name": value, "color": index}
                        for index, value in enumerate(cls.TOUCH_STAGE_OPTIONS)
                    ]
                }
            elif key == "delivery_channel":
                field["property"] = {
                    "options": [
                        {"name": value, "color": index}
                        for index, value in enumerate(cls.DELIVERY_CHANNEL_OPTIONS)
                    ]
                }
            elif key in cls.DATETIME_KEYS:
                # The table is used to sort and follow up at an exact moment,
                # not merely by calendar date.
                field["property"] = dict(cls.DATETIME_PROPERTY)
            result.append(field)
        return result

    @staticmethod
    def _field_name(field: Mapping[str, Any]) -> str:
        return str(field.get("field_name") or field.get("name") or "").strip()

    @staticmethod
    def _option_names(field: Mapping[str, Any]) -> tuple[str, ...]:
        property_value = field.get("property")
        if not isinstance(property_value, Mapping):
            return ()
        options = property_value.get("options")
        if not isinstance(options, list):
            return ()
        names = []
        for option in options:
            raw_name = option.get("name") if isinstance(option, Mapping) else option
            name = str(raw_name or "").strip()
            if name:
                names.append(name)
        return tuple(names)

    @classmethod
    def _raise_schema_error(cls, detail: str) -> None:
        raise HighIntentAdapterError(f"客户维表 schema 不匹配：{detail}", 409)

    def validate_schema(self) -> dict[str, dict[str, Any]]:
        """Validate that every approved field exists with the approved type.

        Feishu's API does not guarantee field-list ordering, so the visual
        left-to-right order is configured on the new table view rather than
        inferred from a read response.  Columns beyond the approved set are
        tolerated: operators legitimately add their own columns to the same
        table, and this adapter only ever reads and writes the approved keys
        (see ``_write_values``), so an unknown column can be neither read nor
        overwritten.  Every approved column is still required to be present
        with the exact expected name and type.
        """
        fields = self.client.fields(self.base_token, self.table_id)
        if len(fields) < len(self.FIELD_SPECS):
            self._raise_schema_error(f"至少应有 {len(self.FIELD_SPECS)} 列，实际为 {len(fields)} 列")
        fields_by_name: dict[str, Mapping[str, Any]] = {}
        for field in fields:
            name = self._field_name(field)
            if not name or name in fields_by_name:
                self._raise_schema_error(f"字段名必须唯一且非空：{name or '空'}")
            fields_by_name[name] = field
        lookup: dict[str, dict[str, Any]] = {}
        for key, expected_name, expected_type in self.FIELD_SPECS:
            field = fields_by_name.get(expected_name)
            if field is None:
                self._raise_schema_error(f"缺少字段：{expected_name}")
            actual_name = self._field_name(field)
            try:
                actual_type = int(field.get("type") or 0)
            except (TypeError, ValueError):
                actual_type = 0
            if actual_name != expected_name or actual_type != expected_type:
                self._raise_schema_error(
                    f"{expected_name} 类型应为 {expected_type}，实际为 {actual_name or '空'}（类型 {actual_type}）"
                )
            if key == "uid":
                if not field.get("is_primary"):
                    self._raise_schema_error("UID 必须是主字段")
            elif field.get("is_primary"):
                self._raise_schema_error(f"{expected_name} 不能是主字段")
            lookup[key] = {**field, "resolved_name": actual_name}

        # Option order is a Base display concern, not a data contract: the
        # adapter only ever writes option names it already knows.  Operators
        # legitimately reorder columns and add their own options (e.g. a manual
        # "仅调研" state) to the same field, so require containment rather than
        # equality.  Every approved option must still exist, otherwise a write
        # would be rejected by Feishu for an unknown option name.
        status_options = set(self._option_names(lookup["connection_status"]))
        missing_status = [name for name in self.CONNECTION_STATUS_OPTIONS if name not in status_options]
        if missing_status:
            self._raise_schema_error("建联状态缺少批准选项：" + "、".join(missing_status))
        touch_options = set(self._option_names(lookup["touch_stage_status"]))
        missing_touch = [name for name in self.TOUCH_STAGE_OPTIONS if name not in touch_options]
        if missing_touch:
            self._raise_schema_error("触达阶段状态缺少批准选项：" + "、".join(missing_touch))
        channel_options = set(self._option_names(lookup["delivery_channel"]))
        missing_channels = [name for name in self.DELIVERY_CHANNEL_OPTIONS if name not in channel_options]
        if missing_channels:
            self._raise_schema_error("发送渠道缺少批准选项：" + "、".join(missing_channels))
        for key in self.DATETIME_KEYS:
            property_value = lookup[key].get("property")
            formatter = str(property_value.get("date_formatter") or "") if isinstance(property_value, Mapping) else ""
            if (
                formatter != self.DATETIME_PROPERTY["date_formatter"]
                or not isinstance(property_value, Mapping)
                or property_value.get("auto_fill") is not False
            ):
                self._raise_schema_error(
                    f"{lookup[key]['resolved_name']} 必须使用 {self.DATETIME_PROPERTY['date_formatter']} 且关闭自动填写"
                )
        return lookup

    def ensure_schema(self) -> list[str]:
        """Deprecated compatibility name; runtime validation never creates fields."""
        self.validate_schema()
        return []

    def configured_customer_tags(self) -> set[str]:
        """Return existing tag options; runtime never creates an option."""
        lookup = self.validate_schema()
        return set(self._option_names(lookup["customer_tags"]))

    @staticmethod
    def _has_value(value: object) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple, set, frozenset, dict)):
            return bool(value)
        return True

    @classmethod
    def _connection_status(cls, value: object) -> str:
        status = str(value or "").strip()
        status = cls.CONNECTION_STATUS_DISPLAY.get(status, status)
        if status not in cls.CONNECTION_STATUS_OPTIONS:
            raise HighIntentAdapterError(f"建联状态未配置：{status or '空'}", 409)
        return status

    @classmethod
    def _touch_stage_status(cls, value: object) -> str:
        status = str(value or "").strip()
        if status not in cls.TOUCH_STAGE_OPTIONS:
            raise HighIntentAdapterError(f"触达阶段状态未配置：{status or '空'}", 409)
        return status

    @classmethod
    def _delivery_channel(cls, value: object) -> str:
        channel = str(value or "").strip()
        if channel not in cls.DELIVERY_CHANNEL_OPTIONS:
            raise HighIntentAdapterError(f"发送渠道未配置：{channel or '空'}", 409)
        return channel

    @classmethod
    def _customer_tags(cls, field: Mapping[str, Any], value: object) -> list[str]:
        if isinstance(value, str):
            tags = [value.strip()] if value.strip() else []
        elif isinstance(value, (list, tuple, set, frozenset)):
            tags = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise HighIntentAdapterError("客户标签必须是文本或文本列表", 400)
        if not tags:
            return []
        configured = set(cls._option_names(field))
        unknown = [tag for tag in tags if tag not in configured]
        if unknown:
            raise HighIntentAdapterError(f"客户标签存在未配置选项：{', '.join(unknown)}", 409)
        return list(dict.fromkeys(tags))

    @staticmethod
    def _datetime_cell(value: object) -> int:
        if isinstance(value, datetime):
            return int(value.timestamp() * 1000)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            timestamp = float(value)
            return int(timestamp if abs(timestamp) >= 10**11 else timestamp * 1000)
        text = str(value or "").strip()
        if not text:
            raise HighIntentAdapterError("日期时间不能为空", 400)
        if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            return FeishuCustomerDimensionSink._datetime_cell(float(text))
        try:
            return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError as exc:
            raise HighIntentAdapterError(f"日期时间格式无效：{text}", 400) from exc

    def _cell(self, key: str, field: Mapping[str, Any], value: object) -> object:
        if key == "connection_status":
            return self._connection_status(value)
        if key == "touch_stage_status":
            return self._touch_stage_status(value)
        if key == "delivery_channel":
            return self._delivery_channel(value)
        if key == "customer_tags":
            return self._customer_tags(field, value)
        if key in self.DATETIME_KEYS:
            return self._datetime_cell(value)
        return str(value).strip() if isinstance(value, str) else value

    def _normalise_customer(self, customer: Mapping[str, Any]) -> dict[str, object] | None:
        uid = str(customer.get("uid") or "").strip()
        if not UID_RE.fullmatch(uid):
            return None
        result: dict[str, object] = {"uid": uid}
        for key in self.WRITE_KEYS:
            value = customer.get(key)
            if key == "customer_tags" and key in customer:
                # An explicit empty list clears only tags selected by the
                # caller's merge policy; omitted remains "do not touch".
                result[key] = value
                continue
            if key == "connection_status" and not self._has_value(value):
                # Input-only compatibility for existing local lifecycle rows;
                # it does not permit an old Base column to be read or written.
                value = customer.get("wechat_status")
            if self._has_value(value):
                result[key] = value
        return result

    def _normalise_customers(self, customers: Iterable[Mapping[str, Any]]) -> list[dict[str, object]]:
        by_uid: dict[str, dict[str, object]] = {}
        for customer in customers:
            if not isinstance(customer, Mapping):
                continue
            item = self._normalise_customer(customer)
            if not item:
                continue
            previous = by_uid.get(str(item["uid"]))
            if previous:
                previous.update(item)
            else:
                by_uid[str(item["uid"])] = item
        return list(by_uid.values())

    def _existing_by_uid(self, uid_field: Mapping[str, Any]) -> dict[str, str]:
        records: dict[str, str] = {}
        uid_name = str(uid_field["resolved_name"])
        for row in self.client.records(self.base_token, self.table_id):
            fields = row.get("fields") or {}
            uid = feishu_cell_text(fields.get(uid_name))
            if not uid:
                continue
            record_id = str(row.get("record_id") or "").strip()
            if not UID_RE.fullmatch(uid) or not record_id:
                raise HighIntentAdapterError("客户维表存在无效 UID 记录", 409)
            if uid in records:
                records[uid] = ""
            else:
                records[uid] = record_id
        return records

    def _write_values(self, lookup: Mapping[str, Mapping[str, Any]], customer: Mapping[str, object], *, include_uid: bool) -> dict[str, object]:
        values: dict[str, object] = {}
        for key in self.FIELD_KEYS:
            if key == "uid" and not include_uid:
                continue
            if key not in customer or (key != "customer_tags" and not self._has_value(customer[key])):
                continue
            field = lookup[key]
            values[str(field["resolved_name"])] = self._cell(key, field, customer[key])
        return values

    def upsert(self, customers: Iterable[Mapping[str, Any]], *, preserve_existing_state: bool = False) -> dict:
        """Create or update customers by immutable UID using approved fields only.

        ``preserve_existing_state`` is retained only for caller compatibility.
        SQLite is now authoritative for state, so the flag has no effect.
        Blank values are omitted from updates and therefore cannot erase a
        manually maintained value.
        """
        del preserve_existing_state
        lookup = self.validate_schema()
        rows = self._normalise_customers(customers)
        report = {"created": 0, "updated": 0, "skipped": 0, "skipped_uids": [], "status": "completed"}
        if not rows:
            return report
        existing = self._existing_by_uid(lookup["uid"])
        creates: list[dict[str, Any]] = []
        updates: list[dict[str, Any]] = []
        for customer in rows:
            uid = str(customer["uid"])
            if uid in existing and not existing[uid]:
                report["skipped_uids"].append(uid)
                continue
            record_id = existing.get(uid)
            if record_id:
                values = self._write_values(lookup, customer, include_uid=False)
                if values:
                    updates.append({"record_id": record_id, "fields": values})
                continue
            if "connection_status" not in customer:
                customer = {**customer, "connection_status": "待建联"}
            creates.append({"fields": self._write_values(lookup, customer, include_uid=True)})
        if creates:
            self.client.batch_create(self.base_token, self.table_id, creates)
        if updates:
            self.client.batch_update(self.base_token, self.table_id, updates)
        report.update(created=len(creates), updated=len(updates), skipped=len(report["skipped_uids"]))
        if report["skipped"]:
            report["status"] = "partial"
        return report

    def read(self) -> list[dict[str, Any]]:
        lookup = self.validate_schema()
        uid_name = str(lookup["uid"]["resolved_name"])
        seen: set[str] = set()
        duplicates: set[str] = set()
        result: list[dict[str, Any]] = []
        for row in self.client.records(self.base_token, self.table_id):
            values = row.get("fields") or {}
            uid = feishu_cell_text(values.get(uid_name))
            if not uid:
                continue
            if not UID_RE.fullmatch(uid):
                raise HighIntentAdapterError("客户维表存在无效 UID 记录", 409)
            if uid in seen:
                duplicates.add(uid)
                continue
            seen.add(uid)
            item: dict[str, Any] = {"record_id": str(row.get("record_id") or ""), "uid": uid}
            for key in self.WRITE_KEYS:
                field = lookup[key]
                value = values.get(str(field["resolved_name"]))
                if key == "customer_tags":
                    item[key] = [str(tag).strip() for tag in value] if isinstance(value, list) else ([] if value in (None, "") else [feishu_cell_text(value)])
                else:
                    item[key] = feishu_cell_text(value)
            result.append(item)
        return [item for item in result if item["uid"] not in duplicates]

    def update_state(self, record_id: str, fields_by_key: Mapping[str, object]) -> dict[str, Any]:
        """Project non-empty approved state fields for one existing record."""
        lookup = self.validate_schema()
        payload = dict(fields_by_key)
        if not self._has_value(payload.get("connection_status")) and self._has_value(payload.get("wechat_status")):
            payload["connection_status"] = payload["wechat_status"]
        values = self._write_values(lookup, payload, include_uid=False)
        if values:
            self.client.batch_update(self.base_token, self.table_id, [{"record_id": str(record_id), "fields": values}])
        return next((row for row in self.read() if row.get("record_id") == str(record_id)), {})


class PickRecordCustomerDimensionSink(FeishuCustomerDimensionSink):
    """Read and complete pick-record routing without the shared owner ledger."""

    OWNER_FIELDS = {
        "owner_name": "负责企微",
        "owner_user_id": "负责企微ID",
    }
    PROFILE_KEYS = (
        "nickname",
        "phone",
        "wechat_id",
        "connection_status",
        "last_interaction_at",
        "touch_stage_status",
        "batch_id",
        "connected_at",
        "status_updated_at",
    )

    def validate_schema(self) -> dict[str, dict[str, Any]]:
        lookup = super().validate_schema()
        fields = {
            self._field_name(field): field
            for field in self.client.fields(self.base_token, self.table_id)
        }
        for key, name in self.OWNER_FIELDS.items():
            field = fields.get(name)
            if not field or int(field.get("type") or 0) != 1:
                self._raise_schema_error(f"缺少文本字段：{name}")
            lookup[key] = {**field, "resolved_name": name}
        return lookup

    def _strict_rows(
        self,
        lookup: Mapping[str, Mapping[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        raw_rows = self.client.records(self.base_token, self.table_id)
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        uid_name = str(lookup["uid"]["resolved_name"])
        for raw in raw_rows:
            values = raw.get("fields") if isinstance(raw.get("fields"), Mapping) else {}
            uid = feishu_cell_text(values.get(uid_name))
            if not uid:
                continue
            record_id = str(raw.get("record_id") or "").strip()
            if not UID_RE.fullmatch(uid) or not record_id:
                raise HighIntentAdapterError("客户维表存在无效 UID 记录", 409)
            if uid in seen:
                raise HighIntentAdapterError("客户维表 UID 必须唯一", 409)
            seen.add(uid)
            item: dict[str, Any] = {"record_id": record_id, "uid": uid}
            for key in self.WRITE_KEYS:
                value = values.get(str(lookup[key]["resolved_name"]))
                if key == "customer_tags":
                    item[key] = [str(tag).strip() for tag in value] if isinstance(value, list) else []
                else:
                    item[key] = feishu_cell_text(value)
            for key, name in self.OWNER_FIELDS.items():
                item[key] = feishu_cell_text(values.get(name))
            rows.append(item)
        return rows, raw_rows

    def synchronize(
        self,
        *,
        group_conversation_id: str = "",
        owner_name: str = "",
        owner_user_id: str = "",
        local_profiles: Iterable[Mapping[str, Any]] = (),
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Fill empty route/profile cells, then return a fresh strict snapshot."""
        lookup = self.validate_schema()
        rows, _raw_rows = self._strict_rows(lookup)
        profiles = {
            str(item.get("uid") or "").strip(): item
            for item in local_profiles
            if isinstance(item, Mapping) and UID_RE.fullmatch(str(item.get("uid") or "").strip())
        }
        route = {
            "delivery_channel": "群聊" if group_conversation_id else "",
            "group_conversation_id": str(group_conversation_id or "").strip(),
            "owner_name": str(owner_name or "").strip(),
            "owner_user_id": str(owner_user_id or "").strip(),
        }
        updates: list[dict[str, Any]] = []
        for row in rows:
            fields: dict[str, object] = {}
            profile = profiles.get(row["uid"], {})
            current_channel = str(row.get("delivery_channel") or "").strip()
            route_candidates = route if current_channel in {"", "群聊"} else {}
            candidates = {
                **{key: profile.get(key) for key in self.PROFILE_KEYS},
                **route_candidates,
            }
            for key, value in candidates.items():
                if self._has_value(row.get(key)) or not self._has_value(value):
                    continue
                field = lookup[key]
                fields[str(field["resolved_name"])] = self._cell(key, field, value) if key in self.FIELD_KEYS else str(value).strip()
            if fields:
                updates.append({"record_id": row["record_id"], "fields": fields})
        if updates:
            self.client.batch_update(self.base_token, self.table_id, updates)
            # A fresh read prevents a stale or competing instance route from
            # being used for an external send in this polling cycle.
            rows, _raw_rows = self._strict_rows(lookup)
        return rows, {"customers": len(rows), "updated": len(updates)}
