"""Ticket M5: autonomous project-memory writes on a schema 3 vault."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from src import memory
from src import memory_project_writes as writes
from src import memory_retrieve as retrieve
from src import memory_sync as sync
from tests.support import run_cli_main
from tests.test_memory import FAKE_GITHUB_TOKEN, P_ALPHA, old_schema_vault, uid, v3_vault
from tests.test_memory_projects import repo
from tests.test_memory_sync import GIT, git

LESSON = "projects/alpha/lessons/2026-09-27-l.md"


class WritesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        seed = v3_vault(self.tmp / "seed")
        seed.commit()
        self.origin = self.tmp / "origin.git"
        subprocess.run(
            [*GIT, "clone", "-q", "--bare", str(seed.root), str(self.origin)],
            check=True,
            capture_output=True,
        )
        self.a, self.b = self.tmp / "a", self.tmp / "b"
        for clone in (self.a, self.b):
            subprocess.run(
                [*GIT, "clone", "-q", str(self.origin), str(clone)], check=True, capture_output=True
            )
        self.config = self.tmp / "config"
        self.code = repo(self.tmp / "code/alpha", "git@github.com:me/alpha.git")

    def head(self, root: Path) -> str:
        return git(root, "rev-parse", "HEAD").strip()

    def valid(self, root: Path) -> None:
        self.assertEqual([], memory.validate(root).findings)


class AddAndEditTests(WritesTestCase):
    def test_concurrent_title_and_body_edits_preserve_both_changes(self) -> None:
        writes.edit(self.a, self.code, self.config, LESSON, body="Unique initial body.")
        prepared = threading.Event()
        release = threading.Event()
        second_done = threading.Event()
        real_pressure = writes._pressure

        def pause_title_edit(*args, **kwargs):
            if threading.current_thread().name == "title-edit":
                prepared.set()
                if not release.wait(10):
                    raise RuntimeError("title edit was not released")
            return real_pressure(*args, **kwargs)

        def edit_title():
            threading.current_thread().name = "title-edit"
            return writes.edit(self.a, self.code, self.config, LESSON, title="Concurrent title")

        def edit_body():
            try:
                return writes.edit(self.a, self.code, self.config, LESSON, body="Concurrent body.")
            finally:
                second_done.set()

        with patch.object(writes, "_pressure", side_effect=pause_title_edit):
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(edit_title)
                try:
                    self.assertTrue(prepared.wait(10))
                    second = workers.submit(edit_body)
                    second_done.wait(3)
                finally:
                    release.set()
                self.assertEqual("committed-locally", first.result(timeout=10)["state"])
                self.assertEqual("committed-locally", second.result(timeout=10)["state"])
        text = (self.a / LESSON).read_text()
        self.assertIn("Concurrent title", text)
        self.assertIn("Concurrent body.", text)
        self.valid(self.a)

    def test_add_writes_a_valid_record_committed_locally(self) -> None:
        result = writes.add(
            self.a,
            self.code,
            self.config,
            kind="lesson",
            title="Cache the build",
            body="Use ccache.",
            tags=["build"],
        )
        path = result["path"]
        self.assertTrue(
            path.startswith("projects/alpha/lessons/") and path.endswith("-cache-the-build.md")
        )
        self.valid(self.a)
        record = next(r for r in memory.validate(self.a).records if r.path == path)
        self.assertEqual(
            (result["id"], "project", ("alpha",), ("build",)),
            (record.id, record.scope, record.projects, record.tags),
        )
        self.assertEqual(1, len(sync.pending(self.a)))
        self.assertIn(f"Agentbot-Op: {result['op']}", git(self.a, "log", "-1", "--format=%B"))
        sync.sync(self.a)
        sync.sync(self.b)
        self.assertTrue((self.b / path).exists())

    def test_a_note_reads_as_a_note_but_keeps_the_schema_type(self) -> None:
        # The brief printed a note as "(project, ...)", the same label as the
        # project hub, so agents took it for the project record.
        result = writes.add(self.a, self.code, self.config, kind="note", title="Fixed", body="x")
        self.assertEqual("note", result["kind"])
        self.valid(self.a)
        self.assertIn("\ntype: project\n", (self.a / result["path"]).read_text())
        brief = retrieve.brief(self.a, retrieve.Request(project="alpha"))
        line = next(line for line in brief.text.splitlines() if result["path"] in line)
        self.assertIn("(note, ", line)
        source = next(s for s in retrieve.brief_json(brief)["sources"] if s["id"] == result["id"])
        self.assertEqual(("project", "note"), (source["type"], source["kind"]))
        notes = retrieve.search(self.a, "", retrieve.Request(project="alpha", kind="note"))
        paths = [hit.record.path for hit in notes.hits]
        self.assertIn(result["path"], paths)
        self.assertTrue(all("/notes/" in path for path in paths), paths)

    def test_edit_keeps_identity_and_front_matter(self) -> None:
        before = next(r for r in memory.validate(self.a).records if r.path == LESSON)
        writes.edit(
            self.a,
            self.code,
            self.config,
            "lessons/2026-09-27-l.md",
            body="New body.",
            title="Renamed lesson",
        )
        after = next(r for r in memory.validate(self.a).records if r.path == LESSON)
        self.assertEqual((before.id, before.date), (after.id, after.date))
        self.assertEqual("Renamed lesson", after.title)
        self.assertIn("New body.", (self.a / LESSON).read_text())
        self.valid(self.a)

    def test_context_is_created_then_replaced_with_a_stable_id(self) -> None:
        first = next(
            r for r in memory.validate(self.a).records if r.path.endswith("active-context.md")
        )
        writes.set_context(self.a, self.code, self.config, "## Now\nShipping M5.\n")
        second = next(
            r for r in memory.validate(self.a).records if r.path.endswith("active-context.md")
        )
        self.assertEqual(first.id, second.id)
        self.assertIn("Shipping M5.", (self.a / "projects/alpha/active-context.md").read_text())
        self.valid(self.a)

    def test_supersede_is_one_all_or_nothing_change(self) -> None:
        result = writes.add(
            self.a,
            self.code,
            self.config,
            kind="lesson",
            title="Better lesson",
            body="b",
            supersedes=uid(6),
        )
        records = {r.path: r for r in memory.validate(self.a).records}
        self.assertEqual("superseded", records[LESSON].status)
        self.assertEqual((uid(6),), records[result["path"]].supersedes)
        self.valid(self.a)

    def test_repeated_corrections_preserve_history_and_return_only_current_fact(self) -> None:
        first = writes.add(self.a, self.code, self.config, kind="lesson", title="Matrix retry one",
                           body="matrix remedy first")
        second = writes.add(self.a, self.code, self.config, kind="lesson", title="Matrix retry two",
                            body="matrix remedy second", supersedes=first["id"])
        third = writes.add(self.a, self.code, self.config, kind="lesson", title="Matrix retry three",
                           body="matrix remedy third", supersedes=second["id"])
        self.valid(self.a)
        records = {r.id: r for r in memory.validate(self.a).records}
        self.assertEqual("superseded", records[first["id"]].status)
        self.assertEqual((first["id"],), records[second["id"]].supersedes)
        self.assertEqual((second["id"],), records[third["id"]].supersedes)
        hits = retrieve.search(self.a, "matrix remedy", retrieve.Request(project="alpha"))
        self.assertEqual([third["id"]], [hit.record.id for hit in hits.hits])
        writes.retire(self.a, self.code, self.config, third["path"])
        self.valid(self.a)

    def test_supersession_never_leaves_the_project(self) -> None:
        head = self.head(self.a)
        for target in (uid(3), uid(99)):  # a core lesson; an unknown ID
            with self.subTest(target=target), self.assertRaises(memory.MemoryVaultError):
                writes.add(
                    self.a,
                    self.code,
                    self.config,
                    kind="lesson",
                    title="x",
                    body="x",
                    supersedes=target,
                )
        self.assertEqual(head, self.head(self.a))


class ContainmentTests(WritesTestCase):
    def test_paths_never_leave_the_current_project(self) -> None:
        head = self.head(self.a)
        attempts = [
            lambda: writes.edit(
                self.a, self.code, self.config, "core/lessons/2026-09-27-core.md", body="x"
            ),
            lambda: writes.edit(
                self.a, self.code, self.config, "../../core/user/preferences.md", body="x"
            ),
            lambda: writes.delete(self.a, self.code, self.config, "projects/beta/x.md"),
            lambda: writes.move(
                self.a, self.code, self.config, "lessons/2026-09-27-l.md", "../../core/lessons/x.md"
            ),
            lambda: writes.move(self.a, self.code, self.config, "project.md", "notes/p.md"),
            lambda: writes.delete(self.a, self.code, self.config, "project.md"),
            lambda: writes.move(
                self.a, self.code, self.config, "lessons/2026-09-27-l.md", "active-context.md"
            ),
        ]
        for index, attempt in enumerate(attempts):
            with self.subTest(index=index), self.assertRaises(memory.MemoryVaultError):
                attempt()
        self.assertEqual(head, self.head(self.a))

    def test_move_and_delete_inside_the_project(self) -> None:
        writes.move(self.a, self.code, self.config, "lessons/2026-09-27-l.md", "lessons/renamed.md")
        self.assertFalse((self.a / LESSON).exists())
        self.assertTrue((self.a / "projects/alpha/lessons/renamed.md").exists())
        writes.delete(self.a, self.code, self.config, "notes/n.md")
        self.assertFalse((self.a / "projects/alpha/notes/n.md").exists())
        self.valid(self.a)

    def test_secrets_and_invalid_records_are_never_committed(self) -> None:
        head = self.head(self.a)
        with self.assertRaises(memory.MemoryVaultError):
            writes.add(
                self.a,
                self.code,
                self.config,
                kind="lesson",
                title="leak",
                body=f"key {FAKE_GITHUB_TOKEN}",
            )
        with self.assertRaises(memory.MemoryVaultError):
            writes.add(self.a, self.code, self.config, kind="lesson", title=" untrimmed", body="x")
        with self.assertRaises(memory.MemoryVaultError):
            writes.add(
                self.a, self.code, self.config, kind="lesson", title="t", body="x", tags=["Bad Tag"]
            )
        self.assertEqual(head, self.head(self.a))
        self.assertEqual([], sync.pending(self.a))

    def test_unresolved_repositories_and_other_vaults_are_refused(self) -> None:
        stranger = repo(self.tmp / "code/stranger", "https://github.com/me/stranger")
        outside = self.tmp / "plain"
        outside.mkdir()
        old = old_schema_vault(self.tmp / "v2")
        for root, cwd in ((self.a, stranger), (self.a, outside), (old.root, self.code)):
            with self.subTest(cwd=str(cwd)), self.assertRaises(memory.MemoryVaultError):
                writes.add(root, cwd, self.config, kind="lesson", title="x", body="x")

    def test_the_off_switch_stops_writes_but_not_reads(self) -> None:
        with patch.dict(os.environ, {writes.FLAG: "off"}):
            with self.assertRaises(memory.MemoryVaultError) as raised:
                writes.add(self.a, self.code, self.config, kind="lesson", title="x", body="x")
            self.assertIn("turned off", str(raised.exception))
            self.assertFalse((self.a / ".git/agentbot-memory").exists())
            hits = retrieve.search(
                self.a, "lesson", retrieve.Request(project="alpha"), limit=50
            ).hits
            self.assertTrue(hits)


class ForgetAndConcurrencyTests(WritesTestCase):
    def test_forget_removes_the_folder_keeps_identity_and_reverts(self) -> None:
        before = git(self.a, "ls-tree", "-r", "HEAD", "projects/alpha")
        result = writes.forget(self.a, self.code, self.config)
        self.assertFalse((self.a / "projects/alpha").exists())
        self.assertIn(P_ALPHA, (self.a / ".meta/projects.json").read_text())
        self.valid(self.a)
        # Recovery as the result describes it, from the other machine, where
        # the local SHA does not exist: by the operation's ID.
        self.assertIn(result["op"], result["recover"])
        sync.sync(self.a)
        sync.sync(self.b)
        commit = git(self.b, "log", "-F", "--format=%H", f"--grep=Agentbot-Op: {result['op']}")
        subprocess.run(
            [*GIT, "-C", str(self.b), "revert", "--no-edit", commit.strip()],
            check=True,
            capture_output=True,
        )
        self.assertEqual(before, git(self.b, "ls-tree", "-r", "HEAD", "projects/alpha"))

    def test_concurrent_edits_to_one_record_conflict_instead_of_overwriting(self) -> None:
        writes.edit(self.a, self.code, self.config, "lessons/2026-09-27-l.md", body="A's version")
        op_b = writes.edit(
            self.b, self.code, self.tmp / "config-b", "lessons/2026-09-27-l.md", body="B's version"
        )
        sync.sync(self.a)
        result = sync.sync(self.b)
        self.assertEqual([op_b["op"]], [c["op"] for c in result.conflicts])
        self.assertIn("A's version", (self.b / LESSON).read_text())

    def test_a_contested_supersession_lands_whole_or_not_at_all(self) -> None:
        writes.edit(
            self.b, self.code, self.tmp / "config-b", "lessons/2026-09-27-l.md", body="edited on B"
        )
        sync.sync(self.b)
        result_a = writes.add(
            self.a,
            self.code,
            self.config,
            kind="lesson",
            title="Replacement",
            body="r",
            supersedes=uid(6),
        )
        outcome = sync.sync(self.a)
        self.assertEqual([result_a["op"]], [c["op"] for c in outcome.conflicts])
        self.assertFalse((self.a / result_a["path"]).exists())
        self.assertIn("status: accepted", (self.a / LESSON).read_text())
        self.valid(self.a)


class ProjectWriteCliTests(WritesTestCase):
    def test_capture_io_failure_is_explicit_without_printing_private_errors(self) -> None:
        args = (
            "memory",
            "capture",
            "--event-id",
            "5d82633f-bcc5-45b6-a0e6-086cc429aa71",
            "--client",
            "codex",
            "--target",
            "project",
            "--kind",
            "note",
            "--title",
            "Denied CLI fixture",
            "--stdin",
            "--json",
        )
        for target, extra in (
            ("src.memory_capture.save", ()),
            ("src.memory_capture_queue.enqueue", ("--defer",)),
        ):
            with (
                self.subTest(target=target),
                patch(target, side_effect=OSError(errno.EROFS, "private fixture error")),
            ):
                rc, stdout = self._cli(self.code, *args, *extra, stdin=b"Synthetic denied detail.")
            self.assertEqual((1, "unavailable"), (rc, json.loads(stdout)["state"]))
            self.assertNotIn("private fixture error", stdout)

    def test_cli_defer_and_drain_distinguish_queued_from_saved(self) -> None:
        head = self.head(self.a)
        rc, stdout = self._cli(
            self.code,
            "memory",
            "capture",
            "--defer",
            "--event-id",
            "5d82633f-bcc5-45b6-a0e6-086cc429aa71",
            "--client",
            "codex",
            "--target",
            "project",
            "--kind",
            "note",
            "--title",
            "Deferred CLI fixture",
            "--stdin",
            "--json",
            stdin=b"Deferred fixture detail.\n",
        )
        self.assertEqual(0, rc, stdout)
        self.assertEqual("queued", json.loads(stdout)["state"])
        self.assertEqual(head, self.head(self.a))
        rc, stdout = self._cli(self.code, "memory", "capture-queue", "status", "--json")
        self.assertEqual((0, 1), (rc, json.loads(stdout)["pending"]))
        rc, stdout = self._cli(
            self.code, "memory", "capture-queue", "drain", "--limit", "1", "--json"
        )
        self.assertEqual(
            (0, 1, 0), (rc, json.loads(stdout)["committed"], json.loads(stdout)["pending"])
        )

    def test_cli_capture_retries_return_the_same_receipt(self) -> None:
        args = (
            "memory",
            "capture",
            "--event-id",
            "5d82633f-bcc5-45b6-a0e6-086cc429aa71",
            "--client",
            "antigravity",
            "--target",
            "project",
            "--kind",
            "note",
            "--title",
            "CLI capture",
            "--valid-until",
            "2099-01-01",
            "--stdin",
            "--json",
        )
        rc, stdout = self._cli(self.code, *args, stdin=b"CLI fixture endpoint.\n")
        self.assertEqual(0, rc, stdout)
        first = json.loads(stdout)
        head = self.head(self.a)
        rc, stdout = self._cli(self.code, *args, stdin=b"CLI fixture endpoint.\n")
        self.assertEqual(0, rc, stdout)
        second = json.loads(stdout)
        self.assertEqual(first["receipt"], second["receipt"])
        self.assertTrue(second["replayed"])
        self.assertEqual(head, self.head(self.a))
        record = next(r for r in memory.validate(self.a).records if r.id == first["receipt"]["id"])
        self.assertEqual("2099-01-01", record.valid_until)

    def test_cli_add_preserves_capture_dates(self) -> None:
        rc, stdout = self._cli(
            self.code,
            "memory",
            "project",
            "add",
            "--kind",
            "note",
            "--title",
            "Dated CLI note",
            "--review-after",
            "2098-12-01",
            "--valid-until",
            "2099-01-01",
            "--stdin",
            "--json",
            stdin=b"Synthetic dated endpoint.\n",
        )
        self.assertEqual(0, rc, stdout)
        record = next(
            r for r in memory.validate(self.a).records if r.id == json.loads(stdout)["id"]
        )
        self.assertEqual(("2098-12-01", "2099-01-01"), (record.review_after, record.valid_until))

    def _cli(self, cwd: Path, *argv: str, stdin: bytes = b"") -> tuple[int, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTBOT_MEMORY")}
        env.update(
            HOME=str(self.tmp / "home"),
            NO_COLOR="1",
            AGENTBOT_MEMORY_DIR=str(self.a),
            AGENTBOT_CALLER_PWD=str(cwd),
            XDG_CONFIG_HOME=str(self.tmp / "xdg"),
        )
        stream = io.TextIOWrapper(io.BytesIO(stdin))
        with patch.dict(os.environ, env, clear=True), patch("sys.stdin", stream):
            rc, stdout, _ = run_cli_main(["agentbot", "--root", str(self.tmp / "agentbot"), *argv])
        return rc, stdout

    def test_a_refused_request_is_not_reported_as_a_broken_vault(self) -> None:
        # Run from a folder with no project memory (the vault itself, in the
        # Ticket 12 cleanup), forget printed a status screen: "Vault None: ok".
        outside = self.tmp / "plain"
        outside.mkdir()
        rc, stdout = self._cli(outside, "memory", "project", "forget", "--yes", "--json")
        payload = json.loads(stdout)
        self.assertEqual((1, "refused"), (rc, payload["state"]))
        self.assertIn("not inside a Git repository", payload["detail"])
        rc, stdout = self._cli(outside, "memory", "project", "forget", "--yes")
        self.assertIn("Memory › Project", stdout)
        self.assertNotIn("Vault", stdout)

    def test_cli_add_register_and_forget_preview(self) -> None:
        rc, stdout = self._cli(
            self.code,
            "memory",
            "project",
            "add",
            "--kind",
            "decision",
            "--title",
            "Use Vite",
            "--stdin",
            "--json",
            stdin=b"Because it is fast.\n",
        )
        self.assertEqual(0, rc, stdout)
        self.assertTrue(json.loads(stdout)["path"].startswith("projects/alpha/decisions/"))
        fresh = repo(self.tmp / "code/fresh", "https://github.com/me/fresh")
        rc, stdout = self._cli(fresh, "memory", "project", "register")
        self.assertEqual(0, rc, stdout)
        self.assertTrue((self.a / "projects/fresh/project.md").exists())
        self.valid(self.a)
        rc, stdout = self._cli(fresh, "memory", "project", "--json")
        self.assertEqual("resolved", json.loads(stdout)["state"])
        rc, stdout = self._cli(self.code, "memory", "project", "forget", "--json")
        self.assertEqual("preview", json.loads(stdout)["state"])
        self.assertTrue((self.a / "projects/alpha").exists())


if __name__ == "__main__":
    unittest.main()


class CheckoutAttributeTests(WritesTestCase):
    def setUp(self) -> None:
        super().setUp()
        # A developer's global core.eol or attributes must not decide these results.
        empty = self.tmp / "empty-gitconfig"
        empty.write_text("")
        patcher = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(empty)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def attributes(self, rule: str) -> None:
        (self.a / ".gitattributes").write_text(rule + "\n")
        git(self.a, "add", ".gitattributes")
        git(self.a, "commit", "-qm", "attributes")

    def add(self) -> dict:
        return writes.add(
            self.a, self.code, self.config, kind="note", title="Attribute probe", body="Raw body."
        )

    def test_line_ending_rules_that_keep_raw_bytes_allow_writes(self) -> None:
        for rule in ("*.md text eol=lf", "* text=auto", "*.md -text", "*.md text"):
            with self.subTest(rule=rule):
                self.setUp()
                self.attributes(rule)
                path = self.a / self.add()["path"]
                blob = git(self.a, "rev-parse", f"HEAD:{path.relative_to(self.a)}").strip()
                raw = subprocess.run(
                    [*GIT, "-C", str(self.a), "cat-file", "blob", blob],
                    check=True, capture_output=True,
                ).stdout
                self.assertEqual(raw, path.read_bytes())
                self.assertEqual("", git(self.a, "status", "--porcelain"))
                self.valid(self.a)

    def test_rules_that_would_change_checkout_bytes_are_refused_cleanly(self) -> None:
        for rule in ("*.md eol=crlf", "*.md text eol=crlf", "*.md filter=probe", "*.md ident"):
            with self.subTest(rule=rule):
                self.setUp()
                self.attributes(rule)
                head = self.head(self.a)
                with self.assertRaisesRegex(
                    memory.MemoryVaultError, "requires raw files|checkout filters changed"
                ):
                    self.add()
                self.assertEqual(head, self.head(self.a))
                self.assertFalse((sync._state(self.a) / "checkout.json").exists())
                self.assertEqual("", git(self.a, "status", "--porcelain"))


    def test_configured_crlf_checkout_is_refused_even_without_an_eol_rule(self) -> None:
        self.attributes("*.md text")
        git(self.a, "config", "core.eol", "crlf")
        head = self.head(self.a)
        with self.assertRaisesRegex(
            memory.MemoryVaultError, "requires raw files|checkout filters changed"
        ):
            self.add()
        self.assertEqual(head, self.head(self.a))
        self.assertFalse((sync._state(self.a) / "checkout.json").exists())

    def blob(self, data: bytes) -> str:
        return subprocess.run(
            [*GIT, "-C", str(self.a), "hash-object", "-w", "--stdin"],
            input=data, check=True, capture_output=True,
        ).stdout.decode().strip()

    def test_carriage_returns_pause_only_where_git_may_convert_them(self) -> None:
        png = b"\x89PNG\r\n\x1a\n\x00binary"
        cases = (
            ("*.png binary", png, False),
            ("*.png -text", png, False),
            ("* text=auto", png, True),
            ("*.png text", b"a\r\nb\r\n", True),
            ("*.png text", b"a\nb\n", False),
        )
        for rule, data, pauses in cases:
            with self.subTest(rule=rule, data=data):
                self.setUp()
                self.attributes(rule)
                blob, text = self.blob(data), self.blob(b"plain\n")
                changed = {"x.png": ("100644", blob)}
                self.assertEqual(
                    pauses, sync._has_checkout_attributes(
                        self.a, {"x.png": ("100644", text)}, changed)
                )
                for before, after in (
                    ({"x.png": ("000000", "0" * 40)}, changed),
                    (changed, {"x.png": ("000000", "0" * 40)}),
                ):
                    self.assertEqual(pauses, sync._has_checkout_attributes(self.a, before, after))

    def test_attribute_file_changes_always_pause(self) -> None:
        blob = self.blob(b"* text\n")
        for name in (".gitattributes", "projects/alpha/.gitattributes", ".GitAttributes"):
            with self.subTest(name=name):
                self.assertTrue(sync._has_checkout_attributes(
                    self.a, {name: ("000000", "0" * 40)}, {name: ("100644", blob)}))


class CommitSubjectTests(WritesTestCase):
    def test_subjects_name_the_changed_record(self) -> None:
        added = writes.add(self.a, self.code, self.config, kind="lesson", title="Named", body="n")
        self.assertEqual(
            f"memory(project): update {added['path']}",
            git(self.a, "log", "-1", "--format=%s").strip(),
        )
        writes.delete(self.a, self.code, self.config, added["path"].split("/", 2)[2])
        self.assertEqual(
            f"memory(project): delete {added['path']}",
            git(self.a, "log", "-1", "--format=%s").strip(),
        )
