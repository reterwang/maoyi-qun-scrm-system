"""Reset one customer-dimension intake window without deleting execution history."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scrm_lifecycle import LifecycleStore


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "db_path": str(Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "AI-SCRM" / "customer_service.db"),
    "dimension_target_id": "tblAZSjYF8PajGz8",
    "reason": "retry after customer dimension target correction",
}
# ========================================================================


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="重置客户维表的今日取数额度；不会删除主动加人历史记录。")
    parser.add_argument("--db-path", default=USER_CONFIG["db_path"])
    parser.add_argument("--dimension-target-id", default=USER_CONFIG["dimension_target_id"])
    parser.add_argument("--reason", default=USER_CONFIG["reason"])
    parser.add_argument("--execute", action="store_true", help="写入重置点；省略时只读预览")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    db_path = Path(args.db_path).expanduser().resolve()
    if not db_path.is_file():
        print(json.dumps({"ok": False, "error": f"数据库不存在：{db_path}"}, ensure_ascii=False))
        return 2

    def connect():
        connection = sqlite3.connect(db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        # This tool is also the recovery path for databases created by a
        # package before quota-reset accounting existed.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS proactive_dimension_quota_resets (
                dimension_target_id TEXT PRIMARY KEY,
                reset_at INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        connection.commit()
        return connection

    store = LifecycleStore(connect)
    target = str(args.dimension_target_id or "").strip()
    before = store.collection_count_today(target)
    result = {
        "ok": True,
        "mode": "execute" if args.execute else "dry-run",
        "dimension_target_id": target,
        "count_before": before,
        "historical_actions_deleted": 0,
    }
    if args.execute:
        result["reset"] = store.reset_collection_quota(target, reason=args.reason)
        result["count_after"] = store.collection_count_today(target)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
