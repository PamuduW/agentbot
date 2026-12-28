"""Self-contained installations for selected upstream skills with external references."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from .atomic_io import write_text_atomic
from .skill_catalog import skill_name_from_file
from .skill_native import adapt_native_routing, adapt_native_skill
from .skills_sources import SkillSourceEntry

_SUPPORT: dict[str, dict[str, tuple[str, ...]]] = {
    "Akindu23/my-agent-skills": dict.fromkeys(
        ("council", "council-code-review", "implement-plan", "best-practices-research"), ()
    ),
    "obra/superpowers": {
        "subagent-driven-development": (),
        "executing-plans": (
            "../using-superpowers/references/codex-tools.md",
            "../using-superpowers/references/gemini-tools.md",
        ),
        "using-git-worktrees": (),
        "writing-skills": (
            "../using-superpowers/references/codex-tools.md",
            "../using-superpowers/references/gemini-tools.md",
        ),
    },
    "anmolnagpal/devops-skills": dict.fromkeys(
        ("github-actions", "owasp"), ("../../_docs/REVIEW-REPORT.md",)
    ),
    "ShaishavMaisuria/research-paper-lifecycle-skills": {"verify-citations": ()},
    "gitlab.com/gitlab-org/ci-cd/gitlab-ci-skill": {"gitlab-ci-skill": ()},
    "chaseai-yt/claudex-loop": {"claudex-loop": ()},
    "nykooi1/vibe-wise": {"reset": ()},
    "jeffallan/claude-skills": {"devops-engineer": ()},
    "tt-a1i/archify": {"archify": ()},
    "microsoft/playwright-cli": {"playwright-cli": ()},
}


_SCRIPT_EDITS = {
    ("gitlab.com/gitlab-org/ci-cd/gitlab-ci-skill", "gitlab-ci-skill"): (
        "scripts/verify.sh",
        'if ! glci show -f "$FILE"; then\n      exit $?\n    fi',
        'glci show -f "$FILE" || exit $?',
    ),
    ("chaseai-yt/claudex-loop", "claudex-loop"): (
        "scripts/runner.py",
        '        if review:\n            for name in mcp_off:',
        '        if review:\n            args += ["-c", "features.hooks=false"]\n            for name in mcp_off:',
    ),
    ("nykooi1/vibe-wise", "reset"): (
        "reset.py",
        'sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hooks"))',
        'sys.path.insert(0, str(Path(__file__).resolve().parent / "references"))',
    ),
}

_SDD_FINISH = """When the final whole-branch review is clean and its fixes are merged,
delete this plan's workspace (`rm -rf <workspace>`) — the git history is
the record now. Sibling directories belong to other plans; leave them
alone."""
_INLINE_FINISH = """When the final review is clean and its fixes are committed, delete this
plan's workspace directory — the git history is the record now. Sibling
directories belong to other plans; leave them alone."""
_KEEP_WORKSPACE = """Retain the workspace by default. Cleanup needs explicit task authorization.
Remove only known task-created scratch files; never recursively delete a
pre-existing workspace, follow workspace symlinks, or delete user-owned content."""
_SDD_OWNS = '''owns() {
  if [ -e "$1/plan-path" ]; then
    [ "$(cat "$1/plan-path")" = "$plan_id" ]
  else
    mkdir -p "$1"
    printf '%s\\n' "$plan_id" > "$1/plan-path"
  fi
}'''
_SDD_LEGACY = """# plan's parent-directory name, then a counter. A workspace with no marker
# predates the marker scheme and is adopted for the current plan so in-flight
# workspaces keep resolving — which means the first collision on such a
# legacy workspace adopts instead of detecting; acceptable, marker-less
# workspaces age out as plans finish."""
_SAFE_SDD_OWNS = '''owns() {
  if [ -e "$1" ] || [ -L "$1" ]; then
    [ -d "$1" ] && [ ! -L "$1" ] && [ -f "$1/plan-path" ] \\
      && [ ! -L "$1/plan-path" ] && [ "$(cat "$1/plan-path")" = "$plan_id" ]
  else
    mkdir "$1" || exit 2
    printf '%s\\n' "$plan_id" > "$1/plan-path" || exit 2
  fi
}'''
_SDD_WORKSPACE_CHANGED = "subagent-driven-development safety support changed: scripts/sdd-workspace; review its packaging"
_SDD_STORAGE = '''base="$root/.superpowers/sdd"
if [ -L "$root/.superpowers" ] || [ -L "$base" ] || [ -L "$base/.gitignore" ]; then
  echo "Refusing linked SDD workspace storage" >&2
  exit 2
fi'''
_SDD_71_LEGACY = """# plan's parent-directory name, then a counter up to 100. Each candidate is
# claimed lock-free by staging a populated .plan-path.<pid> file and atomically
# linking it to plan-path (falling back to noclobber creation on filesystems
# without hardlinks). A workspace with no marker
# predates the marker scheme and is adopted for the current plan so in-flight
# workspaces keep resolving — which means the first collision on such a
# legacy workspace adopts instead of detecting; acceptable, marker-less
# workspaces age out as plans finish."""
_SDD_71_CLAIM = '''# True when the workspace at $1 is (or becomes) this plan's: an existing
# marker must name this plan; a missing marker means a new workspace or a
# pre-marker legacy one, and either way the plan claims it atomically by
# staging a populated marker file and linking it into place.
claim_candidate() {
  local cand=$1
  if [ -e "$cand" ] && [ ! -d "$cand" ]; then
    return 1
  fi
  mkdir -p "$cand" 2>/dev/null || return 1
  if [ -f "$cand/plan-path" ]; then
    [ "$(cat "$cand/plan-path")" = "$plan_id" ] && { dir=$cand; return 0; }
    return 1
  fi
'''
_SAFE_SDD_71_CLAIM = '''# Reuse this plan's marked workspace or create a fresh candidate.
claim_candidate() {
  local cand=$1
  if ! mkdir "$cand" 2>/dev/null; then
    owns_candidate "$cand" || return 1
    dir=$cand
    return 0
  fi
'''
_SDD_71_MARKER_CHECK = '[ -f "$cand/plan-path" ] && [ "$(cat "$cand/plan-path")" = "$plan_id" ]'
_SDD_71_OWNERSHIP = '''owns_candidate() {
  [ -d "$1" ] && [ ! -L "$1" ] && [ -f "$1/plan-path" ] \\
    && [ ! -L "$1/plan-path" ] && [ "$(cat "$1/plan-path")" = "$plan_id" ]
}'''


