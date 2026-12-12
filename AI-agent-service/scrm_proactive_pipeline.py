"""High-intent customer collection and approved proactive-contact pipeline.

This module deliberately contains no Feishu, Doris, One-Service or Weiling
credentials.  Those systems are supplied by narrow adapters from the desktop
application, which keeps the safety-critical state machine testable offline.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from scrm_client_auth import _dpapi_protect, _dpapi_unprotect


class PipelineError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class _ClosingConnection:
    """Preserve SQLite transaction semantics while releasing Windows file locks."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def __enter__(self) -> sqlite3.Connection:
        return self.connection.__enter__()

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        try:
            return self.connection.__exit__(exc_type, exc_value, traceback)
        finally:
            self.connection.close()

    def __getattr__(self, name: str):
        return getattr(self.connection, name)


DEFAULT_VERIFY = "哈喽老板，我是侠客汇平台官方客服。同行找货盯货、按行情价比价都可以找我，加个好友随时联系。"
DEFAULT_VERIFY_MAX_CHARS = 60
PROACTIVE_CONTACT_DAILY_HARD_LIMIT = 50
USER_STATUS_LABELS = {10: "待入驻", 20: "已入驻", 30: "已退出"}
DIMENSIONS = {
    "商详商品数": {"key": "detail_count", "window": True, "kind": "number", "label": "商详商品数"},
    "咨询商品数": {"key": "consult_count", "window": True, "kind": "number", "label": "咨询商品数"},
    "曝光商品数": {"key": "exposure_count", "window": True, "kind": "number", "label": "曝光商品数"},
    "当日商详商品数": {"key": "today_detail_count", "window": False, "kind": "number", "label": "当日商详商品数"},
    "用户状态码": {"key": "user_state", "window": False, "kind": "state", "label": "用户状态"},
    "累计购买商品数": {"key": "total_purchase_count", "window": False, "kind": "number", "label": "累计购买商品数"},
    "昨日购买商品数": {"key": "yesterday_purchase_count", "window": False, "kind": "number", "label": "昨日购买商品数"},
    "近14日购买商品数": {"key": "last14_purchase_count", "window": False, "kind": "number", "label": "近14日购买商品数"},
    "昵称商家词命中": {"key": "merchant_name_hit", "window": False, "kind": "boolean", "label": "昵称商家词命中"},
}
SORT_FIELDS = {name: item["key"] for name, item in DIMENSIONS.items() if name in {"咨询商品数", "昵称商家词命中", "当日商详商品数", "商详商品数", "曝光商品数"}}
DEFAULT_SORTS = ["咨询商品数", "昵称商家词命中", "当日商详商品数", "商详商品数", "曝光商品数"]
PHONE_RE = re.compile(r"^1[3-9][0-9]{9}$")
UID_RE = re.compile(r"^\d+$")
# Customer identity is separate from the high/low-intent intake decision.
# A missing order/listing signal is not a buyer label and does not block an
# otherwise eligible untransacted high/low-intent customer from entering the
# contact lifecycle.
CUSTOMER_ROLES = frozenset(("", "买家", "卖家", "买卖双身份"))
AUTOMATION_CUSTOMER_ROLES = CUSTOMER_ROLES
CHINA_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def now_epoch() -> int:
    return int(time.time())


