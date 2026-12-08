"""The fixed Azure DevOps reads the Azure broker may send.

Paths here are relative to the organization the user named at unlock; the
broker prefixes it. Every request is a GET, except the WIQL query, a POST that
only reads.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

from .azure_read_ops import ArmRequest, AzureOperation, AzureReadError, _schema

DEVOPS_ORIGIN = "https://dev.azure.com"
DEVOPS_API_VERSION = "7.1"
WIQL_PATH = re.compile(r"/[^/]+/_apis/wit/wiql")

_ORGANIZATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,49}")
_NAME = re.compile(r"[^/\\?#%\x00-\x1f\"<>|:*]{1,128}")
_BRANCH = re.compile(r"[^\s\\?#%\x00-\x1f~^:*\[]{1,250}")
_STATUSES = ("active", "completed", "abandoned", "all")
_BUILD_STATUSES = ("all", "inProgress", "completed", "notStarted", "cancelling", "postponed")


def organization(value: object) -> str:
    if not isinstance(value, str) or not _ORGANIZATION.fullmatch(value):
        raise AzureReadError("The Azure DevOps organization must be its short name, such as contoso")
    return value


def _name(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not _NAME.fullmatch(value) or value.strip(". ") == "":
        raise AzureReadError(f"{key} is not a valid Azure DevOps name")
    return quote(value, safe="")


def _number(arguments: Mapping[str, Any], key: str, *, required: bool = True) -> int | None:
    value = arguments.get(key)
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2_147_483_647:
        raise AzureReadError(f"{key} must be a positive whole number")
    return value


def _top(arguments: Mapping[str, Any], default: int = 50, maximum: int = 200) -> str:
    value = arguments.get("top", default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise AzureReadError(f"top must be a whole number from 1 to {maximum}")
    return str(value)


def _branch(arguments: Mapping[str, Any]) -> str | None:
    value = arguments.get("branch")
    if value is None:
        return None
    if not isinstance(value, str) or not _BRANCH.fullmatch(value) or ".." in value:
        raise AzureReadError("branch is not a valid branch name")
    return value.removeprefix("refs/heads/")


def _repository_path(arguments: Mapping[str, Any]) -> str:
    value = arguments.get("path", "/")
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > 1024
        or any(part in (".", "..") for part in value.split("/"))
        or re.search(r"[\x00-\x1f\\]", value)
    ):
        raise AzureReadError("path must be a repository path starting with /")
    return value


def _get(path: str, *query: tuple[str, str]) -> ArmRequest:
    return ArmRequest(
        "GET", path, (("api-version", DEVOPS_API_VERSION), *query), service="devops"
    )


def _projects(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return _get("/_apis/projects", ("$top", _top(arguments, 100, 500)))


def _repositories(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return _get(f"/{_name(arguments, 'project')}/_apis/git/repositories")


def _repo(arguments: Mapping[str, Any]) -> str:
    return f"/{_name(arguments, 'project')}/_apis/git/repositories/{_name(arguments, 'repository')}"


def _version(arguments: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    branch = _branch(arguments)
    if branch is None:
        return ()
    return (("versionDescriptor.version", branch), ("versionDescriptor.versionType", "branch"))


def _file(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return _get(
        _repo(arguments) + "/items",
        ("path", _repository_path(arguments)),
        ("includeContent", "true"),
        ("$format", "json"),
        *_version(arguments),
    )


def _tree(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    recursive = arguments.get("recursive", False)
    if not isinstance(recursive, bool):
        raise AzureReadError("recursive must be true or false")
    return _get(
        _repo(arguments) + "/items",
        ("scopePath", _repository_path(arguments)),
        ("recursionLevel", "Full" if recursive else "OneLevel"),
        *_version(arguments),
    )


def _commits(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    query = [("searchCriteria.$top", _top(arguments))]
    branch = _branch(arguments)
    if branch is not None:
        query.append(("searchCriteria.itemVersion.version", branch))
    return _get(_repo(arguments) + "/commits", *query)


def _pull_requests(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    status = arguments.get("status", "active")
    if status not in _STATUSES:
        raise AzureReadError("status must be active, completed, abandoned or all")
    query = (("searchCriteria.status", status), ("$top", _top(arguments)))
    if arguments.get("repository") is None:
        return _get(f"/{_name(arguments, 'project')}/_apis/git/pullrequests", *query)
    return _get(_repo(arguments) + "/pullrequests", *query)


def _pull_request(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    number = _number(arguments, "pull_request_id")
    if arguments.get("threads", False) is True:
        return _get(_repo(arguments) + f"/pullRequests/{number}/threads")
    return _get(_repo(arguments) + f"/pullRequests/{number}")


def _pipelines(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    project = _name(arguments, "project")
    pipeline = _number(arguments, "pipeline_id", required=False)
    if pipeline is None:
        return _get(f"/{project}/_apis/pipelines", ("$top", _top(arguments, 100, 500)))
    return _get(f"/{project}/_apis/pipelines/{pipeline}/runs")


def _builds(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    query = [("$top", _top(arguments))]
    definition = _number(arguments, "definition_id", required=False)
    if definition is not None:
        query.append(("definitions", str(definition)))
    branch = _branch(arguments)
    if branch is not None:
        query.append(("branchName", f"refs/heads/{branch}"))
    status = arguments.get("status", "all")
    if status not in _BUILD_STATUSES:
        raise AzureReadError("status must be one of " + ", ".join(_BUILD_STATUSES))
    query.append(("statusFilter", status))
    return _get(f"/{_name(arguments, 'project')}/_apis/build/builds", *query)


def _build_log(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    base = f"/{_name(arguments, 'project')}/_apis/build/builds/{_number(arguments, 'build_id')}"
    log = _number(arguments, "log_id", required=False)
    if log is None:
        return _get(base + "/timeline")
    start = _number(arguments, "start_line", required=False) or 1
    lines = arguments.get("lines", 500)
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= 5000:
        raise AzureReadError("lines must be a whole number from 1 to 5000")
    return _get(base + f"/logs/{log}", ("startLine", str(start)), ("endLine", str(start + lines - 1)))


def _work_items(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    ids = arguments.get("ids")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 200
        or any(isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in ids)
    ):
        raise AzureReadError("ids must be a list of 1 to 200 work item numbers")
    return _get("/_apis/wit/workitems", ("ids", ",".join(str(item) for item in ids)), ("$expand", "relations"))


def _wiql(arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    query = arguments.get("query")
    if not isinstance(query, str) or not 1 <= len(query) <= 8000:
        raise AzureReadError("query must be a WIQL query of up to 8000 characters")
    if not query.lstrip().upper().startswith("SELECT"):
        raise AzureReadError("query must be a WIQL SELECT query")
    return ArmRequest(
        "POST",
        f"/{_name(arguments, 'project')}/_apis/wit/wiql",
        (("api-version", DEVOPS_API_VERSION), ("$top", _top(arguments, 50, 200))),
        body={"query": query},
        service="devops",
    )


_PROJECT = {"type": "string", "description": "Project name or ID"}
_REPOSITORY = {"type": "string", "description": "Repository name or ID"}
_BRANCH_FIELD = {"type": "string", "description": "Branch name; the default branch when omitted"}
_TOP = {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}

DEVOPS_OPERATIONS: tuple[AzureOperation, ...] = (
    AzureOperation(
        "devops_projects",
        "List projects in the Azure DevOps organization.",
        _schema({"top": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}}),
        _projects,
    ),
    AzureOperation(
        "devops_repositories",
        "List Git repositories in a project.",
        _schema({"project": _PROJECT}, "project"),
        _repositories,
    ),
    AzureOperation(
        "devops_file",
        "Read one file from a repository, at a branch.",
        _schema(
            {"project": _PROJECT, "repository": _REPOSITORY,
             "path": {"type": "string", "description": "File path, starting /"}, "branch": _BRANCH_FIELD},
            "project", "repository", "path",
        ),
        _file,
    ),
    AzureOperation(
        "devops_tree",
        "List a repository folder, one level or recursively.",
        _schema(
            {"project": _PROJECT, "repository": _REPOSITORY,
             "path": {"type": "string", "default": "/"}, "branch": _BRANCH_FIELD,
             "recursive": {"type": "boolean", "default": False}},
            "project", "repository",
        ),
        _tree,
    ),
    AzureOperation(
        "devops_commits",
        "List recent commits in a repository, optionally on one branch.",
        _schema({"project": _PROJECT, "repository": _REPOSITORY, "branch": _BRANCH_FIELD, "top": _TOP},
                "project", "repository"),
        _commits,
    ),
    AzureOperation(
        "devops_pull_requests",
        "List pull requests in a project or one repository.",
        _schema(
            {"project": _PROJECT, "repository": _REPOSITORY,
             "status": {"type": "string", "enum": list(_STATUSES), "default": "active"}, "top": _TOP},
            "project",
        ),
        _pull_requests,
    ),
    AzureOperation(
        "devops_pull_request",
        "Read one pull request, or its comment threads.",
        _schema(
            {"project": _PROJECT, "repository": _REPOSITORY,
             "pull_request_id": {"type": "integer", "minimum": 1},
             "threads": {"type": "boolean", "default": False}},
            "project", "repository", "pull_request_id",
        ),
        _pull_request,
    ),
    AzureOperation(
        "devops_pipelines",
        "List pipelines in a project, or one pipeline's runs.",
        _schema({"project": _PROJECT, "pipeline_id": {"type": "integer", "minimum": 1},
                 "top": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}}, "project"),
        _pipelines,
    ),
    AzureOperation(
        "devops_builds",
        "List builds in a project, filtered by definition, branch or status.",
        _schema(
            {"project": _PROJECT, "definition_id": {"type": "integer", "minimum": 1},
             "branch": _BRANCH_FIELD,
             "status": {"type": "string", "enum": list(_BUILD_STATUSES), "default": "all"}, "top": _TOP},
            "project",
        ),
        _builds,
    ),
    AzureOperation(
        "devops_build_log",
        "Read a build's timeline (steps, results and log IDs), or lines of one log.",
        _schema(
            {"project": _PROJECT, "build_id": {"type": "integer", "minimum": 1},
             "log_id": {"type": "integer", "minimum": 1},
             "start_line": {"type": "integer", "minimum": 1, "default": 1},
             "lines": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500}},
            "project", "build_id",
        ),
        _build_log,
    ),
    AzureOperation(
        "devops_work_items",
        "Read work items by ID, with their fields and links.",
        _schema({"ids": {"type": "array", "items": {"type": "integer", "minimum": 1},
                         "minItems": 1, "maxItems": 200}}, "ids"),
        _work_items,
    ),
    AzureOperation(
        "devops_wiql",
        "Find work items with a WIQL SELECT query; returns IDs to read with devops_work_items.",
        _schema({"project": _PROJECT, "query": {"type": "string"}, "top": _TOP}, "project", "query"),
        _wiql,
    ),
)
