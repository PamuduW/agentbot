from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from mcp import MCPError
from src import azure_broker, azure_daemon, azure_mac
from src.azure_aks_ops import ALLOWED_PATH
from src.azure_operations import ALL as ALL_OPERATIONS
from src.azure_operations import shape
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
AKS = "6dae42f8-4368-4678-94ff-3960e28e3630"
DEVOPS = "499b84ac-1321-427f-aa17-267ca6975798"
CLUSTER = f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.ContainerService/managedClusters/aks-1"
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
AKS_TOOLS = ("aks_namespaces", "aks_nodes", "aks_pods", "aks_deployments", "aks_events")
DEVOPS_TOOLS = (
    "devops_organizations",
    "devops_projects",
    "devops_repositories",
    "devops_file",
    "devops_tree",
    "devops_commits",
    "devops_pull_requests",
    "devops_pull_request",
    "devops_pipelines",
    "devops_builds",
    "devops_build_log",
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
            "audience": make_token(aud="https://graph.microsoft.com"),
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
        self.assertEqual(set(EXPECTED_TOOLS[:10]), {name for name, _ in cases})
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
            azure_broker.prepare([self.token]), transport=httpx.MockTransport(handle)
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
            401: "expired, was revoked",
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
            azure_broker.prepare([self.token]), clock=lambda: time.time() + 7200
        )
        reply = await expired.handle({"op": "call", "name": "azure_subscriptions", "arguments": {}})
        await expired.close()
        self.assertIn("locked", reply["message"])
        self.assertTrue(expired.stopped.is_set())
        await self.broker.handle({"op": "lock"})
        self.assertTrue(self.broker.stopped.is_set())
        self.assertFalse((await self.broker.handle({"op": "other"}))["ok"])


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_caller_is_served_where_it_cannot_be_identified(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(azure_broker, "peer_uid", return_value=None):
            os.chmod(directory, 0o700)
            path = Path(directory) / "agentbot" / "azure.sock"
            ready = asyncio.Event()
            broker = azure_broker.AzureBroker(azure_broker.prepare([make_token()]))
            task = asyncio.create_task(azure_broker.serve(broker, path, ready=ready.set))
            await asyncio.wait_for(ready.wait(), 5)
            with self.assertRaises(azure_broker.BrokerUnavailableError):
                await azure_broker.request({"op": "status"}, path=path)
            broker.stopped.set()
            await asyncio.wait_for(task, 5)

    @unittest.skipUnless(sys.platform == "linux", "the broker serves only on Linux")
    async def test_round_trip_through_a_private_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            path = Path(directory) / "agentbot" / "azure.sock"
            token = make_token()
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"value": [SUB]}))
            broker = azure_broker.AzureBroker(azure_broker.prepare([token]), transport=transport)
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

    @unittest.skipUnless(sys.platform == "linux", "the broker serves only on Linux")
    async def test_mcp_calls_pass_through_the_broker(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            os.chmod(directory, 0o700)
            path = azure_broker.socket_path()
            token = make_token()
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"value": ["rg-app"]}))
            broker = azure_broker.AzureBroker(azure_broker.prepare([token]), transport=transport)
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

    def test_aks_reads_are_their_own_opt_in_entry(self) -> None:
        tools = AzureReadMcp("azure_aks_read").tools()
        self.assertEqual(AKS_TOOLS, tuple(tool.name for tool in tools))
        contract = json.loads((ROOT / "mcp/contracts/azure_aks_read.json").read_text())
        self.assertEqual(
            {item["name"]: item["descriptor_fingerprint"] for item in contract["tools"]},
            {tool.name: descriptor_fingerprint(tool) for tool in tools},
        )
        entries = {e.id: e for e in load_mcp_catalog(ROOT / "mcp/catalog.json").entries}
        entry = entries["azure_aks_read"]
        self.assertTrue(entry.eligible and entry.opt_in)
        self.assertFalse(entries["azure_read"].opt_in or entries["azure_devops_read"].opt_in)
        self.assertEqual(AKS_TOOLS, entry.allowed_tools)
        self.assertEqual(tuple(descriptor_fingerprint(t) for t in tools), entry.descriptor_fingerprints)
        self.assertEqual(("agentbot", "mcp", "serve", "--catalog-id", "azure_aks_read"), tuple(entry.entrypoint))


class UnlockTests(unittest.TestCase):
    def test_tokens_are_classified_and_must_belong_together(self) -> None:
        unlock = azure_broker.prepare([make_token(aud=DEVOPS), make_token()], ["contoso"])
        self.assertEqual(["arm", "devops"], unlock.summary()["services"])
        self.assertEqual(["contoso"], unlock.summary()["devops_organizations"])
        # Without --devops-org the broker lists the organizations itself.
        self.assertEqual((), azure_broker.prepare([make_token(aud=DEVOPS)]).devops_organizations)
        named = azure_broker.prepare([make_token(aud=DEVOPS)], ["Contoso", "fabrikam", "contoso"])
        self.assertEqual(("Contoso", "fabrikam"), named.devops_organizations)
        refused = {
            "duplicate": ([make_token(), make_token()], ()),
            "tenants": ([make_token(), make_token(aud=AKS, tid="bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee")], ()),
            "organization without token": ([make_token()], ["contoso"]),
            "bad organization": ([make_token(aud=DEVOPS)], ["contoso/../x"]),
            "aks alone": ([make_token(aud=AKS)], ()),
            "none": ([], ()),
        }
        for name, (tokens, organizations) in refused.items():
            with self.subTest(name), self.assertRaises(AzureReadError):
                azure_broker.prepare(tokens, organizations)


