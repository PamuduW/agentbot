from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .antigravity import doctor_antigravity
from .boost import BoostIntegration, BoostStatus
from .claude_statusline import (
    StatuslineState,
    doctor_claude_statusline,
    inspect_claude_statusline,
)
from .claude_vibewise_hook import doctor_vibewise_hook
from .cli_config import doctor_cli_configs
from .cursor_statusline import doctor_cursor_statusline
from .graphify import GraphifyIntegration, GraphifyStatus
from .models import DiagnosticsSnapshot, DoctorIssue
from .paths import AgentbotPaths
from .render import installed_skill_dirs, managed_skill_names
from .skill_prune import PruneCandidate, plan_prune
from .skills_installer import doctor_skills, list_installed_skills
from .skills_sources import load_skills_sources
from .vscode import doctor_vscode


def _github_token_is_valid(value: str) -> bool:
    if value.startswith("ghs_"):
        return re.fullmatch(r"ghs_[A-Za-z0-9._-]{36,}", value) is not None
    return len(value) >= 20 and re.fullmatch(r"[A-Za-z0-9_]+", value) is not None


@dataclass(frozen=True)
class _DiagnosticsFacts:
    enabled_sources: int
    managed_names: frozenset[str]
    declared_names: frozenset[str]
    prune_candidates: tuple[PruneCandidate, ...]
    statusline: StatuslineState
    graphify_status: GraphifyStatus
    graphify_official: bool
    boost_status: BoostStatus
    mcp_catalog_count: int
    mcp_managed_count: int
    mcp_issues: tuple[DoctorIssue, ...]


def _revision(root: Path) -> str | None:
    if not (root / ".git").exists():
        return None
    # Hooks export repository-local paths even when their child runs Git with -C.
    selectors = {
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE",
    }
    env = {key: value for key, value in os.environ.items() if key not in selectors}
    try:
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                capture_output=True, check=False, text=True, timeout=5, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _shared_identity(root: Path) -> dict[str, str | int | None] | None:
    from .shared_paths import SharedCheckoutError, shared_root

    try:
        shared = shared_root(root)
        contract = int((shared / "CONTRACT").read_text(encoding="utf-8").strip())
    except (OSError, ValueError, SharedCheckoutError):
        return None
    return {"root": str(shared), "revision": _revision(shared), "contract": contract}