def _adapt_sdd_workspace(script: str) -> str:
    edits: tuple[tuple[str, str], ...]
    if "claim_candidate() {" in script:
        if script.count(_SDD_71_MARKER_CHECK) != 4:
            raise ValueError(_SDD_WORKSPACE_CHANGED)
        script = script.replace(_SDD_71_MARKER_CHECK, 'owns_candidate "$cand"')
        edits = (
            (_SDD_71_LEGACY,
             "# plan's parent-directory name, then a counter up to 100. Unmarked existing\n"
             "# directories and symlinks are skipped."),
            (_SDD_71_CLAIM, _SAFE_SDD_71_CLAIM),
            ("find_claimed() {", _SDD_71_OWNERSHIP + "\n\nfind_claimed() {"),
        )
    else:
        edits = (
            (_SDD_STORAGE, _SDD_STORAGE + '\nmkdir -p "$base" || exit 2'),
            (_SDD_LEGACY, "# plan's parent-directory name, then a counter. Unmarked existing\n"
             "# directories and symlinks are preserved and never claimed by a plan."),
            ("# marker must name this plan; a missing marker means a new workspace or a\n"
             "# pre-marker legacy one, and either way the plan claims it by writing one.",
             "# marker must name this plan. Only a newly created directory gets a marker;\n"
             "# existing unmarked directories are never adopted."),
            (_SDD_OWNS, _SAFE_SDD_OWNS),
        )
    for old, new in edits:
        if script.count(old) != 1:
            raise ValueError(_SDD_WORKSPACE_CHANGED)
        script = script.replace(old, new)
    return script