class DevOpsRequestTests(unittest.TestCase):
    def build(self, name: str, **arguments: object):
        return build_request(name, arguments, now=NOW, operations=ALL_OPERATIONS)

    def test_each_operation_builds_a_fixed_read(self) -> None:
        repo = {"project": "Web App", "repository": "api"}
        cases = {
            "devops_projects": ({}, "/_apis/projects"),
            "devops_repositories": ({"project": "Web App"}, "/Web%20App/_apis/git/repositories"),
            "devops_file": ({**repo, "path": "/src/a.py", "branch": "main"}, "/Web%20App/_apis/git/repositories/api/items"),
            "devops_tree": (repo, "/Web%20App/_apis/git/repositories/api/items"),
            "devops_commits": (repo, "/Web%20App/_apis/git/repositories/api/commits"),
            "devops_pull_requests": ({"project": "Web App"}, "/Web%20App/_apis/git/pullrequests"),
            "devops_pull_request": ({**repo, "pull_request_id": 7, "threads": True},
                                    "/Web%20App/_apis/git/repositories/api/pullRequests/7/threads"),
            "devops_pipelines": ({"project": "Web App", "pipeline_id": 3}, "/Web%20App/_apis/pipelines/3/runs"),
            "devops_builds": ({"project": "Web App", "branch": "main"}, "/Web%20App/_apis/build/builds"),
            "devops_build_log": ({"project": "Web App", "build_id": 9, "log_id": 4, "start_line": 10, "lines": 5},
                                 "/Web%20App/_apis/build/builds/9/logs/4"),
        }
        self.assertEqual(set(DEVOPS_TOOLS) - {"devops_organizations"}, set(cases))
        for name, (arguments, path) in cases.items():
            with self.subTest(name):
                request = self.build(name, **arguments)
                self.assertEqual(("devops", path, "GET", None), (request.service, request.path, request.method, request.organization))
                named = self.build(name, **arguments, organization="Fabrikam")
                self.assertEqual("Fabrikam", named.organization)
        listing = self.build("devops_organizations")
        self.assertTrue(listing.local)
        log = self.build("devops_build_log", project="p", build_id=9, log_id=4, start_line=10, lines=5)
        self.assertIn(("endLine", "14"), log.query)

    def test_malformed_requests_are_refused(self) -> None:
        refused = [
            ("devops_repositories", {"project": "a/b"}),
            ("devops_repositories", {"project": ".."}),
            ("devops_file", {"project": "p", "repository": "r", "path": "/a/../b"}),
            ("devops_file", {"project": "p", "repository": "r", "path": "a.py"}),
            ("devops_commits", {"project": "p", "repository": "r", "branch": "a..b"}),
            ("devops_pull_requests", {"project": "p", "status": "merged"}),
            ("devops_projects", {"organization": "contoso/../x"}),
            ("devops_projects", {"organization": "app.vssps.visualstudio.com"}),
            ("devops_organizations", {"organization": "contoso"}),
            ("devops_wiql", {"project": "p", "query": "SELECT [System.Id] FROM WorkItems"}),
            ("devops_work_items", {"ids": [1]}),
            ("devops_build_log", {"project": "p", "build_id": 1, "log_id": 1, "lines": 9000}),
        ]
        for name, arguments in refused:
            with self.subTest(name=name, arguments=arguments), self.assertRaises(AzureReadError):
                self.build(name, **arguments)


