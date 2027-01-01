"""A local Codex review with configuration and integration inheritance removed."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .setup_review import ResolvedCli


if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on older interpreters only
    import tomli as tomllib


class IsolationError(ValueError):
    """The review cannot preserve selection while establishing its boundary."""


_SELECTION = (
    "model", "model_reasoning_effort", "service_tier", "cli_auth_credentials_store",
    "forced_login_method", "forced_chatgpt_workspace_id",
)
_DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "hooks", "multi_agent", "multi_agent_v2",
    "skill_mcp_dependency_install", "request_permissions_tool", "tool_suggest",
    "external_agent_memory_import", "enable_mcp_apps", "agent_message_board_mcp",
)
_ENVIRONMENT = frozenset({
    "HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "all_proxy", "no_proxy",
    "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "OPENAI_API_KEY", "CODEX_API_KEY",
})


@dataclass(frozen=True)
class IsolatedReview:
    cwd: Path
    env: dict[str, str]
    settings: dict[str, str | bool]

    @property
    def arguments(self) -> list[str]:
        return [
            "--ignore-user-config", "--ignore-rules", "--ephemeral", "--strict-config",
            *[arg for key, value in self.settings.items() for arg in ("-c", f"{key}={json.dumps(value)}")],
        ]


def review_environment(codex_home: Path, run_id: str) -> dict[str, str]:
    return {
        **{key: value for key, value in os.environ.items() if key in _ENVIRONMENT},
        "CODEX_HOME": str(codex_home), "AGENTBOT_SETUP_REVIEW": run_id,
    }


def _settings(codex_home: Path) -> dict[str, str | bool]:
    try:
        config = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise IsolationError("Codex requires a readable, valid user config for isolated review") from None
    # A custom provider/profile can change selection or authentication through other
    # layers. Refuse it instead of silently using another model or auth endpoint.
    if config.get("profile") or config.get("model_provider", "openai") != "openai":
        raise IsolationError("Codex profiles and custom providers require an explicit isolated review setup")
    settings: dict[str, str | bool] = {}
    for key in _SELECTION:
        if key in config:
            value = config[key]
            if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
                raise IsolationError("Codex selection or authentication settings are invalid")
            settings[key] = value
    if "model" not in settings:
        raise IsolationError("Codex requires an explicit selected model for isolated review")
    from .memory import scan_secrets

    if scan_secrets("codex-selection", json.dumps(settings)):
        raise IsolationError("Codex selection settings contain credential findings")
    settings.update({"approval_policy": "never", "sandbox_mode": "read-only", "agents.enabled": False})
    settings.update({f"features.{name}": False for name in _DISABLED_FEATURES})
    return settings


def _verify_layers(response: object, settings: dict[str, str | bool]) -> None:
    if not isinstance(response, dict) or not isinstance(response.get("layers"), list) or not response["layers"]:
        raise IsolationError("Codex did not expose its configuration layers")
    effective = response.get("config")
    if not isinstance(effective, dict):
        raise IsolationError("Codex did not expose its effective configuration")
    for key, expected in settings.items():
        value: Any = effective
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value != expected:
            raise IsolationError("Codex effective configuration does not preserve review isolation")
    user_servers: set[str] = set()
    for layer in response["layers"]:
        if not isinstance(layer, dict) or not isinstance(layer.get("name"), dict) or not isinstance(layer.get("config"), dict):
            raise IsolationError("Codex configuration layer metadata is invalid")
        kind, config = layer["name"].get("type"), layer["config"]
        if kind not in {"packagedDefaults", "system", "user", "sessionFlags"}:
            raise IsolationError("Codex managed or unknown configuration prevents isolated review")
        if kind in {"system", "packagedDefaults"} and config:
            raise IsolationError("Codex system or packaged configuration prevents isolated review")
        # exec ignores this entire layer. Only names are needed to attribute MCP entries.
        if kind == "user":
            servers = config.get("mcp_servers", {})
            if not isinstance(servers, dict):
                raise IsolationError("Codex MCP configuration is invalid")
            user_servers.update(servers)
            continue
        if config.get("mcp_servers"):
            raise IsolationError("Codex inherited MCP configuration prevents isolated review")
    effective_servers = effective.get("mcp_servers", {})
    if not isinstance(effective_servers, dict) or set(effective_servers) - user_servers:
        raise IsolationError("Codex effective MCP configuration has an unknown source")


def _preflight(cli: ResolvedCli, isolated: IsolatedReview) -> None:
    """Read native layer metadata without starting a thread or listing tools."""
    overrides = isolated.arguments[4:]
    process = subprocess.Popen(
        [str(cli.executable), "app-server", "--strict-config", *overrides],
        cwd=isolated.cwd, env=isolated.env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout
    deadline = time.monotonic() + 20
    pending = b""
    received = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(stdout, selectors.EVENT_READ)

            def send(message: dict) -> None:
                stdin.write((json.dumps(message) + "\n").encode())
                stdin.flush()

            def receive(identifier: int) -> object:
                nonlocal pending, received
                while True:
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        message = json.loads(line)
                        if message.get("id") == identifier:
                            if "result" not in message:
                                raise IsolationError("Codex configuration preflight failed")
                            return message["result"]
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise IsolationError("Codex configuration preflight timed out")
                    chunk = os.read(stdout.fileno(), 65536)
                    received += len(chunk)
                    if not chunk or received > 1048576:
                        raise IsolationError("Codex configuration preflight output is unavailable or too large")
                    pending += chunk

            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "agentbot_setup_review", "version": "1"},
                "capabilities": {"experimentalApi": True},
            }})
            receive(1)
            send({"method": "initialized"})
            send({"id": 2, "method": "config/read", "params": {
                "includeLayers": True, "cwd": str(isolated.cwd),
            }})
            _verify_layers(receive(2), isolated.settings)
    except IsolationError:
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        raise IsolationError("Codex configuration preflight failed") from None
    finally:
        try:
            try:
                stdin.close()
            except OSError:
                pass
        finally:
            try:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                # A Mac says "not permitted" when the group has already ended.
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            finally:
                stdout.close()



@contextmanager
def isolated_review(cli: ResolvedCli, codex_home: Path, run_id: str) -> Iterator[IsolatedReview]:
    settings = _settings(codex_home)
    env = review_environment(codex_home, run_id)
    # System layers cannot be removed by --ignore-user-config. Refuse them rather
    # than trying to enumerate server names or bypass administrator requirements.
    if any(path.exists() for path in (
        Path("/etc/codex/config.toml"), Path("/etc/codex/requirements.toml"),
        Path("/etc/codex/managed_config.toml"),
    )):
        raise IsolationError("Codex system configuration prevents isolated review")
    with tempfile.TemporaryDirectory(prefix="agentbot-codex-review-") as temporary:
        cwd = Path(temporary).resolve()
        # exec still discovers project config when user config is ignored.
        if any((parent / ".codex" / "config.toml").exists()
               or (parent / ".git" / "config").exists() or (parent / ".git").is_file()
               for parent in (cwd, *cwd.parents)):
            raise IsolationError("Codex review directory inherits project configuration")
        try:
            result = subprocess.run(
                [str(cli.executable), "exec", "--help"], cwd=cwd, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=20, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise IsolationError("Codex isolation support could not be verified") from None
        required = ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--strict-config")
        if result.returncode or not all(flag in result.stdout for flag in required):
            raise IsolationError("Codex does not support the required review isolation flags")
        isolated = IsolatedReview(cwd, env, settings)
        _preflight(cli, isolated)
        yield isolated
