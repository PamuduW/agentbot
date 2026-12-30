"""Same-directory atomic text writes with flush, fsync, and replace."""

from __future__ import annotations

import errno
import fcntl
import functools
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import ParamSpec, TypeVar

DEFAULT_FILE_MODE = 0o644
BACKUP_SUFFIX = ".agentbot-backup"
LOCK_TIMEOUT_SECONDS = 10.0
CHANGED_ATTEMPTS = 3

_Result = TypeVar("_Result")
_Arguments = ParamSpec("_Arguments")


class ChangedOnDiskError(ValueError):
    """Another program saved the file between Agentbot's read and its write."""


def current_text(path: Path, *, encoding: str = "utf-8") -> str:
    """The file's text for `replacing`; a missing file reads as empty."""
    return path.read_text(encoding=encoding) if path.is_file() else ""


def retry_if_changed(action: Callable[_Arguments, _Result]) -> Callable[_Arguments, _Result]:
    """Start a read-merge-write again when another program saved in between."""

    @functools.wraps(action)
    def wrapper(*args: _Arguments.args, **kwargs: _Arguments.kwargs) -> _Result:
        for _ in range(CHANGED_ATTEMPTS - 1):
            try:
                return action(*args, **kwargs)
            except ChangedOnDiskError:
                continue
        return action(*args, **kwargs)

    return wrapper


@contextmanager
def directory_lock(directory: Path) -> Iterator[None]:
    """Let one Agentbot process at a time change files in ``directory``.

    The lock is on the directory itself, so it leaves no file behind. A
    filesystem without locks (a Windows mount) goes on without one.
    """
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in {errno.EWOULDBLOCK, errno.EACCES}:
                    break
                if time.monotonic() >= deadline:
                    raise ValueError(
                        f"another Agentbot run is still changing files in {directory}; "
                        "retry when it ends"
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def write_text_atomic(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    backup: bool = False,
    replacing: str | None = None,
) -> None:
    """Write ``text`` to ``path`` without leaving a truncated destination.

    The payload is completed in a same-directory temporary file, then moved
    onto ``path`` with ``os.replace``. A failure before replace leaves the
    original file untouched. ``backup=True`` copies an existing destination
    to ``{name}.agentbot-backup`` immediately before replace.

    ``replacing`` is the text the new one was made from. When the file no
    longer holds it, nothing is written and `ChangedOnDiskError` is raised:
    an agent saves its own settings while Agentbot runs.
    """
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing to write through a symlink: {path}")
    if path.exists() and not path.is_file():
        raise ValueError(f"destination is not a regular file: {path}")

    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.is_file()
    existing_mode = stat.S_IMODE(path.stat().st_mode) if existing else DEFAULT_FILE_MODE

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.agentbot-",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding=encoding, newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, existing_mode)
        if replacing is None:
            _replace(temporary, path, backup=backup and existing)
        else:
            with directory_lock(path.parent):
                if current_text(path, encoding=encoding) != replacing:
                    raise ChangedOnDiskError(
                        f"{path} changed while Agentbot was updating it; "
                        "the other change was kept. Run the command again"
                    )
                _replace(temporary, path, backup=backup and existing)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        if temporary.exists():
            temporary.unlink()


def _replace(temporary: Path, path: Path, *, backup: bool) -> None:
    if backup:
        shutil.copy2(path, path.with_name(f"{path.name}{BACKUP_SUFFIX}"))
    os.replace(temporary, path)
