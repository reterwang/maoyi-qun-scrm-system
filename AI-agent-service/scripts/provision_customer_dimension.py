"""Provision the approved ``客户维表`` through the signed-in lark-cli user.

This script is deliberately the *only* schema-writing entry point for the
new customer dimension.  It does not import or call the application-token
Feishu client, never touches the old ``维表`` or 买家画像表, and never creates
records.  Normal runtime code validates this schema but is not permitted to
mutate it.

Usage:

    python scripts/provision_customer_dimension.py
    python scripts/provision_customer_dimension.py --execute

The default is a read-only dry run.  ``--execute`` creates exactly one table
only after confirming that no table with the requested name exists.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]

# USER_CONFIG
# Command-line flags override every setting in this block.  ``base_token`` is
# the user's approved rules Base, not the buyer-profile Base.
USER_CONFIG = {
    "base_token": "J2gnbaKNOarFjFseLeBcEtBsnhb",
    "table_name": "客户维表",
    # Empty means locate the already logged-in lark-cli in PATH.
    "lark_cli": "",
}


@dataclass(frozen=True)
class FieldSpec:
    key: str
    name: str
    field_type: str
    multiple: bool | None = None
    options: tuple[str, ...] = ()
    datetime_format: str = ""


# This is a CLI-native copy of the approved runtime schema manifest.  It uses
# lark-cli's documented field JSON vocabulary rather than raw OpenAPI numeric
# field types.  Keep its order identical to FeishuCustomerDimensionSink.
DATETIME_FORMAT = "yyyy-MM-dd HH:mm"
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
FIELD_MANIFEST: tuple[FieldSpec, ...] = (
    FieldSpec("uid", "UID", "text"),
    FieldSpec("nickname", "买家昵称", "text"),
    FieldSpec("phone", "手机号", "text"),
    FieldSpec("wechat_id", "微信id", "text"),
    FieldSpec("delivery_channel", "发送渠道", "select", multiple=False, options=DELIVERY_CHANNEL_OPTIONS),
    FieldSpec("group_conversation_id", "群聊ID", "text"),
    FieldSpec("customer_tags", "客户标签", "select", multiple=True),
    FieldSpec("connection_status", "建联状态", "select", multiple=False, options=CONNECTION_STATUS_OPTIONS),
    FieldSpec("last_interaction_at", "最近互动时间", "datetime", datetime_format=DATETIME_FORMAT),
    FieldSpec("touch_stage_status", "触达阶段状态", "select", multiple=False, options=TOUCH_STAGE_OPTIONS),
    FieldSpec("batch_id", "加人批次ID", "text"),
    FieldSpec("connected_at", "建联确认时间", "datetime", datetime_format=DATETIME_FORMAT),
    FieldSpec("status_updated_at", "状态更新时间", "datetime", datetime_format=DATETIME_FORMAT),
    FieldSpec("sync_status", "同步状态", "text"),
    FieldSpec("error_summary", "异常摘要", "text"),
    FieldSpec("synced_at", "最后同步时间", "datetime", datetime_format=DATETIME_FORMAT),
)


class ProvisionError(RuntimeError):
    """A safe, user-facing provisioning failure."""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过已登录 lark-cli 创建客户维表（默认仅 dry-run）。")
    parser.add_argument("--base-token", default=USER_CONFIG["base_token"], help="目标规则 Base token。")
    parser.add_argument("--table-name", default=USER_CONFIG["table_name"], help="新建表名称。")
    parser.add_argument("--lark-cli", default=USER_CONFIG["lark_cli"], help="已登录 lark-cli 可执行文件；为空时从 PATH 查找。")
    parser.add_argument("--execute", action="store_true", help="执行创建；省略时只做只读预检。")
    parser.add_argument("--dry-run", action="store_true", help="显式指定只读预检（默认）。")
    parser.add_argument("--verify-existing", action="store_true", help="只读校验已存在的同名客户维表。")
    args = parser.parse_args(argv)
    if sum(bool(value) for value in (args.execute, args.dry_run, args.verify_existing)) > 1:
        parser.error("--execute、--dry-run 与 --verify-existing 只能指定一个")
    return args


def resolve_lark_cli(configured: str = "", *, which: Callable[[str], str | None] = shutil.which) -> str:
    candidate = str(configured or "").strip()
    if candidate:
        resolved = which(candidate)
        if resolved:
            return resolved
        path = Path(candidate)
        if path.is_file():
            return str(path)
        raise ProvisionError(f"未找到指定的 lark-cli：{candidate}。脚本不会回退到应用凭据 API。")
    for name in ("lark-cli.cmd", "lark-cli.exe", "lark-cli"):
        resolved = which(name)
        if resolved:
            return resolved
    raise ProvisionError("未在 PATH 找到已登录的 lark-cli。请先配置用户 CLI；脚本不会回退到浏览器或应用凭据 API。")


def _payload_from_stdout(stdout: str) -> dict[str, Any]:
    text = str(stdout or "").strip()
    if not text:
        raise ProvisionError("lark-cli 未返回 JSON 输出")
    candidates = [text]
    candidates.extend(line.strip() for line in reversed(text.splitlines()) if line.strip())
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ProvisionError("lark-cli 返回的内容不是 JSON")


def _safe_cli_error(proc: subprocess.CompletedProcess[str]) -> str:
    raw = str(proc.stderr or proc.stdout or "").strip().replace("\r", " ").replace("\n", " ")
    return raw[:800] or f"退出码 {proc.returncode}"


def run_lark_cli(
    cli: str,
    args: Iterable[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Run one Base command with the already-authorized *user* identity."""
    command = [cli, "base", *list(args), "--as", "user", "--format", "json"]
    proc = runner(command, text=True, encoding="utf-8", errors="replace", capture_output=True)
    data: dict[str, Any] | None = None
    try:
        data = _payload_from_stdout(proc.stdout)
    except ProvisionError:
        if proc.returncode == 0:
            raise
    if proc.returncode != 0:
        message = ""
        if data:
            message = str(data.get("message") or data.get("msg") or data.get("error") or "")
        raise ProvisionError(f"lark-cli 执行失败：{message or _safe_cli_error(proc)}")
    assert data is not None
    if data.get("ok") is False:
        detail = data.get("message") or data.get("msg") or data.get("error") or "未知错误"
        raise ProvisionError(f"lark-cli 返回失败：{detail}")
    return data


