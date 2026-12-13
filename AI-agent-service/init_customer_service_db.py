import sqlite3
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "customer_service.db"
SCHEMA_PATH = BASE_DIR / "customer_service_schema.sql"


def main():
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(schema)
        conv_columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
        for column, definition in {
            "account_id": "TEXT",
            "client_id": "INTEGER",
            "raw_conversation_id": "TEXT",
            "group_member_count": "INTEGER",
            "is_external_group": "INTEGER",
        }.items():
            if column not in conv_columns:
                conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} {definition}")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
        if "account_id" not in columns:
            conn.execute("ALTER TABLE messages ADD COLUMN account_id TEXT")
        if "client_id" not in columns:
            conn.execute("ALTER TABLE messages ADD COLUMN client_id INTEGER")
        if "message_type" not in columns:
            conn.execute("ALTER TABLE messages ADD COLUMN message_type TEXT")
        reply_columns = {row["name"] for row in conn.execute("PRAGMA table_info(reply_records)")}
        if "account_id" not in reply_columns:
            conn.execute("ALTER TABLE reply_records ADD COLUMN account_id TEXT")
        if "client_id" not in reply_columns:
            conn.execute("ALTER TABLE reply_records ADD COLUMN client_id INTEGER")
        need_columns = {row["name"] for row in conn.execute("PRAGMA table_info(merchant_needs)")}
        if "account_id" not in need_columns:
            conn.execute("ALTER TABLE merchant_needs ADD COLUMN account_id TEXT")
        if "client_id" not in need_columns:
            conn.execute("ALTER TABLE merchant_needs ADD COLUMN client_id INTEGER")
        if "last_message_at" not in need_columns:
            conn.execute("ALTER TABLE merchant_needs ADD COLUMN last_message_at INTEGER")
        if "last_reply_at" not in need_columns:
            conn.execute("ALTER TABLE merchant_needs ADD COLUMN last_reply_at INTEGER")
        media_columns = {row["name"] for row in conn.execute("PRAGMA table_info(media_files)")}
        if "account_id" not in media_columns:
            conn.execute("ALTER TABLE media_files ADD COLUMN account_id TEXT")
        if "client_id" not in media_columns:
            conn.execute("ALTER TABLE media_files ADD COLUMN client_id INTEGER")
        if "sha256" not in media_columns:
            conn.execute("ALTER TABLE media_files ADD COLUMN sha256 TEXT")
        if "attempt_count" not in media_columns:
            conn.execute("ALTER TABLE media_files ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) "
            "VALUES ('schema_version', '1', strftime('%s','now'))"
        )
        conn.commit()

    with sqlite3.connect(DB_PATH) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            )
        ]

    print(f"database: {DB_PATH}")
    print("tables:")
    for table in tables:
        print(f"- {table}")


if __name__ == "__main__":
    main()
