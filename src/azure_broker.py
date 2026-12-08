"""Hold an Azure access token where agents cannot read it, and serve fixed reads.

The user starts the broker from their own terminal with `agentbot azure
unlock`. It marks itself non-dumpable before it reads the token, so other
processes of the same user can neither trace it nor read its memory or
environment, keeps the token only in memory, and answers on a private Unix
socket. It sends nothing but the requests `azure_read_ops` builds, and exits
shortly before the token expires.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from .azure_read_ops import (
    API_VERSIONS,
    ARM_ORIGIN,
    MAX_RESPONSE_BYTES,
    ArmRequest,
    AzureReadError,
    TokenInfo,
    build_request,
    latest_stable_api_version,
    redact_secrets,
    token_info,
)

PR_SET_DUMPABLE = 4
MAX_MESSAGE_BYTES = 65_536
EXPIRY_MARGIN_SECONDS = 60
LOCKED_MESSAGE = (
    "Azure is locked. In your own terminal (no agent session), run "
    "`agentbot azure unlock`; see agentbot/docs/azure-read.md."
)
_PEER_CREDENTIALS = struct.Struct("3i")


class BrokerUnavailableError(RuntimeError):
    """No broker is running, or it did not answer."""


class BrokerError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def runtime_directory(environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_RUNTIME_DIR", "")
    if base and Path(base).is_absolute():
        return Path(base) / "agentbot"
    return Path(f"/tmp/agentbot-{os.getuid()}")


def socket_path(environ: Mapping[str, str] | None = None) -> Path:
    return runtime_directory(environ) / "azure.sock"


def _private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise BrokerError(-32603, f"{path} must be a private directory owned by you (mode 700)")
    return path


def make_non_dumpable() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not protect the broker's memory")


def _azure_message(response: httpx.Response, body: bytes) -> str:
    try:
        error = json.loads(body).get("error", {})
        code, message = str(error.get("code", "")), str(error.get("message", ""))
    except (ValueError, AttributeError):
        code, message = "", ""
    detail = f"{code}: {message}".strip(": ")[:500]
    return f" ({detail})" if detail else ""


class AzureBroker:
    def __init__(
        self,
        token: str,
        info: TokenInfo,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._token = token
        self.info = info
        self._clock = clock
        self._client = httpx.AsyncClient(
            base_url=ARM_ORIGIN, follow_redirects=False, timeout=60, transport=transport
        )
        self._providers: dict[str, object] = {}
        self.stopped = asyncio.Event()

    async def close(self) -> None:
        await self._client.aclose()

    def seconds_left(self) -> float:
        return self.info.expires_at - EXPIRY_MARGIN_SECONDS - self._clock()

    async def handle(self, message: object) -> dict[str, Any]:
        if not isinstance(message, dict):
            return {"ok": False, "code": -32600, "message": "Invalid broker request"}
        operation = message.get("op")
        if operation == "status":
            return {
                "ok": True,
                "result": {
                    "expires_at": self.info.expires_at,
                    "tenant_id": self.info.tenant_id,
                    "account": self.info.account,
                },
            }
        if operation == "lock":
            self.stopped.set()
            return {"ok": True, "result": "locked"}
        if operation != "call":
            return {"ok": False, "code": -32600, "message": "Invalid broker request"}
        if self.seconds_left() <= 0:
            self.stopped.set()
            return {"ok": False, "code": -32000, "message": LOCKED_MESSAGE}
        try:
            request = build_request(str(message.get("name")), message.get("arguments"))
        except AzureReadError as error:
            return {"ok": False, "code": -32602, "message": str(error)}
        try:
            return {"ok": True, "result": redact_secrets(await self._send(request))}
        except BrokerError as error:
            return {"ok": False, "code": error.code, "message": str(error)}
        except httpx.HTTPError:
            return {"ok": False, "code": -32000, "message": "Azure could not be reached"}

    async def _api_version_for(self, path: str, type_path: str) -> str:
        subscription = path.split("/")[2]
        namespace, _, types = type_path.partition("/")
        key = f"{subscription}/{namespace}".lower()
        if key not in self._providers:
            self._providers[key] = await self._get_json(
                f"/subscriptions/{subscription}/providers/{namespace}",
                (("api-version", API_VERSIONS["providers"]),),
            )
        candidates = types.split("/")
        version = None
        # A child such as virtualMachines/instanceView is not always a
        # registered type; fall back to its nearest registered parent.
        while candidates and version is None:
            version = latest_stable_api_version(self._providers[key], "/".join(candidates))
            candidates.pop()
        if version is None:
            raise BrokerError(-32000, f"No API version found for {namespace}/{types}; pass api_version")
        return version

    async def _send(self, request: ArmRequest) -> object:
        query = request.query
        if request.resolve_api_version_for is not None:
            version = await self._api_version_for(request.path, request.resolve_api_version_for)
            query = (("api-version", version),)
        if request.method == "POST":
            return await self._request("POST", request.path, query, request.body)
        return await self._get_json(request.path, query)

    async def _get_json(self, path: str, query: tuple[tuple[str, str], ...]) -> object:
        return await self._request("GET", path, query, None)

    async def _request(
        self,
        method: str,
        path: str,
        query: tuple[tuple[str, str], ...],
        body: dict[str, Any] | None,
    ) -> object:
        outgoing = self._client.build_request(
            method,
            path,
            params=query,
            json=body,
            headers={"Authorization": f"Bearer {self._token}"},
        )
        if outgoing.url.scheme != "https" or outgoing.url.host != "management.azure.com":
            raise BrokerError(-32603, "Refused a request outside Azure Resource Manager")
        if method not in ("GET", "POST") or (
            method == "POST" and outgoing.url.path != "/providers/Microsoft.ResourceGraph/resources"
        ):
            raise BrokerError(-32603, "Refused a request that is not a read")
        response = await self._client.send(outgoing, stream=True)
        try:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise BrokerError(-32004, "Azure response limit exceeded; narrow the request")
                chunks.append(chunk)
        finally:
            await response.aclose()
        data = b"".join(chunks)
        status = response.status_code
        if 300 <= status < 400:
            raise BrokerError(-32000, "Azure returned a redirect, which is not followed")
        if status == 401:
            raise BrokerError(-32000, "The Azure token expired or was revoked; unlock again")
        if status == 403:
            raise BrokerError(
                -32000,
                "The account cannot read this; an empty or missing result can mean the same"
                + _azure_message(response, data),
            )
        if status == 429:
            retry = response.headers.get("Retry-After", "a few")
            raise BrokerError(-32000, f"Azure is throttling requests; retry after {retry} seconds")
        if status >= 400:
            raise BrokerError(-32000, f"Azure returned HTTP {status}" + _azure_message(response, data))
        try:
            return json.loads(data) if data else {}
        except ValueError:
            raise BrokerError(-32000, "Azure returned a response that is not JSON") from None


def _peer_is_self(writer: asyncio.StreamWriter) -> bool:
    connection = writer.get_extra_info("socket")
    if connection is None:
        return False
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CREDENTIALS.size)
    except OSError:
        return False
    _pid, uid, _gid = _PEER_CREDENTIALS.unpack(raw)
    return bool(uid == os.getuid())


async def serve(broker: AzureBroker, path: Path, *, ready: Callable[[], None] | None = None) -> None:
    async def on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if not _peer_is_self(writer):
                return
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            reply = await broker.handle(message)
            writer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            await writer.drain()
        except (asyncio.TimeoutError, asyncio.LimitOverrunError, ValueError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    _private_directory(path.parent)
    previous = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(on_connection, path=str(path), limit=MAX_MESSAGE_BYTES)
    finally:
        os.umask(previous)
    identity = path.stat().st_ino
    loop = asyncio.get_running_loop()
    loop.call_later(max(0.0, broker.seconds_left()), broker.stopped.set)
    if ready is not None:
        ready()
    try:
        async with server:
            await broker.stopped.wait()
    finally:
        await broker.close()
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_ino == identity:
                path.unlink()


def request_sync(message: Mapping[str, Any], *, path: Path | None = None, timeout: float = 5) -> object:
    """Send one message to the broker and return its result (blocking)."""
    target = path or socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(target))
            connection.sendall(json.dumps(message).encode("utf-8") + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = connection.recv(65_536)
                if not chunk:
                    break
                data += chunk
                if len(data) > MAX_RESPONSE_BYTES * 2:
                    raise BrokerUnavailableError("The broker reply was too large")
    except OSError as error:
        raise BrokerUnavailableError(LOCKED_MESSAGE) from error
    return _result(data)


async def request(message: Mapping[str, Any], *, path: Path | None = None, timeout: float = 90) -> object:
    """Send one message to the broker and return its result."""
    target = path or socket_path()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(target), limit=MAX_RESPONSE_BYTES * 2), timeout=5
        )
    except (FileNotFoundError, ConnectionRefusedError, asyncio.TimeoutError, OSError) as error:
        raise BrokerUnavailableError(LOCKED_MESSAGE) from error
    try:
        writer.write(json.dumps(message).encode("utf-8") + b"\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.readline(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.LimitOverrunError, ValueError, ConnectionError) as error:
        raise BrokerUnavailableError("The Azure broker did not answer") from error
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()
    return _result(data)


def _result(data: bytes) -> object:
    try:
        reply = json.loads(data)
    except ValueError:
        raise BrokerUnavailableError("The Azure broker did not answer") from None
    if not isinstance(reply, dict):
        raise BrokerUnavailableError("The Azure broker did not answer")
    if not reply.get("ok"):
        raise BrokerError(int(reply.get("code", -32000)), str(reply.get("message", "Azure read failed")))
    return reply.get("result")


def status(path: Path | None = None) -> dict[str, Any] | None:
    """The running broker's token summary, or None when locked."""
    try:
        result = request_sync({"op": "status"}, path=path, timeout=2)
    except (BrokerUnavailableError, BrokerError):
        return None
    return result if isinstance(result, dict) else None


