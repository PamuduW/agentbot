from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .atomic_io import retry_if_changed
from .host import on_mac
from .mcp_catalog import load_mcp_catalog
from .mcp_models import (
    McpCatalog,
    McpInstallOutcome,
    McpPlan,
    McpStatusItem,
    McpStatusReport,
)
from .mcp_state import McpStateStore
from .paths import AgentbotPaths

if TYPE_CHECKING:
    from .mcp_reconcile import McpReconcileContext

_ERROR_STATES = frozenset(
    {
        "unmanaged-conflict",
        "managed-drift",
        "config-invalid",
        "auth-rejected",
        "tool-missing",
        "unexpected-tool",
        "descriptor-drift",
        "wrong-readonly-mode",
        "prohibited-tool-present",
        "response-too-large",
        "timeout",
        "client-launch-failed",
    }
)
_WARNING_STATES = frozenset(
    {"shadowed", "upstream-unreachable", "rate-limited", "auth-reference-missing"}
)


class McpService:
    def __init__(
        self,
        paths: AgentbotPaths,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.paths = paths
        self.environ = os.environ if environ is None else environ
        self.state_store = McpStateStore(paths.mcp_state_file)

    def catalog(self) -> McpCatalog:
        catalog = load_mcp_catalog(self.paths.mcp_catalog_file)
        return self._with_launcher_path(catalog) if on_mac() else catalog

    def _with_launcher_path(self, catalog: McpCatalog) -> McpCatalog:
        """Name Agentbot's launcher in full: a Mac app does not have it on PATH."""
        launcher = str(self.paths.agents_home.parent / "bin" / "agentbot")
        entries = []
        for entry in catalog.entries:
            entrypoint = entry.entrypoint
            if entrypoint and entrypoint[0] == "agentbot":
                entrypoint = (launcher, *entrypoint[1:])
            clients = tuple(
                replace(contract, command=launcher) if contract.command == "agentbot" else contract
                for contract in entry.clients
            )
            entries.append(replace(entry, entrypoint=entrypoint, clients=clients))
        return replace(catalog, entries=tuple(entries))

    def status(self, *, live: bool = False, config_only: bool = False) -> McpStatusReport:
        if live:
            raise ValueError("live MCP status checks are unavailable; omit --live for static status")
        return self._static_status(config_only=config_only)

    def _static_status(self, *, config_only: bool = False) -> McpStatusReport:
        live = False
        catalog = self.catalog()
        state = self.state_store.load()
        records = {record.key: record for record in state.managed}
        entries = {entry.id: entry for entry in catalog.entries}
        items: list[McpStatusItem] = []
        if not catalog.entries and not state.managed:
            return McpStatusReport(catalog_version=catalog.version, live=live, items=())

        for entry in catalog.entries:
            for contract in entry.clients:
                if not contract.enabled:
                    continue
                client = contract.client
                record = records.get((entry.id, client, entry.name))
                if not entry.eligible:
                    if record is not None:
                        items.append(
                            self._item(
                                entry.id,
                                client,
                                entry.name,
                                "config-invalid",
                                "owned entry remains after its catalog admission was withdrawn",
                            )
                        )
                    continue
                excluded = (entry.id, client) in state.excluded
                destination = self._client_destination(client)
                if (
                    not excluded and record is None
                    and not destination.exists() and not destination.is_symlink()
                ):
                    items.append(
                        self._item(entry.id, client, entry.name, "not-selected", "not selected")
                    )
                    continue
                from .mcp_reconcile import from_another_home
                from .mcp_render import entry_fingerprint

                try:
                    destination, native = self._native_entry(client, entry.name)
                except ValueError as error:
                    items.append(
                        self._item(entry.id, client, entry.name, "config-invalid", str(error))
                    )
                    continue
                if excluded and native is None:
                    status = "excluded"
                    detail = "automatic registration disabled"
                elif record is None:
                    status = "unmanaged-conflict" if native is not None else "not-selected"
                    detail = (
                        "matching name exists without Agentbot ownership"
                        if native is not None
                        else "not selected"
                    )
                elif from_another_home(record, destination):
                    status = "managed-drift"
                    detail = "registered in another home folder; run 'agentbot install'"
                elif record.destination != str(destination) or native is None:
                    status = "managed-drift"
                    detail = "owned entry is missing or its destination changed"
                elif entry_fingerprint(native) != record.rendered_fingerprint:
                    status = "managed-drift"
                    detail = "owned entry differs from the last Agentbot render"
                elif config_only:
                    status = "configured"
                    detail = "owned configuration matches, credentials unchecked"
                else:
                    missing = tuple(
                        name for name in entry.credential.environment if name not in self.environ
                    )
                    if missing:
                        status = "auth-reference-missing"
                        detail = "missing environment reference: " + ", ".join(missing)
                    else:
                        status = "ok"
                        detail = "owned configuration matches"
                    local = self._local_credential(entry.id)
                    if local is not None:
                        status, detail = local
                items.append(self._item(entry.id, client, entry.name, status, detail))

        for record in state.managed:
            if record.catalog_id in entries:
                continue
            items.append(
                self._item(
                    record.catalog_id,
                    record.client,
                    record.name,
                    "config-invalid",
                    "ownership state references a catalog entry that no longer exists",
                )
            )
        return McpStatusReport(
            catalog_version=catalog.version,
            live=live,
            items=tuple(sorted(items, key=lambda item: (item.client, item.catalog_id, item.name))),
        )

    def eligible_groups(self) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
        """Eligible entries grouped by the clients each one enables.

        An opt-in entry is left out: only an explicit `mcp setup --select`
        registers it. Every eligible entry enables Claude, Codex and Cursor; Antigravity is
        enabled per entry, and only counts once it is installed, so a machine
        without it never gains a ~/.gemini folder from this.
        """
        from .antigravity import antigravity_present
        from .mcp_filter import resolve_executable

        excluded = self.state_store.load().excluded
        include_antigravity = antigravity_present(self.paths)
        groups: dict[tuple[str, ...], list[str]] = {}
        for entry in self.catalog().entries:
            if not entry.eligible or entry.opt_in:
                continue
            if entry.requires_executable and resolve_executable(
                entry.requires_executable, self.environ, home=self.paths.codex_home.parent
            ) is None:
                continue
            clients = tuple(
                sorted(
                    contract.client
                    for contract in entry.clients
                    if contract.enabled
                    and (entry.id, contract.client) not in excluded
                    and (include_antigravity or contract.client != "antigravity")
                )
            )
            if clients:
                groups.setdefault(clients, []).append(entry.id)
        return tuple((tuple(ids), clients) for clients, ids in sorted(groups.items()))

    def eligible_pair_count(self) -> int:
        return sum(len(ids) * len(clients) for ids, clients in self.eligible_groups())

    def install_eligible(self, *, apply: bool = True) -> McpInstallOutcome:
        """Admit every vetted catalog entry that is not registered yet.

        It adds absent entries, including missing owned entries at their recorded
        destination. It leaves unchanged owned entries alone and refuses to
        overwrite entries another tool wrote or manually changed.

        `apply=False` is the deselected case: the same reading, no writes.
        """
        retired = self._retire_ineligible(apply=apply)
        groups = self.eligible_groups()
        if not groups:
            return McpInstallOutcome(retired=retired)

        # One plan per group of entries sharing a client set: Antigravity is
        # enabled per entry, so not every entry reaches every client.
        plans = tuple(self.plan(ids, clients) for ids, clients in groups)
        items = tuple(item for plan in plans for item in plan.items)
        admitted = tuple((item.catalog_id, item.client) for item in items if item.state == "absent")
        current = tuple((item.catalog_id, item.client) for item in items if item.state == "owned")
        blocked = tuple(
            (item.catalog_id, item.client, item.state)
            for item in items
            if item.state not in {"absent", "owned"}
        )
        # `admitted` is what the plan says is absent, reported whether or not
        # this call writes it -- `applied` is what says which happened. They
        # were conflated once, with apply=False blanking admitted, and that
        # erased the one number a preview exists to show: how many servers
        # approving the run would register.
        #
        # Nothing to add, or something in the way, is a reading either way.
        # apply_mcp_plan rejects a plan it cannot apply, and a run that rewrote
        # three configs to change nothing would churn a backup every install.
        if not apply or not admitted or blocked:
            return McpInstallOutcome(
                admitted=admitted, current=current, blocked=blocked, retired=retired
            )

        operation_id = None
        for plan in plans:
            if any(item.state == "absent" for item in plan.items):
                operation_id = self._apply("setup", plan.selection, plan.targets)
        return McpInstallOutcome(
            admitted=admitted,
            current=current,
            blocked=(),
            operation_id=operation_id,
            applied=True,
            retired=retired,
        )

    def _retire_ineligible(self, *, apply: bool) -> tuple[tuple[str, str], ...]:
        """Remove Agentbot's own registrations of entries no longer eligible.

        An ineligible entry cannot be set up, so an owned registration of one
        is always a retired server (BoostGraph, rejected 2026-10-08). Only
        pairs in an owned, unchanged state are removed; anything else is left
        for `mcp status` to report.
        """
        entries = {entry.id: entry for entry in self.catalog().entries}
        pairs = sorted(
            {
                (record.catalog_id, record.client)
                for record in self.state_store.load().managed
                if record.catalog_id in entries and not entries[record.catalog_id].eligible
            }
        )
        if not pairs:
            return ()
        selection = sorted({catalog_id for catalog_id, _ in pairs})
        targets = sorted({client for _, client in pairs})
        removable = tuple(
            (item.catalog_id, item.client)
            for item in self.plan_off(selection, targets).items
            if item.state == "owned" and (item.catalog_id, item.client) in pairs
        )
        if apply and removable:
            self.off(selection, targets, confirmed=True)
        return removable

    def plan(self, selection: Sequence[str], targets: Sequence[str]) -> McpPlan:
        from .mcp_reconcile import plan_mcp

        return plan_mcp(self._context(), selection, targets)

    def plan_off(self, selection: Sequence[str], targets: Sequence[str]) -> McpPlan:
        from .mcp_reconcile import plan_mcp_off

        return plan_mcp_off(self._context(), selection, targets)

    def setup(
        self,
        selection: Sequence[str],
        targets: Sequence[str],
        *,
        confirmed: bool,
    ) -> str:
        if not selection:
            raise ValueError("select at least one MCP server")
        self._require_confirmation(confirmed)
        return self._apply("setup", selection, targets)

    def off(
        self,
        selection: Sequence[str],
        targets: Sequence[str],
        *,
        confirmed: bool,
    ) -> str:
        if not selection:
            raise ValueError("select at least one MCP server")
        self._require_confirmation(confirmed)
        return self._apply("off", selection, targets)

    @retry_if_changed
    def _apply(
        self, action: Literal["setup", "off"], selection: Sequence[str], targets: Sequence[str]
    ) -> str:
        from .mcp_reconcile import apply_mcp_plan

        plan = self.plan if action == "setup" else self.plan_off
        return apply_mcp_plan(self._context(), plan(selection, targets))

    def restore(self, operation_id: str, *, confirmed: bool) -> None:
        self._require_confirmation(confirmed)
        from .mcp_reconcile import restore_mcp_operation

        restore_mcp_operation(self._context(), operation_id)

    def doctor_issues(self) -> tuple[tuple[str, str, str], ...]:
        issues = []
        for item in self.status().items:
            if item.severity not in {"warning", "error"}:
                continue
            issues.append((item.severity, f"mcp:{item.client}:{item.catalog_id}", item.detail))
        return tuple(issues)

    def _context(self) -> McpReconcileContext:
        from .mcp_reconcile import McpReconcileContext

        return McpReconcileContext(
            paths=self.paths,
            catalog=self.catalog(),
            state_store=self.state_store,
        )

    def _native_entry(self, client: str, name: str) -> tuple[Path, object | None]:
        from .mcp_render import parse_mcp_config

        destination = self._client_destination(client)
        if destination.is_symlink():
            raise ValueError(f"MCP configuration must not be a symlink: {destination}")
        if destination.exists() and not destination.is_file():
            raise ValueError(f"MCP configuration is not a regular file: {destination}")
        try:
            text = destination.read_text(encoding="utf-8") if destination.exists() else ""
        except (OSError, UnicodeError) as error:
            raise ValueError(f"cannot read MCP configuration: {destination}: {error}") from error
        document = parse_mcp_config(client, text)
        servers = document.get("mcp_servers" if client == "codex" else "mcpServers")
        return destination, None if servers is None else servers.get(name)

    def _client_destination(self, client: str) -> Path:
        if client == "claude":
            return self.paths.claude_home.parent / ".claude.json"
        if client == "codex":
            return self.paths.codex_home / "config.toml"
        if client == "cursor":
            return self.paths.cursor_home / "mcp.json"
        if client == "antigravity":
            return self.paths.antigravity_config / "mcp_config.json"
        raise ValueError(f"unsupported MCP client: {client}")

    @staticmethod
    def _require_confirmation(confirmed: bool) -> None:
        if not confirmed:
            raise ValueError("MCP mutation requires explicit confirmation with --yes")

    def _local_credential(self, catalog_id: str) -> tuple[str, str] | None:
        """Status for servers whose credential Agentbot holds, or None to keep the default."""
        if catalog_id == "gitlab_read":
            from . import gitlab_token

            try:
                gitlab_token.resolve(self.paths.config_home, self.environ)
            except gitlab_token.MissingConfigurationError as error:
                return "auth-reference-missing", str(error)
            except gitlab_token.TokenError as error:
                return "config-invalid", str(error)
            return "ok", "owned configuration matches; GitLab credential available"
        if catalog_id == "atlassian_read":
            from .atlassian_token import MissingConfigurationError, TokenError, resolve

            try:
                resolve(self.paths.config_home, self.environ)
            except MissingConfigurationError as error:
                return "auth-reference-missing", str(error)
            except TokenError as error:
                return "config-invalid", str(error)
            return None
        if catalog_id in {"azure_read", "azure_aks_read", "azure_devops_read"}:
            from . import azure_broker

            summary = azure_broker.status()
            service = {"azure_read": "arm", "azure_aks_read": "aks", "azure_devops_read": "devops"}[catalog_id]
            if summary is None:
                return (
                    "auth-reference-missing",
                    "Azure is locked; run `agentbot azure unlock` in your own terminal",
                )
            if service not in summary.get("services", ["arm"]):
                from .azure_read_ops import SERVICE_LABELS

                return (
                    "auth-reference-missing",
                    f"Azure is unlocked without the {SERVICE_LABELS[service]} token; unlock again with it",
                )
            return "ok", "owned configuration matches; Azure is unlocked"
        return None

    @staticmethod
    def _item(catalog_id: str, client: str, name: str, status: str, detail: str) -> McpStatusItem:
        if catalog_id in {"gitlab_read", "atlassian_read", "azure_read", "azure_aks_read", "azure_devops_read"} and status == "auth-reference-missing":
            return McpStatusItem(catalog_id, client, name, status, detail, "info")
        severity: Literal["ok", "info", "warning", "error"] = (
            "error"
            if status in _ERROR_STATES
            else "warning"
            if status in _WARNING_STATES
            else "ok"
            if status == "ok"
            else "info"
        )
        return McpStatusItem(catalog_id, client, name, status, detail, severity)
