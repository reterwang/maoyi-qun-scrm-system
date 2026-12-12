"""Export approved local SCRM runtime credentials to a portable dotenv file."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "secret_store_path": str(
        Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        / "AI-SCRM"
        / "high_intent_secrets.bin"
    ),
    "secret_names": (
        "feishu_app_secret",
        "feishu_handoff_app_secret",
        "doris_password",
        "oneservice_oa",
        "oneservice_ak",
    ),
}
# ========================================================================


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scrm_local_secrets import LocalSecretError, LocalSecretStore, SECRET_ENVIRONMENT


def export_env(target: Path, source: Path) -> dict[str, object]:
    store = LocalSecretStore(source)
    values = {name: store.get(name) for name in USER_CONFIG["secret_names"]}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise LocalSecretError("missing local credentials: " + ", ".join(missing))
    if any("\r" in value or "\n" in value for value in values.values()):
        raise LocalSecretError("local credential cannot be represented in dotenv format")
    target.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(
        f"{SECRET_ENVIRONMENT[name]}={values[name]}" for name in USER_CONFIG["secret_names"]
    ) + "\n"
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    os.replace(temporary, target)
    return {"ok": True, "target": str(target), "credential_names": list(USER_CONFIG["secret_names"])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the local SCRM credentials as a dotenv file")
    parser.add_argument("--target", required=True, help="destination .env path")
    parser.add_argument("--source", default=USER_CONFIG["secret_store_path"], help="DPAPI credential store path")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(export_env(Path(args.target), Path(args.source)), ensure_ascii=False))
        return 0
    except (LocalSecretError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
