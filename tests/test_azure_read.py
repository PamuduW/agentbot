from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from mcp import MCPError
from src import azure_broker
from src.azure_read_mcp import AzureReadMcp, build_azure_stdio_server
from src.azure_read_ops import (
    REDACTED,
    AzureReadError,
    build_request,
    latest_stable_api_version,
    redact_secrets,
    token_info,
)
from src.mcp_catalog import load_mcp_catalog
from src.mcp_contract import descriptor_fingerprint
from src.mcp_render import parse_mcp_config, render_mcp_config

ROOT = Path(__file__).resolve().parents[1]
SUB = "11111111-2222-3333-4444-555555555555"
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
VM = f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.Compute/virtualMachines/vm-1"
STORAGE = f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.Storage/storageAccounts/st1"
EXPECTED_TOOLS = (
    "azure_subscriptions",
    "azure_resource_groups",
    "azure_resources",
    "azure_resource_get",
    "azure_resource_graph_query",
    "azure_activity_log",
    "azure_role_assignments",
    "azure_advisor_recommendations",
    "azure_resource_health",
    "azure_metrics",
)


def make_token(**claims: object) -> str:
    def part(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    payload: dict[str, object] = {
        "aud": "https://management.azure.com/",
        "exp": int(time.time()) + 3600,
        "tid": TENANT,
        "upn": "reader@example.test",
    }
    payload.update(claims)
    return f"{part({'alg': 'RS256'})}.{part(payload)}.c2lnbmF0dXJl"


class TokenTests(unittest.TestCase):
    def test_accepts_an_arm_token_and_masks_the_account(self) -> None:
        token = make_token()
        info = token_info(token)
        self.assertEqual(TENANT, info.tenant_id)
        self.assertEqual("r***@example.test", info.account)
        self.assertNotIn(token, repr(info))

    def test_refuses_wrong_expired_and_malformed_tokens(self) -> None:
        cases = {
            "audience": make_token(aud="499b84ac-1321-427f-aa17-267ca6975798"),
            "expired": make_token(exp=int(time.time()) - 10),
            "expiring": make_token(exp=int(time.time()) + 30),
            "tenant": make_token(tid="not-a-guid"),
            "expiry type": make_token(exp="soon"),
            "shape": "not a token",
            "payload": "aaa.!!!.bbb",
            "size": "a." + "b" * 20_000 + ".c",
        }
        for name, token in cases.items():
            with self.subTest(name), self.assertRaises(AzureReadError) as caught:
                token_info(token)
            self.assertNotIn(token, str(caught.exception))


class RequestTests(unittest.TestCase):
    def build(self, name: str, **arguments: object):
        return build_request(name, arguments, now=NOW)

    def test_each_operation_builds_a_fixed_read(self) -> None:
        cases = {
            ("azure_subscriptions", ()): ("GET", "/subscriptions"),
            ("azure_resource_groups", (("subscription_id", SUB),)): ("GET", f"/subscriptions/{SUB}/resourcegroups"),
            ("azure_resources", (("subscription_id", SUB), ("resource_group", "rg-app"))): (
                "GET", f"/subscriptions/{SUB}/resourceGroups/rg-app/resources",
            ),
            ("azure_resource_get", (("resource_id", VM), ("child_path", "instanceView"))): (
                "GET", VM + "/instanceView",
            ),
            ("azure_resource_graph_query", (("query", "Resources | take 1"),)): (
                "POST", "/providers/Microsoft.ResourceGraph/resources",
            ),
            ("azure_activity_log", (("subscription_id", SUB),)): (
                "GET", f"/subscriptions/{SUB}/providers/Microsoft.Insights/eventtypes/management/values",
            ),
            ("azure_role_assignments", (("scope", f"/subscriptions/{SUB}"),)): (
                "GET", f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleAssignments",
            ),
            ("azure_advisor_recommendations", (("subscription_id", SUB),)): (
                "GET", f"/subscriptions/{SUB}/providers/Microsoft.Advisor/recommendations",
            ),
            ("azure_resource_health", (("resource_id", VM),)): (
                "GET", VM + "/providers/Microsoft.ResourceHealth/availabilityStatuses/current",
            ),
            ("azure_metrics", (("resource_id", VM), ("metric_names", "Percentage CPU"))): (
                "GET", VM + "/providers/Microsoft.Insights/metrics",
            ),
        }
        self.assertEqual(set(EXPECTED_TOOLS), {name for name, _ in cases})
        for (name, arguments), (method, path) in cases.items():
            with self.subTest(name):
                request = self.build(name, **dict(arguments))
                self.assertEqual((method, path), (request.method, request.path))

    def test_filters_and_api_versions(self) -> None:
        request = self.build(
            "azure_resources", subscription_id=SUB,
            resource_type="Microsoft.ContainerRegistry/registries", name_contains="acr",
        )
        self.assertIn(
            ("$filter", "resourceType eq 'Microsoft.ContainerRegistry/registries' and substringof('acr', name)"),
            request.query,
        )
        get = self.build("azure_resource_get", resource_id=STORAGE, child_path="blobServices/default/containers")
        self.assertEqual("Microsoft.Storage/storageAccounts/blobServices/containers", get.resolve_api_version_for)
        self.assertEqual((), get.query)
        pinned = self.build("azure_resource_get", resource_id=VM, api_version="2024-07-01")
        self.assertEqual((("api-version", "2024-07-01"),), pinned.query)
        log = self.build("azure_activity_log", subscription_id=SUB, hours=2, resource_group="rg-app")
        self.assertIn(
            ("$filter", "eventTimestamp ge '2026-12-09T10:00:00Z' and eventTimestamp le "
             "'2026-12-09T12:00:00Z' and resourceGroupName eq 'rg-app'"),
            log.query,
        )

    def test_write_shaped_and_malformed_requests_are_refused(self) -> None:
        refused = [
            ("azure_resource_get", {"resource_id": VM + "/../other"}),
            ("azure_resource_get", {"resource_id": VM.replace("vm-1", "vm%2F1")}),
            ("azure_resource_get", {"resource_id": VM + "?api-version=1"}),
            ("azure_resource_get", {"resource_id": "https://evil.example/subscriptions/" + SUB}),
            ("azure_resource_get", {"resource_id": "/providers/Microsoft.Compute"}),
            ("azure_resource_get", {"resource_id": "/subscriptions/not-a-guid/x"}),
            ("azure_resource_get", {"resource_id": STORAGE + "/listKeys"}),
            ("azure_resource_get", {"resource_id": STORAGE, "child_path": "/regenerateKey"}),
            ("azure_resource_get", {"resource_id": STORAGE, "child_path": "regenerateKey"}),
            ("azure_resource_get", {"resource_id": VM, "api_version": "latest"}),
            ("azure_resource_get", {"resource_id": VM, "method": "DELETE"}),
            ("azure_resource_get", {}),
            ("azure_resources", {"subscription_id": SUB, "name_contains": "x') or true or ('"}),
            ("azure_resources", {"subscription_id": SUB, "tag_name": "env", "resource_type": "A.B/c"}),
            ("azure_resources", {"subscription_id": SUB, "tag_name": "a'b"}),
            ("azure_resources", {"subscription_id": SUB, "tag_value": "prod"}),
            ("azure_resource_graph_query", {"query": ""}),
            ("azure_resource_graph_query", {"query": "Resources", "top": 5000}),
            ("azure_activity_log", {"subscription_id": SUB, "hours": 500}),
            ("azure_resource_health", {}),
            ("azure_metrics", {"resource_id": f"/subscriptions/{SUB}"}),
            ("azure_metrics", {"resource_id": VM, "metric_names": "cpu", "interval": "PT2M"}),
            ("azure_start_vm", {"resource_id": VM}),
        ]
        for name, arguments in refused:
            with self.subTest(name=name, arguments=arguments), self.assertRaises(AzureReadError):
                build_request(name, arguments, now=NOW)

    def test_latest_stable_api_version_prefers_stable(self) -> None:
        provider = {"resourceTypes": [{"resourceType": "virtualMachines",
                                       "apiVersions": ["2025-01-01-preview", "2024-07-01", "2023-03-01"]}]}
        self.assertEqual("2024-07-01", latest_stable_api_version(provider, "virtualMachines"))
        self.assertIsNone(latest_stable_api_version(provider, "disks"))

    def test_redaction_keeps_flags_and_paging(self) -> None:
        payload = {
            "properties": {"connectionString": "Endpoint=sb://x;SharedAccessKey=abc",
                           "allowSharedKeyAccess": False, "adminPassword": None,
                           "osProfile": {"adminPassword": "hunter2"}},
            "$skipToken": "page-2",
        }
        redacted = redact_secrets(payload)
        self.assertEqual(REDACTED, redacted["properties"]["connectionString"])
        self.assertEqual(REDACTED, redacted["properties"]["osProfile"]["adminPassword"])
        self.assertIs(False, redacted["properties"]["allowSharedKeyAccess"])
        self.assertIsNone(redacted["properties"]["adminPassword"])
        self.assertEqual("page-2", redacted["$skipToken"])


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token = make_token()
        self.requests: list[httpx.Request] = []
        self.responses: dict[str, httpx.Response] = {}

        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            for prefix, response in self.responses.items():
                if request.url.path.startswith(prefix):
                    return response
            return httpx.Response(200, json={"value": []})

        self.broker = azure_broker.AzureBroker(
            self.token, token_info(self.token), transport=httpx.MockTransport(handle)
        )

    async def asyncTearDown(self) -> None:
        await self.broker.close()

    async def call(self, name: str, **arguments: object) -> dict:
        return await self.broker.handle({"op": "call", "name": name, "arguments": arguments})

    async def test_reads_go_only_to_arm_with_the_token(self) -> None:
        reply = await self.call("azure_resource_groups", subscription_id=SUB)
        self.assertEqual({"ok": True, "result": {"value": []}}, reply)
        sent = self.requests[0]
        self.assertEqual(("GET", "management.azure.com"), (sent.method, sent.url.host))
        self.assertEqual(f"Bearer {self.token}", sent.headers["Authorization"])

    async def test_api_version_comes_from_provider_metadata_with_parent_fallback(self) -> None:
        self.responses[f"/subscriptions/{SUB}/providers/Microsoft.Compute"] = httpx.Response(
            200, json={"resourceTypes": [{"resourceType": "virtualMachines", "apiVersions": ["2024-07-01"]}]}
        )
        self.responses[VM] = httpx.Response(200, json={"statuses": [{"code": "PowerState/running"}]})
        reply = await self.call("azure_resource_get", resource_id=VM, child_path="instanceView")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual("2024-07-01", self.requests[-1].url.params["api-version"])
        await self.call("azure_resource_get", resource_id=VM)
        metadata = [r for r in self.requests if r.url.path.endswith("/providers/Microsoft.Compute")]
        self.assertEqual(1, len(metadata), "provider metadata is cached per broker")

    async def test_errors_are_mapped_without_following_redirects(self) -> None:
        cases = {
            302: "redirect",
            401: "expired or was revoked",
            403: "cannot read this",
            429: "retry after 7",
            500: "HTTP 500",
        }
        for status_code, expected in cases.items():
            with self.subTest(status_code):
                self.requests.clear()
                headers = {"Location": "https://evil.example/", "Retry-After": "7"}
                self.responses = {"/subscriptions": httpx.Response(status_code, headers=headers, json={})}
                reply = await self.call("azure_subscriptions")
                self.assertFalse(reply["ok"])
                self.assertIn(expected, reply["message"])
                self.assertEqual(1, len(self.requests))
                self.assertNotIn(self.token, reply["message"])

    async def test_oversized_responses_and_invalid_calls_are_refused(self) -> None:
        self.responses = {"/subscriptions": httpx.Response(200, content=b"x" * (4_194_304 + 1))}
        reply = await self.call("azure_subscriptions")
        self.assertEqual(-32004, reply["code"])
        bad = await self.call("azure_resource_get", resource_id=STORAGE + "/listKeys")
        self.assertEqual(-32602, bad["code"])
        self.assertEqual(1, len(self.requests))

    async def test_results_are_redacted(self) -> None:
        self.responses = {"/subscriptions": httpx.Response(200, json={"value": [{"primaryKey": "k"}]})}
        reply = await self.call("azure_subscriptions")
        self.assertEqual(REDACTED, reply["result"]["value"][0]["primaryKey"])

    async def test_status_lock_and_expiry(self) -> None:
        status = await self.broker.handle({"op": "status"})
        self.assertEqual(TENANT, status["result"]["tenant_id"])
        self.assertNotIn(self.token, json.dumps(status))
        expired = azure_broker.AzureBroker(
            self.token, token_info(self.token), clock=lambda: time.time() + 7200
        )
        reply = await expired.handle({"op": "call", "name": "azure_subscriptions", "arguments": {}})
        await expired.close()
        self.assertIn("locked", reply["message"])
        self.assertTrue(expired.stopped.is_set())
        await self.broker.handle({"op": "lock"})
        self.assertTrue(self.broker.stopped.is_set())
        self.assertFalse((await self.broker.handle({"op": "other"}))["ok"])


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip_through_a_private_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            path = Path(directory) / "agentbot" / "azure.sock"
            token = make_token()
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"value": [SUB]}))
            broker = azure_broker.AzureBroker(token, token_info(token), transport=transport)
            ready = asyncio.Event()
            task = asyncio.create_task(azure_broker.serve(broker, path, ready=ready.set))
            await asyncio.wait_for(ready.wait(), 5)
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            self.assertEqual(0o700, path.parent.stat().st_mode & 0o777)
            result = await azure_broker.request(
                {"op": "call", "name": "azure_subscriptions", "arguments": {}}, path=path
            )
            self.assertEqual({"value": [SUB]}, result)
            with self.assertRaises(azure_broker.BrokerError):
                await azure_broker.request({"op": "call", "name": "nope", "arguments": {}}, path=path)
            await azure_broker.request({"op": "lock"}, path=path)
            await asyncio.wait_for(task, 5)
            self.assertFalse(path.exists())

    async def test_mcp_calls_pass_through_the_broker(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            os.chmod(directory, 0o700)
            path = azure_broker.socket_path()
            token = make_token()
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"value": ["rg-app"]}))
            broker = azure_broker.AzureBroker(token, token_info(token), transport=transport)
            ready = asyncio.Event()
            task = asyncio.create_task(azure_broker.serve(broker, path, ready=ready.set))
            await asyncio.wait_for(ready.wait(), 5)
            facade = AzureReadMcp()
            result = await facade.call_tool("azure_resource_groups", {"subscription_id": SUB})
            self.assertEqual({"value": ["rg-app"]}, json.loads(result.content[0].text))
            with self.assertRaises(MCPError) as refused:
                await facade.call_tool("azure_resource_get", {"resource_id": STORAGE + "/listKeys"})
            self.assertEqual(-32602, refused.exception.code)
            self.assertNotIn(token, str(refused.exception))
            await azure_broker.request({"op": "lock"}, path=path)
            await asyncio.wait_for(task, 5)

    async def test_locked_mcp_calls_report_how_to_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            with self.assertRaises(MCPError) as caught:
                await AzureReadMcp().call_tool("azure_subscriptions", {})
            self.assertEqual(-32000, caught.exception.code)
            self.assertIn("agentbot azure unlock", str(caught.exception))
            with self.assertRaises(MCPError) as unknown:
                await AzureReadMcp().call_tool("azure_vm_start", {})
            self.assertEqual(-32601, unknown.exception.code)


