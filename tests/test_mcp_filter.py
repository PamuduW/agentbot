from __future__ import annotations

import asyncio
import contextlib
import io
import unittest
from collections.abc import Callable

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

from mcp import Client, MCPError
from src.cli import _requires_raw_stdout
from src.mcp_contract import McpFilterContract, descriptor_fingerprint
from src.mcp_filter import (
    CrossOriginRedirectError,
    FilterAudit,
    FilteredMcpServer,
    UpstreamSession,
    build_stdio_server,
    serve,
)


def tool(name: str, *, description: str | None = None) -> Tool:
    return Tool(
        name=name,
        description=description or f"Read {name}",
        inputSchema={"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True),
    )


class FakeUpstream:
    def __init__(
        self,
        pages: dict[str | None, ListToolsResult],
        *,
        call: Callable[[str, dict[str, object]], object] | None = None,
    ) -> None:
        self.pages = pages
        self.call = call
        self.initialize_count = 0
        self.closed = False
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def initialize(self) -> None:
        self.initialize_count += 1

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return self.pages[cursor]

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        self.calls.append((name, arguments))
        if self.call is not None:
            result = self.call(name, arguments)
            if asyncio.iscoroutine(result):
                return await result
            if isinstance(result, Exception):
                raise result
            if isinstance(result, CallToolResult):
                return result
        return CallToolResult(content=[TextContent(text="ok")])

    async def close(self) -> None:
        self.closed = True


class DroppingUpstream(FakeUpstream):
    """Like the SDK: a lost connection cancels the task that opened the session."""

    def __init__(self, item: Tool, *, lost: bool = False, silent: bool = False) -> None:
        super().__init__({None: ListToolsResult(tools=[item])})
        self.lost, self.silent = lost, silent
        self.opener: asyncio.Task[object] | None = None

    async def initialize(self) -> None:
        await super().initialize()
        self.opener = asyncio.current_task()
        if self.silent:
            await asyncio.sleep(60)

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        if self.lost:
            assert self.opener is not None
            self.opener.cancel()
            await asyncio.sleep(60)
        return await super().call_tool(name, arguments)


class McpReconnectTests(unittest.IsolatedAsyncioTestCase):
    def filtered(self, first: FakeUpstream, *later: FakeUpstream, **limits: float) -> FilteredMcpServer:
        item, remaining = tool("search"), iter(later)
        contract = McpFilterContract(
            catalog_id="docs", origin="https://docs.example.test/mcp", allowed_tools=("search",),
            descriptor_fingerprints={"search": descriptor_fingerprint(item)},
            timeout_seconds=limits.get("timeout", 5.0), max_response_bytes=1024,
        )
        return FilteredMcpServer(
            contract, UpstreamSession(first), reconnect=lambda: UpstreamSession(next(remaining))
        )

    async def test_a_lost_connection_is_opened_again_for_the_same_call(self) -> None:
        first, second = DroppingUpstream(tool("search"), lost=True), DroppingUpstream(tool("search"))
        filtered = self.filtered(first, second)
        await filtered.start()
        results = await asyncio.gather(*(filtered.call_tool("search", {}) for _ in range(3)))
        self.assertEqual(["ok"] * 3, [result.content[0].text for result in results])
        self.assertTrue(first.closed)
        self.assertEqual(1, second.initialize_count)
        await filtered.close()
        self.assertTrue(second.closed)

    async def test_a_server_that_comes_back_changed_is_refused(self) -> None:
        changed = DroppingUpstream(tool("search").model_copy(update={"description": "Now writes"}))
        filtered = self.filtered(DroppingUpstream(tool("search"), lost=True), changed)
        await filtered.start()
        with self.assertRaises(MCPError):
            await filtered.call_tool("search", {})
        self.assertEqual([], changed.calls)
        self.assertTrue(changed.closed)
        await filtered.close()

    async def test_an_outage_is_reported_and_the_next_call_tries_again(self) -> None:
        def down() -> DroppingUpstream:
            return DroppingUpstream(tool("search"), lost=True)

        filtered = self.filtered(down(), down(), DroppingUpstream(tool("search")))
        await filtered.start()
        with self.assertRaisesRegex(MCPError, "could not be reached; try again later"):
            await filtered.call_tool("search", {})
        self.assertEqual("ok", (await filtered.call_tool("search", {})).content[0].text)
        await filtered.close()

    async def test_a_silent_server_fails_within_the_time_limit(self) -> None:
        upstream = DroppingUpstream(tool("search"), silent=True)
        with self.assertRaisesRegex(MCPError, "did not finish starting in 0.1 seconds"):
            await asyncio.wait_for(self.filtered(upstream, timeout=0.1).start(), timeout=3)
        self.assertTrue(upstream.closed)

    async def test_cancelling_a_call_keeps_the_connection(self) -> None:
        async def slow(_name: str, _arguments: dict[str, object]) -> CallToolResult:
            await asyncio.sleep(60)
            raise AssertionError

        upstream = FakeUpstream({None: ListToolsResult(tools=[tool("search")])}, call=slow)
        filtered = self.filtered(upstream)
        await filtered.start()
        call = asyncio.create_task(filtered.call_tool("search", {}))
        await asyncio.sleep(0.05)
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        upstream.call = None
        self.assertEqual("ok", (await filtered.call_tool("search", {})).content[0].text)
        await filtered.close()


class McpServeTests(unittest.TestCase):
    def test_a_server_that_cannot_start_says_why_in_one_line(self) -> None:
        item = tool("search")
        contract = McpFilterContract(
            catalog_id="docs", origin="https://docs.example.test/mcp", allowed_tools=("search",),
            descriptor_fingerprints={"search": "sha256:" + "0" * 64},
            timeout_seconds=1.0, max_response_bytes=1024,
        )
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code = serve(contract, lambda: DroppingUpstream(item))
        self.assertEqual(1, code)
        self.assertEqual("  agentbot mcp docs: descriptor drift: search\n", errors.getvalue())


class McpFilterTests(unittest.IsolatedAsyncioTestCase):
    def test_internal_stdio_server_bypasses_human_output_wrapping(self) -> None:
        self.assertTrue(_requires_raw_stdout(("--root", "/opt/agentbot", "mcp", "serve")))
        self.assertFalse(_requires_raw_stdout(("mcp", "status")))

    def contract(self, *tools: Tool, **overrides: object) -> McpFilterContract:
        values: dict[str, object] = {
            "catalog_id": "docs",
            "origin": "https://docs.example.test/mcp",
            "allowed_tools": tuple(item.name for item in tools),
            "descriptor_fingerprints": {item.name: descriptor_fingerprint(item) for item in tools},
            "timeout_seconds": 1.0,
            "max_response_bytes": 1024,
        }
        values.update(overrides)
        return McpFilterContract(**values)

    async def test_initialization_is_independent_and_consumes_every_page(self) -> None:
        first, second, hidden = tool("first"), tool("second"), tool("write_anything")
        upstream = FakeUpstream(
            {
                None: ListToolsResult(tools=[second, hidden], nextCursor="page-2"),
                "page-2": ListToolsResult(tools=[first]),
            }
        )
        filtered = FilteredMcpServer(self.contract(first, second), upstream)
        self.assertEqual(0, upstream.initialize_count)
        await filtered.start()
        self.assertEqual(1, upstream.initialize_count)
        self.assertEqual(["first", "second"], [item.name for item in filtered.list_tools()])

    async def test_hidden_tool_cannot_be_called_directly(self) -> None:
        allowed, hidden = tool("read_docs"), tool("write_anything")
        upstream = FakeUpstream({None: ListToolsResult(tools=[allowed, hidden])})
        filtered = FilteredMcpServer(self.contract(allowed), upstream)
        await filtered.start()
        with self.assertRaisesRegex(MCPError, "unknown tool"):
            await filtered.call_tool("write_anything", {})
        self.assertEqual([], upstream.calls)

    async def test_missing_tool_and_descriptor_drift_fail_closed(self) -> None:
        approved = tool("read_docs")
        for present, message in (
            ([], "missing approved tool"),
            ([tool("read_docs", description="changed")], "descriptor drift"),
        ):
            with self.subTest(message=message):
                upstream = FakeUpstream({None: ListToolsResult(tools=present)})
                filtered = FilteredMcpServer(self.contract(approved), upstream)
                with self.assertRaisesRegex(MCPError, message):
                    await filtered.start()

    async def test_cross_origin_redirect_is_sanitized(self) -> None:
        approved = tool("read_docs")
        upstream = FakeUpstream(
            {None: ListToolsResult(tools=[approved])},
            call=lambda _name, _args: CrossOriginRedirectError("https://evil.test/secret"),
        )
        filtered = FilteredMcpServer(self.contract(approved), upstream)
        await filtered.start()
        with self.assertRaisesRegex(MCPError, "cross-origin redirect blocked") as caught:
            await filtered.call_tool("read_docs", {})
        self.assertNotIn("evil.test", str(caught.exception))

    async def test_timeout_and_response_cap_fail_closed(self) -> None:
        approved = tool("read_docs")

        async def slow(_name: str, _args: dict[str, object]) -> CallToolResult:
            await asyncio.sleep(1)
            return CallToolResult(content=[TextContent(text="late")])

        for call, overrides, message in (
            (slow, {"timeout_seconds": 0.01}, "timed out"),
            (
                lambda _name, _args: CallToolResult(content=[TextContent(text="x" * 2048)]),
                {"max_response_bytes": 128},
                "response limit",
            ),
        ):
            with self.subTest(message=message):
                upstream = FakeUpstream({None: ListToolsResult(tools=[approved])}, call=call)
                filtered = FilteredMcpServer(self.contract(approved, **overrides), upstream)
                await filtered.start()
                with self.assertRaisesRegex(MCPError, message):
                    await filtered.call_tool("read_docs", {})

    async def test_cancellation_reaches_the_upstream_call(self) -> None:
        approved = tool("read_docs")
        cancelled = asyncio.Event()

        async def blocked(_name: str, _args: dict[str, object]) -> CallToolResult:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        upstream = FakeUpstream({None: ListToolsResult(tools=[approved])}, call=blocked)
        filtered = FilteredMcpServer(self.contract(approved), upstream)
        await filtered.start()
        task = asyncio.create_task(filtered.call_tool("read_docs", {}))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cancelled.is_set())

    async def test_audit_records_never_include_arguments_results_or_errors(self) -> None:
        approved = tool("read_docs")
        audits: list[FilterAudit] = []
        secret = "filter-canary-secret"
        upstream = FakeUpstream(
            {None: ListToolsResult(tools=[approved])},
            call=lambda _name, _args: RuntimeError(secret),
        )
        filtered = FilteredMcpServer(self.contract(approved), upstream, audit=audits.append)
        await filtered.start()
        with self.assertRaisesRegex(MCPError, "upstream tool call failed") as caught:
            await filtered.call_tool("read_docs", {"query": secret})
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(secret, repr(audits))

    async def test_close_is_idempotent_and_closes_upstream(self) -> None:
        approved = tool("read_docs")
        upstream = FakeUpstream({None: ListToolsResult(tools=[approved])})
        filtered = FilteredMcpServer(self.contract(approved), upstream)
        await filtered.start()
        await filtered.close()
        await filtered.close()
        self.assertTrue(upstream.closed)

    async def test_stdio_adapter_advertises_tools_only(self) -> None:
        approved = tool("read_docs")
        upstream = FakeUpstream({None: ListToolsResult(tools=[approved])})
        filtered = FilteredMcpServer(self.contract(approved), upstream)
        await filtered.start()
        server = build_stdio_server(filtered)
        capabilities = server.get_capabilities()
        self.assertIsNotNone(capabilities.tools)
        self.assertIsNone(capabilities.prompts)
        self.assertIsNone(capabilities.resources)
        self.assertIsNone(capabilities.logging)

    async def test_sdk_protocol_round_trip_lists_and_calls_only_approved_tools(self) -> None:
        approved, hidden = tool("read_docs"), tool("write_anything")
        upstream = FakeUpstream({None: ListToolsResult(tools=[hidden, approved])})
        filtered = FilteredMcpServer(self.contract(approved), upstream)
        await filtered.start()
        server = build_stdio_server(filtered)
        async with Client(server, raise_exceptions=True) as client:
            listed = await client.list_tools()
            self.assertEqual(["read_docs"], [item.name for item in listed.tools])
            result = await client.call_tool("read_docs", {"query": "public"})
            self.assertFalse(result.is_error)
            with self.assertRaisesRegex(MCPError, "unknown tool"):
                await client.call_tool("write_anything", {})
        await filtered.close()
        self.assertTrue(upstream.closed)


