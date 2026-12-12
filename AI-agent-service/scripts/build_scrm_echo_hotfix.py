"""Rebuild the verified 1.0.101 client while retaining its exact bundled dependencies."""
import argparse
import hashlib
import json
import marshal
from pathlib import Path
import shutil
import sys
import tempfile

from PyInstaller.archive.readers import CArchiveReader
from PyInstaller.archive.writers import CArchiveWriter
from PyInstaller.building.utils import replace_filename_in_code_object
from PyInstaller.utils.win32 import winutils

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "original_exe": "dist/windows/AI-SCRM-1.0.101/SCRM.exe",
    "original_sha256": "2a875c06dbb5331c33204f910439f388b1e6a9fefd547b5ff3849bf1d6491a04",
    "source": "",  # Verified staged 1.0.101 source plus the echo-only patch.
    "version": "1.0.102",
    "output": "dist/echo-hotfix-1.0.102/SCRM.exe",
}
# ========================================================================


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class RawArchiveWriter(CArchiveWriter):
    def _write_entry(self, stream, entry):
        name, path, compressed, typecode = entry
        if typecode == "o":
            return self._write_blob(stream, b"", name, "o")
        return self._write_file(stream, path, name, typecode, compress=compressed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ["original_exe", "source", "version", "output"]:
        parser.add_argument("--" + key.replace("_", "-"), default=USER_CONFIG[key])
    args = parser.parse_args()
    repo = Path(__file__).resolve().parent.parent
    absolute = lambda value: Path(value) if Path(value).is_absolute() else repo / value
    original, output = absolute(args.original_exe), absolute(args.output)
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("The original frozen client requires Python 3.12 bytecode")
    if digest(original) != USER_CONFIG["original_sha256"]:
        raise ValueError("Original client does not match the verified 1.0.101 deployment")
    if not args.source:
        raise ValueError("Provide the verified staged hotfix source")
    output.parent.mkdir(parents=True, exist_ok=True)
    archive = CArchiveReader(str(original))
    config = json.loads(archive.extract("customer_service_config.packaged.json").decode("utf-8-sig"))
    config["app_version"] = args.version
    code = compile(absolute(args.source).read_text(encoding="utf-8-sig"), "wecom_customer_service_demo.py", "exec")
    code = replace_filename_in_code_object(code, "wecom_customer_service_demo.py")
    replacements = {
        "wecom_customer_service_demo": marshal.dumps(code),
        "customer_service_config.packaged.json": json.dumps(config, ensure_ascii=False, indent=2).encode("utf-8"),
    }
    with tempfile.TemporaryDirectory(prefix="scrm-echo-archive-") as temporary:
        temp = Path(temporary)
        entries = []
        for index, (name, info) in enumerate(archive.toc.items()):
            path = temp / str(index)
            path.write_bytes(replacements.get(name, archive.extract(name)))
            entries.append((name, str(path), bool(info[3]), info[4]))
        entries.extend((option, "", False, "o") for option in archive.options)
        package = temp / "client.pkg"
        RawArchiveWriter(str(package), entries, "python312.dll")
        staged = temp / "SCRM.exe"
        with staged.open("wb") as target, original.open("rb") as source:
            target.write(source.read(archive._start_offset))
            with package.open("rb") as payload:
                shutil.copyfileobj(payload, target)
        winutils.update_exe_pe_checksum(str(staged))
        rebuilt = CArchiveReader(str(staged))
        if set(rebuilt.toc) != set(archive.toc) or rebuilt.options != archive.options:
            raise ValueError("Bundled runtime entries drifted")
        changed = [name for name in archive.toc if rebuilt.extract(name) != archive.extract(name)]
        if set(changed) != set(replacements):
            raise ValueError("Unexpected bundle changes")
        shutil.copy2(staged, output)
    result = {"version": args.version, "sha256": digest(output), "original_sha256": digest(original),
              "retained_archive_entries": len(archive.toc) - len(replacements), "changed_entries": sorted(changed),
              "schema_changed": False, "update_scope": ["SCRM.exe"]}
    (output.parent / "build-verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