class ContractTests(unittest.TestCase):
    def test_tool_surface_matches_contract_and_catalog(self) -> None:
        tools = AzureReadMcp().tools()
        self.assertEqual(EXPECTED_TOOLS, tuple(tool.name for tool in tools))
        self.assertTrue(all(tool.annotations and tool.annotations.read_only_hint for tool in tools))
        contract = json.loads((ROOT / "mcp/contracts/azure_read.json").read_text())
        self.assertEqual(
            {item["name"]: item["descriptor_fingerprint"] for item in contract["tools"]},
            {tool.name: descriptor_fingerprint(tool) for tool in tools},
        )
        entry = next(e for e in load_mcp_catalog(ROOT / "mcp/catalog.json").entries if e.id == "azure_read")
        self.assertTrue(entry.eligible)
        self.assertEqual(EXPECTED_TOOLS, entry.allowed_tools)
        self.assertEqual(tuple(descriptor_fingerprint(t) for t in tools), entry.descriptor_fingerprints)
        self.assertEqual(("none", ()), (entry.credential.mode, entry.credential.environment))
        native = parse_mcp_config("codex", render_mcp_config("codex", "", (entry,)))["mcp_servers"][entry.name]
        self.assertEqual(["XDG_RUNTIME_DIR"], list(native["env_vars"]))
        capabilities = build_azure_stdio_server(AzureReadMcp()).get_capabilities()
        self.assertIsNone(capabilities.prompts)
        self.assertIsNone(capabilities.resources)