_ARCHIFY_LEGACY_RULE = (
    "to the global rules file of the current agent (such as `~/.claude/CLAUDE.md`, "
    "`~/.codex/AGENTS.md` or `~/.config/devin/AGENTS.md`) and name the file; "
    "deleting the line turns it off.",
    "to the canonical user-authored rules source for the current agent and name "
    "that source. Inspect ownership first: never edit a generated instruction "
    "adapter directly. In an Agentbot-managed setup, edit the canonical source "
    "and use its documented renderer. If the canonical source or write "
    "authorization is unavailable, report the pending preference without changing "
    "instructions. Removing the preference from its canonical source turns it off.",
)

_ARCHIFY_OFFER_RULE = (
    (
        "- Only when the user asks to switch modes, write or replace one `[archify explainer: "
        "<mode>]` line in the current agent's global rules file (such as `~/.codex/AGENTS.md`, "
        "`~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file. Use `[archify "
        "explainer: on-demand]` for “关闭 explainer 提示” or “only make pages when I ask”, `[archify "
        "explainer: proactive]` for “以后复杂问答默认自动生成” or “auto-make explainer pages for complex "
        "answers”, and `[archify explainer: always-on]` for “always make a page”. Deleting the "
        "line restores `offer`. Never switch to `proactive` or `always-on` unasked."
    ),
    (
        "- Only when the user asks to switch modes, write or replace one `[archify explainer: "
        "<mode>]` line in the canonical user-authored rules source for the current agent and "
        "name that source. Inspect ownership first: never edit a generated instruction adapter "
        "directly. In an Agentbot-managed setup, edit the canonical source and use its "
        "documented renderer. If the canonical source or write authorization is unavailable, "
        "report the pending preference without changing instructions. Use `[archify explainer: "
        "on-demand]` for “关闭 explainer 提示” or “only make pages when I ask”, `[archify explainer: "
        "proactive]` for “以后复杂问答默认自动生成” or “auto-make explainer pages for complex answers”, and "
        "`[archify explainer: always-on]` for “always make a page”. Deleting the line restores "
        "`offer`. Never switch to `proactive` or `always-on` unasked."
    ),
)

_ARCHIFY_REFERENCED_EDITS = (
    ("SKILL.md", "  Change global rules only on user request.",
     "  Change persistent rules only on user request, through the canonical user-authored rules\n"
     "  source and its documented renderer. Never edit a generated instruction adapter directly."),
    ("SKILL.md", "  Remote preview needs permission. Publish with `pr attach` only on explicit authorization\n"
     "  or under the user's opted-in `proactive` policy.",
     "  Remote preview needs permission. Publish with `pr attach` only on explicit authorization\n"
     "  for this task."),
    ("references/explainer-authoring.md",
     "Only when asked to switch modes, write or replace one line in the current agent's global rules file\n"
     "(such as `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file.\n"
     "Deleting the line restores `offer`. Never switch to automatic pages unasked.",
     "Only when asked to switch modes, write or replace one line in the canonical user-authored rules\n"
     "source for the current agent and name that source. Inspect ownership first: never edit a generated\n"
     "instruction adapter directly. In an Agentbot-managed setup, edit the canonical source and use its\n"
     "documented renderer. If the canonical source or write authorization is unavailable, report the\n"
     "pending preference without changing instructions. Deleting the line restores `offer`. Never switch\n"
     "to automatic pages unasked."),
    ("references/pr-review.md",
     "- `proactive` — only the user's opt-in authorizes automatic attachment for\n"
     "  material PRs. Repository rules alone cannot enable it.",
     "- `proactive` — a preference may guide an offer, but attaching to a forge always\n"
     "  requires explicit user authorization for this task."),
)

