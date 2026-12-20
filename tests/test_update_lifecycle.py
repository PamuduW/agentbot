import hashlib
import io
import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 compatibility
    import tomli as tomllib


def tree_fingerprint(root: Path) -> tuple[tuple[str, str], ...]:
    if not root.exists():
        return ()
    return tuple(
        (path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    )


class UpdateLifecycleTests(unittest.TestCase):
    def _fixture(self, temporary: str):
        from src.paths import AgentbotPaths

        root = Path(temporary) / "repo"
        home = Path(temporary) / "home"
        root.mkdir()
        home.mkdir()
        (root / "skills.sources.yaml").write_text(
            "version: 1\nagents: [codex]\nscope: global\nsources:\n"
            "  - id: source\n    repo: owner/repo\n    skills: all\n",
            encoding="utf-8",
        )
        lock = home / ".agents" / ".skill-lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(
            '{"version": 3, "skills": {"alpha": {"source": "owner/repo"}}}\n',
            encoding="utf-8",
        )
        paths = AgentbotPaths(
            root,
            home / ".codex",
            home / ".claude",
            home / ".cursor",
            home / ".config" / "agentbot",
            agents_home=home / ".agents",
        )
        return root, home, paths

    def _boost_migration_fixture(self, temporary, *, installed=True, later_error=False):
        from src.boost import BoostIntegration
        from src.command_runner import CommandResult
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.models import DiagnosticsSnapshot, DoctorIssue
        from src.skill_catalog import SourceCatalog
        from src.workspace_service import WorkspaceReport

        stack = ExitStack()
        self.addCleanup(stack.close)
        root, home, paths = self._fixture(temporary)
        runner = mock.Mock()
        runner.run.return_value = CommandResult(0, "boost v0.16.6")
        boost = BoostIntegration(paths, runner=runner)
        boost.config_path.parent.mkdir(mode=0o700)
        boost.config_path.write_text(
            '[tracing]\nupload = false\n[update]\nauto_update = false\n[llm]\nengine = "codex"\n',
            encoding="utf-8",
        )
        boost.config_path.chmod(0o600)
        stack.enter_context(
            mock.patch.object(
                boost, "_find_cli", return_value=(Path("/fixture/boost") if installed else None)
            )
        )
        # Host presence is independent of the safety migration, including a
        # work laptop without Codex and a home laptop without Cursor.
        stack.enter_context(mock.patch.object(boost, "_cli_present", return_value=False))
        graphify = mock.Mock()
        graphify.status.return_value = GraphifyStatus(
            "not-installed",
            None,
            None,
            home / "graphify/SKILL.md",
            None,
            "missing",
            "missing",
            "not installed",
        )
        observations = []

        def diagnose():
            parsed = tomllib.loads(boost.config_path.read_text())
            safe = parsed.get("tracing", {}).get("telemetry") is False
            observations.append(safe)
            issues = (
                ()
                if safe or not installed
                else (DoctorIssue("error", "boost", "unsafe privacy config"),)
            )
            if safe and later_error:
                issues = (DoctorIssue("error", "fixture", "another check failed"),)
            return DiagnosticsSnapshot((), 1, True, True, True, 1, 1, 0, 1, "ok", issues)

        diagnostics = mock.Mock()
        diagnostics.collect.side_effect = diagnose

        @contextmanager
        def checkouts(_config, _expected):
            yield {"source": root}

        lifecycle = Lifecycle(
            paths,
            boost=boost,
            graphify=graphify,
            diagnostics=diagnostics,
            catalog_discoverer=lambda _config: (
                SourceCatalog("source", "owner/repo", "abc123", ("alpha",)),
            ),
            repository_head=lambda _root: "head123",
            workspace_preview=lambda: WorkspaceReport(()),
            checkout_provider=checkouts,
            planned_installer=lambda _paths, _checkouts: [],
            integration_refresher=lambda **_kwargs: (),
        )
        lifecycle.resync_workspaces = lambda **_kwargs: WorkspaceReport(())
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False))
        return lifecycle, boost, observations

    def test_update_migrates_old_boost_privacy_before_doctor_without_agent_clis(self):
        with tempfile.TemporaryDirectory() as temporary:
            lifecycle, boost, observations = self._boost_migration_fixture(temporary)
            plan = lifecycle.plan_update()
            self.assertNotIn("telemetry", tomllib.loads(boost.config_path.read_text())["tracing"])
            outcome = lifecycle.apply_update(plan)
            self.assertEqual("applied", outcome.status, outcome.message)
            self.assertEqual([True], observations)
            parsed = tomllib.loads(boost.config_path.read_text())
            self.assertEqual("codex", parsed["llm"]["engine"])
            self.assertIs(False, parsed["feature_flags"]["boost-cli-filtering"]["user"])

    def test_update_restores_boost_config_when_another_doctor_check_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            lifecycle, boost, observations = self._boost_migration_fixture(
                temporary, later_error=True
            )
            original = boost.config_path.read_bytes()
            outcome = lifecycle.apply_update(lifecycle.plan_update())
            self.assertEqual([True], observations)
            self.assertEqual("failed", outcome.status)
            self.assertIn("another check failed", outcome.message)
            self.assertEqual(original, boost.config_path.read_bytes())

    def test_update_does_not_migrate_deselected_or_missing_boost(self):
        for installed, components in [(True, ("vscode",)), (False, ("boost",))]:
            with self.subTest(installed=installed), tempfile.TemporaryDirectory() as temporary:
                lifecycle, boost, observations = self._boost_migration_fixture(
                    temporary, installed=installed
                )
                original = boost.config_path.read_bytes()
                outcome = lifecycle.apply_update(lifecycle.plan_update(), components=components)
                self.assertEqual([False], observations)
                self.assertEqual("failed" if installed else "applied", outcome.status)
                self.assertEqual(original, boost.config_path.read_bytes())

    def test_plan_update_is_read_only_and_uses_remote_catalog(self) -> None:
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.skill_catalog import SourceCatalog
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            _root, home, paths = self._fixture(temporary)
            graphify = mock.Mock()
            graphify.status.return_value = GraphifyStatus(
                "not-installed",
                None,
                None,
                home / ".agents/skills/graphify/SKILL.md",
                None,
                "missing",
                "missing",
                "not installed",
            )
            lifecycle = Lifecycle(
                paths,
                graphify=graphify,
                catalog_discoverer=lambda _config: (
                    SourceCatalog("source", "owner/repo", "abc123", ("alpha", "beta")),
                ),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
            )
            before = tree_fingerprint(Path(temporary))

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()

            self.assertEqual(before, tree_fingerprint(Path(temporary)))
            self.assertEqual(("beta",), plan.reconcile.wildcard_additions)
            self.assertEqual("skip", plan.graphify_action)
            self.assertEqual("head123", plan.snapshot.repository_head)
            self.assertEqual("abc123", plan.source_catalogs[0].revision)
            self.assertIsNotNone(plan.cli_config)

    def test_a_ready_graphify_is_current_and_not_refreshed(self) -> None:
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.ui.reports import print_update_plan
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            _root, home, paths = self._fixture(temporary)
            skill_path = home / ".agents/skills/graphify/SKILL.md"
            skill_path.parent.mkdir(parents=True)
            skill_path.write_text("# graphify\n", encoding="utf-8")
            graphify = mock.Mock()
            graphify.status.return_value = GraphifyStatus(
                "ready", Path("/bin/graphify"), "1", skill_path, "1", "linked", "linked", "ready"
            )
            lifecycle = Lifecycle(
                paths,
                graphify=graphify,
                catalog_discoverer=lambda _config: (),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
            )
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()
            output = io.StringIO()
            with redirect_stdout(output):
                print_update_plan(plan)

            self.assertEqual("current", plan.graphify_action)
            row = next(line for line in output.getvalue().splitlines() if "Graphify" in line)
            self.assertIn("up to date", row)
            self.assertNotIn("refresh", row)
            graphify.setup.assert_not_called()

    def test_plan_update_does_not_readd_excluded_wildcard_skills(self) -> None:
        """Break caught: update planning resurrects a skill excluded during install."""
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.skill_catalog import SourceCatalog
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            root, home, paths = self._fixture(temporary)
            manifest = root / "skills.sources.yaml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8") + "    exclude:\n      - beta\n",
                encoding="utf-8",
            )
            graphify = mock.Mock()
            graphify.status.return_value = GraphifyStatus(
                "not-installed",
                None,
                None,
                home / ".agents/skills/graphify/SKILL.md",
                None,
                "missing",
                "missing",
                "not installed",
            )
            lifecycle = Lifecycle(
                paths,
                graphify=graphify,
                catalog_discoverer=lambda _config: (
                    SourceCatalog("source", "owner/repo", "abc123", ("alpha", "beta")),
                ),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
            )

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()

            self.assertEqual((), plan.reconcile.wildcard_additions)
            self.assertEqual((), plan.reconcile.wildcard_removals)

    def test_apply_rejects_stale_local_snapshot_before_any_stage_runs(self) -> None:
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.skill_catalog import SourceCatalog
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            _root, home, paths = self._fixture(temporary)
            graphify = mock.Mock()
            graphify.status.return_value = GraphifyStatus(
                "not-installed",
                None,
                None,
                home / ".agents/skills/graphify/SKILL.md",
                None,
                "missing",
                "missing",
                "not installed",
            )
            apply_stage = mock.Mock()
            lifecycle = Lifecycle(
                paths,
                graphify=graphify,
                catalog_discoverer=lambda _config: (
                    SourceCatalog("source", "owner/repo", "abc123", ("alpha",)),
                ),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
                update_applier=apply_stage,
            )
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()
                with paths.skills_sources_file.open("a", encoding="utf-8") as manifest:
                    manifest.write("# changed after preview\n")
                before_apply = tree_fingerprint(Path(temporary))
                outcome = lifecycle.apply_update(plan)

            self.assertEqual("stale-plan", outcome.status)
            self.assertIn("preview again", outcome.message)
            self.assertEqual(before_apply, tree_fingerprint(Path(temporary)))
            apply_stage.assert_not_called()

    def test_apply_uses_verified_catalog_and_runs_each_stage_once(self) -> None:
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.models import DiagnosticsSnapshot
        from src.skill_catalog import SourceCatalog
        from src.skill_reconcile import ReconcileResult
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            root, home, paths = self._fixture(temporary)
            (root / "cli").mkdir()
            (root / "cli" / "codex.config.toml").write_text('model = "new"\n')
            paths.codex_home.mkdir()
            codex_config = paths.codex_home / "config.toml"
            codex_config.write_text('model = "old"\n[tui]\ntheme = "dark"\n')
            skill_path = home / ".agents/skills/graphify/SKILL.md"
            skill_path.parent.mkdir(parents=True)
            skill_path.write_text("# graphify\n", encoding="utf-8")
            status = GraphifyStatus(
                "stale",
                Path("/bin/graphify"),
                "2",
                skill_path,
                "1",
                "linked",
                "linked",
                "versions differ",
            )
            graphify = mock.Mock()
            graphify.status.return_value = status
            graphify.setup.return_value = replace(status, state="ready", skill_version="2")
            diagnostics = mock.Mock()
            diagnostics.collect.return_value = DiagnosticsSnapshot(
                (), 1, True, True, True, 1, 1, 0, 1, "ok", ()
            )
            catalog = SourceCatalog("source", "owner/repo", "abc123", ("alpha",))
            events: list[str] = []

            @contextmanager
            def checkouts(_config, _expected):
                events.append("checkout")
                yield {"source": root / "checkout"}

            def reconcile(*_args, **kwargs):
                events.append("reconcile")
                self.assertIn(codex_config, kwargs["extra_affected"])
                kwargs["validate"]()
                return ReconcileResult("applied", (), (), ())

            def install(_paths, _checkouts):
                events.append("install")
                return []

            def apply_surfaces(*, apply: bool, paths=()):
                self.assertTrue(apply)
                events.append("surfaces")
                return WorkspaceReport(())

            lifecycle = Lifecycle(
                paths,
                diagnostics=diagnostics,
                graphify=graphify,
                catalog_discoverer=lambda _config: (catalog,),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
                checkout_provider=checkouts,
                reconcile_applier=reconcile,
                planned_installer=install,
                integration_refresher=lambda: events.append("integrations") or (),
            )
            lifecycle.resync_workspaces = apply_surfaces

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()
                self.assertIn("model", plan.cli_config.plans["codex"].changes)
                outcome = lifecycle.apply_update(plan)

            self.assertEqual("applied", outcome.status)
            # Integrations last: after the Doctor gate, once per update.
            self.assertEqual(
                ["checkout", "reconcile", "install", "surfaces", "integrations"], events
            )
            self.assertIn('model = "new"', codex_config.read_text())
            self.assertIn('[tui]\ntheme = "dark"', codex_config.read_text())
            self.assertIsNotNone(outcome.cli_config)
            graphify.setup.assert_called_once_with()
            diagnostics.collect.assert_called_once_with()

    def test_apply_with_a_subset_configures_only_that_subset(self) -> None:
        """Review 2, answer 1: a deselected component is inspected, never configured."""
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.models import DiagnosticsSnapshot
        from src.skill_catalog import SourceCatalog
        from src.skill_reconcile import ReconcileResult
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            root, home, paths = self._fixture(temporary)
            (root / "cli").mkdir()
            (root / "cli" / "codex.config.toml").write_text('model = "new"\n')
            paths.codex_home.mkdir()
            codex_config = paths.codex_home / "config.toml"
            codex_config.write_text('model = "old"\n')
            skill_path = home / ".agents/skills/graphify/SKILL.md"
            skill_path.parent.mkdir(parents=True)
            skill_path.write_text("# graphify\n", encoding="utf-8")
            graphify = mock.Mock()
            graphify.status.return_value = GraphifyStatus(
                "ready", Path("/bin/graphify"), "1", skill_path, "1", "linked", "linked", "ready"
            )
            diagnostics = mock.Mock()
            diagnostics.collect.return_value = DiagnosticsSnapshot(
                (), 1, True, True, True, 1, 1, 0, 1, "ok", ()
            )
            catalog = SourceCatalog("source", "owner/repo", "abc123", ("alpha", "beta"))
            events: list[str] = []
            reconciled = []

            @contextmanager
            def checkouts(_config, _expected):
                yield {"source": root / "checkout"}

            def reconcile(_paths, _config, plan, **kwargs):
                reconciled.append(plan)
                kwargs["validate"]()
                return ReconcileResult("applied", (), (), ())

            def install(_paths, _checkouts):
                events.append("install")
                return []

            lifecycle = Lifecycle(
                paths,
                diagnostics=diagnostics,
                graphify=graphify,
                catalog_discoverer=lambda _config: (catalog,),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
                checkout_provider=checkouts,
                reconcile_applier=reconcile,
                planned_installer=install,
                integration_refresher=lambda selected=None: (
                    events.append(("integrations", selected)) or ()
                ),
            )
            lifecycle.resync_workspaces = lambda *, apply, paths=(): WorkspaceReport(())
            mcp_applied: list[bool] = []
            lifecycle._mcp_install = lambda *, apply: mcp_applied.append(apply) or mock.Mock()

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()
                outcome = lifecycle.apply_update(plan, components=("boost",))

            self.assertEqual("applied", outcome.status)
            self.assertNotIn("install", events)  # skills deselected
            self.assertEqual((), reconciled[0].wildcard_additions)
            self.assertEqual((), reconciled[0].manifest_changes)
            graphify.setup.assert_not_called()
            self.assertEqual([False, False], mcp_applied)  # plan preview, then deselected
            self.assertEqual('model = "old"\n', codex_config.read_text())  # cli-config deselected
            self.assertIn(("integrations", frozenset({"boost"})), events)

    def test_apply_restores_managed_state_when_a_later_stage_fails(self) -> None:
        from src.graphify import GraphifyStatus
        from src.lifecycle import Lifecycle
        from src.skill_catalog import SourceCatalog
        from src.workspace_service import WorkspaceReport

        with tempfile.TemporaryDirectory() as temporary:
            root, home, paths = self._fixture(temporary)
            original = home / ".agents" / "skills" / "alpha" / "SKILL.md"
            original.parent.mkdir(parents=True)
            original.write_text("# original\n", encoding="utf-8")
            catalog = SourceCatalog("source", "owner/repo", "abc123", ("alpha",))
            graphify = mock.Mock()
            graphify.status.return_value = GraphifyStatus(
                "not-installed",
                None,
                None,
                home / ".agents/skills/graphify/SKILL.md",
                None,
                "missing",
                "missing",
                "not installed",
            )

            @contextmanager
            def checkouts(_config, _expected):
                yield {"source": root / "checkout"}

            def fail_install(_paths, _checkouts):
                original.write_text("# changed\n", encoding="utf-8")
                raise RuntimeError("install failed")

            lifecycle = Lifecycle(
                paths,
                graphify=graphify,
                catalog_discoverer=lambda _config: (catalog,),
                repository_head=lambda _root: "head123",
                workspace_preview=lambda: WorkspaceReport(()),
                checkout_provider=checkouts,
                planned_installer=fail_install,
            )

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                plan = lifecycle.plan_update()
                outcome = lifecycle.apply_update(plan)

            self.assertEqual("failed", outcome.status)
            self.assertEqual("# original\n", original.read_text(encoding="utf-8"))
            self.assertIsNotNone(outcome.reconcile)
            self.assertIsNotNone(outcome.reconcile.backup_path)
            self.assertTrue(outcome.reconcile.backup_path.exists())


