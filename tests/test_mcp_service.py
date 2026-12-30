from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from src.mcp_models import McpManagedRecord, McpState
from src.mcp_render import entry_fingerprint
from src.mcp_service import McpService
from src.paths import AgentbotPaths
from src.ui.reports import print_mcp_catalog, print_mcp_status
from tests.support import another_program_saves, run_cli_main


def _eligible_selection(service: McpService) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Every eligible entry, and every client any of them reaches."""
    groups = service.eligible_groups()
    ids = sorted({entry_id for group_ids, _ in groups for entry_id in group_ids})
    clients = sorted({client for _, group_clients in groups for client in group_clients})
    return (tuple(ids), tuple(clients))


class McpServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        product = root / "agentbot"
        (product / "mcp").mkdir(parents=True)
        (product / "mcp" / "catalog.json").write_text(
            '{"version":1,"entries":[]}\n', encoding="utf-8"
        )
        self.paths = AgentbotPaths(
            root=product,
            codex_home=root / ".codex",
            claude_home=root / ".claude",
            cursor_home=root / ".cursor",
            config_home=root / ".config" / "agentbot",
            agents_home=root / ".agents",
        )
        self.service = McpService(self.paths)

    def write_catalog(self, *, credential_mode: str = "none", antigravity: bool = False) -> None:
        environment = ["DOCS_TOKEN"] if credential_mode == "bearer_env" else []
        clients = ("claude", "codex", "cursor", "antigravity") if antigravity else None
        entry = {
            "id": "docs",
            "name": "agentbot_docs",
            "publisher": "Example",
            "documentation_url": "https://example.test/docs",
            "license": "MIT",
            "terms_url": "https://example.test/terms",
            "reviewed_on": "2026-09-13",
            "eligible": True,
            "transport": "remote_http",
            "origin": "https://example.test/mcp",
            "clients": {
                client: {"enabled": True} for client in clients or ("claude", "codex", "cursor")
            },
            "credential": {"mode": credential_mode, "environment": environment},
            "allowed_tools": ["search"],
            "descriptor_fingerprints": ["sha256:" + "a" * 64],
            "read_only_authority": "public documentation only",
            "limitations": ["publisher behavior can change"],
            "timeout_seconds": 30,
            "max_response_bytes": 1000000,
            "doctor_rules": ["origin_matches"],
        }
        self.paths.mcp_catalog_file.write_text(
            json.dumps({"version": 1, "entries": [entry]}), encoding="utf-8"
        )

    def test_shipped_empty_catalog_and_status_are_read_only(self) -> None:
        before = tuple(self.paths.root.parent.rglob("*"))
        self.assertEqual((), self.service.catalog().entries)
        report = self.service.status()
        self.assertEqual((), report.items)
        self.assertFalse(report.live)
        self.assertEqual(before, tuple(self.paths.root.parent.rglob("*")))

    def test_a_mac_registers_the_launcher_by_its_full_path(self) -> None:
        shipped = Path(__file__).resolve().parents[1] / "mcp/catalog.json"
        self.paths.mcp_catalog_file.write_text(shipped.read_text(encoding="utf-8"), encoding="utf-8")
        (self.paths.antigravity_home / "antigravity-cli").mkdir(parents=True)
        launcher = str(self.paths.root.parent / "bin/agentbot")
        personal = {"mcpServers": {"mine": {"command": "agentbot"}}}
        claude = self.paths.claude_home.parent / ".claude.json"
        claude.write_text(json.dumps(personal), encoding="utf-8")

        for mac in (False, True):
            with self.subTest(mac=mac), patch("src.mcp_service.on_mac", return_value=mac):
                first = self.service.install_eligible()
                self.assertTrue(first.applied)
                self.assertFalse(McpService(self.paths).install_eligible().applied)
                self.assertEqual({"configured", "not-selected"}, {
                    item.status for item in self.service.status(config_only=True).items
                } | {"not-selected"})
                texts = [path.read_text(encoding="utf-8") for path in (
                    claude, self.paths.codex_home / "config.toml", self.paths.cursor_home / "mcp.json",
                    self.paths.antigravity_config / "mcp_config.json",
                )]
                for text in texts:
                    self.assertEqual(mac, json.dumps(launcher) in text)
                servers = json.loads(texts[0])["mcpServers"]
                self.assertEqual(personal["mcpServers"]["mine"], servers.pop("mine"))
                commands = {server["command"] for server in servers.values() if "command" in server}
                self.assertEqual({launcher if mac else "agentbot"}, commands)
                self.service.off(*_eligible_selection(self.service), confirmed=True)
                self.assertEqual(personal, json.loads(claude.read_text(encoding="utf-8")))
                self.paths.mcp_state_file.unlink()

    def test_all_excluded_is_not_an_empty_catalog(self) -> None:
        from src.ui.reports import _mcp_row, _mcp_status_detail

        self.write_catalog()
        self.service.off(("docs",), ("claude", "codex", "cursor"), confirmed=True)
        outcome = self.service.install_eligible()
        self.assertFalse(outcome.applied)
        self.assertEqual(0, self.service.eligible_pair_count())
        self.assertIn("automatic registration", _mcp_row(outcome)[1])
        self.assertIn("automatic registration", _mcp_status_detail(0, 0))

    def test_failed_off_restores_registration_and_preference(self) -> None:
        self.write_catalog()
        self.service.setup(("docs",), ("codex",), confirmed=True)
        path = self.paths.codex_home / "config.toml"
        before = path.read_bytes()
        with patch.object(self.service.state_store, "replace", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                self.service.off(("docs",), ("codex",), confirmed=True)
        self.assertEqual(before, path.read_bytes())
        self.assertFalse(self.service.state_store.load().excluded)

    def test_off_survives_updates_and_explicit_setup_restores_one_client(self) -> None:
        self.write_catalog()
        self.service.install_eligible()
        self.service.off(("docs",), ("codex", "cursor"), confirmed=True)
        state = self.paths.mcp_state_file.read_bytes()
        service = McpService(self.paths)
        preview = service.install_eligible(apply=False)
        self.assertFalse(preview.admitted)
        self.assertFalse(service.install_eligible().applied)
        self.assertEqual(state, self.paths.mcp_state_file.read_bytes())
        self.assertEqual(1, service.eligible_pair_count())
        self.assertEqual("excluded", service.plan(("docs",), ("codex",)).items[0].state)
        operation = service.setup(("docs",), ("codex",), confirmed=True)
        self.assertEqual(
            {"codex": "configured", "claude": "configured", "cursor": "excluded"},
            {item.client: item.status for item in service.status(config_only=True).items},
        )
        service.restore(operation, confirmed=True)
        self.assertEqual(state, self.paths.mcp_state_file.read_bytes())
        self.assertFalse(service.install_eligible().applied)

    def test_exclude_before_first_install_preview_and_restore(self) -> None:
        self.write_catalog()
        with patch("src.cli.default_paths", return_value=self.paths):
            rc, stdout, _ = run_cli_main([
                "agentbot", "mcp", "plan", "--off", "--select", "docs", "--targets", "codex",
                "--json",
            ])
        self.assertEqual(0, rc)
        self.assertEqual("off", json.loads(stdout)["action"])
        self.assertFalse(self.paths.mcp_state_file.exists())
        operation = self.service.off(("docs",), ("codex",), confirmed=True)
        self.assertFalse((self.paths.codex_home / "config.toml").exists())
        item = next(i for i in self.service.status().items if i.client == "codex")
        self.assertEqual(("excluded", "info"), (item.status, item.severity))
        self.service.restore(operation, confirmed=True)
        self.assertEqual(3, self.service.eligible_pair_count())

    def test_exclusion_does_not_hide_manual_conflicts(self) -> None:
        self.write_catalog()
        self.service.off(("docs",), ("claude",), confirmed=True)
        path = self.paths.claude_home.parent / ".claude.json"
        path.write_text('{"mcpServers":{"agentbot_docs":{"command":"manual"}}}')
        item = next(i for i in self.service.status().items if i.client == "claude")
        self.assertEqual("unmanaged-conflict", item.status)
        with self.assertRaises(ValueError):
            self.service.setup(("docs",), ("claude",), confirmed=True)
        self.service.install_eligible()
        self.assertIn("manual", path.read_text())
        self.assertEqual(2, self.service.eligible_pair_count())

    def test_config_only_reports_registrations_without_credential_checks(self) -> None:
        self.write_catalog(credential_mode="bearer_env")
        self.service.setup(("docs",), ("codex",), confirmed=True)
        command = ["agentbot", "mcp", "status", "--config-only", "--json"]
        config = self.paths.codex_home / "config.toml"
        before = config.read_bytes()
        with (
            patch("src.cli.default_paths", return_value=self.paths),
            patch.object(McpService, "_local_credential", side_effect=AssertionError),
        ):
            rc, stdout, stderr = run_cli_main(command)
            self.assertEqual((0, ""), (rc, stderr))
            items = {row["client"]: row for row in json.loads(stdout)["items"]}
            self.assertEqual("configured", items["codex"]["status"])
            self.assertIn("credentials unchecked", items["codex"]["detail"])
            self.assertEqual("not-selected", items["cursor"]["status"])
            self.assertEqual(before, config.read_bytes())

            config.write_text("", encoding="utf-8")
            rc, stdout, _ = run_cli_main(command)
            self.assertEqual(1, rc)
            self.assertIn("managed-drift", stdout)

    def test_profile_reads_only_config_and_suppresses_drift_details(self) -> None:
        self.write_catalog(credential_mode="bearer_env")
        self.service.setup(("docs",), ("codex",), confirmed=True)
        config = self.paths.codex_home / "config.toml"
        state = self.paths.mcp_state_file
        before = config.read_bytes(), state.read_bytes()
        command = ["agentbot", "mcp", "profile", "personal", "--client", "codex"]
        with (
            patch("src.cli.default_paths", return_value=self.paths),
            patch.object(McpService, "_local_credential", side_effect=AssertionError),
            patch.object(McpService, "plan_off", side_effect=AssertionError),
        ):
            rc, stdout, stderr = run_cli_main(command)
            self.assertEqual((0, ""), (rc, stderr))
            self.assertIn("Unclassified: docs", stdout)
            self.assertEqual(before, (config.read_bytes(), state.read_bytes()))

            config.write_text("", encoding="utf-8")
            rc, stdout, stderr = run_cli_main(command)
            self.assertEqual((1, ""), (rc, stdout))
            self.assertIn("agentbot mcp status --config-only", stderr)
            self.assertNotIn(str(config), stderr)
            self.assertEqual((b"", before[1]), (config.read_bytes(), state.read_bytes()))

    def test_config_only_groups_clients_but_keeps_conflicts_visible(self) -> None:
        self.write_catalog()
        self.service.setup(("docs",), ("claude", "codex"), confirmed=True)
        self.paths.cursor_home.mkdir(exist_ok=True)
        (self.paths.cursor_home / "mcp.json").write_text(
            '{"mcpServers":{"agentbot_docs":{"command":"manual"}}}', encoding="utf-8"
        )
        with patch("src.cli.default_paths", return_value=self.paths):
            rc, stdout, _ = run_cli_main(["agentbot", "mcp", "status", "--config-only"])
        self.assertEqual(1, rc)
        self.assertIn("claude, codex", stdout)
        self.assertIn("cursor/docs", stdout)
        self.assertIn("unmanaged-conflict", stdout)
        self.assertIn("live access unchecked", stdout)

    def test_live_status_refuses_to_mislabel_static_checks(self) -> None:
        self.write_catalog()
        with self.assertRaisesRegex(ValueError, "live MCP status.*unavailable"):
            self.service.status(live=True)

    def test_enabled_antigravity_contract_writes_the_gemini_config(self) -> None:
        self.write_catalog(antigravity=True)
        self.service.setup(("docs",), ("antigravity",), confirmed=True)

        destination = self.paths.codex_home.parent / ".gemini" / "config" / "mcp_config.json"
        document = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(
            {"serverUrl": "https://example.test/mcp"}, document["mcpServers"]["agentbot_docs"]
        )
        statuses = {(item.client, item.status) for item in self.service.status().items}
        self.assertIn(("antigravity", "ok"), statuses)

    def test_empty_setup_never_means_all_servers(self) -> None:
        with self.assertRaisesRegex(ValueError, "select at least one MCP server"):
            self.service.setup((), ("claude",), confirmed=True)

    def test_mutations_require_explicit_confirmation(self) -> None:
        for call in (
            lambda: self.service.setup(("github",), ("claude",), confirmed=False),
            lambda: self.service.off(("github",), ("claude",), confirmed=False),
            lambda: self.service.restore("20260913T120000Z-1234abcd", confirmed=False),
        ):
            with self.subTest(call=call):
                with self.assertRaisesRegex(ValueError, "explicit confirmation"):
                    call()

    def test_empty_reports_are_stable_in_plain_and_json_forms(self) -> None:
        for printer, value, expected in (
            (print_mcp_catalog, self.service.catalog(), "No MCP servers are eligible"),
            (print_mcp_status, self.service.status(), "No MCP servers are selected"),
        ):
            with self.subTest(printer=printer.__name__):
                plain = io.StringIO()
                with patch("sys.stdout", plain):
                    printer(value)
                self.assertIn(expected, plain.getvalue())
                machine = io.StringIO()
                with patch("sys.stdout", machine):
                    printer(value, json_output=True)
                self.assertIsInstance(json.loads(machine.getvalue()), dict)

    def test_reports_never_include_environment_secret_values(self) -> None:
        secret = "recognizable-fake-secret-value"
        with patch.dict("os.environ", {"GITHUB_MCP_TOKEN": secret}):
            output = io.StringIO()
            with patch("sys.stdout", output):
                print_mcp_status(self.service.status(), json_output=True)
        self.assertNotIn(secret, output.getvalue())

    def test_cli_catalog_json_uses_the_service_report(self) -> None:
        with patch("src.cli.default_paths", return_value=self.paths):
            rc, stdout, stderr = run_cli_main(["agentbot", "mcp", "catalog", "--json"])
        self.assertEqual(0, rc)
        self.assertEqual({"version": 1, "entries": []}, json.loads(stdout))
        self.assertEqual("", stderr)

    def test_status_reports_unmanaged_collision_and_invalid_config_as_errors(self) -> None:
        self.write_catalog()
        claude = self.paths.claude_home.parent / ".claude.json"
        claude.write_text(
            '{"mcpServers":{"agentbot_docs":{"url":"https://manual.test"}}}',
            encoding="utf-8",
        )
        self.paths.cursor_home.mkdir(parents=True)
        (self.paths.cursor_home / "mcp.json").write_text("[]", encoding="utf-8")

        report = self.service.status()
        states = {(item.client, item.status) for item in report.items}
        self.assertIn(("claude", "unmanaged-conflict"), states)
        self.assertIn(("cursor", "config-invalid"), states)
        self.assertTrue(
            all(
                item.severity == "error"
                for item in report.items
                if item.status in {"unmanaged-conflict", "config-invalid"}
            )
        )

    def test_owned_entry_with_missing_environment_reference_is_reported_without_value(self) -> None:
        self.write_catalog(credential_mode="bearer_env")
        native = {
            "type": "http",
            "url": "https://example.test/mcp",
            "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"},
        }
        destination = self.paths.claude_home.parent / ".claude.json"
        destination.write_text(
            json.dumps({"mcpServers": {"agentbot_docs": native}}), encoding="utf-8"
        )
        self.service.state_store.replace(
            McpState(
                version=1,
                managed=(
                    McpManagedRecord(
                        catalog_id="docs",
                        client="claude",
                        scope="user",
                        destination=str(destination),
                        name="agentbot_docs",
                        rendered_fingerprint=entry_fingerprint(native),
                        catalog_version=1,
                        reviewed_on="2026-09-13",
                        operation_id="20260913T120000Z-1234abcd",
                        updated_at="2026-09-13T12:00:00Z",
                    ),
                ),
            )
        )

        report = McpService(self.paths, environ={}).status()
        item = next(item for item in report.items if item.client == "claude")
        self.assertEqual("auth-reference-missing", item.status)
        self.assertEqual("warning", item.severity)
        self.assertIn("DOCS_TOKEN", item.detail)

    def test_what_the_agent_saves_during_setup_survives(self) -> None:
        self.write_catalog()
        path = self.paths.claude_home.parent / ".claude.json"
        path.write_text("{}", encoding="utf-8")
        with another_program_saves(path, '{"theirs": 1}'):
            self.service.setup(["docs"], ["claude"], confirmed=True)
        document = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(1, document["theirs"])
        self.assertIn("agentbot_docs", document["mcpServers"])

    def test_status_names_a_registration_from_another_home(self) -> None:
        self.write_catalog()
        self.service.setup(["docs"], ["claude"], confirmed=True)
        state = self.service.state_store.load()
        record = replace(state.managed[0], destination="/home/old/.claude.json")
        self.service.state_store.replace(replace(state, managed=(record,)))
        (item,) = [item for item in self.service.status().items if item.client == "claude"]
        self.assertIn("another home folder; run 'agentbot install'", item.detail)


if __name__ == "__main__":
    unittest.main()

class McpInstallComponentTests(unittest.TestCase):
    """MCP as an install component, driven by the catalog the way skills are
    driven by skills.sources.yaml.

    Eligibility is the review. An entry marked eligible has already been
    vetted, so a selected install registers every one of them rather than
    asking which -- and an ineligible entry stays out no matter what the
    component does, because that is the admission gate, not a preference.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        product = self.root / "agentbot"
        (product / "mcp").mkdir(parents=True)
        self.catalog_file = product / "mcp" / "catalog.json"
        self.paths = AgentbotPaths(
            root=product,
            codex_home=self.root / ".codex",
            claude_home=self.root / ".claude",
            cursor_home=self.root / ".cursor",
            config_home=self.root / ".config" / "agentbot",
            agents_home=self.root / ".agents",
        )
        for home in (self.paths.codex_home, self.paths.claude_home, self.paths.cursor_home):
            home.mkdir(parents=True, exist_ok=True)
        # The shipped catalog, so these tests move with the servers the product
        # actually vets rather than a fixture that can drift away from it.
        shipped = Path("mcp/catalog.json").read_text(encoding="utf-8")
        self.catalog_file.write_text(shipped, encoding="utf-8")
        # No PATH: an executable this machine happens to have must not change
        # which entries are selected.
        self.service = McpService(self.paths, environ={**os.environ, "PATH": ""})

    def test_gitlab_status_resolves_saved_and_environment_credentials(self) -> None:
        from src import gitlab_token

        token = "glpat-syntheticabcdefghijklmnop"
        service = McpService(self.paths, environ={})
        service.setup(("gitlab_read",), ("codex",), confirmed=True)
        def gitlab_item(service):
            return next(item for item in service.status().items
                        if item.catalog_id == "gitlab_read" and item.client == "codex")

        self.assertEqual("auth-reference-missing", gitlab_item(service).status)
        path = gitlab_token.write(self.paths.config_home, token)
        self.assertEqual("ok", gitlab_item(service).status)
        path.chmod(0o644)
        self.assertEqual("config-invalid", gitlab_item(service).status)
        override = McpService(self.paths, environ={gitlab_token.TOKEN_KEY: token})
        self.assertEqual("ok", gitlab_item(override).status)
        invalid = McpService(self.paths, environ={gitlab_token.TOKEN_KEY: token + " invalid"})
        item = gitlab_item(invalid)
        self.assertEqual("config-invalid", item.status)
        self.assertFalse(token in item.detail)

    def test_selection_is_every_eligible_entry_and_its_clients(self) -> None:
        selection, targets = _eligible_selection(McpService(self.paths, environ={"PATH": ""}))
        catalog = self.service.catalog()
        eligible = {entry.id for entry in catalog.entries if entry.eligible}
        ineligible = {entry.id for entry in catalog.entries if not entry.eligible}
        # An entry whose executable is not installed is held back, and an
        # opt-in entry waits for an explicit `mcp setup --select`.
        needs_binary = {entry.id for entry in catalog.entries if entry.requires_executable}
        opt_in = {entry.id for entry in catalog.entries if entry.opt_in}

        self.assertEqual({"terraform_registry"}, needs_binary)
        self.assertEqual({"azure_aks_read"}, opt_in)
        self.assertEqual(eligible - needs_binary - opt_in, set(selection))
        self.assertEqual(("claude", "codex", "cursor"), targets)
        # The admission gate still holds even though the shipped catalog now
        # admits every entry: an ineligible one is unreachable through the
        # component, which _selected_entries enforces by raising.
        self.assertFalse(ineligible & set(selection))
        with self.assertRaises(ValueError):
            self.service.plan(("not_a_catalog_id",), targets)

    def test_an_entry_is_selected_once_its_executable_is_installed(self) -> None:
        service = McpService(self.paths, environ={"PATH": ""})
        self.assertNotIn("terraform_registry", _eligible_selection(service)[0])
        binary = self.root / ".local" / "bin" / "terraform-mcp-server"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o755)
        self.assertIn("terraform_registry", _eligible_selection(service)[0])

    def test_azure_status_names_the_token_an_entry_still_needs(self) -> None:
        from src import azure_broker

        with patch.object(azure_broker, "status", return_value=None):
            self.assertIn("Azure is locked", self.service._local_credential("azure_aks_read")[1])
        unlocked = {"services": ["arm", "devops"], "devops_organizations": ["contoso"]}
        with patch.object(azure_broker, "status", return_value=unlocked):
            self.assertEqual("ok", self.service._local_credential("azure_devops_read")[0])
            state, detail = self.service._local_credential("azure_aks_read")
        self.assertEqual("auth-reference-missing", state)
        self.assertIn("without the AKS token", detail)

    def test_an_opt_in_entry_is_registered_only_when_selected(self) -> None:
        outcome = self.service.install_eligible(apply=True)
        self.assertNotIn("azure_aks_read", {catalog_id for catalog_id, _ in outcome.admitted})
        self.service.setup(("azure_aks_read",), ("claude",), confirmed=True)
        registered = {record.catalog_id for record in self.service.state_store.load().managed}
        self.assertIn("azure_aks_read", registered)
        # A later install or update keeps the selection and adds nothing.
        again = self.service.install_eligible(apply=True)
        self.assertNotIn("azure_aks_read", {catalog_id for catalog_id, _ in again.admitted})
        self.assertIn("azure_aks_read", {record.catalog_id for record in self.service.state_store.load().managed})

    @patch("src.mcp_service.on_mac", return_value=False)
    def test_installed_antigravity_gets_every_entry_it_can_reach(self, _on_mac) -> None:
        agy = self.root / ".local" / "bin" / "agy"
        agy.parent.mkdir(parents=True)
        agy.write_text("#!/bin/sh\n", encoding="utf-8")

        outcome = self.service.install_eligible(apply=True)

        self.assertEqual((), outcome.blocked)
        self.assertEqual(self.service.eligible_pair_count(), len(outcome.admitted))
        reached = {catalog_id for catalog_id, client in outcome.admitted if client == "antigravity"}
        self.assertEqual(
            {"context7", "aws_knowledge", "microsoft_learn", "gitlab_read", "atlassian_read", "azure_read", "azure_devops_read", "github"}, reached
        )
        config = json.loads(
            (self.root / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8")
        )
        servers = config["mcpServers"]
        # GitHub's header credential reaches agy through the local bridge.
        self.assertEqual(
            {"command": "agentbot", "args": ["mcp", "serve", "--catalog-id", "github"]},
            servers["agentbot_github"],
        )
        # agy passes env values literally; the server inherits the token instead.
        self.assertNotIn("env", servers["agentbot_gitlab_read"])
        self.assertEqual(
            ["mcp", "serve", "--catalog-id", "gitlab_read"], servers["agentbot_gitlab_read"]["args"]
        )
        again = self.service.install_eligible(apply=True)
        self.assertFalse(again.applied)
        self.assertEqual("ok", again.result)

    def test_install_writes_nothing_for_disabled_antigravity(self) -> None:
        self.service.install_eligible(apply=True)
        self.assertFalse((self.root / ".gemini").exists())
        clients = {record.client for record in self.service.state_store.load().managed}
        self.assertNotIn("antigravity", clients)

    def test_install_registers_every_reviewed_pair(self) -> None:
        selection, targets = _eligible_selection(self.service)
        outcome = self.service.install_eligible(apply=True)

        self.assertTrue(outcome.applied)
        self.assertEqual(self.service.eligible_pair_count(), len(outcome.admitted))
        self.assertEqual(len(selection) * len(targets), len(outcome.admitted))
        self.assertEqual((), outcome.blocked)
        self.assertEqual("installed", outcome.result)
        managed = self.service.state_store.load().managed
        self.assertEqual(len(outcome.admitted), len(managed))

    def test_install_restores_a_missing_owned_entry_and_preserves_manual_entries(self) -> None:
        self.service.install_eligible(apply=True)
        path = self.paths.codex_home / "config.toml"
        from src.mcp_render import parse_mcp_config, remove_owned_entry

        path.write_text(
            remove_owned_entry("codex", path.read_text(), "agentbot_atlassian_read")
            + '\n[mcp_servers.manual]\ncommand = "manual-tool"\n',
            encoding="utf-8",
        )
        preview = self.service.install_eligible(apply=False)
        self.assertIn(("atlassian_read", "codex"), preview.admitted)
        self.assertEqual((), preview.blocked)
        self.assertNotIn("agentbot_atlassian_read", path.read_text())
        outcome = self.service.install_eligible(apply=True)
        self.assertTrue(outcome.applied)
        servers = parse_mcp_config("codex", path.read_text())["mcp_servers"]
        self.assertIn("agentbot_atlassian_read", servers)
        self.assertEqual({"command": "manual-tool"}, servers["manual"])

    def _set_eligible(self, catalog_id: str, eligible: bool) -> None:
        import json

        catalog = json.loads(self.catalog_file.read_text(encoding="utf-8"))
        for entry in catalog["entries"]:
            if entry["id"] == catalog_id:
                entry["eligible"] = eligible
        self.catalog_file.write_text(json.dumps(catalog), encoding="utf-8")

    def test_an_entry_that_loses_eligibility_is_removed_on_the_next_install(self) -> None:
        """BoostGraph was admitted on 2026-10-08 and rejected the same day.

        Revoking eligibility has to take it back out of machines that already
        registered it; an ineligible entry cannot be set up, so an owned
        registration of one is always a retired one.
        """
        self._set_eligible("boost_graph", True)
        McpService(self.paths).install_eligible(apply=True)
        claude = self.paths.claude_home.parent / ".claude.json"
        self.assertIn("agentbot_boost_graph", claude.read_text(encoding="utf-8"))

        self._set_eligible("boost_graph", False)
        outcome = McpService(self.paths).install_eligible(apply=True)

        self.assertEqual(
            {("boost_graph", "claude"), ("boost_graph", "codex"), ("boost_graph", "cursor")},
            set(outcome.retired),
        )
        for config in (
            claude,
            self.paths.codex_home / "config.toml",
            self.paths.cursor_home / "mcp.json",
        ):
            self.assertNotIn("agentbot_boost_graph", config.read_text(encoding="utf-8"))
        managed = McpService(self.paths).state_store.load().managed
        self.assertFalse([record for record in managed if record.catalog_id == "boost_graph"])
        self.assertTrue(any(record.catalog_id == "context7" for record in managed), "others stay")
        self._set_eligible("boost_graph", True)
        self.assertIn(("boost_graph", "codex"), self.service.install_eligible(apply=False).admitted)

    def test_a_second_install_changes_nothing(self) -> None:
        """Install runs on every bootstrap. A component that rewrote three
        client configs each time would churn a backup per run to change
        nothing."""
        self.service.install_eligible(apply=True)
        before = self.paths.mcp_state_file.read_bytes()

        again = self.service.install_eligible(apply=True)

        self.assertFalse(again.applied)
        self.assertEqual((), again.admitted)
        self.assertTrue(again.current)
        self.assertEqual("ok", again.result)
        self.assertEqual(before, self.paths.mcp_state_file.read_bytes())

    def test_a_deselected_component_reads_without_writing(self) -> None:
        """It still reports what it would have registered.

        `admitted` is the plan's reading -- what is absent -- and `applied` is
        what says whether it was written. Blanking the first when not applying
        erased the number the update preview needs.
        """
        outcome = self.service.install_eligible(apply=False)

        self.assertFalse(outcome.applied)
        self.assertTrue(outcome.admitted)
        self.assertEqual("skipped", outcome.result)
        self.assertFalse(self.paths.mcp_state_file.exists())

    def test_an_entry_another_tool_owns_blocks_instead_of_being_overwritten(self) -> None:
        """The one thing this component must never do.

        A name already present that Agentbot does not own is somebody's
        configuration. Registering over it would destroy it, so the run reports
        the pair and touches nothing.
        """
        cursor_config = self.paths.cursor_home / "mcp.json"
        cursor_config.write_text(
            json.dumps({"mcpServers": {"agentbot_context7": {"url": "https://example.invalid"}}}),
            encoding="utf-8",
        )

        outcome = self.service.install_eligible(apply=True)

        self.assertFalse(outcome.applied)
        self.assertIn(("context7", "cursor", "unmanaged-conflict"), outcome.blocked)
        self.assertEqual("check", outcome.result)
        # Untouched, byte for byte.
        self.assertEqual(
            {"mcpServers": {"agentbot_context7": {"url": "https://example.invalid"}}},
            json.loads(cursor_config.read_text(encoding="utf-8")),
        )

    def test_the_update_preview_names_what_the_apply_will_register(self) -> None:
        """The preview is the screen the operator confirms from.

        The apply registers MCP servers, so a report that did not mention them
        would have a newly reviewed server arrive without the screen before it
        saying so.
        """
        from src.ui.reports import _mcp_plan_row

        selection, targets = _eligible_selection(self.service)
        total = len(selection) * len(targets)

        pending = self.service.install_eligible(apply=False)
        self.assertEqual(
            ("MCP servers", "0 registered", f"{total} to register", "register"),
            _mcp_plan_row(pending),
        )

        self.service.install_eligible(apply=True)
        settled = self.service.install_eligible(apply=False)
        self.assertEqual(
            ("MCP servers", f"{total} registered", "none", "up to date"),
            _mcp_plan_row(settled),
        )

    def test_the_update_preview_registers_nothing(self) -> None:
        from src.ui.reports import _mcp_plan_row

        _mcp_plan_row(self.service.install_eligible(apply=False))

        self.assertFalse(self.paths.mcp_state_file.exists())

    def test_an_empty_catalog_is_not_an_error(self) -> None:
        self.catalog_file.write_text('{"version":1,"entries":[]}\n', encoding="utf-8")
        outcome = McpService(self.paths).install_eligible(apply=True)

        self.assertEqual((), outcome.admitted)
        self.assertEqual((), outcome.blocked)
        self.assertEqual("ok", outcome.result)