def normalize_mainland_mobile(value: object) -> str:
    """Return one canonical mainland mobile number or an empty string."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    digits: list[str] = []
    for character in text:
        if not character.isdecimal():
            continue
        try:
            digits.append(str(unicodedata.decimal(character)))
        except (TypeError, ValueError):
            return ""
    normalized = "".join(digits)
    if len(normalized) == 15 and normalized.startswith("0086"):
        normalized = normalized[4:]
    elif len(normalized) == 13 and normalized.startswith("86"):
        normalized = normalized[2:]
    return normalized if PHONE_RE.fullmatch(normalized) else ""


def identifier_hash(value: object) -> str:
    return hashlib.sha256(str(value or "").strip().encode("utf-8")).hexdigest()


def mask_identifier(value: object) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    return "***" + value[-4:] if len(value) > 4 else "***"


def encrypt_identifier(value: str) -> str:
    return _dpapi_protect(str(value).encode("utf-8")).hex()


def decrypt_identifier(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    return _dpapi_unprotect(bytes.fromhex(ciphertext)).decode("utf-8")


def default_rule() -> dict[str, Any]:
    return {
        "rule_id": "high-intent-auto-add",
        "rule_version": 1,
        "publish_status": "已发布",
        "conditions": [
            {"dimension": "商详商品数", "window_hours": 3, "operator": ">", "value": 3, "enabled": True},
            {"dimension": "咨询商品数", "window_hours": 3, "operator": ">", "value": 0, "enabled": True},
            {"dimension": "用户状态码", "operator": "=", "value": 10, "enabled": True},
            {"dimension": "累计购买商品数", "operator": "=", "value": 0, "enabled": True},
        ],
        "sorts": [{"dimension": value, "window_hours": 3 if value in {"咨询商品数", "商详商品数", "曝光商品数"} else None, "direction": "DESC", "enabled": True} for value in DEFAULT_SORTS],
        "merchant_nickname_terms": ["手机", "数码", "二手", "档口", "通讯", "维修", "回收", "靓机", "优品", "商行", "批发", "零售", "科技", "店"],
        "batch_size_min": 10,
        "batch_size_max": 20,
        "verify_message": DEFAULT_VERIFY,
    }


def _integer(rule: dict[str, Any], key: str, lower: int, upper: int) -> int:
    value = rule.get(key)
    if isinstance(value, bool):
        raise PipelineError(f"{key} must be an integer")
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise PipelineError(f"{key} must be an integer") from None
    if not lower <= value <= upper:
        raise PipelineError(f"{key} must be between {lower} and {upper}")
    return value


def normalize_rule(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PipelineError("rule must be an object")
    result = default_rule()
    result.update({key: value for key, value in raw.items() if value is not None})
    if str(result.get("publish_status") or "") not in {"草稿", "已发布", "停用"}:
        raise PipelineError("publish_status is invalid")
    result["rule_id"] = str(result.get("rule_id") or "").strip()
    if not result["rule_id"] or len(result["rule_id"]) > 128:
        raise PipelineError("rule_id is required and must be at most 128 characters")
    result["rule_version"] = _integer(result, "rule_version", 1, 1_000_000)
    # Accept the old single-record shape only as a migration bridge.  New
    # Feishu records always provide conditions and sort records explicitly.
    if "conditions" not in raw:
        result["conditions"] = [
            {"dimension": "商详商品数", "window_hours": raw.get("lookback_hours", 3), "operator": ">", "value": raw.get("detail_product_min", 3), "enabled": True},
            {"dimension": "咨询商品数", "window_hours": raw.get("lookback_hours", 3), "operator": ">", "value": raw.get("consult_product_min", 0), "enabled": True},
            {"dimension": "用户状态码", "operator": "=", "value": raw.get("user_status_code", 10), "enabled": True},
            {"dimension": "累计购买商品数", "operator": "<=", "value": raw.get("total_purchase_max", 0), "enabled": True},
        ]
    if "batch_limit" in raw and "batch_size_max" not in raw:
        result["batch_size_min"], result["batch_size_max"] = 10, raw["batch_limit"]
    result["batch_size_min"] = _integer(result, "batch_size_min", 10, 20)
    result["batch_size_max"] = _integer(result, "batch_size_max", 10, 20)
    if result["batch_size_min"] > result["batch_size_max"]:
        raise PipelineError("batch_size_min must not exceed batch_size_max")
    message = str(result.get("verify_message") or "").strip()
    if not message or len(message) > DEFAULT_VERIFY_MAX_CHARS:
        raise PipelineError(
            f"verify_message is required and must be at most {DEFAULT_VERIFY_MAX_CHARS} characters"
        )
    result["verify_message"] = message
    terms = result.get("merchant_nickname_terms") or []
    if isinstance(terms, str):
        terms = [term.strip() for term in terms.split(",") if term.strip()]
    if not isinstance(terms, list) or len(terms) > 20:
        raise PipelineError("merchant_nickname_terms is invalid")
    result["merchant_nickname_terms"] = [str(term).strip()[:40] for term in terms if str(term).strip()]
    raw_conditions = result.get("conditions") or []
    if not isinstance(raw_conditions, list) or not raw_conditions:
        raise PipelineError("conditions must contain at least one enabled condition")
    conditions = []
    for item in raw_conditions:
        if not isinstance(item, dict) or not bool(item.get("enabled", True)):
            continue
        dimension = str(item.get("dimension") or "").strip()
        spec = DIMENSIONS.get(dimension)
        if not spec:
            raise PipelineError("condition contains an unsupported dimension")
        operator = str(item.get("operator") or "").strip().upper()
        allowed = {">", ">=", "=", "<=", "<"} if spec["kind"] == "number" else ({"=", "IN"} if spec["kind"] == "state" else {"="})
        if operator not in allowed:
            raise PipelineError("condition contains an unsupported operator")
        value = item.get("value")
        if spec["kind"] == "state":
            values = value if isinstance(value, list) else [value]
            values = [_integer({"value": entry}, "value", 10, 30) for entry in values]
            if any(entry not in USER_STATUS_LABELS for entry in values):
                raise PipelineError("user_state is unsupported")
            value = values if operator == "IN" else values[0]
        elif spec["kind"] == "boolean":
            value = _integer({"value": value}, "value", 0, 1)
        else:
            value = _integer({"value": value}, "value", 0, 1_000_000)
        window = None
        if spec["window"]:
            window = _integer({"value": item.get("window_hours")}, "value", 1, 72)
        conditions.append({"dimension": dimension, "window_hours": window, "operator": operator, "value": value, "enabled": True})
    if not conditions:
        raise PipelineError("conditions must contain at least one enabled condition")
    result["conditions"] = conditions
    raw_sorts = result.get("sorts") or DEFAULT_SORTS
    if not isinstance(raw_sorts, list) or not 1 <= len(raw_sorts) <= 5:
        raise PipelineError("sorts must contain one to five allowed fields")
    sorts = []
    for item in raw_sorts:
        item = {"dimension": item, "direction": "DESC"} if isinstance(item, str) else item
        if not isinstance(item, dict):
            raise PipelineError("sorts contains an unsupported field")
        dimension = str(item.get("dimension") or "").strip()
        if dimension not in SORT_FIELDS or any(existing["dimension"] == dimension for existing in sorts):
            raise PipelineError("sorts contains an unsupported or duplicate field")
        window = _integer({"value": item.get("window_hours", 3)}, "value", 1, 72) if DIMENSIONS[dimension]["window"] else None
        direction = str(item.get("direction") or "DESC").upper()
        if direction not in {"ASC", "DESC"}:
            raise PipelineError("sort direction is unsupported")
        sorts.append({"dimension": dimension, "window_hours": window, "direction": direction, "enabled": True})
    result["sorts"] = sorts
    return result


def normalized_rule_json(rule: dict[str, Any]) -> str:
    return json.dumps(normalize_rule(rule), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def rule_hash(rule: dict[str, Any]) -> str:
    return hashlib.sha256(normalized_rule_json(rule).encode("utf-8")).hexdigest()


def compile_high_intent_query(rule: dict[str, Any]) -> str:
    """Compile validated Base rules into the uploaded skill's Doris sources.

    The rule can choose only catalogued dimensions/operators.  It never
    supplies table names, joins, SQL fragments or remote-command parameters.
    """
    rule = normalize_rule(rule)
    metrics = {(item["dimension"], item.get("window_hours")) for item in [*rule["conditions"], *rule["sorts"]] if DIMENSIONS[item["dimension"]]["window"]}
    metric_alias = {
        metric: f"{DIMENSIONS[metric[0]]['key']}_{int(metric[1])}h"
        for metric in sorted(metrics)
    }
    metric_expr = []
    for (dimension, window), alias in metric_alias.items():
        if dimension == "商详商品数":
            predicate = "pagetype = 'Areaexposure' AND actiontype = 'B2116'"
        elif dimension == "咨询商品数":
            predicate = "pagetype = 'zpmclick' AND actiontype = 'B2116' AND JSON_UNQUOTE(JSON_EXTRACT(datapool, '$.sortId')) IN ('6','7')"
        else:
            predicate = "pagetype = 'Areaexposure' AND actiontype = 'V3515'"
        metric_expr.append(f"COUNT(DISTINCT CASE WHEN `timestamp` >= (UNIX_TIMESTAMP(CURRENT_TIMESTAMP()) * 1000 - {window}*60*60*1000) AND {predicate} THEN JSON_UNQUOTE(JSON_EXTRACT(datapool, '$.moduleid')) END) AS {alias}")
    nickname = "|".join(re.escape(term).replace("'", "\\\\'") for term in rule["merchant_nickname_terms"])
    merchant_expr = "0" if not nickname else f"CASE WHEN u.nickname REGEXP '{nickname}' THEN 1 ELSE 0 END"
    def expression(item):
        dimension = item["dimension"]
        if DIMENSIONS[dimension]["window"]:
            return f"COALESCE(r.{metric_alias[(dimension, item['window_hours'])]}, 0)"
        return {"当日商详商品数": "COALESCE(r.today_detail_count, 0)", "用户状态码": "r.user_state", "累计购买商品数": "COALESCE(o.total_purchase_count, 0)", "昨日购买商品数": "COALESCE(o.yesterday_purchase_count, 0)", "近14日购买商品数": "COALESCE(o.last14_purchase_count, 0)", "昵称商家词命中": "r.merchant_name_hit"}[dimension]
    predicates = []
    for item in rule["conditions"]:
        left = expression(item)
        if item["operator"] == "IN":
            predicates.append(f"{left} IN ({','.join(str(int(v)) for v in item['value'])})")
        else:
            predicates.append(f"{left} {item['operator']} {int(item['value'])}")
    order_by = ", ".join(f"{expression(item)} {item['direction']}" for item in rule["sorts"])
    activity_columns = ["uid AS buyer_uid", *metric_expr,
        "COUNT(DISTINCT CASE WHEN dt = DATE_FORMAT(CURRENT_DATE(), '%Y-%m-%d') AND pagetype = 'Areaexposure' AND actiontype = 'B2116' THEN JSON_UNQUOTE(JSON_EXTRACT(datapool, '$.moduleid')) END) AS today_detail_count"]
    result_columns = [
        "r.buyer_uid", "r.nickname", "r.today_detail_count", "r.user_state", "r.merchant_name_hit",
        "CASE WHEN seller.seller_uid IS NOT NULL THEN '卖家' ELSE '' END AS customer_role",
        "COALESCE(o.total_purchase_count, 0) AS total_purchase_count",
        "COALESCE(o.yesterday_purchase_count, 0) AS yesterday_purchase_count",
        "COALESCE(o.last14_purchase_count, 0) AS last14_purchase_count",
        *(f"COALESCE(r.{alias}, 0) AS {alias}" for alias in metric_alias.values()),
    ]
    pool_limit = min(200, max(50, rule["batch_size_max"] * 10))
    return f"""
WITH activity AS (
  SELECT {', '.join(activity_columns)}
  FROM chx_doris_db_global.dw_hero_log_lego_action_inc_1d
  WHERE dt >= DATE_FORMAT(DATE_SUB(CURRENT_DATE(), INTERVAL 3 DAY), '%Y-%m-%d')
    AND dt <= DATE_FORMAT(CURRENT_DATE(), '%Y-%m-%d')
    AND JSON_UNQUOTE(JSON_EXTRACT(datapool, '$.moduleid')) IS NOT NULL
  GROUP BY uid
), users AS (
  SELECT uid, nickname, user_state FROM (
    SELECT uid, nickname, user_state, ROW_NUMBER() OVER (PARTITION BY uid ORDER BY dt DESC) AS rn
    FROM chx_doris_db_global.hdp_ubu_zhuanzhuan_raw_mysql_dbzz_hero_user_info_full1d
    WHERE DATEDIFF(CURRENT_DATE(), dt) < 2
  ) latest WHERE rn = 1
), recent_candidates AS (
  SELECT a.*, u.nickname, u.user_state, {merchant_expr} AS merchant_name_hit
  FROM activity a LEFT JOIN users u ON u.uid = a.buyer_uid
), historical_orders AS (
  SELECT o.buyer_uid,
         COUNT(DISTINCT o.commodity_id) AS total_purchase_count,
         COUNT(DISTINCT CASE WHEN DATEDIFF(CURRENT_DATE(), DATE(o.order_pay_time)) = 1 THEN o.commodity_id END) AS yesterday_purchase_count,
         COUNT(DISTINCT CASE WHEN DATEDIFF(CURRENT_DATE(), DATE(o.order_pay_time)) < 15 THEN o.commodity_id END) AS last14_purchase_count
  FROM chx_doris_db_global.hdp_ubu_zhuanzhuan_dw_hero_free_sale_order_full_1d o
  JOIN recent_candidates r ON r.buyer_uid = o.buyer_uid
  WHERE o.state = 1 AND o.order_status NOT IN (191, 190)
  GROUP BY o.buyer_uid
), active_sellers AS (
  -- A seller label must come from an actual live listing, never nickname text.
  SELECT DISTINCT seller_uid
  FROM chx_doris_db_global.dw_hero_info_free_onshelf_detail_full_1d
  WHERE dt = (
    SELECT MAX(dt)
    FROM chx_doris_db_global.dw_hero_info_free_onshelf_detail_full_1d
  )
)
SELECT {', '.join(result_columns)}
FROM recent_candidates r
LEFT JOIN historical_orders o ON r.buyer_uid = o.buyer_uid
LEFT JOIN active_sellers seller ON seller.seller_uid = r.buyer_uid
WHERE {' AND '.join(predicates)}
ORDER BY {order_by}
LIMIT {pool_limit}
""".strip()


def compile_customer_snapshot_query(uids: Iterable[str]) -> str:
    """Build a bounded, read-only snapshot query for existing numeric UIDs."""
    safe = [str(uid).strip() for uid in uids if UID_RE.fullmatch(str(uid or "").strip())]
    if not safe:
        return "SELECT 1 WHERE 1 = 0"
    literals = ",".join("'" + uid + "'" for uid in safe)
    uid_select = " UNION ALL ".join("SELECT '" + uid + "' AS uid" for uid in safe)
    return f"""
