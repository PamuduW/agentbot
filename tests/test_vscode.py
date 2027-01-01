"""VS Code host detection, extension planning, and JSONC settings merging."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

from src import vscode as vscode_module
from src.command_runner import CommandResult, CommandRunner
from src.ui.reports import print_vscode_report
from src.vscode import (
    VSCodeManifestError,
    apply_settings,
    desired_settings,
    install_extensions,
    installed_extensions,
    load_manifest,
    manifest_path,
    merge_settings_text,
    plan_extensions,
    plan_settings,
    preview,
    read_settings,
    render_manifest,
    seed_manifest,
    settings_source,
    strip_jsonc,
    windows_host,
    wsl_host,
)


class VSCodeHostTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _server_with_cli(self, *builds: str) -> Path:
        server = self.root / ".vscode-server"
        (server / "extensions").mkdir(parents=True)
        for build in builds:
            cli = server / "bin" / build / "bin" / "code-server"
            cli.parent.mkdir(parents=True)
            cli.write_text("#!/bin/sh\n", encoding="utf-8")
        return server

    def test_the_wsl_host_uses_its_own_cli_not_the_one_on_path(self) -> None:
        """`code` on PATH inside WSL is the Windows binary reached through
        interop. Driving the WSL host with it installs into the other host
        while reporting success for this one."""
        server = self._server_with_cli("abc123")

        host = wsl_host(self.root)

        self.assertEqual(host.cli, server / "bin/abc123/bin/code-server")
        self.assertEqual(host.settings_path, server / "data/Machine/settings.json")
        self.assertTrue(host.available)

    def test_the_wsl_host_picks_the_most_recent_server_build(self) -> None:
        """Server builds accumulate; the newest is the one in use."""
        server = self._server_with_cli("old", "new")
        older = server / "bin/old/bin/code-server"
        newer = server / "bin/new/bin/code-server"
        os.utime(older, (1_000, 1_000))
        os.utime(newer, (2_000, 2_000))

        self.assertEqual(wsl_host(self.root).cli, newer)

    def test_wsl_host_supports_the_cli_managed_server_layout(self):
        cli = self.root / ".vscode-server/cli/servers/Stable-build/server/bin/code-server"
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\n", encoding="utf-8")

        self.assertEqual(wsl_host(self.root).cli, cli)

    def test_a_remote_terminal_launcher_is_not_an_installer(self):
        server = self.root / ".vscode-server"
        cli = server / "bin/build/bin/remote-cli/code"
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\n", encoding="utf-8")

        self.assertIsNone(wsl_host(self.root).cli)

    def test_a_missing_wsl_server_is_unavailable_not_an_error(self) -> None:
        host = wsl_host(self.root)

        self.assertFalse(host.available)

    def test_several_windows_profiles_refuse_to_guess(self) -> None:
        """Writing into one of several Windows accounts on a coin flip is worse
        than reporting that the host cannot be resolved."""
        for user in ("alice", "bob"):
            (self.root / "Users" / user / "AppData/Roaming/Code/User").mkdir(parents=True)

        host = windows_host(self.root)

        self.assertIsNone(host.cli)
        self.assertIn("cannot choose one", host.detail)

    def test_no_windows_profile_is_a_reported_skip(self) -> None:
        host = windows_host(self.root)

        self.assertFalse(host.available)
        self.assertIn("no Windows VS Code profile", host.detail)

    def test_a_single_windows_profile_resolves_both_paths(self) -> None:
        user_dir = self.root / "Users/pamud/AppData/Roaming/Code/User"
        user_dir.mkdir(parents=True)
        extensions = self.root / "Users/pamud/.vscode/extensions"
        extensions.mkdir(parents=True)
        cli = self.root / "Program Files/Microsoft VS Code/bin/code"
        cli.parent.mkdir(parents=True)
        cli.write_text("", encoding="utf-8")

        host = windows_host(self.root)

        self.assertEqual(host.settings_path, user_dir / "settings.json")
        self.assertEqual(host.extensions_dir, extensions)
        self.assertEqual(host.cli, cli)
        self.assertTrue(host.available)

    def test_windows_user_install_uses_the_selected_profiles_cli(self) -> None:
        profile = self.root / "Users/alice"
        (profile / "AppData/Roaming/Code/User").mkdir(parents=True)
        cli = profile / "AppData/Local/Programs/Microsoft VS Code/bin/code"
        cli.parent.mkdir(parents=True)
        cli.write_text("", encoding="utf-8")
        other_cli = self.root / "Users/bob/AppData/Local/Programs/Microsoft VS Code/bin/code"
        other_cli.parent.mkdir(parents=True)
        other_cli.write_text("", encoding="utf-8")

        self.assertEqual(cli, windows_host(self.root).cli)


class ExtensionPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.extensions = self.root / "extensions"
        self.extensions.mkdir()

    def _host(self):
        return replace(wsl_host(self.root), extensions_dir=self.extensions)

    def _install(self, name: str) -> None:
        (self.extensions / name).mkdir()

    def test_identifiers_drop_versions_and_platform_suffixes(self) -> None:
        self._install("charliermarsh.ruff-2026.78.0-linux-x64")
        self._install("davidanson.vscode-markdownlint-0.62.1")
        (self.extensions / ".obsolete").write_text("{}", encoding="utf-8")

        self.assertEqual(
            installed_extensions(self._host()),
            ("charliermarsh.ruff", "davidanson.vscode-markdownlint"),
        )

    def test_an_extension_only_another_profile_has_is_missing(self) -> None:
        """Every profile's extensions share the folder; the list beside them is the default profile's."""
        for name in ("mine.one-1.0.0", "other.profile-1.0.0"):
            (self.extensions / name).mkdir()
        listed = [
            {"identifier": {"id": "Mine.One"}, "relativeLocation": "mine.one-1.0.0"},
            {"identifier": {"id": "its.gone"}, "relativeLocation": "its.gone-1.0.0"},
        ]
        inventory = self.extensions / "extensions.json"
        inventory.write_text(json.dumps(listed), encoding="utf-8")

        self.assertEqual(("mine.one",), installed_extensions(self._host()))
        self.assertEqual(
            ("its.gone", "other.profile"),
            plan_extensions(self._host(), ["Mine.One", "other.profile", "its.gone"]).missing,
        )
        inventory.write_text("[]", encoding="utf-8")
        self.assertEqual((), installed_extensions(self._host()))
        for unusable in ("{", "{}", '[{"identifier": 1}]', "[1]"):
            inventory.write_text(unusable, encoding="utf-8")
            self.assertEqual(("mine.one", "other.profile"), installed_extensions(self._host()))

    def test_an_unmanaged_extension_is_reported_never_removed(self) -> None:
        """Absence from the manifest is not a request to uninstall."""
        self._install("keepme.tool-1.0.0")

        plan = plan_extensions(self._host(), ["wanted.thing"])

        self.assertEqual(plan.missing, ("wanted.thing",))
        self.assertEqual(plan.unmanaged, ("keepme.tool",))

    def test_an_installed_desired_extension_is_not_reinstalled(self) -> None:
        self._install("keepme.tool-1.0.0")

        plan = plan_extensions(self._host(), ["keepme.tool"])

        self.assertTrue(plan.is_noop)

    def test_an_unavailable_host_is_a_skip_not_a_failure(self) -> None:
        plan = plan_extensions(wsl_host(self.root), ["wanted.thing"])

        self.assertIsNotNone(plan.skipped)
        self.assertEqual(plan.missing, ())


class SettingsMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.settings = Path(temporary.name) / "settings.json"

    def test_comments_and_trailing_commas_parse(self) -> None:
        self.settings.write_text(
            '{\n  // a line comment\n  "editor.fontSize": 13, /* inline */\n'
            '  "files.autoSave": "off",\n}\n',
            encoding="utf-8",
        )

        parsed, error = read_settings(self.settings)

        self.assertIsNone(error)
        self.assertEqual(parsed, {"editor.fontSize": 13, "files.autoSave": "off"})

    def test_a_url_inside_a_string_is_not_a_comment(self) -> None:
        """`//` inside a string starts no comment. Treating it as one truncates
        the value and makes the rest of the file unparseable."""
        text = '{"a": "https://example.com/x", "b": 1}'

        self.assertEqual(
            json.loads(strip_jsonc(text)),
            {"a": "https://example.com/x", "b": 1},
        )

    def test_merging_preserves_comments_and_unrelated_keys(self) -> None:
        """The reason the merge edits text rather than re-serialising a parsed
        object: re-serialising deletes every comment the operator wrote."""
        original = '{\n  // keep me\n  "editor.fontSize": 13,\n  "other": true\n}\n'

        merged = merge_settings_text(original, {"editor.fontSize": 15})

        self.assertIn("// keep me", merged)
        self.assertIn('"other": true', merged)
        self.assertEqual(json.loads(strip_jsonc(merged))["editor.fontSize"], 15)

    def test_a_key_that_is_absent_is_appended(self) -> None:
        merged = merge_settings_text('{\n  "a": 1\n}\n', {"b": "two"})

        self.assertEqual(json.loads(strip_jsonc(merged)), {"a": 1, "b": "two"})

    def test_an_appended_object_is_indented_under_its_key(self) -> None:
        """Appending has the same column-zero problem replacing had: a nested
        body rendered from the margin leaves braces hanging in the file."""
        merged = merge_settings_text('{\n  "a": 1\n}\n', {"nested": {"b": 2}})

        self.assertEqual(merged, '{\n  "a": 1,\n  "nested": {\n    "b": 2\n  }\n}\n')

    def test_merging_into_an_empty_object_stays_valid(self) -> None:
        merged = merge_settings_text("{}", {"a": 1})

        self.assertEqual(json.loads(strip_jsonc(merged)), {"a": 1})

    def test_an_object_value_is_replaced_whole(self) -> None:
        original = '{\n  "nested": {"keep": 1, "drop": 2},\n  "after": true\n}\n'

        merged = merge_settings_text(original, {"nested": {"only": 3}})

        parsed = json.loads(strip_jsonc(merged))
        self.assertEqual(parsed["nested"], {"only": 3})
        self.assertIs(parsed["after"], True)

    def test_an_unchanged_object_value_is_not_rewritten(self) -> None:
        """Declaring a value the file already has must cost nothing.

        An object value is replaced whole, so re-rendering one deletes any
        comment inside it. Changing a single unrelated scalar used to re-render
        every declared key, which stripped comments from blocks the operator
        never touched.
        """
        original = '{\n  "[python]": {\n    // ruff owns this\n    "editor.tabSize": 4\n  },\n  "editor.fontSize": 13\n}\n'

        merged = merge_settings_text(
            original, {"[python]": {"editor.tabSize": 4}, "editor.fontSize": 15}
        )

        self.assertIn("// ruff owns this", merged)
        self.assertIn('{\n    // ruff owns this\n    "editor.tabSize": 4\n  }', merged)
        self.assertEqual(json.loads(strip_jsonc(merged))["editor.fontSize"], 15)

    def test_a_replaced_object_is_indented_for_its_position(self) -> None:
        """json.dumps indents from column zero; the value sits one level in."""
        original = '{\n  "nested": {"a": 1}\n}\n'

        merged = merge_settings_text(original, {"nested": {"b": 2}})

        self.assertIn('  "nested": {\n    "b": 2\n  }\n', merged)

    def test_replacing_a_value_keeps_its_trailing_comment_and_newline(self) -> None:
        """The value's span ends at the value, not at the next structural
        character: everything between was the operator's, not ours."""
        merged = merge_settings_text('{\n  "a": 1 // keep this note\n}\n', {"a": 2})

        self.assertEqual(merged, '{\n  "a": 2 // keep this note\n}\n')

    def test_a_nested_key_of_the_same_name_is_left_alone(self) -> None:
        """Depth matters: replacing the inner "a" would corrupt an unrelated
        block and leave the top-level setting untouched."""
        original = '{\n  "outer": {"a": 1},\n  "a": 2\n}\n'

        merged = merge_settings_text(original, {"a": 99})

        self.assertEqual(json.loads(strip_jsonc(merged)), {"outer": {"a": 1}, "a": 99})

    def test_a_key_named_inside_a_comment_is_not_matched(self) -> None:
        original = '{\n  // "a": 1 is what we used to do\n  "a": 2\n}\n'

        merged = merge_settings_text(original, {"a": 3})

        self.assertEqual(json.loads(strip_jsonc(merged)), {"a": 3})
        self.assertIn("is what we used to do", merged)

    def test_an_existing_trailing_comma_does_not_become_two(self) -> None:
        """A trailing comma before the closing brace is legal JSONC and common
        in hand-written settings. A second one is legal nowhere -- this broke
        every real settings file that had one."""
        original = '{\n  "a": 1,\n}\n'

        merged = merge_settings_text(original, {"b": 2})

        self.assertNotIn(",,", merged)
        self.assertEqual(json.loads(strip_jsonc(merged)), {"a": 1, "b": 2})

    def test_a_comment_after_the_last_setting_does_not_swallow_the_comma(self) -> None:
        for text, kept in (
            ('{\n  "a": 1 // note\n}\n', "// note"),
            ('{\n  "a": 1, // note\n}\n', "// note"),
            ('{\n  "a": 1\n  // "b": 3,\n}\n', '// "b": 3,'),
            ('{\n  "a": 1 /* } */\n}\n', "/* } */"),
            ('{"a": 1}\n// the end }\n', "// the end }"),
            ("// nothing set {yet}\n", "// nothing set {yet}"),
        ):
            with self.subTest(text=text):
                self.settings.write_text(text, encoding="utf-8")
                before, _error = read_settings(self.settings)

                apply_settings(self.settings, {"new": 2})

                self.assertEqual(({**before, "new": 2}, None), read_settings(self.settings))
                self.assertIn(kept, self.settings.read_text(encoding="utf-8"))

    def test_a_comma_before_a_brace_inside_a_string_is_kept(self) -> None:
        self.settings.write_text('{"glob": "**/{a,}", "list": [1,],}', encoding="utf-8")
        self.assertEqual({"glob": "**/{a,}", "list": [1]}, read_settings(self.settings)[0])

    def test_the_last_of_two_entries_for_a_key_is_the_one_replaced(self) -> None:
        self.settings.write_text('{"a": 1, "a": 2}', encoding="utf-8")
        apply_settings(self.settings, {"a": 3})
        self.assertEqual({"a": 3}, read_settings(self.settings)[0])

    def test_a_file_that_is_not_utf8_is_reported_and_left_alone(self) -> None:
        broken = b'{"a": "\xff"}'
        self.settings.write_bytes(broken)
        self.assertIn("cannot read", plan_settings(self.settings, {"b": 1}).unreadable or "")
        self.assertEqual(broken, self.settings.read_bytes())

    def test_appending_matches_the_file_s_line_endings(self) -> None:
        """Settings written on the Windows side are CRLF; appending LF would
        leave one mixed line in a file the operator maintains by hand."""
        original = '{\r\n  "a": 1\r\n}\r\n'

        merged = merge_settings_text(original, {"b": 2})

        self.assertNotIn('\n  "b"', merged.replace("\r\n", "\r"))
        self.assertEqual(json.loads(strip_jsonc(merged)), {"a": 1, "b": 2})

    def test_the_plan_separates_additions_from_changes(self) -> None:
        self.settings.write_text('{"same": 1, "differs": 2}', encoding="utf-8")

        plan = plan_settings(self.settings, {"same": 1, "differs": 3, "new": 4})

        self.assertEqual(plan.additions, {"new": 4})
        self.assertEqual(plan.changes, {"differs": (2, 3)})

    def test_an_unparseable_file_is_never_written(self) -> None:
        """A file we cannot read is a file we must not replace."""
        broken = '{"a": '
        self.settings.write_text(broken, encoding="utf-8")

        plan = apply_settings(self.settings, {"a": 1})

        self.assertIsNotNone(plan.unreadable)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), broken)

    def test_applying_backs_up_the_original(self) -> None:
        self.settings.write_text('{"a": 1}\n', encoding="utf-8")

        apply_settings(self.settings, {"a": 2})

        backup = self.settings.with_name(self.settings.name + ".agentbot-backup")
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), {"a": 1})

    def test_applying_is_idempotent_and_keeps_comments(self) -> None:
        self.settings.write_text('{\n  // hi\n  "a": 1\n}\n', encoding="utf-8")

        self.assertTrue(apply_settings(self.settings, {"a": 1}).is_noop)
        apply_settings(self.settings, {"a": 2})
        after_first = self.settings.read_text(encoding="utf-8")

        self.assertTrue(apply_settings(self.settings, {"a": 2}).is_noop)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), after_first)
        self.assertIn("// hi", after_first)


