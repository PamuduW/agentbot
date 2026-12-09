from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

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


class CrossOriginRedirectError(Exception):
    """An upstream tried to leave its catalog-pinned origin."""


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
    ) -> None:
        self.contract = contract
        self.upstream = upstream
        self.audit = audit or (lambda _record: None)
        self._tools: tuple[Tool, ...] | None = None
        self._closed = False

    async def start(self) -> None:
        if self._closed:
            raise MCPError(-32002, "filter is closed")
        if self._tools is not None:
            return
        try:
            await self.upstream.initialize()
            discovered = await self._all_tools()
            by_name: dict[str, Tool] = {}
            for discovered_tool in discovered:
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
            self._tools = tuple(approved)
        except BaseException:
            await self.close()
            raise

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
            result = await asyncio.wait_for(
                self.upstream.call_tool(name, arguments),
                timeout=self.contract.timeout_seconds,
            )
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

    async def _all_tools(self) -> tuple[Tool, ...]:
        tools: list[Tool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = await self.upstream.list_tools(cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if cursor is None:
                return tuple(tools)
            if cursor in seen_cursors:
                raise MCPError(-32603, "upstream tool pagination repeated a cursor")
            seen_cursors.add(cursor)

    def _audit(self, method: str, name: str, decision: str, fingerprint: str) -> None:
        self.audit(FilterAudit(method, name, decision, fingerprint))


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


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentbot-mcp-filter")
    parser.add_argument("--catalog-id", required=True)
    args = parser.parse_args(argv)
    paths = default_paths(root)
    contract = load_filter_contract(
        paths.root / "mcp" / "contracts" / f"{args.catalog_id}.json",
        args.catalog_id,
    )
    upstream: McpUpstream = (
        SdkRemoteUpstream(contract) if contract.command is None else SdkStdioUpstream(contract)
    )
    asyncio.run(run_stdio_filter(FilteredMcpServer(contract, upstream)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
