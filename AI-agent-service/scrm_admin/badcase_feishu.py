"""Fail-closed Feishu Base adapter for the badcase review workflow.

Provisioning is intentionally an explicit operation.  Runtime publishing will
not create tables or relax permissions: callers must provision once, then call
``validate_configuration`` before making records visible to reviewers.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import socket
import threading
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request


API_BASE = "https://open.feishu.cn"
ROLE_NAME = "Badcase 客服复核"
CASE_ID_FIELD = "案例编号"
OWNER_FIELD = "负责人"


def _filter_rules(group: Any) -> list[Mapping[str, Any]]:
    """Flatten Feishu's nested filter shape while ignoring extra metadata."""
    if not isinstance(group, Mapping):
        return []
    result: list[Mapping[str, Any]] = []
    for rule in group.get("filter_rules") or []:
        if isinstance(rule, Mapping):
            result.extend(item for item in (rule.get("filters") or []) if isinstance(item, Mapping))
            result.extend(_filter_rules(rule))
    result.extend(item for item in (group.get("filters") or []) if isinstance(item, Mapping))
    return result

EVIDENCE_FIELDS = frozenset(
    {
        CASE_ID_FIELD,
        "问题摘要",
        "严重程度",
        "客观入选线索",
        "客户问题及上下文",
        "AI 原稿",
        "人工修改稿",
        "实际发送内容",
        "发送状态",
        "同类案例摘要",
        "本次疑似次数",
        "涉及会话数",
        "涉及账号数",
        "业务范围",
        OWNER_FIELD,
    }
)
FEEDBACK_FIELDS = frozenset(
    {
        "客服判断",
        "问题分类",
        "哪里不对",
        "为什么",
        "正确处理方式",
        "适用范围",
        "规则依据",
    }
)

FIELD_SCHEMA: tuple[dict[str, Any], ...] = (
    {"name": CASE_ID_FIELD, "type": "text"},
    {"name": "问题摘要", "type": "text"},
    {
        "name": "严重程度",
        "type": "select",
        "options": [{"name": value} for value in ("严重", "高", "中", "低")],
    },
    {"name": "客观入选线索", "type": "text"},
    {"name": "客户问题及上下文", "type": "text"},
    {"name": "AI 原稿", "type": "text"},
    {"name": "人工修改稿", "type": "text"},
    {"name": "实际发送内容", "type": "text"},
    {"name": "发送状态", "type": "text"},
    {"name": "同类案例摘要", "type": "text"},
    {"name": "本次疑似次数", "type": "number"},
    {"name": "涉及会话数", "type": "number"},
    {"name": "涉及账号数", "type": "number"},
    {"name": "业务范围", "type": "text"},
    {"name": OWNER_FIELD, "type": "user", "multiple": False},
    {
        "name": "客服判断",
        "type": "select",
        "options": [{"name": value} for value in ("确实有问题", "属于正常回复", "信息不足")],
    },
    {
        "name": "问题分类",
        "type": "select",
        "options": [
            {"name": value}
            for value in (
                "业务规则答错",
                "没理解客户意思",
                "忽略前文",
                "转人工时机不对",
                "表达不合适",
                "其他",
            )
        ],
    },
    {"name": "哪里不对", "type": "text"},
    {"name": "为什么", "type": "text"},
    {"name": "正确处理方式", "type": "text"},
    {
        "name": "适用范围",
        "type": "select",
        "options": [{"name": value} for value in ("通用规则", "仅限本次个案", "尚待核实")],
    },
    {"name": "规则依据", "type": "text"},
)


class FeishuAdapterError(RuntimeError):
    """Base class for adapter failures that is safe to show without secrets."""


class ConfigurationError(FeishuAdapterError):
    """Raised when required configuration or schema is invalid."""


class PermissionVerificationError(FeishuAdapterError):
    """Raised when reviewer isolation cannot be proved from the remote config."""


class FeishuAPIError(FeishuAdapterError):
    """Raised for a definite Feishu API failure."""


class RequestOutcomeUnknown(FeishuAdapterError):
    """Raised when a write timed out and its result cannot be established."""


Transport = Callable[
    [str, str, Mapping[str, str], bytes | None, float], Mapping[str, Any]
]


