"""Set up, check and remove the Azure service on a Mac.

The service runs as a hidden account, so it cannot read a checkout in the
user's home. Setup packs the broker's few modules and its Python packages into
one archive, and a short script run with `sudo` copies that to a folder only
root can change. The script uses the system's own tools and nothing from the
checkout, and refuses an archive that is not the one it was told to expect.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import io
import os
import plistlib
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path

from .azure_broker import MAC_SERVICE_USER, BrokerError, check_installation, socket_path

INSTALL_PARENT = Path("/Library/Application Support/Agentbot")
MODULES = (
    "__init__",
    "azure_aks_ops",
    "azure_broker",
    "azure_daemon",
    "azure_devops_ops",
    "azure_operations",
    "azure_read_ops",
)
RUNNER = """import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(here, "code"), os.path.join(here, "packages")]

from src.azure_daemon import main

sys.exit(main())
"""

_PRELUDE = """set -eu
umask 022
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
dest=$1 label=$2 name=$3
plist="/Library/LaunchDaemons/$label.plist"
parent=$(dirname "$dest")
case "$dest" in "/Library/Application Support/Agentbot/azure-"[0-9]*) ;; *) exit 64 ;; esac
"""

SETUP_SCRIPT = (
    _PRELUDE
    + """payload=$4 digest=$5
if ! dscl . -read "/Users/$name" UniqueID >/dev/null 2>&1; then
	dscl . -delete "/Groups/$name" >/dev/null 2>&1 || true
	taken=$({ dscl . -list /Users UniqueID; dscl . -list /Groups PrimaryGroupID; } | awk '{ print $NF }')
	id=499
	while printf '%s\\n' "$taken" | grep -qx "$id"; do
		id=$((id - 1))
		[ "$id" -ge 450 ] || { echo 'No free system account number' >&2; exit 1; }
	done
	dscl . -create "/Groups/$name"
	dscl . -create "/Groups/$name" RealName 'Agentbot Azure'
	dscl . -create "/Groups/$name" Password '*'
	dscl . -create "/Groups/$name" PrimaryGroupID "$id"
	dscl . -create "/Users/$name"
	dscl . -create "/Users/$name" RealName 'Agentbot Azure'
	dscl . -create "/Users/$name" Password '*'
	dscl . -create "/Users/$name" UserShell /usr/bin/false
	dscl . -create "/Users/$name" NFSHomeDirectory /var/empty
	dscl . -create "/Users/$name" IsHidden 1
	dscl . -create "/Users/$name" PrimaryGroupID "$id"
	dscl . -create "/Users/$name" UniqueID "$id"
fi
uid=$(id -u "$name")
if [ "$uid" -lt 450 ] || [ "$uid" -gt 499 ]; then
	echo "The account $name exists and is not Agentbot's" >&2
	exit 1
fi
mkdir -p "$parent"
chown root:wheel "$parent"
chmod 755 "$parent"
work=$(mktemp -d "$parent/new.XXXXXX")
trap 'rm -rf "$work"' EXIT
cp "$payload" "$work/payload.tar"
if [ "$(shasum -a 256 <"$work/payload.tar" | cut -d ' ' -f 1)" != "$digest" ]; then
	echo 'The files changed during setup; nothing was installed' >&2
	exit 1
fi
mkdir "$work/app"
tar -xf "$work/payload.tar" -C "$work/app"
printf '%s\\n' "$digest" >"$work/app/version"
chown -R root:wheel "$work/app"
chmod -R u=rwX,go=rX "$work/app"
plutil -lint -s "$work/app/service.plist"
launchctl bootout "system/$label" 2>/dev/null || true
rm -rf "$dest"
mv "$work/app" "$dest"
install -o root -g wheel -m 644 "$dest/service.plist" "$plist"
launchctl enable "system/$label"
# The old service can take a moment to go.
tries=0
until launchctl bootstrap system "$plist" 2>"$work/error"; do
	tries=$((tries + 1))
	[ "$tries" -lt 10 ] || { cat "$work/error" >&2; exit 1; }
	sleep 1
done
"""
)

REMOVE_SCRIPT = (
    _PRELUDE
    + """socket=$4
launchctl bootout "system/$label" 2>/dev/null || true
rm -f "$plist" "$socket"
rm -rf "$dest"
for other in "$parent"/azure-*; do
	[ ! -e "$other" ] || exit 0
