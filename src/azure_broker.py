"""Hold an Azure access token where agents cannot read it, and serve fixed reads.

The user starts the broker from their own terminal with `agentbot azure
unlock`. It marks itself non-dumpable before it reads the token, so other
processes of the same user can neither trace it nor read its memory or
environment, keeps the token only in memory, and answers on a private Unix
socket. It sends nothing but the requests `azure_read_ops` builds, and exits
shortly before the token expires.

A Mac has no such mark, so there the broker runs under an account of its own:
see `azure_daemon`, which serves, and `azure_mac`, which sets it up.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import json
import os
import re
import resource
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .azure_aks_ops import AKS_HOST_SUFFIX, ALLOWED_PATH, CREDENTIAL_API_VERSION
from .azure_devops_ops import (
    ACCOUNTS_ORIGIN,
    ACCOUNTS_PATH,
    DEVOPS_ORIGIN,
    PROFILE_PATH,
    organization,
)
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
# Darwin's SOL_LOCAL and LOCAL_PEERCRED, and the start of its `struct xucred`:
# version, effective user. Python names neither constant there.
_DARWIN_PEER_CREDENTIALS = (0, 1, 76)
_DARWIN_XUCRED = struct.Struct("II")
MAC_SERVICE_USER = "_agentbot_azure"
MAC_SETUP_MESSAGE = (
    "Azure needs a one-time setup on this Mac. In your own terminal, run `agentbot azure setup`; "
    "see agentbot/docs/azure-read.md."
)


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
    if sys.platform == "darwin":
        # launchd owns this one, in a folder only root can change.
        return Path(f"/var/run/agentbot-azure-{os.getuid()}.sock")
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
    if sys.platform != "linux":
        raise BrokerError(-32603, "Only Linux can protect this process's memory")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not protect the broker's memory")


def protect_token_reader() -> None:
    """Protect the command that reads the tokens, before it reads them.

    On a Mac only its core dumps can be turned off: reading its memory takes a
    debugger, which macOS asks an administrator to allow.
    """
    if sys.platform == "linux":
        make_non_dumpable()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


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
    # Named with --devops-org; empty means the broker finds them at start.
    devops_organizations: tuple[str, ...] = ()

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
            "devops_organizations": list(self.devops_organizations),
        }


def prepare(tokens: Sequence[str], devops_organizations: Sequence[str] = ()) -> Unlock:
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
    if devops_organizations and "devops" not in infos:
        raise AzureReadError("--devops-org needs an Azure DevOps token")
    named: dict[str, str] = {}
    for name in devops_organizations:
        named.setdefault(organization(name).lower(), name)
    if "aks" in infos and "arm" not in infos:
        raise AzureReadError("AKS reads also need the Azure Resource Manager token, to find the cluster")
    return Unlock(by_service, infos, tuple(named.values()))


# "accounts" is where the broker lists the account's Azure DevOps
# organizations at start; it uses the Azure DevOps token and is never reachable
# from a call.
_ORIGINS = {"arm": ARM_ORIGIN, "devops": DEVOPS_ORIGIN, "accounts": ACCOUNTS_ORIGIN}
_HOSTS = {"arm": "management.azure.com", "devops": "dev.azure.com", "accounts": "app.vssps.visualstudio.com"}
_TOKEN_FOR = {"accounts": "devops"}
_LABELS = {**SERVICE_LABELS, "accounts": "Azure DevOps"}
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
            for service in ("arm", "devops", "accounts")
            if _TOKEN_FOR.get(service, service) in unlock.tokens
        }
        self._organizations: tuple[str, ...] = unlock.devops_organizations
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
            summary = self._unlock.summary()
            summary["devops_organizations"] = list(self._organizations)
            return {"ok": True, "result": summary}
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
        if request.local:
            return {"ok": True, "result": {"organizations": list(self._organizations)}}
        try:
            result = redact_secrets(await self._send(request))
        except BrokerError as error:
            return {"ok": False, "code": error.code, "message": str(error)}
        except httpx.HTTPError:
            return {"ok": False, "code": -32000, "message": f"{SERVICE_LABELS[request.service]} could not be reached"}
        return {"ok": True, "result": shape(name, arguments if isinstance(arguments, dict) else {}, result)}

    async def load_organizations(self) -> None:
        """Find the account's Azure DevOps organizations, unless they were named.

        Two reads at start, both inside the broker: the signed-in profile, then
        the organizations it is a member of. A call can never reach this host.
        """
        if "devops" not in self._unlock.tokens or self._organizations:
            return
        failure = "Could not list your Azure DevOps organizations{}; name them with --devops-org"
        try:
            profile = await self._request(
                "accounts", "GET", PROFILE_PATH, (("api-version", "7.1"),), None, internal=True
            )
            member = profile.get("id") if isinstance(profile, dict) else None
            if not isinstance(member, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", member):
                raise BrokerError(-32603, failure.format(" (no profile ID)"))
            accounts = await self._request(
                "accounts", "GET", ACCOUNTS_PATH, (("memberId", member), ("api-version", "7.1")), None,
                internal=True,
            )
        except BrokerError as error:
            if str(error).startswith("Could not list"):
                raise
            raise BrokerError(-32603, failure.format(f" ({error})")) from None
        except httpx.HTTPError:
            raise BrokerError(-32603, failure.format(" (Azure DevOps could not be reached)")) from None
        values = accounts.get("value", []) if isinstance(accounts, dict) else []
        names: dict[str, str] = {}
        for account in values if isinstance(values, list) else []:
            name = account.get("accountName") if isinstance(account, dict) else None
            try:
                names.setdefault(organization(name).lower(), organization(name))
            except AzureReadError:
                continue
        if not names:
            raise BrokerError(
                -32603, "Your account belongs to no Azure DevOps organization; name one with --devops-org"
            )
        self._organizations = tuple(sorted(names.values(), key=str.lower))

    def _organization(self, requested: str | None) -> str:
        """The organization a call reads: one the account belongs to."""
        if requested is None:
            if len(self._organizations) == 1:
                return self._organizations[0]
            raise BrokerError(
                -32602, "Name the organization: one of " + ", ".join(self._organizations)
            )
        for known in self._organizations:
            if known.lower() == requested.lower():
                return known
        raise BrokerError(
            -32602,
            f"{requested} is not one of your Azure DevOps organizations: " + ", ".join(self._organizations),
        )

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
            path = f"/{self._organization(request.organization)}{request.path}"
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
            raise BrokerError(-32603, f"Refused a request outside {_LABELS[service]}")
        if service == "accounts":
            # Only the two organization-discovery reads, and only at start.
            allowed = internal and method == "GET" and url.path in (PROFILE_PATH, ACCOUNTS_PATH)
        elif method == "GET":
            allowed = service != "aks" or bool(ALLOWED_PATH.fullmatch(url.path))
        elif method == "POST" and service == "arm":
            allowed = url.path == "/providers/Microsoft.ResourceGraph/resources" or (
                internal and bool(_CREDENTIAL_PATH.fullmatch(url.path))
            )
        else:
            allowed = False
        if not allowed:
            raise BrokerError(-32603, "Refused a request that is not a read")
        if service == "devops":
            first = url.path.split("/")[1] if url.path.count("/") >= 2 else ""
            if first.lower() not in {name.lower() for name in self._organizations}:
                raise BrokerError(-32603, "Refused a request outside your Azure DevOps organizations")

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
        token = self._unlock.tokens[_TOKEN_FOR.get(service, service)]
        outgoing = client.build_request(
            method,
            path,
            params=query,
            json=body,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        self._check(service, method, outgoing.url, host, internal=internal)
        label = _LABELS[service]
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


def peer_uid(connection: Any) -> int | None:
    """The user at the other end of a Unix socket, or None when it cannot be proved."""
    if connection is None:
        return None
    try:
        if sys.platform == "linux":
            raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CREDENTIALS.size)
            return int(_PEER_CREDENTIALS.unpack(raw)[1])
        if sys.platform == "darwin":
            version, uid = _DARWIN_XUCRED.unpack_from(connection.getsockopt(*_DARWIN_PEER_CREDENTIALS))
            return int(uid) if version == 0 else None
    except (OSError, struct.error):
        pass
    return None


async def answer(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    handle: Callable[[object], Awaitable[dict[str, Any]]],
    *,
    owner: int,
) -> None:
    """Answer one message from `owner`; anyone else is not answered at all."""
    try:
        if peer_uid(writer.get_extra_info("socket")) != owner:
            return
        line = await asyncio.wait_for(reader.readline(), timeout=10)
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        reply = await handle(message)
        writer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
        await writer.drain()
    except (asyncio.TimeoutError, asyncio.LimitOverrunError, ValueError, ConnectionError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def serve(broker: AzureBroker, path: Path, *, ready: Callable[[], None] | None = None) -> None:
    async def on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await answer(reader, writer, broker.handle, owner=os.getuid())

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


def _check_mac_service(connection: Any) -> None:
    """On a Mac, send nothing to a socket that launchd or the service did not open."""
    if sys.platform != "darwin":
        return
    import pwd

    try:
        trusted = {0, pwd.getpwnam(MAC_SERVICE_USER).pw_uid}
    except KeyError:
        trusted = {0}
    if peer_uid(connection) not in trusted:
        raise BrokerUnavailableError("Refused an Azure socket that is not Agentbot's service")


def request_sync(message: Mapping[str, Any], *, path: Path | None = None, timeout: float = 5) -> object:
    """Send one message to the broker and return its result (blocking)."""
    target = path or socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(target))
            _check_mac_service(connection)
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
        _check_mac_service(writer.get_extra_info("socket"))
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
        # On a Mac this may have to start the service first.
        result = request_sync({"op": "status"}, path=path, timeout=5 if sys.platform == "darwin" else 2)
    except (BrokerUnavailableError, BrokerError):
        return None
    return result if isinstance(result, dict) else None


def lock(path: Path | None = None) -> bool:
    try:
        request_sync({"op": "lock"}, path=path, timeout=2)
    except (BrokerUnavailableError, BrokerError):
        return False
    if sys.platform == "darwin":
        return True  # The service drops the token before it answers; launchd keeps the socket.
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


def _unlock_mac_service(message: dict[str, Any], path: Path) -> None:
    if not path.exists():
        raise BrokerError(-32603, MAC_SETUP_MESSAGE)
    try:
        # Time for the service to start and to list the organizations.
        request_sync({"op": "unlock", **message}, path=path, timeout=150)
    except BrokerUnavailableError as error:
        raise BrokerError(-32603, f"The Azure service did not take the token ({error})") from None


def start(
    unlock: Unlock, *, root: Path | None = None, environ: Mapping[str, str] | None = None
) -> None:
    """Start a broker for the validated tokens and return once it is ready.

    The broker lists the Azure DevOps organizations before it answers; a
    failure there comes back as the error this raises.
    """
    environ = os.environ if environ is None else environ
    message = {"tokens": list(unlock.tokens.values()), "devops_organizations": list(unlock.devops_organizations)}
    if sys.platform == "darwin":
        _unlock_mac_service(message, socket_path(environ))
        return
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
    process.stdin.write(json.dumps(message).encode("utf-8"))
    process.stdin.close()
    line = process.stdout.readline()
    process.stdout.close()
    # The launched process forks the broker and exits at once.
    process.wait(timeout=10)
    if line.startswith(b"error "):
        raise BrokerError(-32603, line[6:].decode("utf-8", errors="replace").strip()[:600])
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
        unlock = prepare(raw["tokens"], raw.get("devops_organizations") or ())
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

    async def run() -> int:
        broker = AzureBroker(unlock)
        try:
            await broker.load_organizations()
        except BrokerError as error:
            await broker.close()
            sys.stdout.write(f"error {error}\n")
            sys.stdout.flush()
            return 4
        await serve(broker, path, ready=ready)
        return 0

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(broker_main())