@dataclass(frozen=True)
class FeishuBadcaseConfig:
    app_id: str
    app_secret: str
    base_token: str = ""
    table_id: str = ""
    api_base: str = API_BASE
    timeout: float = 10.0

    def checked(self, *, require_target: bool = True) -> "FeishuBadcaseConfig":
        if not self.app_id.strip() or not self.app_secret.strip():
            raise ConfigurationError("Feishu app_id and app_secret are required")
        if require_target and (not self.base_token.strip() or not self.table_id.strip()):
            raise ConfigurationError("Feishu badcase base_token and table_id are required")
        if self.timeout <= 0:
            raise ConfigurationError("Feishu timeout must be positive")
        parsed = urllib.parse.urlsplit(self.api_base)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ConfigurationError("Feishu api_base must be an HTTPS origin")
        return self


@dataclass(frozen=True)
class ProvisioningResult:
    base_token: str
    table_id: str
    role_id: str
    verified: bool


@dataclass(frozen=True)
class PublishResult:
    case_id: str
    record_id: str
    created: bool
    reconciled: bool = False


@dataclass(frozen=True)
class FeedbackRecord:
    case_id: str
    record_id: str
    judgment: str
    wrong_part: str
    reason: str
    correct_action: str
    applicability: str
    evidence: str
    category: str
    reviewer_open_id: str
    reviewed_at: str


