"""Composition root for a binding-scoped local SCRM runtime.

The caller supplies a registry-backed binding and an explicit process command.
No production process discovery or external write is performed here; every
operation is checked through the binding router first.
"""
from __future__ import annotations

from pathlib import Path
from typing import Sequence

from instance_registry import ErrorCode, InstanceRegistry, RegistryError
from scrm_binding_router import BindingContext, BindingRouter
from scrm_instance_runtime import InstanceRuntime
from scrm_legacy_migration import LegacyMigrationService


class MultiTenantRuntime:
    def __init__(self, registry: InstanceRegistry, transport, secret_resolver):
        self.registry = registry
        self.router = BindingRouter(registry, transport, secret_resolver)
        self.processes = InstanceRuntime(registry)

    def _binding_for_principal(self, principal_id: str, binding_id: str) -> dict:
        # login_context performs the tenant/role/state check and prevents a
        # stale or cross-tenant context from reaching the process layer.
        self.router.login_context(principal_id, binding_id)
        binding = self.registry.get_binding(binding_id)
        if not binding:
            raise RegistryError(ErrorCode.NOT_FOUND, "binding not found")
        return binding

    def context(self, principal_id: str, binding_id: str) -> BindingContext:
        return self.router.login_context(principal_id, binding_id)

    def start(self, principal_id: str, binding_id: str, command: Sequence[str], *, callback_url: str = "") -> dict:
        context = self.context(principal_id, binding_id)
        binding = self.registry.get_binding(context.binding_id)
        instance = self.registry.get_scrm(binding["instance_id"])
        weling = self.registry.get_weling(binding["weling_id"])
        if not instance or not weling:
            raise RegistryError(ErrorCode.NOT_FOUND, "bound SCRM or Weling instance not found")
        return self.processes.start(
            instance["instance_id"],
            command,
            wecom_api=weling["endpoint"],
            callback_url=callback_url,
            tenant_id=context.tenant_id,
            binding_id=context.binding_id,
            account_id=context.account_id,
            client_id=context.client_id,
            feishu_name=str(binding.get("feishu_name") or ""),
            feishu_open_id=str(binding.get("feishu_open_id") or ""),
            weling_user_id=str(binding.get("weling_user_id") or ""),
        )

    def stop(self, principal_id: str, binding_id: str, *, expected_executable: str = "") -> dict:
        context = self.context(principal_id, binding_id)
        binding = self.registry.get_binding(context.binding_id)
        return self.processes.stop(binding["instance_id"], expected_executable=expected_executable)

    def queue_send(self, principal_id: str, binding_id: str, kind: str, payload: dict, dedupe_key: str) -> dict:
        context = self.context(principal_id, binding_id)
        return self.router.queue_send(context, kind, payload, dedupe_key)

    def dispatch(self, principal_id: str, binding_id: str, task_id: str):
        context = self.context(principal_id, binding_id)
        return self.router.dispatch(task_id, expected_binding_id=context.binding_id)

    def migrate_legacy(self, database_path: Path, config: dict, *, dry_run: bool = True) -> dict:
        # Migration remains explicitly dry-run by default and uses no external
        # transport.  Production migration requires a separate authorization.
        return LegacyMigrationService(database_path, transport=None).apply(config, dry_run=dry_run)
