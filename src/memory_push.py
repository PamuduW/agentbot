"""Scan Markdown blobs in the local commits described by Git's pre-push input."""

from __future__ import annotations

import os
import re
import select
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO

from .memory import IGNORED_PREFIXES, MAX_FILE_BYTES, MemoryVaultError, scan_secrets

MAX_INPUT = 64 * 1024
MAX_REFS = 64
MAX_COMMITS = 256
MAX_TREE_BYTES = 16 * 1024 * 1024
MAX_BLOB_BYTES = 32 * 1024 * 1024
MAX_BLOBS = 4096
SECONDS = 30


def _git(root: Path, *args: str, limit: int, deadline: float) -> bytes:
    """Cap output while Git produces it. Never relay blob bytes or Git stderr."""
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_GRAFT_FILE": os.devnull}
    try:
        with subprocess.Popen(
            ["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env,
        ) as child:
            assert child.stdout is not None
            data = bytearray()
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([child.stdout], [], [], remaining)[0]:
                        raise MemoryVaultError("outgoing history scan timed out")
                    chunk = os.read(child.stdout.fileno(), min(65536, limit + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        raise MemoryVaultError("outgoing history exceeds the scan size limit")
                if child.wait(timeout=max(0, deadline - time.monotonic())):
                    raise MemoryVaultError("Git could not verify local outgoing history")
            finally:
                if child.poll() is None:
                    child.kill()
    except (OSError, subprocess.TimeoutExpired):
        raise MemoryVaultError("Git could not finish the outgoing history scan") from None
    return bytes(data)


def scan_outgoing(root: Path, stream: BinaryIO, acknowledge: Iterable[str] = ()) -> None:
    data = stream.read(MAX_INPUT + 1)
    lines = data.splitlines()
    if len(data) > MAX_INPUT or len(lines) > MAX_REFS:
        raise MemoryVaultError("pre-push ref input exceeds the scan limit")
    if not lines:
        return

    deadline = time.monotonic() + SECONDS

    def git(*args: str, limit: int = 256) -> bytes:
        return _git(root, *args, limit=limit, deadline=deadline)

    algorithm = git("rev-parse", "--show-object-format").strip()
    width = {b"sha1": 40, b"sha256": 64}.get(algorithm)
    if width is None:
        raise MemoryVaultError("unknown Git object format")
    oid = re.compile(rb"[a-f0-9]{%d}" % width)
    zero = b"0" * width
    commits: set[bytes] = set()
    complete = False
    for line in lines:
        fields = line.split(b" ")
        if len(fields) != 4:
            raise MemoryVaultError("malformed pre-push ref input")
        local_ref, local, remote_ref, remote = fields
        if (not local_ref or not remote_ref.startswith(b"refs/")
                or not oid.fullmatch(local) or not oid.fullmatch(remote)
                or (local == zero) != (local_ref == b"(delete)")
                or (local == remote == zero) or any(c < 33 or c == 127 for c in local_ref + remote_ref)):
            raise MemoryVaultError("malformed pre-push ref input")
        git("check-ref-format", os.fsdecode(remote_ref))
        if local == zero:
            # A deletion sends no objects.
            continue
        if not complete:
            if git("rev-parse", "--is-shallow-repository").strip() != b"false":
                raise MemoryVaultError("outgoing history requires a complete local checkout")
            complete = True
        revisions = [local.decode() + "^{commit}"]
        if remote != zero:
            revisions.append("^" + remote.decode() + "^{commit}")
        listing = git("rev-list", f"--max-count={MAX_COMMITS + 1}", *revisions, "--",
                      limit=(width + 1) * (MAX_COMMITS + 1))
        commits.update(listing.splitlines())
        if len(commits) > MAX_COMMITS:
            raise MemoryVaultError("outgoing history exceeds the commit scan limit")

    scanned: set[bytes] = set()
    tree_budget = MAX_TREE_BYTES
    blob_budget = MAX_BLOB_BYTES
    for commit in sorted(commits):
        tree = git("ls-tree", "-r", "-z", commit.decode(), limit=tree_budget)
        tree_budget -= len(tree)
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            metadata, filename = entry.split(b"\t", 1)
            path = os.fsdecode(filename)
            if not path.endswith(".md") or path.startswith((*IGNORED_PREFIXES, "exports/")):
                continue
            mode, kind, blob = metadata.split()
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                raise MemoryVaultError("outgoing Markdown is not a regular file")
            if blob in scanned:
                continue
            if len(scanned) >= MAX_BLOBS:
                raise MemoryVaultError("outgoing history exceeds the blob scan limit")
            scanned.add(blob)
            content = git("cat-file", "blob", blob.decode(), limit=min(blob_budget, MAX_FILE_BYTES))
            blob_budget -= len(content)
            try:
                text = content.decode("utf-8")
            except UnicodeError:
                raise MemoryVaultError("outgoing Markdown is not UTF-8") from None
            for finding in scan_secrets("outgoing Markdown", text):
                if finding.severity == "error" or finding.rule not in acknowledge:
                    raise MemoryVaultError(
                        f"outgoing commit {commit[:12].decode()} blocked by {finding.rule}"
                    )
