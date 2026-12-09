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
import base64
import contextlib
import ctypes
import json
import os
import re
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .azure_aks_ops import AKS_HOST_SUFFIX, ALLOWED_PATH, CREDENTIAL_API_VERSION
from .azure_devops_ops import DEVOPS_ORIGIN, organization
from .azure_operations import ALL as OPERATIONS
from .azure_operations import shape
from .azure_read_ops import (
    API_VERSIONS,
    ARM_ORIGIN,
    MAX_RESPONSE_BYTES,
    SERVICE_LABELS,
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
        if isinstance(error, dict):
            code, message = str(error.get("code", "")), str(error.get("message", ""))
        else:
            code, message = "", str(json.loads(body).get("message", ""))
    except (ValueError, AttributeError):
        code, message = "", ""
    detail = f"{code}: {message}".strip(": ")[:500]
    return f" ({detail})" if detail else ""


@dataclass(frozen=True)
class Unlock:
    """Validated tokens, by service, and what to tell the user about them."""

    tokens: Mapping[str, str]
    infos: Mapping[str, TokenInfo]
    devops_organization: str | None = None

    @property
    def expires_at(self) -> int:
        return min(info.expires_at for info in self.infos.values())

    def summary(self) -> dict[str, Any]:
        first = next(iter(self.infos.values()))
        return {
            "expires_at": self.expires_at,
            "tenant_id": first.tenant_id,
            "account": first.account,
            "services": [name for name in SERVICE_LABELS if name in self.infos],
            "devops_organization": self.devops_organization,
        }


def prepare(tokens: Sequence[str], devops_organization: str | None = None) -> Unlock:
    """Classify each token by audience and check they belong together."""
    if not tokens:
        raise AzureReadError("No token was given")
    if len(tokens) > len(SERVICE_LABELS):
        raise AzureReadError("Give at most one token each for ARM, AKS and Azure DevOps")
    by_service: dict[str, str] = {}
    infos: dict[str, TokenInfo] = {}
    for token in tokens:
        info = token_info(token)
        if info.service in infos:
            raise AzureReadError(f"Two tokens were given for {SERVICE_LABELS[info.service]}")
        by_service[info.service], infos[info.service] = token, info
    if len({info.tenant_id for info in infos.values()}) != 1:
        raise AzureReadError("The tokens come from different tenants")
    if "devops" in infos and devops_organization is None:
        raise AzureReadError("An Azure DevOps token needs --devops-org <organization>")
    if devops_organization is not None:
        if "devops" not in infos:
            raise AzureReadError("--devops-org needs an Azure DevOps token")
        devops_organization = organization(devops_organization)
    if "aks" in infos and "arm" not in infos:
        raise AzureReadError("AKS reads also need the Azure Resource Manager token, to find the cluster")
    return Unlock(by_service, infos, devops_organization)


_ORIGINS = {"arm": ARM_ORIGIN, "devops": DEVOPS_ORIGIN}
_HOSTS = {"arm": "management.azure.com", "devops": "dev.azure.com"}
_CREDENTIAL_PATH = re.compile(
    r"/subscriptions/[0-9a-f-]{36}/resourceGroups/[^/]+/providers/"
    r"Microsoft\.ContainerService/managedClusters/[^/]+/listClusterUserCredential",
    re.IGNORECASE,
)


class AzureBroker:
    def __init__(
        self,
        unlock: Unlock,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._unlock = unlock
        self._transport = transport
        self._clock = clock
        self._clients = {
            service: httpx.AsyncClient(
                base_url=_ORIGINS[service], follow_redirects=False, timeout=60, transport=transport
            )
            for service in ("arm", "devops")
            if service in unlock.tokens
        }
        self._clusters: dict[str, tuple[str, httpx.AsyncClient]] = {}
        self._providers: dict[str, object] = {}
        self.stopped = asyncio.Event()

    async def close(self) -> None:
        for client in (*self._clients.values(), *(c for _, c in self._clusters.values())):
            await client.aclose()

    def seconds_left(self) -> float:
        return self._unlock.expires_at - EXPIRY_MARGIN_SECONDS - self._clock()

    async def handle(self, message: object) -> dict[str, Any]:
        if not isinstance(message, dict):
            return {"ok": False, "code": -32600, "message": "Invalid broker request"}
        operation = message.get("op")
        if operation == "status":
            return {"ok": True, "result": self._unlock.summary()}
        if operation == "lock":
            self.stopped.set()
            return {"ok": True, "result": "locked"}
        if operation != "call":
            return {"ok": False, "code": -32600, "message": "Invalid broker request"}
        if self.seconds_left() <= 0:
            self.stopped.set()
            return {"ok": False, "code": -32000, "message": LOCKED_MESSAGE}
        name, arguments = str(message.get("name")), message.get("arguments")
        try:
            request = build_request(name, arguments, operations=OPERATIONS)
        except AzureReadError as error:
            return {"ok": False, "code": -32602, "message": str(error)}
        if request.service not in self._unlock.tokens:
            label = SERVICE_LABELS[request.service]
            return {
                "ok": False,
                "code": -32000,
                "message": f"{label} is not unlocked; unlock again with a {label} token too "
                "(see agentbot/docs/azure-read.md)",
            }
        try:
            result = redact_secrets(await self._send(request))
        except BrokerError as error:
            return {"ok": False, "code": error.code, "message": str(error)}
        except httpx.HTTPError:
            return {"ok": False, "code": -32000, "message": f"{SERVICE_LABELS[request.service]} could not be reached"}
        return {"ok": True, "result": shape(name, arguments if isinstance(arguments, dict) else {}, result)}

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

    async def _cluster(self, cluster: str) -> tuple[str, httpx.AsyncClient]:
        """The cluster's API server host and a client that trusts only its CA.

        The user credential is fetched with the ARM token and never leaves the
        broker: only the server address and CA certificate are kept.
        """
        key = cluster.lower()
        if key in self._clusters:
            return self._clusters[key]
        path = cluster + "/listClusterUserCredential"
        data = await self._request(
            "arm", "POST", path, (("api-version", CREDENTIAL_API_VERSION),), None, internal=True
        )
        try:
            encoded = data["kubeconfigs"][0]["value"]  # type: ignore[index]
            kubeconfig = base64.b64decode(encoded).decode("utf-8")
        except (KeyError, IndexError, TypeError, ValueError):
            raise BrokerError(-32000, "Azure returned no usable credential for this cluster") from None
        server = re.search(r"^\s*server:\s*(\S+)\s*$", kubeconfig, re.MULTILINE)
        authority = re.search(r"^\s*certificate-authority-data:\s*(\S+)\s*$", kubeconfig, re.MULTILINE)
        del kubeconfig, encoded, data
        if server is None or authority is None:
            raise BrokerError(-32000, "The cluster credential has no API server or CA certificate")
        address = httpx.URL(server.group(1).strip("'\""))
        if address.scheme != "https" or not address.host.endswith(AKS_HOST_SUFFIX):
            raise BrokerError(-32000, "The cluster's API server is not an AKS address")
        try:
            context = ssl.create_default_context(
                cadata=base64.b64decode(authority.group(1)).decode("ascii")
            )
        except (ValueError, ssl.SSLError):
            raise BrokerError(-32000, "The cluster's CA certificate could not be read") from None
        client = httpx.AsyncClient(
            base_url=str(address), verify=context, follow_redirects=False, timeout=60,
            transport=self._transport,
        )
        self._clusters[key] = (address.host, client)
        return self._clusters[key]

    async def _send(self, request: ArmRequest) -> object:
        query = request.query
        if request.resolve_api_version_for is not None:
            version = await self._api_version_for(request.path, request.resolve_api_version_for)
            query = (("api-version", version),)
        if request.service == "devops":
            path = f"/{self._unlock.devops_organization}{request.path}"
            return await self._request("devops", request.method, path, query, request.body)
        if request.service == "aks":
            if request.cluster is None:
                raise BrokerError(-32602, "No cluster was named")
            return await self._request("aks", "GET", request.path, query, None, cluster=request.cluster)
        return await self._request("arm", request.method, request.path, query, request.body)

    async def _get_json(self, path: str, query: tuple[tuple[str, str], ...]) -> object:
        return await self._request("arm", "GET", path, query, None)

    def _check(self, service: str, method: str, url: httpx.URL, host: str, *, internal: bool) -> None:
        """Refuse anything but the listed reads, whatever built the request."""
        if url.scheme != "https" or url.host != host:
            raise BrokerError(-32603, f"Refused a request outside {SERVICE_LABELS[service]}")
        if method == "GET":
            allowed = service != "aks" or bool(ALLOWED_PATH.fullmatch(url.path))
        elif method == "POST" and service == "arm":
            allowed = url.path == "/providers/Microsoft.ResourceGraph/resources" or (
                internal and bool(_CREDENTIAL_PATH.fullmatch(url.path))
            )
        elif method == "POST" and service == "devops":
            allowed = bool(
                re.fullmatch(rf"/{re.escape(self._unlock.devops_organization or '')}/[^/]+/_apis/wit/wiql", url.path)
            )
        else:
            allowed = False
        if not allowed:
            raise BrokerError(-32603, "Refused a request that is not a read")
        if service == "devops" and not url.path.startswith(f"/{self._unlock.devops_organization}/"):
            raise BrokerError(-32603, "Refused a request outside the unlocked Azure DevOps organization")

    async def _request(
        self,
        service: str,
        method: str,
        path: str,
        query: tuple[tuple[str, str], ...],
        body: dict[str, Any] | None,
        *,
        cluster: str | None = None,
        internal: bool = False,
    ) -> object:
        if service == "aks":
            if cluster is None:
                raise BrokerError(-32602, "No cluster was named")
            host, client = await self._cluster(cluster)
        else:
            host, client = _HOSTS[service], self._clients[service]
        outgoing = client.build_request(
            method,
            path,
            params=query,
            json=body,
            headers={"Authorization": f"Bearer {self._unlock.tokens[service]}", "Accept": "application/json"},
        )
        self._check(service, method, outgoing.url, host, internal=internal)
        label = SERVICE_LABELS[service]
        response = await client.send(outgoing, stream=True)
        try:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise BrokerError(-32004, f"{label} response limit exceeded; narrow the request")
                chunks.append(chunk)
        finally:
            await response.aclose()
        data = b"".join(chunks)
        status = response.status_code
        if 300 <= status < 400:
            raise BrokerError(-32000, f"{label} returned a redirect, which is not followed")
        if status == 401:
            raise BrokerError(-32000, f"The {label} token expired, was revoked or is not accepted; unlock again")
        if status == 403:
            raise BrokerError(
                -32000,
                "The account cannot read this; an empty or missing result can mean the same"
                + _azure_message(response, data),
            )
        if status == 429:
            retry = response.headers.get("Retry-After", "a few")
            raise BrokerError(-32000, f"{label} is throttling requests; retry after {retry} seconds")
        if status >= 400:
            raise BrokerError(-32000, f"{label} returned HTTP {status}" + _azure_message(response, data))
        if not data:
            return {}
        try:
            return json.loads(data)
        except ValueError:
            # Azure DevOps serves build logs as plain text.
            if service == "devops" and response.headers.get("content-type", "").startswith("text/plain"):
                return {"text": data.decode("utf-8", errors="replace")}
            raise BrokerError(-32000, f"{label} returned a response that is not JSON") from None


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


def start(
    unlock: Unlock, *, root: Path | None = None, environ: Mapping[str, str] | None = None
) -> None:
    """Start a broker for the validated tokens and return once it is ready."""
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
    message = {"tokens": list(unlock.tokens.values()), "devops_organization": unlock.devops_organization}
    process.stdin.write(json.dumps(message).encode("utf-8"))
    process.stdin.close()
    line = process.stdout.readline()
    process.stdout.close()
    # The launched process forks the broker and exits at once.
    process.wait(timeout=10)
    if line.strip() != b"ready":
        raise BrokerError(-32603, "The Azure broker did not start")


def _detach_output() -> None:
    devnull = os.open(os.devnull, os.O_RDWR)
    for descriptor in (0, 1, 2):
        os.dup2(devnull, descriptor)
    os.close(devnull)


def broker_main() -> int:
    make_non_dumpable()
    try:
        raw = json.loads(sys.stdin.buffer.read(MAX_MESSAGE_BYTES))
        unlock = prepare(raw["tokens"], raw.get("devops_organization"))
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

    asyncio.run(serve(AzureBroker(unlock), path, ready=ready))
    return 0


if __name__ == "__main__":
    raise SystemExit(broker_main())
