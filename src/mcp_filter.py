from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    Tool,
)

from mcp import Client, MCPError

from .mcp_contract import McpFilterContract, descriptor_fingerprint, load_filter_contract
from .paths import default_paths

_Result = TypeVar("_Result")


class CrossOriginRedirectError(Exception):
    """An upstream tried to leave its catalog-pinned origin."""


class UpstreamLostError(Exception):
    """The connection to the upstream server ended."""


class McpUpstream(Protocol):
    async def initialize(self) -> None: ...

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult: ...

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class FilterAudit:
    method: str
    tool_name: str
    decision: str
    fingerprint: str


class FilteredMcpServer:
    def __init__(
        self,
        contract: McpFilterContract,
        upstream: McpUpstream,
        *,
        audit: Callable[[FilterAudit], None] | None = None,
        reconnect: Callable[[], McpUpstream] | None = None,
    ) -> None:
        self.contract = contract
        self.upstream = upstream
        self._reconnect = reconnect
        self._reconnecting = asyncio.Lock()
        self.audit = audit or (lambda _record: None)
        self._tools: tuple[Tool, ...] | None = None
        self._closed = False

    async def start(self) -> None:
        if self._closed:
            raise MCPError(-32002, "filter is closed")
        if self._tools is not None:
            return
        try:
            self._tools = await self._open(self.upstream)
        except BaseException:
            await self.close()
            raise

    async def _open(self, upstream: McpUpstream) -> tuple[Tool, ...]:
        """Connect and return the approved tools, or fail within the contract's time."""
        try:
            return await asyncio.wait_for(
                self._approved_tools(upstream), timeout=self.contract.timeout_seconds
            )
        except asyncio.TimeoutError as error:
            raise MCPError(
                -32001,
                f"the server did not finish starting in {self.contract.timeout_seconds:g} seconds",
            ) from error

    async def _approved_tools(self, upstream: McpUpstream) -> tuple[Tool, ...]:
        await upstream.initialize()
        by_name: dict[str, Tool] = {}
        for discovered_tool in await self._all_tools(upstream):
            if discovered_tool.name in by_name:
                raise MCPError(-32603, f"duplicate upstream tool: {discovered_tool.name}")
            by_name[discovered_tool.name] = discovered_tool
        approved = []
        for name in self.contract.allowed_tools:
            approved_tool = by_name.get(name)
            if approved_tool is None:
                raise MCPError(-32603, f"missing approved tool: {name}")
            actual = descriptor_fingerprint(approved_tool)
            if actual != self.contract.descriptor_fingerprints[name]:
                raise MCPError(-32603, f"descriptor drift: {name}")
            approved.append(approved_tool)
        return tuple(approved)

    async def _forward(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        """Call the upstream; after a lost connection, connect again and retry once.

        Every approved tool only reads, so asking twice is safe.
        """
        upstream = self.upstream
        try:
            return await self._timed_call(upstream, name, arguments)
        except UpstreamLostError:
            if self._reconnect is None:
                raise
        async with self._reconnecting:
            if self._closed:
                raise UpstreamLostError("filter is closed")
            # Another call may have connected again while this one waited.
            if self.upstream is upstream:
                replacement = self._reconnect()
                try:
                    # The tools are checked again: a server can come back changed.
                    await self._open(replacement)
                except BaseException:
                    await replacement.close()
                    raise
                await upstream.close()
                self.upstream = replacement
        return await self._timed_call(self.upstream, name, arguments)

    async def _timed_call(
        self, upstream: McpUpstream, name: str, arguments: dict[str, object]
    ) -> CallToolResult:
        return await asyncio.wait_for(
            upstream.call_tool(name, arguments), timeout=self.contract.timeout_seconds
        )

    def list_tools(self) -> tuple[Tool, ...]:
        if self._tools is None:
            raise MCPError(-32002, "filter is not initialized")
        return self._tools

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        if self._tools is None:
            raise MCPError(-32002, "filter is not initialized")
        if name not in self.contract.descriptor_fingerprints:
            self._audit("tools/call", name, "rejected", "none")
            raise MCPError(-32601, f"unknown tool: {name}")
        fingerprint = self.contract.descriptor_fingerprints[name]
        self._audit("tools/call", name, "forwarded", fingerprint)
        try:
            result = await self._forward(name, arguments)
        except asyncio.CancelledError:
            raise
        # asyncio.TimeoutError, not the builtin: the two are the same object
        # only from 3.11. On the 3.10 this project still supports, wait_for
        # raises concurrent.futures.TimeoutError, which the builtin does not
        # catch -- so a timed-out call fell through to the generic arm below and
        # was reported as an upstream failure with the wrong code.
        except asyncio.TimeoutError as error:
            raise MCPError(-32001, f"approved tool timed out: {name}") from error
        except CrossOriginRedirectError as error:
            raise MCPError(-32003, f"cross-origin redirect blocked: {name}") from error
        except UpstreamLostError as error:
            raise MCPError(
                -32000, f"the server could not be reached; try again later: {name}"
            ) from error
        except Exception as error:
            raise MCPError(-32603, f"upstream tool call failed: {name}") from error
        encoded = result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
        if len(encoded) > self.contract.max_response_bytes:
            raise MCPError(-32004, f"upstream response limit exceeded: {name}")
        return result

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.upstream.close()

    @staticmethod
    async def _all_tools(upstream: McpUpstream) -> tuple[Tool, ...]:
        tools: list[Tool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = await upstream.list_tools(cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if cursor is None:
                return tuple(tools)
            if cursor in seen_cursors:
                raise MCPError(-32603, "upstream tool pagination repeated a cursor")
            seen_cursors.add(cursor)

    def _audit(self, method: str, name: str, decision: str, fingerprint: str) -> None:
        self.audit(FilterAudit(method, name, decision, fingerprint))


class UpstreamSession:
    """Keep an SDK upstream open in a task of its own.

    When its connection fails, the SDK cancels the task that opened it. Opened
    in the task that serves the agent, a dropped connection ended the bridge.
    """

    def __init__(self, upstream: McpUpstream) -> None:
        self._upstream = upstream
        self._opened = asyncio.Event()
        self._closing = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _hold(self) -> None:
        try:
            await self._upstream.initialize()
            self._opened.set()
            await self._closing.wait()
        finally:
            await self._upstream.close()

    async def initialize(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._hold())
            await self._unless_lost(self._opened.wait())

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return await self._unless_lost(self._upstream.list_tools(cursor))

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        return await self._unless_lost(self._upstream.call_tool(name, arguments))

    async def _unless_lost(self, work: Coroutine[Any, Any, _Result]) -> _Result:
        if self._task is None or self._task.done():
            work.close()
            raise UpstreamLostError(self._reason())
        step = asyncio.ensure_future(work)
        try:
            await asyncio.wait({step, self._task}, return_when=asyncio.FIRST_COMPLETED)
            # A failing connection can also fail the call, just before its task ends.
            if step.done() and not step.cancelled() and step.exception() is None:
                return step.result()
            await asyncio.wait({self._task}, timeout=0.1)
            if self._task.done():
                raise UpstreamLostError(self._reason())
            return await step
        finally:
            step.cancel()

    def _reason(self) -> str:
        if self._task is None or not self._task.done() or self._task.cancelled():
            return "the connection ended"
        return failure_text(self._task.exception())

    async def close(self) -> None:
        self._closing.set()
        if self._task is None:
            await self._upstream.close()
            return
        if self._opened.is_set():
            await asyncio.wait({self._task}, timeout=CLOSE_TIMEOUT_SECONDS)
        if not self._task.done():
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=CLOSE_TIMEOUT_SECONDS)
        if self._task.done() and not self._task.cancelled():
            self._task.exception()  # already reported by whichever call it ended


def failure_text(error: BaseException | None) -> str:
    """The first real cause in one line; task groups wrap it in groups."""
    while getattr(error, "exceptions", None):
        error = error.exceptions[0]  # type: ignore[union-attr]
    return (str(error).strip() or type(error).__name__).splitlines()[0]


class SdkRemoteUpstream:
    def __init__(
        self, contract: McpFilterContract, *, headers: dict[str, str] | None = None
    ) -> None:
        if contract.origin is None:
            raise ValueError("a remote upstream needs a contract origin")
        origin = contract.origin
        # Headers carry a credential for an upstream that needs one (the GitHub
        # bridge). The HTTP client is ours to close; the transport only uses it.
        self._http_client = create_mcp_http_client(headers=headers) if headers else None
        server = (
            streamable_http_client(origin, http_client=self._http_client)
            if self._http_client is not None
            else origin
        )
        self.client = Client(server, read_timeout_seconds=contract.timeout_seconds)
        self._entered = False

    async def initialize(self) -> None:
        if not self._entered:
            await self.client.__aenter__()
            self._entered = True

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return await self.client.list_tools(cursor=cursor, cache_mode="bypass")

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        return await self.client.call_tool(
            name,
            dict(arguments),
            read_timeout_seconds=self.client.read_timeout_seconds,
        )

    async def close(self) -> None:
        if self._entered:
            self._entered = False
            await self.client.__aexit__(None, None, None)
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None


CLOSE_TIMEOUT_SECONDS = 5.0
_PASSED_ENVIRONMENT = ("PATH", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
                       "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")


def resolve_executable(
    name: str, environ: Mapping[str, str] | None = None, *, home: Path | None = None
) -> str | None:
    """A local upstream's executable: on PATH, or where Dotfiles installs tools."""
    environ = os.environ if environ is None else environ
    local_bin = (home or Path(environ.get("HOME", "~")).expanduser()) / ".local" / "bin"
    search = os.pathsep.join(part for part in (environ.get("PATH", ""), str(local_bin)) if part)
    return shutil.which(name, path=search)


class SdkStdioUpstream:
    """A local MCP server started with fixed arguments and a bare environment.

    It gets an empty, private HOME, so it reads no credential or configuration
    of the user's (a Terraform Cloud token, for one), and only the variables
    needed to reach the network.
    """

    def __init__(self, contract: McpFilterContract, *, environ: Mapping[str, str] | None = None) -> None:
        if contract.command is None:
            raise ValueError("a stdio upstream needs a contract command")
        environ = os.environ if environ is None else environ
        executable = resolve_executable(contract.command[0], environ)
        if executable is None:
            raise MCPError(-32000, f"{contract.command[0]} is not installed; Dotfiles installs it")
        self._home = tempfile.mkdtemp(prefix="agentbot-mcp-")
        environment = {name: environ[name] for name in _PASSED_ENVIRONMENT if name in environ}
        environment["HOME"] = self._home
        self.client = Client(
            StdioServerParameters(command=executable, args=list(contract.command[1:]), env=environment),
            read_timeout_seconds=contract.timeout_seconds,
        )
        self._entered = False

    async def initialize(self) -> None:
        if not self._entered:
            await self.client.__aenter__()
            self._entered = True

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return await self.client.list_tools(cursor=cursor, cache_mode="bypass")

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        return await self.client.call_tool(
            name, dict(arguments), read_timeout_seconds=self.client.read_timeout_seconds
        )

    async def close(self) -> None:
        if self._entered:
            self._entered = False
            await self.client.__aexit__(None, None, None)
        shutil.rmtree(self._home, ignore_errors=True)


def build_stdio_server(filtered: FilteredMcpServer) -> Server[None]:
    async def list_tools(
        _context: object, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=list(filtered.list_tools()))

    async def call_tool(_context: object, params: CallToolRequestParams) -> CallToolResult:
        return await filtered.call_tool(params.name, dict(params.arguments or {}))

    return Server(
        "agentbot-mcp-filter",
        version="1",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def run_stdio_filter(filtered: FilteredMcpServer) -> None:
    await filtered.start()
    server = build_stdio_server(filtered)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        await filtered.close()


def serve(contract: McpFilterContract, connect: Callable[[], McpUpstream],
          server: type[FilteredMcpServer] = FilteredMcpServer) -> int:
    """Serve one contract over stdio; a server that cannot start says why in one line."""

    def session() -> McpUpstream:
        return UpstreamSession(connect())

    async def run() -> None:
        await run_stdio_filter(server(contract, session(), reconnect=session))

    try:
        asyncio.run(run())
    except (MCPError, UpstreamLostError) as error:
        print(f"  agentbot mcp {contract.catalog_id}: {failure_text(error)}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentbot-mcp-filter")
    parser.add_argument("--catalog-id", required=True)
    args = parser.parse_args(argv)
    paths = default_paths(root)
    contract = load_filter_contract(
        paths.root / "mcp" / "contracts" / f"{args.catalog_id}.json",
        args.catalog_id,
    )
    return serve(
        contract,
        lambda: SdkRemoteUpstream(contract)
        if contract.command is None
        else SdkStdioUpstream(contract),
    )


if __name__ == "__main__":
    raise SystemExit(main())
