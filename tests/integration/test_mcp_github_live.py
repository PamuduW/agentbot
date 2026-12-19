from __future__ import annotations

import asyncio
import json
import os
import re
import unittest
import urllib.error
import urllib.request
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any

from mcp.types import Tool

from src.github_mcp_bridge import github_entry, github_filter_contract, github_headers
from src.mcp_contract import descriptor_fingerprint, normalize_tool_descriptor
from src.mcp_filter import SdkRemoteUpstream
from src.paths import default_paths
from tests.test_mcp_github_contract import EXPECTED_TOOLS


class GitHubRemoteSession:
    def __init__(self, contract: dict[str, Any], token: str) -> None:
        self.endpoint = contract["endpoint"]
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            **contract["headers"],
        }
        self.session_id: str | None = None
        self.request_id = 0

    def initialize(self) -> None:
        response = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "agentbot-contract-test", "version": "1"},
            },
        )
        if "result" not in response:
            raise AssertionError("GitHub MCP initialize did not return a result")
        self.notify("notifications/initialized", {})

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.request_id += 1
        return self._send(
            {
                "jsonrpc": "2.0",
                "id": self.request_id,
                "method": method,
                "params": params,
            }
        )

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params}, empty_ok=True)

    def _send(self, payload: dict[str, Any], *, empty_ok: bool = False) -> dict[str, Any]:
        headers = dict(self.headers)
        if self.session_id is not None:
            headers["Mcp-Session-Id"] = self.session_id
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                session_id = response.headers.get("Mcp-Session-Id")
                if session_id:
                    self.session_id = session_id
                body = response.read(4_194_305)
                if len(body) > 4_194_304:
                    raise AssertionError("GitHub MCP response exceeded the contract limit")
                if not body and empty_ok:
                    return {}
                return _decode_mcp_body(body, response.headers.get_content_type())
        except urllib.error.HTTPError as error:
            body = error.read(65_537)
            if len(body) > 65_536:
                raise AssertionError("GitHub MCP error exceeded the contract limit") from error
            try:
                decoded = _decode_mcp_body(body, error.headers.get_content_type())
            except (ValueError, AssertionError):
                decoded = {}
            if decoded.get("jsonrpc") == "2.0":
                return decoded
            raise AssertionError(
                f"GitHub MCP returned HTTP {error.code} without a JSON-RPC response"
            ) from None


def _decode_mcp_body(body: bytes, content_type: str) -> dict[str, Any]:
    text = body.decode("utf-8")
    if content_type == "text/event-stream":
        data_lines = [line[5:].lstrip() for line in text.splitlines() if line.startswith("data:")]
        if not data_lines:
            return {}
        text = "\n".join(data_lines)
    value = json.loads(text)
    if not isinstance(value, dict):
        raise AssertionError("GitHub MCP returned a non-object JSON-RPC response")
    return value