class Diagnostics:
    def __init__(self, paths: AgentbotPaths) -> None:
        self.paths = paths

    def collect(self) -> DiagnosticsSnapshot:
        facts = self._collect_facts()
        installed_skills = tuple(self.list_skills())
        claude_bridge_links = 0
        if self.paths.claude_skills_home.is_dir():
            claude_bridge_links = sum(
                1 for entry in self.paths.claude_skills_home.iterdir() if entry.is_symlink()
            )
        issues = tuple(self._doctor_issues(facts)) + tuple(self.skills_doctor_issues())

        return DiagnosticsSnapshot(
            installed_skills=installed_skills,
            agentbot_checkout={"root": str(self.paths.root.resolve()), "revision": _revision(self.paths.root)},
            shared_checkout=_shared_identity(self.paths.root),
            enabled_sources=facts.enabled_sources,
            global_agents_exists=self.paths.global_agents.exists(),
            skills_sources_exists=self.paths.skills_sources_file.exists(),
            global_lock_exists=self.paths.global_skill_lock.exists(),
            global_lock_skills=self._count_global_lock_skills(self.paths),
            managed_skill_count=len(facts.managed_names),
            manual_skill_count=sum(
                1 for candidate in facts.prune_candidates if candidate.reason == "manual"
            ),
            prune_candidate_count=len(facts.prune_candidates),
            claude_bridge_links=claude_bridge_links,
            claude_statusline_state=facts.statusline.status_label,
            issues=issues,
            mcp_catalog_count=facts.mcp_catalog_count,
            mcp_managed_count=facts.mcp_managed_count,
        )

    def list_skills(self) -> list[str]:
        return list_installed_skills(self.paths)

    def skills_doctor_issues(self) -> list[DoctorIssue]:
        return doctor_skills(self.paths)

    def doctor_issues(self) -> list[DoctorIssue]:
        return self._doctor_issues(self._collect_facts())

    def _doctor_issues(self, facts: _DiagnosticsFacts) -> list[DoctorIssue]:
        issues: list[DoctorIssue] = []
        issues.extend(self._token_doctor_issues())
        issues.extend(facts.mcp_issues)
        issues.extend(self._memory_doctor_issues())
        issues.extend(self._codex_baseline_issues())

        if not self.paths.global_agents.exists():
            issues.append(
                DoctorIssue(
                    level="error",
                    scope="global",
                    message=f"Missing global baseline: {self.paths.global_agents}",
                )
            )
        if not self.paths.skills_sources_file.exists():
            issues.append(
                DoctorIssue(
                    level="error",
                    scope="skills",
                    message=f"Missing skills manifest: {self.paths.skills_sources_file}",
                )
            )

        issues.extend(doctor_claude_statusline(self.paths, state=facts.statusline))
        issues.extend(doctor_vibewise_hook(self.paths))
        issues.extend(doctor_cursor_statusline(self.paths))
        issues.extend(doctor_antigravity(self.paths))
        for component, detail, result in doctor_cli_configs(self.paths):
            # Drift and unreadable configs are worth reporting; "nothing
            # declared" and "current" are not.
            if result == "check":
                issues.append(
                    DoctorIssue(
                        level="warning", scope="cli-config", message=f"{component}: {detail}"
                    )
                )
        for component, detail, result in doctor_vscode(Path.home(), self.paths.root):
            if result == "check":
                issues.append(
                    DoctorIssue(level="warning", scope="vscode", message=f"{component}: {detail}")
                )
        managed_names = set(facts.managed_names)
        managed_dirs = {skill_dir.name: skill_dir for skill_dir in installed_skill_dirs(self.paths)}
        codex_skills = self.paths.codex_home / "skills"
        if facts.graphify_official and facts.graphify_status.state != "ready":
            level = "error" if facts.graphify_status.state == "broken" else "warning"
            issues.append(
                DoctorIssue(
                    level=level,
                    scope="graphify",
                    message=self._graphify_doctor_message(facts.graphify_status),
                )
            )
        if facts.boost_status.cli_path is not None and facts.boost_status.state in {
            "broken",
            "forbidden",
            "unsafe-config",
            "partial",
            "stale",
        }:
            level = (
                "error"
                if facts.boost_status.state in {"broken", "forbidden", "unsafe-config"}
                else "warning"
            )
            issues.append(
                DoctorIssue(level, "boost", self._boost_doctor_message(facts.boost_status))
            )
        if facts.boost_status.cli_path is not None:
            issues.extend(self._boost_flag_issues(facts.boost_status))

        for name in managed_names:
            source = self.paths.agents_skills_home / name
            if name not in managed_dirs:
                issues.append(
                    DoctorIssue(
                        level="error",
                        scope="skills",
                        message=f"Managed skill {name!r} is missing from {source}",
                    )
                )
                continue
            target = codex_skills / name
            if not target.is_symlink() or not target.exists():
                issues.append(
                    DoctorIssue(
                        level="error",
                        scope="codex",
                        message=(
                            f"Managed Codex skill link for {name!r} is missing or broken: {target}"
                        ),
                    )
                )
            elif target.resolve() != source.resolve():
                issues.append(
                    DoctorIssue(
                        level="warning",
                        scope="codex",
                        message=(
                            f"Managed Codex skill link for {name!r} points outside the "
                            f"managed source: {target}"
                        ),
                    )
                )

        for candidate in facts.prune_candidates:
            if candidate.reason == "manual" and candidate.directory is not None:
                target = codex_skills / candidate.name
                if (
                    not target.is_symlink()
                    or not target.exists()
                    or target.resolve() != candidate.directory.resolve()
                ):
                    message = (
                        f"Manual skill {candidate.name!r} is outside managed sources and has "
                        "no Codex link yet; select it under 'Prune Skills' or add a manifest "
                        "source to make it reproducible"
                    )
                else:
                    message = (
                        f"Manual skill {candidate.name!r} is available to Codex but outside "
                        "managed sources; select it under 'Prune Skills' or add a manifest "
                        "source to make it reproducible"
                    )
            elif candidate.reason == "orphaned":
                message = (
                    f"Orphaned skill {candidate.name!r} is {candidate.detail}; select it "
                    "under 'Prune Skills' or restore its manifest source"
                )
            elif candidate.reason == "excluded":
                message = (
                    f"Excluded skill {candidate.name!r} is still installed: {candidate.detail}; "
                    "select it under 'Prune Skills'"
                )
            else:
                message = (
                    f"Stale skill pin {candidate.name!r}: {candidate.detail}; select it "
                    "under 'Prune Skills'"
                )
            issues.append(DoctorIssue("warning", "reproducibility", message))
        return issues

    def _codex_baseline_issues(self) -> list[DoctorIssue]:
        policy = self.paths.codex_home / "AGENTS.md"
        try:
            if not policy.is_file() or policy.read_text(encoding="utf-8").strip() != "@BOOST.md":
                return []
        except (OSError, UnicodeError):
            return [DoctorIssue("warning", "global", f"Cannot read Codex global policy: {policy}")]
        return [
            DoctorIssue(
                "warning",
                "global",
                "Codex global policy contains only @BOOST.md; Agentbot baseline is missing.",
            )
        ]

    def _memory_doctor_issues(self) -> list[DoctorIssue]:
        """What the memory vault needs from the user. Local only: never fetches or syncs.

        Silent when no vault is configured (memory is optional) or when
        nothing needs attention, so a healthy vault adds nothing to Doctor.
        """
        from . import memory, memory_read

        try:
            root, _ = memory.find_vault(self.paths.root, config_home=self.paths.config_home)
            if root is None:
                return []
            return memory_read.consistent(root, lambda: self._memory_vault_issues(root))
        except memory_read.MemoryReadUnavailable:
            return [DoctorIssue("warning", "memory", "memory snapshot unavailable; retry after the writer finishes")]
        except memory.MemoryVaultError as error:
            return [DoctorIssue("error", "memory", f"memory vault: {error}")]
        except (OSError, ValueError):
            return [DoctorIssue("warning", "memory", "memory inspection unavailable; check vault and state access")]

    def _memory_vault_issues(self, root: Path) -> list[DoctorIssue]:
        from . import memory, memory_capture_queue, memory_proposals, memory_sync

        memory.read_marker(root)
        report = memory.validate(root)
        issues: list[DoctorIssue] = []
        errors = [item for item in report.findings if item.severity == "error"]
        if errors:
            issues.append(
                DoctorIssue(
                    "error",
                    "memory",
                    f"{len(errors)} vault finding(s), first {errors[0].path}: "
                    f"{errors[0].rule}; run agentbot memory validate",
                )
            )
        if memory_sync.manual_changes(root):
            issues.append(
                DoctorIssue(
                    "warning",
                    "memory",
                    "sync is paused: the vault has uncommitted hand edits; commit or "
                    f"revert them in {root}",
                )
            )
        pending = len(memory_sync.pending(root))
        if pending:
            issues.append(
                DoctorIssue(
                    "warning",
                    "memory",
                    f"{pending} memory write(s) not pushed yet; agentbot memory sync",
                )
            )
        conflicts = [c for c in memory_sync.conflicts(root) if "resolved" not in c]
        if conflicts:
            issues.append(
                DoctorIssue(
                    "warning",
                    "memory",
                    f"{len(conflicts)} memory conflict(s) to resolve; agentbot memory conflict list",
                )
            )
        waiting = len(memory_proposals.queue(root))
        if waiting:
            issues.append(
                DoctorIssue(
                    "warning",
                    "memory",
                    f"{waiting} core memory proposal(s) wait for your approval; "
                    "agentbot memory review",
                )
            )
        try:
            captures = memory_capture_queue.summary(root, self.paths.config_home)["pending"]
            if captures:
                issues.append(DoctorIssue(
                    "warning", "memory", f"{captures} private capture(s) pending delivery; "
                    "run agentbot memory capture-queue status in the owning checkout",
                ))
        except (OSError, ValueError, memory.MemoryVaultError):
            issues.append(DoctorIssue(
                "warning", "memory", "private capture queue is unavailable; preserve it "
                "and inspect agentbot memory capture-queue status",
            ))
        _, due, _ = memory.due_queue(root)
        if due:
            issues.append(
                DoctorIssue(
                    "warning",
                    "memory",
                    f"{due} memory record(s) due for review; agentbot memory due",
                )
            )
        return issues

    def graphify_status(self) -> GraphifyStatus:
        return GraphifyIntegration(self.paths).status()

    def _collect_facts(self) -> _DiagnosticsFacts:
        enabled_sources = 0
        declared_names: set[str] = set()
        prune_candidates: tuple[PruneCandidate, ...] = ()
        config = None
        if self.paths.skills_sources_file.exists():
            try:
                config = load_skills_sources(self.paths.skills_sources_file)
            except ValueError:
                enabled_sources = -1
            else:
                active_sources = config.active_sources()
                enabled_sources = len(active_sources)
                declared_names = {
                    skill for source in active_sources for skill in source.skills if skill != "*"
                }
                prune_candidates = plan_prune(self.paths, config).candidates

        managed = frozenset(managed_skill_names(self.paths))
        if config is None:
            prune_candidates = tuple(
                PruneCandidate(
                    name=source.name,
                    reason="manual",
                    detail="on disk, not in the lock; user-placed",
                    directory=source,
                    locked=False,
                )
                for source in self._unmanaged_skill_dirs(set(managed), set(declared_names))
            )

        graphify = GraphifyIntegration(self.paths)
        mcp_catalog_count, mcp_managed_count, mcp_issues = self._mcp_facts()
        return _DiagnosticsFacts(
            enabled_sources=enabled_sources,
            managed_names=managed,
            declared_names=frozenset(declared_names),
            prune_candidates=prune_candidates,
            statusline=inspect_claude_statusline(self.paths),
            graphify_status=self.graphify_status(),
            graphify_official=graphify.version_path.is_file(),
            boost_status=BoostIntegration(self.paths).status(),
            mcp_catalog_count=mcp_catalog_count,
            mcp_managed_count=mcp_managed_count,
            mcp_issues=mcp_issues,
        )

    def _mcp_facts(self) -> tuple[int, int, tuple[DoctorIssue, ...]]:
        """(registerable pairs, managed pairs, issues), both in the same unit."""
        if not self.paths.mcp_catalog_file.exists():
            return (0, 0, ())
        from .mcp_service import McpService

        service = McpService(self.paths)
        try:
            report = service.status()
            managed = service.state_store.load().managed
            # Counted the way managed state counts: one (server, client) pair.
            # The raw entry count mixed units against it -- five catalog
            # entries against nine registerable pairs -- so a status row
            # comparing the two was comparing different things.
            available = service.eligible_pair_count()
        except ImportError as error:
            # A missing renderer dependency is a provisioning fault, not a
            # reason to abort every diagnostic around it. Reported as an issue
            # so `status`, `doctor` and the install that collects them still
            # answer, and so the answer names the remedy.
            return (
                0,
                0,
                (
                    DoctorIssue(
                        "error",
                        "mcp",
                        f"{error} — run ./install.sh install to provision .venv",
                    ),
                ),
            )
        except (ValueError, OSError) as error:
            return (0, 0, (DoctorIssue("error", "mcp", str(error)),))
        issues = tuple(
            DoctorIssue(
                item.severity,
                f"mcp:{item.client}:{item.catalog_id}",
                item.detail,
            )
            for item in report.items
            if item.severity in {"warning", "error"}
        )
        return (available, len(managed), issues)

    def _unmanaged_skill_dirs(
        self, managed_names: set[str], declared_names: set[str]
    ) -> tuple[Path, ...]:
        if not self.paths.agents_skills_home.is_dir():
            return ()
        unmanaged: list[Path] = []
        for source in sorted(self.paths.agents_skills_home.iterdir()):
            if (
                not source.is_dir()
                or not (source / "SKILL.md").is_file()
                or source.name in managed_names
                or source.name in declared_names
            ):
                continue
            if source.name == "graphify" and (source / ".graphify_version").is_file():
                continue
            unmanaged.append(source)
        return tuple(unmanaged)

    @staticmethod
    def _graphify_doctor_message(status: GraphifyStatus) -> str:
        if status.state == "skill-without-cli":
            return f"{status.message} Install it through Dotfiles or run: uv tool install graphifyy"
        if status.state == "stale":
            return f"{status.message} Run `agentbot graphify setup` to refresh the skill."
        if status.state == "conflict":
            targets = [
                label
                for label, target_state in (
                    ("Codex", status.codex_state),
                    ("Claude", status.claude_state),
                )
                if target_state == "conflict"
            ]
            target_text = ", ".join(targets) or "an assistant"
            return f"{status.message} Preserved conflicting {target_text} target(s)."
        return status.message

    @staticmethod
    def _boost_flag_issues(status: BoostStatus) -> list[DoctorIssue]:
        """Report Boost feature flags that no longer match the declared policy.

        Setup writes the whole declared set, so divergence means something
        changed it afterwards -- almost always a toggle in Boost's report UI,
        which writes straight to config.toml. Reporting it rather than silently
        rewriting on read keeps the fix an explicit command.
        """
        from .boost import BOOST_FEATURE_POLICY, GRAPH_FEATURE_FLAG

        issues: list[DoctorIssue] = []
        if status.unruled_flags:
            issues.append(
                DoctorIssue(
                    level="warning",
                    scope="boost",
                    message=(
                        "Boost runtime or saved config contains unreviewed feature flags: "
                        f"{', '.join(status.unruled_flags)}. Decide each in "
                        "BOOST_FEATURE_POLICY (agentbot/src/boost.py)."
                    ),
                )
            )
        if status.unsupported_flags:
            issues.append(
                DoctorIssue(
                    "warning",
                    "boost",
                    "Boost runtime has unsupported policy flags: "
                    + ", ".join(status.unsupported_flags)
                    + ". Review the installed release; saved pins do not prove support.",
                )
            )
        configured = {
            "Claude": status.claude_state,
            "Codex": status.codex_state,
            "Cursor": status.cursor_state,
        }
        for host, capture in status.capture_states:
            if configured[host] == "ready" and capture in {"stale", "unavailable"}:
                issues.append(
                    DoctorIssue(
                        "warning",
                        "boost",
                        f"{host} hooks are configured but capture evidence is {capture}. "
                        "Run a harmless task in that host and inspect hook delivery; do not enable CLI filtering.",
                    )
                )
        if not status.diverged_flags:
            return issues
        detail = ", ".join(
            f"{flag} should be {'on' if BOOST_FEATURE_POLICY[flag] else 'off'}"
            for flag in status.diverged_flags
        )
        message = (
            f"Boost feature flags diverge from the declared policy ({detail}). "
            "Run `agentbot boost setup` to reapply it."
        )
        if GRAPH_FEATURE_FLAG in status.diverged_flags:
            message += (
                f" {GRAPH_FEATURE_FLAG} matters most: this pin is what keeps "
                "BoostGraph from installing, so a divergence here is the one "
                "that actually turns it on. Adopting it would need renderer "
                "support first, since it writes marker blocks into managed "
                "CLAUDE.md/AGENTS.md."
            )
        issues.append(DoctorIssue(level="warning", scope="boost", message=message))
        return issues

    @staticmethod
    def _boost_doctor_message(status: BoostStatus) -> str:
        if status.state in {"cli-only", "partial"}:
            return f"{status.message} Run `agentbot boost setup`."
        if status.state == "unsafe-config":
            if status.shadowing_configs:
                # `boost setup` writes the global config, which is not the file
                # that is winning here. Pointing at it would be a dead end.
                return f"{status.message} Remove or correct each repository config."
            return f"{status.message} Run `agentbot boost setup` to restore safe flags."
        if status.state == "stale":
            # `dotfiles full-update` already does this by running agentbot
            # install after the upgrade; name the command for the paths that
            # do not, such as a bare `dotfiles update`.
            return f"{status.message} Run `agentbot boost setup` to rewrite them."
        if status.state == "forbidden":
            return f"{status.message} Run `agentbot boost off` and inspect the reported files."
        return status.message

    def _token_doctor_issues(self) -> list[DoctorIssue]:
        token_file = self.paths.config_home / "github.env"
        if not token_file.exists() and not token_file.is_symlink():
            return []
        if token_file.is_symlink() or not token_file.is_file():
            return [
                DoctorIssue(
                    "warning",
                    "token",
                    f"saved GitHub token path is not a regular file: {token_file}",
                )
            ]
        try:
            mode = stat.S_IMODE(token_file.stat().st_mode)
            content = token_file.read_text(encoding="utf-8")
        except OSError as error:
            return [DoctorIssue("warning", "token", f"saved GitHub token cannot be read: {error}")]
        if mode != 0o600:
            return [
                DoctorIssue(
                    "warning",
                    "token",
                    f"saved GitHub token must have mode 600: {token_file}",
                )
            ]
        lines = content.splitlines(keepends=True)
        if (
            len(lines) != 1
            or not lines[0].endswith("\n")
            or not lines[0].startswith("GITHUB_TOKEN=")
        ):
            return [DoctorIssue("warning", "token", "saved GitHub token has malformed assignment")]
        value = lines[0][len("GITHUB_TOKEN=") : -1]
        if not _github_token_is_valid(value):
            return [DoctorIssue("warning", "token", "saved GitHub token has an invalid value")]
        return []

    @staticmethod
    def _count_global_lock_skills(paths: AgentbotPaths) -> int:
        lock_path = paths.global_skill_lock
        if not lock_path.exists():
            return 0
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return -1
        if not isinstance(data, dict):
            return -1
        skills = data.get("skills")
        if isinstance(skills, (dict, list)):
            return len(skills)
        return 0
