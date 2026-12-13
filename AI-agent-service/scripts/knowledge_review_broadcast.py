"""Send the knowledge-review daily Feishu broadcast.

The Runtime starts the same service during normal startup. This script is a
safe manual/cron entry point for environments where the Runtime is managed by
another process.
"""

USER_CONFIG = {
    "report_date": "",  # YYYY-MM-DD; empty means today in configured timezone
    "force": False,
}

import argparse
from datetime import date

from ai_customer_service.app.config import get_settings
from ai_customer_service.app.knowledge_broadcast_service import KnowledgeBroadcastService


def main() -> int:
    parser = argparse.ArgumentParser(description="发送知识审核日报到飞书")
    parser.add_argument("--report-date", default=USER_CONFIG["report_date"])
    parser.add_argument("--force", action=argparse.BooleanOptionalAction, default=USER_CONFIG["force"])
    args = parser.parse_args()
    report_date = date.fromisoformat(args.report_date) if args.report_date else None
    service = KnowledgeBroadcastService(get_settings())
    service.initialize()
    result = service.send(report_date, force=args.force)
    print(result.get("text") or result.get("reason") or result)
    return 0 if result.get("sent") or result.get("reason") in {"disabled", "webhook_not_configured", "already_sent"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