def _data(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    value = payload.get("data")
    return value if isinstance(value, Mapping) else payload


def _items(payload: Mapping[str, Any], *keys: str) -> list[dict[str, Any]]:
    data = _data(payload)
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            return [dict(item) for item in value if isinstance(item, Mapping)]
    return []


def _table_name(table: Mapping[str, Any]) -> str:
    return str(table.get("table_name") or table.get("name") or "").strip()


def _table_id(table: Mapping[str, Any]) -> str:
    return str(table.get("table_id") or table.get("id") or "").strip()


def list_tables(cli: str, base_token: str) -> list[dict[str, Any]]:
    """List every table before a create, using pagination if the CLI reports it."""
    results: list[dict[str, Any]] = []
    offset = 0
    for _page in range(100):
        payload = run_lark_cli(
            cli,
            ["+table-list", "--base-token", base_token, "--offset", str(offset), "--limit", "100"],
        )
        rows = _items(payload, "items", "tables")
        results.extend(rows)
        data = _data(payload)
        has_more = bool(data.get("has_more"))
        if not has_more:
            return results
        next_offset = data.get("next_offset")
        if isinstance(next_offset, int) and next_offset > offset:
            offset = next_offset
        elif rows:
            offset += len(rows)
        else:
            raise ProvisionError("lark-cli table-list 分页未返回下一页数据")
    raise ProvisionError("lark-cli table-list 分页超过安全上限")


def _field_payload(spec: FieldSpec) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": spec.name, "type": spec.field_type}
    if spec.field_type == "select":
        payload["multiple"] = bool(spec.multiple)
        payload["options"] = [{"name": option} for option in spec.options]
    elif spec.field_type == "datetime":
        payload["style"] = {"format": spec.datetime_format}
    return payload


def create_table_with_uid_primary(cli: str, base_token: str, table_name: str) -> str:
    payload = run_lark_cli(
        cli,
        [
            "+table-create",
            "--base-token",
            base_token,
            "--name",
            table_name,
            "--fields",
            json.dumps([_field_payload(FIELD_MANIFEST[0])], ensure_ascii=False),
        ],
    )
    data = _data(payload)
    table = data.get("table")
    table_id = str(data.get("table_id") or "").strip()
    if not table_id and isinstance(table, Mapping):
        table_id = str(table.get("table_id") or table.get("id") or "").strip()
    if not table_id:
        # Some CLI releases return the full object under data.table.
        nested = data.get("table")
        if isinstance(nested, Mapping):
            table_id = str(nested.get("id") or "").strip()
    if not table_id:
        raise ProvisionError("lark-cli 创建表未返回 table_id；不会继续创建字段")
    return table_id


def create_remaining_fields(cli: str, base_token: str, table_id: str) -> None:
    for spec in FIELD_MANIFEST[1:]:
        run_lark_cli(
            cli,
            [
                "+field-create",
                "--base-token",
                base_token,
                "--table-id",
                table_id,
                "--json",
                json.dumps(_field_payload(spec), ensure_ascii=False),
            ],
        )


def list_fields(cli: str, base_token: str, table_id: str) -> list[dict[str, Any]]:
    payload = run_lark_cli(
        cli,
        ["+field-list", "--base-token", base_token, "--table-id", table_id, "--limit", "100"],
    )
    return _items(payload, "items", "fields")


def primary_field_id(cli: str, base_token: str, table_id: str) -> str:
    """Read the primary field from table metadata; field-list order is unstable."""
    payload = run_lark_cli(
        cli,
        ["+table-get", "--base-token", base_token, "--table-id", table_id],
    )
    data = _data(payload)
    table = data.get("table")
    if not isinstance(table, Mapping):
        return ""
    return str(table.get("primary_field") or table.get("primary_field_id") or "").strip()


def _field_name(field: Mapping[str, Any]) -> str:
    return str(field.get("name") or field.get("field_name") or "").strip()


def _field_type(field: Mapping[str, Any]) -> tuple[str, bool | None]:
    raw = field.get("type")
    type_names = {1: "text", 3: "select", 4: "select", 5: "datetime"}
    try:
        numeric = int(raw)
    except (TypeError, ValueError):
        numeric = None
    if numeric is not None and numeric in type_names:
        return type_names[numeric], True if numeric == 4 else (False if numeric == 3 else None)
    text = str(raw or "").strip().lower()
    aliases = {
        "single_select": ("select", False),
        "multi_select": ("select", True),
        "multiple_select": ("select", True),
    }
    if text in aliases:
        return aliases[text]
    return text, None


def _field_multiple(field: Mapping[str, Any], inferred: bool | None) -> bool | None:
    if "multiple" in field:
        return bool(field.get("multiple"))
    property_value = field.get("property")
    if isinstance(property_value, Mapping) and "multiple" in property_value:
        return bool(property_value.get("multiple"))
    return inferred


def _field_options(field: Mapping[str, Any]) -> tuple[str, ...]:
    candidates = [field.get("options")]
    property_value = field.get("property")
    if isinstance(property_value, Mapping):
        candidates.append(property_value.get("options"))
    for candidate in candidates:
        if not isinstance(candidate, list):
            continue
        names: list[str] = []
        for item in candidate:
            name = item.get("name") if isinstance(item, Mapping) else item
            value = str(name or "").strip()
            if value:
                names.append(value)
        return tuple(names)
    return ()


def _datetime_format(field: Mapping[str, Any]) -> str:
    style = field.get("style")
    if isinstance(style, Mapping) and style.get("format"):
        return str(style["format"])
    property_value = field.get("property")
    if isinstance(property_value, Mapping):
        if property_value.get("date_formatter"):
            return str(property_value["date_formatter"])
        nested_style = property_value.get("style")
        if isinstance(nested_style, Mapping) and nested_style.get("format"):
            return str(nested_style["format"])
    return str(field.get("format") or "")


def _auto_fill(field: Mapping[str, Any]) -> bool | None:
    if "auto_fill" in field:
        return bool(field.get("auto_fill"))
    for key in ("property", "style"):
        value = field.get(key)
        if isinstance(value, Mapping) and "auto_fill" in value:
            return bool(value.get("auto_fill"))
    return None


def validate_read_back(
    fields: list[Mapping[str, Any]], *, primary_field_id: str = ""
) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) after an exact, non-mutating schema check."""
    errors: list[str] = []
    warnings: list[str] = []
    if len(fields) != len(FIELD_MANIFEST):
        errors.append(f"字段数应为 {len(FIELD_MANIFEST)}，实际为 {len(fields)}")
        return errors, warnings
    by_name: dict[str, Mapping[str, Any]] = {}
    for actual in fields:
        name = _field_name(actual)
        if not name or name in by_name:
            errors.append(f"字段名必须唯一且非空：{name or '空'}")
        else:
            by_name[name] = actual
    unexpected = set(by_name) - {spec.name for spec in FIELD_MANIFEST}
    if unexpected:
        errors.append("存在未批准字段：" + "、".join(sorted(unexpected)))
    for expected in FIELD_MANIFEST:
        actual = by_name.get(expected.name)
        if actual is None:
            errors.append(f"缺少字段：{expected.name}")
            continue
        name = _field_name(actual)
        field_type, inferred_multiple = _field_type(actual)
        if field_type != expected.field_type:
            errors.append(f"{expected.name} 类型应为 {expected.field_type}，实际为 {field_type or '空'}")
        if expected.field_type == "select":
            actual_multiple = _field_multiple(actual, inferred_multiple)
            if actual_multiple is not expected.multiple:
                errors.append(f"{expected.name} multiple 应为 {expected.multiple}，实际为 {actual_multiple}")
            if _field_options(actual) != expected.options:
                errors.append(f"{expected.name} 选项与批准清单不一致")
        if expected.field_type == "datetime":
            if _datetime_format(actual) != expected.datetime_format:
                errors.append(f"{expected.name} 日期格式应为 {expected.datetime_format}")
            auto_fill = _auto_fill(actual)
            if auto_fill is True:
                errors.append(f"{expected.name} 必须关闭自动填写")
            elif auto_fill is None:
                # Current lark-cli field-list may omit this manual-datetime
                # default.  A manual datetime is not an auto timestamp; emit
                # a warning rather than invent a schema update API fallback.
                warnings.append(f"{expected.name} 回读未返回 auto_fill；已按手动 datetime 创建")
    uid = by_name.get("UID", {})
    uid_id = str(uid.get("id") or uid.get("field_id") or "") if isinstance(uid, Mapping) else ""
    primary = uid.get("is_primary") if isinstance(uid, Mapping) else None
    if primary is None and isinstance(uid, Mapping):
        primary = uid.get("primary")
    if primary_field_id:
        primary = uid_id == primary_field_id
    if primary is not True:
        errors.append("UID 必须是主字段")
    for expected in FIELD_MANIFEST[1:]:
        field = by_name.get(expected.name, {})
        if isinstance(field, Mapping) and (field.get("is_primary") is True or field.get("primary") is True):
            errors.append(f"{expected.name} 不能是主字段")
    return errors, warnings


def provision(
    *,
    cli: str,
    base_token: str,
    table_name: str,
    execute: bool,
    verify_existing: bool = False,
) -> dict[str, Any]:
    base_token = str(base_token or "").strip()
    table_name = str(table_name or "").strip()
    if not base_token:
        raise ProvisionError("缺少 --base-token")
    if not table_name:
        raise ProvisionError("缺少 --table-name")

    tables = list_tables(cli, base_token)
    same_name = [row for row in tables if _table_name(row) == table_name]
    if same_name:
        table_id = _table_id(same_name[0])
        if verify_existing and table_id:
            fields = list_fields(cli, base_token, table_id)
            errors, warnings = validate_read_back(
                fields,
                primary_field_id=primary_field_id(cli, base_token, table_id),
            )
            if errors:
                raise ProvisionError("现有客户维表回读校验失败：" + "；".join(errors))
            return {
                "ok": True,
                "mode": "verify-existing",
                "base_token": base_token,
                "table_name": table_name,
                "table_id": table_id,
                "approved_fields": [spec.name for spec in FIELD_MANIFEST],
                "schema_checked": True,
                "schema_ok": True,
                "schema_warnings": warnings,
                "record_writes": 0,
                "table_deletes": 0,
                "old_dimension_table_touched": False,
                "buyer_profile_table_calls": 0,
            }
        raise ProvisionError(f"Base 已存在同名表 {table_name}（{table_id or '未返回 table_id'}）；为避免误操作，已中止")

    result: dict[str, Any] = {
        "ok": True,
        "mode": "execute" if execute else "dry-run",
        "base_token": base_token,
        "table_name": table_name,
        "table_id": None,
        "approved_fields": [spec.name for spec in FIELD_MANIFEST],
        "record_writes": 0,
        "table_deletes": 0,
        "old_dimension_table_touched": False,
        "buyer_profile_table_calls": 0,
    }
    if not execute:
        result["planned_field_creates"] = len(FIELD_MANIFEST) - 1
        result["schema_checked"] = False
        return result

    table_id = create_table_with_uid_primary(cli, base_token, table_name)
    result["table_id"] = table_id
    create_remaining_fields(cli, base_token, table_id)
    fields = list_fields(cli, base_token, table_id)
    errors, warnings = validate_read_back(
        fields,
        primary_field_id=primary_field_id(cli, base_token, table_id),
    )
    result["schema_checked"] = True
    result["schema_ok"] = not errors
    result["schema_errors"] = errors
    result["schema_warnings"] = warnings
    if errors:
        # Never attempt a destructive rollback: retain the result and let the
        # operator repair/inspect it explicitly through the same user CLI.
        raise ProvisionError("新建客户维表回读校验失败：" + "；".join(errors))
    return result


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        cli = resolve_lark_cli(args.lark_cli)
        result = provision(
            cli=cli,
            base_token=args.base_token,
            table_name=args.table_name,
            execute=bool(args.execute),
            verify_existing=bool(args.verify_existing),
        )
    except ProvisionError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "record_writes": 0, "table_deletes": 0}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