_FILE_EDITS = {
    ("obra/superpowers", "subagent-driven-development"): (
        ("scripts/sdd-workspace", 'base="$root/.superpowers/sdd"', _SDD_STORAGE),
        ("references/final-review.md", _SDD_FINISH, _KEEP_WORKSPACE),
    ),
    ("obra/superpowers", "executing-plans"): (
        ("SKILL.md", _INLINE_FINISH, _KEEP_WORKSPACE),
    ),
    ("jeffallan/claude-skills", "devops-engineer"): (
        ("references/platform-engineering.md", "# create-service.sh - Golden path for new services\n",
         "# create-service.sh - Golden path for new services\nset -euo pipefail\n"),
        ("references/platform-engineering.md", "SERVICE=$1\nLANG=$2", '''SERVICE=${1:?service name required}
SERVICE_LANGUAGE=${2:?template language required}
case "$SERVICE" in
  ''|*[!a-zA-Z0-9_-]*) echo "Invalid service name" >&2; exit 2 ;;
esac'''),
        ("references/platform-engineering.md",
         'gh repo create "org/$SERVICE" --template "org/template-$LANG"',
         '# Create org/$SERVICE from org/template-$SERVICE_LANGUAGE separately,\n'
         '# only after explicit authorization to create that remote repository.'),
        ("references/platform-engineering.md", 'git clone "git@github.com:org/$SERVICE.git"\ncd "$SERVICE"',
         'git clone -- "git@github.com:org/$SERVICE.git" "$SERVICE" || exit $?\n'
         'cd -- "$SERVICE" || exit $?'),
        ("references/platform-engineering.md", "# Setup CI/CD\ncat > .github/workflows/ci.yml", '''# Preserve existing template configuration for review.
for file in .github/workflows/ci.yml terraform/main.tf; do
  if [[ -e "$file" || -L "$file" ]]; then
    echo "Existing configuration needs review: $file" >&2
    exit 2
  fi
done
mkdir -p .github/workflows terraform
# Setup CI/CD
cat > .github/workflows/ci.yml'''),
        ("references/platform-engineering.md",
         'git add . && git commit -m "Golden path init" && git push',
         '# Review the diff. Stage only intended files; commit and push each need\n'
         '# explicit authorization for this task.'),
        ("references/platform-engineering.md", 'echo "✓ Service created! Merge to main to deploy."',
         'echo "Local $SERVICE ($SERVICE_LANGUAGE) service files prepared for review."'),
    ),
    ("tt-a1i/archify", "archify"): (
        ("SKILL.md",
         "- To change the mode, only when the user asks (“只在我要求时做页面”, “always make a page”), write or replace "
         "one `[archify explainer: <mode>]` line in the current agent's global rules file (such as "
         "`~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file, for "
         "example `[archify explainer: on-demand] Make Archify explainer pages only when I ask for one.`; "
         "deleting the line restores `proactive`. Never switch to `always-on` unasked.",
         "- To change the mode, only when the user asks (“只在我要求时做页面”, “always make a page”), write or replace "
         "one `[archify explainer: <mode>]` line in the canonical user-authored rules source for the current "
         "agent and name that source. Inspect ownership first: never edit a generated instruction adapter "
         "directly. In an Agentbot-managed setup, edit the canonical source and use its documented renderer. "
         "If the canonical source or write authorization is unavailable, report the pending preference without "
         "changing instructions. For example, use `[archify explainer: on-demand] Make Archify explainer pages "
         "only when I ask for one.`; deleting the line restores `proactive`. Never switch to `always-on` "
         "unasked."),
    ),
}


