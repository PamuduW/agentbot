"""Compare managed registrations with advisory profiles. No access checks or writes."""

from __future__ import annotations

import re
from collections import defaultdict

from .mcp_models import McpStatusReport

PROFILES = ("personal", "work", "cloud-lab")
CLIENTS = ("claude", "codex", "cursor", "antigravity")
_DOCS = {"context7", "aws_knowledge", "microsoft_learn", "terraform_registry"}
_WORK = {"atlassian_read", "gitlab_read", "azure_devops_read", "azure_read"}
_STATES = {"excluded": "Excluded across updates", "not-selected": "Absent without exclusion"}
_REVIEW = "Review for exclusion"


def _recommendation(service: str, profile: str) -> str:
    if service in _DOCS:
        return "Check workplace approval" if profile == "work" else "Public queries only"
    if service in _WORK and profile == "work":
        return "Check workplace approval"
    if service == "github" and profile == "personal":
        return "Verify personal scope"
    if service in _WORK or service in {"github", "azure_aks_read"}:
        return _REVIEW
    return "Unclassified"


def compare(report: McpStatusReport, profile: str, client: str | None = None) -> str:
    if report.live or report.catalog_version != 1 or profile not in PROFILES:
        raise ValueError("Unsupported MCP inventory or profile")
    clients: dict[str, dict[str, str]] = defaultdict(dict)
    for item in report.items:
        name, service = item.client, item.catalog_id
        if (
            name not in CLIENTS
            or not re.fullmatch(r"[a-z][a-z0-9_]*", service)
            or service in clients[name]
            or item.severity == "error"
            or item.status not in ("configured", *_STATES)
        ):
            raise ValueError("Inconsistent MCP inventory")
        clients[name][service] = _STATES.get(item.status) or _recommendation(service, profile)
    if not clients or (client is not None and client not in clients):
        raise ValueError("Missing MCP inventory")

    groups: dict[tuple[tuple[str, str], ...], list[str]] = defaultdict(list)
    for name, services in sorted(clients.items()):
        if client is None or name == client:
            groups[tuple(sorted(services.items()))].append(name)
    lines = [
        f"  {profile} | Managed registrations only. Access and approval unchecked. No changes."
    ]
    for entries, names in groups.items():
        lines.append("  " + ", ".join(names))
        categories: dict[str, list[str]] = defaultdict(list)
        for service, label in entries:
            categories[label].append(service)
        for label, ids in categories.items():
            lines.append(f"    {label}: {', '.join(ids)}")
        if client and _REVIEW in categories:
            selection = " ".join(categories[_REVIEW])
            lines.append(
                f"    Preview only: agentbot mcp plan --off --select {selection} --targets {client}"
            )
    return "\n".join(lines)
