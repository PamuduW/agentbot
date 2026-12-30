# Architecture

Agentbot has one Python lifecycle backend with thin Bash entrypoints.

```text
install.sh / bin/agentbot
        |
        v
src/cli.py ---- src/commands.py
     |          |
     v          v
src/lifecycle.py  src/mcp_service.py
   |       |       |-- strict catalog + private ownership state
 skills  render    |-- native client renderers
 workspace services|-- transactional reconciliation + restore
   |               |
   +--------- diagnostics + reports
```

## Main boundaries

- `install.sh` handles bootstrap prerequisites, repository maintenance, private
  token scope, and dispatch into the Python CLI. The repository gate is the
  first thing `install` does; `AGENTBOT_INSTALL_GATE_ONLY=1` stops it right
  after, which is how the component selector asks about the repository before
  anything is selected rather than after.
- `scripts/lib/program_path.sh` adds `~/bin`, `~/.local/bin` and the default
  Node.js to the end of `PATH`, so Agentbot finds the same programs when an app
  starts it as it does from a terminal.
- `bin/agentbot` resolves `AGENTBOT_HOME` and provides the installed launcher.
- `src/commands.py` is the command metadata authority used by help and the TUI.
- `src/cli.py` parses commands, composes services, and owns exit policy.
- `src/lifecycle.py` coordinates install, update, workspace, and resync flows.
  `SELECTABLE_COMPONENTS` names the six parts of an install a selector may
  narrow; `PLATFORM_COMPONENTS` is the editor and CLI subset of them.
- `src/install_plan.py` builds the plan shown between the selector and the run.
  It reads local state only -- a plan that reached the network would make the
  screen before the install as slow as the install.
- `src/platform_surfaces.py` reduces VS Code, the Cursor statusline, and CLI
  configuration to one status row each. The same rows answer `status` and the
  install summary, which is what folding the former Platform submenu into those
  two surfaces means in practice.
- `src/ui/install_log.py` owns the `[STEP]`/`[OK]` progress vocabulary and the
  timing block. Markers are coloured where they are printed rather than by a
  relay in the menu, so they look the same from a terminal, through a pipe, and
  inside `dotfiles full-update`.
- `src/diagnostics.py` produces the shared Status and Doctor snapshot.
- `src/command_runner.py` captures subprocess results and masks inherited
  environment values whose names end in credential fields such as `TOKEN`,
  `API_KEY`, `PASSWORD` or `SECRET`. Explicit environments mask all nontrivial
  values. Captured stdout, stderr and formatted diagnostics share that redaction.
- `src/setup_review.py` runs `agentbot setup-review`: it resolves the chosen
  agent CLI from its Dotfiles location, syncs the installed checkouts, fills
  the versioned prompts in `review/`, runs the CLI read-only, and files the
  cleaned report in Dotfiles' `reviews/` from a temporary worktree
  ([Setup review](setup-review.md)).
- `src/mcp_service.py` is the only public MCP business-logic entrypoint. It
  loads the strict catalog and private ownership state, delegates native
  rendering to `src/mcp_render.py`, and delegates whole-operation planning,
  backup, rollback, and restore to `src/mcp_reconcile.py`. CLI and menu paths
  call this same service. Updates restore missing owned entries at their
  recorded destinations, while changed entries or destinations remain conflicts;
  a destination in a home folder that is not on this machine is not one.
  Missing credential references are setup warnings; invalid saved credentials
  remain errors. Admitted remote knowledge overlays run through
  `src/mcp_filter.py`, which refuses descriptor drift before exposing its exact
  allowlist, and again whenever it reopens a lost connection; starting has the
  contract's time limit; a contract names either a fixed HTTPS origin or a fixed local
  command (Terraform Registry), and a catalog entry's `requires_executable`
  keeps it out of selection until that binary exists. An `opt_in` entry
  (AKS cluster reads) is eligible but never registered by install or update,
  only by an explicit `agentbot mcp setup --select`. GitLab uses `src/gitlab_read_mcp.py` over
  `src/gitlab_read_client.py`: the MCP surface maps to typed, bounded REST
  `GET` routes only and contains no generic request or mutation primitive.
  Atlassian Cloud follows the same local facade pattern in
  `src/atlassian_read_mcp.py` and `src/atlassian_read_client.py`, with ten fixed
  Jira/Confluence reads and separate scoped tokens on the fixed API gateway.
  `src/atlassian_token.py` owns private saved settings; the Token Config menu,
  `atlassian-token` CLI, MCP startup and status use that store.
  See [Atlassian read MCP](atlassian-read.md) for setup and verification limits.
- The memory vault (workspace ADR-0009) is its own set of modules, each with
  one job; `src/cli.py` composes them behind `agentbot memory`:
  - `src/memory.py` finds the vault, reads its schema 3 marker, and validates
    every record (front matter, links, secret scan, project registry).
  - `src/memory_sync.py` is the only writer: one operation at a time per clone
    (a lock under `.git/agentbot-memory/`), journaled before any file changes,
    staged in a private index, validated as the exact tree to commit, then
    fetched, replayed on the remote tip, and pushed; a clash is preserved as a
    conflict, never overwritten.
  - `src/memory_autosync.py` runs that sync after every write and before reads
    (fetch interval), and resolves conflicts from the repository that owns them.
  - `src/memory_projects.py` maps a repository to its project by origin;
    `src/memory_project_writes.py` holds the project-tier writes and their
    limits; `src/memory_proposals.py` the core proposals a person approves.
  - `src/memory_retrieve.py` answers `search`, `show`, `brief`, and the index
    straight from the files, within token budgets.
  - `src/memory_setup.py`, `src/memory_hook.py`, `src/memory_backup.py`, and
    `src/memory_obsidian.py` own setup, the vault's own Git hooks, the verified
    local backup, and the per-machine Obsidian settings.