_PLAYWRIGHT_GLOBAL_INSTALL = """When local version is available, use `npx playwright cli` in all commands. Otherwise, install `playwright-cli` as a global command:

```bash
npm install -g @playwright/cli@latest
```"""
_PLAYWRIGHT_OWNED_INSTALL = """When local version is available, use `npx --no-install playwright cli` in all commands. Otherwise, stop and tell the user that `playwright-cli` is unavailable. On a Dotfiles machine it comes from the optional Playwright CLI component (`dotfiles menu`), which owns the command and its updates. Never install it with `npm install -g`.

Close only the sessions you opened, by name (`playwright-cli -s=NAME close`). `close-all` and `kill-all` also end other agents' and the user's sessions; use them only when the user asks."""


_WRITING_RULE = """This applies to NEW skills AND EDITS to existing skills.

Write skill before testing? Delete it. Start over.
Edit skill without testing? Same violation.

**No exceptions:**
- Not for "simple additions"
- Not for "just adding a section"
- Not for "documentation updates"
- Don't keep untested changes as "reference"
- Don't "adapt" while running tests
- Delete means delete
"""


def _preserve_operator_authority(name: str, text: str) -> str:
    if name == "writing-skills":
        if "Delete means delete" in text:
            if text.count(_WRITING_RULE) != 1:
                raise ValueError("writing-skills safety instructions changed; review its packaging")
            text = text.replace(_WRITING_RULE, """Apply test-first work to new skills and edits to existing skills.

Existing skills and user-owned edits must be preserved. If tests were missed,
add a behavior test around the existing content, observe the failure, then
make the smallest correction. Set aside only drafts written in the current
task; never delete existing user work to restart the process. Destructive
actions require task-specific authorization.
""")
        text = text.replace(
            "Commit skill to git and push to your fork (if configured)",
            "Commit or push only with explicit authorization for this task",
        )
    elif name == "using-git-worktrees":
        checks = (
            "git check-ignore -q .worktrees 2>/dev/null || git check-ignore -q worktrees 2>/dev/null",
            'git check-ignore -q "<project-local-worktree-dir>/"',
        )
        if sum(text.count(check) for check in checks) != 1:
            raise ValueError("using-git-worktrees ignore check changed; review its packaging")
        check = next(check for check in checks if check in text)
        text = text.replace(check, '# Set LOCATION to the exact directory selected above.\n'
                            'git check-ignore -q -- "${LOCATION:?Set LOCATION to the selected worktree directory}"')
        rules = (
            "**If NOT ignored:** Add to .gitignore, commit the change, then proceed.",
            "**If NOT ignored (exit 1):** Add to `.gitignore`, commit the change, then proceed.",
        )
        rule_count = sum(text.count(rule) for rule in rules)
        if rule_count > 1 or (rule_count == 0 and (
            check == checks[1] or "Add to .gitignore" in text or "Add to `.gitignore`" in text
        )):
            raise ValueError("using-git-worktrees safety instructions changed; review its packaging")
        for rule in rules:
            text = text.replace(rule, """**If NOT ignored:** Prefer an authorized external worktree directory. If a
repository-local directory is required, use a local Git exclude or an in-scope
.gitignore edit. Preserve existing content. Commit only with explicit task
authorization; creating a worktree does not grant commit authorization.""")
        text = text.replace(
            "| Directory not ignored | Add to .gitignore + commit |",
            "| Directory not ignored | Use external storage or local exclusion; commit needs authorization |",
        )
    elif name in ("executing-plans", "subagent-driven-development"):
        instruction = "Final review clean: delete this plan's workspace"
        if text.count(instruction) != 3:
            raise ValueError(f"{name} cleanup instructions changed; review its packaging")
        text = text.replace(instruction, "Final review clean: retain the workspace")
    return text


def _owned_playwright_install(_name: str, text: str) -> str:
    if text.count(_PLAYWRIGHT_GLOBAL_INSTALL) != 1:
        raise ValueError("playwright-cli installation instructions changed; review its packaging")
    text = text.replace(_PLAYWRIGHT_GLOBAL_INSTALL, _PLAYWRIGHT_OWNED_INSTALL)
    # The upstream grant also pre-approves an unpinned `npx playwright` fetch.
    return re.sub(r"(?m)^(allowed-tools:.*?) Bash\(npx playwright:\*\)", r"\1", text, count=1)


