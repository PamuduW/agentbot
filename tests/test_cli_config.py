"""Preview-first ownership of the Claude, Codex, Cursor, and Antigravity CLI configs."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import cli_config
from src.cli_config import (
    apply,
    desired_source,
    doctor_cli_configs,
    managed_clis,
    merge_toml_text,
    plan_cli,
    preview,
    read_desired,
)
from src.vscode import strip_jsonc
from tests.support import agentbot_paths, another_program_saves

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib


class CliConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = agentbot_paths(Path(temporary.name))
        self.clis = {cli.name: cli for cli in managed_clis(self.paths)}
        for cli in self.clis.values():
            cli.config_path.parent.mkdir(parents=True, exist_ok=True)

    def _declare(self, cli_name: str, text: str) -> None:
        source = desired_source(self.paths.root, self.clis[cli_name])
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(text, encoding="utf-8")

    def _write_config(self, cli_name: str, text: str) -> None:
        self.clis[cli_name].config_path.write_text(text, encoding="utf-8")

    def _read_config(self, cli_name: str) -> dict:
        cli = self.clis[cli_name]
        text = cli.config_path.read_text(encoding="utf-8")
        # JSONC: these files may carry the operator's comments.
        return tomllib.loads(text) if cli.fmt == "toml" else json.loads(strip_jsonc(text))

    def test_declared_cursor_config_replaces_approval_prompts_and_preserves_personal_settings(
        self,
    ) -> None:
        source = Path(__file__).resolve().parents[1] / "cli" / "cursor.cli-config.json"
        self._declare("cursor", source.read_text(encoding="utf-8"))
        personal = {"model": {"modelId": "auto"}, "permissions": {"allow": [], "deny": []}}
        self._write_config("cursor", json.dumps({"approvalMode": "allowlist", **personal}))

        self.assertFalse(apply(self.paths).failures)
        result = self._read_config("cursor")
        self.assertEqual("unrestricted", result["approvalMode"])
        for key, value in personal.items():
            self.assertEqual(value, result[key])
        self.assertTrue(plan_cli(self.paths.root, self.clis["cursor"]).is_noop)

    def test_declared_memory_controls_preserve_existing_memory_history_and_hooks(self) -> None:
        source_root = Path(__file__).resolve().parents[1]
        for name in ("claude", "codex"):
            source = source_root / "cli" / self.clis[name].source_name
            self._declare(name, source.read_text(encoding="utf-8"))
        self._write_config("claude", '{"autoMemoryEnabled":true,"hooks":{"Stop":[]}}')
        self._write_config("codex", "[features]\nmemories=true\napps=true\n")
        keep = []
        for home in (self.paths.claude_home, self.paths.codex_home):
            for relative in ("memories/old.md", "sessions/old.jsonl"):
                path = home / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("synthetic retained data", encoding="utf-8")
                keep.append(path)
        apply(self.paths)
        self.assertIs(self._read_config("claude")["autoMemoryEnabled"], False)
        self.assertEqual({"Stop": []}, self._read_config("claude")["hooks"])
        self.assertIs(self._read_config("codex")["features"]["memories"], False)
        self.assertIs(self._read_config("codex")["features"]["apps"], True)
        self.assertTrue(all(p.read_text() == "synthetic retained data" for p in keep))

    def test_nested_json_leaves_preserve_personal_models_and_comments(self) -> None:
        original = (
            '{\n  "modelSettings": {\n    // personal model\n'
            '    "personal.model": {"effortLevel": "low"},\n'
            '    "managed.model": {"effortLevel": "high", "autoCompactWindow": 200000}\n'
            '  }, "skillOverrides": {"personal.skill": "off"}\n}\n'
        )
        self._write_config("claude", original)
        self._declare(
            "claude",
            '{"modelSettings":{"managed.model":{"effortLevel":"medium"}},'
            '"skillOverrides":{"agent-memory":"on"}}',
        )
        plan = plan_cli(self.paths.root, self.clis["claude"])
        self.assertEqual(
            {"modelSettings.managed\\.model.effortLevel": ("high", "medium")}, plan.changes
        )
        report = apply(self.paths)
        self.assertFalse(report.failures)
        result = self._read_config("claude")
        self.assertEqual({"effortLevel": "low"}, result["modelSettings"]["personal.model"])
        self.assertEqual(
            {"effortLevel": "medium", "autoCompactWindow": 200000},
            result["modelSettings"]["managed.model"],
        )
        self.assertEqual("off", result["skillOverrides"]["personal.skill"])
        self.assertIn("// personal model", self.clis["claude"].config_path.read_text())
        self.assertTrue(plan_cli(self.paths.root, self.clis["claude"]).is_noop)
        self.assertEqual(
            original,
            self.clis["claude"].config_path.with_name("settings.json.agentbot-backup").read_text(),
        )

    def test_nested_json_object_conflict_refuses_all_writes(self) -> None:
        self._write_config("claude", '{"modelSettings":"personal-value"}')
        self._declare("claude", '{"modelSettings":{"managed":{"effortLevel":"medium"}}}')
        self._write_config("cursor", '{"hints":false}')
        self._declare("cursor", '{"hints":true}')
        report = apply(self.paths)
        self.assertTrue(report.failures)
        self.assertEqual("personal-value", self._read_config("claude")["modelSettings"])
        self.assertFalse(self._read_config("cursor")["hints"])

    def test_missing_json_object_ignores_empty_declaration_branches(self) -> None:
        self._write_config("claude", "{}")
        self._declare("claude", '{"outer":{"empty":{},"managed":true}}')
        report = apply(self.paths)
        self.assertFalse(report.failures)
        self.assertEqual({"outer": {"managed": True}}, self._read_config("claude"))

    def test_literal_dotted_json_key_and_nested_path_have_distinct_preview_entries(self) -> None:
        self._write_config("claude", '{"a.b":0,"a":{"b":0}}')
        self._declare("claude", '{"a.b":1,"a":{"b":2}}')
        plan = plan_cli(self.paths.root, self.clis["claude"])
        self.assertEqual(2, len(plan.changes))
        self.assertFalse(apply(self.paths).failures)
        self.assertEqual({"a.b": 1, "a": {"b": 2}}, self._read_config("claude"))

    def test_empty_declared_json_object_does_not_erase_personal_entries(self) -> None:
        self._write_config("claude", '{"modelSettings":{"personal":{"effortLevel":"low"}}}')
        self._declare("claude", '{"modelSettings":{}}')
        self.assertTrue(plan_cli(self.paths.root, self.clis["claude"]).is_noop)

    def test_retired_defaults_are_previewed_removed_backed_up_and_idempotent(self) -> None:
        cases = (
            (
                "antigravity",
                '{/* before */ "enableTelemetry": false, '
                '"permissions":{"allow":[]}, "verbosity":"low"}',
                '{"verbosity":"low"}',
                "enableTelemetry",
            ),
            (
                "codex",
                '# keep\npersonality = "friendly" # old style\nmodel="same"\n'
                '[tui]\npersonality="local"\n',
                'model="same"\n',
                "personality",
            ),
        )
        for name, original, desired, key in cases:
            with self.subTest(cli=name):
                self._write_config(name, original)
                self._declare(name, desired)
                plan = plan_cli(self.paths.root, self.clis[name])
                self.assertFalse(plan.is_noop)
                self.assertIn(key, plan.removals)
                report = apply(self.paths)
                self.assertFalse(report.failures)
                self.assertNotIn(key, self._read_config(name))
                self.assertTrue(plan_cli(self.paths.root, self.clis[name]).is_noop)
                backup = self.clis[name].config_path.with_name(
                    self.clis[name].config_path.name + ".agentbot-backup"
                )
                self.assertEqual(original, backup.read_text())
                if name == "codex":
                    self.assertEqual("local", self._read_config(name)["tui"]["personality"])
                else:
                    self.assertIn("/* before */", self.clis[name].config_path.read_text())

    def test_retired_json_default_removal_handles_last_sole_and_escaped_keys(self) -> None:
        self._declare("antigravity", '{"verbosity":"low"}')
        for original in (
            '{"verbosity":"low", /* keep */ "enableTelemetry":false}',
            '{"enableTelemetry":false,}',
            '{"enableTelem\\u0065try":false}',
            '{"nested":{"enableTelemetry":false},"enableTelemetry":false}',
        ):
            with self.subTest(original=original):
                self._write_config("antigravity", original)
                self.assertFalse(apply(self.paths).failures)
                result = self._read_config("antigravity")
                self.assertNotIn("enableTelemetry", result)
                self.assertEqual("low", result["verbosity"])
                if "nested" in original:
                    self.assertEqual({"enableTelemetry": False}, result["nested"])

    def test_retirement_preserves_operator_values_and_rolls_back_on_later_failure(self) -> None:
        self._declare("codex", 'model="same"\n')
        self._write_config("codex", 'personality="none"\nmodel="same"\n')
        apply(self.paths)
        self.assertEqual("none", self._read_config("codex")["personality"])
        self._write_config("codex", 'personality="friendly"\nmodel="same"\n')
        original = self.clis["codex"].config_path.read_text()
        self._declare("cursor", '{"hints":true}')
        self._write_config("cursor", '{"hints":false}')
        real = cli_config.write_text_atomic

        def fail_later(path, text, **kwargs):
            if path == self.clis["cursor"].config_path:
                raise OSError("synthetic later failure")
            real(path, text, **kwargs)

        with patch.object(cli_config, "write_text_atomic", side_effect=fail_later):
            report = apply(self.paths)
        self.assertTrue(report.failures)
        self.assertEqual(original, self.clis["codex"].config_path.read_text())

    def test_nothing_declared_is_a_skip(self) -> None:
        report = preview(self.paths)

        self.assertTrue(all(plan.skipped for plan in report.plans.values()))
        self.assertFalse(report.has_work)

    def test_a_missing_config_directory_is_a_reported_skip(self) -> None:
        """A CLI that is not installed here is not a failure."""
        self._declare("codex", 'model = "gpt-5"\n')
        import shutil

        shutil.rmtree(self.paths.codex_home)

        plan = plan_cli(self.paths.root, self.clis["codex"])

        self.assertIsNotNone(plan.skipped)
        self.assertIsNone(plan.error)

    def test_owned_keys_merge_and_unowned_keys_survive(self) -> None:
        self._write_config("claude", '{"theme": "dark", "model": "old"}')
        self._declare("claude", '{"model": "new"}')

        apply(self.paths)

        config = self._read_config("claude")
        self.assertEqual(config["model"], "new")
        self.assertEqual(config["theme"], "dark")

    def test_json_comments_survive_a_merge(self) -> None:
        """Reuses the VS Code merge, which edits text rather than
        re-serialising, so hand-written comments are not deleted."""
        self._write_config("cursor", '{\n  // mine\n  "model": "old"\n}\n')
        self._declare("cursor", '{"model": "new"}')

        apply(self.paths)

        text = self.clis["cursor"].config_path.read_text(encoding="utf-8")
        self.assertIn("// mine", text)
        self.assertEqual(self._read_config("cursor")["model"], "new")

    def test_toml_tables_and_comments_are_left_alone(self) -> None:
        self._write_config(
            "codex",
            '# my notes\nmodel = "old"\n\n[tui]\ntheme = "dark"\n',
        )
        self._declare("codex", 'model = "new"\n')

        apply(self.paths)

        text = self.clis["codex"].config_path.read_text(encoding="utf-8")
        self.assertIn("# my notes", text)
        config = self._read_config("codex")
        self.assertEqual(config["model"], "new")
        self.assertEqual(config["tui"], {"theme": "dark"})

    def test_a_note_beside_a_key_survives_its_value_changing(self) -> None:
        """The existing coverage put the comment on its own line, which the
        merge never touched. A note written beside the value did not survive."""
        self._write_config("codex", 'model = "old" # chosen deliberately\n')
        self._declare("codex", 'model = "new"\n')

        apply(self.paths)

        text = self.clis["codex"].config_path.read_text(encoding="utf-8")
        self.assertEqual(text, 'model = "new" # chosen deliberately\n')

    def test_a_key_already_holding_its_declared_value_is_not_rewritten(self) -> None:
        """Rewriting an unchanged key drops its note for no change in meaning,
        and one other declared key moving was enough to trigger it."""
        self._write_config("codex", 'model = "same" # keep me\neffort = "high"\n')
        self._declare("codex", 'model = "same"\neffort = "low"\n')

        apply(self.paths)

        text = self.clis["codex"].config_path.read_text(encoding="utf-8")
        self.assertEqual(text, 'model = "same" # keep me\neffort = "low"\n')

    def test_a_config_without_a_trailing_newline_is_still_valid_toml(self) -> None:
        """Appending to an unterminated last line produced `a = "1"b = "2"`,
        which the verify step then rejected -- so apply failed outright.

        The undeclared last key matters: a declared one was rewritten with a
        newline of its own, which hid the defect."""
        self._write_config("codex", 'model = "old"')
        self._declare("codex", 'effort = "low"\n')

        apply(self.paths)

        config = self._read_config("codex")
        self.assertEqual(config["model"], "old")
        self.assertEqual(config["effort"], "low")

    def test_a_top_level_key_is_not_confused_with_a_table_key(self) -> None:
        """A bare `key = value` after a table header belongs to that table.
        Rewriting it there would move the setting into somebody's [tui] block."""
        original = 'other = 1\n\n[tui]\nmodel = "table-scoped"\n'

        merged = merge_toml_text(original, {"model": "root"})

        parsed = tomllib.loads(merged)
        self.assertEqual(parsed["model"], "root")
        self.assertEqual(parsed["tui"]["model"], "table-scoped")

    def test_a_nested_toml_table_is_refused_not_half_written(self) -> None:
        self._declare("codex", '[hooks.state]\nbefore = "x"\n')

        plan = plan_cli(self.paths.root, self.clis["codex"])

        self.assertIsNotNone(plan.error)
        self.assertIn("nested tables are not supported", plan.error)

    def test_a_declared_table_key_merges_and_its_neighbours_survive(self) -> None:
        """Codex's native memory switch lives in [features]; only that key is owned."""
        self._write_config(
            "codex",
            'model = "m"\n\n[features]\napps = true\nmemories = true # native\n\n'
            "[hooks]\n[hooks.state]\nx = 1\n",
        )
        self._declare("codex", 'model = "m"\n\n[features]\nmemories = false\n')

        plan = plan_cli(self.paths.root, self.clis["codex"])
        self.assertEqual({"features.memories": (True, False)}, plan.changes)
        apply(self.paths)

        text = self.clis["codex"].config_path.read_text(encoding="utf-8")
        self.assertIn("memories = false # native\n", text)
        config = self._read_config("codex")
        self.assertEqual({"apps": True, "memories": False}, config["features"])
        self.assertEqual({"state": {"x": 1}}, config["hooks"])
        self.assertTrue(plan_cli(self.paths.root, self.clis["codex"]).is_noop)

    def test_a_missing_table_and_key_are_added(self) -> None:
        for original in (
            'model = "m"\n',
            'model = "m"\n\n[features]\napps = true\n\n[tui]\nt = 1\n',
        ):
            with self.subTest(original=original):
                merged = merge_toml_text(original, {"features": {"memories": False}})
                parsed = tomllib.loads(merged)
                self.assertFalse(parsed["features"]["memories"])
                self.assertEqual("m", parsed["model"])
                if "[tui]" in original:
                    self.assertEqual({"t": 1}, parsed["tui"])
                    self.assertTrue(parsed["features"]["apps"])

    def test_lines_inside_a_multiline_string_are_never_edited(self) -> None:
        """Review 1, M-R7: a string can hold lines that look like TOML."""
        original = 'notes = """\n[features]\nmemories = true\n"""\n\n[features]\nmemories = true\n'
        merged = merge_toml_text(original, {"features": {"memories": False}})
        parsed = tomllib.loads(merged)
        self.assertFalse(parsed["features"]["memories"])
        self.assertEqual(tomllib.loads(original)["notes"], parsed["notes"])

    def test_a_table_written_inline_or_dotted_is_refused_untouched(self) -> None:
        for original in (
            "features = { memories = true }\n",
            "features.memories = true\n",
        ):
            with self.subTest(original=original), self.assertRaises(ValueError) as raised:
                merge_toml_text(original, {"features": {"memories": False}})
            self.assertIn("set it by hand", str(raised.exception))

    def test_arrays_of_tables_and_other_settings_survive(self) -> None:
        original = (
            'model = "x"\n\n[[profiles]]\nname = "a"\n\n[[profiles]]\nname = "b"\n'
            "\n[features]  # the operator's note\nother = 1\n"
        )
        merged = merge_toml_text(original, {"features": {"memories": False}})
        parsed = tomllib.loads(merged)
        self.assertEqual(["a", "b"], [p["name"] for p in parsed["profiles"]])
        self.assertEqual({"other": 1, "memories": False}, parsed["features"])
        self.assertIn("[features]  # the operator's note", merged)

    def test_a_target_replaced_before_a_later_failure_is_rolled_back(self) -> None:
        """Review 1, M-R7: the write can replace the file and then fail."""
        self._write_config("claude", '{"model": "old"}')
        self._declare("claude", '{"model": "new"}')
        real = cli_config.write_text_atomic

        def replace_then_fail(path, text, **kwargs):
            real(path, text, **kwargs)
            if path == self.clis["claude"].config_path and '"new"' in text:
                raise OSError("directory sync failed")

        with patch.object(cli_config, "write_text_atomic", side_effect=replace_then_fail):
            report = apply(self.paths)
        self.assertFalse(report.applied)
        self.assertEqual("old", self._read_config("claude")["model"])

    def test_a_setting_the_agent_saves_meanwhile_survives(self) -> None:
        self._write_config("claude", '{"model": "old"}')
        self._declare("claude", '{"model": "new"}')
        path = self.clis["claude"].config_path
        with another_program_saves(path, '{"model": "old", "theirs": 1}'):
            self.assertTrue(apply(self.paths).applied)
        self.assertEqual({"model": "new", "theirs": 1}, self._read_config("claude"))

    def test_a_file_that_never_stops_changing_is_reported_and_kept(self) -> None:
        self._write_config("claude", '{"model": "old"}')
        self._declare("claude", '{"model": "new"}')
        path = self.clis["claude"].config_path
        with another_program_saves(path, '{"model": "old", "theirs": COUNT}', every_time=True):
            report = apply(self.paths)
        self.assertIn("changed while Agentbot was updating it", report.failures[0])
        self.assertEqual({"model": "old", "theirs": 3}, self._read_config("claude"))

    def test_rollback_keeps_what_the_agent_saved_after_the_merge(self) -> None:
        for name in ("claude", "cursor"):
            self._write_config(name, '{"model": "old"}')
            self._declare(name, '{"model": "new"}')
        real = cli_config.write_text_atomic
        claude = self.clis["claude"].config_path

        def fail_on_cursor(path, text, **kwargs):
            if path == self.clis["cursor"].config_path:
                claude.write_text('{"model": "new", "theirs": 1}', encoding="utf-8")
                raise OSError("disk full")
            real(path, text, **kwargs)

        with patch.object(cli_config, "write_text_atomic", side_effect=fail_on_cursor):
            self.assertFalse(apply(self.paths).applied)
        self.assertEqual(1, self._read_config("claude")["theirs"])
        self.assertEqual("old", self._read_config("cursor")["model"])

    def test_credential_shaped_values_are_refused(self) -> None:
        """The desired-state files are committed, so a literal here would be a
        secret in version control."""
        self._declare("claude", '{"apiKey": "sk-live-abc123"}')

        desired, error = read_desired(self.paths.root, self.clis["claude"])

        self.assertEqual(desired, {})
        self.assertIsNotNone(error)
        self.assertIn("credential-shaped", error)

    def test_an_environment_variable_name_is_allowed(self) -> None:
        """Referencing where a secret lives is fine; carrying its value is not."""
        self._declare("claude", '{"apiKeyEnvVar": "ANTHROPIC_API_KEY"}')
        desired, error = read_desired(self.paths.root, self.clis["claude"])

        # The key still looks credential-shaped, so it is refused. Naming the
        # variable in an unambiguous key is the supported form.
        self.assertIsNotNone(error)

        self._declare("claude", '{"authSource": "ANTHROPIC_API_KEY"}')
        desired, error = read_desired(self.paths.root, self.clis["claude"])
        self.assertIsNone(error)
        self.assertEqual(desired, {"authSource": "ANTHROPIC_API_KEY"})

    def test_a_credential_key_is_refused_whatever_it_is_called(self) -> None:
        """Cursor keeps its credentials under `authInfo`, whose name matches
        none of the credential words and whose value is an object -- so the name
        heuristic failed both of its conditions and would have accepted it."""
        self._declare("cursor", '{"authInfo": {"accessToken": "sk-live-abc"}}')

        desired, error = read_desired(self.paths.root, self.clis["cursor"])

        self.assertEqual(desired, {})
        self.assertIsNotNone(error)
        self.assertIn("credential-shaped", error)

    def test_a_credential_nested_in_an_object_is_refused(self) -> None:
        """One level down is still version control."""
        self._declare("claude", '{"env": {"apiKey": "sk-live-abc123"}}')

        desired, error = read_desired(self.paths.root, self.clis["claude"])

        self.assertEqual(desired, {})
        self.assertIsNotNone(error)
        self.assertIn("env.apiKey", error)

    def test_naming_where_a_secret_lives_is_still_allowed(self) -> None:
        """The widened guard must not swallow the supported form. Exact names
        only: authSource is not authInfo."""
        self._declare("claude", '{"authSource": "ANTHROPIC_API_KEY"}')

        desired, error = read_desired(self.paths.root, self.clis["claude"])

        self.assertIsNone(error)
        self.assertEqual(desired, {"authSource": "ANTHROPIC_API_KEY"})

    def test_an_unparseable_config_is_reported_and_not_written(self) -> None:
        broken = '{"model": '
        self._write_config("claude", broken)
        self._declare("claude", '{"model": "new"}')

        report = apply(self.paths)

        self.assertTrue(report.failures)
        self.assertEqual(self.clis["claude"].config_path.read_text(encoding="utf-8"), broken)

    def test_one_bad_target_rolls_the_whole_run_back(self) -> None:
        """A half-applied run across three agents is worse than none: the
        operator would have to work out which two of three now disagree."""
        self._write_config("claude", '{"model": "old"}')
        self._declare("claude", '{"model": "new"}')
        # Codex config is a directory, so writing it raises after Claude wrote.
        self.clis["codex"].config_path.mkdir(parents=True)
        self._declare("codex", 'model = "new"\n')

        report = apply(self.paths)

        self.assertFalse(report.applied)
        self.assertTrue(report.rolled_back)
        self.assertEqual(self._read_config("claude")["model"], "old")

    def test_applying_twice_changes_nothing(self) -> None:
        self._write_config("claude", '{"theme": "dark"}')
        self._declare("claude", '{"model": "new"}')

        apply(self.paths)
        first = self.clis["claude"].config_path.read_text(encoding="utf-8")
        second_report = apply(self.paths)

        self.assertTrue(second_report.plans["claude"].is_noop)
        self.assertEqual(self.clis["claude"].config_path.read_text(encoding="utf-8"), first)

    def test_applying_backs_the_original_up(self) -> None:
        self._write_config("claude", '{"model": "old"}')
        self._declare("claude", '{"model": "new"}')

        apply(self.paths)

        backup = self.clis["claude"].config_path.with_name("settings.json.agentbot-backup")
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), {"model": "old"})

    def test_preview_writes_nothing(self) -> None:
        self._write_config("claude", '{"model": "old"}')
        self._declare("claude", '{"model": "new"}')

        report = preview(self.paths)

        self.assertTrue(report.has_work)
        self.assertEqual(self._read_config("claude")["model"], "old")

    def test_doctor_reports_one_row_per_cli(self) -> None:
        rows = doctor_cli_configs(self.paths)

        self.assertEqual(
            [row[0] for row in rows],
            ["antigravity config", "claude config", "codex config", "cursor config"],
        )

    def test_install_reports_a_merge_it_just_made_as_applied(self) -> None:
        """Break caught: install printed "1 to merge; run cli-config apply" after merging it."""
        from unittest.mock import patch

        from src import platform_surfaces

        self._write_config("codex", 'model = "old"\n')
        self._declare("codex", 'model = "new"\n')
        with (
            patch("src.codex_remote_control.ensure", return_value=("on", "ok")),
            patch("src.codex_remote_control.inspect", return_value=("on", "ok")),
        ):
            self.assertEqual(
                ("1 to merge; run `agentbot cli-config apply`", "check"),
                platform_surfaces._cli_config(self.paths, None, apply=False),
            )
            self.assertEqual(
                ("1 merged", "applied"), platform_surfaces._cli_config(self.paths, None, apply=True)
            )
            self.assertEqual(
                ("1 CLI(s) current", "ok"),
                platform_surfaces._cli_config(self.paths, None, apply=True),
            )


