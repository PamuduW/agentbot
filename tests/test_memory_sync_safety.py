"""Review 1, M-R1 and M-R3: one operation at a time, no lost queued writes, and
nothing committed that would make the vault invalid.

Each test drives the engine on real Git clones from the M1 fleet.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src import memory_autosync as autosync
from src import memory_sync as sync
from src.memory import MemoryVaultError, validate
from src.memory_projects import project_md
from tests.test_memory_sync import Fleet, at, git, record

ROOT = Path(__file__).resolve().parents[1]


class SafetyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fleet = Fleet(Path(self._tmp.name))
        self.a, self.b = self.fleet.a, self.fleet.b

    def put(self, root: Path, project: str, rel: str, title: str) -> sync.Op:
        return sync.put_project(root, project, rel, record(at(project, rel), title))

    def remote_has(self, path: str) -> bool:
        listed = git(self.fleet.origin, "ls-tree", "-r", "--name-only", "main")
        return path in listed.split()


class LockTests(SafetyTestCase):
    def test_a_second_process_waits_for_the_lock_then_gives_up(self) -> None:
        # A real second process holds the clone's lock.
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time\n"
                "from pathlib import Path\n"
                "from src import memory_sync as sync\n"
                "with sync._locked(Path(sys.argv[1])):\n"
                "    print('held', flush=True)\n"
                "    time.sleep(30)\n",
                str(self.a),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(holder.kill)
        self.assertEqual("held", holder.stdout.readline().strip())
        with patch.object(sync, "LOCK_WAIT", 0.3), self.assertRaises(MemoryVaultError) as raised:
            self.put(self.a, "hot", "lessons/blocked.md", "blocked")
        self.assertIn("still running", str(raised.exception))
        self.assertFalse((self.a / "projects/hot/lessons/blocked.md").exists())
        holder.kill()
        holder.wait()
        self.put(self.a, "hot", "lessons/after.md", "after")  # the lock is free again

    def test_a_write_during_a_sync_is_neither_lost_nor_published_half_done(self) -> None:
        # Review 1's scenario: sync reads the queue, a write lands, sync resets,
        # replays its older snapshot, pushes, and clears the queue. With the
        # lock, the write waits for the sync and is queued after it.
        self.put(self.a, "hot", "lessons/first.md", "first")
        fetched = threading.Event()
        release = threading.Event()
        real_git = sync._git

        def slow_fetch(root: Path, *args: str, **kwargs):
            if args[:1] == ("fetch",):
                fetched.set()
                release.wait(10)
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=slow_fetch):
            syncing = threading.Thread(target=sync.sync, args=(self.a,))
            syncing.start()
            self.assertTrue(fetched.wait(10))
            writer = threading.Thread(
                target=self.put, args=(self.a, "hot", "lessons/second.md", "second")
            )
            writer.start()
            time.sleep(0.3)
            self.assertTrue(writer.is_alive())  # waiting for the lock
            release.set()
            syncing.join(20)
            writer.join(20)
        self.assertEqual(1, len(sync.pending(self.a)))  # the second write, still queued
        sync.sync(self.a)
        self.assertEqual([], sync.pending(self.a))
        for name in ("first", "second"):
            self.assertTrue(self.remote_has(f"projects/hot/lessons/{name}.md"))


class ManualEditRaceTests(SafetyTestCase):
    def test_crlf_save_immediately_before_git_apply_check_survives(self) -> None:
        git(self.a, "config", "core.autocrlf", "input")
        path = self.a / at("hot", "lessons/l0.md")
        manual = path.read_bytes().replace(b"\n", b"\r\n")
        head = self.fleet.head(self.a)
        real_git = sync._git

        def save(root, *args, **kwargs):
            if root == self.a and "apply" in args and "--check" in args:
                path.write_bytes(manual)
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=save), self.assertRaises(MemoryVaultError):
            self.put(self.a, "hot", "lessons/l0.md", "agent")
        self.assertEqual(manual, path.read_bytes())
        self.assertEqual(head, self.fleet.head(self.a))
        self.assertEqual([], sync.pending(self.a))

    def test_publication_preserves_raw_preimage_with_text_attributes(self) -> None:
        git(self.a, "config", "core.autocrlf", "false")
        path = self.a / at("hot", "lessons/l0.md")
        original = path.read_bytes()
        manual = original.replace(b"\n", b"\r\n")
        recover = sync._recover_checkout

        def save(root):
            if (sync._state(root) / "checkout.json").exists():
                path.write_bytes(manual)
            return recover(root)

        global_attrs = Path(self._tmp.name) / "global-attributes"
        git(self.a, "config", "core.attributesFile", str(global_attrs))
        for attrs in (global_attrs, self.a / ".git/info/attributes", self.a / ".gitattributes"):
            with self.subTest(attrs=attrs):
                attrs.write_text("*.md text\n")
                if attrs.name == ".gitattributes":
                    git(self.a, "add", "--", ".gitattributes")
                    git(self.a, "commit", "-qm", "Markdown attributes")
                head = self.fleet.head(self.a)
                with patch.object(sync, "_recover_checkout", side_effect=save):
                    with self.assertRaises(MemoryVaultError):
                        self.put(self.a, "hot", "lessons/l0.md", "agent")
                self.assertEqual(manual, path.read_bytes())
                self.assertEqual(head, self.fleet.head(self.a))
                self.assertEqual([], sync.pending(self.a))
                path.write_bytes(original)
                attrs.unlink()

    def test_publication_preserves_manual_executable_mode(self) -> None:
        git(self.a, "config", "core.filemode", "false")
        path = self.a / at("hot", "lessons/l0.md")
        original = path.read_bytes()
        real_git = sync._git

        def chmod_after_check(root, *args, **kwargs):
            result = real_git(root, *args, **kwargs)
            if root == self.a and "apply" in args and "--check" in args:
                path.chmod(0o755)
            return result

        with patch.object(sync, "_git", side_effect=chmod_after_check):
            with self.assertRaises(MemoryVaultError):
                self.put(self.a, "hot", "lessons/l0.md", "agent")
        self.assertTrue(path.stat().st_mode & 0o100)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual([], sync.pending(self.a))
        self.assertFalse((sync._state(self.a) / "checkout.json").exists())

    def test_byte_changing_attributes_pause_only_affected_paths(self) -> None:
        attrs = self.a / ".git/info/attributes"
        rel = at("hot", "lessons/l0.md")
        original = (self.a / rel).read_bytes()
        for attribute in ("filter=custom", "ident", "working-tree-encoding=UTF-8"):
            with self.subTest(attribute=attribute):
                attrs.write_text(f"{rel} {attribute}\n")
                with self.assertRaisesRegex(MemoryVaultError, "attributes"):
                    self.put(self.a, "hot", "lessons/l0.md", "agent")
                self.assertEqual(original, (self.a / rel).read_bytes())
                self.assertEqual([], sync.pending(self.a))
        # Line-ending rules that leave LF content unchanged do not pause publication.
        for attribute in ("text", "-text", "crlf", "eol=lf"):
            with self.subTest(attribute=attribute):
                attrs.write_text(f"{rel} {attribute}\n")
                op = self.put(self.a, "hot", "lessons/l0.md", f"raw {attribute}")
                self.assertEqual(record(rel, f"raw {attribute}"), (self.a / rel).read_bytes())
                self.assertEqual(self.fleet.head(self.a), op.commit)
        attrs.write_text(f"{rel} filter=custom\n")
        other = at("hot", "lessons/l1.md")
        op = self.put(self.a, "hot", "lessons/l1.md", "permitted")
        self.assertEqual(record(other, "permitted"), (self.a / other).read_bytes())
        self.assertEqual(self.fleet.head(self.a), op.commit)

    def test_manual_update_before_apply_survives_refusal_and_sync(self) -> None:
        rel = at("hot", "lessons/l0.md")
        manual = record(rel, "editor before apply")
        before = self.fleet.head(self.a)
        apply = sync._apply

        def save_then_apply(root, op):
            (self.a / rel).write_bytes(manual)
            return apply(root, op)

        with patch.object(sync, "_apply", side_effect=save_then_apply):
            with self.assertRaises(MemoryVaultError):
                self.put(self.a, "hot", "lessons/l0.md", "agent")
        self.assertEqual(manual, (self.a / rel).read_bytes())
        self.assertEqual(before, self.fleet.head(self.a))
        self.assertEqual([], sync.pending(self.a))
        with self.assertRaises(MemoryVaultError):
            sync.sync(self.a)
        self.assertEqual(manual, (self.a / rel).read_bytes())

    def test_editor_before_stage_cannot_change_receipt_or_lose_save(self) -> None:
        rel = at("hot", "lessons/l0.md")
        manual = record(rel, "editor before stage")
        wanted = record(rel, "requested change")
        stage = sync._stage

        def save_then_stage(root, op):
            (self.a / rel).write_bytes(manual)
            return stage(root, op)

        with patch.object(sync, "_stage", side_effect=save_then_stage):
            try:
                op = sync.put_project(self.a, "hot", "lessons/l0.md", wanted)
            except MemoryVaultError:
                self.assertEqual([], sync.pending(self.a))
            else:
                self.assertEqual(wanted, git(self.a, "show", f"{op.commit}:{rel}").encode())
        with self.assertRaises(MemoryVaultError):
            sync.sync(self.a)
        self.assertEqual(manual, (self.a / rel).read_bytes())

    def test_failed_multifile_validation_preserves_manual_create_and_delete(self) -> None:
        created, removed = at("hot", "lessons/new.md"), at("hot", "lessons/l0.md")
        other = at("hot", "lessons/l1.md")
        original = (self.a / other).read_bytes()
        manual = record(created, "editor created this")
        def fail_validation(*args):
            (self.a / created).write_bytes(manual)
            (self.a / removed).unlink(missing_ok=True)
            return ["synthetic failure"]

        with patch.object(sync, "_new_errors", side_effect=fail_validation):
            with self.assertRaises(MemoryVaultError):
                sync.change_project(self.a, "hot", [
                    (created, record(created, "agent created this")), (removed, None),
                    (other, record(other, "agent updated this")),
                ])
        self.assertTrue((self.a / created).exists())
        self.assertEqual(manual, (self.a / created).read_bytes())
        self.assertFalse((self.a / removed).exists())
        self.assertEqual(original, (self.a / other).read_bytes())
        self.assertEqual([], sync.pending(self.a))

    def test_manual_delete_just_before_publication_stays_deleted(self) -> None:
        path = self.a / at("hot", "lessons/l0.md")
        real_git = sync._git
        injected = False

        def delete(root, *args, **kwargs):
            nonlocal injected
            if root == self.a and "apply" in args and "--check" not in args:
                path.unlink()
                injected = True
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=delete):
            try:
                self.put(self.a, "hot", "lessons/l0.md", "update")
            except MemoryVaultError:
                pass
        self.assertTrue(injected)
        self.assertFalse(path.exists())

    def test_checkout_preserves_a_concurrent_unrelated_staged_blob(self) -> None:
        rel = at("hot", "lessons/l2.md")
        staged = record(rel, "editor staged this")
        real_git = sync._git

        def stage(root, *args, **kwargs):
            if root == self.a and "apply" in args and "--check" not in args:
                (root / rel).write_bytes(staged)
                git(root, "add", "--", rel)
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=stage):
            op = self.put(self.a, "hot", "lessons/l0.md", "update")
        self.assertEqual(staged, git(self.a, "show", f":{rel}").encode())
        self.assertNotEqual(staged, git(self.a, "show", f"{op.commit}:{rel}").encode())
        self.assertIn(rel, git(self.a, "diff", "--cached", "--name-only"))

    def test_private_replay_does_not_run_checkout_hooks(self) -> None:
        marker = self.a / "checkout-hook-ran"
        hook = self.a / ".git/hooks/post-checkout"
        hook.write_text(f"#!/bin/sh\nprintf ran > '{marker}'\n")
        hook.chmod(0o755)
        try:
            sync.sync(self.a)
        except MemoryVaultError:
            pass
        self.assertFalse(marker.exists())

    def test_manual_edit_during_fetch_survives(self) -> None:
        rel = "projects/hot/lessons/l0.md"
        self.put(self.b, "hot", "lessons/l0.md", "remote edit")
        sync.sync(self.b)
        edited = record(rel, "manual edit during fetch")
        real_git = sync._git

        def edit(root, *args, **kwargs):
            done = real_git(root, *args, **kwargs)
            if root == self.a and args[:1] == ("fetch",):
                (self.a / rel).write_bytes(edited)
            return done

        with patch.object(sync, "_git", side_effect=edit):
            with self.assertRaises(MemoryVaultError):
                sync.sync(self.a)
        self.assertEqual(edited, (self.a / rel).read_bytes())

    def test_manual_edit_immediately_before_checkout_survives(self) -> None:
        rel = "projects/hot/lessons/l0.md"
        self.put(self.b, "hot", "lessons/l0.md", "remote edit")
        sync.sync(self.b)
        edited = record(rel, "manual edit at checkout")
        before = self.fleet.head(self.a)
        real_git = sync._git
        injected = False

        def edit(root, *args, **kwargs):
            nonlocal injected
            if root == self.a and "apply" in args and "--check" not in args:
                injected = True
                (self.a / rel).write_bytes(edited)
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=edit):
            with self.assertRaises(MemoryVaultError):
                sync.sync(self.a)
        self.assertTrue(injected)
        self.assertEqual(edited, (self.a / rel).read_bytes())
        self.assertEqual(before, self.fleet.head(self.a))

    def test_manual_edit_during_replay_is_not_restored_or_published(self) -> None:
        rel = "projects/hot/lessons/l0.md"
        queued = self.put(self.a, "hot", "lessons/l0.md", "queued edit")
        edited = record(rel, "manual edit during replay")
        before = self.fleet.head(self.a)
        remote_before = self.fleet.tip()
        real_apply = sync._apply

        def edit(root, op):
            (self.a / rel).write_bytes(edited)
            return real_apply(root, op)

        with patch.object(sync, "_apply", side_effect=edit):
            with self.assertRaises(MemoryVaultError):
                sync.sync(self.a)
        self.assertEqual(edited, (self.a / rel).read_bytes())
        self.assertEqual(before, self.fleet.head(self.a))
        self.assertEqual(remote_before, self.fleet.tip())
        self.assertEqual([queued.id], [op["id"] for op in sync.pending(self.a)])
        (self.a / rel).write_bytes(record(rel, "queued edit"))
        self.assertEqual("synced", sync.sync(self.a).state)
        self.assertEqual([], sync.pending(self.a))
        self.assertEqual(
            record(rel, "queued edit").decode(), git(self.fleet.origin, "show", f"main:{rel}")
        )


class CheckoutTreeTests(SafetyTestCase):
    def publish_guide(self) -> str:
        git(self.a, "add", "-A", "--", "guide")
        git(self.a, "commit", "-qm", "Update guide")
        git(self.a, "push", "-q", "origin", "main")
        return self.fleet.head(self.a)

    def publish_guide_directory(self) -> str:
        guide = self.a / "guide"
        guide.write_bytes(b"first file")
        self.publish_guide()
        sync.sync(self.b)
        guide.unlink()
        (guide / "parts").mkdir(parents=True)
        (guide / "parts/start.md").write_bytes(b"nested file")
        return self.publish_guide()

    def test_sync_preserves_both_directions_of_a_file_directory_replacement(self) -> None:
        directory_head = self.publish_guide_directory()
        sync.sync(self.b)
        local = self.b / "guide"
        self.assertEqual(directory_head, self.fleet.head(self.b))
        self.assertEqual(b"nested file", (local / "parts/start.md").read_bytes())

        guide = self.a / "guide"
        (guide / "parts/start.md").unlink()
        (guide / "parts").rmdir()
        guide.rmdir()
        guide.write_bytes(b"replacement file")
        file_head = self.publish_guide()
        ignored = local / "parts/private"
        (self.b / ".git/info/exclude").write_text("private\n")
        ignored.write_bytes(b"local only")
        with self.assertRaises(MemoryVaultError):
            sync.sync(self.b)
        self.assertEqual(directory_head, self.fleet.head(self.b))
        self.assertEqual(b"local only", ignored.read_bytes())
        self.assertEqual(b"nested file", (local / "parts/start.md").read_bytes())

        ignored.unlink()
        sync.sync(self.b)
        self.assertEqual(file_head, self.fleet.head(self.b))
        self.assertEqual(b"replacement file", local.read_bytes())

    def test_file_directory_recovery_refuses_an_untracked_sibling_or_symlink(self) -> None:
        new_head = self.publish_guide_directory()
        old_head = self.fleet.head(self.b)
        real_git = sync._git

        def interrupt(root, *args, **kwargs):
            result = real_git(root, *args, **kwargs)
            if root == self.b and "apply" in args and "--check" not in args:
                self.assertEqual(0, result.returncode)
                raise KeyboardInterrupt
            return result

        with patch.object(sync, "_git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            sync.sync(self.b)
        parts = self.b / "guide/parts"
        outside = Path(self._tmp.name) / "outside"
        parts.rename(outside)
        parts.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(MemoryVaultError), sync._locked(self.b):
            pass
        self.assertEqual(old_head, self.fleet.head(self.b))
        self.assertTrue(parts.is_symlink())
        self.assertEqual(b"nested file", (outside / "start.md").read_bytes())
        parts.unlink()
        outside.rename(parts)
        extra = parts / "local-only"
        extra.write_bytes(b"manual save")
        with self.assertRaises(MemoryVaultError), sync._locked(self.b):
            pass
        self.assertEqual(old_head, self.fleet.head(self.b))
        self.assertEqual(b"manual save", extra.read_bytes())
        extra.unlink()
        with sync._locked(self.b):
            pass
        self.assertEqual(new_head, self.fleet.head(self.b))

    def check_raw_path(self, name: str) -> None:
        # This unrelated attribute makes check-attr return the path as well.
        (self.b / ".git/info/attributes").write_text("* fixture\n")
        (self.a / name).write_bytes(b"new file")
        git(self.a, "add", "--", name)
        git(self.a, "commit", "-qm", "Add path")
        git(self.a, "push", "-q", "origin", "main")
        sync.sync(self.b)
        self.assertEqual(self.fleet.head(self.a), self.fleet.head(self.b))
        self.assertEqual(b"new file", (self.b / name).read_bytes())

    def test_checkout_preserves_carriage_returns_in_pathnames(self) -> None:
        self.check_raw_path("guide\r\npart")
        self.assertFalse((self.b / "guide\npart").exists())

    def test_checkout_preserves_non_utf8_pathnames(self) -> None:
        name = os.fsdecode(b"guide-\xff")
        try:
            (self.a / name).touch()
        except OSError as error:
            if error.errno != errno.EILSEQ:
                raise
            self.skipTest("this disk takes only UTF-8 names, as a Mac's does")
        self.check_raw_path(name)


class CrashRecoveryTests(SafetyTestCase):
    def test_normalized_manual_save_is_not_adopted_as_completed_publication(self) -> None:
        git(self.a, "config", "core.autocrlf", "input")
        path = self.a / at("hot", "lessons/l0.md")
        head = self.fleet.head(self.a)
        real_git = sync._git

        def interrupt(root, *args, **kwargs):
            result = real_git(root, *args, **kwargs)
            if root == self.a and "apply" in args and "--check" not in args:
                raise KeyboardInterrupt
            return result

        with patch.object(sync, "_git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.put(self.a, "hot", "lessons/l0.md", "agent")
        manual = path.read_bytes().replace(b"\n", b"\r\n")
        path.write_bytes(manual)
        with self.assertRaises(MemoryVaultError), sync._locked(self.a):
            pass
        self.assertEqual(head, self.fleet.head(self.a))
        self.assertEqual(manual, path.read_bytes())
        self.assertIsNone(sync.pending(self.a)[0]["commit"])
        self.assertTrue((sync._state(self.a) / "checkout.json").exists())

    def test_editor_save_after_interruption_is_not_rolled_back_on_retry(self) -> None:
        rel = at("hot", "lessons/l0.md")
        with patch.object(sync, "_commit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.put(self.a, "hot", "lessons/l0.md", "interrupted")
        manual = record(rel, "editor saved after interruption")
        (self.a / rel).write_bytes(manual)
        with self.assertRaises(MemoryVaultError):
            sync.sync(self.a)
        self.assertEqual(manual, (self.a / rel).read_bytes())
        self.assertEqual(1, len(sync.pending(self.a)))

    def test_partial_publication_keeps_ambiguous_worktree_and_queue_for_repair(self) -> None:
        first, second = at("hot", "lessons/l0.md"), at("hot", "lessons/l1.md")
        original = (self.a / first).read_bytes()
        wanted = record(first, "first candidate")
        manual = record(second, "editor during interrupted checkout")
        before = self.fleet.head(self.a)
        real_git = sync._git

        def interrupt(root, *args, **kwargs):
            if root == self.a and "apply" in args and "--check" not in args:
                (root / first).write_bytes(wanted)
                (root / second).write_bytes(manual)
                raise KeyboardInterrupt
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                sync.change_project(self.a, "hot", [
                    (first, wanted), (second, record(second, "second candidate")),
                ])
        with self.assertRaisesRegex(MemoryVaultError, "conflicts"):
            sync.sync(self.a)
        self.assertEqual(manual, (self.a / second).read_bytes())
        self.assertEqual(wanted, (self.a / first).read_bytes())
        self.assertEqual(before, self.fleet.head(self.a))
        self.assertTrue((sync._state(self.a) / "checkout.json").is_file())
        self.assertIsNone(sync.pending(self.a)[0]["commit"])
        # After explicitly preserving the editor's work and restoring the
        # original pair, the queued write can finish on an ordinary retry.
        (self.a / first).write_bytes(original)
        (self.a / second).write_bytes(git(self.a, "show", f"HEAD:{second}").encode())
        self.assertEqual("synced", sync.sync(self.a).state)
        self.assertEqual([], sync.pending(self.a))

    def test_partial_legacy_checkout_preserves_recovery_metadata_until_repaired(self) -> None:
        first, second = at("hot", "lessons/l0.md"), at("hot", "lessons/l1.md")
        head = self.fleet.head(self.a)
        wanted = record(first, "first legacy candidate")
        manual = record(second, "manual save during legacy checkout")
        with sync._replay_worktree(self.a) as replay:
            (replay / first).write_bytes(wanted)
            (replay / second).write_bytes(record(second, "second legacy candidate"))
            git(replay, "add", "--", first, second)
            git(replay, "commit", "-qm", "legacy candidate")
            target = self.fleet.head(replay)
            tree = git(replay, "rev-parse", "HEAD^{tree}").strip()

        state = sync._state(self.a)
        index, journal = state / "checkout.index", state / "checkout.json"
        sync._git(self.a, "read-tree", head, index=index)
        old_journal = {"head": head, "target": target, "tree": tree}
        journal.write_text(json.dumps(old_journal))
        (self.a / first).write_bytes(wanted)
        (self.a / second).write_bytes(manual)

        with self.assertRaisesRegex(MemoryVaultError, "conflicts"):
            sync.sync(self.a)
        self.assertTrue(journal.exists())
        self.assertEqual(old_journal, json.loads(journal.read_text()))
        self.assertTrue(index.exists())
        self.assertEqual(head, self.fleet.head(self.a))
        self.assertEqual(wanted, (self.a / first).read_bytes())
        self.assertEqual(manual, (self.a / second).read_bytes())

        # The operator saved their edit and put the old preimages back.
        git(self.a, "restore", "--", first, second)
        with sync._locked(self.a):
            pass
        self.assertEqual(target, self.fleet.head(self.a))
        self.assertEqual("", git(self.a, "status", "--porcelain"))
        self.assertFalse(journal.exists())
        self.assertFalse(index.exists())

    def test_legacy_writer_journal_retains_an_ambiguous_manual_save(self) -> None:
        rel = at("hot", "lessons/l0.md")
        before = (self.a / rel).read_bytes()
        op = sync.Op("legacy", "put", "project", rel, "hot")
        sync._journal(self.a, op)
        manual = record(rel, "edited after upgrade")
        (self.a / rel).write_bytes(manual)
        with self.assertRaises(MemoryVaultError):
            sync.sync(self.a)
        self.assertEqual(manual, (self.a / rel).read_bytes())
        self.assertTrue((sync._state(self.a) / sync.WRITING).is_file())
        (self.a / rel).write_bytes(before)
        self.assertEqual("synced", sync.sync(self.a).state)

    def test_a_write_queued_but_not_committed_is_replayed_not_lost(self) -> None:
        with (
            patch.object(sync, "_commit", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.put(self.a, "hot", "lessons/crash.md", "crash")
        (queued,) = sync.pending(self.a)
        self.assertIsNone(queued["commit"])
        # The next operation finishes the job: the half-applied file is put
        # back, and the queued write lands on the next sync.
        sync.sync(self.a)
        self.assertTrue(self.remote_has("projects/hot/lessons/crash.md"))
        self.assertEqual([], sync.pending(self.a))
        self.assertEqual("", git(self.a, "status", "--porcelain"))

    def test_a_commit_that_reached_head_is_adopted(self) -> None:
        real_git = sync._git
        def interrupt(root, *args, **kwargs):
            if root == self.a and args[:2] == ("update-ref", "HEAD"):
                real_git(root, *args, **kwargs)
                raise KeyboardInterrupt
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.put(self.a, "hot", "lessons/moved.md", "moved")
        head = git(self.a, "rev-parse", "HEAD").strip()
        with sync._locked(self.a):
            pass
        (queued,) = sync.pending(self.a)
        self.assertEqual(head, queued["commit"])
        self.assertEqual("", git(self.a, "status", "--porcelain"))

    def die_during(self, step: str, action: str) -> None:
        """Run ``action`` in a real process that dies at ``step``, as a kill would."""
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "from src import memory_sync as sync\n"
            "from tests.test_memory_sync import at, record\n"
            "root = Path(sys.argv[1])\n"
            f"with patch.object(sync, {step!r}, side_effect=lambda *a, **k: os._exit(9)):\n"
            f"    {action}\n"
        )
        died = subprocess.run([sys.executable, "-c", script, str(self.a)], cwd=ROOT, check=False)
        self.assertEqual(9, died.returncode)

    def test_a_process_killed_mid_write_leaves_nothing_behind(self) -> None:
        # Review 2, R2-2: the files changed before anything was journaled, so a
        # killed process left a dirty tree that paused every later sync.
        self.die_during(
            "_new_errors",
            'sync.put_project(root, "hot", "lessons/died.md",'
            ' record(at("hot", "lessons/died.md"), "died"))',
        )
        self.assertFalse((self.a / "projects/hot/lessons/died.md").exists())
        with sync._locked(self.a):
            pass
        self.assertFalse((self.a / "projects/hot/lessons/died.md").exists())
        self.assertEqual("", git(self.a, "status", "--porcelain"))
        self.assertEqual([], sync.pending(self.a))  # never acknowledged, so not queued

    def test_a_process_killed_mid_replay_is_replayed_again(self) -> None:
        self.put(self.a, "hot", "lessons/replayed.md", "replayed")
        self.die_during("_stage", "sync.sync(root)")
        # Replay is private: a killed replay no longer dirties the live clone.
        self.assertEqual("", git(self.a, "status", "--porcelain"))
        result = sync.sync(self.a)
        self.assertEqual("synced", result.state)
        self.assertTrue(self.remote_has("projects/hot/lessons/replayed.md"))
        self.assertEqual([], sync.pending(self.a))
        self.assertEqual("", git(self.a, "status", "--porcelain"))

    def test_interrupted_checkout_finishes_without_overwriting_a_new_edit(self) -> None:
        rel = "projects/hot/lessons/l0.md"
        self.put(self.b, "hot", "lessons/l0.md", "remote edit")
        sync.sync(self.b)
        real_git = sync._git

        def interrupt(root, *args, **kwargs):
            if root == self.a and args[:2] == ("update-ref", "HEAD"):
                raise KeyboardInterrupt
            return real_git(root, *args, **kwargs)

        with patch.object(sync, "_git", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                sync.sync(self.a)
        edited = record(rel, "saved after interrupted checkout")
        (self.a / rel).write_bytes(edited)
        with self.assertRaises(MemoryVaultError):
            sync.sync(self.a)
        self.assertEqual(edited, (self.a / rel).read_bytes())
        self.assertEqual(self.fleet.tip(), self.fleet.head(self.a))

    def test_operations_already_on_the_remote_are_not_replayed_again(self) -> None:
        # A run that pushed but stopped before clearing its queue: two edits
        # of one record would otherwise conflict with themselves.
        self.put(self.a, "hot", "lessons/l1.md", "edit one")
        self.put(self.a, "hot", "lessons/l1.md", "edit two")
        queued = sync.pending(self.a)
        sync.sync(self.a)
        sync._save(self.a, "pending.json", queued)
        result = sync.sync(self.a)
        self.assertEqual([], result.conflicts)
        self.assertEqual([], sync.pending(self.a))


class CandidateValidationTests(SafetyTestCase):
    def test_an_editor_save_during_validation_cannot_pass_invalid_bytes(self) -> None:
        # Review 2, R2-3: validation listed the staged paths but read the files
        # on disk, so an editor saving good bytes over the file after staging
        # let the invalid staged bytes be committed.
        rel = "projects/hot/lessons/raced.md"
        real_stage = sync._stage

        def editor_saves(root: Path, op: sync.Op) -> Path:
            index = real_stage(root, op)
            (self.a / rel).write_bytes(record(rel, "saved by the editor"))
            return index

        head = git(self.a, "rev-parse", "HEAD")
        with patch.object(sync, "_stage", side_effect=editor_saves):
            with self.assertRaises(MemoryVaultError) as raised:
                sync.put_project(self.a, "hot", "lessons/raced.md", b"---\nnot: closed\n")
        self.assertIn("would make the vault invalid", str(raised.exception))
        self.assertEqual(head, git(self.a, "rev-parse", "HEAD"))

    def test_local_git_normalization_cannot_change_a_receipted_payload(self) -> None:
        git(self.a, "config", "core.autocrlf", "input")
        rel = at("hot", "lessons/crlf.md")
        desired = record(rel, "requested bytes").replace(b"\n", b"\r\n")
        op = sync.put_project(self.a, "hot", "lessons/crlf.md", desired)
        raw = subprocess.check_output(["git", "-C", str(self.a), "show", f"{op.commit}:{rel}"])
        self.assertEqual(desired, raw)
        self.assertEqual(desired, (self.a / rel).read_bytes())
        self.put(self.b, "alpha", "lessons/l0.md", "independent remote edit")
        sync.sync(self.b)
        result = sync.sync(self.a)
        self.assertEqual([op.id], result.applied)
        self.assertEqual([], sync.pending(self.a))
        raw = subprocess.check_output(["git", "-C", str(self.fleet.origin), "show", f"main:{rel}"])
        self.assertEqual(desired, raw)
        self.assertEqual(desired, (self.a / rel).read_bytes())

    def test_checkout_attributes_cannot_substitute_bytes_during_candidate_validation(self) -> None:
        rel = at("hot", "lessons/substitution.md")
        desired = record(rel, "keep identifier", "The literal identifier is $Id$.")
        (self.a / ".git/info/attributes").write_text("*.md ident\n")
        measured = []
        measure = sync._measure

        def observe(tree, report):
            if (tree / rel).exists():
                measured.append((tree / rel).read_bytes())
            return measure(tree, report)

        with patch.object(sync, "_measure", side_effect=observe):
            try:
                op = sync.put_project(self.a, "hot", "lessons/substitution.md", desired)
            except MemoryVaultError:
                self.assertEqual([], sync.pending(self.a))
                self.assertFalse((self.a / rel).exists())
            else:
                self.assertEqual([desired], measured)
                self.assertEqual(desired, git(self.a, "show", f"{op.commit}:{rel}").encode())

    def test_the_users_staging_never_enters_an_engine_commit(self) -> None:
        # An Obsidian layout file the user staged: device state, so it does
        # not pause automation, and it must not ride along in a memory commit.
        layout = self.a / ".obsidian/workspace.json"
        layout.parent.mkdir()
        layout.write_text("{}\n")
        git(self.a, "add", ".obsidian/workspace.json")
        op = self.put(self.a, "hot", "lessons/clean.md", "clean")
        changed = git(self.a, "diff-tree", "--no-commit-id", "--name-only", "-r", op.commit or "")
        self.assertEqual(["projects/hot/lessons/clean.md"], changed.split())
        self.assertIn(".obsidian/workspace.json", git(self.a, "diff", "--cached", "--name-only"))

    def test_deleting_a_record_another_record_supersedes_is_refused(self) -> None:
        target = validate(self.a).records
        lesson = next(r for r in target if r.path == "projects/hot/lessons/l0.md")
        text = record(at("hot", "lessons/newer.md"), "newer").decode()
        text = text.replace("tags: []", f"tags: []\nsupersedes: [{lesson.id}]")
        superseded = (
            (self.a / lesson.path).read_text().replace("status: accepted", "status: superseded")
        )
        sync.change_project(
            self.a,
            "hot",
            [
                ("projects/hot/lessons/newer.md", text.encode()),
                (lesson.path, superseded.encode()),
            ],
        )
        with self.assertRaises(MemoryVaultError) as raised:
            sync.delete_project(self.a, "hot", "lessons/l0.md")
        self.assertIn("MEMORY_SUPERSEDES_TARGET", str(raised.exception))
        self.assertTrue((self.a / lesson.path).exists())
        self.assertEqual("", git(self.a, "status", "--porcelain"))

    def test_writing_into_a_forgotten_project_is_refused(self) -> None:
        sync.forget_project(self.a, "alpha")
        with self.assertRaises(MemoryVaultError) as raised:
            self.put(self.a, "alpha", "lessons/again.md", "again")
        self.assertIn("MEMORY_PROJECT_IDENTITY", str(raised.exception))
        self.assertFalse((self.a / "projects/alpha").exists())

    def test_a_replayed_write_that_would_break_the_vault_becomes_a_conflict(self) -> None:
        sync.forget_project(self.a, "alpha")
        sync.sync(self.a)
        # B had not seen the forget; its write is valid where it was made.
        op = self.put(self.b, "alpha", "lessons/late.md", "late")
        result = sync.sync(self.b)
        self.assertEqual([op.id], [c["op"] for c in result.conflicts])
        self.assertIn("invalid", result.conflicts[0]["reason"])
        self.assertFalse(self.remote_has("projects/alpha/lessons/late.md"))
        self.assertEqual([], [f for f in validate(self.b).findings if f.severity == "error"])
        ref = result.conflicts[0]["recovery_ref"]
        self.assertEqual(0, subprocess.run(["git", "-C", str(self.b), "rev-parse", ref]).returncode)


class OldVaultTests(SafetyTestCase):
    def test_sync_refuses_an_older_vault_before_anything_moves(self) -> None:
        # Review 2: sync fetched and reset before any schema check.
        marker = self.a / ".meta/vault.json"
        marker.write_text('{"agentbot_memory_schema": 2}\n')
        head = git(self.a, "rev-parse", "HEAD")
        with patch.object(sync, "_git", side_effect=AssertionError("git ran")):
            with self.assertRaises(MemoryVaultError) as raised:
                sync.sync(self.a)
        self.assertIn("not supported", str(raised.exception))
        self.assertEqual(head, git(self.a, "rev-parse", "HEAD"))


class TimeoutTests(SafetyTestCase):
    def test_a_hung_fetch_is_offline_not_a_crash(self) -> None:
        real_run = subprocess.run

        def hang_on_fetch(command, *args, **kwargs):
            if "fetch" in command:
                raise subprocess.TimeoutExpired(command, 120)
            return real_run(command, *args, **kwargs)

        self.put(self.a, "hot", "lessons/offline.md", "offline")
        with patch.object(sync.subprocess, "run", side_effect=hang_on_fetch):
            result = sync.sync(self.a)
        self.assertEqual("offline", result.state)
        self.assertEqual(1, len(sync.pending(self.a)))


class ProjectIdentityTests(SafetyTestCase):
    """M-R2: a folder name is not an identity; the registry ID is."""

    def register(self, root: Path, origin: str, project_id: str) -> None:
        sync.register_origin(root, origin, "app", project_id)
        sync.put_project(root, "app", "project.md", project_md(project_id, "app", origin))

    def test_a_losing_registration_writes_nothing_into_the_winners_project(self) -> None:
        winner, loser = (
            "a0a0a0a0-0000-4000-8000-000000000001",
            "b0b0b0b0-0000-4000-8000-000000000002",
        )
        self.register(self.a, "https://github.com/me/app", winner)
        # B, offline, registers a different repository with the same name.
        self.register(self.b, "https://github.com/other/app", loser)
        note = self.put(self.b, "app", "lessons/secret-plan.md", "the other repository's note")
        sync.sync(self.a)
        result = sync.sync(self.b)
        self.assertIn(note.id, [c["op"] for c in result.conflicts])
        self.assertEqual(3, len(result.conflicts))  # the registry entry, project.md, and the note
        self.assertFalse(self.remote_has("projects/app/lessons/secret-plan.md"))
        hub = git(self.fleet.origin, "show", "main:projects/app/project.md")
        self.assertIn(winner, hub)
        self.assertEqual([], [f for f in validate(self.b).findings if f.severity == "error"])

    def test_the_winner_cannot_resolve_the_losers_note_as_its_own(self) -> None:
        winner, loser = (
            "a0a0a0a0-0000-4000-8000-000000000001",
            "b0b0b0b0-0000-4000-8000-000000000002",
        )
        self.register(self.a, "https://github.com/me/app", winner)
        self.register(self.b, "https://github.com/other/app", loser)
        note = self.put(self.b, "app", "lessons/secret-plan.md", "the other repository's note")
        sync.sync(self.a)
        sync.sync(self.b)
        repo = Path(self._tmp.name) / "app"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/me/app"],
            check=True,
        )
        config = Path(self._tmp.name) / "config"
        for keep in ("mine", "theirs"):
            with self.subTest(keep=keep), self.assertRaises(MemoryVaultError) as raised:
                autosync.resolve(self.b, config, note.id, keep, cwd=repo)
            self.assertIn("another project", str(raised.exception))
        self.assertFalse((self.b / "projects/app/lessons/secret-plan.md").exists())

    def test_one_repository_registered_twice_can_discard_its_losing_writes(self) -> None:
        # Two clones registered the same repository under different IDs; the
        # loser's project.md was left as a conflict no registered project owned.
        winner, loser = (
            "a0a0a0a0-0000-4000-8000-000000000001",
            "b0b0b0b0-0000-4000-8000-000000000002",
        )
        self.register(self.a, "https://github.com/me/app", winner)
        self.register(self.b, "https://github.com/me/app", loser)
        sync.sync(self.a)
        lost = sync.sync(self.b).conflicts
        hub = next(c for c in lost if c["path"] == "projects/app/project.md")
        repo = Path(self._tmp.name) / "app"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/me/app"],
            check=True,
        )
        config = Path(self._tmp.name) / "config"
        with self.assertRaises(MemoryVaultError) as raised:
            autosync.resolve(self.b, config, hub["op"], "mine", cwd=repo)
        self.assertIn("another project", str(raised.exception))
        result = autosync.resolve(self.b, config, hub["op"], "theirs", cwd=repo)
        self.assertEqual(("theirs", None), (result["kept"], result["resolution_op"]))
        self.assertIn(winner, (self.b / "projects/app/project.md").read_text())


class ConflictScopeTests(SafetyTestCase):
    def repo(self, origin: str) -> Path:
        path = Path(self._tmp.name) / origin.rsplit("/", 1)[-1]
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
        return path

    def alpha_conflict(self) -> dict:
        self.put(self.a, "alpha", "lessons/l0.md", "A's edit")
        sync.sync(self.a)
        self.put(self.b, "alpha", "lessons/l0.md", "B's edit")
        (conflict,) = sync.sync(self.b).conflicts
        return conflict

    def test_a_conflict_is_resolved_only_from_its_own_project(self) -> None:
        conflict = self.alpha_conflict()
        config = Path(self._tmp.name) / "config"
        hot = self.repo("https://github.com/fixture/hot.git")
        for keep in ("mine", "theirs"):
            with self.subTest(keep=keep), self.assertRaises(MemoryVaultError) as raised:
                autosync.resolve(self.b, config, conflict["op"], keep, cwd=hot)
            self.assertIn("belongs to project alpha", str(raised.exception))
        alpha = self.repo("https://github.com/fixture/alpha.git")
        resolved = autosync.resolve(self.b, config, conflict["op"], "mine", cwd=alpha)
        self.assertIsNotNone(resolved["resolution_op"])

    def test_keep_mine_for_a_core_approval_uses_the_core_path(self) -> None:
        # M-R8: approvals are core multi-operations with no project.
        core = "core/lessons/c1.md"
        sync.change_core(self.a, [(core, record(core, "A's approval"))], tier="core")
        sync.sync(self.a)
        sync.change_core(self.b, [(core, record(core, "B's approval"))], tier="core")
        (conflict,) = sync.sync(self.b).conflicts
        self.assertEqual("human", conflict["resolver"])
        autosync.resolve(self.b, Path(self._tmp.name) / "config", conflict["op"], "mine")
        self.assertEqual(record(core, "B's approval"), (self.b / core).read_bytes())


class LimitTests(SafetyTestCase):
    """M-R9: the maintenance limits hold for replay and lower-level writes too."""

    def fill(self, project: str, live: int) -> None:
        """Bring a project to `live` accepted records, pushed like any other change."""
        count = len(
            [r for r in validate(self.a).records if r.path.startswith(f"projects/{project}/")]
        )
        for n in range(live - count):
            rel = f"lessons/fill-{n:02}.md"
            (self.a / at(project, rel)).write_bytes(record(at(project, rel), f"fill {n}"))
        git(self.a, "add", "-A")
        git(self.a, "commit", "-qm", "fill")
        git(self.a, "push", "-q", "origin", "HEAD:main")
        sync.sync(self.b)

    def test_a_write_past_the_pool_limit_is_refused_at_any_level(self) -> None:
        self.fill("beta", 64)
        with self.assertRaises(MemoryVaultError) as raised:
            self.put(self.a, "beta", "lessons/one-more.md", "one more")
        self.assertIn("65 live records", str(raised.exception))

    def test_two_machines_cannot_together_pass_the_pool_limit(self) -> None:
        self.fill("beta", 63)
        self.put(self.a, "beta", "lessons/from-a.md", "from A")
        second = self.put(self.b, "beta", "lessons/from-b.md", "from B")
        sync.sync(self.a)
        result = sync.sync(self.b)
        self.assertEqual([second.id], [c["op"] for c in result.conflicts])
        self.assertIn("64", result.conflicts[0]["reason"])
        self.assertFalse(self.remote_has("projects/beta/lessons/from-b.md"))

    def test_the_same_text_from_two_machines_is_kept_once(self) -> None:
        text = "Deploys need the staging flag."
        sync.put_project(
            self.a, "hot", "lessons/a.md", record(at("hot", "lessons/a.md"), "A", text)
        )
        second = sync.put_project(
            self.b, "hot", "lessons/b.md", record(at("hot", "lessons/b.md"), "B", text)
        )
        sync.sync(self.a)
        result = sync.sync(self.b)
        self.assertEqual([second.id], [c["op"] for c in result.conflicts])
        self.assertIn("repeats the text", result.conflicts[0]["reason"])


if __name__ == "__main__":
    unittest.main()
