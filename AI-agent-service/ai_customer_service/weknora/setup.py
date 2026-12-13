"""Create isolated local secrets and start only the dedicated WeKnora stack."""

# USER_CONFIG: command-line options override these local-only defaults.
USER_CONFIG = {
    "project_name": "scrm-weknora-local",
    "model": "bge-m3",
    "api_url": "http://127.0.0.1:18110",
    "ui_url": "http://127.0.0.1:18111",
    "ollama_url": "http://127.0.0.1:18112",
    "command_timeout": 1800,
}

import argparse
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import sys
import urllib.error
import urllib.request


BASE_DIR = Path(__file__).resolve().parent


def initialize(directory: Path) -> bool:
    """Create fresh generated secrets exclusively, never replacing existing keys."""
    path = directory / ".env"
    if path.exists():
        return False
    values = {
        "DB_PASSWORD": secrets.token_hex(24),
        "REDIS_PASSWORD": secrets.token_hex(24),
        "SYSTEM_AES_KEY": secrets.token_hex(16),
        "SYSTEM_SIGNING_KEY": secrets.token_hex(32),
        "JWT_SECRET": secrets.token_hex(32),
    }
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        output.write("# Local generated secrets. Preserve these keys with database backups.\n")
        output.writelines(f"{key}={value}\n" for key, value in values.items())
    return True


def run_compose(arguments: list[str], *, project: str, timeout: int = USER_CONFIG["command_timeout"],
                registration_disabled: bool = True, runner=subprocess.run) -> None:
    """Run an argument array without a shell or printing environment/secret values."""
    command = ["docker", "compose", "--project-name", project, "--project-directory", str(BASE_DIR),
               "--env-file", str(BASE_DIR / ".env"), "-f", str(BASE_DIR / "compose.yaml"), *arguments]
    environment = dict(os.environ, DISABLE_REGISTRATION="true" if registration_disabled else "false")
    try:
        result = runner(command, cwd=BASE_DIR, check=False, timeout=timeout, env=environment)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Local Docker command could not finish; retry after checking Docker availability") from None
    if result.returncode:
        raise RuntimeError(f"Local Docker command failed (exit {result.returncode})")


def local_request(url: str, body=None, *, timeout: int = 60):
    """Call fixed local smoke endpoints without inheriting external HTTP proxies."""
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout) as response:
            raw = response.read()
            if "application/json" in response.headers.get("Content-Type", ""):
                return json.loads(raw)
            return raw
    except (OSError, ValueError, urllib.error.URLError):
        raise RuntimeError("Local smoke endpoint failed; no credentials or response bodies were logged") from None


def smoke(api_url: str, ui_url: str, ollama_url: str, model: str) -> dict:
    """Verify health, UI and actual CPU embedding using synthetic text only."""
    local_request(api_url + "/health", timeout=10)
    page = local_request(ui_url, timeout=10)
    if not isinstance(page, bytes) or b"<html" not in page.lower():
        raise RuntimeError("WeKnora UI did not return HTML")
    result = local_request(ollama_url + "/api/embed", {
        "model": model, "input": "Synthetic local acceptance: new merchants may withdraw after seven days.",
    }, timeout=180)
    vectors = result.get("embeddings", []) if isinstance(result, dict) else []
    if len(vectors) != 1 or len(vectors[0]) != 1024 or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in vectors[0]):
        raise RuntimeError("bge-m3 embedding smoke did not return one 1024-dimensional vector")
    return {"health": "passed", "ui": "passed", "embedding_dimension": 1024, "synthetic_data_only": True}


def main(argv=None) -> int:
    """Default to dry run; --apply authorizes this directory's local stack only."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Generate ignored secrets and execute selected local steps")
    parser.add_argument("--start", action="store_true", help="Pull pinned images and start the isolated stack")
    parser.add_argument("--pull-model", action="store_true", help="Download bge-m3 into the isolated Ollama volume")
    parser.add_argument("--smoke", action="store_true", help="Run synthetic health/UI/embedding checks")
    parser.add_argument("--project-name", default=USER_CONFIG["project_name"])
    parser.add_argument("--command-timeout", type=int, default=USER_CONFIG["command_timeout"])
    parser.add_argument("--model", default=USER_CONFIG["model"], choices=["bge-m3"])
    parser.add_argument("--api-url", default=USER_CONFIG["api_url"], choices=[USER_CONFIG["api_url"]])
    parser.add_argument("--ui-url", default=USER_CONFIG["ui_url"], choices=[USER_CONFIG["ui_url"]])
    parser.add_argument("--ollama-url", default=USER_CONFIG["ollama_url"], choices=[USER_CONFIG["ollama_url"]])
    args = parser.parse_args(argv)
    if args.project_name != USER_CONFIG["project_name"]:
        parser.error("This deployment is restricted to the dedicated scrm-weknora-local project")
    if not 1 <= args.command_timeout <= 7200:
        parser.error("Command timeout must be between 1 and 7200 seconds")
    if not args.apply:
        print("Dry run: generate local ignored secrets; selected start/model/smoke actions require --apply.")
        return 0
    try:
        created = initialize(BASE_DIR)
        print("Generated local secrets in ignored .env." if created else "Preserved existing local secrets.")
        compose_options = {"project": args.project_name, "timeout": args.command_timeout}
        run_compose(["config", "--quiet"], **compose_options)
        if args.start:
            run_compose(["pull"], **compose_options)
            run_compose(["up", "--detach", "--wait", "--wait-timeout", "300"], **compose_options)
        if args.pull_model:
            run_compose(["exec", "-T", "ollama", "ollama", "pull", args.model], **compose_options)
        if args.smoke:
            print(json.dumps(smoke(args.api_url, args.ui_url, args.ollama_url, args.model)))
        return 0
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
