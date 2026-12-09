"""Every read the Azure broker serves, grouped by the MCP server that exposes it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .azure_aks_ops import AKS_OPERATIONS, redact_kubernetes, summarize_pods
from .azure_devops_ops import DEVOPS_OPERATIONS
from .azure_read_ops import OPERATIONS as ARM_OPERATIONS
from .azure_read_ops import AzureOperation

GROUPS: dict[str, tuple[AzureOperation, ...]] = {
    "azure_read": ARM_OPERATIONS,
    # Off by default: an opt-in catalog entry, and it needs an AKS token too.
    "azure_aks_read": AKS_OPERATIONS,
    "azure_devops_read": DEVOPS_OPERATIONS,
}
ALL: dict[str, AzureOperation] = {
    operation.name: operation for operations in GROUPS.values() for operation in operations
}


def shape(name: str, arguments: Mapping[str, Any], result: object) -> object:
    """Trim a result before it leaves the broker (after secret redaction)."""
    if not name.startswith("aks_"):
        return result
    shaped = redact_kubernetes(result)
    if name == "aks_pods" and arguments.get("summary", True):
        return summarize_pods(shaped)
    return shaped


