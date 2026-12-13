"""Package explicitly selected Markdown for review before moving to WeKnora."""

# USER_CONFIG: CLI overrides defaults. No credentials or remote writes are used.
USER_CONFIG = {"business_id": "", "source_dir": "", "output_dir": ""}

import argparse
import hashlib
import json
from pathlib import Path
import re
import tempfile
import uuid


def prepare(source_dir: Path, output_dir: Path, business_id: str, *, apply: bool = False) -> dict:
    """Create a portable, unapproved inventory; never reuse remote document IDs."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", business_id):
        raise ValueError("A valid explicit business ID is required")
    if source_dir.is_symlink() or source_dir.is_junction():
        raise ValueError("Source links are not allowed")
    source = source_dir.resolve(strict=True)
    output = output_dir.resolve()
    if not source.is_dir() or output.exists() or output == source or output.is_relative_to(source):
        raise ValueError("Use an existing source and a new output outside the source")
    entries = []
    contents = {}
    total_bytes = 0
    for path in sorted(source.rglob("*")):
        if path.is_symlink() or path.is_junction():
            raise ValueError("Source links are not allowed")
        if not path.is_file() or path.suffix.lower() != ".md":
            continue
        if not path.resolve().is_relative_to(source) or path.stat().st_size > 10_000_000:
            raise ValueError("Source scope or document size is invalid")
        content = path.read_bytes()
        content.decode("utf-8-sig")  # Fail before creating a partial bundle.
        total_bytes += len(content)
        if len(entries) >= 10_000 or total_bytes > 100_000_000:
            raise ValueError("Split the migration into smaller batches")
        relative = path.relative_to(source).as_posix()
        identity = str(uuid.uuid5(uuid.NAMESPACE_URL, "scrm-migration:" + business_id + ":" + relative))
        target = "documents/" + identity + ".md"
        entries.append({"migration_id": identity, "source_path": relative, "file": target,
                        "content_hash": "sha256:" + hashlib.sha256(content).hexdigest(),
                        "review_approved": False, "verification_questions": [],
                        "target_candidate_id": None, "target_document_id": None,
                        "phase": "pending_review"})
        contents[target] = content
    if not entries:
        raise ValueError("No Markdown documents selected")
    manifest = {"schema_version": 1, "business_id": business_id,
                "purpose": "review_inventory_only", "documents": entries}
    if apply:
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".weknora-migration-", dir=output.parent) as temporary:
            staged = Path(temporary) / "bundle"
            (staged / "documents").mkdir(parents=True)
            for relative, content in contents.items():
                (staged / relative).write_bytes(content)
            (staged / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            # A new directory only; never merge into or overwrite an earlier run.
            if output.exists():
                raise ValueError("Output already exists")
            staged.rename(output)
    return {"dry_run": not apply, "document_count": len(entries), "bytes": total_bytes,
            "remote_writes": 0, "activated": 0}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--business-id", default=USER_CONFIG["business_id"], required=not USER_CONFIG["business_id"])
    parser.add_argument("--source-dir", type=Path, default=USER_CONFIG["source_dir"], required=not USER_CONFIG["source_dir"])
    parser.add_argument("--output-dir", type=Path, default=USER_CONFIG["output_dir"], required=not USER_CONFIG["output_dir"])
    parser.add_argument("--apply", action="store_true", help="Write a new local bundle; never upload or activate knowledge")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prepare(args.source_dir, args.output_dir, args.business_id, apply=args.apply)))
        return 0
    except (OSError, ValueError, UnicodeError):
        print("Migration preparation failed: check business ID, UTF-8 Markdown, source scope and new output directory.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
