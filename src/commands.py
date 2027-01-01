from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class CommandOption:
    usage: str
    description: str
    default: str


@dataclass(frozen=True)
class CommandSpec:
    name: str
    usage: str
    behavior: Literal["read-only", "mutating"]
    summary: str
    options: tuple[CommandOption, ...]
    effects: str
    examples: tuple[str, ...]
    related: tuple[str, ...]
    parser_commands: tuple[str, ...] = ()


def option(usage: str, description: str, default: str) -> CommandOption:
    return CommandOption(usage, description, default)


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        "status",
        "agentbot status [--json]",
        "read-only",
        "Show installed skills, managed outputs, and diagnostics state.",
        (option("--json", "Emit machine-readable status.", "off"),),
        "Reads skills, locks, links, rendered outputs, and Doctor state.",
        ("agentbot status", "agentbot status --json"),
        ("doctor", "update"),
        ("status",),
    ),
    CommandSpec(
        "install",
        "agentbot install [--components L] [--menu]",
        "mutating",
        "Install skills, synchronize optional integrations and editor surfaces, refresh outputs, run Doctor, and link Agentbot.",
        (
            option(
                "--components L",
                "Comma-separated subset of skills, graphify, boost, vscode, cursor, cli-config.",
                "all",
            ),
            option(
                "--menu",
                "Open the component selector and execution plan first; needs a terminal.",
                "off",
            ),
        ),
        "May install skills, reconcile editor surfaces, and write managed global outputs and the launcher link.",
        (
            "agentbot install",
            "agentbot install --components skills,boost",
            "agentbot install --menu",
        ),
        ("status", "doctor"),
        ("install",),
    ),
    CommandSpec(
        "full",
        "agentbot full",
        "mutating",
        "Install on a first run, then update; on an installed machine, update alone.",
        (),
        "Update is the one converge pass, so an installed machine is not installed again. "
        "Restarts once if the checkout moves forward.",
        # No parser_commands: `full` is sequenced by install.sh rather than
        # being a Python subcommand.
        ("agentbot full",),
        ("install", "update"),
    ),
    CommandSpec(
        "update",
        "agentbot update [--dry-run] [--yes]",
        "mutating",
        "Run the repository-first update transaction.",
        (
            option("--dry-run", "Preview reconciliation and managed-surface changes.", "off"),
            option(
                "--yes", "Pre-approve source-owned additions, removals, and manifest edits.", "off"
            ),
        ),
        "May fast-forward the checkout, reconcile source-owned skills, refresh Graphify, MCP, "
        "registered workspaces, global outputs, and CLI config, and, after Doctor passes, "
        "Boost, VS Code, the Cursor statusline, Codex Remote Control, and a recorded "
        "memory backup.",
        ("agentbot update --dry-run", "agentbot update --yes"),
        ("install", "status"),
        ("update",),
    ),
    CommandSpec(
        "token",
        "agentbot token",
        "mutating",
        "Configure the optional GitHub API token through the private TTY screen.",
        (),
        "Writes only the private Agentbot token file after confirmation.",
        ("agentbot token",),
        ("skills install", "update"),
    ),
    CommandSpec(
        "boot",
        "agentbot boot [SELECTORS] [--profile NAME] [--no-memory] [TARGET]",
        "mutating",
        "Create or preserve Agentbot policy outputs in one target, register it, "
        "and give it project memory.",
        (
            option("--agents | --codex", "Include canonical AGENTS.md.", "always"),
            option("--claude", "Include generated Claude output.", "profile default"),
            option("--cursor", "Include generated Cursor rules.", "profile default"),
            option("--profile NAME", "Select a workspace profile.", "active profile"),
            option(
                "--no-memory",
                "Skip project memory. Otherwise a repository gets it on a schema 3 vault.",
                "memory on",
            ),
            option("TARGET", "Target directory.", "current directory"),
        ),
        "May write selected Agentbot-managed policy outputs, update the private workspace registry, "
        "and register the repository's project memory in the vault (synced).",
        ("agentbot boot", "agentbot boot --cursor /path/to/repo"),
        ("workspace", "workspaces"),
        ("boot",),
    ),
    CommandSpec(
        "workspace",
        "agentbot workspace [--profile NAME] [--targets LIST] [--yes] PATH",
        "mutating",
        "Preview one workspace render; boot is the usual way to apply it with project memory.",
        (
            option("--profile NAME", "Select a workspace profile.", "active profile"),
            option(
                "--targets LIST", "Select agents, claude, or cursor outputs.", "profile defaults"
            ),
            option("--yes", "Apply and register instead of previewing.", "off"),
            option("PATH", "Workspace directory.", "required"),
        ),
        "Preview reads target files; --yes may write managed outputs and update the private registry.",
        ("agentbot workspace /path/to/repo", "agentbot workspace --yes /path/to/repo"),
        ("boot", "workspaces", "resync"),
        ("workspace",),
    ),
    CommandSpec(
        "workspaces",
        "agentbot workspaces [--paths0 | --remove PATH]",
        "mutating",
        "List registered workspaces or stop managing one recorded path.",
        (
            option("--paths0", "Print canonical paths separated by NUL bytes.", "off"),
            option(
                "--remove PATH",
                "Forget one registry record without changing workspace files.",
                "off",
            ),
        ),
        "Listing is read-only; --remove changes only the private registry.",
        ("agentbot workspaces",),
        ("workspace", "resync"),
        ("workspaces",),
    ),
    CommandSpec(
        "resync",
        "agentbot resync [--all | PATH ...] [--yes | --dry-run]",
        "mutating",
        "Preview or refresh registered workspaces and managed global outputs.",
        (
            option("--all", "Select every enabled registered workspace.", "off"),
            option("--yes", "Apply managed changes.", "off"),
            option("--dry-run", "Force preview mode.", "preview"),
            option("PATH ...", "Select explicit registered paths.", "required unless --all"),
        ),
        "Preview reads managed surfaces; --yes may update them.",
        ("agentbot resync --dry-run --all", "agentbot resync --yes --all"),
        ("workspace", "workspaces"),
        ("resync",),
    ),
    CommandSpec(
        "doctor",
        "agentbot doctor",
        "read-only",
        "Validate skills, locks, links, rendered outputs, and configuration.",
        (),
        "Reads local Agentbot-managed state without repairing it.",
        ("agentbot doctor",),
        ("status", "update"),
        ("doctor",),
    ),
    CommandSpec(
        "graphify",
        "agentbot graphify status|setup",
        "mutating",
        "Inspect or repair the optional generic Graphify Agent Skills integration.",
        (
            option("status", "Inspect CLI, skill, and assistant-link state.", "default"),
            option("setup", "Run generic Agent Skills setup and refresh links.", "explicit"),
        ),
        "Status is read-only; setup may write the generic Graphify skill and managed links.",
        ("agentbot graphify status",),
        ("install", "update"),
        ("graphify status", "graphify setup"),
    ),
    CommandSpec(
        "boost",
        "agentbot boost status|setup|off|analyze SUMMARY [--yes]",
        "mutating",
        "Inspect Boost integrations or preview one manual summary analysis.",
        (
            option("status", "Inspect CLI, safety config, and per-host state.", "default"),
            option(
                "setup",
                "Wire Boost for whichever of Claude, Codex, and Cursor are installed.",
                "explicit",
            ),
            option("off", "Remove Boost integration, including leftover host files.", "explicit"),
            option(
                "analyze SUMMARY",
                "Preview a selected summary; --yes uses Codex account quota once.",
                "explicit",
            ),
        ),
        "Status inspects configuration and captures. Setup/off change config/hooks; analyze needs --yes to use quota. Learned output is a proposal.",
        ("agentbot boost status",),
        ("install", "doctor"),
        ("boost status", "boost setup", "boost off", "boost analyze"),
    ),
    CommandSpec(
        "mcp",
        "agentbot mcp catalog|status|profile|plan|setup|off|restore",
        "mutating",
        "Inspect or explicitly manage validated MCP servers for Claude, Codex, Cursor, and Antigravity.",
        (
            option("catalog", "List validated candidates without contacting them.", "read-only"),
            option("status --config-only", "Group client registrations without credential checks.", "offline"),
            option("status [--live]", "Inspect ownership and configuration; live checks are unavailable.", "offline"),
            option("profile NAME", "Compare personal, work or cloud-lab registrations.", "offline"),
            option("--client CLIENT", "Limit the profile to one client and show a preview command when relevant.", "optional"),
            option("plan [--off]", "Preview setup or a persistent exclusion.", "explicit"),
            option("--select ID...", "Choose one or more catalog IDs.", "required"),
            option(
                "--targets CLIENT...", "Choose Claude, Codex, Cursor, or Antigravity.", "required"
            ),
            option("setup|off --yes", "Enable entries or keep them off across updates.", "confirmation required"),
            option(
                "restore ID --yes", "Restore one complete guarded backup.", "confirmation required"
            ),
        ),
        "Reads the catalog and private ownership state; confirmed mutations may update native client configuration and secure backups.",
        (
            "agentbot mcp catalog",
            "agentbot mcp status",
            "agentbot mcp profile personal --client codex",
            "agentbot mcp plan --select github --targets claude codex",
        ),
        ("doctor", "status"),
        (
            "mcp catalog",
            "mcp status",
            "mcp profile",
            "mcp plan",
            "mcp setup",
            "mcp off",
            "mcp restore",
            "mcp serve",
        ),
    ),
    CommandSpec(
        "gitlab-token",
        "agentbot gitlab-token status|set|verify|check|reveal|remove",
        "mutating",
        "Inspect or manage the saved GitLab read_api token the MCP facade reads with.",
        (
            option("status", "Show whether a token is saved, by fingerprint only.", "read-only"),
            option("set", "Save a token read from standard input.", "stdin only"),
            option(
                "verify",
                "Check a token read from standard input without saving it.",
                "stdin only, network",
            ),
            option(
                "check",
                "Ask GitLab whether the saved token is accepted, and for what scopes.",
                "network",
            ),
            option("reveal", "Print the saved token once.", "explicit"),
            option("remove", "Delete the saved token.", "explicit"),
        ),
        "Stores one mode-0600 file outside this repository; the token never appears in an argument vector, a log, or a report.",
        ("agentbot gitlab-token status", "agentbot gitlab-token check"),
        ("mcp status",),
        (
            "gitlab-token status",
            "gitlab-token set",
            "gitlab-token verify",
            "gitlab-token check",
            "gitlab-token reveal",
            "gitlab-token remove",
        ),
    ),
    CommandSpec(
        "atlassian-token",
        "agentbot atlassian-token status|set|check|remove",
        "mutating",
        "Manage saved scoped Jira and Confluence read credentials and Cloud settings.",
        (
            option("status", "Show saved token fingerprints.", "read-only"),
            option("set", "Save Cloud ID, email and both tokens from JSON on stdin.", "explicit"),
            option("check", "Check Jira and Confluence reads without introspecting scopes.", "network"),
            option("remove", "Remove saved Atlassian settings and both tokens.", "explicit"),
        ),
        "Stores private mode-0600 settings outside the repository; tokens do not appear in arguments or reports.",
        ("agentbot atlassian-token status", "agentbot atlassian-token check"),
        ("mcp status",),
        ("atlassian-token status", "atlassian-token set", "atlassian-token check", "atlassian-token remove"),
    ),
    CommandSpec(
        "azure",
        "agentbot azure unlock|lock|status|setup|remove",
        "mutating",
        "Read-only Azure access through a token broker the user starts in their own terminal.",
        (
            option(
                "unlock",
                "Start the broker with Azure access tokens (ARM, optionally Azure DevOps and AKS) from "
                "stdin or hidden prompts; --devops-org limits Azure DevOps to named organizations.",
                "explicit",
            ),
            option("lock", "Stop the broker and forget the token.", "explicit"),
            option("status", "Show whether Azure is unlocked and until when.", "read-only"),
            option("setup", "On a Mac: install or update the service that holds the tokens (administrator).", "explicit"),
            option("remove", "On a Mac: remove that service and its hidden account (administrator).", "explicit"),
        ),
        "Tokens are held only in the broker's memory, never on disk, in arguments or in reports.",
        ("agentbot azure status",),
        ("mcp status",),
        ("azure unlock", "azure lock", "azure status", "azure setup", "azure remove"),
    ),
    CommandSpec(
        "memory",
        "agentbot memory setup|project|sync|conflict|status|validate|search|show|brief|propose|review|approve|reject|due|hook|backup|restore",
        "mutating",
        "The private memory vault: setup, sync, project memory, core proposals, and recall.",
        (
            option(
                "sync",
                "Sync now; --status shows mode, pending, and conflicts; --mode auto|manual and "
                "--interval SECONDS set how writes push and how often reads fetch.",
                "auto, 300s",
            ),
            option(
                "conflict [ACTION]",
                "list open conflicts; show OP (both versions); resolve OP --keep mine|theirs. "
                "Core conflicts are for the human.",
                "list",
            ),
            option(
                "project [ACTION]",
                "status (default) shows how this repo resolves; add --kind K --title T, "
                "edit PATH, context, move PATH NEW, delete PATH, retire PATH, forget --yes write this "
                "project's memory without approval (bodies via --stdin or "
                "--from-file); register, attach PROJECT, link URL PROJECT --yes manage identity; "
                "maintain reports what the project needs; promote PATH proposes it for core.",
                "status",
            ),
            option(
                "setup",
                "Show this machine's vault, or choose one: --path PATH, --clone URL --dest PATH, "
                "--new PATH [--remote URL]; --remove forgets it (the vault is untouched). "
                "Preview first; --yes applies.",
                "shows",
            ),
            option(
                "status", "Show vault path, schema, Git state, and validation totals.", "read-only"
            ),
            option(
                "validate",
                "Check every vault file; findings name paths and rules only.",
                "read-only",
            ),
            option(
                "search [QUERY]",
                "Accepted records within scope, quota-balanced, with provenance and excerpts; "
                "without QUERY, record headers only, newest first (the index; 30 by default). "
                "--type, --tag, --limit N (8, max 100), --history.",
                "read-only",
            ),
            option("show PATH", "One accepted record's provenance and bounded body.", "read-only"),
            option(
                "brief [--tokens N]",
                "A disposable session brief within a hard token ceiling.",
                "800, max 1200",
            ),
            option(
                "backup",
                "Preview, then with --yes build a verified local mirror and manifest at "
                "--destination PATH. "
                "Committed history only. The destination is recorded, and every update "
                "refreshes it; without --destination the recorded one is used.",
                "preview",
            ),
            option(
                "restore --source",
                "Preview, then with --yes clone BACKUP into a new --destination with no remote.",
                "preview",
            ),
            option(
                "--project SLUG",
                "Add this project's records. Without it, only global and shared records.",
                "none",
            ),
            option(
                "--cross-project",
                "Add every project's records, one per project before any repeats.",
                "off",
            ),
            option(
                "propose",
                "Propose one core record under proposals/core/ from --from-file PATH or "
                "--stdin; needs --type, --title, --scope, and optional --project, --tag, "
                "--supersedes ID.",
                "commits and syncs",
            ),
            option("review [PATH]", "List open proposals, or show one with its text.", "read-only"),
            option(
                "approve PATH [--yes]",
                "Preview, then with --yes move one proposal into core; a superseding proposal "
                "marks its targets superseded. Human-only: --yes needs a terminal and the "
                "typed short code.",
                "preview",
            ),
            option(
                "reject PATH [--yes]",
                "Preview, then with --yes remove a proposal without installing it. Human-only, "
                "like approve.",
                "preview",
            ),
            option(
                "due [--limit N]",
                "List accepted records whose review date arrived or whose validity ended (UTC).",
                "read-only; 20, max 100",
            ),
            option(
                "hook [ACTION] [--yes]",
                "Show, install, or remove the owned pre-commit and pre-push vault scan.",
                "status; preview",
            ),
            option("--json", "Emit machine-readable output.", "off"),
            option(
                "--acknowledge-warning",
                "validate only: accept one warning rule ID for this run; blocking rules cannot "
                "be acknowledged.",
                "none",
            ),
        ),
        "Every vault write (project writes, propose, approve, reject, register) is "
        "committed and synced; hook --yes writes only Agentbot-marked hooks; backup and "
        "restore --yes write only their destination. "
        "Session adapters prepare context/reminders and private content-free receipts; they do not prove model use or save facts. "
        "Exit 2 means no vault is configured.",
        ("agentbot memory status", "agentbot memory validate", "agentbot memory review"),
        ("status", "doctor"),
        (
            "memory setup",
            "memory sync",
            "memory conflict list",
            "memory conflict show",
            "memory conflict resolve",
            "memory project status",
            "memory project add",
            "memory project edit",
            "memory project context",
            "memory project move",
            "memory project delete",
            "memory project retire",
            "memory project promote",
            "memory project maintain",
            "memory project forget",
            "memory project register",
            "memory project attach",
            "memory project link",
            "memory status",
            "memory validate",
            "memory search",
            "memory show",
            "memory brief",
            "memory propose",
            "memory capture",
            "memory serve",
            "memory session recall",
            "memory session checkpoint",
            "memory session hook",
            "memory session configure",
            "memory capture-queue status",
            "memory capture-queue drain",
            "memory capture-queue discard",
            "memory review",
            "memory approve",
            "memory reject",
            "memory due",
            "memory hook",
            "memory backup",
            "memory restore",
        ),
    ),
    CommandSpec(
        "copy",
        "agentbot copy TARGET [FILE] [--dedent] [--preview]",
        "mutating",
        "Copy Markdown as rich HTML, source text or an Excel table.",
        (
            option(
                "TARGET",
                "jira, confluence, teams, outlook, word, html, plain, markdown, gitlab, bitbucket, obsidian, chat or excel",
                "required",
            ),
            option("FILE", "UTF-8 source file or - for stdin.", "stdin"),
            option("--dedent", "Remove common leading indentation.", "off"),
            option("--preview", "Print rendered output without copying.", "off"),
        ),
        "Replaces the Windows or Mac clipboard unless previewing. Never posts the content.",
        ("agentbot copy jira comment.md", "agentbot copy confluence page.md --preview"),
        ("help",),
        ("copy",),
    ),
    CommandSpec(
        "cli-config",
        "agentbot cli-config status|apply",
        "mutating",
        "Merge the declared Claude, Codex, Cursor, and Antigravity CLI configuration keys.",
        (
            option("status", "Preview what a run would change. Writes nothing.", "default"),
            option(
                "apply", "Merge the declared keys, rolling back if any target fails.", "explicit"
            ),
        ),
        "Status is read-only; apply merges owned keys into each CLI config after backing it up.",
        ("agentbot cli-config status", "agentbot cli-config apply"),
        ("doctor", "status"),
        ("cli-config status", "cli-config apply"),
    ),
    CommandSpec(
        "setup-review",
        "agentbot setup-review [--cli claude|codex|cursor|agy] [--scope NAME] [--yes]",
        "mutating",
        "Have an agent CLI review the setup and file the report in Dotfiles.",
        (
            option(
                "--cli NAME",
                "Agent CLI to run: claude, codex or cursor. agy is blocked pending read-only isolation.",
                "last used, else ask",
            ),
            option(
                "--scope NAME",
                "full, or one of dotfiles, agentbot, shared, skills; cli-config checks "
                "only the declared cli/ keys.",
                "full",
            ),
            option("--yes", "Skip the confirmation of the chosen CLI.", "ask at a terminal"),
            option("--timeout MINUTES", "Stop the review after this long.", "45"),
            option("--source-budget N", "Most external pages the review may read.", "40"),
        ),
        "Fetches and fast-forwards the installed checkouts, runs the CLI read-only, and "
        "commits reviews/review_<stamp>_<scope>.md to Dotfiles' development branch "
        "from a temporary worktree; a copy stays under ~/.config/agentbot/setup-reviews.",
        (
            "agentbot setup-review",
            "agentbot setup-review --cli codex --scope dotfiles --yes",
        ),
        ("cli-config", "skills"),
        ("setup-review",),
    ),
    CommandSpec(
        "cursor",
        "agentbot cursor status|statusline",
        "mutating",
        "Inspect or install the managed Cursor CLI statusline.",
        (
            option("status", "Report the Cursor statusline state. Read-only.", "default"),
            option(
                "statusline", "Install the managed statusline and point Cursor at it.", "explicit"
            ),
        ),
        "Status is read-only; statusline writes ~/.cursor/statusline-command.sh and the statusLine block in cli-config.json.",
        ("agentbot cursor status", "agentbot cursor statusline"),
        ("doctor", "status"),
        ("cursor status", "cursor statusline"),
    ),
    CommandSpec(
        "vscode",
        "agentbot vscode status|seed|apply",
        "mutating",
        "Reconcile the selected VS Code extensions and settings for each host.",
        (
            option("status", "Preview what a run would change. Writes nothing.", "default"),
            option("seed", "Record the currently installed extensions in vscode.yaml.", "explicit"),
            option(
                "apply", "Install missing extensions and merge owned settings keys.", "explicit"
            ),
        ),
        "Status is read-only; apply installs extensions and merges owned settings after backing files up.",
        ("agentbot vscode status", "agentbot vscode seed", "agentbot vscode apply"),
        ("doctor", "status"),
        ("vscode status", "vscode seed", "vscode apply"),
    ),
    CommandSpec(
        "help",
        "agentbot help [COMMAND]",
        "read-only",
        "Show the command index or one command's complete reference.",
        (option("COMMAND", "Select one command.", "all commands"),),
        "Prints local metadata and performs no external action.",
        ("agentbot help", "agentbot help workspace"),
        (),
        ("help",),
    ),
    CommandSpec(
        "skills install",
        "agentbot skills install",
        "mutating",
        "Install enabled upstream skills from skills.sources.yaml.",
        (),
        "May update the global skill store, lock, and managed assistant links.",
        ("agentbot skills install",),
        ("skills update", "skills prune", "skills doctor"),
        ("skills install",),
    ),
    CommandSpec(
        "skills update",
        "agentbot skills update [--yes --plan-sha256 REVIEW_ID]",
        "mutating",
        "Preview source revisions, then apply the exact reviewed plan.",
        (
            option("--yes", "Apply the reviewed plan.", "preview only"),
            option("--plan-sha256 REVIEW_ID", "Require the exact preview ID before apply.", "none"),
        ),
        "Preview clones sources into temporary directories; apply updates managed skills and links.",
        ("agentbot skills update", "agentbot skills update --yes --plan-sha256 REVIEW_ID"),
        ("update", "skills restore", "skills prune", "skills list"),
        ("skills update",),
    ),
    CommandSpec(
        "skills restore",
        "agentbot skills restore [--previous] [--yes]",
        "mutating",
        "Preview or restore exact reviewed source revisions from the global lock.",
        (
            option("--previous", "Select the prior reviewed source selection.", "current pins"),
            option("--yes", "Install pinned revisions and refresh managed links.", "preview only"),
        ),
        "Apply clones pinned commits; it does not remove manual skills.",
        ("agentbot skills restore", "agentbot skills restore --previous --yes"),
        ("skills update", "skills doctor"),
        ("skills restore",),
    ),
    CommandSpec(
        "skills list",
        "agentbot skills list",
        "read-only",
        "List installed global skills.",
        (),
        "Reads the global skill store.",
        ("agentbot skills list",),
        ("skills install", "skills prune", "skills doctor"),
        ("skills list",),
    ),
    CommandSpec(
        "skills doctor",
        "agentbot skills doctor",
        "read-only",
        "Validate skill sources and tooling prerequisites.",
        (),
        "Reads the manifest, lock, installed store, and tool availability.",
        ("agentbot skills doctor",),
        ("doctor", "skills install", "skills prune"),
        ("skills doctor",),
    ),
    CommandSpec(
        "skills prune",
        "agentbot skills prune [SKILL ...] [--yes] [--include-manual] [--candidates0]",
        "mutating",
        "Preview or remove installed skills no active manifest source wants.",
        (
            option(
                "SKILL ...",
                "Select exact prune candidate names.",
                "all non-manual candidates",
            ),
            option("--yes", "Apply the planned removals.", "off"),
            option(
                "--include-manual",
                "Also remove user-placed skills that have no lock entry.",
                "off",
            ),
            option(
                "--candidates0",
                "Print candidate name, reason, and detail as NUL-separated fields.",
                "off",
            ),
        ),
        "Without --yes it only reads state; with --yes it removes only the selected candidates, or every default candidate when no names are given.",
        (
            "agentbot skills prune",
            "agentbot skills prune gitlab-ci terraform --yes",
        ),
        ("skills doctor", "skills update", "skills list"),
        ("skills prune",),
    ),
    CommandSpec(
        "skills remove-manual",
        "agentbot skills remove-manual [SKILL ...] [--yes] [--names0]",
        "mutating",
        "List, preview, or selectively remove user-placed global skills.",
        (
            option(
                "SKILL ...", "Select exact manual skill names.", "all in preview; none on apply"
            ),
            option("--yes", "Permanently remove the selected skills.", "off"),
            option("--names0", "Print eligible names separated by NUL bytes.", "off"),
        ),
        "Without --yes it only reads state; with --yes it removes only selected manual skills and Agentbot-owned links.",
        (
            "agentbot skills remove-manual",
            "agentbot skills remove-manual gpt-taste mermaid --yes",
        ),
        ("skills prune", "skills install", "skills doctor"),
        ("skills remove-manual",),
    ),
    CommandSpec(
        "global",
        "agentbot global",
        "mutating",
        "Render managed global Codex and Claude outputs.",
        (),
        "Writes Agentbot-managed global outputs from canonical sources.",
        ("agentbot global",),
        ("status", "doctor"),
        ("global",),
    ),
)


def command_by_name(name: str) -> CommandSpec:
    normalized = " ".join(name.strip().split())
    for command in COMMANDS:
        if normalized == command.name:
            return command
    raise KeyError(name)