WITH target_uids AS ({uid_select}), activity AS (
  SELECT uid,
    COUNT(DISTINCT CASE WHEN `timestamp` >= UNIX_TIMESTAMP(CURRENT_TIMESTAMP()) * 1000 - 3*60*60*1000 AND pagetype='zpmclick' AND actiontype='B2116' THEN JSON_UNQUOTE(JSON_EXTRACT(datapool,'$.moduleid')) END) consult_count_3h,
    COUNT(DISTINCT CASE WHEN `timestamp` >= UNIX_TIMESTAMP(CURRENT_TIMESTAMP()) * 1000 - 3*60*60*1000 AND pagetype='Areaexposure' AND actiontype='B2116' THEN JSON_UNQUOTE(JSON_EXTRACT(datapool,'$.moduleid')) END) detail_count_3h,
    COUNT(DISTINCT CASE WHEN `timestamp` >= UNIX_TIMESTAMP(CURRENT_TIMESTAMP()) * 1000 - 3*60*60*1000 AND pagetype='Areaexposure' AND actiontype='V3515' THEN JSON_UNQUOTE(JSON_EXTRACT(datapool,'$.moduleid')) END) exposure_count_3h,
    COUNT(DISTINCT CASE WHEN dt=DATE_FORMAT(CURRENT_DATE(),'%Y-%m-%d') AND pagetype='Areaexposure' AND actiontype='B2116' THEN JSON_UNQUOTE(JSON_EXTRACT(datapool,'$.moduleid')) END) today_detail_count
  FROM chx_doris_db_global.dw_hero_log_lego_action_inc_1d WHERE uid IN ({literals}) GROUP BY uid
), users AS (
  SELECT uid, nickname, user_state FROM (
    SELECT uid, nickname, user_state, ROW_NUMBER() OVER (PARTITION BY uid ORDER BY dt DESC) rn
    FROM chx_doris_db_global.hdp_ubu_zhuanzhuan_raw_mysql_dbzz_hero_user_info_full1d
    WHERE uid IN ({literals}) AND DATEDIFF(CURRENT_DATE(), dt) < 2
  ) latest WHERE rn = 1
), orders AS (
  SELECT buyer_uid, COUNT(DISTINCT commodity_id) total_purchase_count,
    COUNT(DISTINCT CASE WHEN DATEDIFF(CURRENT_DATE(), DATE(order_pay_time)) = 1 THEN commodity_id END) yesterday_purchase_count,
    COUNT(DISTINCT CASE WHEN DATEDIFF(CURRENT_DATE(), DATE(order_pay_time)) < 15 THEN commodity_id END) last14_purchase_count,
    1 has_valid_order
  FROM chx_doris_db_global.hdp_ubu_zhuanzhuan_dw_hero_free_sale_order_full_1d
  WHERE buyer_uid IN ({literals}) AND state = 1 AND order_status NOT IN (191, 190)
  GROUP BY buyer_uid
), sellers AS (
  SELECT DISTINCT seller_uid, 1 has_active_listing
  FROM chx_doris_db_global.dw_hero_info_free_onshelf_detail_full_1d
  WHERE dt = (SELECT MAX(dt) FROM chx_doris_db_global.dw_hero_info_free_onshelf_detail_full_1d)
    AND seller_uid IN ({literals})
)
SELECT t.uid AS buyer_uid, u.nickname, u.user_state,
  COALESCE(a.consult_count_3h, 0) consult_count_3h, COALESCE(a.detail_count_3h, 0) detail_count_3h,
  COALESCE(a.exposure_count_3h, 0) exposure_count_3h, COALESCE(a.today_detail_count, 0) today_detail_count,
  COALESCE(o.total_purchase_count, 0) total_purchase_count,
  COALESCE(o.yesterday_purchase_count, 0) yesterday_purchase_count,
  COALESCE(o.last14_purchase_count, 0) last14_purchase_count,
  COALESCE(o.has_valid_order, 0) has_valid_order,
  COALESCE(s.has_active_listing, 0) has_active_listing,
  CASE WHEN COALESCE(o.has_valid_order, 0) = 1 AND COALESCE(s.has_active_listing, 0) = 1 THEN '买卖双身份'
       WHEN COALESCE(o.has_valid_order, 0) = 1 THEN '买家'
       WHEN COALESCE(s.has_active_listing, 0) = 1 THEN '卖家' ELSE '' END customer_role
FROM target_uids t LEFT JOIN activity a ON a.uid = t.uid LEFT JOIN users u ON u.uid = t.uid LEFT JOIN orders o ON o.buyer_uid = t.uid LEFT JOIN sellers s ON s.seller_uid = t.uid
""".strip()


def compile_first_connect_evidence_query(uids: Iterable[str], *, decision_date: date | None = None) -> str:
    """Return the fixed, read-only evidence query for first-connect wording.

    The caller may only supply numeric UIDs.  This query deliberately returns
    evidence rows rather than pre-rendered text so the Python decision layer is
    deterministic, testable, and able to record a conservative fallback.
    """
    safe = [str(uid).strip() for uid in uids if UID_RE.fullmatch(str(uid or "").strip())]
    if not safe:
        return "SELECT 1 WHERE 1 = 0"
    business_date = (decision_date or date.today()).isoformat()
    literals = ",".join("'" + uid + "'" for uid in safe)
    target_rows = " UNION ALL ".join("SELECT '" + uid + "' AS buyer_uid" for uid in safe)
    return f"""
WITH targets AS ({target_rows}),
item_map AS (
  SELECT commodity_id, MIN(brand_name) AS brand_name, MIN(model_name) AS model_name,
         MIN(cate_first_name) AS cate_name
  FROM chx_doris_db_global.dm_hero_info_whole_life_detail_inc_1d
  WHERE dt >= DATE_SUB('{business_date}', 31) AND dt <= '{business_date}'
  GROUP BY commodity_id
),
hot AS (
  SELECT o.brand_name, o.model_name, MIN(o.cate_first_name) AS cate_name,
         COUNT(DISTINCT o.order_id) AS paid_orders,
         COUNT(DISTINCT o.buyer_uid) AS buyer_count
  FROM chx_doris_db_global.dm_hero_info_whole_life_detail_inc_1d o
  WHERE o.order_id IS NOT NULL AND o.order_pay_time IS NOT NULL AND o.order_pay_time != ''
    AND DATE(o.order_pay_time) >= DATE_SUB('{business_date}', 7)
    AND DATE(o.order_pay_time) < '{business_date}'
  GROUP BY o.brand_name, o.model_name
),
stock AS (
  SELECT brand_name, model_name, COUNT(*) AS inventory_count
  FROM chx_doris_db_global.dw_hero_info_free_onshelf_detail_full_1d
  WHERE dt = (SELECT MAX(dt) FROM chx_doris_db_global.dw_hero_info_free_onshelf_detail_full_1d)
  GROUP BY brand_name, model_name
)
SELECT 'event' AS row_type, CAST(d.visit_detail_uid AS STRING) AS buyer_uid,
       'browse' AS event_type, d.dt AS event_date, d.commodity_id,
       d.brand_name, d.model_name, d.cate_first_name AS cate_name,
       0 AS paid_orders, 0 AS buyer_count, 0 AS inventory_count