_TEXT_ADAPTERS = {
    "obra/superpowers": _preserve_operator_authority,
    "microsoft/playwright-cli": _owned_playwright_install,
}


_MODEL_INVOCATION_FLAG = re.compile(r"(?m)^disable-model-invocation:[ \t]*true[ \t]*\n")


def _allow_model_invocation(name: str, text: str) -> str:
    frontmatter = re.match(r"\A---\n.*?\n---\n", text, re.DOTALL)
    if frontmatter is None:
        raise ValueError(f"{name} front matter changed; review its packaging")
    header, count = _MODEL_INVOCATION_FLAG.subn("", frontmatter.group(0))
    if count > 1 or "disable-model-invocation" in header:
        raise ValueError(f"{name} invocation setting changed; review its packaging")
    return header + text[frontmatter.end():]


def _apply_file_edits(
    repo: str, name: str, checkout: Path, skill_dir: Path, target: Path, text: str, inputs: dict[str, str],
) -> str:
    contents: dict[str, str] = {}
    edits = _FILE_EDITS.get((repo, name), ())
    if (repo, name) == ("tt-a1i/archify", "archify"):
        _, old, new = edits[0]
        matches = [rule for rule in ((old, new), _ARCHIFY_LEGACY_RULE, _ARCHIFY_OFFER_RULE) if rule[0] in text]
        relocated = _ARCHIFY_REFERENCED_EDITS[0][1] in text
        if relocated and not matches:
            edits = _ARCHIFY_REFERENCED_EDITS
        elif len(matches) == 1 and not relocated:
            edits = (("SKILL.md", *matches[0]),)
        else:
            raise ValueError("archify safety support changed: SKILL.md; review its packaging")
    for relative, old, new in edits:
        support = skill_dir / relative
        if relative not in contents:
            if not support.is_file() or support.is_symlink():
                raise ValueError(f"missing or unsafe skill support: {relative}")
            contents[relative] = text if relative == "SKILL.md" else support.read_text(encoding="utf-8")
            inputs[str(support.relative_to(checkout))] = sha256(support.read_bytes()).hexdigest()
        if contents[relative].count(old) != 1:
            raise ValueError(f"{name} safety support changed: {relative}; review its packaging")
        contents[relative] = contents[relative].replace(old, new)
    for relative, content in contents.items():
        if relative == "SKILL.md":
            text = content
        else:
            if relative == "scripts/sdd-workspace":
                content = _adapt_sdd_workspace(content)
            write_text_atomic(target / relative, content)
    return text