class MacHostTests(unittest.TestCase):
    INSIDE = "Visual Studio Code.app/Contents/Resources/app/bin/code"

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.applications = self.root / "Applications"
        for patcher in (
            mock.patch.object(vscode_module, "on_mac", return_value=True),
            mock.patch.object(vscode_module, "windows_host", side_effect=AssertionError("probed Windows")),
            mock.patch.object(vscode_module, "wsl_host", side_effect=AssertionError("probed WSL")),
            mock.patch.object(vscode_module, "MAC_APPLICATIONS", self.applications),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _app(self, folder: Path) -> Path:
        cli = folder / self.INSIDE
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\n", encoding="utf-8")
        return cli

    def test_the_only_host_is_the_mac(self) -> None:
        self.assertEqual(["mac"], list(vscode_module.resolve_hosts(self.home)))

    def test_the_cli_comes_from_the_app_and_a_personal_copy_wins(self) -> None:
        self.assertIsNone(vscode_module.mac_host(self.home, self.applications).cli)
        shared = self._app(self.applications)
        self.assertEqual(shared, vscode_module.mac_host(self.home, self.applications).cli)
        personal = self._app(self.home / "Applications")
        self.assertEqual(personal, vscode_module.mac_host(self.home, self.applications).cli)

    def test_a_mac_without_the_editor_is_skipped_and_nothing_is_written(self) -> None:
        from src.platform_surfaces import surface_outcome
        from tests.support import agentbot_paths

        manifest_path(self.root).write_text("version: 1\nextensions:\n  mac:\n  - some.thing\n")
        paths = agentbot_paths(self.root)
        for apply in (False, True):
            with mock.patch.object(Path, "home", return_value=self.home):
                outcome = surface_outcome("vscode", "VS Code", paths, mock.Mock(), apply=apply)
            self.assertEqual(("VS Code is not on this machine", "skipped"), (outcome.detail, outcome.result))
        self.assertFalse(self.home.exists())

    def test_apply_keeps_personal_settings_and_a_second_run_changes_nothing(self) -> None:
        cli = self._app(self.home / "Applications")
        extensions = self.home / ".vscode/extensions"
        extensions.mkdir(parents=True)
        settings = self.home / "Library/Application Support/Code/User/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{\n  // mine\n  "mine": 1\n}\n', encoding="utf-8")
        manifest_path(self.root).write_text("version: 1\nextensions:\n  mac:\n  - some.thing\n")
        source = settings_source(self.root, "universal")
        source.parent.mkdir(parents=True)
        source.write_text('{"shared": 1}', encoding="utf-8")
        settings_source(self.root, "windows").write_text('{"windows.only": 1}', encoding="utf-8")
        calls = []

        class Runner(CommandRunner):
            def run(self, argv, **_kwargs):
                calls.append(list(argv))
                (extensions / "some.thing-1.0.0").mkdir()
                return CommandResult(0)

        self.assertEqual((), vscode_module.apply(self.home, self.root, Runner()).failures)
        text = settings.read_text(encoding="utf-8")
        self.assertIn("// mine", text)
        self.assertEqual({"mine": 1, "shared": 1}, read_settings(settings)[0])
        self.assertEqual(
            [[str(cli), "--extensions-dir", str(extensions), "--install-extension", "some.thing", "--force"]],
            calls,
        )
        self.assertFalse(vscode_module.apply(self.home, self.root, Runner()).has_work)
        self.assertEqual(text, settings.read_text(encoding="utf-8"))
        self.assertEqual(1, len(calls))

    def _declare(self, settings: str = '{"shared": 1}') -> Path:
        manifest_path(self.root).write_text("version: 1\nextensions:\n  mac:\n  - some.thing\n")
        source = settings_source(self.root, "universal")
        source.parent.mkdir(parents=True)
        source.write_text(settings, encoding="utf-8")
        return self.home / "Library/Application Support/Code/User/settings.json"

    def _files(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.home)): path.read_bytes()
            for path in self.home.rglob("*")
            if path.is_file()
        }

    def test_an_app_that_was_never_opened_is_set_up(self) -> None:
        self._app(self.applications)
        settings = self._declare()
        extensions = self.home / ".vscode/extensions"
        report = vscode_module.preview(self.home, self.root)
        self.assertEqual(("some.thing",), report.extensions["mac"].missing)
        self.assertEqual({"shared": 1}, report.settings["mac"].additions)
        self.assertFalse(self.home.exists())

        class Runner(CommandRunner):
            def run(self, argv, **_kwargs):
                (extensions / "some.thing-1.0.0").mkdir(parents=True)
                return CommandResult(0)

        self.assertEqual((), vscode_module.apply(self.home, self.root, Runner()).failures)
        self.assertEqual({"shared": 1}, read_settings(settings)[0])
        self.assertFalse(vscode_module.preview(self.home, self.root).has_work)

    def test_other_profiles_are_never_changed(self) -> None:
        self._app(self.applications)
        settings = self._declare()
        (self.home / ".vscode/extensions/some.thing-1.0.0").mkdir(parents=True)
        for profile in ("-1a2b3c", "4d5e6f"):
            folder = settings.parent / "profiles" / profile
            folder.mkdir(parents=True)
            (folder / "settings.json").write_text('{"shared": 9}', encoding="utf-8")
            (folder / "extensions.json").write_text("[]", encoding="utf-8")
        before = self._files()

        vscode_module.apply(self.home, self.root, CommandRunner())

        after = self._files()
        self.assertEqual({"shared": 1}, json.loads(after.pop(str(settings.relative_to(self.home)))))
        self.assertEqual(before, after)

    def test_repeated_previews_write_nothing(self) -> None:
        self._app(self.applications)
        settings = self._declare()
        (self.home / ".vscode/extensions").mkdir(parents=True)
        settings.parent.mkdir(parents=True)
        settings.write_text('{\n  "shared": 2, // mine\n}\n', encoding="utf-8")
        before = self._files()
        reports = [vscode_module.preview(self.home, self.root) for _ in range(2)]
        self.assertEqual(reports[0], reports[1])
        self.assertEqual({"shared": (2, 1)}, reports[0].settings["mac"].changes)
        self.assertEqual(before, self._files())

    def test_a_failed_write_is_reported_and_the_rest_goes_on(self) -> None:
        self._app(self.applications)
        settings = self._declare()
        extensions = self.home / ".vscode/extensions"
        extensions.mkdir(parents=True)
        settings.parent.mkdir(parents=True)
        original = '{\n  // mine\n  "mine": 1\n}\n'
        settings.write_text(original, encoding="utf-8")

        class Runner(CommandRunner):
            def run(self, argv, **_kwargs):
                (extensions / "some.thing-1.0.0").mkdir(exist_ok=True)
                return CommandResult(0)

        with mock.patch("src.atomic_io.os.replace", side_effect=OSError(28, "No space left on device")):
            report = vscode_module.apply(self.home, self.root, Runner())
        self.assertEqual(1, len(report.failures))
        self.assertIn("No space left on device", report.failures[0])
        self.assertEqual({"some.thing": "installed"}, report.installed["mac"])
        self.assertEqual(original, settings.read_text(encoding="utf-8"))
        backup = "settings.json.agentbot-backup"
        self.assertEqual({"settings.json", backup}, {path.name for path in settings.parent.iterdir()})

        # The next run finishes, and the copy it leaves puts everything back.
        self.assertEqual((), vscode_module.apply(self.home, self.root, Runner()).failures)
        self.assertEqual({"mine": 1, "shared": 1}, read_settings(settings)[0])
        (settings.parent / backup).replace(settings)
        self.assertEqual(original, settings.read_text(encoding="utf-8"))

    def test_the_report_says_what_was_done_not_what_is_left(self) -> None:
        self._app(self.applications)
        self._declare()
        (self.home / ".vscode/extensions/some.thing-1.0.0").mkdir(parents=True)
        for run, said, attention in (
            (lambda: vscode_module.preview(self.home, self.root), "1 to add, 0 to change", True),
            (lambda: vscode_module.apply(self.home, self.root, CommandRunner()), "1 added, 0 changed", False),
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                print_vscode_report(run())
            self.assertIn(said, output.getvalue())
            self.assertEqual(attention, "need attention" in output.getvalue())

    def test_settings_kept_behind_a_link_are_reported_not_replaced(self) -> None:
        self._app(self.applications)
        settings = self._declare()
        (self.home / ".vscode/extensions/some.thing-1.0.0").mkdir(parents=True)
        settings.parent.mkdir(parents=True)
        own = self.home / "my-settings.json"
        own.write_text('{"mine": 1}', encoding="utf-8")
        settings.symlink_to(own)
        report = vscode_module.apply(self.home, self.root, CommandRunner())
        self.assertIn("symlink", report.failures[0])
        self.assertTrue(settings.is_symlink())
        self.assertEqual('{"mine": 1}', own.read_text(encoding="utf-8"))

    def test_seeding_records_the_mac_and_keeps_the_other_lists(self) -> None:
        (self.home / ".vscode/extensions/found.here-1.0.0").mkdir(parents=True)
        manifest_path(self.root).write_text("version: 1\nextensions:\n  windows:\n  - win.one\n")
        vscode_module.seed_manifest(manifest_path(self.root), vscode_module.resolve_hosts(self.home))
        manifest = load_manifest(manifest_path(self.root))
        self.assertEqual({"mac": ("found.here",), "windows": ("win.one",)}, manifest.extensions)

    def test_the_shipped_list_has_nothing_that_needs_wsl(self) -> None:
        shipped = load_manifest(manifest_path(Path(__file__).resolve().parents[1])).extensions_for("mac")
        self.assertTrue(shipped)
        self.assertNotIn("ms-vscode-remote.remote-wsl", shipped)
        # The pack installs the WSL extension with the others.
        self.assertNotIn("ms-vscode-remote.vscode-remote-extensionpack", shipped)


class DoctorTests(unittest.TestCase):
    def test_extension_failures_are_not_reported_as_a_host_count(self) -> None:
        from src.platform_surfaces import surface_outcome
        from tests.support import agentbot_paths

        report = vscode_module.VSCodeReport(
            installed={"windows": {"one.extension": "install failed", "two.extension": "install failed"}}
        )
        with mock.patch.object(vscode_module, "apply", return_value=report):
            outcome = surface_outcome(
                "vscode", "VS Code", agentbot_paths(self.root), mock.Mock(), apply=True
            )
        self.assertEqual("check", outcome.result)
        self.assertEqual("2 issue(s) need attention", outcome.detail)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_nothing_declared_costs_no_host_resolution(self) -> None:
        """Doctor runs up to three times in one full-update, and resolving the
        Windows host probes /mnt/c, which is slow. A check that cannot report
        anything must not pay for the mount.

        Asserted through the call, not a stopwatch: timing assertions are flaky,
        and what matters is that the expensive path is not entered.
        """
        calls = []
        original = vscode_module.resolve_hosts
        vscode_module.resolve_hosts = lambda *args, **kwargs: (
            calls.append(1) or original(*args, **kwargs)
        )
        self.addCleanup(setattr, vscode_module, "resolve_hosts", original)

        self.assertEqual(vscode_module.doctor_vscode(Path.home(), self.root), [])
        self.assertEqual(calls, [])

    def test_a_declared_manifest_is_still_checked(self) -> None:
        """The short-circuit must not silence a checkout that declares state."""
        manifest_path(self.root).write_text(
            "version: 1\nextensions:\n  wsl:\n  - some.thing\n", encoding="utf-8"
        )

        rows = vscode_module.doctor_vscode(Path.home(), self.root)

        self.assertTrue(rows)


class ManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_a_missing_manifest_is_empty_not_an_error(self) -> None:
        """Nothing selected yet is a normal state, not a broken install."""
        manifest = load_manifest(manifest_path(self.root))

        self.assertFalse(any(manifest.extensions.values()))
        self.assertEqual(manifest.extensions_for("wsl"), ())

    def test_an_unsupported_version_is_refused(self) -> None:
        manifest_path(self.root).write_text("version: 99\n", encoding="utf-8")

        with self.assertRaises(VSCodeManifestError):
            load_manifest(manifest_path(self.root))

    def test_a_malformed_extensions_list_is_refused(self) -> None:
        manifest_path(self.root).write_text(
            "version: 1\nextensions:\n  wsl: not-a-list\n", encoding="utf-8"
        )

        with self.assertRaises(VSCodeManifestError):
            load_manifest(manifest_path(self.root))

    def test_hosts_keep_separate_lists(self) -> None:
        """An extension installed in WSL is not evidence about Windows."""
        manifest_path(self.root).write_text(
            "version: 1\nextensions:\n  wsl: [a.one]\n  windows: [b.two]\n",
            encoding="utf-8",
        )

        manifest = load_manifest(manifest_path(self.root))

        self.assertEqual(manifest.extensions_for("wsl"), ("a.one",))
        self.assertEqual(manifest.extensions_for("windows"), ("b.two",))

    def test_seeding_records_installed_extensions_and_round_trips(self) -> None:
        extensions = self.root / "wsl-extensions"
        extensions.mkdir()
        (extensions / "a.one-1.0.0").mkdir()
        host = replace(wsl_host(self.root), extensions_dir=extensions)

        seeded = seed_manifest(manifest_path(self.root), {"wsl": host})

        self.assertEqual(seeded.extensions_for("wsl"), ("a.one",))
        self.assertEqual(load_manifest(manifest_path(self.root)).extensions_for("wsl"), ("a.one",))

    def test_seeding_never_records_settings(self) -> None:
        """Copying a settings file wholesale would claim ownership of every key
        in it, and explicit ownership is the point of the manifest."""
        extensions = self.root / "wsl-extensions"
        extensions.mkdir()
        host = replace(wsl_host(self.root), extensions_dir=extensions)

        seeded = seed_manifest(manifest_path(self.root), {"wsl": host})

        self.assertNotIn("settings", render_manifest(seeded))

    def test_seeding_skips_a_host_that_is_not_there(self) -> None:
        seeded = seed_manifest(manifest_path(self.root), {"wsl": wsl_host(self.root)})

        self.assertEqual(seeded.extensions_for("wsl"), ())


class WindowsInstallCommandTests(unittest.TestCase):
    def test_native_command_bypasses_wsl_launcher_and_pins_the_extensions_directory(self):
        from unittest import mock

        from src.command_runner import CommandResult

        host = replace(wsl_host(Path("/home/alice")), name="windows", cli=Path("/mnt/c/Code/bin/code"))
        runner = mock.Mock()
        runner.run.side_effect = [
            CommandResult(0, stdout="C:\\Code\\bin\\code.cmd\n"),
            CommandResult(0, stdout="C:\\Users\\O'Brien\\.vscode\\extensions\n"),
        ]

        command, error = vscode_module._windows_install_command(host, ("a.one", "b.two"), runner)

        self.assertEqual(error, "")
        self.assertEqual(command[:4], ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"])
        script = command[4]
        self.assertIn("& 'C:\\Code\\bin\\code.cmd'", script)
        self.assertIn("'--extensions-dir' 'C:\\Users\\O''Brien\\.vscode\\extensions'", script)
        self.assertIn("'--install-extension' 'a.one' '--install-extension' 'b.two' '--force'", script)
        self.assertIn("exit $LASTEXITCODE", script)
        self.assertEqual(runner.run.call_args_list[0].args[0], ["wslpath", "-w", "/mnt/c/Code/bin/code.cmd"])

    def test_failed_path_conversion_does_not_fall_back_to_the_wsl_launcher(self):
        from unittest import mock

        from src.command_runner import CommandResult

        host = replace(wsl_host(Path("/home/alice")), name="windows", cli=Path("/mnt/c/Code/bin/code"))
        runner = mock.Mock()
        runner.run.return_value = CommandResult(1, stderr="conversion failed")

        command, error = vscode_module._windows_install_command(host, ("a.one",), runner)

        self.assertEqual(command, [])
        self.assertIn("conversion failed", error)


class InstallExecutionTests(unittest.TestCase):
    def test_wsl_success_without_installed_files_is_reported_and_stops_that_host(self):
        from unittest import mock

        from src.command_runner import CommandResult

        runner = mock.Mock()
        runner.run.return_value = CommandResult(
            0, stdout="Command is only available in WSL or inside a Visual Studio Code terminal."
        )
        with redirect_stdout(io.StringIO()):
            results = install_extensions(
                self._host(self.root / "code"),
                ("a.one", "b.two", *(f"p.ext{i}" for i in range(7))),
                runner,
            )

        self.assertIn("not found", results["a.one"])
        self.assertIn("Command is only available", results["a.one"])
        self.assertIn("not found", results["b.two"])
        self.assertIn("not attempted", results["p.ext6"])
        self.assertEqual(runner.run.call_count, 1)

    def test_windows_bridge_failure_stops_before_attempting_installation(self):
        from unittest import mock

        runner = mock.Mock()
        host = replace(self._host(self.root / "code"), name="windows")
        with mock.patch(
            "src.vscode._windows_install_command", return_value=([], "cannot resolve Windows path")
        ), redirect_stdout(io.StringIO()):
            results = install_extensions(host, ("a.one", "b.two"), runner)

        runner.run.assert_not_called()
        self.assertEqual(results, dict.fromkeys(("a.one", "b.two"), "cannot resolve Windows path"))

    def test_extensions_share_bounded_cli_invocations(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        for name in ("windows", "wsl"):
            with self.subTest(host=name):
                host = replace(
                    self._host(self.root / name / "code"),
                    name=name,
                    extensions_dir=self.root / name / "extensions",
                )
                host.extensions_dir.mkdir(parents=True)
                identifiers = tuple(f"publisher.extension{i}" for i in range(9))
                output = io.StringIO()

                def run(argv, *, name=name, output=output, host=host, **kwargs):
                    self.assertIn(f"VS Code {name} [", output.getvalue())
                    requested = [
                        argv[i + 1] for i, flag in enumerate(argv) if flag == "--install-extension"
                    ]
                    self.assertLessEqual(len(requested), 8)
                    self.assertEqual(kwargs["timeout_seconds"], 300.0 * len(requested))
                    for identifier in requested:
                        (host.extensions_dir / f"{identifier}-1.0.0").mkdir()
                    return CommandResult(0)

                runner = mock.Mock()
                runner.run.side_effect = run
                with redirect_stdout(output):
                    results = install_extensions(host, identifiers, runner)

                self.assertEqual(runner.run.call_count, 2)
                self.assertEqual(results, dict.fromkeys(identifiers, "installed"))
                first = runner.run.call_args_list[0].args[0]
                self.assertEqual(first[0], str(host.cli))
                self.assertEqual(first[-1], "--force")
                self.assertEqual(first.count("--install-extension"), 8)

    def test_batch_checks_each_extension_after_partial_failure(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        for name in ("windows", "wsl"):
            with self.subTest(host=name):
                host = replace(
                    self._host(self.root / name / "code"),
                    name=name,
                    extensions_dir=self.root / name / "extensions",
                )
                host.extensions_dir.mkdir(parents=True)

                def run(*args, host=host, **kwargs):
                    (host.extensions_dir / "a.one-1.0.0").mkdir(exist_ok=True)
                    return CommandResult(1, stderr="download failed")

                runner = mock.Mock()
                runner.run.side_effect = run
                with redirect_stdout(io.StringIO()):
                    results = install_extensions(host, ("a.one", "b.two"), runner)

                self.assertEqual(results["a.one"], "installed")
                self.assertEqual(runner.run.call_count, 1)
                self.assertIn("download failed", results["b.two"])

    def test_batch_does_not_trust_success_without_installed_extensions(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        for name in ("windows", "wsl"):
            with self.subTest(host=name):
                runner = mock.Mock()
                runner.run.return_value = CommandResult(0, stdout="Opening remote window instead")
                host = replace(
                    self._host(self.root / name / "code"),
                    name=name,
                    extensions_dir=self.root / name / "extensions",
                )
                identifiers = tuple(f"publisher.extension{i}" for i in range(9))
                output = io.StringIO()
                with redirect_stdout(output):
                    results = install_extensions(host, identifiers, runner)

                self.assertIn("not found", results[identifiers[0]])
                self.assertIn("Opening remote window instead", results[identifiers[0]])
                self.assertIn(str(host.extensions_dir), output.getvalue())
                self.assertIn("not attempted", results[identifiers[-1]])
                self.assertEqual(runner.run.call_count, 1)

    def test_batch_progress_keeps_extension_names_out_of_the_spinner(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        for name in ("windows", "wsl"):
            with self.subTest(host=name):
                runner = mock.Mock()
                runner.run.return_value = CommandResult(0)
                host = replace(
                    self._host(self.root / name / "code"),
                    name=name,
                    extensions_dir=self.root / name / "extensions",
                )
                with mock.patch("src.ui.install_log.log_line") as log:
                    install_extensions(host, ("long-publisher.long-extension",), runner)

                steps = [call.args[1] for call in log.call_args_list if call.args[0] == "STEP"]
                self.assertEqual(steps, [f"VS Code {name} [1-1/1]: installing 1 extension(s)"])

    def test_timeout_preserves_completed_installs_and_stops_later_batches(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        for name in ("windows", "wsl"):
            with self.subTest(host=name):
                host = replace(
                    self._host(self.root / name / "code"),
                    name=name,
                    extensions_dir=self.root / name / "extensions",
                )
                host.extensions_dir.mkdir(parents=True)
                identifiers = tuple(f"publisher.extension{i}" for i in range(9))

                def run(*args, host=host, identifiers=identifiers, **kwargs):
                    (host.extensions_dir / f"{identifiers[0]}-1.0.0").mkdir()
                    return CommandResult(124, timed_out=True)

                runner = mock.Mock()
                runner.run.side_effect = run
                with redirect_stdout(io.StringIO()):
                    results = install_extensions(host, identifiers, runner)

                self.assertEqual(runner.run.call_count, 1)
                self.assertEqual(results[identifiers[0]], "installed")
                self.assertIn("timed out", results[identifiers[1]])
                self.assertIn("not attempted", results[identifiers[-1]])

    def test_progress_names_the_extension_before_running_its_command(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        output = io.StringIO()

        def run(*args, **kwargs):
            self.assertIn("Requested WSL extensions: a.one", output.getvalue())
            self.assertIn("wsl [1-1/1]: installing 1 extension(s)", output.getvalue())
            host.extensions_dir.mkdir(parents=True)
            (host.extensions_dir / "a.one-1.0.0").mkdir()
            return CommandResult(0)

        runner = mock.Mock()
        runner.run.side_effect = run
        host = self._host(self.root / "code")
        with redirect_stdout(output):
            install_extensions(host, ("a.one",), runner)

    def test_a_timeout_stops_the_remaining_installs_on_that_host(self) -> None:
        from unittest import mock

        from src.command_runner import CommandResult

        runner = mock.Mock()
        runner.run.return_value = CommandResult(124, timed_out=True)
        with redirect_stdout(io.StringIO()):
            result = install_extensions(
                self._host(self.root / "code"),
                ("a.one", "b.two", *(f"p.ext{i}" for i in range(7))),
                runner,
            )

        self.assertEqual(1, runner.run.call_count)
        self.assertIn("timed out", result["a.one"])
        self.assertIn("timed out", result["b.two"])
        self.assertIn("not attempted", result["p.ext6"])

    class _Runner:
        def __init__(self, returncode: int = 0) -> None:
            self.calls: list[list[str]] = []
            self._returncode = returncode

        def run(self, argv, **kwargs):
            self.calls.append(list(argv))
            if self._returncode == 0:
                extensions_dir = Path(argv[argv.index("--extensions-dir") + 1])
                for index, argument in enumerate(argv):
                    if argument == "--install-extension":
                        identifier = argv[index + 1]
                        (extensions_dir / f"{identifier}-1.0.0").mkdir(parents=True, exist_ok=True)

            class _Result:
                returncode = self._returncode
                timed_out = False

                def detail(self, max_length: int = 240) -> str:
                    return "boom"

            return _Result()

    def setUp(self) -> None:
        from unittest import mock

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

        def command(host, identifiers, runner):
            argv = [str(host.cli)]
            for identifier in identifiers:
                argv.extend(("--install-extension", identifier))
            return [*argv, "--force"], ""

        bridge = mock.patch("src.vscode._windows_install_command", side_effect=command)
        bridge.start()
        self.addCleanup(bridge.stop)

    def _host(self, cli: Path | None):
        return replace(wsl_host(self.root), cli=cli)

    def test_each_extension_is_installed_through_that_host_s_cli(self) -> None:
        cli = self.root / "remote-cli-code"
        runner = self._Runner()

        results = install_extensions(self._host(cli), ("a.one", "b.two"), runner)

        self.assertEqual([call[0] for call in runner.calls], [str(cli)])
        self.assertIn("a.one", runner.calls[0])
        self.assertIn("b.two", runner.calls[0])
        self.assertIn(str(self._host(cli).extensions_dir), runner.calls[0])
        self.assertEqual(results, {"a.one": "installed", "b.two": "installed"})

    def test_a_host_without_a_cli_reports_rather_than_running_anything(self) -> None:
        runner = self._Runner()

        results = install_extensions(self._host(None), ("a.one",), runner)

        self.assertEqual(runner.calls, [])
        self.assertEqual(results, {"a.one": "no CLI for this host"})

    def test_a_failed_install_is_reported_against_that_extension(self) -> None:
        runner = self._Runner(returncode=1)

        results = install_extensions(self._host(self.root / "code"), ("a.one",), runner)

        self.assertEqual(results, {"a.one": "boom"})


class UniversalSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        # These hosts are WSL's. MacHostTests has the one a Mac gets.
        patcher = mock.patch.object(vscode_module, "on_mac", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.mount = self.root / "mnt"
        (self.home / ".vscode-server/data/Machine").mkdir(parents=True)
        (self.home / ".vscode-server/extensions").mkdir(parents=True)
        windows_user = self.mount / "Users/pamud/AppData/Roaming/Code/User"
        windows_user.mkdir(parents=True)
        (self.mount / "Users/pamud/.vscode/extensions").mkdir(parents=True)
        self.wsl_settings = self.home / ".vscode-server/data/Machine/settings.json"
        self.windows_settings = windows_user / "settings.json"

    def _write_scope(self, scope: str, text: str) -> None:
        target = settings_source(self.root, scope)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def test_universal_keys_reach_every_host(self) -> None:
        """One universal settings set, applied to both files. Writing only the
        Windows user file would silently miss machine-scoped keys on the
        remote, which is what the per-host file exists to hold."""
        self._write_scope("universal", '{"editor.fontSize": 13}')

        report = preview(self.home, self.root, self.mount)

        self.assertEqual(sorted(report.settings), ["windows", "wsl"])
        for host in ("wsl", "windows"):
            self.assertEqual(report.settings[host].additions, {"editor.fontSize": 13})

    def test_a_string_valued_setting_survives_authoring(self) -> None:
        """Why settings are JSON and not a YAML block: `files.autoSave: off` is
        the string "off" to VS Code and the boolean false to YAML, and
        `editor.wordWrap: on` is the string "on". Authored as JSON, they stay
        the values VS Code actually accepts."""
        self._write_scope(
            "universal",
            '{"files.autoSave": "off", "editor.wordWrap": "on"}',
        )

        desired, error = desired_settings(self.root, "wsl")

        self.assertIsNone(error)
        self.assertEqual(desired, {"files.autoSave": "off", "editor.wordWrap": "on"})

    def test_settings_left_in_the_yaml_manifest_are_refused(self) -> None:
        """A silent move would leave the old block being ignored while the
        report claimed everything was current."""
        manifest_path(self.root).write_text(
            "version: 1\nsettings:\n  universal:\n    a: 1\n", encoding="utf-8"
        )

        report = preview(self.home, self.root, self.mount)

        self.assertIsNotNone(report.manifest_error)
        self.assertIn("settings.<scope>.json", report.manifest_error)

    def test_an_unparseable_desired_settings_file_stops_that_host(self) -> None:
        self._write_scope("universal", '{"a": ')

        report = preview(self.home, self.root, self.mount)

        self.assertIsNotNone(report.settings["wsl"].unreadable)

    def test_a_host_override_beats_the_universal_value(self) -> None:
        """An interpreter path is machine-specific whether or not the editor is."""
        self._write_scope("universal", '{"a": 1, "b": 2}')
        self._write_scope("wsl", '{"b": 99}')

        self.assertEqual(desired_settings(self.root, "wsl")[0], {"a": 1, "b": 99})
        self.assertEqual(desired_settings(self.root, "windows")[0], {"a": 1, "b": 2})

    def test_an_unavailable_host_is_reported_not_written(self) -> None:
        import shutil

        shutil.rmtree(self.mount / "Users")
        self._write_scope("universal", '{"a": 1}')

        report = preview(self.home, self.root, self.mount)

        self.assertIsNotNone(report.settings["windows"].skipped)
        self.assertEqual(report.settings["wsl"].additions, {"a": 1})

    def test_an_unavailable_host_is_a_skip_not_a_failure(self) -> None:
        """A host that is not on this machine is pending, not wrong.

        It was recorded as `unreadable`, which put it in `failures` -- so a
        read-only `vscode status` exited 1 for a feature merely not installed,
        and the Settings table called it yellow while the Extensions table
        called the very same host a dim skip.
        """
        import shutil

        shutil.rmtree(self.mount / "Users")
        self._write_scope("universal", '{"a": 1}')

        report = preview(self.home, self.root, self.mount)

        self.assertIsNone(report.settings["windows"].unreadable)
        self.assertEqual(report.failures, ())

    def test_an_unreadable_source_is_still_a_failure(self) -> None:
        """The other half of the split: a real read error still fails."""
        self._write_scope("universal", '{"a": 1}')
        report = preview(self.home, self.root, self.mount)
        report.settings["windows"].unreadable = "settings.json is not valid JSON"

        self.assertTrue(report.failures)


class PreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        # These hosts are WSL's. MacHostTests has the one a Mac gets.
        patcher = mock.patch.object(vscode_module, "on_mac", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.mount = self.root / "mnt"
        self.mount.mkdir()

    def test_preview_writes_nothing(self) -> None:
        (self.home / ".vscode-server/extensions").mkdir(parents=True)
        settings = self.home / ".vscode-server/data/Machine/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"a": 1}\n', encoding="utf-8")
        scope = settings_source(self.root, "wsl")
        scope.parent.mkdir(parents=True)
        scope.write_text('{"a": 2}', encoding="utf-8")

        report = preview(self.home, self.root, self.mount)

        self.assertTrue(report.has_work)
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"a": 1}\n')
        self.assertFalse(report.applied)

    def test_a_broken_manifest_stops_before_any_planning(self) -> None:
        manifest_path(self.root).write_text("version: 99\n", encoding="utf-8")

        report = preview(self.home, self.root, self.mount)

        self.assertIsNotNone(report.manifest_error)
        self.assertEqual(report.extensions, {})


if __name__ == "__main__":
    unittest.main()
