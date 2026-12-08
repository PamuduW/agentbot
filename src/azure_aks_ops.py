"""The fixed AKS Kubernetes API reads the Azure broker may send.

Each request names a managed cluster by its Azure resource ID; the broker
finds the cluster's API server and CA certificate itself and sends the request
there with the AKS-audience token. Only namespaces, nodes, pods, deployments
and events are read: never Secrets or ConfigMaps, and no exec, logs,
port-forward or proxy.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .azure_read_ops import (
    REDACTED,
    ArmRequest,
    AzureOperation,
    AzureReadError,
    _resource_path,
    _schema,
    resource_type_of,
)

AKS_AUDIENCE = "6dae42f8-4368-4678-94ff-3960e28e3630"
AKS_HOST_SUFFIX = ".azmk8s.io"
CREDENTIAL_API_VERSION = "2024-05-01"
ALLOWED_PATH = re.compile(
    r"/api/v1/(namespaces|nodes|pods|events|namespaces/[a-z0-9-]{1,63}/(pods|events))"
    r"|/apis/apps/v1/(deployments|namespaces/[a-z0-9-]{1,63}/deployments)"
)

_NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_SELECTOR = re.compile(r"[A-Za-z0-9._/=!,() -]{1,256}")
_OBJECT_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def cluster_id(value: object) -> str:
    parts = _resource_path(value)
    kind = resource_type_of(parts)
    if (
        kind is None
        or kind[0].lower() != "microsoft.containerservice"
        or kind[1].lower() != "managedclusters"
        or len(parts) != 8
    ):
        raise AzureReadError("cluster_id must be the resource ID of an AKS managed cluster")
    return "/" + "/".join(parts)


def _namespace(arguments: Mapping[str, Any], *, required: bool) -> str | None:
    value = arguments.get("namespace")
    if value is None and not required:
        return None
    if not isinstance(value, str) or not _NAMESPACE.fullmatch(value):
        raise AzureReadError("namespace must be a Kubernetes namespace name")
    return value


def _limit(arguments: Mapping[str, Any]) -> str:
    value = arguments.get("limit", 200)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 500:
        raise AzureReadError("limit must be a whole number from 1 to 500")
    return str(value)


def _request(arguments: Mapping[str, Any], path: str, *query: tuple[str, str]) -> ArmRequest:
    return ArmRequest(
        "GET", path, (("limit", _limit(arguments)), *query),
        service="aks", cluster=cluster_id(arguments.get("cluster_id")),
    )


def _scoped(arguments: Mapping[str, Any], group: str, kind: str) -> str:
    namespace = _namespace(arguments, required=False)
    if namespace is None:
        return f"{group}/{kind}"
    return f"{group}/namespaces/{namespace}/{kind}"


def _selector(arguments: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    value = arguments.get("label_selector")
    if value is None:
        return ()
    if not isinstance(value, str) or not _SELECTOR.fullmatch(value):
        raise AzureReadError("label_selector may use letters, digits, spaces and . _ / = ! , ( ) - only")
    return (("labelSelector", value),)


def _namespaces(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return _request(arguments, "/api/v1/namespaces")


def _nodes(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return _request(arguments, "/api/v1/nodes", *_selector(arguments))


def _pods(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    summary = arguments.get("summary", True)
    if not isinstance(summary, bool):
        raise AzureReadError("summary must be true or false")
    return _request(arguments, _scoped(arguments, "/api/v1", "pods"), *_selector(arguments))


def _deployments(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return _request(arguments, _scoped(arguments, "/apis/apps/v1", "deployments"), *_selector(arguments))


def _events(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    query: list[tuple[str, str]] = []
    name = arguments.get("object_name")
    if name is not None:
        if not isinstance(name, str) or not _OBJECT_NAME.fullmatch(name):
            raise AzureReadError("object_name must be a Kubernetes object name")
        query.append(("fieldSelector", f"involvedObject.name={name}"))
    return _request(arguments, _scoped(arguments, "/api/v1", "events"), *query)


def redact_kubernetes(payload: object) -> object:
    """Drop what a Kubernetes read can leak: env values and copied manifests."""
    if isinstance(payload, list):
        return [redact_kubernetes(item) for item in payload]
    if not isinstance(payload, dict):
        return payload
    shaped: dict[str, object] = {}
    for key, value in payload.items():
        if key == "managedFields":
            continue
        if key == "annotations" and isinstance(value, dict):
            shaped[key] = {k: (REDACTED if k == _LAST_APPLIED else v) for k, v in value.items()}
        elif key == "env" and isinstance(value, list):
            shaped[key] = [
                {**item, "value": REDACTED} if isinstance(item, dict) and "value" in item else item
                for item in value
            ]
        else:
            shaped[key] = redact_kubernetes(value)
    return shaped


def summarize_pods(payload: object) -> object:
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return payload
    pods = []
    for item in payload["items"]:
        metadata, spec, status = (item.get(key) or {} for key in ("metadata", "spec", "status"))
        containers = status.get("containerStatuses") or []
        waiting = [
            c["state"]["waiting"].get("reason")
            for c in containers
            if isinstance(c.get("state"), dict) and isinstance(c["state"].get("waiting"), dict)
        ]
        pods.append({
            "namespace": metadata.get("namespace"),
            "name": metadata.get("name"),
            "phase": status.get("phase"),
            "ready": f"{sum(bool(c.get('ready')) for c in containers)}/{len(containers)}",
            "restarts": sum(int(c.get("restartCount") or 0) for c in containers),
            "waiting": [reason for reason in waiting if reason],
            "node": spec.get("nodeName"),
            "started": status.get("startTime"),
        })
    return {"pods": pods, "continue": (payload.get("metadata") or {}).get("continue")}


_CLUSTER = {"type": "string", "description": "AKS managed cluster resource ID"}
_NAMESPACE_FIELD = {"type": "string", "description": "Namespace; all namespaces when omitted"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 500, "default": 200}
_SELECTOR_FIELD = {"type": "string", "description": "Label selector, such as app=web"}

AKS_OPERATIONS: tuple[AzureOperation, ...] = (
    AzureOperation(
        "aks_namespaces",
        "List namespaces in an AKS cluster.",
        _schema({"cluster_id": _CLUSTER, "limit": _LIMIT}, "cluster_id"),
        _namespaces,
    ),
    AzureOperation(
        "aks_nodes",
        "List an AKS cluster's nodes with their conditions and capacity.",
        _schema({"cluster_id": _CLUSTER, "label_selector": _SELECTOR_FIELD, "limit": _LIMIT}, "cluster_id"),
        _nodes,
    ),
    AzureOperation(
        "aks_pods",
        "List pods: a summary (phase, ready, restarts, waiting reason, node) by default.",
        _schema(
            {"cluster_id": _CLUSTER, "namespace": _NAMESPACE_FIELD, "label_selector": _SELECTOR_FIELD,
             "summary": {"type": "boolean", "default": True}, "limit": _LIMIT},
            "cluster_id",
        ),
        _pods,
    ),
    AzureOperation(
        "aks_deployments",
        "List deployments with their replica status.",
        _schema(
            {"cluster_id": _CLUSTER, "namespace": _NAMESPACE_FIELD, "label_selector": _SELECTOR_FIELD,
             "limit": _LIMIT},
            "cluster_id",
        ),
        _deployments,
    ),
    AzureOperation(
        "aks_events",
        "List recent events, optionally for one object.",
        _schema(
            {"cluster_id": _CLUSTER, "namespace": _NAMESPACE_FIELD,
             "object_name": {"type": "string", "description": "Name of the pod, node or other object"},
             "limit": _LIMIT},
            "cluster_id",
        ),
        _events,
    ),
)