def _prepare_skill(
    source: SkillSourceEntry, checkout: Path, original: Path, target: Path, revision: str | None,
) -> None:
    name = skill_name_from_file(original)
    text = original.read_text(encoding="utf-8")
    reference_text = text
    inputs = {str(original.relative_to(checkout)): sha256(original.read_bytes()).hexdigest()}
    for reference in _SUPPORT.get(source.repo or "", {}).get(name, ()):
        directory_reference = f"`{Path(reference).parent.as_posix()}/`"
        if reference not in reference_text and directory_reference not in reference_text:
            continue
        support = (original.parent / reference).resolve()
        if not support.is_relative_to(checkout.resolve()) or not support.is_file():
            raise ValueError(f"missing or unsafe skill support file: {reference}")
        destination = target / "references" / support.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(support, destination)
        text = text.replace(reference, f"references/{support.name}")
        text = text.replace(directory_reference, "`references/`")
        inputs[str(support.relative_to(checkout.resolve()))] = sha256(support.read_bytes()).hexdigest()
    if name == "verify-citations":
        text = re.sub(
            r"\n## Memory\n.*?(?=\n## |\Z)",
            "\n## State\n\nThis verifier is stateless. Report findings in the requested output; "
            "retain no lessons or author profile between runs.\n",
            text, flags=re.DOTALL,
        )
        if any(name in text for name in (".paper-memory", "paper-profile", "reflect-and-improve")):
            raise ValueError("citation verifier memory instructions changed; review its packaging")
    adapt = _TEXT_ADAPTERS.get(source.repo or "")
    if adapt:
        text = adapt(name, text)
    if source.repo == "Akindu23/my-agent-skills" and name in _SUPPORT[source.repo]:
        text = adapt_native_skill(name, text)
        if name == "council":
            support = original.parent / "references/task-workflow.md"
            if support.is_symlink() or not support.is_file():
                raise ValueError("council routing missing or unsafe; review its packaging")
            inputs[str(support.relative_to(checkout))] = sha256(support.read_bytes()).hexdigest()
            write_text_atomic(
                target / "references/task-workflow.md",
                adapt_native_routing(support.read_text(encoding="utf-8")),
            )
    if source.repo == "nykooi1/vibe-wise" and name == "reset":
        support = (original.parent / "../../hooks/session_start.py").resolve()
        if not support.is_relative_to(checkout.resolve()) or not support.is_file():
            raise ValueError("missing or unsafe reset support file: hooks/session_start.py")
        destination = target / "references/session_start.py"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(support, destination)
        inputs[str(support.relative_to(checkout.resolve()))] = sha256(support.read_bytes()).hexdigest()
    edit = _SCRIPT_EDITS.get((source.repo or "", name))
    if edit is not None:
        relative, old, new = edit
        support = original.parent / relative
        if not support.is_file() or support.is_symlink():
            raise ValueError(f"missing or unsafe skill script: {relative}")
        script = support.read_text(encoding="utf-8")
        already_fixed = name == "gitlab-ci-skill" and script.count(old) == 0 and script.count(new) == 1
        if not already_fixed and (
            script.count(old) != 1 or (name == "gitlab-ci-skill" and script.count(new) != 0)
        ):
            raise ValueError(f"{name} safety script changed; review its packaging")
        write_text_atomic(target / relative, script.replace(old, new))
        inputs[str(support.relative_to(checkout))] = sha256(support.read_bytes()).hexdigest()
    text = _apply_file_edits(source.repo or "", name, checkout, original.parent, target, text, inputs)
    text = _allow_model_invocation(name, text) if name in source.model_invocable else text
    write_text_atomic(target / "SKILL.md", text)
    write_text_atomic(
        target / ".agentbot-packaging.json",
        json.dumps({"version": 3, "upstream": source.repo, "revision": revision, "inputs": inputs}, indent=2) + "\n",
    )


@contextmanager
def prepared_checkout(
    source: SkillSourceEntry, checkout: Path, revision: str | None,
) -> Iterator[Path]:
    recipes = _SUPPORT.get(source.repo or "", {})
    targets: dict[str, Path] = {}
    for path in sorted(checkout.rglob("SKILL.md"), key=lambda p: (len(p.parts), str(p))):
        name = skill_name_from_file(path)
        selected = source.skills == ["*"] or name in source.skills
        if (name in recipes or name in source.model_invocable) and selected and not source.excludes(name):
            targets.setdefault(name, path)
    if not targets:
        yield checkout
        return
    with tempfile.TemporaryDirectory(prefix="agentbot-packaged-skills-") as temporary:
        prepared = Path(temporary)
        # Copy all source content so the CLI's discovery and exclusion rules
        # stay identical. Never modify the verified upstream checkout.
        for path in checkout.rglob("*"):
            if ".git" not in path.relative_to(checkout).parts and path.is_symlink():
                if not path.resolve().is_relative_to(checkout.resolve()):
                    raise ValueError(f"skill source contains an external symlink: {path.name}")
        shutil.copytree(checkout, prepared, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
        for directory in (prepared, *(path for path in prepared.rglob("*") if path.is_dir())):
            directory.chmod(directory.stat().st_mode | 0o700)
        for original in targets.values():
            target = prepared / original.parent.relative_to(checkout)
            _prepare_skill(source, checkout, original, target, revision)
        yield prepared
