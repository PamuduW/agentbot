"""The fixed Azure Resource Manager reads the Azure broker may send.

Everything that decides what reaches Azure lives here: token checks, the
operation list, argument validation and request construction. The broker and
the MCP server both use it, so the boundary has one definition.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

ARM_ORIGIN = "https://management.azure.com"
ARM_AUDIENCES = frozenset(
    {
        "https://management.azure.com",
        "https://management.azure.com/",
        "https://management.core.windows.net",
        "https://management.core.windows.net/",
    }
)
# The audience (aud claim) of each token the broker accepts, by service.
SERVICE_AUDIENCES = {
    "arm": ARM_AUDIENCES,
    "aks": frozenset({"6dae42f8-4368-4678-94ff-3960e28e3630"}),
    "devops": frozenset({"499b84ac-1321-427f-aa17-267ca6975798"}),
}
SERVICE_LABELS = {"arm": "Azure Resource Manager", "aks": "AKS", "devops": "Azure DevOps"}
TOKEN_RESOURCES = {
    "arm": "https://management.azure.com/",
    "aks": "6dae42f8-4368-4678-94ff-3960e28e3630",
    "devops": "499b84ac-1321-427f-aa17-267ca6975798",
}
MAX_TOKEN_CHARS = 16_384
MAX_RESPONSE_BYTES = 4_194_304
API_VERSIONS = {
    "subscriptions": "2022-12-01",
    "resources": "2021-04-01",
    "providers": "2021-04-01",
    "resource_graph": "2021-03-01",
    "activity_log": "2015-04-01",
    "role_assignments": "2022-04-01",
    "advisor": "2023-01-01",
    "resource_health": "2022-10-01",
    "metrics": "2018-01-01",
}

_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_GUID_PATTERN = re.compile(_GUID)
_SEGMENT = re.compile(r"[^\s/?#%\\'\"<>]{1,260}")
_RESOURCE_TYPE = re.compile(r"[A-Za-z0-9.]{2,80}(/[A-Za-z0-9]{1,80}){1,4}")
_NAME_FILTER = re.compile(r"[A-Za-z0-9._()-]{1,90}")
_TAG_TEXT = re.compile(r"[^'\"\\\x00-\x1f]{1,256}")
_API_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}(-preview)?")
_METRIC_NAMES = re.compile(r"[A-Za-z0-9 _./-]{1,128}(,[A-Za-z0-9 _./-]{1,128}){0,19}")
_AGGREGATIONS = ("Average", "Count", "Maximum", "Minimum", "Total")
_INTERVALS = ("PT1M", "PT5M", "PT15M", "PT30M", "PT1H", "PT6H", "PT12H", "P1D")
_ADVISOR_CATEGORIES = ("Cost", "HighAvailability", "OperationalExcellence", "Performance", "Security")
# Type positions that would name an action rather than a resource. Only GET is
# ever sent, and Azure actions are POST, so this is a second layer.
_ACTION_TYPES = ("list", "regenerate")


class AzureReadError(ValueError):
    """A refused token, argument or response. Messages never contain a token."""


@dataclass(frozen=True)
class TokenInfo:
    expires_at: int
    tenant_id: str
    account: str
    service: str = "arm"


@dataclass(frozen=True)
class ArmRequest:
    method: str
    path: str
    query: tuple[tuple[str, str], ...]
    body: dict[str, Any] | None = None
    # Set when the api-version must come from the provider's own metadata.
    resolve_api_version_for: str | None = None
    # Which token and host the request is for: arm, aks or devops.
    service: str = "arm"
    # For aks: the managed cluster's resource ID.
    cluster: str | None = None
    # For devops: the organization named in the call; None means the only one.
    organization: str | None = None
    # Answered by the broker from what it already holds, without a request.
    local: bool = False


@dataclass(frozen=True)
class AzureOperation:
    name: str
    description: str
    input_schema: dict[str, Any]
    build: Callable[[Mapping[str, Any], datetime], ArmRequest]


def _mask(account: str) -> str:
    local, at, domain = account.partition("@")
    if not at:
        return account[:1] + "***" if account else "unknown"
    return f"{local[:1]}***@{domain}"


def token_info(token: str, *, now: datetime | None = None) -> TokenInfo:
    """Check an access token's shape and claims without verifying its signature.

    Azure verifies the signature on every request; this only refuses a token
    that is the wrong kind, malformed or already expired.
    """
    if len(token) > MAX_TOKEN_CHARS or not _TOKEN_SHAPE.fullmatch(token):
        raise AzureReadError("That is not an Azure access token")
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise AzureReadError("That is not an Azure access token") from None
    if not isinstance(claims, dict):
        raise AzureReadError("That is not an Azure access token")
    audience = claims.get("aud")
    service = next(
        (name for name, audiences in SERVICE_AUDIENCES.items() if audience in audiences), None
    )
    if service is None:
        raise AzureReadError(
            "The token is not for Azure Resource Manager, AKS or Azure DevOps; request it with "
            "--resource " + " or ".join(TOKEN_RESOURCES.values())
        )
    expires_at = claims.get("exp")
    if isinstance(expires_at, bool) or not isinstance(expires_at, int):
        raise AzureReadError("The token has no expiry time")
    current = now or datetime.now(timezone.utc)
    if expires_at <= int(current.timestamp()) + 60:
        raise AzureReadError("The token has expired or expires within a minute")
    tenant = claims.get("tid")
    if not isinstance(tenant, str) or not _GUID_PATTERN.fullmatch(tenant):
        raise AzureReadError("The token has no tenant")
    account = next(
        (claims[key] for key in ("upn", "unique_name", "preferred_username", "appid")
         if isinstance(claims.get(key), str) and claims[key]),
        "",
    )
    return TokenInfo(expires_at=expires_at, tenant_id=tenant, account=_mask(account), service=service)


def _schema(properties: dict[str, dict[str, Any]], *required: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_SUBSCRIPTION = {"type": "string", "description": "Subscription ID (a GUID)"}
_RESOURCE_ID = {
    "type": "string",
    "description": "Full resource ID, starting /subscriptions/<id>/",
}
_HOURS = {"type": "integer", "minimum": 1, "maximum": 168, "default": 24}


def _subscription(value: object) -> str:
    if not isinstance(value, str) or not _GUID_PATTERN.fullmatch(value):
        raise AzureReadError("subscription_id must be a subscription GUID")
    return value.lower()


def _segments(path: str) -> list[str]:
    if not isinstance(path, str) or not path.startswith("/") or path.endswith("/"):
        raise AzureReadError("The resource ID must start with / and not end with /")
    parts = path[1:].split("/")
    if any(part in ("", ".", "..") or not _SEGMENT.fullmatch(part) for part in parts):
        raise AzureReadError("The resource ID contains a character or segment that is not allowed")
    return parts


def _resource_path(resource_id: object) -> list[str]:
    parts = _segments(resource_id)  # type: ignore[arg-type]
    if len(parts) < 2 or parts[0].lower() != "subscriptions":
        raise AzureReadError("The resource ID must start /subscriptions/<id>/")
    _subscription(parts[1])
    lowered = [part.lower() for part in parts]
    if "providers" in lowered:
        index = lowered.index("providers")
        # After providers/<namespace>, types and names alternate.
        for position in range(index + 2, len(parts), 2):
            if lowered[position].startswith(_ACTION_TYPES):
                raise AzureReadError("The resource ID names an action, which is not a read")
    return parts


def _encode(parts: list[str]) -> str:
    return "/" + "/".join(quote(part, safe="()-._~") for part in parts)


def resource_type_of(parts: list[str]) -> tuple[str, str] | None:
    """Return (namespace, type path) for a provider resource ID, else None."""
    lowered = [part.lower() for part in parts]
    if "providers" not in lowered:
        return None
    index = len(lowered) - 1 - lowered[::-1].index("providers")
    if index + 2 >= len(parts):
        return None
    namespace = parts[index + 1]
    types = parts[index + 2 :: 2]
    return namespace, "/".join(types)


def _api_version(value: object) -> str:
    if not isinstance(value, str) or not _API_VERSION.fullmatch(value):
        raise AzureReadError("api_version must look like 2024-01-01 or 2024-01-01-preview")
    return value


def _hours(arguments: Mapping[str, Any], default: int) -> int:
    hours = arguments.get("hours", default)
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 168:
        raise AzureReadError("hours must be a whole number from 1 to 168")
    return hours


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_subscriptions(_arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return ArmRequest("GET", "/subscriptions", (("api-version", API_VERSIONS["subscriptions"]),))


def _build_resource_groups(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    subscription = _subscription(arguments["subscription_id"])
    return ArmRequest(
        "GET",
        f"/subscriptions/{subscription}/resourcegroups",
        (("api-version", API_VERSIONS["resources"]),),
    )


def _build_resources(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    subscription = _subscription(arguments["subscription_id"])
    path = f"/subscriptions/{subscription}"
    group = arguments.get("resource_group")
    if group is not None:
        if not isinstance(group, str) or not _SEGMENT.fullmatch(group):
            raise AzureReadError("resource_group is not a valid resource group name")
        path += "/resourceGroups/" + quote(group, safe="()-._~")
    filters: list[str] = []
    resource_type = arguments.get("resource_type")
    if resource_type is not None:
        if not isinstance(resource_type, str) or not _RESOURCE_TYPE.fullmatch(resource_type):
            raise AzureReadError("resource_type must look like Microsoft.Compute/virtualMachines")
        filters.append(f"resourceType eq '{resource_type}'")
    name = arguments.get("name_contains")
    if name is not None:
        if not isinstance(name, str) or not _NAME_FILTER.fullmatch(name):
            raise AzureReadError("name_contains may use letters, digits and . _ ( ) - only")
        filters.append(f"substringof('{name}', name)")
    tag_name, tag_value = arguments.get("tag_name"), arguments.get("tag_value")
    if tag_value is not None and tag_name is None:
        raise AzureReadError("tag_value needs tag_name")
    if tag_name is not None:
        if filters:
            raise AzureReadError("Azure cannot combine a tag filter with other filters")
        for value in (tag_name, tag_value):
            if value is not None and (not isinstance(value, str) or not _TAG_TEXT.fullmatch(value)):
                raise AzureReadError("Tag names and values may not contain quotes or control characters")
        filters.append(f"tagName eq '{tag_name}'")
        if tag_value is not None:
            filters.append(f"tagValue eq '{tag_value}'")
    query = [("api-version", API_VERSIONS["resources"])]
    if filters:
        query.append(("$filter", " and ".join(filters)))
    return ArmRequest("GET", path + "/resources", tuple(query))


def _build_resource_get(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    parts = _resource_path(arguments["resource_id"])
    child = arguments.get("child_path")
    if child is not None:
        if not isinstance(child, str) or child.startswith("/"):
            raise AzureReadError("child_path is relative, such as instanceView")
        parts = _resource_path(_encode_raw(parts) + "/" + child)
    explicit = arguments.get("api_version")
    if explicit is not None:
        return ArmRequest("GET", _encode(parts), (("api-version", _api_version(explicit)),))
    kind = resource_type_of(parts)
    if kind is None:
        # A subscription or resource group itself.
        return ArmRequest("GET", _encode(parts), (("api-version", API_VERSIONS["resources"]),))
    return ArmRequest("GET", _encode(parts), (), resolve_api_version_for="/".join(kind))


def _encode_raw(parts: list[str]) -> str:
    return "/" + "/".join(parts)


def _build_resource_graph(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    query = arguments["query"]
    if not isinstance(query, str) or not query.strip() or len(query) > 10_000:
        raise AzureReadError("query must be a KQL query of at most 10,000 characters")
    options: dict[str, Any] = {"resultFormat": "objectArray"}
    top = arguments.get("top", 100)
    if isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= 1000:
        raise AzureReadError("top must be from 1 to 1000")
    options["$top"] = top
    skip_token = arguments.get("skip_token")
    if skip_token is not None:
        if not isinstance(skip_token, str) or not skip_token or len(skip_token) > 4096:
            raise AzureReadError("skip_token must be the value a previous query returned")
        options["$skipToken"] = skip_token
    body: dict[str, Any] = {"query": query, "options": options}
    subscriptions = arguments.get("subscription_ids")
    if subscriptions is not None:
        if not isinstance(subscriptions, list) or not 1 <= len(subscriptions) <= 100:
            raise AzureReadError("subscription_ids must list 1 to 100 subscription GUIDs")
        body["subscriptions"] = [_subscription(value) for value in subscriptions]
    return ArmRequest(
        "POST",
        "/providers/Microsoft.ResourceGraph/resources",
        (("api-version", API_VERSIONS["resource_graph"]),),
        body,
    )


def _build_activity_log(arguments: Mapping[str, Any], now: datetime) -> ArmRequest:
    subscription = _subscription(arguments["subscription_id"])
    start = now - timedelta(hours=_hours(arguments, 24))
    filters = [f"eventTimestamp ge '{_timestamp(start)}'", f"eventTimestamp le '{_timestamp(now)}'"]
    group = arguments.get("resource_group")
    resource_id = arguments.get("resource_id")
    if group is not None and resource_id is not None:
        raise AzureReadError("Give resource_group or resource_id, not both")
    if group is not None:
        if not isinstance(group, str) or not _SEGMENT.fullmatch(group):
            raise AzureReadError("resource_group is not a valid resource group name")
        filters.append(f"resourceGroupName eq '{group}'")
    if resource_id is not None:
        filters.append(f"resourceUri eq '{_encode_raw(_resource_path(resource_id))}'")
    return ArmRequest(
        "GET",
        f"/subscriptions/{subscription}/providers/Microsoft.Insights/eventtypes/management/values",
        (("api-version", API_VERSIONS["activity_log"]), ("$filter", " and ".join(filters))),
    )


def _build_role_assignments(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    parts = _resource_path(arguments["scope"])
    return ArmRequest(
        "GET",
        _encode([*parts, "providers", "Microsoft.Authorization", "roleAssignments"]),
        (("api-version", API_VERSIONS["role_assignments"]), ("$filter", "atScope()")),
    )


def _build_advisor(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    subscription = _subscription(arguments["subscription_id"])
    query = [("api-version", API_VERSIONS["advisor"])]
    category = arguments.get("category")
    if category is not None:
        if category not in _ADVISOR_CATEGORIES:
            raise AzureReadError("category must be one of " + ", ".join(_ADVISOR_CATEGORIES))
        query.append(("$filter", f"Category eq '{category}'"))
    return ArmRequest(
        "GET",
        f"/subscriptions/{subscription}/providers/Microsoft.Advisor/recommendations",
        tuple(query),
    )


def _build_resource_health(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    resource_id, subscription = arguments.get("resource_id"), arguments.get("subscription_id")
    if (resource_id is None) == (subscription is None):
        raise AzureReadError("Give resource_id or subscription_id")
    version = (("api-version", API_VERSIONS["resource_health"]),)
    if resource_id is not None:
        parts = _resource_path(resource_id)
        return ArmRequest(
            "GET",
            _encode([*parts, "providers", "Microsoft.ResourceHealth", "availabilityStatuses", "current"]),
            version,
        )
    return ArmRequest(
        "GET",
        f"/subscriptions/{_subscription(subscription)}/providers/Microsoft.ResourceHealth/availabilityStatuses",
        version,
    )


def _build_metrics(arguments: Mapping[str, Any], now: datetime) -> ArmRequest:
    parts = _resource_path(arguments["resource_id"])
    if resource_type_of(parts) is None:
        raise AzureReadError("Metrics need a resource ID, not a subscription or group")
    version = ("api-version", API_VERSIONS["metrics"])
    names = arguments.get("metric_names")
    if names is None:
        return ArmRequest(
            "GET", _encode([*parts, "providers", "Microsoft.Insights", "metricDefinitions"]), (version,)
        )
    if not isinstance(names, str) or not _METRIC_NAMES.fullmatch(names):
        raise AzureReadError("metric_names is a comma-separated list of metric names")
    start = now - timedelta(hours=_hours(arguments, 1))
    interval = arguments.get("interval", "PT5M")
    aggregation = arguments.get("aggregation", "Average")
    if interval not in _INTERVALS:
        raise AzureReadError("interval must be one of " + ", ".join(_INTERVALS))
    if aggregation not in _AGGREGATIONS:
        raise AzureReadError("aggregation must be one of " + ", ".join(_AGGREGATIONS))
    return ArmRequest(
        "GET",
        _encode([*parts, "providers", "Microsoft.Insights", "metrics"]),
        (
            version,
            ("metricnames", names),
            ("timespan", f"{_timestamp(start)}/{_timestamp(now)}"),
            ("interval", interval),
            ("aggregation", aggregation),
        ),
    )


OPERATIONS: tuple[AzureOperation, ...] = (
    AzureOperation(
        "azure_subscriptions",
        "List the Azure subscriptions the unlocked account can read.",
        _schema({}),
        _build_subscriptions,
    ),
    AzureOperation(
        "azure_resource_groups",
        "List the resource groups in one subscription.",
        _schema({"subscription_id": _SUBSCRIPTION}, "subscription_id"),
        _build_resource_groups,
    ),
    AzureOperation(
        "azure_resources",
        "List resources in a subscription or resource group, optionally filtered by "
        "type (such as Microsoft.ContainerService/managedClusters), name or one tag.",
        _schema(
            {
                "subscription_id": _SUBSCRIPTION,
                "resource_group": {"type": "string"},
                "resource_type": {"type": "string"},
                "name_contains": {"type": "string"},
                "tag_name": {"type": "string"},
                "tag_value": {"type": "string"},
            },
            "subscription_id",
        ),
        _build_resources,
    ),
    AzureOperation(
        "azure_resource_get",
        "Read one resource by ID, or one read-only child of it. Examples: a storage "
        "account (properties.networkAcls is its firewall), child_path "
        "blobServices/default/containers (its containers), an ACR (sku is its tier), "
        "an AKS cluster (powerState, agentPoolProfiles[].vnetSubnetID, networkProfile), "
        "or a VM with child_path instanceView (running or stopped).",
        _schema(
            {
                "resource_id": _RESOURCE_ID,
                "child_path": {"type": "string", "description": "Relative child path"},
                "api_version": {"type": "string", "description": "Optional override"},
            },
            "resource_id",
        ),
        _build_resource_get,
    ),
    AzureOperation(
        "azure_resource_graph_query",
        "Run a read-only Azure Resource Graph KQL query across subscriptions, such as "
        "every stopped VM or every AKS cluster with its power state.",
        _schema(
            {
                "query": {"type": "string"},
                "subscription_ids": {"type": "array", "items": {"type": "string"}},
                "top": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
                "skip_token": {"type": "string"},
            },
            "query",
        ),
        _build_resource_graph,
    ),
    AzureOperation(
        "azure_activity_log",
        "Read management events (who changed what) for a subscription, resource group "
        "or resource over the last 1 to 168 hours.",
        _schema(
            {
                "subscription_id": _SUBSCRIPTION,
                "hours": _HOURS,
                "resource_group": {"type": "string"},
                "resource_id": _RESOURCE_ID,
            },
            "subscription_id",
        ),
        _build_activity_log,
    ),
    AzureOperation(
        "azure_role_assignments",
        "List role assignments at a subscription, resource group or resource scope.",
        _schema({"scope": _RESOURCE_ID}, "scope"),
        _build_role_assignments,
    ),
    AzureOperation(
        "azure_advisor_recommendations",
        "List Azure Advisor recommendations for a subscription, optionally one category.",
        _schema(
            {"subscription_id": _SUBSCRIPTION, "category": {"type": "string", "enum": list(_ADVISOR_CATEGORIES)}},
            "subscription_id",
        ),
        _build_advisor,
    ),
    AzureOperation(
        "azure_resource_health",
        "Read the current availability status of one resource, or every resource in a subscription.",
        _schema({"resource_id": _RESOURCE_ID, "subscription_id": _SUBSCRIPTION}),
        _build_resource_health,
    ),
    AzureOperation(
        "azure_metrics",
        "List a resource's metric definitions, or read named metrics over the last 1 to "
        "168 hours.",
        _schema(
            {
                "resource_id": _RESOURCE_ID,
                "metric_names": {"type": "string", "description": "Comma-separated names"},
                "hours": {"type": "integer", "minimum": 1, "maximum": 168, "default": 1},
                "interval": {"type": "string", "enum": list(_INTERVALS), "default": "PT5M"},
                "aggregation": {"type": "string", "enum": list(_AGGREGATIONS), "default": "Average"},
            },
            "resource_id",
        ),
        _build_metrics,
    ),
)
OPERATIONS_BY_NAME = {operation.name: operation for operation in OPERATIONS}


_POST_PATHS = {
    "arm": re.compile(r"/providers/Microsoft\.ResourceGraph/resources"),
}


def build_request(
    name: str,
    arguments: object,
    *,
    now: datetime | None = None,
    operations: Mapping[str, AzureOperation] | None = None,
) -> ArmRequest:
    """Validate one call and build its request, or raise AzureReadError."""
    operation = (OPERATIONS_BY_NAME if operations is None else operations).get(name)
    if operation is None:
        raise AzureReadError("Unknown Azure read operation")
    if not isinstance(arguments, dict):
        raise AzureReadError("Arguments must be an object")
    schema = operation.input_schema
    unknown = set(arguments) - set(schema["properties"])
    missing = set(schema["required"]) - set(arguments)
    if unknown or missing:
        raise AzureReadError(f"Invalid arguments for {name}")
    request = operation.build(arguments, now or datetime.now(timezone.utc))
    post_path = _POST_PATHS.get(request.service)
    if request.method == "POST" and (post_path is None or not post_path.fullmatch(request.path)):
        raise AzureReadError("Only the Resource Graph query may use POST")
    if request.method not in ("GET", "POST"):
        raise AzureReadError("Only reads are allowed")
    return request


def latest_stable_api_version(provider: object, type_path: str) -> str | None:
    """Pick the newest non-preview api-version for a type from provider metadata."""
    if not isinstance(provider, dict):
        return None
    wanted = type_path.lower()
    for resource_type in provider.get("resourceTypes", ()):
        if not isinstance(resource_type, dict):
            continue
        if str(resource_type.get("resourceType", "")).lower() != wanted:
            continue
        versions = [
            version for version in resource_type.get("apiVersions", ())
            if isinstance(version, str) and _API_VERSION.fullmatch(version)
        ]
        stable = [version for version in versions if not version.endswith("-preview")]
        chosen = sorted(stable or versions)
        return chosen[-1] if chosen else None
    return None


# "Read-only" limits changes, not disclosure: a credential the account may read
# should still not land in a transcript. Only non-empty strings are replaced,
# so flags and settings named after keys (such as allowSharedKeyAccess) stay.
_SECRET_NAME_PARTS = (
    "password",
    "secret",
    "connectionstring",
    "accesskey",
    "primarykey",
    "secondarykey",
    "sastoken",
    "accesstoken",
    "refreshtoken",
    "privatekey",
    "sharedkey",
    "instrumentationkey",
)
REDACTED = "[redacted by agentbot: credential field]"


def redact_secrets(payload: object) -> object:
    if isinstance(payload, dict):
        redacted: dict[str, object] = {}
        for key, value in payload.items():
            lowered = key.lower().replace("_", "") if isinstance(key, str) else ""
            if any(part in lowered for part in _SECRET_NAME_PARTS) and isinstance(value, str) and value:
                redacted[key] = REDACTED
            else:
                redacted[key] = redact_secrets(value)
        return redacted
    if isinstance(payload, list):
        return [redact_secrets(item) for item in payload]
    return payload