class InstallationCheckTests(unittest.TestCase):
    def git(self, *args: str, cwd: Path) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    def test_refuses_local_changes_and_unpublished_commits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            remote, work = root / "remote.git", root / "work"
            self.git("init", "--bare", "-q", str(remote), cwd=root)
            self.git("clone", "-q", str(remote), str(work), cwd=root)
            for key, value in (("user.email", "t@example.test"), ("user.name", "t"), ("commit.gpgsign", "false")):
                self.git("config", key, value, cwd=work)
            (work / "a.py").write_text("x = 1\n")
            self.git("add", "a.py", cwd=work)
            self.git("commit", "-q", "-m", "one", cwd=work)
            self.git("push", "-q", "origin", "HEAD", cwd=work)
            azure_broker.check_installation(work)
            (work / "a.py").write_text("x = 2\n")
            with self.assertRaisesRegex(azure_broker.BrokerError, "local changes"):
                azure_broker.check_installation(work)
            self.git("commit", "-q", "-am", "two", cwd=work)
            with self.assertRaisesRegex(azure_broker.BrokerError, "no remote branch"):
                azure_broker.check_installation(work)
            with self.assertRaisesRegex(azure_broker.BrokerError, "not a Git checkout"):
                azure_broker.check_installation(root)


class CliTests(unittest.TestCase):
    def run_cli(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        import contextlib
        import io

        from src.cli import main

        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.argv", ["agentbot", "--root", str(ROOT), *argv]),
            patch("sys.stdin", io.StringIO(stdin)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main()
        return code, out.getvalue(), err.getvalue()

    def test_status_lock_and_refused_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            self.assertEqual((0, "  Azure is locked.\n", ""), self.run_cli("azure", "status"))
            self.assertEqual(0, self.run_cli("azure", "lock")[0])
            bad = make_token(aud="https://graph.microsoft.com")
            with patch.object(azure_broker, "check_installation"), patch.object(azure_broker, "start") as start:
                start.side_effect = AzureReadError("The token is not for Azure Resource Manager")
                code, out, err = self.run_cli("azure", "unlock", "--stdin", stdin=bad + "\n")
            self.assertEqual(1, code)
            self.assertIn("not for Azure Resource Manager", err)
            self.assertNotIn(bad, out + err)
            start.assert_called_once_with(bad)


@unittest.skipUnless(Path("/proc/self/status").exists(), "needs Linux /proc")
class BrokerProcessTests(unittest.TestCase):
    def test_started_broker_is_non_dumpable_and_stops_on_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            environ = dict(os.environ, XDG_RUNTIME_DIR=directory)
            token = make_token()
            info = azure_broker.start(token, root=ROOT, environ=environ)
            self.assertEqual(TENANT, info.tenant_id)
            path = azure_broker.socket_path(environ)
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.connect(str(path))
                    raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                pid = struct.unpack("3i", raw)[0]
                # A non-dumpable process's /proc files belong to root.
                self.assertEqual(0, os.stat(f"/proc/{pid}/environ").st_uid)
                with self.assertRaises(PermissionError):
                    Path(f"/proc/{pid}/mem").read_bytes()
                self.assertEqual(TENANT, azure_broker.status(path)["tenant_id"])
            finally:
                self.assertTrue(azure_broker.lock(path))
            self.assertIsNone(azure_broker.status(path))


if __name__ == "__main__":
    unittest.main()
