"""SCRM-only updater used by Update.exe and source-mode smoke tests."""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path


# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "request_timeout_seconds": 60,
    "max_package_bytes": 1024 * 1024 * 1024,
    "poll_seconds": 1,
    "wait_timeout_seconds": 30,
    "force_wait_seconds": 10,
    "health_timeout_seconds": 45,
}
# ========================================================================


class UpdateError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_verified_package(url: str, expected_sha256: str, destination: Path) -> Path:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".part")
    digest = hashlib.sha256()
    total = 0
    request = urllib.request.Request(str(url).strip(), headers={"User-Agent": "AI-SCRM-Updater/1"})
    try:
        with urllib.request.urlopen(request, timeout=USER_CONFIG["request_timeout_seconds"]) as response:
            with temporary.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > USER_CONFIG["max_package_bytes"]:
                        raise UpdateError("update package is too large")
                    digest.update(chunk)
                    output.write(chunk)
        actual = digest.hexdigest().lower()
        if actual != str(expected_sha256).strip().lower():
            raise UpdateError(f"sha256 mismatch: expected {expected_sha256}, got {actual}")
        os.replace(temporary, destination)
        return destination
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not process:
            return False
        try:
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(process, ctypes.byref(code))
            return code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(process)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _terminate_pid(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        import ctypes

        process = ctypes.windll.kernel32.OpenProcess(0x0001, False, int(pid))
        if not process:
            return
        try:
            if not ctypes.windll.kernel32.TerminateProcess(process, 1):
                raise UpdateError(f"failed to terminate process {pid}")
        finally:
            ctypes.windll.kernel32.CloseHandle(process)
        return
    os.kill(pid, signal.SIGTERM)


def stop_pid_for_update(pid: int, timeout_seconds: int, force_wait_seconds: int = 10) -> None:
    deadline = time.time() + max(1, int(timeout_seconds))
    while _pid_alive(pid) and time.time() < deadline:
        time.sleep(USER_CONFIG["poll_seconds"])
    if _pid_alive(pid):
        _terminate_pid(pid)
        force_deadline = time.time() + max(1, int(force_wait_seconds))
        while _pid_alive(pid) and time.time() < force_deadline:
            time.sleep(USER_CONFIG["poll_seconds"])
        if _pid_alive(pid):
            raise UpdateError(f"process {pid} did not stop after forced termination")


def _validated_update_members(archive: zipfile.ZipFile, *, expected_version: str = "") -> list[zipfile.ZipInfo]:
    members = [item for item in archive.infolist() if not item.is_dir()]
    names = [item.filename.replace("\\", "/") for item in members]
    if len(names) != len(set(names)) or set(names) != {"SCRM.exe", "manifest.json"}:
        raise UpdateError("update package must contain only SCRM.exe and manifest.json")
    executable = next(item for item in members if item.filename.replace("\\", "/") == "SCRM.exe")
    if executable.file_size <= 0:
        raise UpdateError("update package contains an empty SCRM.exe")
    try:
        manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("update package manifest is invalid") from exc
    if not isinstance(manifest, dict) or manifest.get("product") != "AI-SCRM":
        raise UpdateError("update package manifest product is invalid")
    if manifest.get("update_scope") != ["SCRM.exe"]:
        raise UpdateError("update package manifest scope is invalid")
    version = str(manifest.get("version") or "").strip()
    if not version or (expected_version and version != expected_version):
        raise UpdateError("update package manifest version is invalid")
    return members


def apply_update(package: Path, target_dir: Path, *, expected_version: str = "") -> Path:
    package = Path(package).resolve()
    target_dir = Path(target_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package) as archive:
        members = _validated_update_members(archive, expected_version=expected_version)
        with tempfile.TemporaryDirectory(prefix="scrm-update-", dir=str(target_dir)) as staging_name:
            staging = Path(staging_name)
            for item in members:
                name = item.filename.replace("\\", "/")
                destination = staging / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, destination.open("wb") as output:
                    output.write(source.read())
            candidate = staging / "SCRM.exe"
            current = target_dir / "SCRM.exe"
            backup = target_dir / "SCRM.exe.previous"
            if current.exists():
                os.replace(current, backup)
            try:
                os.replace(candidate, current)
            except Exception:
                if backup.exists():
                    os.replace(backup, current)
                raise
    return target_dir / "SCRM.exe"


RESTART_ENV_KEYS = {
    "SCRM_BASE_DIR", "SCRM_DB_PATH", "DB_PATH", "SCRM_LISTEN_HOST",
    "SCRM_LISTEN_PORT", "WECOM_API", "CALLBACK_URL", "SCRM_TENANT_ID",
    "SCRM_BINDING_ID", "SCRM_ACCOUNT_ID", "SCRM_CLIENT_ID",
    "SCRM_FEISHU_NAME", "SCRM_FEISHU_OPEN_ID", "SCRM_WELING_USER_ID",
    "SCRM_CLIENT_STATE_FILE", "SCRM_MANAGED_INSTANCE", "SCRM_ENV_FILE",
}


def load_restart_state(path: str, default_cwd: Path) -> dict:
    if not path:
        return {"cwd": str(default_cwd), "env": {}, "health_url": "", "pid_file": ""}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"restart state is invalid: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("env", {}), dict):
        raise UpdateError("restart state is invalid")
    raw_env = value.get("env", {})
    env = {str(key): str(item) for key, item in raw_env.items() if key in RESTART_ENV_KEYS}
    cwd = Path(str(value.get("cwd") or default_cwd)).resolve()
    return {
        "cwd": str(cwd),
        "env": env,
        "health_url": str(value.get("health_url") or ""),
        "pid_file": str(value.get("pid_file") or ""),
    }


def launch(path: Path, cwd: Path, *, extra_env: dict | None = None) -> subprocess.Popen:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    env = os.environ.copy()
    env.update(extra_env or {})
    return subprocess.Popen([str(path)], cwd=str(cwd), creationflags=flags, env=env)


def write_pid_file(path: str, pid: int) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".new")
    temporary.write_text(str(int(pid)), encoding="ascii")
    os.replace(temporary, target)