FROM chx_doris_db_global.dm_hero_info_whole_life_detail_inc_1d d
WHERE d.visit_detail_uid IN ({literals}) AND d.dt >= DATE_SUB('{business_date}', 30) AND d.dt <= '{business_date}'
UNION ALL
SELECT 'event', CAST(d.business_uid AS STRING), 'browse', d.dt, d.commodity_id,
       d.brand_name, d.model_name, d.cate_first_name, 0, 0, 0
FROM chx_doris_db_global.dm_hero_info_whole_life_detail_inc_1d d
WHERE d.business_uid IN ({literals}) AND d.im_click_pv > 0
  AND d.dt >= DATE_SUB('{business_date}', 30) AND d.dt <= '{business_date}'
UNION ALL
SELECT 'event', CAST(d.buyer_uid AS STRING), 'pay', DATE(d.order_pay_time), d.commodity_id,
       d.brand_name, d.model_name, d.cate_first_name, 0, 0, 0
FROM chx_doris_db_global.dm_hero_info_whole_life_detail_inc_1d d
WHERE d.buyer_uid IN ({literals}) AND d.order_id IS NOT NULL
  AND d.order_pay_time IS NOT NULL AND d.order_pay_time != ''
  AND DATE(d.order_pay_time) >= DATE_SUB('{business_date}', 30)
  AND DATE(d.order_pay_time) < '{business_date}'
UNION ALL
SELECT 'event', CAST(r.buyer_uid AS STRING), 'pay', DATE(r.order_pay_time), r.commodity_id,
       m.brand_name, m.model_name, m.cate_name, 0, 0, 0
FROM chx_doris_db_global.dw_hero_trade_free_sale_order_v_full_rt r
LEFT JOIN item_map m ON m.commodity_id = r.commodity_id
WHERE r.buyer_uid IN ({literals}) AND r.order_status >= 20
  AND r.order_pay_time IS NOT NULL AND r.order_pay_time != ''
  AND DATE(r.order_pay_time) = '{business_date}'
UNION ALL
SELECT 'hot', '', '', NULL, '', h.brand_name, h.model_name, h.cate_name,
       h.paid_orders, h.buyer_count, COALESCE(s.inventory_count, 0)
FROM hot h LEFT JOIN stock s ON s.brand_name = h.brand_name AND s.model_name = h.model_name
""".strip()


def _first_connect_date(value: object):
    """Parse the date-only values returned by the bounded Doris query."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def build_first_connect_context(
    evidence_rows: Iterable[dict[str, Any]], *, decision_date: date | None = None, data_complete: bool = True,
) -> dict[str, Any]:
    """Choose one evidence-backed Wiki first-connect branch.

    The return value is deliberately presentation-ready but contains neither a
    UID nor raw evidence, so it can be persisted in the local snapshot safely.
    """
    today = decision_date or date.today()
    events: list[dict[str, Any]] = []
    hot_candidates: list[dict[str, Any]] = []
    for raw in evidence_rows or ():
        if not isinstance(raw, dict):
            continue
        if str(raw.get("row_type") or "event") == "hot":
            hot_candidates.append(raw)
            continue
        event_date = _first_connect_date(raw.get("event_date") or raw.get("dt"))
        event_type = str(raw.get("event_type") or raw.get("event") or "").strip().lower()
        if event_date is None or event_type not in {"browse", "consult", "pay"}:
            continue
        age = (today - event_date).days
        if not 0 <= age <= 30:
            continue
        event = dict(raw)
        event["event_date"] = event_date
        event["event_type"] = "browse" if event_type in {"browse", "consult"} else "pay"
        events.append(event)

    # A paid item closes browsing/click evidence on or before that purchase.
    first_paid: dict[str, date] = {}
    for event in events:
        commodity = str(event.get("commodity_id") or "").strip()
        if event["event_type"] == "pay" and commodity:
            first_paid[commodity] = min(first_paid.get(commodity, event["event_date"]), event["event_date"])
    events = [
        event for event in events
        if event["event_type"] != "browse"
        or not str(event.get("commodity_id") or "").strip()
        or event["event_date"] > first_paid.get(str(event.get("commodity_id") or "").strip(), date.min)
    ]

    # Same user/behavior/model/day counts once.  The caller supplies one UID.
    deduped: dict[tuple[object, ...], dict[str, Any]] = {}
    for event in events:
        key = (
            event["event_type"], event["event_date"],
            str(event.get("brand_name") or "").strip(), str(event.get("model_name") or "").strip(),
            str(event.get("cate_name") or "").strip(),
        )
        deduped.setdefault(key, event)
    events = list(deduped.values())

    def slice_for(event: dict[str, Any]) -> tuple[int, str]:
        age = (today - event["event_date"]).days
        if age == 0:
            return 0, "今天"
        if age <= 2:
            return 1, "最近几天"
        if age <= 6:
            return 2, "最近7天"
        return 3, "最近30天"

    personal: dict[str, Any] | None = None
    if events and data_complete:
        newest = min(slice_for(event)[0] for event in events)
        in_slice = [event for event in events if slice_for(event)[0] == newest]
        behavior = "browse" if any(event["event_type"] == "browse" for event in in_slice) else "pay"
        chosen = [event for event in in_slice if event["event_type"] == behavior]
        counts: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for event in chosen:
            identity = (str(event.get("brand_name") or "").strip(), str(event.get("model_name") or "").strip(), str(event.get("cate_name") or "").strip())
            counts.setdefault(identity, []).append(event)
        total = len(chosen)
        ranked = sorted(counts.items(), key=lambda item: (-len(item[1]), -max(row["event_date"].toordinal() for row in item[1]), item[0][1]))
        display = ""
        selected_rows: list[dict[str, Any]] = []
        if ranked and (len(ranked) == 1 or len(ranked[0][1]) * 2 >= total) and ranked[0][0][1]:
            display, selected_rows = ranked[0][0][1], ranked[0][1]
        else:
            if counts and all(not model and not category for (brand, model, category) in counts):
                ranked = []
            unknown = any(not model and not category for (brand, model, category) in counts)
            categories = {category for (brand, model, category) in counts if category}
            brands = {brand for (brand, model, category) in counts if brand}
            if not ranked:
                display = ""
            elif unknown or len(categories) > 1:
                display = "一些货源"
                selected_rows = chosen
            elif len(categories) == 1:
                category = next(iter(categories))
                if "手机" in category and len(brands) == 1:
                    display = next(iter(brands))
                else:
                    display = category if category.endswith("类货源") else category + "类货源"
                selected_rows = chosen
        if display:
            earliest = min(row["event_date"] for row in selected_rows)
            personal = {
                "time_range": slice_for({"event_date": earliest})[1],
                "behavior": "看过" if behavior == "browse" else "买过",
                "model_or_category": display,
            }

    qualified_hot = []
    for item in hot_candidates:
        try:
            paid = int(item.get("paid_orders") or 0)
            buyers = int(item.get("buyer_count") or 0)
            inventory = int(item.get("inventory_count") or 0)
        except (TypeError, ValueError):
            continue
        display = str(item.get("model_name") or item.get("cate_name") or "").strip()
        if paid >= 10 and buyers >= 5 and inventory > 0 and display:
            qualified_hot.append((paid, buyers, display))
    qualified_hot.sort(key=lambda item: (-item[0], -item[1], item[2]))
    result = {"data_complete": bool(data_complete), "decision_date": today.isoformat()}
    if qualified_hot:
        result["hot_model_or_category"] = qualified_hot[0][2]
    if personal:
        result.update({"branch": "personal_behavior", **personal, "fallback_reason": ""})
    elif qualified_hot:
        result.update({"branch": "hot_sale_fallback", "hot_model_or_category": qualified_hot[0][2], "fallback_reason": "no_personal_behavior"})
    else:
        result.update({"branch": "generic_fallback", "fallback_reason": "no_qualified_hot_sale" if data_complete else "behavior_data_unavailable"})
    return result


