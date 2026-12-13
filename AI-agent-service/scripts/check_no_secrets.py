"""Reject obvious credentials and private key material from Git-tracked files."""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "max_file_bytes": 2 * 1024 * 1024,
    "allowed_placeholders": {
        "change-me",
        "your-key",
        "your-token",
        "example",
        "test-secret",
        "dev-secret",
        "adminpass123!",
    },
    "skip_suffixes": {".png", ".jpg", ".jpeg", ".gif", ".ico", ".xlsx", ".xls", ".pdf", ".docx"},
}
# ========================================================================

PRIVATE_KEY_PATTERN = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |ED25519 )?PRIVATE KEY-----")
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~-]{16,}")
DIFY_KEY_PATTERN = re.compile(r"\bapp-[A-Za-z0-9_-]{16,}\b")
ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|rag[_-]?token|ai[_-]?token|client[_-]?secret|password|passwd|secret)\b"
    r"\s*(?:=|:)\s*[\"']([^\"']{6,})[\"']"
)


def tracked_files(repo: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repo, check=True, capture_output=True
    )
    return [repo / item.decode("utf-8", "surrogateescape") for item in result.stdout.split(b"\0") if item]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--max-file-bytes", type=int, default=USER_CONFIG["max_file_bytes"])
    args = parser.parse_args()
    repo = args.repo.resolve()
    findings: list[str] = []

    for path in tracked_files(repo):
        if not path.is_file() or path.suffix.lower() in USER_CONFIG["skip_suffixes"]:
            continue
        if path.stat().st_size > max(1, args.max_file_bytes):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        relative = path.relative_to(repo).as_posix()
        for line_number, line in enumerate(text.splitlines(), 1):
            if PRIVATE_KEY_PATTERN.search(line):
                findings.append(f"{relative}:{line_number}: private key material")
            if BEARER_PATTERN.search(line):
                findings.append(f"{relative}:{line_number}: hard-coded bearer token")
            if DIFY_KEY_PATTERN.search(line):
                findings.append(f"{relative}:{line_number}: hard-coded Dify key")
            for match in ASSIGNMENT_PATTERN.finditer(line):
                value = match.group(1).strip().lower()
                if value not in USER_CONFIG["allowed_placeholders"] and not value.startswith("${"):
                    findings.append(f"{relative}:{line_number}: hard-coded credential assignment")

    if findings:
        print("Potential secrets found:")
        for finding in findings:
            print(f"- {finding}")
        return 1
    print("Secret scan passed for Git-tracked files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
