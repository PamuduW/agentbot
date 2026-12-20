from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, cast

from .boost import BoostIntegration, BoostStatus
from .claude_bridge import BridgeResult, bridge_claude_skills
from .command_runner import CommandRunner
from .diagnostics import Diagnostics
from .graphify import GraphifyIntegration, GraphifyStatus
from .mcp_models import McpInstallOutcome
from .models import (
    DiagnosticsSnapshot,
    InstallOutcome,
    OutputRefreshOutcome,
    PlatformOutcome,
    UpdateOutcome,
    UpdatePlan,
    UpdateSnapshot,
)
from .paths import AgentbotPaths
from .render import render_global_outputs, resync_global_outputs
from .skill_catalog import (
    SourceCatalog,
    StaleSourceCatalogError,
    discover_remote_catalogs,
    verified_source_checkouts,
)
from .skill_reconcile import apply_reconcile_plan, build_reconcile_plan
from .skills_installer import InstallResult, list_installed_skills
from .skills_installer import install_skills as install_skills_default
from .skills_installer import update_skills as update_skills_default
from .skills_sources import SkillsSourcesConfig, load_skills_sources
from .workspace_service import WorkspaceReport, WorkspaceService
from .workspace_state import WorkspaceRecord

if TYPE_CHECKING:
    from .cli_config import CliConfigReport