done
rmdir "$parent" 2>/dev/null || true
dscl . -delete "/Users/$name" 2>/dev/null || true
dscl . -delete "/Groups/$name" 2>/dev/null || true
if id "$name" >/dev/null 2>&1; then
	echo "The account $name could not be deleted" >&2
	exit 1
fi
"""
)

Run = Callable[[list[str]], int]


def label(owner: int) -> str:
    return f"com.agentbot.azure.{owner}"


def install_directory(owner: int) -> Path:
    return INSTALL_PARENT / f"azure-{owner}"


def service_definition(owner: int, python: Path, socket: Path) -> bytes:
    return plistlib.dumps(
        {
            "Label": label(owner),
            "UserName": MAC_SERVICE_USER,
            "GroupName": MAC_SERVICE_USER,
            "ProgramArguments": [
                str(python), "-I", "-B", str(install_directory(owner) / "run.py"), "--owner", str(owner),
            ],
            "Sockets": {
                "Listener": {"SockPathName": str(socket), "SockPathOwner": owner, "SockPathMode": 0o600}
            },
            "WorkingDirectory": "/",
            "Umask": 0o077,
            "SoftResourceLimits": {"Core": 0},
            "HardResourceLimits": {"Core": 0},
        }
    )


def base_python() -> Path:
    """The interpreter behind Agentbot's own environment, outside the user's home."""
    python = Path(getattr(sys, "_base_executable", "") or sys.executable)
    if Path.home().resolve() in python.resolve().parents:
        raise BrokerError(-32603, f"{python} is in your home folder, which the Azure service cannot read")
    return python


def _package_files(name: str) -> dict[str, bytes]:
    """A package and everything it needs, as installed in Agentbot's environment."""
    files: dict[str, bytes] = {}
    waiting, seen = [name], set()
    while waiting:
        current = re.sub(r"[-_.]+", "-", waiting.pop()).lower()
        if current in seen:
            continue
        seen.add(current)
        try:
            distribution = importlib.metadata.distribution(current)
        except importlib.metadata.PackageNotFoundError:
            continue  # only for another Python or system
        for entry in distribution.files or ():
            if ".." in entry.parts or "__pycache__" in entry.parts or entry.is_absolute():
                continue
            files[f"packages/{entry.as_posix()}"] = Path(str(distribution.locate_file(entry))).read_bytes()
        for requirement in distribution.requires or ():
            wanted, _, marker = requirement.partition(";")
            found = re.match(r"[A-Za-z0-9._-]+", wanted.strip())
            if found and "extra" not in marker:
                waiting.append(found.group(0))
    return files


def payload(root: Path, owner: int) -> bytes:
    """What the service needs, as one archive that is the same for the same input."""
    files = {
        "run.py": RUNNER.encode(),
        "service.plist": service_definition(owner, base_python(), socket_path()),
        **{f"code/src/{name}.py": (root / "src" / f"{name}.py").read_bytes() for name in MODULES},
        **_package_files("httpx"),
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(files):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(files[name]), 0o644
            archive.addfile(entry, io.BytesIO(files[name]))
    return buffer.getvalue()


def state(root: Path, owner: int | None = None) -> str:
    """Whether the service is `missing`, `outdated` or `current`."""
    owner = os.getuid() if owner is None else owner
    try:
        installed = (install_directory(owner) / "version").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "missing"
    return "current" if installed == hashlib.sha256(payload(root, owner)).hexdigest() else "outdated"


def _run(command: list[str]) -> int:
    return subprocess.run(command, check=False).returncode


def _as_root(script: str, *arguments: str, run: Run) -> None:
    owner = os.getuid()
    if owner == 0:
        raise BrokerError(-32603, "Run this from your own account, not as root")
    fixed = (str(install_directory(owner)), label(owner), MAC_SERVICE_USER)
    code = run(["/usr/bin/sudo", "--", "/bin/sh", "-c", script, "agentbot-azure", *fixed, *arguments])
    if code != 0:
        raise BrokerError(-32603, "The Azure service was not changed completely; run the command again")


def setup(root: Path, *, run: Run = _run) -> None:
    check_installation(root)
    data = payload(root, os.getuid())
    with tempfile.TemporaryDirectory(prefix="agentbot-azure-") as directory:
        archive = Path(directory) / "payload.tar"
        archive.write_bytes(data)
        _as_root(SETUP_SCRIPT, str(archive), hashlib.sha256(data).hexdigest(), run=run)


def remove(*, run: Run = _run) -> None:
    _as_root(REMOVE_SCRIPT, str(socket_path()), run=run)