- `scripts/lib/tui.sh` and `scripts/menus/` are presentation adapters.
- `src/ui/menu.py` draws menu frames and `src/ui/menu_select.py` runs the
  selection loop. Presentation is Python wherever an interpreter exists; the Dotfiles menu stack cannot follow, because it draws before that
  machine has an interpreter, but this repository is not installed until
  `python3` and PyYAML exist, so its menus can.

  `agentbot_menu_run` in `scripts/lib/tui.sh` is the seam: it describes the menu
  as `name\x1fvalue` lines, Python draws and reads it, and the chosen key comes
  back. One process per menu display, not one per keystroke. Dispatch stays in
  Bash. Shared code that runs a menu takes it from `MENU_SIMPLE_RUNNER`, which
  defaults to the Bash `menu_simple_run` so the dotfiles-shared `tui/` stays
  language-neutral and Dotfiles keeps its Bash loop.

  Without `python3`, or if the Python side fails (exit 3, as opposed to exit 1
  for a cancelled menu), the shared Bash loop answers instead.

  `src/ui/menus.py` holds the menus whose entries are fixed -- main, libraries,
  workspaces, Graphify Lib -- and builds the derived ones: the Command
  Lib lists whatever `src/commands.py` declares, so a new command appears in the
  menu with nothing else edited, and the Graphify reference menus come from
  `src/ui/graphify_lib.py`, which is where those commands are written down. `agentbot_menu_run <name>` runs one by name
  with nothing built in Bash. Menus whose entries are computed at
  runtime still fill `MENU_SIMPLE_*` and call `agentbot_menu_run` with no name.
  Dispatch stays in Bash either way, and `tests/test_menu_definitions.sh` holds
  the halves together: every key has a branch and every branch has a key.

  `src/ui/checkbox.py` is the second menu shape -- a list where every row is on
  or off, with a status column and paging -- and `agentbot_checkbox_run` runs it
  the way `agentbot_menu_run` runs the simple one, through the same MENU_CB_*
  globals `menu_checkbox_run` uses. Install's component selector and Prune
  Skills both go through it.

  The Bash loop still answers in two cases: no `python3`, and a caller using the
  `MENU_CB_TOGGLE_FN` hooks, which are Bash functions a loop in another process
  cannot call. Neither Agentbot checkbox uses them; the Dotfiles component
  selector does.

  Three suites hold it: `tests/test_menu_parity.sh` compares frames byte for
  byte at every cursor position, width and palette and compares the key decoder
  against `menu_read_key`; `tests/test_menu_select.py` drives real sessions
  through a pty; `tests/test_menu_runner.sh` covers the handover, including the
  no-`python3` fallback for a caller-built menu. A *named* menu has no such
  fallback -- its definition lives on the Python side, and every action behind
  it runs the Python CLI, so a machine that cannot run one cannot run the
  other.

## Authored and generated data

Authored sources include `skills.sources.yaml`, `mcp/catalog.json`,
`base/AGENTS.md`, `base/CLAUDE.md`, `global/AGENTS.md`, and `agentos.yaml`. Global assistant
files, workspace compatibility files, skill links, and the Claude statusline
are derived outputs. Edit an authored source and use the documented Agentbot
flow to refresh its outputs.

Local mutable state is outside the checkout under
`${XDG_CONFIG_HOME:-$HOME/.config}/agentbot` and `~/.agents/`. MCP ownership is
recorded in private `mcp.json`; secure operation snapshots live under
`backups/mcp/`. The catalog contains eligibility and credential-reference
metadata, but no selection or secret value. Ineligible candidates such as the
unadmitted GitHub and GitLab entries cannot be rendered.

## Cross-repository ownership

Dotfiles installs and updates the Graphify and Boost executables. Agentbot
configures their supported assistant surfaces. This prevents an integration
refresh from replacing an executable and a binary update from rewriting
Agentbot-managed policy.

## Design decisions

**`update` clones every source twice, on purpose.** The plan clones each
enabled skill source to report what would change; the apply clones again to
verify that upstream still matches the plan before it installs. Both passes run
concurrently, about 8 to 10 seconds each over twelve sources. Carrying the
plan's checkouts into the apply would save the second pass but change the
contract: the apply would install a revision that moved during the operator's
confirmation, silently, instead of aborting loudly. Reconsider only if the
source count passes about forty, `update` starts running unattended in a loop,
or a target machine is on a genuinely slow connection.

## Out of scope

- Automatic Git staging, commits, pushes, resets or destructive cleanup.
- Arbitrary profile-selected output paths.
- Token values or secrets in repository files or workspace state.
- Always-on services, vector databases or home-server control planes.