class AksRequestTests(unittest.TestCase):
    def build(self, name: str, **arguments: object):
        return build_request(name, arguments, now=NOW, operations=ALL_OPERATIONS)

    def test_reads_name_the_cluster_and_a_fixed_path(self) -> None:
        cases = {
            ("aks_namespaces", ()): "/api/v1/namespaces",
            ("aks_nodes", ()): "/api/v1/nodes",
            ("aks_pods", ()): "/api/v1/pods",
            ("aks_pods", (("namespace", "web"),)): "/api/v1/namespaces/web/pods",
            ("aks_deployments", (("namespace", "web"),)): "/apis/apps/v1/namespaces/web/deployments",
            ("aks_events", (("object_name", "web-1"),)): "/api/v1/events",
        }
        for (name, extra), path in cases.items():
            with self.subTest(name=name, extra=extra):
                request = self.build(name, cluster_id=CLUSTER, **dict(extra))
                self.assertEqual(("aks", "GET", path, CLUSTER), (request.service, request.method, request.path, request.cluster))
                self.assertTrue(ALLOWED_PATH.fullmatch(request.path))

    def test_malformed_requests_are_refused(self) -> None:
        refused = [
            ("aks_pods", {"cluster_id": VM}),
            ("aks_pods", {"cluster_id": CLUSTER + "/agentPools/p1"}),
            ("aks_pods", {"cluster_id": CLUSTER, "namespace": "Web"}),
            ("aks_pods", {"cluster_id": CLUSTER, "namespace": "../secrets"}),
            ("aks_pods", {"cluster_id": CLUSTER, "label_selector": "app=web&x=1"}),
            ("aks_events", {"cluster_id": CLUSTER, "object_name": "a,b"}),
            ("aks_nodes", {"cluster_id": CLUSTER, "limit": 5000}),
        ]
        for name, arguments in refused:
            with self.subTest(name=name, arguments=arguments), self.assertRaises(AzureReadError):
                self.build(name, **arguments)
        self.assertIsNone(ALLOWED_PATH.fullmatch("/api/v1/namespaces/web/secrets"))
        self.assertIsNone(ALLOWED_PATH.fullmatch("/api/v1/namespaces/web/pods/web-1/exec"))

    def test_kubernetes_results_lose_env_values_and_copied_manifests(self) -> None:
        pod = {
            "metadata": {"name": "web-1", "namespace": "web", "managedFields": [{"x": 1}],
                         "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{...}", "team": "a"}},
            "spec": {"nodeName": "node-1", "containers": [{"env": [{"name": "DB", "value": "pw"},
                                                                  {"name": "REF", "valueFrom": {}}]}]},
            "status": {"phase": "Running", "startTime": "t",
                       "containerStatuses": [{"ready": False, "restartCount": 3,
                                              "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]},
        }
        shaped = shape("aks_pods", {"summary": False}, {"items": [pod]})
        item = shaped["items"][0]
        self.assertNotIn("managedFields", item["metadata"])
        self.assertEqual(REDACTED, item["metadata"]["annotations"]["kubectl.kubernetes.io/last-applied-configuration"])
        self.assertEqual("a", item["metadata"]["annotations"]["team"])
        self.assertEqual([{"name": "DB", "value": REDACTED}, {"name": "REF", "valueFrom": {}}],
                         item["spec"]["containers"][0]["env"])
        summary = shape("aks_pods", {}, {"items": [pod], "metadata": {"continue": "c"}})
        self.assertEqual(
            {"pods": [{"namespace": "web", "name": "web-1", "phase": "Running", "ready": "0/1", "restarts": 3,
                       "waiting": ["CrashLoopBackOff"], "node": "node-1", "started": "t"}], "continue": "c"},
            summary,
        )


class MultiServiceBrokerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tokens = {"arm": make_token(), "aks": make_token(aud=AKS), "devops": make_token(aud=DEVOPS)}
        self.requests: list[httpx.Request] = []
        kubeconfig = (
            "apiVersion: v1\nclusters:\n- cluster:\n    certificate-authority-data: "
            + base64.b64encode(b"-----BEGIN CERTIFICATE-----").decode()
            + "\n    server: https://aks-1-dns.hcp.westeurope.azmk8s.io:443\n  name: aks-1\n"
            "users:\n- user:\n    client-key-data: c2VjcmV0\n"
        )
        self.credential = {"kubeconfigs": [{"name": "clusterUser", "value": base64.b64encode(kubeconfig.encode()).decode()}]}

        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.path.endswith("/listClusterUserCredential"):
                return httpx.Response(200, json=self.credential)
            if request.url.path.endswith("/logs/4"):
                return httpx.Response(200, text="line one\n", headers={"content-type": "text/plain"})
            return httpx.Response(200, json={"items": [], "value": []})

        self.context = patch("src.azure_broker.ssl.create_default_context", return_value=ssl.create_default_context())
        self.create_context = self.context.start()
        self.broker = azure_broker.AzureBroker(
            azure_broker.prepare(list(self.tokens.values()), ["contoso"]), transport=httpx.MockTransport(handle)
        )

    async def asyncTearDown(self) -> None:
        self.context.stop()
        await self.broker.close()

    async def call(self, name: str, **arguments: object) -> dict:
        return await self.broker.handle({"op": "call", "name": name, "arguments": arguments})

    async def test_devops_reads_go_to_the_unlocked_organization(self) -> None:
        reply = await self.call("devops_repositories", project="Web App")
        self.assertTrue(reply["ok"], reply)
        sent = self.requests[-1]
        self.assertEqual(("GET", "dev.azure.com", "/contoso/Web%20App/_apis/git/repositories"),
                         (sent.method, sent.url.host, sent.url.raw_path.decode().split("?")[0]))
        self.assertEqual(f"Bearer {self.tokens['devops']}", sent.headers["Authorization"])
        named = await self.call("devops_projects", organization="CONTOSO")
        self.assertTrue(named["ok"], named)
        self.assertEqual("/contoso/_apis/projects", self.requests[-1].url.path)
        log = await self.call("devops_build_log", project="p", build_id=9, log_id=4)
        self.assertEqual({"text": "line one\n"}, log["result"])

    async def test_aks_reads_use_the_cluster_ca_and_the_aks_token(self) -> None:
        reply = await self.call("aks_pods", cluster_id=CLUSTER, namespace="web")
        self.assertTrue(reply["ok"], reply)
        credential, read = self.requests
        self.assertEqual(("POST", "management.azure.com"), (credential.method, credential.url.host))
        self.assertEqual(f"Bearer {self.tokens['arm']}", credential.headers["Authorization"])
        self.assertEqual(("GET", "aks-1-dns.hcp.westeurope.azmk8s.io", "/api/v1/namespaces/web/pods"),
                         (read.method, read.url.host, read.url.path))
        self.assertEqual(f"Bearer {self.tokens['aks']}", read.headers["Authorization"])
        self.assertEqual("-----BEGIN CERTIFICATE-----", self.create_context.call_args.kwargs["cadata"])
        self.assertEqual({"pods": [], "continue": None}, reply["result"])
        self.assertNotIn("c2VjcmV0", json.dumps(reply))
        await self.call("aks_nodes", cluster_id=CLUSTER)
        self.assertEqual(1, sum(r.url.path.endswith("listClusterUserCredential") for r in self.requests))

    async def test_aks_server_outside_azure_is_refused(self) -> None:
        kubeconfig = "    certificate-authority-data: eA==\n    server: https://evil.example:443\n"
        self.credential["kubeconfigs"][0]["value"] = base64.b64encode(kubeconfig.encode()).decode()
        reply = await self.call("aks_nodes", cluster_id=CLUSTER)
        self.assertIn("not an AKS address", reply["message"])
        self.assertEqual(1, len(self.requests))

    async def test_a_service_that_was_not_unlocked_says_so(self) -> None:
        broker = azure_broker.AzureBroker(azure_broker.prepare([self.tokens["arm"]]))
        reply = await broker.handle({"op": "call", "name": "devops_projects", "arguments": {}})
        await broker.close()
        self.assertIn("Azure DevOps is not unlocked", reply["message"])
        status = await self.broker.handle({"op": "status"})
        self.assertEqual(["arm", "aks", "devops"], status["result"]["services"])
        self.assertEqual(["contoso"], status["result"]["devops_organizations"])

    async def test_the_final_check_refuses_writes_whatever_builds_them(self) -> None:
        url = httpx.URL
        cases = [
            ("arm", "DELETE", url("https://management.azure.com/subscriptions/x"), "management.azure.com", False),
            ("arm", "POST", url(f"https://management.azure.com{CLUSTER}/listClusterUserCredential"),
             "management.azure.com", False),
            ("devops", "POST", url("https://dev.azure.com/contoso/p/_apis/git/repositories"), "dev.azure.com", False),
            ("devops", "GET", url("https://dev.azure.com/other/_apis/projects"), "dev.azure.com", False),
            ("devops", "POST", url("https://dev.azure.com/contoso/p/_apis/wit/wiql"), "dev.azure.com", False),
            ("devops", "GET", url("https://dev.azure.com/_apis/projects"), "dev.azure.com", False),
            ("accounts", "GET", url("https://app.vssps.visualstudio.com/_apis/accounts"),
             "app.vssps.visualstudio.com", False),
            ("accounts", "GET", url("https://app.vssps.visualstudio.com/_apis/projects"),
             "app.vssps.visualstudio.com", True),
            ("accounts", "POST", url("https://app.vssps.visualstudio.com/_apis/accounts"),
             "app.vssps.visualstudio.com", True),
            ("aks", "GET", url("https://a.azmk8s.io/api/v1/namespaces/web/secrets"), "a.azmk8s.io", False),
            ("arm", "GET", url("https://evil.example/subscriptions"), "management.azure.com", False),
        ]
        for service, method, address, host, internal in cases:
            with self.subTest(service=service, method=method, url=str(address)), self.assertRaises(azure_broker.BrokerError):
                self.broker._check(service, method, address, host, internal=internal)


class DevOpsOrganizationTests(unittest.IsolatedAsyncioTestCase):
    MEMBER = "d6245f20-2af8-44f4-9451-8107cb2767db"

    async def asyncSetUp(self) -> None:
        self.token = make_token(aud=DEVOPS)
        self.requests: list[httpx.Request] = []
        self.accounts: object = {
            "count": 3,
            "value": [{"accountName": "fabrikam"}, {"accountName": "Contoso"}, {"accountName": "bad/name"}],
        }
        self.profile_status = 200

    def broker(self, organizations: tuple[str, ...] = ()) -> azure_broker.AzureBroker:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.path == "/_apis/profile/profiles/me":
                return httpx.Response(self.profile_status, json={"id": self.MEMBER})
            if request.url.path == "/_apis/accounts":
                return httpx.Response(200, json=self.accounts)
            return httpx.Response(200, json={"value": []})

        return azure_broker.AzureBroker(
            azure_broker.prepare([self.token], organizations), transport=httpx.MockTransport(handle)
        )

    async def test_unlock_lists_the_accounts_organizations(self) -> None:
        broker = self.broker()
        await broker.load_organizations()
        profile, accounts = self.requests
        self.assertEqual(("GET", "app.vssps.visualstudio.com"), (profile.method, profile.url.host))
        self.assertEqual(f"Bearer {self.token}", profile.headers["Authorization"])
        self.assertEqual(self.MEMBER, accounts.url.params["memberId"])
        listing = await broker.handle({"op": "call", "name": "devops_organizations", "arguments": {}})
        self.assertEqual({"organizations": ["Contoso", "fabrikam"]}, listing["result"])
        self.assertEqual(2, len(self.requests))
        status = await broker.handle({"op": "status"})
        self.assertEqual(["Contoso", "fabrikam"], status["result"]["devops_organizations"])
        await broker.close()

    async def test_each_call_reads_one_of_those_organizations(self) -> None:
        broker = self.broker()
        await broker.load_organizations()
        call = {"op": "call", "name": "devops_projects"}
        ambiguous = await broker.handle({**call, "arguments": {}})
        self.assertEqual("Name the organization: one of Contoso, fabrikam", ambiguous["message"])
        outside = await broker.handle({**call, "arguments": {"organization": "northwind"}})
        self.assertIn("northwind is not one of your Azure DevOps organizations", outside["message"])
        self.assertEqual(2, len(self.requests))
        reply = await broker.handle({**call, "arguments": {"organization": "contoso"}})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(("dev.azure.com", "/Contoso/_apis/projects"), (self.requests[-1].url.host, self.requests[-1].url.path))
        await broker.close()

    async def test_named_organizations_skip_discovery(self) -> None:
        broker = self.broker(("contoso",))
        await broker.load_organizations()
        self.assertEqual([], self.requests)
        reply = await broker.handle({"op": "call", "name": "devops_projects", "arguments": {}})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual("/contoso/_apis/projects", self.requests[-1].url.path)
        await broker.close()

    async def test_discovery_failures_explain_the_way_out(self) -> None:
        self.profile_status = 401
        broker = self.broker()
        with self.assertRaisesRegex(azure_broker.BrokerError, "Could not list your Azure DevOps organizations.*--devops-org"):
            await broker.load_organizations()
        await broker.close()
        self.profile_status, self.accounts = 200, {"count": 0, "value": []}
        broker = self.broker()
        with self.assertRaisesRegex(azure_broker.BrokerError, "belongs to no Azure DevOps organization"):
            await broker.load_organizations()
        await broker.close()

    @patch.object(azure_broker.sys, "platform", "linux")
    def test_start_reports_a_discovery_failure(self) -> None:
        process = MagicMock()
        process.stdout.readline.return_value = b"error Could not list your Azure DevOps organizations\n"
        with patch("src.azure_broker.subprocess.Popen", return_value=process), patch.object(azure_broker, "lock"):
            with self.assertRaisesRegex(azure_broker.BrokerError, "^Could not list your Azure DevOps organizations$"):
                azure_broker.start(azure_broker.prepare([self.token]))
        sent = json.loads(process.stdin.write.call_args.args[0])
        self.assertEqual([], sent["devops_organizations"])


class DevOpsContractTests(unittest.TestCase):
    def test_devops_surface_matches_contract_and_catalog(self) -> None:
        tools = AzureReadMcp("azure_devops_read").tools()
        self.assertEqual(DEVOPS_TOOLS, tuple(tool.name for tool in tools))
        contract = json.loads((ROOT / "mcp/contracts/azure_devops_read.json").read_text())
        self.assertEqual(
            {item["name"]: item["descriptor_fingerprint"] for item in contract["tools"]},
            {tool.name: descriptor_fingerprint(tool) for tool in tools},
        )
        entry = next(e for e in load_mcp_catalog(ROOT / "mcp/catalog.json").entries if e.id == "azure_devops_read")
        self.assertEqual(DEVOPS_TOOLS, entry.allowed_tools)
        self.assertEqual(tuple(descriptor_fingerprint(t) for t in tools), entry.descriptor_fingerprints)
        self.assertEqual(("agentbot", "mcp", "serve", "--catalog-id", "azure_devops_read"), tuple(entry.entrypoint))


class PeerTests(unittest.TestCase):
    def test_the_caller_is_proved_on_this_system(self) -> None:
        ours, theirs = socket.socketpair(socket.AF_UNIX)
        with ours, theirs:
            expected = os.getuid() if sys.platform == "linux" else azure_broker.peer_uid(ours)
            self.assertEqual(expected, azure_broker.peer_uid(ours))
        self.assertIsNone(azure_broker.peer_uid(None))

    def test_a_simulated_mac_reads_the_effective_user(self) -> None:
        connection = MagicMock()
        with patch.object(azure_broker.sys, "platform", "darwin"):
            connection.getsockopt.return_value = struct.pack("=IIh2x16I", 0, 501, 1, *range(16))
            self.assertEqual(501, azure_broker.peer_uid(connection))
            connection.getsockopt.assert_called_with(0, 1, 76)
            for answer in (struct.pack("=IIh2x16I", 7, 501, 1, *range(16)), b"", b"\0" * 4):
                connection.getsockopt.return_value = answer
                self.assertIsNone(azure_broker.peer_uid(connection))
            connection.getsockopt.side_effect = OSError
            self.assertIsNone(azure_broker.peer_uid(connection))

    def test_a_simulated_mac_sends_nothing_to_another_users_socket(self) -> None:
        import pwd

        connection = MagicMock()
        account = MagicMock(pw_uid=480)
        with patch.object(azure_broker.sys, "platform", "darwin"), patch.object(pwd, "getpwnam", return_value=account):
            for uid, trusted in ((0, True), (480, True), (501, False), (None, False)):
                with patch.object(azure_broker, "peer_uid", return_value=uid):
                    if trusted:
                        azure_broker._check_mac_service(connection)
                    else:
                        with self.assertRaises(azure_broker.BrokerUnavailableError):
                            azure_broker._check_mac_service(connection)

    def test_a_simulated_mac_without_the_service_says_how_to_set_it_up(self) -> None:
        unlock = azure_broker.prepare([make_token()])
        with (
            patch.object(azure_broker.sys, "platform", "darwin"),
            patch.object(azure_broker, "socket_path", return_value=Path("/nonexistent/azure.sock")),
            self.assertRaisesRegex(azure_broker.BrokerError, "agentbot azure setup"),
        ):
            azure_broker.start(unlock)


class MacDaemonTests(unittest.IsolatedAsyncioTestCase):
    """The Mac's service, with a socket opened here in launchd's place."""

    async def asyncSetUp(self) -> None:
        # On a Mac the client would refuse this socket, which launchd did not open.
        trusted = patch.object(azure_broker, "_check_mac_service")
        trusted.start()
        self.addCleanup(trusted.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "azure.sock"
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.path))
        self.listener.listen()
        self.addCleanup(lambda: self.listener.close())
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.host == "app.vssps.visualstudio.com":
                return httpx.Response(500)
            return httpx.Response(200, json={"value": [SUB]})

        return httpx.MockTransport(handle)

    def start(self, owner: int | None = None, clock=time.time, idle_seconds: float = 20) -> asyncio.Task[None]:
        daemon = azure_daemon.AzureDaemon(
            os.getuid() if owner is None else owner,
            make_broker=lambda unlock: azure_broker.AzureBroker(unlock, transport=self.transport(), clock=clock),
            idle_seconds=idle_seconds,
        )
        task = asyncio.create_task(daemon.serve([self.listener]))
        self.addCleanup(task.cancel)
        return task

    async def ask(self, **message: object) -> object:
        return await azure_broker.request(message, path=self.path)

    async def test_unlock_read_and_lock(self) -> None:
        task = self.start()
        with self.assertRaisesRegex(azure_broker.BrokerError, "Azure is locked"):
            await self.ask(op="status")
        token = make_token()
        summary = await self.ask(op="unlock", tokens=[token], devops_organizations=[])
        self.assertEqual(TENANT, summary["tenant_id"])
        self.assertNotIn(token, json.dumps(summary))
        self.assertEqual({"value": [SUB]}, await self.ask(op="call", name="azure_subscriptions", arguments={}))
        self.assertEqual(f"Bearer {token}", self.requests[-1].headers["Authorization"])
        with self.assertRaises(azure_broker.BrokerError):
            await self.ask(op="call", name="azure_vm_start", arguments={})
        # A second unlock replaces the first token.
        other = make_token(upn="other@example.test")
        await self.ask(op="unlock", tokens=[other])
        await self.ask(op="call", name="azure_subscriptions", arguments={})
        self.assertEqual(f"Bearer {other}", self.requests[-1].headers["Authorization"])
        self.assertEqual("locked", await self.ask(op="lock"))
        await asyncio.wait_for(task, 5)
        self.assertTrue(self.path.exists(), "the socket belongs to launchd")

    async def test_bad_tokens_and_failed_discovery_leave_it_locked(self) -> None:
        self.start()
        bad = make_token(aud="https://graph.microsoft.com")
        for message, expected in (
            ({"tokens": [bad]}, "not for Azure"),
            ({"tokens": 3}, "Invalid unlock"),
            ({}, "Invalid unlock"),
            ({"tokens": [None]}, "."),
            ({"tokens": [make_token(aud=DEVOPS)]}, "Could not list your Azure DevOps"),
        ):
            with self.assertRaisesRegex(azure_broker.BrokerError, expected) as refused:
                await self.ask(op="unlock", **message)
            self.assertNotIn(bad, str(refused.exception))
            with self.assertRaisesRegex(azure_broker.BrokerError, "locked"):
                await self.ask(op="status")

    async def test_another_user_gets_no_answer(self) -> None:
        self.start(owner=os.getuid() + 1)
        for operation in ("status", "unlock", "lock"):
            with self.assertRaises(azure_broker.BrokerUnavailableError):
                await self.ask(op=operation, tokens=[make_token()])

    async def test_it_ends_without_a_token_and_when_the_token_expires(self) -> None:
        await asyncio.wait_for(self.start(idle_seconds=0.2), 5)
        self.listener.close()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.path = self.path.with_name("second.sock")
        self.listener.bind(str(self.path))
        self.listener.listen()
        now = [time.time()]
        task = self.start(clock=lambda: now[0])
        await self.ask(op="unlock", tokens=[make_token()])
        now[0] += 7200
        with self.assertRaisesRegex(azure_broker.BrokerError, "locked"):
            await self.ask(op="call", name="azure_subscriptions", arguments={})
        await asyncio.wait_for(task, 5)

    def test_it_refuses_the_owners_account_and_root(self) -> None:
        mine = os.getuid()
        with self.assertRaises(azure_broker.BrokerError):
            azure_daemon.check_account(mine)
        with patch.object(azure_daemon.os, "geteuid", return_value=0), self.assertRaises(azure_broker.BrokerError):
            azure_daemon.check_account(mine + 1)
        if mine:
            azure_daemon.check_account(mine + 1)


    async def test_an_agents_request_checks_who_opened_the_socket(self) -> None:
        received = []
        server = await asyncio.start_unix_server(lambda reader, _writer: received.append(reader), sock=self.listener)
        refuse = azure_broker.BrokerUnavailableError("not the service")
        with patch.object(azure_broker, "_check_mac_service", side_effect=refuse):
            with self.assertRaisesRegex(azure_broker.BrokerUnavailableError, "not the service"):
                await self.ask(op="status")
        await asyncio.sleep(0.05)
        self.assertEqual(b"", received[0]._buffer)
        server.close()


class MacSetupTests(unittest.TestCase):
    """The setup's input; its script runs only in the Mac job."""

    def test_the_archive_holds_only_the_service_and_is_repeatable(self) -> None:
        import io
        import plistlib
        import tarfile

        with patch.object(azure_mac, "base_python", return_value=Path("/opt/homebrew/bin/python3")):
            data = azure_mac.payload(ROOT, 501)
            self.assertEqual(data, azure_mac.payload(ROOT, 501))
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            names = archive.getnames()
            definition = plistlib.loads(archive.extractfile("service.plist").read())
            self.assertTrue(all(entry.isreg() and entry.mode == 0o644 for entry in archive))
        self.assertEqual(
            {f"code/src/{name}.py" for name in azure_mac.MODULES}, {n for n in names if n.startswith("code/")}
        )
        self.assertFalse([n for n in names if n.startswith("/") or ".." in n.split("/")])
        for needed in ("run.py", "packages/httpx/__init__.py", "packages/certifi/cacert.pem"):
            self.assertIn(needed, names)
        self.assertEqual(azure_broker.MAC_SERVICE_USER, definition["UserName"])
        listener = definition["Sockets"]["Listener"]
        self.assertEqual((501, 0o600), (listener["SockPathOwner"], listener["SockPathMode"]))

    def test_the_packed_service_starts_by_itself(self) -> None:
        import io
        import tarfile

        with tempfile.TemporaryDirectory() as directory:
            with tarfile.open(fileobj=io.BytesIO(azure_mac.payload(ROOT, 501))) as archive:
                archive.extractall(directory, **({"filter": "data"} if sys.version_info >= (3, 12) else {}))
            command = [str(azure_mac.base_python()), "-I", "-B", f"{directory}/run.py", "--owner", str(os.getuid())]
            result = subprocess.run(command, cwd="/", env={}, capture_output=True, text=True, check=False)
        self.assertIn("must run under an account of its own", result.stderr)

    def test_setup_passes_the_expected_digest_and_no_token(self) -> None:
        import hashlib

        calls: list[list[str]] = []

        def run(command: list[str]) -> int:
            calls.append(command)
            self.assertEqual(command[-1], hashlib.sha256(Path(command[-2]).read_bytes()).hexdigest())
            return 0

        with patch.object(azure_mac, "check_installation") as check, patch.object(azure_mac.os, "getuid", return_value=501):
            azure_mac.setup(ROOT, run=run)
            check.assert_called_once_with(ROOT)
            self.assertEqual(["/usr/bin/sudo", "--", "/bin/sh", "-c"], calls[0][:4])
            with self.assertRaisesRegex(azure_broker.BrokerError, "not changed completely"):
                azure_mac.setup(ROOT, run=lambda _command: 1)
            check.side_effect = azure_broker.BrokerError(-32603, "local changes")
            with self.assertRaises(azure_broker.BrokerError):
                azure_mac.setup(ROOT, run=run)
        self.assertEqual(1, len(calls))
        with patch.object(azure_mac.os, "getuid", return_value=0), self.assertRaises(azure_broker.BrokerError):
            azure_mac.remove(run=run)

    def test_the_scripts_refuse_any_other_folder(self) -> None:
        for script in (azure_mac.SETUP_SCRIPT, azure_mac.REMOVE_SCRIPT):
            for folder in ("", "/", "/Library", "/Library/Application Support/Agentbot/other"):
                command = ["/bin/sh", "-c", script, "test", folder, "label", "name", "x", "y"]
                result = subprocess.run(command, capture_output=True, check=False)
                self.assertEqual(64, result.returncode, folder)

    def test_an_installed_copy_is_compared_with_this_checkout(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as directory, patch.object(azure_mac, "INSTALL_PARENT", Path(directory)):
            self.assertEqual("missing", azure_mac.state(ROOT, 501))
            installed = azure_mac.install_directory(501)
            installed.mkdir()
            (installed / "version").write_text("old\n")
            self.assertEqual("outdated", azure_mac.state(ROOT, 501))
            (installed / "version").write_text(hashlib.sha256(azure_mac.payload(ROOT, 501)).hexdigest() + "\n")
            self.assertEqual("current", azure_mac.state(ROOT, 501))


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
    def setUp(self) -> None:
        # It would change this test process for good; BrokerProcessTests covers it.
        protect = patch.object(azure_broker, "protect_token_reader")
        self.protect = protect.start()
        self.addCleanup(protect.stop)

    def test_a_reader_that_cannot_be_protected_reads_nothing(self) -> None:
        self.protect.side_effect = OSError("no protection")
        with patch.object(azure_broker, "start") as start, patch("src.cli._read_azure_tokens") as read:
            code, _out, err = self.run_cli("azure", "unlock", "--stdin", stdin=make_token())
        self.assertEqual((1, "  no protection\n"), (code, err))
        start.assert_not_called()
        read.assert_not_called()

    def test_the_service_commands_change_nothing_outside_a_mac(self) -> None:
        with patch("src.cli.on_mac", return_value=False), patch.object(azure_mac, "_run") as run:
            for command in ("setup", "remove"):
                code, out, _err = self.run_cli("azure", command)
                self.assertEqual(1, code)
                self.assertIn("only for a Mac", out)
        run.assert_not_called()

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
                code, out, err = self.run_cli("azure", "unlock", "--stdin", stdin=bad + "\n")
            self.assertEqual(1, code)
            self.assertIn("not for Azure Resource Manager, AKS or Azure DevOps", err)
            self.assertNotIn(bad, out + err)
            start.assert_not_called()

    def test_unlock_with_three_tokens_reports_each_service(self) -> None:
        tokens = [make_token(), make_token(aud=AKS), make_token(aud=DEVOPS)]
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            with patch.object(azure_broker, "check_installation"), patch.object(azure_broker, "start") as start:
                code, out, err = self.run_cli(
                    "azure", "unlock", "--stdin", "--devops-org", "contoso", stdin="\n".join(tokens) + "\n"
                )
        self.assertEqual((0, ""), (code, err))
        self.assertIn("Azure Resource Manager, AKS, Azure DevOps (organization contoso)", out)
        self.assertEqual(("contoso",), start.call_args.args[0].devops_organizations)
        self.assertEqual({"arm", "aks", "devops"}, set(start.call_args.args[0].tokens))
        for token in tokens:
            self.assertNotIn(token, out)


    def test_unlock_reports_the_organizations_the_broker_found(self) -> None:
        tokens = [make_token(), make_token(aud=DEVOPS)]
        found = {**azure_broker.prepare(tokens).summary(), "devops_organizations": ["contoso", "fabrikam"]}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            with (
                patch.object(azure_broker, "check_installation"),
                patch.object(azure_broker, "start") as start,
                patch.object(azure_broker, "status", return_value=found),
            ):
                code, out, err = self.run_cli("azure", "unlock", "--stdin", stdin="\n".join(tokens) + "\n")
        self.assertEqual((0, ""), (code, err))
        self.assertEqual((), start.call_args.args[0].devops_organizations)
        self.assertIn("Azure DevOps (organizations contoso, fabrikam)", out)


@unittest.skipUnless(Path("/proc/self/status").exists(), "needs Linux /proc")
class BrokerProcessTests(unittest.TestCase):
    def test_unlock_is_protected_before_it_reads_a_token(self) -> None:
        reader = subprocess.Popen(
            [sys.executable, "-B", "-m", "src.cli", "azure", "unlock", "--stdin"],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 20
            while os.stat(f"/proc/{reader.pid}/environ").st_uid != 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(0, os.stat(f"/proc/{reader.pid}/environ").st_uid)
            self.assertIsNone(reader.poll(), "it must still be waiting for the token")
            limits = Path(f"/proc/{reader.pid}/limits").read_text()
            self.assertRegex(limits, r"Max core file size +0 +0 ")
        finally:
            reader.kill()
            reader.communicate()

    def test_started_broker_is_non_dumpable_and_stops_on_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            environ = dict(os.environ, XDG_RUNTIME_DIR=directory)
            token = make_token()
            azure_broker.start(azure_broker.prepare([token]), root=ROOT, environ=environ)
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
