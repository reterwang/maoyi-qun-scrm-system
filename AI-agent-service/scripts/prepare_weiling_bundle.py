"""Stage a clean legacy or local-v3 Weiling runtime without customer state."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path

USER_CONFIG = {
    "source": str(Path(__file__).resolve().parents[1] / "weiling"),
    "http_port": 18160,
    "callback_url": "http://127.0.0.1:18079/wecom",
}


def prepare_bundle(source: Path, target: Path, *, http_port: int = USER_CONFIG["http_port"],
                   callback_url: str = USER_CONFIG["callback_url"]) -> dict:
    """Validate first, then stage into a new directory; never overwrite a runtime."""
    source, target = source.resolve(), target.resolve()
    if target.exists():
        raise FileExistsError(f"Target must be a new directory: {target}")
    if not 1 <= http_port <= 65535 or any(c in callback_url for c in "\r\n"):
        raise ValueError("Invalid HTTP port or callback URL")
    executable = source / "Weiling.exe"
    if not executable.is_file():
        candidates = list(source.glob("*.exe"))
        if len(candidates) != 1:
            raise FileNotFoundError("Expected Weiling.exe or exactly one legacy executable")
        executable = candidates[0]
    content = executable.read_bytes()
    config = source / "config.ini"
    text = config.read_text(encoding="utf-8-sig") if config.exists() else ""
    version_match = re.search(r"(?im)^WeComVersion\s*=\s*([\d.]+)\s*$", text)
    version = version_match.group(1) if version_match else ""
    local_v3 = (source / "dll").is_dir() and bool(version)
    files = [executable, *source.glob("*.dll")]
    if local_v3:
        bridge = source / "dll" / "951a724492438030be27ba5f6461b352"
        modern_bridge = version == "5.0.13.6005"
        required = ("libGLESv1.dll", "x64 inject.exe")
        if modern_bridge:
            required += tuple("951a724492438030be27ba5f6461b352/" + name for name in
                              ("build-info.json", "msimg32.dll", "wecom_inject.exe", "WeComBridge.dll"))
            if not (source / "PersonalTcpBridge.exe").is_file():
                raise FileNotFoundError("Missing local dependency: PersonalTcpBridge.exe")
        else:
            required += (f"WxWorkHelper_{version}.dll", f"WxWorkLoader_{version}.dll")
        for name in required:
            if not (source / "dll" / name).is_file():
                raise FileNotFoundError(f"Missing local-v3 dependency: dll/{name}")
        if modern_bridge:
            metadata = json.loads((bridge / "build-info.json").read_text(encoding="utf-8-sig"))
            if metadata.get("client_version") != version:
                raise ValueError("WeCom bridge client version mismatch")
            for name, key in (("WeComBridge.dll", "dll_sha256"), ("msimg32.dll", "proxy_sha256")):
                if hashlib.sha256((bridge / name).read_bytes()).hexdigest() != metadata.get(key):
                    raise ValueError(f"WeCom bridge hash mismatch: {name}")
            files.append(bridge / "build-info.json")
        if (source / "PersonalTcpBridge.exe").is_file():
            files.append(source / "PersonalTcpBridge.exe")
        files.extend(p for p in (source / "dll").rglob("*")
                     if p.is_file() and p.suffix.lower() in {".exe", ".dll"})
    else:
        old = "http://*:8061/message/".encode("utf-16-le")
        new = "http://*:9067/message/".encode("utf-16-le")
        if content.count(old) == 1 and content.count(new) == 0:
            content = content.replace(old, new, 1)
        elif not (content.count(old) == 0 and content.count(new) == 1):
            raise ValueError("Unknown legacy WebSocket layout; refusing binary patch")
    for item in files:
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"Runtime dependency must not be a link: {item.name}")
    target.mkdir(parents=True)
    for item in files:
        destination = target / ("Weiling.exe" if item == executable else item.relative_to(source))
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, destination)
    (target / "Weiling.exe").write_bytes(content)
    settings = [f"Port={http_port}", f"CallbackUrl={callback_url}"]
    if local_v3:
        settings += [f"WeComVersion={version}", "WeComUseWebSocket=false",
                     "PersonalUseWebSocket=false", "PersonalWeChatTcpPort=18065", "License="]
    else:
        settings += ["TcpPort=9090"]
    (target / "config.ini").write_text("\n".join(settings) + "\n", encoding="utf-8")
    manifest = {
        "profile": "local-v3" if local_v3 else "legacy",
        "wecom_version": version,
        "source_executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        "files": {str(p.relative_to(target)).replace("\\", "/"):
                  hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in sorted(target.rglob("*")) if p.is_file()},
    }
    (target / "bundle-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(USER_CONFIG["source"]))
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--http-port", type=int, default=USER_CONFIG["http_port"])
    parser.add_argument("--callback-url", default=USER_CONFIG["callback_url"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        print(f"Stage {args.source} -> {args.target} (no changes)")
        return
    manifest = prepare_bundle(args.source, args.target, http_port=args.http_port,
                              callback_url=args.callback_url)
    print(json.dumps({"profile": manifest["profile"], "files": len(manifest["files"])}))


if __name__ == "__main__":
    main()