async def _bridge_view(token: str) -> tuple[Tool, ...]:
    # The descriptors as the GitHub bridge receives them: the SDK's protocol,
    # which is the one GitHub adds outputSchema under, and the one the pins
    # are enforced against.
    entry = github_entry(default_paths())
    upstream = SdkRemoteUpstream(
        github_filter_contract(entry),
        headers=github_headers(entry, {"GITHUB_MCP_TOKEN": token}),
    )
    try:
        await upstream.initialize()
        tools: list[Tool] = []
        cursor: str | None = None
        while True:
            page = await upstream.list_tools(cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if cursor is None:
                return tuple(tools)
    finally:
        await upstream.close()


def _changed_fields(before: Any, after: Any, path: str) -> Iterator[str]:
    """Report schema locations only. Remote values can contain arbitrary text."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            label = key if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$-]{0,63}", key) else "<field>"
            child = f"{path}.{label}"
            if key not in before:
                yield f"added {child}"
            elif key not in after:
                yield f"removed {child}"
            else:
                yield from _changed_fields(before[key], after[key], child)
    elif isinstance(before, list) and isinstance(after, list) and all(
        isinstance(item, dict) for item in before + after
    ):
        for index in range(max(len(before), len(after))):
            child = f"{path}[{index}]"
            if index >= len(before):
                yield f"added {child}"
            elif index >= len(after):
                yield f"removed {child}"
            else:
                yield from _changed_fields(before[index], after[index], child)
    elif type(before) is not type(after) or before != after:
        yield f"changed {path}"


def _check_descriptor(tool: Tool, pin: str, snapshot: dict[str, Any]) -> None:
    if descriptor_fingerprint(tool) == pin:
        return
    changes = list(islice(_changed_fields(snapshot, normalize_tool_descriptor(tool), tool.name), 21))
    if len(changes) > 20:
        changes[-1] = "additional changes omitted"
    detail = ", ".join(changes) or "check the saved snapshot against its pin"
    raise AssertionError(f"GitHub descriptor drift for {tool.name}: {detail}")


class DescriptorDiagnosticsTests(unittest.TestCase):
    def test_paths_without_descriptor_values(self) -> None:
        previous = {"oneOf": [{}, {"properties": {"old": {}}, "required": ["old"]}]}
        current = {"oneOf": [{}, {"properties": {"new": {}}, "required": ["private"]}]}
        self.assertEqual(
            list(_changed_fields(previous, current, "outputSchema")),
            [
                "added outputSchema.oneOf[1].properties.new",
                "removed outputSchema.oneOf[1].properties.old",
                "changed outputSchema.oneOf[1].required",
            ],
        )

    def test_reordered_types_and_unsafe_field_names(self) -> None:
        previous = {"type": ["null", "object"]}
        current = {"type": ["object", "null"], "bad\nkey": "private"}
        self.assertEqual(
            list(_changed_fields(previous, current, "issue")),
            ["added issue.<field>", "changed issue.type"],
        )

    def test_large_diff_is_bounded_per_tool(self) -> None:
        schema = {"type": "object", "properties": {f"item{i}": {} for i in range(30)}}
        tool = Tool(name="issue_read", inputSchema=schema)
        previous = {"name": "issue_read", "inputSchema": {"type": "object", "properties": {}}}
        with self.assertRaisesRegex(AssertionError, "additional changes omitted") as error:
            _check_descriptor(tool, descriptor_fingerprint(previous), previous)
        self.assertEqual(str(error.exception).count("added issue_read."), 20)

    def test_pin_still_controls_when_snapshot_matches(self) -> None:
        tool = Tool(name="issue_read", inputSchema={"type": "object"})
        with self.assertRaisesRegex(AssertionError, "issue_read.*snapshot"):
            _check_descriptor(tool, "stale-pin", normalize_tool_descriptor(tool))

    def test_changed_input_is_rejected_without_printing_values(self) -> None:
        tool = Tool(name="issue_read", inputSchema={"type": "object", "description": "private"})
        previous = {"name": "issue_read", "inputSchema": {"type": "object"}}
        with self.assertRaisesRegex(AssertionError, "added issue_read.inputSchema.description") as error:
            _check_descriptor(tool, descriptor_fingerprint(previous), previous)
        self.assertNotIn("private", str(error.exception))


class GitHubMcpLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if os.environ.get("AGENTBOT_TEST_GITHUB_MCP") != "1":
            raise unittest.SkipTest("set AGENTBOT_TEST_GITHUB_MCP=1 for the GitHub MCP gate")
        token = os.environ.get("GITHUB_MCP_TOKEN")
        if not token:
            raise unittest.SkipTest("set GITHUB_MCP_TOKEN for the GitHub MCP gate")
        root = Path(__file__).resolve().parents[2]
        cls.contract = json.loads(
            (root / "mcp" / "contracts" / "github.json").read_text(encoding="utf-8")
        )
        cls.token = token
        cls.session = GitHubRemoteSession(cls.contract, token)
        cls.session.initialize()

    def test_tool_list_and_descriptors_match_the_frozen_contract(self) -> None:
        tools = asyncio.run(_bridge_view(self.token))
        self.assertCountEqual(EXPECTED_TOOLS, [tool.name for tool in tools])
        pins = {tool["name"]: tool["descriptor_fingerprint"] for tool in self.contract["tools"]}
        self.assertEqual(set(EXPECTED_TOOLS), set(pins))
        path = Path(__file__).resolve().parents[2] / "mcp/contracts/github.descriptors.json"
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        saved = {tool["name"]: tool for tool in snapshot["tools"]}
        for tool in tools:
            with self.subTest(tool=tool.name):
                _check_descriptor(tool, pins[tool.name], saved[tool.name])

    def test_write_alias_and_unknown_tools_are_rejected_before_arguments(self) -> None:
        for name in ("actions_run_trigger", "run_workflow", "agentbot_unknown_tool"):
            with self.subTest(name=name):
                response = self.session.request(
                    "tools/call",
                    {"name": name, "arguments": {}},
                )
                text = json.dumps(response, sort_keys=True).lower()
                self.assertTrue(
                    any(
                        marker in text for marker in ("unknown tool", "not found", "does not exist")
                    ),
                    f"{name} reached argument validation instead of failing closed",
                )


if __name__ == "__main__":
    unittest.main()