def _default_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> Mapping[str, Any]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
    except (TimeoutError, socket.timeout) as exc:
        raise RequestOutcomeUnknown("Feishu request timed out") from exc
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
            message = str(detail.get("msg") or detail.get("message") or "HTTP error")
        except (UnicodeDecodeError, json.JSONDecodeError):
            message = "HTTP error"
        raise FeishuAPIError(f"Feishu API returned HTTP {exc.code}: {message}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise RequestOutcomeUnknown("Feishu request timed out") from exc
        raise FeishuAPIError("Feishu API connection failed") from exc
    try:
        result = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FeishuAPIError("Feishu API returned invalid JSON") from exc
    if not isinstance(result, Mapping):
        raise FeishuAPIError("Feishu API returned an invalid response object")
    return result


class FeishuBadcaseAdapter:
    """Publish approved cases and retrieve reviewer-owned feedback."""

    def __init__(
        self,
        config: FeishuBadcaseConfig | None = None,
        *,
        app_id: str = "",
        app_secret: str = "",
        base_token: str = "",
        table_id: str = "",
        api_base: str = API_BASE,
        timeout: float = 10.0,
        transport: Transport | None = None,
    ) -> None:
        self.config = config or FeishuBadcaseConfig(
            app_id=app_id,
            app_secret=app_secret,
            base_token=base_token,
            table_id=table_id,
            api_base=api_base,
            timeout=timeout,
        )
        self._transport = transport or _default_transport
        self._token = ""
        self._role_id = ""
        self._publish_lock = threading.Lock()

    def validate_configuration(self) -> ProvisioningResult:
        """Verify schema and row/field isolation without changing Feishu."""
        self.config.checked()
        fields = self._list_fields()
        self._verify_schema(fields)
        base = self._api("GET", self._base_path())
        base_data = self._unwrap(base, "base")
        if base_data.get("is_advanced") is not True:
            raise PermissionVerificationError("Feishu Base advanced permission is not enabled")
        role_id, role = self._find_reviewer_role()
        self._verify_role(role)
        self._role_id = role_id
        return ProvisioningResult(
            base_token=self.config.base_token,
            table_id=self.config.table_id,
            role_id=role_id,
            verified=True,
        )

    def provision(
        self,
        *,
        base_name: str = "典型 Badcase 反馈",
        table_name: str = "案例反馈",
    ) -> ProvisioningResult:
        """Explicitly create/repair the dedicated Base schema and reviewer role."""
        self.config.checked(require_target=False)
        base_token = self.config.base_token.strip()
        if not base_token:
            created = self._api("POST", "/open-apis/base/v3/bases", {"name": base_name})
            base_token = str(
                created.get("base_token")
                or self._unwrap(created, "base").get("base_token")
                or self._unwrap(created, "base").get("token")
                or ""
            )
            if not base_token:
                raise FeishuAPIError("Created Feishu Base response omitted base_token")
            self._replace_target(base_token=base_token, table_id="")

        table_id = self.config.table_id.strip()
        if not table_id:
            created = self._api(
                "POST",
                self._base_path("tables"),
                {"name": table_name, "fields": list(FIELD_SCHEMA)},
            )
            table = self._unwrap(created, "table")
            table_id = str(created.get("table_id") or table.get("table_id") or table.get("id") or "")
            if not table_id:
                raise FeishuAPIError("Created Feishu table response omitted table_id")
            self._replace_target(base_token=base_token, table_id=table_id)
        else:
            fields = {str(item.get("name")): item for item in self._list_fields()}
            for definition in FIELD_SCHEMA:
                if definition["name"] not in fields:
                    self._api("POST", self._table_path("fields"), definition)

        base = self._api("GET", self._base_path())
        if self._unwrap(base, "base").get("is_advanced") is not True:
            self._api("PUT", self._base_path("advperm/enable"), query={"enable": "true"})

        role_matches = self._reviewer_role_summaries()
        if len(role_matches) > 1:
            raise PermissionVerificationError("Duplicate Badcase reviewer roles must be resolved")
        if role_matches:
            role_id = str(role_matches[0].get("role_id") or role_matches[0].get("id") or "")
            if not role_id:
                raise PermissionVerificationError("Badcase reviewer role has no role_id")
            self._api("PUT", self._base_path(f"roles/{role_id}"), self._role_config(table_name))
        else:
            created = self._api("POST", self._base_path("roles"), self._role_config(table_name))
            role = self._unwrap(created, "role")
            role_id = str(created.get("role_id") or role.get("role_id") or role.get("id") or "")
            if not role_id:
                raise FeishuAPIError("Created Feishu role response omitted role_id")

        self._role_id = role_id
        # All security controls are read back; a write response alone is not proof.
        return self.validate_configuration()

    def publish(
        self,
        case_id: str,
        fields: Mapping[str, Any],
        owner_open_id: str,
    ) -> PublishResult:
        """Idempotently publish one approved case without touching feedback cells."""
        self.validate_configuration()
        case_id = case_id.strip()
        owner_open_id = owner_open_id.strip()
        if not case_id or len(case_id) > 128:
            raise ConfigurationError("case_id must contain 1 to 128 characters")
        if not owner_open_id or len(owner_open_id) > 128:
            raise ConfigurationError("owner_open_id must contain 1 to 128 characters")
        forbidden = set(fields) & FEEDBACK_FIELDS
        unknown = set(fields) - EVIDENCE_FIELDS
        if forbidden:
            raise ConfigurationError("Publish payload must not contain human feedback fields")
        if unknown:
            raise ConfigurationError(f"Unsupported evidence fields: {', '.join(sorted(unknown))}")

        self._ensure_reviewer_member(owner_open_id)
        evidence = dict(fields)
        evidence[CASE_ID_FIELD] = case_id
        evidence[OWNER_FIELD] = [{"id": owner_open_id}]
        with self._publish_lock:
            existing = self._find_case(case_id)
            if existing:
                record_id = self._record_id(existing)
                reconciled = self._write_with_reconciliation(
                    "POST", self._table_path("records/batch_update"),
                    {"update_records": {record_id: evidence}}, case_id, evidence,
                )
                return PublishResult(case_id, record_id, created=False, reconciled=reconciled)

            reconciled = self._write_with_reconciliation(
                "POST", self._table_path("records/batch_create"),
                {"create_records": [evidence]}, case_id, evidence,
            )
            created_record = self._find_case(case_id)
            if not created_record:
                raise RequestOutcomeUnknown("Feishu create returned without a discoverable record")
            return PublishResult(case_id, self._record_id(created_record), created=True, reconciled=reconciled)

    def list_feedback(self, case_ids: Sequence[str]) -> list[FeedbackRecord]:
        """Return reviewer feedback for known case IDs, traversing all pages."""
        self.validate_configuration()
        wanted = {value.strip() for value in case_ids if value.strip()}
        if not wanted:
            return []
        records: list[FeedbackRecord] = []
        offset = 0
        while True:
            payload = self._api(
                "GET",
                self._table_path("records"),
                query={"limit": "100", "offset": str(offset)},
            )
            items = self._items(payload)
            for item in items:
                cells = self._cells(item)
                case_id = self._cell_text(cells.get(CASE_ID_FIELD))
                if case_id not in wanted:
                    continue
                modifier = item.get("last_modified_by") or item.get("updated_by") or {}
                records.append(
                    FeedbackRecord(
                        case_id=case_id,
                        record_id=self._record_id(item),
                        judgment=self._cell_text(cells.get("客服判断")),
                        wrong_part=self._cell_text(cells.get("哪里不对")),
                        reason=self._cell_text(cells.get("为什么")),
                        correct_action=self._cell_text(cells.get("正确处理方式")),
                        applicability=self._cell_text(cells.get("适用范围")),
                        evidence=self._cell_text(cells.get("规则依据")),
                        category=self._cell_text(cells.get("问题分类")),
                        reviewer_open_id=str(modifier.get("open_id") or modifier.get("id") or ""),
                        reviewed_at=str(
                            item.get("last_modified_time") or item.get("updated_at") or ""
                        ),
                    )
                )
            has_more = bool(payload.get("has_more"))
            if not has_more:
                break
            previous_offset = offset
            next_offset = payload.get("offset")
            if isinstance(next_offset, int) and next_offset > offset:
                offset = next_offset
            else:
                offset += len(items)
            if offset <= previous_offset:
                raise FeishuAPIError("Feishu pagination reported more records without an offset")
        return records

    def _write_with_reconciliation(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any],
        case_id: str,
        expected: Mapping[str, Any],
    ) -> bool:
        try:
            self._api(method, path, body)
            return False
        except RequestOutcomeUnknown:
            found = self._find_case(case_id)
            if found and self._fields_match(self._cells(found), expected):
                return True
            raise RequestOutcomeUnknown(
                f"Feishu write outcome for case {case_id!r} could not be reconciled"
            ) from None

    def _ensure_reviewer_member(self, owner_open_id: str) -> None:
        role_id = self._role_id
        path = f"/open-apis/bitable/v1/apps/{self.config.base_token}/roles/{role_id}/members"
        members = self._list_role_members(path)
        if owner_open_id not in members:
            try:
                self._api(
                    "POST",
                    f"{path}/batch_create",
                    {"member_list": [{"type": "open_id", "id": owner_open_id}]},
                )
            except RequestOutcomeUnknown:
                if owner_open_id not in self._list_role_members(path):
                    raise RequestOutcomeUnknown(
                        "Reviewer membership write outcome could not be reconciled"
                    ) from None
            if owner_open_id not in self._list_role_members(path):
                raise PermissionVerificationError("Reviewer role membership could not be verified")

    def _list_role_members(self, path: str) -> set[str]:
        token = ""
        members: set[str] = set()
        while True:
            query = {"page_size": "100"}
            if token:
                query["page_token"] = token
            payload = self._api("GET", path, query=query)
            members.update(str(item.get("open_id") or "") for item in self._items(payload))
            if not payload.get("has_more"):
                break
            token = str(payload.get("page_token") or "")
            if not token:
                raise PermissionVerificationError("Role member pagination could not be verified")
        return members

    def _find_case(self, case_id: str) -> Mapping[str, Any] | None:
        filter_json = json.dumps(
            {"logic": "and", "conditions": [[CASE_ID_FIELD, "==", case_id]]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        payload = self._api(
            "GET",
            self._table_path("records"),
            query={"filter": filter_json, "limit": "2", "offset": "0"},
        )
        items = self._items(payload)
        if len(items) > 1:
            raise FeishuAPIError(f"Duplicate Feishu records found for case {case_id!r}")
        return items[0] if items else None

    def _list_fields(self) -> list[Mapping[str, Any]]:
        payload = self._api(
            "GET", self._table_path("fields"), query={"limit": "300", "offset": "0"}
        )
        return self._items(payload)

    def _verify_schema(self, fields: Sequence[Mapping[str, Any]]) -> None:
        actual = {str(field.get("name")): str(field.get("type")) for field in fields}
        missing = [definition["name"] for definition in FIELD_SCHEMA if definition["name"] not in actual]
        wrong = [
            definition["name"]
            for definition in FIELD_SCHEMA
            if definition["name"] in actual and actual[definition["name"]] != definition["type"]
        ]
        if missing or wrong:
            detail = []
            if missing:
                detail.append("missing=" + ",".join(missing))
            if wrong:
                detail.append("wrong_type=" + ",".join(wrong))
            raise ConfigurationError("Invalid Feishu badcase schema: " + "; ".join(detail))

    def _find_reviewer_role(self) -> tuple[str, Mapping[str, Any]]:
        matches = self._reviewer_role_summaries()
        if len(matches) != 1:
            raise PermissionVerificationError("Exactly one Badcase reviewer role is required")
        role_id = str(matches[0].get("role_id") or matches[0].get("id") or "")
        if not role_id:
            raise PermissionVerificationError("Badcase reviewer role has no role_id")
        role = self._api("GET", self._base_path(f"roles/{role_id}"))
        return role_id, self._unwrap(role, "role")

    def _reviewer_role_summaries(self) -> list[Mapping[str, Any]]:
        payload = self._api("GET", self._base_path("roles"))
        return [item for item in self._items(payload) if item.get("role_name") == ROLE_NAME]

    def _verify_role(self, role: Mapping[str, Any]) -> None:
        table_name = self._table_name()
        expected = self._role_config(table_name)
        if role.get("role_name") != ROLE_NAME or role.get("role_type") != "custom_role":
            raise PermissionVerificationError("Reviewer role identity does not match")
        base = role.get("base_rule_map") or {}
        if any(base.get(key) != value for key, value in expected["base_rule_map"].items()):
            raise PermissionVerificationError("Reviewer role copy/download restrictions do not match")
        table_rule = (role.get("table_rule_map") or {}).get(table_name)
        expected_table = expected["table_rule_map"][table_name]
        if not table_rule or table_rule.get("perm") != "edit":
            raise PermissionVerificationError("Reviewer row or field permissions do not match")
        view_rule = table_rule.get("view_rule") or {}
        if view_rule.get("allow_edit") is not False or (view_rule.get("visibility") or {}).get("all_visible") is not True:
            raise PermissionVerificationError("Reviewer row or field permissions do not match")
        record_rule = table_rule.get("record_rule") or {}
        if record_rule.get("record_operations") != [] or record_rule.get("other_record_all_read") is not False:
            raise PermissionVerificationError("Reviewer row or field permissions do not match")
        filters = _filter_rules(record_rule.get("edit_filter_rule_group"))
        if not any(item.get("field_name") == OWNER_FIELD and item.get("operator") == "contains" for item in filters):
            raise PermissionVerificationError("Reviewer row or field permissions do not match")
        field_rule = table_rule.get("field_rule") or {}
        if field_rule.get("field_perm_mode") != "specify":
            raise PermissionVerificationError("Reviewer row or field permissions do not match")
        perms = field_rule.get("field_perms") or {}
        if any(perms.get(name) != "read" for name in EVIDENCE_FIELDS) or any(perms.get(name) != "edit" for name in FEEDBACK_FIELDS):
            raise PermissionVerificationError("Reviewer row or field permissions do not match")
        if field_rule.get("allow_edit_and_modify_option_fields") != [] or field_rule.get("allow_edit_and_download_file_fields") != []:
            raise PermissionVerificationError("Reviewer row or field permissions do not match")

    def _role_config(self, table_name: str) -> dict[str, Any]:
        field_perms = {name: "read" for name in EVIDENCE_FIELDS}
        field_perms.update({name: "edit" for name in FEEDBACK_FIELDS})
        owner_filter = {
            "conjunction": "and",
            "filter_rules": [
                {
                    "conjunction": "and",
                    "filters": [{"field_name": OWNER_FIELD, "operator": "contains"}],
                }
            ],
        }
        return {
            "role_name": ROLE_NAME,
            "role_type": "custom_role",
            "base_rule_map": {"copy": False, "download": False},
            "table_rule_map": {
                table_name: {
                    "perm": "edit",
                    "view_rule": {"allow_edit": False, "visibility": {"all_visible": True}},
                    "record_rule": {
                        "record_operations": [],
                        "edit_filter_rule_group": owner_filter,
                        "other_record_all_read": False,
                    },
                    "field_rule": {
                        "field_perm_mode": "specify",
                        "field_perms": field_perms,
                        "allow_edit_and_modify_option_fields": [],
                        "allow_edit_and_download_file_fields": [],
                    },
                }
            },
        }

    def _table_name(self) -> str:
        payload = self._api("GET", self._table_path())
        table = self._unwrap(payload, "table")
        name = str(table.get("name") or "")
        if not name:
            raise ConfigurationError("Feishu table response omitted its name")
        return name

    def _api(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        query: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        if not self._token:
            self._token = self._tenant_token()
        url = self.config.api_base.rstrip("/") + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        encoded = None
        headers = {"Authorization": f"Bearer {self._token}"}
        if body is not None:
            encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        response = self._transport(method, url, headers, encoded, self.config.timeout)
        code = response.get("code", 0)
        if code not in (0, None):
            raise FeishuAPIError(f"Feishu API failed with code {code}: {response.get('msg', '')}")
        data = response.get("data", response)
        if not isinstance(data, Mapping):
            raise FeishuAPIError("Feishu API returned invalid data")
        return data

    def _tenant_token(self) -> str:
        url = self.config.api_base.rstrip("/") + "/open-apis/auth/v3/tenant_access_token/internal"
        body = json.dumps(
            {"app_id": self.config.app_id, "app_secret": self.config.app_secret},
            separators=(",", ":"),
        ).encode("utf-8")
        response = self._transport(
            "POST",
            url,
            {"Content-Type": "application/json; charset=utf-8"},
            body,
            self.config.timeout,
        )
        if response.get("code", 0) not in (0, None):
            raise FeishuAPIError("Feishu tenant token request failed")
        token = str(response.get("tenant_access_token") or "")
        if not token:
            raise FeishuAPIError("Feishu tenant token response omitted the token")
        return token

    def _replace_target(self, *, base_token: str, table_id: str) -> None:
        self.config = FeishuBadcaseConfig(
            app_id=self.config.app_id,
            app_secret=self.config.app_secret,
            base_token=base_token,
            table_id=table_id,
            api_base=self.config.api_base,
            timeout=self.config.timeout,
        )

    def _base_path(self, suffix: str = "") -> str:
        base = f"/open-apis/base/v3/bases/{urllib.parse.quote(self.config.base_token, safe='')}"
        return f"{base}/{suffix}" if suffix else base

    def _table_path(self, suffix: str = "") -> str:
        base = self._base_path(
            f"tables/{urllib.parse.quote(self.config.table_id, safe='')}"
        )
        return f"{base}/{suffix}" if suffix else base

    @staticmethod
    def _unwrap(payload: Mapping[str, Any], key: str) -> Mapping[str, Any]:
        value = payload.get(key, payload)
        return value if isinstance(value, Mapping) else {}

    @staticmethod
    def _items(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        raw = payload.get("items") or payload.get("records") or payload.get("fields") or []
        return [item for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []

    @staticmethod
    def _cells(record: Mapping[str, Any]) -> Mapping[str, Any]:
        cells = record.get("fields") or record.get("cells") or {}
        return cells if isinstance(cells, Mapping) else {}

    @staticmethod
    def _record_id(record: Mapping[str, Any]) -> str:
        record_id = str(record.get("record_id") or record.get("id") or "")
        if not record_id:
            raise FeishuAPIError("Feishu record omitted record_id")
        return record_id

    @staticmethod
    def _cell_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            return ", ".join(
                str(item.get("text") or item.get("name") or item.get("id") or "")
                if isinstance(item, Mapping)
                else str(item)
                for item in value
            )
        if isinstance(value, Mapping):
            return str(value.get("text") or value.get("name") or value.get("id") or "")
        return str(value)

    @classmethod
    def _fields_match(cls, actual: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
        for name, expected_value in expected.items():
            actual_value = actual.get(name)
            if name == OWNER_FIELD:
                if cls._cell_text(actual_value) != cls._cell_text(expected_value):
                    return False
            elif actual_value != expected_value:
                return False
        return True


__all__ = [
    "CASE_ID_FIELD",
    "EVIDENCE_FIELDS",
    "FEEDBACK_FIELDS",
    "FIELD_SCHEMA",
    "ConfigurationError",
    "FeedbackRecord",
    "FeishuAPIError",
    "FeishuBadcaseAdapter",
    "FeishuBadcaseConfig",
    "PermissionVerificationError",
    "ProvisioningResult",
    "PublishResult",
    "RequestOutcomeUnknown",
]