class ShippedDesiredStateTests(unittest.TestCase):
    """The desired-state files this repository ships, not fixtures."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_shipped_preferences_preserve_personal_settings_and_set_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = agentbot_paths(Path(directory))
            from dataclasses import replace

            paths = replace(paths, root=self.ROOT)
            for cli in managed_clis(paths):
                cli.config_path.parent.mkdir(parents=True, exist_ok=True)
            (paths.claude_home / "settings.json").write_text(
                json.dumps(
                    {
                        "skillOverrides": {"personal-skill": "off", "agent-memory": "off"},
                        "modelSettings": {"personal-model": {"effortLevel": "low"}},
                    }
                )
            )
            (paths.cursor_home / "cli-config.json").write_text(
                json.dumps(
                    {
                        "attribution": {"attributeCommitsToAgent": True, "operatorFlag": True},
                    }
                )
            )
            report = apply(paths)
            self.assertFalse(report.failures)
            claude = json.loads((paths.claude_home / "settings.json").read_text())
            self.assertEqual("off", claude["skillOverrides"]["personal-skill"])
            self.assertEqual("on", claude["skillOverrides"]["agent-memory"])
            self.assertEqual("on", claude["skillOverrides"]["brainstorming"])
            self.assertEqual("on", claude["skillOverrides"]["clean-user-facing-text"])
            self.assertEqual("user-invocable-only", claude["skillOverrides"]["co-council"])
            self.assertEqual("off", claude["skillOverrides"]["import-memory"])
            self.assertEqual({"effortLevel": "low"}, claude["modelSettings"]["personal-model"])
            cursor = json.loads((paths.cursor_home / "cli-config.json").read_text())
            self.assertEqual(
                {
                    "attributeCommitsToAgent": False,
                    "attributePRsToAgent": False,
                    "operatorFlag": True,
                },
                cursor["attribution"],
            )
            self.assertNotIn(
                "enableTelemetry",
                json.loads((paths.antigravity_home / "antigravity-cli/settings.json").read_text()),
            )
            self.assertNotIn(
                "personality", tomllib.loads((paths.codex_home / "config.toml").read_text())
            )

    def test_claude_skill_overrides_use_only_documented_states(self) -> None:
        """A typo in a state would silently leave the skill listed (2026-09-27 skill review)."""
        desired = json.loads((self.ROOT / "cli" / "claude.settings.json").read_text())
        overrides = desired["skillOverrides"]
        states = {"on", "name-only", "user-invocable-only", "off"}
        self.assertEqual({}, {k: v for k, v in overrides.items() if v not in states})
        self.assertEqual("on", overrides["agent-memory"])
        self.assertEqual("on", overrides["pipeline-triage"])
        self.assertEqual("on", overrides["ticket-brief"])
        self.assertEqual("on", overrides["shell-yaml-check"])
        self.assertEqual("on", overrides["deployment-review"])
        self.assertEqual("on", overrides["cloud-coach"])
        self.assertEqual("on", overrides["formatted-copy"])
        self.assertEqual("on", overrides["technical-research"])
        self.assertEqual("on", overrides["chat-handoff"])
        # Measured with /context on Claude Code 2.1.283: `plugin:skill` keys do
        # not reach plugins synced from claude.ai; only `anthropic-skills:` does.
        self.assertEqual(
            [], [k for k in overrides if ":" in k and not k.startswith("anthropic-skills:")]
        )


if __name__ == "__main__":
    unittest.main()