def wait_for_health(process: subprocess.Popen, url: str, expected_version: str, timeout_seconds: int) -> dict:
    if not url:
        return {}
    deadline = time.time() + max(1, int(timeout_seconds))
    last_error = "health endpoint did not respond"
    while time.time() < deadline:
        if process.poll() is not None:
            raise UpdateError(f"updated SCRM exited with code {process.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                status = json.loads(response.read().decode("utf-8"))
            actual_version = str(status.get("current_version") or "")
            if expected_version and actual_version != expected_version:
                raise UpdateError(
                    f"updated SCRM version mismatch: expected {expected_version}, got {actual_version or 'unknown'}"
                )
            return status
        except UpdateError:
            raise
        except Exception as exc:
            last_error = str(exc)
            time.sleep(0.5)
    raise UpdateError(f"updated SCRM health check timed out: {last_error}")


def rollback_update(target_dir: Path) -> Path:
    current = Path(target_dir) / "SCRM.exe"
    backup = Path(target_dir) / "SCRM.exe.previous"
    if not backup.exists():
        raise UpdateError("updated SCRM failed and no rollback executable is available")
    failed = Path(target_dir) / "SCRM.exe.failed"
    if failed.exists():
        failed.unlink()
    if current.exists():
        os.replace(current, failed)
    os.replace(backup, current)
    return current


def run_update(args) -> int:
    package = Path(args.package)
    restart = load_restart_state(args.restart_state, Path(args.target_dir)) if args.launch else None
    if args.wait_pid:
        stop_pid_for_update(int(args.wait_pid), args.wait_timeout_seconds, args.force_wait_seconds)
    installed = apply_update(package, Path(args.target_dir), expected_version=args.expected_version)
    if args.launch:
        process = launch(Path(args.launch), Path(restart["cwd"]), extra_env=restart["env"])
        write_pid_file(restart["pid_file"], process.pid)
        try:
            wait_for_health(process, restart["health_url"], args.expected_version, args.health_timeout_seconds)
        except Exception:
            if process.poll() is None:
                _terminate_pid(process.pid)
            restored = rollback_update(installed.parent)
            fallback = launch(restored, Path(restart["cwd"]), extra_env=restart["env"])
            write_pid_file(restart["pid_file"], fallback.pid)
            wait_for_health(fallback, restart["health_url"], "", args.health_timeout_seconds)
            raise
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Apply a verified SCRM-only update package")
    parser.add_argument("--package", required=True, help="verified update zip")
    parser.add_argument("--target-dir", default=".")
    parser.add_argument("--wait-pid", type=int, default=0)
    parser.add_argument("--wait-timeout-seconds", type=int, default=USER_CONFIG["wait_timeout_seconds"])
    parser.add_argument("--force-wait-seconds", type=int, default=USER_CONFIG["force_wait_seconds"])
    parser.add_argument("--expected-version", default="")
    parser.add_argument("--launch", default="")
    parser.add_argument("--restart-state", default="")
    parser.add_argument("--health-timeout-seconds", type=int, default=USER_CONFIG["health_timeout_seconds"])
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        run_update(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "target": str(Path(args.target_dir).resolve())}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
