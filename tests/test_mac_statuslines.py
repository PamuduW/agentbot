"""Both status lines as a Mac starts them: Apple's Bash 3.2, and an app's PATH."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GLOBAL = Path(__file__).resolve().parents[1] / "global"
SCRIPTS = {client: GLOBAL / client / "statusline-command.sh" for client in ("claude", "cursor")}
FALLBACK = {"claude": "Claude Code", "cursor": "Cursor"}
PAYLOAD = {"model": {"display_name": "Opus"}, "cwd": "/tmp"}


class MacStatuslineTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.brew = self.root / "a prefix"
        self.system = self.root / "system"
        for folder in (self.brew / "bin", self.system):
            folder.mkdir(parents=True)
        for tool in ("awk", "cat", "cut", "git", "sed"):
            (self.system / tool).symlink_to(shutil.which(tool) or tool)

    def _run(self, script: Path, payload: dict = PAYLOAD, **env: str) -> str:
        bash = shutil.which("bash")
        assert bash is not None
        result = subprocess.run(
            [bash, str(script)], input=json.dumps(payload), capture_output=True, text=True,
            check=False, timeout=20,
            env={
                "HOME": str(self.root), "OSTYPE": "darwin25", "PATH": str(self.system),
                "HOMEBREW_PREFIX": str(self.brew), "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"), **env,
            },
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return re.sub(r"\033\[[0-9;]*m", "", result.stdout).strip()

    def _homebrew_has_bash_and_jq(self) -> None:
        # On a real Mac the Bash found first is the old one.
        newer = shutil.which("bash", path=f"/opt/homebrew/bin:{os.environ['PATH']}")
        for name, tool in (("bash", newer), ("jq", shutil.which("jq"))):
            assert tool is not None
            (self.brew / "bin" / name).symlink_to(tool)

    def _as_old_bash(self, client: str) -> Path:
        """The script with its version test raised, so this Bash counts as old."""
        text = SCRIPTS[client].read_text(encoding="utf-8")
        self.assertEqual(1, text.count("BASH_VERSINFO[0] < 5"))
        script = self.root / f"{client}.sh"
        script.write_text(text.replace("BASH_VERSINFO[0] < 5", "BASH_VERSINFO[0] < 99"))
        return script

    def test_an_old_bash_hands_over_to_homebrew(self) -> None:
        newer = self.brew / "bin/bash"
        newer.write_text('#!/bin/sh\necho "handed over: $1"\n')
        newer.chmod(0o755)
        for client in SCRIPTS:
            script = self._as_old_bash(client)
            with self.subTest(client):
                self.assertEqual(f"handed over: {script}", self._run(script))

    def test_an_old_bash_without_homebrew_prints_a_plain_line(self) -> None:
        for client in SCRIPTS:
            with self.subTest(client):
                self.assertEqual(FALLBACK[client], self._run(self._as_old_bash(client)))

    def test_homebrew_tools_are_found_when_an_app_starts_it(self) -> None:
        self._homebrew_has_bash_and_jq()
        for client, script in SCRIPTS.items():
            with self.subTest(client):
                self.assertIn("Opus", self._run(script))

    def test_the_reset_time_is_local_with_the_mac_date(self) -> None:
        self._homebrew_has_bash_and_jq()
        if sys.platform == "darwin":
            (self.system / "date").symlink_to("/bin/date")
        else:
            self._stand_in_for_the_mac_date()
        limits = {"five_hour": {"used_percentage": 10, "resets_at": 4102444800}}
        output = self._run(SCRIPTS["claude"], {**PAYLOAD, "rate_limits": limits}, TZ="Asia/Colombo")
        self.assertIn("reset Jan 1 05:30", output)

    def _stand_in_for_the_mac_date(self) -> None:
        date = self.system / "date"
        # The Mac's date has no -d for a time, and -r takes seconds.
        date.write_text(
            '#!/bin/sh\n[ "$1" = -d ] && exit 1\nutc=\n[ "$1" = -u ] && { utc=-u; shift; }\n'
            f'exec {shutil.which("date")} $utc -d "@$2" "$3"\n'
        )
        date.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