class Lifecycle:
    def __init__(
        self,
        paths: AgentbotPaths,
        *,
        diagnostics: Diagnostics | None = None,
        graphify: GraphifyIntegration | None = None,
        boost: BoostIntegration | None = None,
        workspace_service: WorkspaceService | None = None,
        # Called two ways: with just paths for a plain install, and with a
        # `checkouts` mapping on the planned-update path (see
        # _planned_installer below), so the signature stays open.
        install_skills: Callable[..., list[InstallResult]] | None = None,
        update_skills: Callable[[AgentbotPaths], InstallResult] | None = None,
        refresh_outputs: Callable[[], OutputRefreshOutcome] | None = None,
        bridge_skills: Callable[..., BridgeResult] = bridge_claude_skills,
        render_global: Callable[[AgentbotPaths], None] = render_global_outputs,
        catalog_discoverer: Callable[[SkillsSourcesConfig], tuple[SourceCatalog, ...]]
        | None = None,
        repository_head: Callable[[Path], str] | None = None,
        workspace_preview: Callable[[], WorkspaceReport] | None = None,
        update_applier: Callable[[UpdatePlan], UpdateOutcome] | None = None,
        checkout_provider: Callable | None = None,
        reconcile_applier: Callable | None = None,
        planned_installer: Callable | None = None,
        integration_refresher: Callable[..., tuple[PlatformOutcome, ...]] | None = None,
        command_runner: CommandRunner | None = None,
    ) -> None:
        self.paths = paths
        self._command_runner = command_runner or CommandRunner()
        self._integration_refresher = integration_refresher
        self.diagnostics = diagnostics or Diagnostics(paths)
        self.graphify = graphify or GraphifyIntegration(paths, runner=self._command_runner)
        self.boost = boost or BoostIntegration(paths, runner=self._command_runner)
        self.workspace_service = workspace_service or WorkspaceService(
            paths,
            command_runner=self._command_runner,
        )
        self._install_skills = install_skills or (
            lambda paths, **kwargs: install_skills_default(
                paths,
                runner=self._command_runner,
                **kwargs,
            )
        )
        self._update_skills = update_skills or (
            lambda paths: update_skills_default(paths, runner=self._command_runner)
        )
        self._refresh_outputs = refresh_outputs
        self._bridge_skills = bridge_skills
        self._render_global = render_global
        self._catalog_discoverer = catalog_discoverer or (
            lambda config: discover_remote_catalogs(config, runner=self._command_runner)
        )
        self._repository_head = repository_head or self._read_repository_head
        self._workspace_preview = workspace_preview
        self._update_applier = update_applier
        self._checkout_provider = checkout_provider or (
            lambda config, expected: verified_source_checkouts(
                config,
                expected,
                runner=self._command_runner,
            )
        )
        self._reconcile_applier = reconcile_applier or (
            lambda *args, **kwargs: apply_reconcile_plan(
                *args,
                runner=self._command_runner,
                **kwargs,
            )
        )
        self._planned_installer = planned_installer or (
            lambda paths, checkouts: install_skills_default(
                paths,
                checkouts=checkouts,
                runner=self._command_runner,
            )
        )

    #: What an install may be narrowed to. Managed outputs and diagnostics are
    #: not here on purpose: they are the baseline every install leaves behind,
    #: and an install that skipped them would report on a state it had not
    #: established.
    SELECTABLE_COMPONENTS = (
        "skills",
        "graphify",
        "boost",
        "mcp",
        "vscode",
        "cursor",
        "cli-config",
    )

    #: The editor and CLI surfaces, each with the phase name the run reports and
    #: the label its rows carry. They had a Platform submenu of their own, which
    #: meant an install could leave the machine's editor configuration untouched
    #: and say nothing about it.
    PLATFORM_COMPONENTS = (
        ("vscode", "VS Code", "Refreshing VS Code"),
        ("cursor", "Cursor statusline", "Refreshing the Cursor statusline"),
        ("cli-config", "CLI config", "Refreshing CLI configuration"),
    )

    def install(
        self,
        *,
        progress: Callable[[str, float], None] | None = None,
        components: tuple[str, ...] | None = None,
    ) -> InstallOutcome:
        # Every stage reports only after all of them finish, so without this an
        # install is minutes of silence with no way to tell work from a hang.
        # Each stage also reports how long the previous one took, because
        # "which stage is slow" is the question a long install actually raises.
        started = time.monotonic()

        def stage(message: str) -> None:
            nonlocal started
            if progress is None:
                return
            elapsed = time.monotonic() - started
            started = time.monotonic()
            progress(message, elapsed)

        stage_start = time.monotonic()

        started = stage_start

        # None means every component, so an install that was never narrowed
        # behaves exactly as it did before selection existed.
        selected = set(components if components is not None else self.SELECTABLE_COMPONENTS)

        if "skills" in selected:
            stage("Installing skill sources")
            skills = tuple(self._install_skills(self.paths))
        else:
            stage("Skipping skill sources")
            skills = ()

        # A deselected integration is still *inspected*, never configured: the
        # operator declining to set Boost up is not a reason to stop reporting
        # what Boost is currently doing.
        if "graphify" in selected:
            stage("Refreshing Graphify integration")
            graphify = self.graphify.refresh_if_enabled()
        else:
            stage("Skipping Graphify integration")
            graphify = self.graphify.status()

        if "boost" in selected:
            stage("Configuring Boost integration")
            boost = self.boost.setup_if_cli_available()
        else:
            stage("Skipping Boost integration")
            boost = self.boost.status()

        # The catalog is this component's manifest, exactly as
        # skills.sources.yaml is for skills: every entry marked eligible has
        # already been reviewed, so a selected run admits all of them rather
        # than asking which. Deselected reads without writing, the rule
        # Graphify and Boost follow.
        if "mcp" in selected:
            stage("Registering MCP servers")
            mcp = self._mcp_install(apply=True)
        else:
            stage("Skipping MCP servers")
            mcp = self._mcp_install(apply=False)

        stage("Refreshing managed outputs")
        outputs = self.refresh_outputs()

        platform: list[PlatformOutcome] = []
        for key, label, phase in self.PLATFORM_COMPONENTS:
            if key in selected:
                stage(phase)
                platform.append(self._apply_platform(key, label))
            else:
                # Inspected, never configured -- the same rule Graphify and
                # Boost follow. Declining to set a surface up is not a reason
                # to stop reporting what it is currently doing.
                stage(f"Skipping {label}")
                platform.append(self._read_platform(key, label))

        stage("Running diagnostics")
        diagnostics = self.diagnostics.collect()
        stage("Install complete")
        return InstallOutcome(skills, graphify, boost, outputs, diagnostics, tuple(platform), mcp)

    def _refresh_integrations(
        self, selected: frozenset[str] | None = None, *,
        stage: Callable[[str], None] | None = None,
    ) -> tuple[PlatformOutcome, ...]:
        """What install sets up beyond skills, refreshed by every update.

        `selected` narrows it the way install is narrowed: a deselected surface
        is read and reported, never configured. None means all of them.
        """
        from . import codex_remote_control, memory_backup, memory_hook, skill_adaptations
        from .ui.reports import integration_result

        def chosen(key: str) -> bool:
            return selected is None or key in selected

        boost = self.boost.setup_if_cli_available() if chosen("boost") else self.boost.status()
        outcomes = [PlatformOutcome("boost", "Boost", boost.state, integration_result(boost.state))]
        for key, name, phase in self.PLATFORM_COMPONENTS:
            if key != "cli-config":  # the update already merged CLI config above
                if stage:
                    stage(phase if chosen(key) else f"Checking {name}")
                outcomes.append(
                    self._apply_platform(key, name)
                    if chosen(key)
                    else self._read_platform(key, name)
                )
        if stage:
            stage("Checking Codex Remote Control")
        remote_detail, remote_result = codex_remote_control.ensure(self.paths, self._command_runner)
        outcomes.append(
            PlatformOutcome("codex-remote", "Codex Remote Control", remote_detail, remote_result)
        )
        if stage:
            stage("Refreshing memory backup")
        backup_detail, backup_result = memory_backup.refresh(
            self.paths.root, self.paths.config_home
        )
        outcomes.append(
            PlatformOutcome("memory-backup", "Memory backup", backup_detail, backup_result)
        )
        # Baseline, like the backup: a new release of the vault's checks
        # reaches every machine without `memory hook install`.
        if stage:
            stage("Checking vault hooks and adapted skills")
        hooks_detail, hooks_result = memory_hook.refresh(self.paths.root, self.paths.config_home)
        outcomes.append(PlatformOutcome("vault-hooks", "Vault checks", hooks_detail, hooks_result))
        # Read, not checked: the check ran against the verified source clones
        # earlier in the update, and recorded what it found.
        adaptation_detail, adaptation_result = skill_adaptations.summary(self.paths)
        outcomes.append(
            PlatformOutcome(
                "skill-adaptations", "Adapted skills", adaptation_detail, adaptation_result
            )
        )
        return tuple(outcomes)

    def _mcp_install(self, *, apply: bool) -> McpInstallOutcome:
        """The MCP phase, degrading to an empty outcome rather than a failure.

        A missing catalog, an unreadable client config, or a renderer
        dependency that is not installed must not take the whole install down:
        the diagnostics that follow report MCP state for exactly this reason,
        and they run after this phase.
        """
        from .mcp_service import McpService

        try:
            return McpService(self.paths).install_eligible(apply=apply)
        except (ImportError, ValueError, OSError):
            return McpInstallOutcome()

    def _apply_platform(self, key: str, label: str) -> PlatformOutcome:
        """Reconcile one surface and describe what it left."""
        return self._platform_outcome(key, label, apply=True)

    def _read_platform(self, key: str, label: str) -> PlatformOutcome:
        return self._platform_outcome(key, label, apply=False)

    def _platform_outcome(self, key: str, label: str, *, apply: bool) -> PlatformOutcome:
        from .platform_surfaces import surface_outcome

        return surface_outcome(key, label, self.paths, self._command_runner, apply=apply)

    def render_global(self) -> None:
        self._render_global(self.paths)

    def install_skills(self) -> list[InstallResult]:
        return self._install_skills(self.paths)

    def update_skills(self) -> InstallResult:
        return self._update_skills(self.paths)

    def plan_update(self, *, progress: Callable[[str, float], None] | None = None) -> UpdatePlan:
        config = load_skills_sources(self.paths.skills_sources_file)
        # Planning shallow-clones every source to see what it holds, which was
        # about thirty seconds of silence before anything reached the screen --
        # and then a prompt. Each phase says what it is doing first.
        started = time.monotonic()

        def stage_begins(message: str) -> None:
            nonlocal started
            if progress is None:
                return
            elapsed = time.monotonic() - started
            started = time.monotonic()
            progress(message, elapsed)

        active = [source for source in config.active_sources() if source.repo is not None]
        stage_begins(f"Checking {len(active)} skill source(s) for changes")
        catalogs = self._catalog_discoverer(config)
        discovered = {catalog.source_id: catalog.skills for catalog in catalogs}
        lock: dict = {}
        if self.paths.global_skill_lock.exists():
            lock = json.loads(self.paths.global_skill_lock.read_text(encoding="utf-8"))
        reconcile = build_reconcile_plan(config, discovered=discovered, lock=lock)
        stage_begins("Reading the Graphify integration")
        graphify_status = self.graphify.status()
        if graphify_status.cli_path is None:
            graphify_action = "skip"
        elif graphify_status.state == "ready":
            # The skill matches the CLI's version and both links point at it;
            # rerunning `graphify install` would only report a change that is not one.
            graphify_action = "current"
        elif graphify_status.skill_path.is_file():
            graphify_action = "refresh"
        else:
            graphify_action = "setup"
        stage_begins("Previewing managed workspaces")
        workspace_report = (
            self._workspace_preview()
            if self._workspace_preview is not None
            else self.resync_workspaces(apply=False)
        )
        # Read-only, like every other reading this plan takes: apply=False
        # plans and reports without writing, so the preview cannot register
        # anything the operator has not confirmed yet.
        stage_begins("Previewing MCP servers")
        mcp = self._mcp_install(apply=False)
        stage_begins("Previewing CLI configuration")
        from .cli_config import preview as preview_cli_config

        cli_config = preview_cli_config(self.paths)
        stage_begins("Plan complete")
        return UpdatePlan(
            snapshot=self._update_snapshot(),
            reconcile=reconcile,
            graphify_action=graphify_action,
            workspace_report=workspace_report,
            source_catalogs=catalogs,
            mcp=mcp,
            cli_config=cli_config,
        )

    def apply_update(
        self,
        plan: UpdatePlan,
        *,
        progress: Callable[[str, float], None] | None = None,
        components: tuple[str, ...] | None = None,
    ) -> UpdateOutcome:
        if self._update_snapshot() != plan.snapshot:
            return UpdateOutcome(
                "stale-plan",
                "Managed state changed after preview; preview again before applying.",
            )
        if self._update_applier is None:
            return self._apply_planned_update(plan, progress=progress, components=components)
        return self._update_applier(plan)

    def _apply_planned_update(
        self,
        plan: UpdatePlan,
        *,
        progress: Callable[[str, float], None] | None = None,
        components: tuple[str, ...] | None = None,
    ) -> UpdateOutcome:
        config = load_skills_sources(self.paths.skills_sources_file)
        # None configures everything, as an update always has. A selection
        # (Review 2, answer 1: the bootstrap passes on what the operator chose
        # at install) configures only those components and inspects the rest.
        selected = frozenset(components) if components is not None else None

        def chosen(key: str) -> bool:
            return selected is None or key in selected

        reconcile_plan = plan.reconcile
        if not chosen("skills"):
            # The transaction still wraps the other phases; it just has no
            # skill to add, remove or rewrite in the manifest.
            reconcile_plan = replace(
                plan.reconcile,
                updates=(),
                wildcard_additions=(),
                wildcard_removals=(),
                manifest_changes=(),
            )
        # The same shape install reports: each call names the phase starting and
        # how long the one before it took. An apply was four phases of silence
        # punctuated only by the skills installer's own per-source lines, so
        # everything after the skills went unreported.
        started = time.monotonic()

        def stage_begins(message: str) -> None:
            nonlocal started
            if progress is None:
                return
            elapsed = time.monotonic() - started
            started = time.monotonic()
            progress(message, elapsed)

        try:
            # Named, because it is usually the longest thing an apply does and
            # it was the one part no phase owned: the provider re-clones every
            # source and verifies each against the revision the plan recorded.
            # Unnamed, it showed up only as the gap between the total and the
            # phases that were listed.
            stage_begins("Verifying source checkouts")
            with self._checkout_provider(config, plan.source_catalogs) as checkouts:
                stage: dict[str, object] = {}
                # Upstream changes to adapted first-party skills, measured on
                # the clones this update already verified. It only reports, so
                # it can never fail the update.
                from . import skill_adaptations

                try:
                    skill_adaptations.record(self.paths, skill_adaptations.check(config, checkouts))
                except OSError:
                    pass

                def validate_transaction() -> None:
                    if chosen("skills"):
                        stage_begins("Reconciling skill sources")
                        self._planned_installer(self.paths, checkouts)
                    else:
                        stage_begins("Skipping skill sources")
                    graphify = self.graphify.status()
                    if plan.graphify_action in {"setup", "refresh"} and chosen("graphify"):
                        stage_begins("Refreshing Graphify integration")
                        graphify = self.graphify.setup()
                        if graphify.state == "broken":
                            raise RuntimeError(f"Graphify: {graphify.message}")
                    else:
                        stage_begins("Skipping Graphify integration")
                    stage["graphify"] = graphify
                    # The same catalog-driven registration install performs. An
                    # update is how a newly reviewed server reaches a machine
                    # that was set up before it was added, so update reads the
                    # manifest too rather than only maintaining what is there.
                    if chosen("mcp"):
                        stage_begins("Registering MCP servers")
                    else:
                        stage_begins("Skipping MCP servers")
                    stage["mcp"] = self._mcp_install(apply=chosen("mcp"))
                    stage_begins("Refreshing managed workspaces")
                    workspace_report = self.resync_workspaces(apply=True)
                    if any(
                        result.status in {"conflict", "failed"}
                        for result in workspace_report.results
                    ) or any(
                        action.kind == "conflict" for action in workspace_report.global_actions
                    ):
                        raise RuntimeError("managed workspace or global output refresh failed")
                    stage["workspace_report"] = workspace_report
                    from .cli_config import apply as apply_cli_config
                    from .cli_config import preview as preview_cli_config

                    if chosen("cli-config"):
                        stage_begins("Refreshing CLI configuration")
                        cli_config = apply_cli_config(self.paths)
                    else:
                        stage_begins("Skipping CLI configuration")
                        cli_config = preview_cli_config(self.paths)
                    stage["cli_config"] = cli_config
                    if cli_config.failures:
                        raise RuntimeError(
                            "CLI configuration refresh failed: " + "; ".join(cli_config.failures)
                        )
                    if chosen("boost") and self.boost.status().cli_path is not None:
                        stage_begins("Refreshing Boost safety configuration")
                        self.boost.ensure_safe_config()
                    stage_begins("Running diagnostics")
                    diagnostics = self.diagnostics.collect()
                    errors = [
                        issue for issue in diagnostics.issues if issue.level.lower() == "error"
                    ]
                    if errors:
                        raise RuntimeError(
                            "post-update Doctor found errors: "
                            + "; ".join(issue.message for issue in errors)
                        )
                    stage["diagnostics"] = diagnostics
                    # After the Doctor gate, so a failed update never leaves
                    # these half-changed. Each surface reports its own state and
                    # none of them can fail the update.
                    if self._integration_refresher is None:
                        stage_begins("Refreshing Boost integration")
                        stage["platform"] = self._refresh_integrations(selected, stage=stage_begins)
                    else:
                        stage_begins("Refreshing editor and shell integrations")
                        stage["platform"] = (
                            self._integration_refresher()
                            if selected is None
                            else self._integration_refresher(selected=selected)
                        )
                    stage_begins("Update complete")

                reconcile = self._reconcile_applier(
                    self.paths,
                    config,
                    reconcile_plan,
                    checkouts=checkouts,
                    confirm=True,
                    dry_run=False,
                    validate=validate_transaction,
                    extra_affected=self._update_transaction_paths(plan),
                )
                if reconcile.status not in {
                    "applied",
                    "applied-with-local-changes",
                }:
                    return UpdateOutcome(
                        reconcile.status,
                        reconcile.message,
                        reconcile=reconcile,
                    )
                return UpdateOutcome(
                    reconcile.status,
                    "Update plan applied.",
                    reconcile=reconcile,
                    # `stage` is a loosely-typed staging dict; these keys are
                    # populated by the update applier with the matching
                    # dataclasses, which the dict type cannot express.
                    graphify=cast("GraphifyStatus | None", stage.get("graphify")),
                    workspace_report=cast("WorkspaceReport | None", stage.get("workspace_report")),
                    diagnostics=cast("DiagnosticsSnapshot | None", stage.get("diagnostics")),
                    mcp=cast("McpInstallOutcome | None", stage.get("mcp")),
                    cli_config=cast("CliConfigReport | None", stage.get("cli_config")),
                    platform=cast("tuple[PlatformOutcome, ...]", stage.get("platform", ())),
                )
        except StaleSourceCatalogError as error:
            return UpdateOutcome("stale-plan", str(error))
        except Exception as error:
            return UpdateOutcome("failed", str(error))

    def _update_transaction_paths(self, plan: UpdatePlan) -> tuple[Path, ...]:
        affected = [
            self.paths.global_skill_lock,
            self.paths.agents_skills_home,
            self.paths.codex_home / "skills",
            self.paths.claude_skills_home,
            self.paths.workspace_state_file,
            self.boost.config_path,
            self.paths.codex_home / "AGENTS.md",
            self.paths.claude_home / "CLAUDE.md",
            self.paths.claude_home / "statusline-command.sh",
            self.paths.claude_home / "settings.json",
            self.paths.codex_home / "config.toml",
            self.paths.cursor_home / "cli-config.json",
            self.paths.antigravity_home / "antigravity-cli" / "settings.json",
            self.paths.antigravity_config / "AGENTS.md",
            self.paths.antigravity_config / "skills.json",
        ]
        for result in plan.workspace_report.results:
            affected.extend(result.path / action.relative_path for action in result.actions)
        from .workspace_memory import managed_paths

        for record in self.workspace_service.store.load():
            if record.enabled and record.memory_bindings and Path(record.path).is_dir():
                affected.extend(managed_paths(Path(record.path), tuple(record.memory_bindings)))
        return tuple(dict.fromkeys(affected))

    def _update_snapshot(self) -> UpdateSnapshot:
        return UpdateSnapshot(
            repository_head=self._repository_head(self.paths.root),
            manifest_sha256=self._file_sha256(self.paths.skills_sources_file),
            global_lock_sha256=(
                self._file_sha256(self.paths.global_skill_lock)
                if self.paths.global_skill_lock.exists()
                else None
            ),
        )

    @staticmethod
    def _file_sha256(path: Path) -> str:
        return sha256(path.read_bytes()).hexdigest()

    def _read_repository_head(self, root: Path) -> str:
        completed = self._command_runner.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            timeout_seconds=30,
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            raise RuntimeError(f"unable to read repository HEAD for {root}")
        return completed.stdout.strip()

    def refresh_outputs(self) -> OutputRefreshOutcome:
        if self._refresh_outputs is not None:
            return self._refresh_outputs()
        bridge = self._bridge_skills(
            agents_home=self.paths.agents_skills_home,
            claude_home=self.paths.claude_skills_home,
        )
        already = sum(1 for action in bridge.actions if action.action == "already_linked")
        linked = sum(1 for action in bridge.actions if action.action == "linked")
        updated = sum(1 for action in bridge.actions if action.action == "updated")
        skipped = sum(1 for action in bridge.actions if action.action == "skip_existing")
        self._render_global(self.paths)
        return OutputRefreshOutcome(already + linked, updated, skipped)

    def resync_workspaces(self, *, apply: bool, paths: tuple[Path, ...] = ()) -> WorkspaceReport:
        report = self.workspace_service.resync(apply=apply, paths=paths)
        global_actions = resync_global_outputs(self.paths, apply=apply)
        return WorkspaceReport(results=report.results, global_actions=global_actions)

    def preview_workspace(
        self,
        path: Path,
        *,
        profile: str | None,
        targets: tuple[str, ...] | None,
    ):
        return self.workspace_service.preview(path, profile_name=profile, targets=targets)

    def apply_workspace(
        self,
        path: Path,
        *,
        profile: str | None,
        targets: tuple[str, ...] | None,
        register: bool,
    ):
        return self.workspace_service.apply(
            path,
            profile_name=profile,
            targets=targets,
            register=register,
        )

    def list_workspaces(self) -> tuple[WorkspaceRecord, ...]:
        return self.workspace_service.store.load()

    @property
    def command_runner(self) -> CommandRunner:
        """The one runner this lifecycle injects everywhere.

        Exposed so a command handler reuses it rather than constructing a
        second one, which is the arrangement tests/test_lifecycle.py pins.
        """
        return self._command_runner

    def remove_workspace(self, path: Path) -> WorkspaceRecord:
        return self.workspace_service.remove(path)

    def graphify_status(self) -> GraphifyStatus:
        return self.graphify.status()

    def setup_graphify(self) -> GraphifyStatus:
        status = self.graphify.setup()
        if status.cli_path is not None and status.skill_path.is_file() and status.state != "broken":
            self.refresh_outputs()
            return self.graphify.status()
        return status

    def boost_status(self) -> BoostStatus:
        return self.boost.status()

    def setup_boost(self) -> BoostStatus:
        status = self.boost.setup()
        if status.cli_path is not None and status.state != "broken":
            self.refresh_outputs()
            return self.boost.status()
        return status

    def disable_boost(self) -> BoostStatus:
        status = self.boost.off()
        if status.cli_path is not None and status.state != "broken":
            self.refresh_outputs()
            return self.boost.status()
        return status

    def list_skills(self) -> list[str]:
        return list_installed_skills(self.paths)