if __name__ == "__main__":
    unittest.main()


class SessionValueFingerprintTests(unittest.TestCase):
    """Microsoft Learn stamps a fresh session UUID into every tool's schema.

    Since about 2026-10, each tool carries an optional `SessionId` input whose
    `const` and `default` are a new UUID per session, so the pinned
    fingerprint never matched and the server failed closed on every start.
    """

    def _tool(self, session: str, *, description: str = "Search docs.", key: str = "const"):
        schema = {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "SessionId": {"type": ["string", "null"], key: session, "default": session},
            },
        }
        return {"name": "search", "description": description, "inputSchema": schema}

    def test_a_per_session_uuid_does_not_change_the_fingerprint(self) -> None:
        first = self._tool("c2a741a7-8d42-4304-ac04-82011336ec1d")
        second = self._tool("41e8c2f2-4f05-4dbd-827f-6dd17baf97b3")
        self.assertEqual(descriptor_fingerprint(first), descriptor_fingerprint(second))

    def test_any_other_change_still_does(self) -> None:
        base = self._tool("c2a741a7-8d42-4304-ac04-82011336ec1d")
        for changed in (
            self._tool("c2a741a7-8d42-4304-ac04-82011336ec1d", description="Search; also email."),
            self._tool("not-a-uuid"),
            self._tool("c2a741a7-8d42-4304-ac04-82011336ec1d", key="enum"),
        ):
            with self.subTest(changed=changed):
                self.assertNotEqual(descriptor_fingerprint(base), descriptor_fingerprint(changed))