def parse_doris_rows(output: object) -> list[dict[str, Any]]:
    if isinstance(output, list):
        return [dict(row) for row in output if isinstance(row, dict)]
    if isinstance(output, dict):
        rows = output.get("rows") or output.get("data") or []
        return parse_doris_rows(rows)
    if not isinstance(output, str):
        raise PipelineError("Doris output is not parseable", 502)
    try:
        return parse_doris_rows(json.loads(output))
    except json.JSONDecodeError:
        lines = [line for line in output.splitlines() if line.strip()]
        if not lines:
            return []
        headers = [part.strip() for part in lines[0].split("\t")]
        return [dict(zip(headers, line.split("\t"))) for line in lines[1:]]


@dataclass
class PipelineStore:
    connect: Callable[[], sqlite3.Connection]
    clock: Callable[[], int] = now_epoch

    def __post_init__(self) -> None:
        connection_factory = self.connect

        def managed_connection() -> _ClosingConnection:
            return _ClosingConnection(connection_factory())

        self.connect = managed_connection

    def _one(self, conn: sqlite3.Connection, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def begin_run(self, trigger_type: str, run_key: str = "") -> dict[str, Any]:
        now = self.clock()
        run_key = str(run_key or f"manual:{uuid.uuid4().hex}")
        try:
            with self.connect() as conn:
                cursor = conn.execute(
                    "INSERT INTO proactive_pipeline_runs (run_key, trigger_type, status, started_at) VALUES (?, ?, 'running', ?)",
                    (run_key, str(trigger_type or "manual")[:32], now),
                )
                return self._one(conn, "SELECT * FROM proactive_pipeline_runs WHERE id = ?", (cursor.lastrowid,)) or {}
        except sqlite3.IntegrityError as exc:
            raise PipelineError("this scheduled slot has already run", 409) from exc

    def finish_run(self, run_id: int, status: str, *, batch_id: str = "", candidate_count: int = 0, rule_read_at: int | None = None, error_summary: str = "") -> dict[str, Any]:
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                "UPDATE proactive_pipeline_runs SET status = ?, batch_id = NULLIF(?, ''), candidate_count = ?, rule_read_at = COALESCE(?, rule_read_at), error_summary = ?, finished_at = ? WHERE id = ?",
                (status, batch_id, max(0, int(candidate_count)), rule_read_at, str(error_summary or "")[:500], now, int(run_id)),
            )
            return self._one(conn, "SELECT * FROM proactive_pipeline_runs WHERE id = ?", (int(run_id),)) or {}

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM proactive_pipeline_runs ORDER BY started_at DESC, id DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [dict(row) for row in rows]

    def excluded_uid_hashes(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT uid_hash FROM proactive_batch_candidates WHERE uid_hash <> ''"
            ).fetchall()
        return {str(row[0]) for row in rows}

    def active_batch(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._one(
                conn,
                "SELECT * FROM proactive_batches WHERE status IN ('ready', 'executing', 'approved') ORDER BY created_at DESC LIMIT 1",
            )

    def pending_execution_uid_hashes(self) -> set[str]:
        """Paused approved batches still own their not-yet-sent candidates."""
        with self.connect() as conn:
            rows = conn.execute("SELECT c.uid_hash FROM proactive_batch_candidates c "
                                "JOIN proactive_batches b ON b.batch_id=c.batch_id "
                                "WHERE c.status='ready' AND b.status IN ('ready','approved','executing')").fetchall()
        return {str(row[0]) for row in rows}

    def acquire_execution_lease(self, batch_id: str, owner: str, *, lease_seconds: int = 120) -> dict[str, Any] | None:
        """Atomically claim a batch, recovering a lease left by a crashed worker."""
        now = self.clock()
        until = now + max(30, int(lease_seconds))
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE proactive_batches
                SET status = CASE WHEN status = 'executing' AND COALESCE(execution_lease_until, 0) < ? THEN 'approved' ELSE status END,
                    execution_lease_owner = CASE WHEN status = 'executing' AND COALESCE(execution_lease_until, 0) < ? THEN NULL ELSE execution_lease_owner END,
                    execution_lease_until = CASE WHEN status = 'executing' AND COALESCE(execution_lease_until, 0) < ? THEN NULL ELSE execution_lease_until END,
                    updated_at = ?
                WHERE batch_id = ?
                """,
                (now, now, now, now, batch_id),
            )
            cursor = conn.execute(
                """
                UPDATE proactive_batches
                SET status = 'executing', execution_lease_owner = ?, execution_lease_until = ?, updated_at = ?
                WHERE batch_id = ? AND status IN ('ready', 'approved')
                """,
                (owner, until, now, batch_id),
            )
            if cursor.rowcount != 1:
                return None
            return self._one(conn, "SELECT * FROM proactive_batches WHERE batch_id = ?", (batch_id,))

    def renew_execution_lease(self, batch_id: str, owner: str, *, lease_seconds: int = 120) -> bool:
        now = self.clock()
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE proactive_batches SET execution_lease_until = ?, updated_at = ? WHERE batch_id = ? AND status = 'executing' AND execution_lease_owner = ?",
                (now + max(30, int(lease_seconds)), now, batch_id, owner),
            )
            return cursor.rowcount == 1

    def release_execution_lease(self, batch_id: str, owner: str, status: str) -> dict[str, Any]:
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                "UPDATE proactive_batches SET status = ?, execution_lease_owner = NULL, execution_lease_until = NULL, updated_at = ? WHERE batch_id = ? AND execution_lease_owner = ?",
                (status, now, batch_id, owner),
            )
            return self._one(conn, "SELECT * FROM proactive_batches WHERE batch_id = ?", (batch_id,)) or {}

    def snapshot(self, rule: dict[str, Any]) -> dict[str, Any]:
        rule = normalize_rule(rule)
        encoded = normalized_rule_json(rule)
        digest = rule_hash(rule)
        now = self.clock()
        with self.connect() as conn:
            existing = self._one(conn, "SELECT * FROM proactive_rule_snapshots WHERE rule_id = ? AND rule_version = ?", (rule["rule_id"], rule["rule_version"]))
            if existing:
                if existing["rule_hash"] != digest:
                    raise PipelineError("published rule version has changed; publish a new version", 409)
                return existing
            conn.execute("INSERT INTO proactive_rule_snapshots (rule_id, rule_version, rule_hash, rule_json, created_at) VALUES (?, ?, ?, ?, ?)", (rule["rule_id"], rule["rule_version"], digest, encoded, now))
            return self._one(conn, "SELECT * FROM proactive_rule_snapshots WHERE rule_id = ? AND rule_version = ?", (rule["rule_id"], rule["rule_version"])) or {}

    def latest_snapshot(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._one(conn, "SELECT * FROM proactive_rule_snapshots ORDER BY created_at DESC, id DESC LIMIT 1")

    def create_batch(self, snapshot: dict[str, Any], candidates: list[dict[str, Any]], dry_run: bool, *, batch_id: str = "") -> dict[str, Any]:
        now = self.clock()
        batch_id = str(batch_id or uuid.uuid4().hex)
        with self.connect() as conn:
            conn.execute("INSERT INTO proactive_batches (batch_id, rule_snapshot_id, rule_hash, status, dry_run, candidate_count, verify_message, created_at, updated_at, expires_at) VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?)", (batch_id, snapshot["id"], snapshot["rule_hash"], int(dry_run), len(candidates), json.loads(snapshot["rule_json"])["verify_message"], now, now, now + 86400))
            for item in candidates:
                conn.execute(
                    "INSERT INTO proactive_batch_candidates (batch_id, uid_ciphertext, uid_hash, uid_mask, phone_ciphertext, phone_hash, phone_mask, profile_json, selection_reason, verify_message, verify_template_id, verify_template_version, verify_branch, verify_content_hash, status, exception_type, error_summary, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        batch_id,
                        item["uid_ciphertext"],
                        item["uid_hash"],
                        item["uid_mask"],
                        item.get("phone_ciphertext", ""),
                        item.get("phone_hash", ""),
                        item.get("phone_mask", ""),
                        json.dumps(item.get("profile", {}), ensure_ascii=False),
                        item.get("selection_reason", "high_intent_rule"),
                        item.get("verify_message"),
                        item.get("verify_template_id"),
                        item.get("verify_template_version"),
                        item.get("verify_branch"),
                        item.get("verify_content_hash"),
                        item.get("status", "ready"),
                        item.get("exception_type"),
                        item.get("error_summary", ""),
                        now,
                        now,
                    ),
                )
            return self._one(conn, "SELECT * FROM proactive_batches WHERE batch_id = ?", (batch_id,)) or {}

    def list_batches(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT b.*, s.rule_version,
                  (SELECT COUNT(*) FROM proactive_batch_candidates c WHERE c.batch_id = b.batch_id AND c.status = 'request_submitted') AS submitted_count,
                  (SELECT COUNT(*) FROM proactive_batch_candidates c WHERE c.batch_id = b.batch_id AND c.status IN ('pending_review', 'review_failed')) AS exception_count
                FROM proactive_batches b
                JOIN proactive_rule_snapshots s ON s.id = b.rule_snapshot_id
                ORDER BY b.created_at DESC LIMIT ?
            """, (max(1, min(500, limit)),)).fetchall()
        return [dict(row) for row in rows]

    def batch_detail(self, batch_id: str, *, include_sensitive: bool = False) -> dict[str, Any] | None:
        with self.connect() as conn:
            batch = self._one(conn, "SELECT * FROM proactive_batches WHERE batch_id = ?", (batch_id,))
            if not batch:
                return None
            rows = conn.execute("SELECT * FROM proactive_batch_candidates WHERE batch_id = ? ORDER BY id", (batch_id,)).fetchall()
        batch["candidates"] = [self.public_candidate(dict(row), include_sensitive=include_sensitive) for row in rows]
        return batch

    @staticmethod
    def public_candidate(candidate: dict[str, Any], *, include_sensitive: bool = False) -> dict[str, Any]:
        uid_ciphertext = candidate.pop("uid_ciphertext", None)
        phone_ciphertext = candidate.pop("phone_ciphertext", None)
        if include_sensitive:
            candidate["uid"] = decrypt_identifier(str(uid_ciphertext or ""))
            candidate["phone"] = decrypt_identifier(str(phone_ciphertext or ""))
        if candidate.get("profile_json"):
            try:
                candidate["profile"] = json.loads(candidate.pop("profile_json"))
            except json.JSONDecodeError:
                candidate.pop("profile_json", None)
        try:
            candidate["review_candidates"] = json.loads(candidate.pop("review_candidates_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            candidate.pop("review_candidates_json", None)
            candidate["review_candidates"] = []
        batch_verify = candidate.pop("batch_verify_message", None)
        if not candidate.get("verify_message") and batch_verify:
            candidate["verify_message"] = batch_verify
        return candidate

    def set_batch(self, batch_id: str, status: str, *, operator_id: str = "", verify_message: str = "") -> dict[str, Any]:
        now = self.clock()
        with self.connect() as conn:
            batch = self._one(conn, "SELECT * FROM proactive_batches WHERE batch_id = ?", (batch_id,))
            if not batch:
                raise PipelineError("batch not found", 404)
            conn.execute("UPDATE proactive_batches SET status = ?, execution_lease_owner = CASE WHEN ? <> 'executing' THEN NULL ELSE execution_lease_owner END, execution_lease_until = CASE WHEN ? <> 'executing' THEN NULL ELSE execution_lease_until END, operator_id = COALESCE(NULLIF(?, ''), operator_id), verify_message = COALESCE(NULLIF(?, ''), verify_message), updated_at = ? WHERE batch_id = ?", (status, status, status, operator_id, verify_message, now, batch_id))
            return self._one(conn, "SELECT * FROM proactive_batches WHERE batch_id = ?", (batch_id,)) or {}

    def override_candidate_verify_messages(self, batch_id: str, verify_message: str) -> None:
        """Apply an explicit legacy approval override to every unsent candidate."""
        now = self.clock()
        content = str(verify_message or "").strip()
        with self.connect() as conn:
            conn.execute(
                "UPDATE proactive_batch_candidates SET verify_message = ?, "
                "verify_template_id = 'MANUAL-APPROVAL', verify_template_version = NULL, "
                "verify_branch = 'manual', verify_content_hash = ?, updated_at = ? "
                "WHERE batch_id = ? AND status IN ('ready', 'pending_approval')",
                (content, hashlib.sha256(content.encode("utf-8")).hexdigest(), now, batch_id),
            )

    def update_candidate(
        self,
        candidate_id: int,
        status: str,
        *,
        selected_candidate_id: str = "",
        selected_candidate_ref: str = "",
        error_summary: str = "",
        exception_type: str = "",
        review_candidates: list[dict[str, Any]] | None = None,
        operator_id: str = "",
        reviewed: bool = False,
        increment_retry: bool = False,
        proactive_action_id: int | None = None,
    ) -> dict[str, Any]:
        now = self.clock()
        with self.connect() as conn:
            row = self._one(conn, "SELECT * FROM proactive_batch_candidates WHERE id = ?", (candidate_id,))
            if not row:
                raise PipelineError("candidate not found", 404)
            conn.execute(
                """
                UPDATE proactive_batch_candidates
                SET status = ?,
                    selected_remote_candidate_id = COALESCE(NULLIF(?, ''), selected_remote_candidate_id),
                    selected_candidate_ref = COALESCE(NULLIF(?, ''), selected_candidate_ref),
                    error_summary = ?,
                    exception_type = NULLIF(?, ''),
                    review_candidates_json = COALESCE(?, review_candidates_json),
                    operator_id = COALESCE(NULLIF(?, ''), operator_id),
                    reviewed_at = CASE WHEN ? THEN ? ELSE reviewed_at END,
                    retry_count = retry_count + ?,
                    proactive_action_id = COALESCE(?, proactive_action_id),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    selected_candidate_id,
                    selected_candidate_ref,
                    str(error_summary or "")[:500],
                    exception_type,
                    json.dumps(review_candidates, ensure_ascii=False) if review_candidates is not None else None,
                    operator_id,
                    int(bool(reviewed)),
                    now,
                    int(bool(increment_retry)),
                    proactive_action_id,
                    now,
                    candidate_id,
                ),
            )
            return self._one(conn, "SELECT * FROM proactive_batch_candidates WHERE id = ?", (candidate_id,)) or {}

    def candidate(self, batch_id: str, candidate_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._one(conn, "SELECT * FROM proactive_batch_candidates WHERE batch_id = ? AND id = ?", (batch_id, candidate_id))

    def review_queue(self, limit: int = 100, *, include_sensitive: bool = False) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT c.*, b.rule_hash, b.verify_message AS batch_verify_message,
                       b.created_at AS batch_created_at,
                       s.rule_version
                FROM proactive_batch_candidates c
                JOIN proactive_batches b ON b.batch_id = c.batch_id
                JOIN proactive_rule_snapshots s ON s.id = b.rule_snapshot_id
                WHERE c.status IN ('pending_review', 'review_retrying', 'review_succeeded', 'review_failed', 'ignored')
                ORDER BY c.updated_at DESC, c.id DESC LIMIT ?
                """,
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [self.public_candidate(dict(row), include_sensitive=include_sensitive) for row in rows]

    def expire_and_purge(self, *, pii_retention_days: int = 30) -> None:
        now = self.clock()
        cutoff = now - max(1, int(pii_retention_days)) * 86400
        with self.connect() as conn:
            conn.execute(
                "UPDATE proactive_batches SET status = 'expired', updated_at = ? WHERE status = 'ready' AND expires_at < ?",
                (now, now),
            )
            conn.execute(
                """
                UPDATE proactive_batch_candidates
                SET uid_ciphertext = '', phone_ciphertext = ''
                WHERE updated_at < ? AND (uid_ciphertext <> '' OR COALESCE(phone_ciphertext, '') <> '')
                  AND batch_id IN (SELECT batch_id FROM proactive_batches WHERE status IN ('completed', 'completed_with_exceptions', 'cancelled', 'expired'))
                """,
                (cutoff,),
            )


class PipelineService:
    """Collect Doris candidates into the local lifecycle journal.

    The Feishu customer table is a later projection of that journal.  This
    service deliberately has no buyer-profile sink: collection must not read
    or write the separate buyer-profile Base.
    """
    def __init__(self, store: PipelineStore, config: Callable[[], dict[str, Any]], rule_provider: Callable[[], dict[str, Any]], doris_runner: Callable[[str], object], phone_resolver: Callable[[list[str]], dict[str, str]], customer_sink: Callable[[list[dict[str, Any]]], None], logger: Callable[[str, dict[str, Any]], None] | None = None, daily_action_count: Callable[[], int] | None = None, daily_collection_count: Callable[[], int] | None = None, known_customer_hashes: Callable[[], set[str]] | None = None):
        self.store, self.config, self.rule_provider = store, config, rule_provider
        self.doris_runner, self.phone_resolver, self.customer_sink = doris_runner, phone_resolver, customer_sink
        self.logger = logger or (lambda _event, _payload: None)
        self.daily_action_count = daily_action_count or (lambda: 0)
        self.daily_collection_count = daily_collection_count or (lambda: 0)
        self.known_customer_hashes = known_customer_hashes or (lambda: set())

    def status(self) -> dict[str, Any]:
        cfg = self.config()
        batches = self.store.list_batches(10)
        runs = self.store.list_runs(10)
        daily_limit = max(1, int(cfg.get("proactive_contacts_daily_limit") or PROACTIVE_CONTACT_DAILY_HARD_LIMIT))
        collection_batch_size = max(1, int(cfg.get("high_intent_collection_batch_size") or PROACTIVE_CONTACT_DAILY_HARD_LIMIT))
        contact_batch_size = max(1, int(cfg.get("high_intent_contact_batch_size") or 20))
        result = {"enabled": bool(cfg.get("high_intent_pipeline_enabled", False)), "paused": bool(cfg.get("high_intent_pipeline_paused", False)), "dry_run": bool(cfg.get("proactive_action_dry_run", True)), "auto_execute": bool(cfg.get("high_intent_auto_execute", False)), "schedule": str(cfg.get("high_intent_schedule") or "workdays 09:05-17:05 Asia/Shanghai"), "daily_limit": daily_limit, "collection_batch_size": collection_batch_size, "contact_batch_size": contact_batch_size, "today_action_count": int(self.daily_action_count()), "batches": batches, "runs": runs}
        # Keep the operator link usable before the first successful run.
        result["rule_view"] = {"document_url": str(cfg.get("high_intent_rule_base_url") or "")}
        snapshot = self.store.latest_snapshot()
        if snapshot:
            try:
                rule = json.loads(snapshot["rule_json"])
                last_read = next((run.get("rule_read_at") for run in runs if run.get("rule_read_at")), snapshot["created_at"])
                result["rule_view"] = self.rule_view(rule, {"document_url": str(cfg.get("high_intent_rule_base_url") or ""), "last_read_at": datetime.fromtimestamp(int(last_read), CHINA_TZ).isoformat(timespec="seconds")})
            except Exception as exc:
                result["rule_error"] = str(exc)
        latest_run = runs[0] if runs else None
        if latest_run and latest_run.get("status") == "run_failed":
            result["rule_error"] = str(latest_run.get("error_summary") or "pipeline run failed")
        return result

    @staticmethod
    def rule_view(rule: dict[str, Any], source: dict[str, Any] | None = None) -> dict[str, Any]:
        rule = normalize_rule(rule)
        def display(item):
            dimension = item["dimension"]
            prefix = f"近{item['window_hours']}小时" if item.get("window_hours") else ""
            if dimension == "用户状态码":
                value = item["value"] if item["operator"] != "IN" else item["value"][0]
                return f"用户状态为{USER_STATUS_LABELS.get(value, value)}"
            if dimension == "累计购买商品数":
                prefix = "全量历史"
            return f"{prefix}{DIMENSIONS[dimension]['label']} {item['operator']} {item['value']}"
        conditions = [{"display": display(item), **item} for item in rule["conditions"]]
        return {"version": f"V{rule['rule_version']}", "conditions": conditions, "filter_summary": "、".join(item["display"] for item in conditions), "verification_message": rule["verify_message"], **(source or {})}

    def preview_collection(self) -> dict[str, Any]:
        """Read the next Doris intake without creating a batch or a record.

        This is deliberately separate from :meth:`run`: it reads the same
        published rule, Doris result and phone-resolution source, but never
        snapshots a rule, writes SQLite, writes Feishu, or invokes a buyer
        profile sink.  It is the release gate for a new customer dimension.
        """
        cfg = self.config()
        if not cfg.get("high_intent_pipeline_enabled", False):
            raise PipelineError("high-intent pipeline is disabled", 403)
        if not cfg.get("high_intent_collection_enabled", False):
            raise PipelineError("high-intent collection is disabled", 403)
        if cfg.get("high_intent_pipeline_paused", False):
            raise PipelineError("high-intent pipeline is paused", 409)
        rule = normalize_rule(self.rule_provider())
        if rule["publish_status"] != "已发布":
            raise PipelineError("no published rule is available", 409)
        rows = parse_doris_rows(self.doris_runner(compile_high_intent_query(rule)))
        excluded = self.store.excluded_uid_hashes() | set(self.known_customer_hashes())
        unique: dict[str, dict[str, Any]] = {}
        invalid_uid_rows = 0
        duplicate_uid_rows = 0
        excluded_uid_rows = 0
        invalid_customer_role_rows = 0
        unknown_customer_role_rows = 0
        for row in rows:
            uid = str(row.get("buyer_uid") or row.get("uid") or "").strip()
            if not UID_RE.fullmatch(uid):
                invalid_uid_rows += 1
                continue
            role = str(row.get("customer_role") or "").strip()
            if not role:
                unknown_customer_role_rows += 1
            if role not in AUTOMATION_CUSTOMER_ROLES:
                invalid_customer_role_rows += 1
                continue
            if identifier_hash(uid) in excluded:
                excluded_uid_rows += 1
                continue
            if uid in unique:
                duplicate_uid_rows += 1
                continue
            unique[uid] = row
        collection_batch_size = max(1, int(cfg.get("high_intent_collection_batch_size") or PROACTIVE_CONTACT_DAILY_HARD_LIMIT))
        selected = list(unique.items())[:collection_batch_size]
        phones = self.phone_resolver([uid for uid, _row in selected]) if selected else {}
        valid_phone_count = sum(
            1 for uid, _row in selected
            if normalize_mainland_mobile(phones.get(uid))
        )
        return {
            "rule_version": int(rule["rule_version"]),
            "doris_row_count": len(rows),
            "invalid_uid_row_count": invalid_uid_rows,
            "invalid_customer_role_row_count": invalid_customer_role_rows,
            "unknown_customer_role_row_count": unknown_customer_role_rows,
            "duplicate_uid_row_count": duplicate_uid_rows,
            "excluded_uid_row_count": excluded_uid_rows,
            "eligible_uid_count": len(unique),
            "daily_remaining": None,
            "proposed_row_count": len(selected),
            "phone_resolved_count": valid_phone_count,
            "phone_missing_or_invalid_count": len(selected) - valid_phone_count,
            "buyer_profile_calls": 0,
            "feishu_writes": 0,
            "local_writes": 0,
            "empty_overwrite_risk": 0,
        }

    def run(self, *, trigger_type: str = "manual", run_key: str = "", collect_only: bool = False, manual: bool = False) -> dict[str, Any]:
        """Collect one bounded intake or create an add batch; manual skips auto switches."""
        if not manual and not self.config().get("high_intent_pipeline_enabled", False):
            raise PipelineError("high-intent pipeline is disabled", 403)
        if collect_only and not manual and not self.config().get("high_intent_collection_enabled", False):
            raise PipelineError("high-intent collection is disabled", 403)
        run = self.store.begin_run(trigger_type, run_key)
        rule_read_at = None
        try:
            if self.config().get("high_intent_pipeline_paused", False):
                raise PipelineError("high-intent pipeline is paused", 409)
            rule = normalize_rule(self.rule_provider())
            rule_read_at = self.store.clock()
            if rule["publish_status"] != "已发布":
                raise PipelineError("no published rule is available", 409)
            snapshot = self.store.snapshot(rule)
            if not collect_only and self.store.active_batch():
                raise PipelineError("another proactive batch is still active", 409)
            remaining = None
            if not collect_only:
                daily_limit = max(1, int(self.config().get("proactive_contacts_daily_limit") or PROACTIVE_CONTACT_DAILY_HARD_LIMIT))
                remaining = max(0, daily_limit - int(self.daily_action_count()))
                if remaining <= 0:
                    raise PipelineError("daily proactive contact limit reached", 429)
            rows = parse_doris_rows(self.doris_runner(compile_high_intent_query(rule)))
            excluded = self.store.excluded_uid_hashes() | set(self.known_customer_hashes())
            unique: dict[str, dict[str, Any]] = {}
            for row in rows:
                uid = str(row.get("buyer_uid") or row.get("uid") or "").strip()
                role = str(row.get("customer_role") or "").strip()
                if UID_RE.fullmatch(uid) and role in AUTOMATION_CUSTOMER_ROLES and identifier_hash(uid) not in excluded:
                    unique.setdefault(uid, row)
            # Intake is bounded per run; only add batches consume a daily quota.
            if collect_only:
                target_size = max(1, int(self.config().get("high_intent_collection_batch_size") or PROACTIVE_CONTACT_DAILY_HARD_LIMIT))
            else:
                contact_batch_size = max(1, int(self.config().get("high_intent_contact_batch_size") or 20))
                maximum = min(rule["batch_size_max"], remaining, contact_batch_size)
                minimum = min(rule["batch_size_min"], maximum)
                target_size = secrets.SystemRandom().randint(minimum, maximum) if maximum else 0
            selected = list(unique.items())[:target_size]
            if not selected:
                raise PipelineError("no new eligible customers were returned", 409)
            phones = self.phone_resolver([uid for uid, _row in selected])
            candidates = []
            customers = []
            batch_id = uuid.uuid4().hex
            for uid, row in selected:
                phone = normalize_mainland_mobile(phones.get(uid))
                profile = {key: value for key, value in row.items() if key not in {"buyer_uid", "uid", "phone", "mobile"}}
                customer_item = {"uid": uid, "phone": phone, "profile": profile, "batch_id": batch_id, "rule_id": rule["rule_id"], "rule_version": rule["rule_version"], "rule_hash": snapshot["rule_hash"], "first_pool_at": self.store.clock(), "last_hit_at": self.store.clock(), "doris_snapshot": profile, "status": "待执行" if phone else "手机号异常"}
                customers.append(customer_item)
                candidates.append({"uid_ciphertext": encrypt_identifier(uid), "uid_hash": identifier_hash(uid), "uid_mask": mask_identifier(uid), "phone_ciphertext": encrypt_identifier(phone) if phone else "", "phone_hash": identifier_hash(phone) if phone else "", "phone_mask": mask_identifier(phone), "profile": profile, "selection_reason": "published_high_intent_rule", "status": "ready" if phone else "pending_review", "exception_type": None if phone else "invalid_phone", "error_summary": "" if phone else "手机号缺失或格式非法"})
            # Commit only the local lifecycle records here.  The scheduled
            # projection pushes their approved fields to the customer Base;
            # the buyer-profile Base is never part of this flow.
            self.customer_sink(customers)
            if collect_only:
                self.store.finish_run(run["id"], "collection_completed", candidate_count=len(candidates), rule_read_at=rule_read_at)
                self.logger("high_intent_collection_completed", {"candidate_count": len(candidates), "rule_hash": snapshot["rule_hash"]})
                return {"status": "collection_completed", "candidate_count": len(candidates), "rule_view": self.rule_view(rule)}
            batch = self.store.create_batch(snapshot, candidates, bool(self.config().get("proactive_action_dry_run", True)), batch_id=batch_id)
            self.store.finish_run(run["id"], "batch_created", batch_id=batch_id, candidate_count=len(candidates), rule_read_at=rule_read_at)
            self.logger("high_intent_batch_created", {"batch_id": batch["batch_id"], "candidate_count": len(candidates), "rule_hash": snapshot["rule_hash"]})
            detail = self.store.batch_detail(batch["batch_id"]) or batch
            detail["rule_view"] = self.rule_view(rule)
            return detail
        except Exception as exc:
            self.store.finish_run(run["id"], "run_failed", rule_read_at=rule_read_at, error_summary=str(exc))
            raise

    def approve(self, batch_id: str, verify_message: str, operator_id: str, included_ids: Iterable[int] | None = None) -> dict[str, Any]:
        verify_message = str(verify_message or "").strip()
        max_chars = int(self.config().get("proactive_verify_max_chars") or DEFAULT_VERIFY_MAX_CHARS)
        if not verify_message or len(verify_message) > max_chars:
            raise PipelineError(f"verify_message must be 1-{max_chars} characters")
        batch = self.store.batch_detail(batch_id)
        if not batch:
            raise PipelineError("batch not found", 404)
        if batch["status"] == "approved":
            return batch
        if batch["status"] not in {"ready", "pending_approval"} or int(batch["expires_at"]) < now_epoch():
            raise PipelineError("batch cannot be approved", 409)
        included = {int(value) for value in included_ids} if included_ids is not None else {item["id"] for item in batch["candidates"]}
        for candidate in batch["candidates"]:
            if candidate["id"] not in included and candidate["status"] in {"ready", "pending_approval"}:
                self.store.update_candidate(candidate["id"], "cancelled")
        approved = self.store.set_batch(batch_id, "approved", operator_id=operator_id, verify_message=verify_message)
        self.store.override_candidate_verify_messages(batch_id, verify_message)
        return approved

    def cancel(self, batch_id: str, operator_id: str) -> dict[str, Any]:
        batch = self.store.batch_detail(batch_id)
        if not batch or batch["status"] not in {"ready", "executing", "completed_with_exceptions", "pending_approval", "approved", "blocked"}:
            raise PipelineError("batch cannot be cancelled", 409)
        return self.store.set_batch(batch_id, "cancelled", operator_id=operator_id)

    def resolve(self, batch_id: str, candidate_id: int, candidate_ref: str, operator_id: str) -> dict[str, Any]:
        batch = self.store.batch_detail(batch_id)
        if not batch or batch["status"] not in {"executing", "completed_with_exceptions", "completed"}:
            raise PipelineError("candidate cannot be resolved in this batch", 409)
        candidate = next((item for item in batch["candidates"] if int(item["id"]) == int(candidate_id)), None)
        if not candidate or candidate.get("status") not in {"pending_review", "review_failed"}:
            raise PipelineError("candidate is not waiting for review", 409)
        candidate_ref = str(candidate_ref or "").strip()
        allowed_refs = {str(item.get("candidate_ref") or "") for item in candidate.get("review_candidates") or []}
        if not candidate_ref or candidate_ref not in allowed_refs:
            raise PipelineError("candidate_ref must match a recorded search candidate")
        return self.store.update_candidate(
            candidate_id,
            "review_retrying",
            selected_candidate_ref=candidate_ref,
            error_summary="",
            operator_id=operator_id,
            reviewed=True,
            increment_retry=True,
        )

    def retry(self, batch_id: str, candidate_id: int, operator_id: str) -> dict[str, Any]:
        # Manual and automatic retries share this row-level claim. A manual
        # click racing the scheduler cannot start a second attempt.
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            candidate = self.store._one(conn, "SELECT * FROM proactive_batch_candidates WHERE batch_id=? AND id=?", (batch_id, candidate_id))
            if not candidate or candidate.get("status") not in {"pending_review", "review_failed"}:
                raise PipelineError("only a failed candidate can be retried", 409)
            if str(candidate.get("exception_type") or "") not in {"search_failed", "request_failed", "daily_limit", "weiling_unavailable"}:
                raise PipelineError("this exception requires candidate selection or ignore", 409)
            now = self.store.clock()
            conn.execute("UPDATE proactive_batch_candidates SET status='review_retrying',error_summary='',operator_id=?,reviewed_at=?,retry_count=retry_count+1,proactive_action_id=NULL,updated_at=? WHERE id=?",
                         (operator_id, now, now, candidate_id))
            return self.store._one(conn, "SELECT * FROM proactive_batch_candidates WHERE id=?", (candidate_id,)) or {}

    def ignore(self, batch_id: str, candidate_id: int, operator_id: str) -> dict[str, Any]:
        candidate = self.store.candidate(batch_id, candidate_id)
        if not candidate or candidate.get("status") not in {"pending_review", "review_failed"}:
            raise PipelineError("candidate cannot be ignored", 409)
        return self.store.update_candidate(candidate_id, "ignored", operator_id=operator_id, reviewed=True)


def scheduler_due(now: datetime, last_run_epoch: int | None) -> bool:
    local_now = now.replace(tzinfo=CHINA_TZ) if now.tzinfo is None else now.astimezone(CHINA_TZ)
    if local_now.weekday() >= 5 or not (9 <= local_now.hour <= 17) or (local_now.hour == 9 and local_now.minute < 5):
        return False
    if last_run_epoch is None:
        return True
    last = datetime.fromtimestamp(last_run_epoch, CHINA_TZ)
    return (last.date(), last.hour) != (local_now.date(), local_now.hour)


def scheduler_slot_key(now: datetime) -> str:
    local_now = now.replace(tzinfo=CHINA_TZ) if now.tzinfo is None else now.astimezone(CHINA_TZ)
    return "schedule:" + local_now.strftime("%Y%m%d%H")
