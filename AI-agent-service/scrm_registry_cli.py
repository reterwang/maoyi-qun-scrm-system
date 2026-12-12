#!/usr/bin/env python
"""
SCRM Multi-Tenant Registry CLI

Manages tenants, principals, SCRM instances, Weling instances, and bindings.
"""
import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

from instance_registry import InstanceRegistry, RegistryError, ValidationResult

# ============================================================================
# USER_CONFIG
# ============================================================================
DEFAULT_REGISTRY_PATH = Path.home() / ".scrm" / "registry.db"
DEFAULT_ALLOWED_ROOT = Path.home() / ".scrm" / "instances"
DEFAULT_LISTEN_HOST = "127.0.0.1"


# ============================================================================
# Identity Probe Adapters
# ============================================================================

class NoOpProbe:
    """Development-only probe that always passes identity check."""
    def verify(self, weling: dict, validation_key: str) -> bool:
        return True


class HttpProbe:
    """Production probe that calls scrm-admin validation endpoint."""
    def __init__(self, validation_url: str, timeout: int = 10):
        self.validation_url = validation_url
        self.timeout = timeout

    def verify(self, weling: dict, validation_key: str) -> bool:
        """
        POST {validation_url}/validate-weling
        {
          "weling_id": "...",
          "endpoint": "...",
          "validation_key": "..."
        }
        → {"valid": true/false}
        """
        try:
            import urllib.request
            import urllib.error
            payload = json.dumps({
                "weling_id": weling.get("weling_id"),
                "endpoint": weling["endpoint"],
                "validation_key": validation_key,
            }).encode("utf-8")
            req = urllib.request.Request(
                self.validation_url,
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
                return result.get("valid", False)
        except (urllib.error.URLError, json.JSONDecodeError, KeyError):
            return False


# ============================================================================
# Registry Helper
# ============================================================================

def get_registry(registry_path: Path, allowed_root: Path, probe_mode: str, validation_url: str | None = None) -> InstanceRegistry:
    """Initialize registry with appropriate identity probe."""
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    allowed_root.mkdir(parents=True, exist_ok=True)

    if probe_mode == "noop":
        probe = NoOpProbe()
    elif probe_mode == "http":
        if not validation_url:
            sys.exit("--probe=http requires --validation-url")
        probe = HttpProbe(validation_url)
    else:
        probe = None

    conn = sqlite3.connect(str(registry_path))
    return InstanceRegistry(lambda: conn, allowed_root=allowed_root, identity_probe=probe)


# ============================================================================
# Commands
# ============================================================================

def cmd_init(args):
    """Initialize registry database."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    print(f"Registry initialized: {args.registry}")
    print(f"Allowed root: {args.allowed_root}")


def cmd_tenant_add(args):
    """Register a new tenant."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    try:
        tenant = registry.register_tenant(args.tenant_id, args.display_name)
        print(json.dumps(tenant, indent=2, ensure_ascii=False))
    except RegistryError as e:
        sys.exit(f"Error: {e}")


def cmd_principal_add(args):
    """Register a new principal (operator/admin/user)."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    try:
        principal = registry.register_principal(args.tenant_id, args.role)
        print(json.dumps(principal, indent=2, ensure_ascii=False))
    except RegistryError as e:
        sys.exit(f"Error: {e}")


def cmd_binding_create(args):
    """
    One-shot binding creation: register SCRM instance, register Weling instance,
    validate, and bind them together.
    """
    registry = get_registry(args.registry, args.allowed_root, args.probe, args.validation_url)

    try:
        # 1. Register SCRM instance
        base_dir = args.allowed_root / args.tenant_id / f"scrm-{args.listen_port}"
        db_path = base_dir / "customer_service.db"
        base_dir.mkdir(parents=True, exist_ok=True)

        scrm = registry.register_scrm(
            args.tenant_id,
            base_dir=base_dir,
            db_path=db_path,
            listen_host=args.listen_host,
            listen_port=args.listen_port,
        )
        print(f"✓ SCRM instance registered: {scrm['instance_id']}")

        # 2. Register Weling instance
        weling = registry.register_weling(
            provider_subject=args.weling_subject,
            endpoint=args.weling_endpoint,
            credential_ref=args.weling_credential,
        )
        print(f"✓ Weling instance registered: {weling['weling_id']}")

        # 3. Validate
        validation = registry.validate(
            instance_id=scrm["instance_id"],
            weling_id=weling["weling_id"],
            tenant_id=args.tenant_id,
            validation_key=args.validation_key,
        )
        print(f"✓ Validation: {validation.validation_id}")
        for check, passed in validation.checks.items():
            status = "✓" if passed else "✗"
            print(f"  {status} {check}")

        if not validation.passed:
            sys.exit("Validation failed. Fix the issues above and retry.")

        # 4. Bind
        binding = registry.bind(
            tenant_id=args.tenant_id,
            instance_id=scrm["instance_id"],
            weling_id=weling["weling_id"],
            account_id=args.account_id,
            client_id=args.client_id,
            validation=validation,
            actor_id=args.actor_id,
        )
        print(f"✓ Binding created: {binding['binding_id']}")
        print()
        print("Binding details:")
        print(json.dumps(binding, indent=2, ensure_ascii=False))

    except RegistryError as e:
        sys.exit(f"Error: {e}")


def cmd_binding_list(args):
    """List all bindings."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    conn = registry.connect()
    conn.row_factory = sqlite3.Row
    cursor = conn.execute("""
        SELECT b.binding_id, b.tenant_id, b.state, b.account_id, b.client_id,
               s.listen_host, s.listen_port, s.base_dir,
               w.provider_subject, w.endpoint
        FROM bindings b
        JOIN scrm_instances s ON s.instance_id = b.instance_id
        JOIN weling_instances w ON w.weling_id = b.weling_id
        ORDER BY b.created_at DESC
    """)
    bindings = [dict(row) for row in cursor.fetchall()]

    if args.json:
        print(json.dumps(bindings, indent=2, ensure_ascii=False))
    else:
        if not bindings:
            print("No bindings found.")
            return
        for b in bindings:
            print(f"binding_id: {b['binding_id']}")
            print(f"  tenant: {b['tenant_id']}")
            print(f"  state: {b['state']}")
            print(f"  scrm: {b['listen_host']}:{b['listen_port']} @ {b['base_dir']}")
            print(f"  weling: {b['provider_subject']} → {b['endpoint']}")
            print()


def cmd_binding_inspect(args):
    """Show detailed binding information."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    binding = registry.get_binding(args.binding_id)
    if not binding:
        sys.exit(f"Binding not found: {args.binding_id}")

    scrm = registry.get_scrm(binding["instance_id"])
    weling = registry.get_weling(binding["weling_id"])

    print("Binding:")
    print(json.dumps(binding, indent=2, ensure_ascii=False))
    print("\nSCRM Instance:")
    print(json.dumps(scrm, indent=2, ensure_ascii=False))
    print("\nWeling Instance:")
    print(json.dumps(weling, indent=2, ensure_ascii=False))


def cmd_binding_pause(args):
    """Pause a binding (stops routing tasks)."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    try:
        binding = registry.pause(args.binding_id, args.actor_id)
        print(f"Binding paused: {binding['binding_id']} → {binding['state']}")
    except RegistryError as e:
        sys.exit(f"Error: {e}")


def cmd_binding_resume(args):
    """Resume a paused binding."""
    registry = get_registry(args.registry, args.allowed_root, "none")
    try:
        binding = registry.resume(args.binding_id, args.actor_id)
        print(f"Binding resumed: {binding['binding_id']} → {binding['state']}")
    except RegistryError as e:
        sys.exit(f"Error: {e}")


# ============================================================================
# CLI Entry Point
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description="SCRM Multi-Tenant Registry CLI")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH, help="Registry database path")
    parser.add_argument("--allowed-root", type=Path, default=DEFAULT_ALLOWED_ROOT, help="Allowed root for instances")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    subparsers.add_parser("init", help="Initialize registry database")

    # tenant add
    p = subparsers.add_parser("tenant-add", help="Register a new tenant")
    p.add_argument("tenant_id", help="Unique tenant ID")
    p.add_argument("display_name", help="Human-readable tenant name")

    # principal add
    p = subparsers.add_parser("principal-add", help="Register a new principal")
    p.add_argument("tenant_id", help="Tenant ID")
    p.add_argument("role", choices=["platform_operator", "tenant_admin", "business_user", "support_readonly"])

    # binding create
    p = subparsers.add_parser("binding-create", help="Create a new binding (one-shot: scrm + weling + validate + bind)")
    p.add_argument("--tenant-id", required=True, help="Tenant ID")
    p.add_argument("--listen-host", default=DEFAULT_LISTEN_HOST, help="SCRM listen host")
    p.add_argument("--listen-port", type=int, required=True, help="SCRM listen port")
    p.add_argument("--weling-subject", required=True, help="Weling provider subject (unique ID)")
    p.add_argument("--weling-endpoint", required=True, help="Weling API endpoint")
    p.add_argument("--weling-credential", required=True, help="Weling credential reference")
    p.add_argument("--validation-key", required=True, help="Validation key (must match what SCRM/Weling use)")
    p.add_argument("--account-id", required=True, help="Business account ID")
    p.add_argument("--client-id", required=True, help="Client installation ID")
    p.add_argument("--actor-id", required=True, help="Principal ID performing this action")
    p.add_argument("--probe", choices=["noop", "http"], default="noop", help="Identity probe mode")
    p.add_argument("--validation-url", help="Validation endpoint URL (required for --probe=http)")

    # binding list
    p = subparsers.add_parser("binding-list", help="List all bindings")
    p.add_argument("--json", action="store_true", help="Output as JSON")

    # binding inspect
    p = subparsers.add_parser("binding-inspect", help="Show detailed binding information")
    p.add_argument("binding_id", help="Binding ID")

    # binding pause
    p = subparsers.add_parser("binding-pause", help="Pause a binding")
    p.add_argument("binding_id", help="Binding ID")
    p.add_argument("actor_id", help="Principal ID")

    # binding resume
    p = subparsers.add_parser("binding-resume", help="Resume a binding")
    p.add_argument("binding_id", help="Binding ID")
    p.add_argument("actor_id", help="Principal ID")

    args = parser.parse_args()

    # Dispatch
    command_map = {
        "init": cmd_init,
        "tenant-add": cmd_tenant_add,
        "principal-add": cmd_principal_add,
        "binding-create": cmd_binding_create,
        "binding-list": cmd_binding_list,
        "binding-inspect": cmd_binding_inspect,
        "binding-pause": cmd_binding_pause,
        "binding-resume": cmd_binding_resume,
    }

    command_map[args.command](args)


if __name__ == "__main__":
    main()