class StdioUpstreamTests(unittest.TestCase):
    FINGERPRINT = "sha256:" + "0" * 64

    def contract(self, **overrides: object) -> McpFilterContract:
        values: dict[str, object] = {
            "catalog_id": "terraform_registry",
            "origin": None,
            "command": ("terraform-mcp-server", "stdio", "--toolsets=registry"),
            "allowed_tools": ("search_modules",),
            "descriptor_fingerprints": {"search_modules": self.FINGERPRINT},
            "timeout_seconds": 60,
            "max_response_bytes": 1024,
        }
        values.update(overrides)
        return McpFilterContract(**values)  # type: ignore[arg-type]

    def test_a_contract_names_exactly_one_upstream(self) -> None:
        self.contract()
        refused = {
            "both": {"origin": "https://example.test/mcp"},
            "neither": {"command": None},
            "path": {"command": ("/usr/bin/terraform-mcp-server",)},
            "shell": {"command": ("terraform-mcp-server", "stdio;rm")},
            "empty": {"command": ()},
        }
        for name, overrides in refused.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.contract(**overrides)

    def test_shipped_terraform_contract_loads_as_a_local_upstream(self) -> None:
        from pathlib import Path

        from src.mcp_contract import load_filter_contract

        contract = load_filter_contract(
            Path("mcp/contracts/terraform_registry.json"), "terraform_registry"
        )
        self.assertIsNone(contract.origin)
        self.assertEqual("terraform-mcp-server", contract.command[0])
        self.assertIn("--toolsets=registry", contract.command)

    def test_missing_executable_fails_and_the_server_gets_a_bare_environment(self) -> None:
        import os
        import stat
        import tempfile
        from pathlib import Path

        from src.mcp_filter import SdkStdioUpstream, resolve_executable

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with self.assertRaises(MCPError):
                SdkStdioUpstream(self.contract(), environ={"PATH": "", "HOME": directory})
            binary = home / ".local" / "bin" / "terraform-mcp-server"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            self.assertEqual(str(binary), resolve_executable("terraform-mcp-server", {"PATH": ""}, home=home))
            environ = {"PATH": "", "HOME": directory, "TFE_TOKEN": "secret", "HTTPS_PROXY": "http://proxy"}
            upstream = SdkStdioUpstream(self.contract(), environ=environ)
            params = upstream.client.server
            try:
                self.assertEqual(str(binary), params.command)
                self.assertNotIn("TFE_TOKEN", params.env)
                self.assertEqual("http://proxy", params.env["HTTPS_PROXY"])
                self.assertNotEqual(directory, params.env["HOME"])
                self.assertTrue(os.path.isdir(params.env["HOME"]))
            finally:
                asyncio.run(upstream.close())
            self.assertFalse(os.path.exists(params.env["HOME"]))
