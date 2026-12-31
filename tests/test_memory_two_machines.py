"""One vault used from two machines whose home folders differ, through the real CLI.

Every command is its own process, as after a restart, with its own home, settings and
checkouts. The only thing the machines share is a local bare Git remote.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src import memory_backup, memory_setup
from src.memory import MemoryVaultError
from src.paths import same_folder
from tests.test_memory_setup import SetupTestCase

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "git@github.com:fixture/shared-app.git"
# Setup refuses the temporary directory that these fixtures live in.
CLI = (
    "import sys; from src import memory_setup; memory_setup.VOLATILE_ROOTS = (); "
    "from src.cli import main; sys.exit(main())"
)


class Machine:
    def __init__(self, home: Path, checkout: str) -> None:
        self.home = home
        self.vault = home / "agent-memory"
        self.code = home / checkout
        self.code.mkdir(parents=True)
        (home / ".gitconfig").write_text(
            f"[user]\n\tname = {home.name}\n\temail = {home.name.split()[0]}@example.invalid\n"
            "[init]\n\tdefaultBranch = main\n"
        )
        self.git("init", "-q")
        self.git("remote", "add", "origin", ORIGIN)

    @property
    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "AGENTBOT_HOME": str(ROOT),
            "AGENTBOT_CALLER_PWD": str(self.code),
            "GIT_CONFIG_NOSYSTEM": "1",
            "NO_COLOR": "1",
        }

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd or self.code, env=self.env, check=True, capture_output=True,
            text=True, timeout=30,
        ).stdout

    def run(self, *args: str, text: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", CLI, "memory", *args], cwd=ROOT, env=self.env, input=text,
            capture_output=True, text=True, timeout=60,
        )

    def json(self, *args: str, text: str = "") -> Any:
        result = self.run(*args, "--json", text=text)
        if result.returncode:
            raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}{result.stderr}")
        return json.loads(result.stdout)

    def capture(self, title: str, event: str, *extra: str) -> Any:
        return self.json(
            "capture", "--event-id", event, "--client", "codex", "--target", "project",
            "--kind", "lesson", "--title", title, "--stdin", *extra, text=f"Verified: {title}.",
        )

    def titles(self) -> set[str]:
        found = self.json("search", "--type", "lesson", "--limit", "50")
        return {item["title"] for item in found["results"]}

    def mcp(self, tool: str, arguments: dict[str, Any]) -> Any:
        """One tool call as an agent makes it: another process, another folder."""
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
        ]
        child = subprocess.Popen(
            [sys.executable, "-c", CLI, "memory", "serve", "--project-root", str(self.code),
             "--client", "codex"],
            cwd=ROOT, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )
        assert child.stdin and child.stdout
        try:
            answer = ""
            for request in requests:
                child.stdin.write(json.dumps({"jsonrpc": "2.0", **request}) + "\n")
                child.stdin.flush()
                if "id" in request:
                    if not select.select([child.stdout], [], [], 30)[0]:
                        raise AssertionError(f"{tool} did not answer")
                    answer = child.stdout.readline()
            return json.loads(answer)
        finally:
            child.kill()
            child.communicate()


class TwoMachineTests(unittest.TestCase):
    base: Path
    remote: Path
    linux: Machine
    mac: Machine

    # Built once, because each command is a process: a test uses its own titles.
    @classmethod
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.base = Path(temporary.name).resolve()
        cls.remote = cls.base / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(cls.remote)], check=True)
        cls.linux = Machine(cls.base / "home/fixture", "code/shared-app")
        cls.mac = Machine(cls.base / "Users/Fixture Person", "Developer/My Apps/shared-app")
        cls.linux.json(
            "setup", "--new", str(cls.linux.vault), "--remote", str(cls.remote), "--yes"
        )
        cls.linux.git("push", "-q", "-u", "origin", "main", cwd=cls.linux.vault)
        result = cls.linux.run("project", "register")
        assert result.returncode == 0, result.stdout + result.stderr
        cls.mac.json("setup", "--clone", str(cls.remote), "--dest", str(cls.mac.vault), "--yes")

    @contextmanager
    def offline(self) -> Iterator[None]:
        away = self.remote.with_name("unreachable")
        self.remote.rename(away)
        try:
            yield
        finally:
            away.rename(self.remote)

    def sync(self, *machines: Machine) -> None:
        for machine in machines:
            machine.json("sync")

    def test_a_fact_travels_between_shell_and_agent_without_either_home(self) -> None:
        here = self.linux.json("project", "status")
        there = self.mac.json("project", "status")
        self.assertEqual(here["project"], there["project"])
        self.assertNotEqual(here["repository"], there["repository"])

        self.linux.capture("From the shell", str(uuid.uuid4()))
        self.mac.json("sync")
        self.assertIn("From the shell", self.mac.titles())
        answer = self.mac.mcp("memory_search", {"query": "shell"})
        self.assertIn("From the shell", json.dumps(answer))

        def started_in(folder: Path) -> str:
            hook = self.mac.run(
                "session", "hook", "--client", "claude", "--event", "SessionStart",
                "--project-root", str(self.mac.code),
                text=json.dumps({"hook_event_name": "SessionStart", "session_id": str(uuid.uuid4()),
                    "cwd": str(folder), "source": "startup"}),
            )
            return hook.stdout

        self.assertIn("From the shell", started_in(self.mac.code))
        self.assertNotIn("From the shell", started_in(self.linux.code))

        answer = self.mac.mcp("memory_capture", {
            "event_id": str(uuid.uuid4()), "kind": "lesson", "title": "From an agent",
            "body": "Verified by an agent.", "target": "project",
        })
        self.assertIn("committed-locally", json.dumps(answer))
        self.sync(self.mac, self.linux)
        self.assertLessEqual({"From the shell", "From an agent"}, self.linux.titles())

        for machine in (self.linux, self.mac):
            self.assertEqual([], machine.json("validate")["findings"])
            # Nothing that Git shares may name a folder of one machine.
            tracked = machine.git("ls-files", "-z", cwd=machine.vault).split("\0")[:-1]
            for name in tracked:
                text = (machine.vault / name).read_text()
                self.assertNotIn(str(self.base), text, name)
            log = machine.git("log", "--format=%B", cwd=machine.vault)
            self.assertNotIn(str(self.base), log)

    def test_offline_captures_wait_and_a_repeated_event_is_one_record(self) -> None:
        event = str(uuid.uuid4())
        with self.offline():
            queued = self.mac.capture("Queued", event, "--defer")
            self.assertEqual("queued", queued["state"])
            self.assertNotIn("receipt", queued)
            self.assertEqual(1, self.mac.json("capture-queue", "status")["pending"])
            self.assertNotIn("Queued", self.mac.titles())

            drained = self.mac.json("capture-queue", "drain")
            self.assertEqual(1, drained["committed"])
            self.assertTrue(drained["events"][0]["receipt"])
            self.assertEqual(0, self.mac.json("capture-queue", "status")["pending"])
        self.assertNotIn("Queued", self.linux.titles())
        self.sync(self.mac, self.linux)
        self.assertIn("Queued", self.linux.titles())
        # The same event again, and from the other machine, changes nothing.
        self.assertTrue(self.mac.capture("Queued", event)["replayed"])
        self.assertTrue(self.linux.capture("Queued", event)["replayed"])
        refused = self.linux.run(
            "capture", "--event-id", event, "--client", "codex", "--target", "project",
            "--kind", "lesson", "--title", "Queued", "--stdin", text="Something else.",
        )
        self.assertNotEqual(0, refused.returncode)

    def test_simultaneous_writes_are_all_kept(self) -> None:
        wanted = {f"{name} {n}" for name in ("Linux", "Mac") for n in range(2)}
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(
                lambda title: (self.linux if title.startswith("Linux") else self.mac).capture(
                    title, str(uuid.uuid4())), sorted(wanted),
            ))
        self.sync(self.linux, self.mac, self.linux)
        self.assertLessEqual(wanted, self.linux.titles())
        self.assertLessEqual(wanted, self.mac.titles())

    def test_divergent_edits_keep_both_versions(self) -> None:
        path = self.linux.capture("Contested", str(uuid.uuid4()))["receipt"]["path"]
        self.sync(self.mac)
        relative = path.split("/", 2)[2]
        with self.offline():
            self.linux.json("project", "edit", relative, "--stdin", text="Written on Linux.")
            self.mac.json("project", "edit", relative, "--stdin", text="Written on the Mac.")
        self.linux.json("sync")
        self.mac.run("sync", "--json")
        listed = self.mac.json("conflict", "list")["conflicts"]
        self.assertEqual(1, len(listed), listed)
        shown = json.dumps(self.mac.json("conflict", "show", listed[0]["op"]))
        self.assertIn("Written on Linux.", shown)
        self.assertIn("Written on the Mac.", shown)
        self.mac.json("conflict", "resolve", listed[0]["op"], "--keep", "mine")
        self.sync(self.mac, self.linux)
        for machine in (self.linux, self.mac):
            self.assertIn("Written on the Mac.", (machine.vault / path).read_text())

    def test_a_backup_restores_onto_a_new_machine(self) -> None:
        self.linux.capture("Backed up", str(uuid.uuid4()))
        backup = self.base / "drive/backup"
        self.linux.json("backup", "--destination", str(backup), "--yes")
        new = Machine(self.base / "Users/another", "shared-app")
        new.json("restore", "--source", str(backup), "--destination", str(new.vault), "--yes")
        new.json("setup", "--path", str(new.vault), "--yes")
        self.assertIn("Backed up", new.titles())
        self.assertEqual("resolved", new.json("project", "status")["state"])
        self.assertEqual("", new.git("remote", cwd=new.vault))


class MacFolderTests(SetupTestCase):
    def test_the_temporary_folders_of_a_mac_are_refused(self) -> None:
        with patch.object(memory_setup, "VOLATILE_ROOTS", VOLATILE_ROOTS):
            for place in ("/private/tmp/v", "/private/var/tmp/v", "/private/var/folders/ab/T/v"):
                with self.subTest(place), self.assertRaisesRegex(MemoryVaultError, "temporary"):
                    memory_setup.check_destination(Path(place))

    def test_letter_case_does_not_hide_the_vault(self) -> None:
        vault, typed = self.vault.root.resolve(), self.vault.root.resolve().with_name("VAULT")
        same = os.path.samefile
        if not typed.exists():  # Only a disk like a Mac's finds it, so imitate one.
            def ignoring_case(first: Path, second: Path) -> bool:
                return same(*(str(p).replace("/VAULT", "/vault") for p in (first, second)))

            patcher = patch("src.paths.os.path.samefile", ignoring_case)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertTrue(same_folder(typed, vault))
        self.assertFalse(same_folder(typed, vault.parent))
        for destination in (typed / "backup", typed):
            with self.subTest(destination), self.assertRaisesRegex(MemoryVaultError, "outside"):
                memory_backup.backup(vault, destination)


VOLATILE_ROOTS = memory_setup.VOLATILE_ROOTS


if __name__ == "__main__":
    unittest.main()