def lock(path: Path | None = None) -> bool:
    try:
        request_sync({"op": "lock"}, path=path, timeout=2)
    except (BrokerUnavailableError, BrokerError):
        return False
    target = path or socket_path()
    deadline = time.monotonic() + 5
    while target.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return True


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[1]


def check_installation(root: Path | None = None) -> None:
    """Refuse to unlock from a checkout with local changes or unpublished commits.

    An agent that edits Agentbot could make the next unlock leak the token.
    This catches local edits; it cannot catch a deliberate, disguised change.
    """
    repository = root or _repository_root()

    def git(*args: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(repository), *args],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if completed.returncode != 0:
            raise BrokerError(-32603, f"{repository} is not a Git checkout Agentbot can verify")
        return completed.stdout

    if git("status", "--porcelain", "--untracked-files=all").strip():
        raise BrokerError(
            -32603,
            f"{repository} has local changes; unlock refuses to run modified Agentbot code",
        )
    if not git("branch", "-r", "--contains", "HEAD").strip():
        raise BrokerError(
            -32603,
            f"{repository} is on a commit no remote branch contains; unlock refuses to run it",
        )


def start(token: str, *, root: Path | None = None, environ: Mapping[str, str] | None = None) -> TokenInfo:
    """Start a broker for `token` and return its summary once it is ready."""
    info = token_info(token)
    environ = os.environ if environ is None else environ
    lock(socket_path(environ))
    keep = ("PATH", "HOME", "XDG_RUNTIME_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "LANG")
    child_environment = {name: environ[name] for name in keep if name in environ}
    process = subprocess.Popen(
        [sys.executable, "-E", "-s", "-m", "src.azure_broker"],
        cwd=root or _repository_root(),
        env=child_environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if process.stdin is None or process.stdout is None:
        raise BrokerError(-32603, "The Azure broker did not start")
    process.stdin.write(json.dumps({"token": token}).encode("utf-8"))
    process.stdin.close()
    line = process.stdout.readline()
    process.stdout.close()
    # The launched process forks the broker and exits at once.
    process.wait(timeout=10)
    if line.strip() != b"ready":
        raise BrokerError(-32603, "The Azure broker did not start")
    return info


def _detach_output() -> None:
    devnull = os.open(os.devnull, os.O_RDWR)
    for descriptor in (0, 1, 2):
        os.dup2(devnull, descriptor)
    os.close(devnull)


def broker_main() -> int:
    make_non_dumpable()
    try:
        raw = json.loads(sys.stdin.buffer.read(MAX_MESSAGE_BYTES))
        token = raw["token"]
        info = token_info(token)
    except (ValueError, KeyError, TypeError, AzureReadError):
        return 2
    path = socket_path()
    if path.exists():
        if status(path) is not None:
            return 3
        path.unlink()
    # Detach from the launching command so it can exit; the flag survives
    # fork, but set it again in the process that holds the token from now on.
    if os.fork() != 0:
        os._exit(0)
    make_non_dumpable()

    def ready() -> None:
        sys.stdout.write("ready\n")
        sys.stdout.flush()
        _detach_output()

    asyncio.run(serve(AzureBroker(token, info), path, ready=ready))
    return 0


if __name__ == "__main__":
    raise SystemExit(broker_main())
