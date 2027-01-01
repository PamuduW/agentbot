import base64
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import clipboard

ROOT = Path(__file__).resolve().parents[1]
TABLE = "| Task | State |\n| --- | --- |\n| **Ship** | `ok` |"


class ClipboardTests(unittest.TestCase):
    def test_rich_destinations_keep_source_and_make_real_tables(self):
        source = "# Update\n\n- *done*\n\n" + TABLE + "\n\n```yaml\na:\n  b: true\n```"
        for target in clipboard.RICH:
            with self.subTest(target=target):
                plain, html = clipboard.render(target, source)
                self.assertEqual(source, plain)
                for part in (
                    "<h1>",
                    "<ul>",
                    "<em>",
                    "<table",
                    "<th>Task</th>",
                    "<td><strong>Ship</strong></td>",
                    "<code>ok</code>",
                    "a:\n  b: true",
                ):
                    self.assertIn(part, html)

    def test_active_markup_images_and_file_links_are_inert(self):
        source = (
            "<script>alert(1)</script> ![icon](https://example.org/img) "
            "[x](javascript:alert(1)) [disk](file:///tmp/x) [safe](https://example.org)"
        )
        html = clipboard.render("jira", source)[1]
        for part in ("<script", "<img", 'href="javascript:', 'href="file:', "example.org/img"):
            self.assertNotIn(part, html)
        self.assertIn('href="https://example.org"', html)
        self.assertIn("&lt;script&gt;", html)

    def test_cf_html_offsets_are_byte_offsets(self):
        fragment = "<p>café සිංහල 🧪</p>"
        data = clipboard.cf_html(fragment)
        start, end, left, right = map(int, re.findall(rb":(\d{10})\r\n", data))
        self.assertTrue(data[start:end].startswith(b"<html>"))
        self.assertEqual(data[left:right].decode(), fragment)
        self.assertTrue(data[:left].endswith(b"<!--StartFragment-->"))
        self.assertTrue(data[right:].startswith(b"<!--EndFragment-->"))
        self.assertEqual(end, len(data))

    def test_excel_flattens_one_table_and_defuses_formula_prefixes(self):
        source = TABLE + "\n| =2+2 | **@name** |\n| a\\|b | [url](https://example.org) |"
        self.assertEqual(
            clipboard.render("excel", source),
            ("Task\tState\nShip\tok\n'=2+2\t'@name\na|b\turl", None),
        )
        for invalid in ("text", "Details\n\n" + TABLE, TABLE + "\n\n" + TABLE):
            with self.assertRaises(ValueError):
                clipboard.render("excel", invalid)

    def test_surplus_cells_are_not_silently_lost(self):
        for target in ("excel", "jira"):
            with self.assertRaisesRegex(ValueError, "line 4"):
                clipboard.render(target, TABLE + "\n|first|second|third|")

    def test_text_targets_keep_indentation(self):
        for target in ("plain", "markdown", "chat", "gitlab", "bitbucket", "obsidian"):
            self.assertEqual(clipboard.render(target, "  foo\n    bar"), ("  foo\n    bar", None))

    def test_input_is_bounded_and_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            for raw in (b" ", b"abc\x00", b"\xff", b"\x1b]52;bad", b"x" * (clipboard.LIMIT + 1)):
                source.write_bytes(raw)
                with self.assertRaises(ValueError):
                    clipboard.read_source(source, False)

    @patch.object(clipboard, "POWERSHELL", Path("/nonexistent/powershell.exe"))
    @patch.object(clipboard, "on_mac", return_value=False)
    @patch("src.clipboard.subprocess.run")
    def test_a_missing_clipboard_is_named(self, run, _on_mac):
        with self.assertRaisesRegex(ValueError, "Use WSL"):
            clipboard.publish("foo", None)
        run.assert_not_called()

    # Simulated: only a Mac can prove that osascript accepts the bridge.
    @patch.object(clipboard, "on_mac", return_value=True)
    @patch("src.clipboard.subprocess.run")
    def test_a_mac_gets_both_formats_over_stdin_and_never_powershell(self, run, _on_mac):
        run.return_value.returncode = 0
        text = "  $(nonexistent) 🧪\n\tnext  \n"
        with patch.object(clipboard, "POWERSHELL", Path(sys.executable)):
            clipboard.publish(text, "<p>🧪</p>")
        command = run.call_args.args[0]
        self.assertEqual(["/usr/bin/osascript", "-l", "JavaScript", "-e"], command[:4])
        self.assertNotIn("nonexistent", " ".join(command))
        plain, rich = run.call_args.kwargs["input"].splitlines()
        self.assertEqual(text, base64.b64decode(plain).decode())
        self.assertEqual('<meta charset="utf-8"><p>🧪</p>', base64.b64decode(rich).decode())
        clipboard.publish("foo", None)
        self.assertEqual([base64.b64encode(b"foo"), b""], run.call_args.kwargs["input"].splitlines())
        run.return_value.returncode = 1
        with self.assertRaisesRegex(ValueError, "Mac clipboard write failed"):
            clipboard.publish("foo", None)
        run.side_effect = subprocess.TimeoutExpired(command, 15)
        with self.assertRaisesRegex(ValueError, "reach the Mac clipboard"):
            clipboard.publish("foo", None)

    @patch.object(clipboard, "POWERSHELL", Path(sys.executable))
    @patch.object(clipboard, "on_mac", return_value=False)
    @patch("src.clipboard.subprocess.run")
    def test_single_static_command_receives_only_stdin_data(self, run, _on_mac):
        run.return_value.returncode = 0
        text = "$(nonexistent) 🧪\nnext"
        clipboard.publish(text, "<p>🧪</p>")
        command = run.call_args.args[0]
        self.assertNotIn(text, " ".join(command))
        self.assertIn("-STA", command)
        plain, rich = run.call_args.kwargs["input"].splitlines()
        self.assertEqual(base64.b64decode(plain).decode(), text.replace("\n", "\r\n"))
        self.assertEqual(base64.b64decode(rich), clipboard.cf_html("<p>🧪</p>") + b"\0")
        run.return_value.returncode = 1
        with self.assertRaisesRegex(ValueError, "clipboard write failed"):
            clipboard.publish("foo", None)
        run.side_effect = subprocess.TimeoutExpired(command, 15)
        with self.assertRaisesRegex(ValueError, "interop"):
            clipboard.publish("foo", None)

    def test_launcher_preview_uses_callers_directory_and_preserves_blank_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "my draft.md"
            path.write_bytes(b"    \x1b[32mhello\x1b[0m\r\n\r\n\r\n      nested\r\n")

            def preview(*args, data=b""):
                return subprocess.run(
                    [str(ROOT / "bin/agentbot"), "copy", *args, "--preview"],
                    input=data,
                    capture_output=True,
                    cwd=tmp,
                    check=True,
                    env={
                        **os.environ,
                        "AGENTBOT_HOME": str(ROOT),
                        "AGENTBOT_PYTHON": sys.executable,
                    },
                ).stdout

            self.assertEqual(preview("plain", path.name, "--dedent"), b"hello\n\n\n  nested\n")
            self.assertIn(b"<table", preview("jira", data=TABLE.encode()))