if __name__ == "__main__":
    unittest.main()


class IntegrationRefreshTests(unittest.TestCase):
    """Update is the converge pass: it refreshes what install sets up beyond skills."""

    def test_update_refreshes_every_integration_install_sets_up(self) -> None:
        from src.boost import BoostStatus
        from src.lifecycle import Lifecycle
        from src.models import PlatformOutcome, UpdateOutcome
        from src.ui.reports import print_update_result
        from tests.support import agentbot_paths

        with tempfile.TemporaryDirectory() as temporary:
            paths = agentbot_paths(Path(temporary))
            boost = mock.Mock()
            boost.setup_if_cli_available.return_value = mock.Mock(spec=BoostStatus, state="ready")
            lifecycle = Lifecycle(paths, boost=boost, command_runner=mock.Mock())
            surfaced: list[str] = []

            def surface(key, label, *_args, **_kwargs):
                surfaced.append(key)
                return PlatformOutcome(key, label, "current", "ok")

            with (
                mock.patch("src.platform_surfaces.surface_outcome", side_effect=surface),
                mock.patch(
                    "src.codex_remote_control.ensure", return_value=("remote control on", "ok")
                ),
                mock.patch(
                    "src.memory_backup.refresh", return_value=("refreshed /backups", "ok")
                ) as backup,
                mock.patch("src.memory_hook.refresh", return_value=("current", "ok")),
            ):
                phases = []
                outcomes = lifecycle._refresh_integrations(stage=phases.append)
                self.assertIn("Refreshing memory backup", phases)
                self.assertIn("Checking Codex Remote Control", phases)
                self.assertIn("Refreshing VS Code", phases)

        self.assertEqual(["vscode", "cursor"], surfaced)  # CLI config is merged once, earlier
        self.assertEqual(
            [
                "boost",
                "vscode",
                "cursor",
                "codex-remote",
                "memory-backup",
                "vault-hooks",
                "skill-adaptations",
            ],
            [o.key for o in outcomes],
        )
        self.assertIn("Adapted skills", [o.label for o in outcomes])
        backup.assert_called_once_with(lifecycle.paths.root, lifecycle.paths.config_home)
        boost.setup_if_cli_available.assert_called_once_with()
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            print_update_result(UpdateOutcome("applied", platform=outcomes))
        self.assertIn("Codex Remote Control", out.getvalue())
        self.assertIn("Memory backup", out.getvalue())

    def test_a_scoped_refresh_inspects_deselected_integrations(self) -> None:
        from src.boost import BoostStatus
        from src.lifecycle import Lifecycle
        from src.models import PlatformOutcome
        from tests.support import agentbot_paths

        with tempfile.TemporaryDirectory() as temporary:
            paths = agentbot_paths(Path(temporary))
            boost = mock.Mock()
            boost.status.return_value = mock.Mock(spec=BoostStatus, state="ready")
            lifecycle = Lifecycle(paths, boost=boost, command_runner=mock.Mock())
            applied: dict[str, bool] = {}

            def surface(key, label, *_args, apply, **_kwargs):
                applied[key] = apply
                return PlatformOutcome(key, label, "current", "ok")

            with (
                mock.patch("src.platform_surfaces.surface_outcome", side_effect=surface),
                mock.patch("src.codex_remote_control.ensure", return_value=("on", "ok")),
                mock.patch("src.memory_backup.refresh", return_value=("refreshed", "ok")),
                mock.patch("src.memory_hook.refresh", return_value=("current", "ok")),
            ):
                lifecycle._refresh_integrations(selected=frozenset({"vscode"}))

        boost.setup_if_cli_available.assert_not_called()
        boost.status.assert_called_once_with()
        self.assertEqual({"vscode": True, "cursor": False}, applied)
