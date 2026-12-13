#!/usr/bin/env python3
"""Read-only bridge between the SCRM high-intent pipeline and a local Doris helper.

USER_CONFIG values are intentionally local-machine paths.  Do not put database
credentials in this file or commit credentials to the repository.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any


USER_CONFIG = {
    "source_script_path": r"C:\\Users\\admin\\Downloads\\doris_query.py",
}


def json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def require_read_only_sql(sql: str) -> str:
    statement = sql.strip()
    if not re.match(r"^(?:WITH|SELECT)\b", statement, re.IGNORECASE):
        raise ValueError("only SELECT/WITH statements are permitted")
    if ";" in statement.rstrip(";"):
        raise ValueError("multiple statements are not permitted")
    return statement


def load_helper(path: Path):
    spec = importlib.util.spec_from_file_location("local_doris_query", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load the configured Doris helper")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    sql = require_read_only_sql(sys.stdin.read())
    source_path = Path(USER_CONFIG["source_script_path"])
    if not source_path.is_file():
        raise FileNotFoundError(f"Doris helper not found: {source_path}")

    helper = load_helper(source_path)
    columns, rows = helper.DorisConnectionPool().query(sql)
    result = [
        {str(column): json_value(value) for column, value in zip(columns, row)}
        for row in rows
    ]
    print(json.dumps(result, ensure_ascii=False, default=json_value))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Doris SCRM runner error: {exc}", file=sys.stderr)
        raise SystemExit(1)
