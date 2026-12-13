"""Start the bundled 微灵 client and the SCRM executable together."""

import argparse
import ctypes
import os
import json
import subprocess
import sys
from pathlib import Path


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "scrm_executable": "SCRM.exe",
    "weiling_relative_dir": "weiling",
    "weiling_patterns": ("Weiling.exe", "*.exe"),
    "auto_start_weiling": True,
    "elevate_weiling_when_required": True,
    "account_manager_registry": "multi-account/registry.db",
}
# ========================================================================


def find_weiling(root: Path, scrm_path: Path) -> Path | None:
    preferred = root / USER_CONFIG["weiling_relative_dir"]
    candidates = []
    for base in (preferred, root):
        if not base.exists():
            continue
        for pattern in USER_CONFIG["weiling_patterns"]:
            candidates.extend(base.glob(pattern))
    excluded = {scrm_path.resolve(), (root / "Update.exe").resolve(), (root / "Launcher.exe").resolve()}
    for candidate in candidates:
        if candidate.is_file() and candidate.resolve() not in excluded:
            return candidate
    return None


def elevate_process(path: Path, cwd: Path) -> None:
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(path), None, str(cwd), 1)
    if int(result) <= 32:
        raise OSError(f"failed to elevate {path.name}: ShellExecuteW returned {result}")


def start_process(path: Path, cwd: Path, *, allow_elevation: bool = False):
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        return subprocess.Popen([str(path)], cwd=str(cwd), creationflags=flags)
    except OSError as exc:
        # WinError 740 is the authoritative signal.  Keeping this branch
        # platform-neutral also makes the launcher behavior testable on a
        # non-Windows CI host; a non-Windows process will not naturally emit it.
        if allow_elevation and getattr(exc, "winerror", None) == 740:
            elevate_process(path, cwd)
            return None
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Start AI-SCRM and bundled 微灵")
    parser.add_argument("--root", default=str(Path(sys.executable).resolve().parent))
    parser.add_argument("--scrm", default=USER_CONFIG["scrm_executable"])
    parser.add_argument("--skip-weiling", action="store_true")
    parser.add_argument("--start-weiling", action="store_true", help="Explicitly start 微灵")
    parser.add_argument("--legacy", action="store_true", help="Start the legacy single-account bundle")
    parser.add_argument("--prepare-customer-ownership", action="store_true", help="Adopt verified existing customer histories without starting services")
    parser.add_argument("--stop-for-update", action="store_true", help="Stop registered SCRM workbenches before replacing this installation")
    parser.add_argument("--report-file", default="", help="Write aggregate maintenance results to this file")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    data_root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "AI-SCRM"
    if args.prepare_customer_ownership or args.stop_for_update:
        from scrm_account_manager import AccountManager
        manager = AccountManager(root, data_root)
        if args.prepare_customer_ownership:
            report = manager.seed_customer_ownership()
        else:
            stopped = []
            for account in manager.list_accounts():
                if manager.runtime.processes.health(account["instance_id"])["alive"]:
                    manager.runtime.stop(account["principal_id"], account["binding_id"],
                                         expected_executable=str(root / USER_CONFIG["scrm_executable"]))
                    stopped.append(account["instance_id"])
            report = {"stopped_instances": stopped, "count": len(stopped)}
        if args.report_file:
            Path(args.report_file).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    if not args.legacy and not args.skip_weiling and not args.start_weiling:
        from scrm_account_manager import AccountManager, show_manager

        manager = AccountManager(root, data_root)
        return show_manager(manager)
    scrm_path = Path(args.scrm)
    if not scrm_path.is_absolute():
        scrm_path = root / scrm_path
    if not scrm_path.exists():
        print(f"SCRM executable not found: {scrm_path}", file=sys.stderr)
        return 2
    if not args.skip_weiling and (args.start_weiling or USER_CONFIG["auto_start_weiling"]):
        weiling = find_weiling(root, scrm_path)
        if weiling:
            start_process(
                weiling,
                weiling.parent,
                allow_elevation=bool(USER_CONFIG["elevate_weiling_when_required"]),
            )
        else:
            print("微灵 executable not found; continuing with SCRM only", file=sys.stderr)
    scrm = start_process(scrm_path, root)
    return int(scrm.wait() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
