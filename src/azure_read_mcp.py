"""The `azure_read` MCP server: a messenger to the Azure broker.

It holds no token. Each call goes to the broker the user unlocked; with no
broker running, the server still starts and each call reports that Azure is
locked.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)

from mcp import MCPError

from . import azure_broker
from .azure_operations import GROUPS
from .azure_read_ops import MAX_RESPONSE_BYTES, AzureOperation


class AzureReadMcp:
    def __init__(self, group: str = "azure_read") -> None:
        self.group = group
        self.operations: tuple[AzureOperation, ...] = GROUPS[group]
        self._names = {operation.name for operation in self.operations}

    def tools(self) -> tuple[Tool, ...]:
        annotations = ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        )
        return tuple(
            Tool(
                name=operation.name,
                description=operation.description,
                input_schema=operation.input_schema,
                annotations=annotations,
            )
            for operation in self.operations
        )

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        if name not in self._names:
            raise MCPError(-32601, f"unknown tool: {name}")
        if not isinstance(arguments, dict):
            raise MCPError(-32602, f"invalid arguments for {name}")
        try:
            result = await azure_broker.request(
                {"op": "call", "name": name, "arguments": arguments}
            )
        except azure_broker.BrokerUnavailableError as error:
            raise MCPError(-32000, str(error)) from None
        except azure_broker.BrokerError as error:
            raise MCPError(error.code, str(error)) from None
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True)
        if len(encoded.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise MCPError(-32004, "Azure response limit exceeded; narrow the request")
        return CallToolResult(content=[TextContent(text=encoded)])


def build_azure_stdio_server(facade: AzureReadMcp) -> Server[None]:
    async def list_tools(
        _context: object, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=list(facade.tools()))

    async def call_tool(_context: object, params: CallToolRequestParams) -> CallToolResult:
        return await facade.call_tool(params.name, dict(params.arguments or {}))

    server_name = "agentbot-" + facade.group.replace("_", "-")
    return Server(server_name, version="1", on_list_tools=list_tools, on_call_tool=call_tool)


async def run_azure_stdio(facade: AzureReadMcp) -> None:
    server = build_azure_stdio_server(facade)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentbot-azure-read")
    parser.add_argument("--group", choices=sorted(GROUPS), default="azure_read")
    args = parser.parse_args(argv)
    asyncio.run(run_azure_stdio(AzureReadMcp(args.group)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
