"""The fixed Azure DevOps reads the Azure broker may send.

Paths here are relative to an organization. Each call may name one; the broker
checks it against the organizations the account belongs to, found at unlock,
and prefixes it. Every request is a GET.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any
from urllib.parse import quote

from .azure_read_ops import ArmRequest, AzureOperation, AzureReadError, _schema

DEVOPS_ORIGIN = "https://dev.azure.com"
DEVOPS_API_VERSION = "7.1"
# Where the account's organizations are listed (Profiles - Get, Accounts - List).
ACCOUNTS_ORIGIN = "https://app.vssps.visualstudio.com"
PROFILE_PATH = "/_apis/profile/profiles/me"
ACCOUNTS_PATH = "/_apis/accounts"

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


def _organizations(_arguments: Mapping[str, Any], _now: datetime) -> ArmRequest:
    return ArmRequest("GET", "", (), service="devops", local=True)


def _in_organization(build: Callable[[Mapping[str, Any], datetime], ArmRequest]) -> Callable[
    [Mapping[str, Any], datetime], ArmRequest
]:
    def built(arguments: Mapping[str, Any], now: datetime) -> ArmRequest:
        value = arguments.get("organization")
        return replace(build(arguments, now), organization=None if value is None else organization(value))

    return built


_PROJECT = {"type": "string", "description": "Project name or ID"}
_REPOSITORY = {"type": "string", "description": "Repository name or ID"}
_BRANCH_FIELD = {"type": "string", "description": "Branch name; the default branch when omitted"}
_TOP = {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}
_ORGANIZATION_FIELD = {
    "type": "string",
    "description": "Organization short name, from devops_organizations; optional when there is only one",
}


def _operation(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: tuple[str, ...],
    build: Callable[[Mapping[str, Any], datetime], ArmRequest],
) -> AzureOperation:
    return AzureOperation(
        name,
        description,
        _schema({"organization": _ORGANIZATION_FIELD, **properties}, *required),
        _in_organization(build),
    )


DEVOPS_OPERATIONS: tuple[AzureOperation, ...] = (
    AzureOperation(
        "devops_organizations",
        "List the Azure DevOps organizations the account belongs to (found at unlock).",
        _schema({}),
        _organizations,
    ),
    _operation(
        "devops_projects",
        "List the projects you can see in an Azure DevOps organization.",
        {"top": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}},
        (),
        _projects,
    ),
    _operation(
        "devops_repositories",
        "List Git repositories in a project.",
        {"project": _PROJECT},
        ("project",),
        _repositories,
    ),
    _operation(
        "devops_file",
        "Read one file from a repository, at a branch.",
        {"project": _PROJECT, "repository": _REPOSITORY,
         "path": {"type": "string", "description": "File path, starting /"}, "branch": _BRANCH_FIELD},
        ("project", "repository", "path"),
        _file,
    ),
    _operation(
        "devops_tree",
        "List a repository folder, one level or recursively.",
        {"project": _PROJECT, "repository": _REPOSITORY,
         "path": {"type": "string", "default": "/"}, "branch": _BRANCH_FIELD,
         "recursive": {"type": "boolean", "default": False}},
        ("project", "repository"),
        _tree,
    ),
    _operation(
        "devops_commits",
        "List recent commits in a repository, optionally on one branch.",
        {"project": _PROJECT, "repository": _REPOSITORY, "branch": _BRANCH_FIELD, "top": _TOP},
        ("project", "repository"),
        _commits,
    ),
    _operation(
        "devops_pull_requests",
        "List pull requests in a project or one repository.",
        {"project": _PROJECT, "repository": _REPOSITORY,
         "status": {"type": "string", "enum": list(_STATUSES), "default": "active"}, "top": _TOP},
        ("project",),
        _pull_requests,
    ),
    _operation(
        "devops_pull_request",
        "Read one pull request, or its comment threads.",
        {"project": _PROJECT, "repository": _REPOSITORY,
         "pull_request_id": {"type": "integer", "minimum": 1},
         "threads": {"type": "boolean", "default": False}},
        ("project", "repository", "pull_request_id"),
        _pull_request,
    ),
    _operation(
        "devops_pipelines",
        "List pipelines in a project, or one pipeline's runs.",
        {"project": _PROJECT, "pipeline_id": {"type": "integer", "minimum": 1},
         "top": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}},
        ("project",),
        _pipelines,
    ),
    _operation(
        "devops_builds",
        "List builds in a project, filtered by definition, branch or status.",
        {"project": _PROJECT, "definition_id": {"type": "integer", "minimum": 1},
         "branch": _BRANCH_FIELD,
         "status": {"type": "string", "enum": list(_BUILD_STATUSES), "default": "all"}, "top": _TOP},
        ("project",),
        _builds,
    ),
    _operation(
        "devops_build_log",
        "Read a build's timeline (steps, results and log IDs), or lines of one log.",
        {"project": _PROJECT, "build_id": {"type": "integer", "minimum": 1},
         "log_id": {"type": "integer", "minimum": 1},
         "start_line": {"type": "integer", "minimum": 1, "default": 1},
         "lines": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500}},
        ("project", "build_id"),
        _build_log,
    ),
)
