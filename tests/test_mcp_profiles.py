from __future__ import annotations

import unittest
from unittest.mock import patch

from src.mcp_models import McpStatusItem, McpStatusReport
from src.mcp_service import McpService
from tests.support import run_cli_main


def row(service: str, status: str = "configured", client: str = "codex") -> McpStatusItem:
    return McpStatusItem(service, client, "private", status, "private", "info")


class McpProfiles(unittest.TestCase):
    def compare(self, *args: str, rows: tuple[McpStatusItem, ...]) -> str:
        with patch.object(
            McpService, "status", return_value=McpStatusReport(1, False, rows)
        ) as status:
            rc, stdout, stderr = run_cli_main(["agentbot", "mcp", "profile", *args])
        status.assert_called_once_with(config_only=True)
        self.assertEqual((rc, stderr), (0, ""))
        self.assertNotIn("private", stdout)
        return stdout

    def test_profile_guidance_and_scoped_preview(self) -> None:
        rows = (row("gitlab_read"), row("github"), row("azure_aks_read"), row("aws_knowledge"))
        personal = self.compare("personal", rows=rows)
        self.assertIn("Verify personal scope: github", personal)
        self.assertIn("Public queries only: aws_knowledge", personal)
        self.assertIn("Review for exclusion: azure_aks_read, gitlab_read", personal)
        self.assertNotIn("agentbot mcp", personal)
        work = self.compare("work", rows=rows)
        self.assertIn("Check workplace approval: aws_knowledge, gitlab_read", work)
        self.assertIn("Review for exclusion: azure_aks_read, github", work)
        lab = self.compare("cloud-lab", "--client", "codex", rows=rows)
        self.assertIn("Public queries only: aws_knowledge", lab)
        self.assertEqual(
            lab.splitlines()[-1].strip(),
            "Preview only: agentbot mcp plan --off --select azure_aks_read github gitlab_read --targets codex",
        )

    def test_grouping_and_non_configured_services(self) -> None:
        rows = (
            row("github", "excluded"),
            row("azure_read", "not-selected"),
            row("future_service"),
            row("github", client="cursor"),
            row("github", client="claude"),
        )
        all_clients = self.compare("personal", rows=rows)
        self.assertIn("claude, cursor", all_clients)
        one = self.compare("personal", "--client", "codex", rows=rows)
        self.assertNotIn("cursor", one)
        self.assertIn("Excluded across updates: github", one)
        self.assertIn("Absent without exclusion: azure_read", one)
        self.assertIn("Unclassified: future_service", one)
        self.assertNotIn("--off", one)

    def test_inconsistent_inventory_stops_before_output(self) -> None:
        good = row("github")
        for report in (
            McpStatusReport(1, False, ()),
            McpStatusReport(1, True, (good,)),
            McpStatusReport(2, False, (good,)),
            McpStatusReport(1, False, (good, good)),
            McpStatusReport(1, False, (row("github", client="cursor"),)),
            McpStatusReport(1, False, (good, row("azure_read", "managed-drift", "cursor"))),
            McpStatusReport(1, False, (good, row("gitlab_read", "unmanaged-conflict"))),
            McpStatusReport(1, False, (row("bad\nid"),)),
            ValueError("private"),
            OSError("private"),
        ):
            with self.subTest(report=report), patch.object(McpService, "status") as status:
                if isinstance(report, Exception):
                    status.side_effect = report
                else:
                    status.return_value = report
                rc, out, err = run_cli_main(
                    ["agentbot", "mcp", "profile", "personal", "--client", "codex"]
                )
                self.assertEqual((rc, out), (1, ""))
                self.assertNotIn("private", err)
                self.assertIn("agentbot mcp status --config-only", err)
