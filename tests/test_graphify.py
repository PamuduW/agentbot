import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class GraphifyIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.fake_bin = self.root / "bin"
        self.home.mkdir()
        self.fake_bin.mkdir()
        (self.root / "global").mkdir()
        (self.root / "global" / "AGENTS.md").write_text("# baseline\n", encoding="utf-8")
        self.paths = None

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.fake_bin}:{os.environ['PATH']}",
        }

    def _write_graphify(self, *, version: str = "1.2.3") -> Path:
        executable = self.fake_bin / "graphify"
        executable.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"$1\" == --version ]]; then printf 'graphify %s\\n' '"
            + version
            + "'; exit 0; fi\n"
            "if [[ \"$1 $2 $3\" == 'install --platform agents' ]]; then\n"
            '  mkdir -p "$HOME/.agents/skills/graphify"\n'
            '  if [[ -n "${GRAPHIFY_SKILL_SOURCE:-}" ]]; then cp "$GRAPHIFY_SKILL_SOURCE" '
            '"$HOME/.agents/skills/graphify/SKILL.md"\n'
            "  else printf '# graphify\\n' >\"$HOME/.agents/skills/graphify/SKILL.md\"; fi\n"
            "  printf '%s\\n' '"
            + version
            + '\' >"$HOME/.agents/skills/graphify/.graphify_version"\n'
            '  printf \'%s\\n\' "$*" >>"$GRAPHIFY_TEST_LOG"\n'
            "  exit 0\n"
            "fi\n"
            "exit 23\n",
            encoding="utf-8",
        )
        executable.chmod(executable.stat().st_mode | stat.S_IEXEC)
        return executable

    def _paths(self):
        from src.paths import AgentbotPaths

        return AgentbotPaths(
            self.root,
            self.root / "codex",
            self.root / "claude",
            self.root / "cursor",
            config_home=self.home / ".config" / "agentbot",
            agents_home=self.home / ".agents",
        )

    def test_status_reports_not_installed_without_writing(self) -> None:
        from src.graphify import GraphifyIntegration

        paths = self._paths()
        before = sorted(path.relative_to(self.root) for path in self.root.rglob("*"))
        with (
            patch("src.graphify.shutil.which", return_value=None),
            patch.dict(os.environ, self._env(), clear=False),
        ):
            status = GraphifyIntegration(paths).status()
        after = sorted(path.relative_to(self.root) for path in self.root.rglob("*"))

        self.assertEqual("not-installed", status.state)
        self.assertEqual(before, after)
        self.assertIsNone(status.cli_version)

    def test_status_reports_cli_only(self) -> None:
        from src.graphify import GraphifyIntegration

        self._write_graphify()
        with patch.dict(os.environ, self._env(), clear=False):
            status = GraphifyIntegration(self._paths()).status()

        self.assertEqual("cli-only", status.state)
        self.assertEqual("graphify 1.2.3", status.cli_version)

    def test_setup_uses_only_generic_agent_skills_command(self) -> None:
        from src.graphify import GraphifyIntegration

        self._write_graphify()
        log = self.root / "graphify.log"
        with patch.dict(
            os.environ,
            {**self._env(), "GRAPHIFY_TEST_LOG": str(log)},
            clear=False,
        ):
            status = GraphifyIntegration(self._paths()).setup()

        self.assertEqual("ready", status.state)
        self.assertEqual("install --platform agents", log.read_text(encoding="utf-8").strip())
        self.assertTrue((self.home / ".agents/skills/graphify/SKILL.md").is_file())
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertFalse((self.root / ".cursor").exists())

    def _setup_with_skill(self, step: str):
        from src.graphify import GraphifyIntegration

        self._write_graphify()
        source = self.root / "upstream-SKILL.md"
        source.write_text(
            "# graphify\n```bash\nif [ -z \"$PYTHON\" ]; then PYTHON=\"python3\"; fi\n"
            + step
            + "# Write interpreter path for all subsequent steps\nmkdir -p graphify-out\n```\n"
            "Tip: `pip install 'graphifyy[gemini]'`.\n",
            encoding="utf-8",
        )
        env = {**self._env(), "GRAPHIFY_TEST_LOG": str(self.root / "graphify.log"),
               "GRAPHIFY_SKILL_SOURCE": str(source)}
        with patch.dict(os.environ, env, clear=False):
            status = GraphifyIntegration(self._paths()).setup()
        return status, (self.home / ".agents/skills/graphify/SKILL.md").read_text(encoding="utf-8")

    def test_setup_replaces_the_skill_self_install_with_the_dotfiles_owner(self) -> None:
        status, text = self._setup_with_skill(
            'if ! "$PYTHON" -c "import graphify" 2>/dev/null; then\n'
            "    if command -v uv >/dev/null 2>&1; then\n"
            "        uv tool install --upgrade graphifyy -q 2>&1 | tail -3\n"
            "    else\n"
            '        "$PYTHON" -m pip install graphifyy -q --break-system-packages\n'
            "    fi\n"
            "fi\n"
        )

        self.assertEqual("ready", status.state)
        self.assertNotIn("install --upgrade graphifyy", text)
        self.assertNotIn("--break-system-packages", text)
        self.assertIn("Dotfiles > Install Dotfiles > Graphify CLI", text)
        self.assertIn("mkdir -p graphify-out", text)
        self.assertIn("graphifyy[gemini]", text)

    def test_setup_reports_an_unrecognized_self_install_as_broken(self) -> None:
        status, text = self._setup_with_skill(
            'until "$PYTHON" -c "import graphify"; do uv tool install --upgrade graphifyy; done\n'
        )

        self.assertEqual("broken", status.state)
        self.assertIn("review its Step 1", status.message)
        self.assertIn("install --upgrade graphifyy", text)

    def test_status_reports_stale_skill_version(self) -> None:
        from src.graphify import GraphifyIntegration

        self._write_graphify(version="2.0.0")
        skill_dir = self.home / ".agents/skills/graphify"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# graphify\n", encoding="utf-8")
        (skill_dir / ".graphify_version").write_text("1.0.0\n", encoding="utf-8")
        with patch.dict(os.environ, self._env(), clear=False):
            status = GraphifyIntegration(self._paths()).status()

        self.assertEqual("stale", status.state)
        self.assertEqual("1.0.0", status.skill_version)

    def test_status_preserves_and_reports_conflicting_assistant_target(self) -> None:
        from src.graphify import GraphifyIntegration

        self._write_graphify()
        skill_dir = self.home / ".agents/skills/graphify"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# graphify\n", encoding="utf-8")
        (skill_dir / ".graphify_version").write_text("1.2.3\n", encoding="utf-8")
        claude_target = self.root / "claude/skills/graphify"
        claude_target.mkdir(parents=True)
        (claude_target / "SKILL.md").write_text("# user-owned\n", encoding="utf-8")
        with patch.dict(os.environ, self._env(), clear=False):
            status = GraphifyIntegration(self._paths()).status()

        self.assertEqual("conflict", status.state)
        self.assertEqual("conflict", status.claude_state)
        self.assertEqual("# user-owned\n", (claude_target / "SKILL.md").read_text(encoding="utf-8"))

    def test_setup_fails_with_actionable_message_when_cli_is_absent(self) -> None:
        from src.graphify import GraphifyIntegration

        with (
            patch("src.graphify.shutil.which", return_value=None),
            patch.dict(os.environ, self._env(), clear=False),
        ):
            status = GraphifyIntegration(self._paths()).setup()

        self.assertEqual("not-installed", status.state)
        self.assertIn("uv tool install graphifyy", status.message)

    def test_setup_uses_bounded_timeout_and_short_diagnostic(self) -> None:
        from src.command_runner import CommandResult
        from src.graphify import GraphifyIntegration, GraphifyStatus

        runner = MagicMock()
        runner.run.return_value = CommandResult(
            1,
            stderr="\n".join(f"graphify failure line {index}" for index in range(40)),
        )
        integration = GraphifyIntegration(self._paths(), runner=runner)
        current = GraphifyStatus(
            "cli-only",
            Path("/usr/bin/graphify"),
            "graphify 1.0.0",
            integration.skill_path,
            None,
            "missing",
            "missing",
            "Graphify CLI is installed.",
        )

        with (
            patch.object(integration, "status", return_value=current),
            patch.dict(
                os.environ,
                {"AGENTBOT_GRAPHIFY_TIMEOUT_SECONDS": "17"},
                clear=False,
            ),
        ):
            status = integration.setup()

        self.assertEqual("broken", status.state)
        self.assertLessEqual(len(status.message), 240 + len("Graphify skill setup failed: "))
        self.assertNotIn("graphify failure line 0", status.message)
        self.assertEqual(17, runner.run.call_args.kwargs["timeout_seconds"])

    def test_lifecycle_setup_refreshes_existing_agent_outputs(self) -> None:
        from src.lifecycle import Lifecycle

        self._write_graphify()
        log = self.root / "graphify-service.log"
        service = Lifecycle(self._paths())
        with (
            patch.dict(
                os.environ,
                {**self._env(), "GRAPHIFY_TEST_LOG": str(log)},
                clear=False,
            ),
            patch.object(service, "refresh_outputs") as refresh,
        ):
            status = service.setup_graphify()

        self.assertEqual("ready", status.state)
        refresh.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
