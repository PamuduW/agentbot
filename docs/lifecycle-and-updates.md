# Lifecycle and updates

## Install

Install validates the repository, installs enabled curated skills, refreshes
Graphify and Boost when their Dotfiles-owned CLIs exist, reconciles the editor
and CLI surfaces, renders managed global outputs, runs Doctor, and creates the
user launcher link. Installation does not copy the checkout.

### Selecting components

Six parts of an install are optional and can be narrowed:

| Key | Covers |
|---|---|
| `skills` | the sources named in `skills.sources.yaml` |
| `graphify` | the Graphify Agent Skills integration |
| `boost` | Boost for Claude, Codex, and Cursor |
| `vscode` | selected extensions and owned settings, per host |
| `cursor` | the managed Cursor CLI statusline |
| `cli-config` | the declared Claude, Codex, Cursor, and Antigravity configuration keys |

```bash
agentbot install                                  # every component
agentbot install --components skills,boost        # a subset
agentbot install --menu                           # choose in a selector first
```

Managed outputs, Doctor, and the launcher link are not selectable: they are the
baseline every install leaves behind, and an install that skipped them would
report on a state it had not established.

`--menu` opens the three screens the menu's **Install Agentbot** entry drives —
the component selector, the execution plan, then the run. It needs a controlling
terminal. The Dotfiles bootstrap asks for it by name so its install step gets
that sequence rather than the whole Agentbot menu, and uses a plain `install`
only when no one is watching.

### Order of the screens

The repository gate runs **before** the selector, not inside the install that
follows it: a pull moves the checkout and restarts the run, which would throw a
selection away. `AGENTBOT_INSTALL_GATE_ONLY=1` is the seam — it stops `install`
immediately after the gate.

The gate covers **every repository this checkout depends on, in one pass**. The
shared library goes first, because Agentbot loads its terminal stack, token
storage and repository machinery from
[`dotfiles-shared`](https://github.com/PamuduW/dotfiles-shared); this
repository follows. Only the checkouts present are gated, so Agentbot installed
on its own is gated on two. Whichever repository stops is the one reported.

The install plan reports what each selected component will do against local
state and asks once, in the same shortcut format the Dotfiles execution plan
uses:

| Key | Meaning |
|---|---|
| `c` | confirm and run |
| `e` | edit — back to the selector |
| `q` | back to the menu |

Dotfiles' fourth key, `x confirm_forced`, is deliberately absent. Forcing means
bypassing "this is already present" checks, and an Agentbot install has none to
bypass: skills reconcile from the lock every time and the integrations set up
idempotently. A key that did what `c` does would be a lie about having a choice.

With no terminal to ask, the plan is printed and the run proceeds — an
unattended caller already chose by invoking the install, and waiting for an
answer nobody can give would hang it.

### While it runs

Each stage announces itself with a `[STEP]` line and closes with `[OK]`,
`[SKIP]`, or `[WARN]`. The markers are coloured where they are printed, so they
look the same from a terminal, through a pipe, and inside
`dotfiles full-update`. The run closes with a summary table, its rollup, and a
timing block naming the slowest components.

## Lifecycle update

During an update with verified checkouts, Agentbot can skip an individual
Skills CLI installation for an explicit global selection shared by Cursor,
Codex and Claude. The source revision, selection, receipts, prepared files,
installed files and both client links must agree. A missing link takes the
normal repair path. Local edits still get overwrite protection. Wildcards
and exclusions still use the full installer.

The progress display times editor checks, remote control, the memory backup
and vault checks separately. Both backup clones use Git pack transfer to
reduce loose file operations on mounted drives. Each refresh still verifies
object integrity, compares refs and validates a trial restore before switching
generations.

Run `agentbot memory due` to see record scope, title, review dates and path.
Use `agentbot memory due --json` for full identifiers. A review reminder is
independent of whether the backup succeeded.

The lifecycle builds a read-only plan before it writes. The plan covers skill
source reconciliation, optional integrations, registered workspaces, and
global outputs. Apply verifies that planned inputs have not changed, confirms
source-owned deltas once, and uses the shared rollback boundary for managed
surfaces.

Inside that transaction the update reconciles skills, refreshes Graphify, MCP,
registered workspaces and CLI configuration. Graphify is reinstalled only when
its skill is missing, its version differs from the CLI's, or an assistant link
conflicts; a ready integration
is reported as up to date and left alone. If Boost is selected and its CLI
is installed, it migrates the global Boost safety configuration before Doctor.
This includes explicit telemetry/upload/auto-update controls and reviewed flags;
the config file is included in rollback. Older machines therefore do not fail
Doctor before their safety settings can be migrated. No agent login or installed
Codex/Cursor CLI is required for this configuration step. Missing Boost and
explicitly deselected Boost are left untouched. The update then runs Doctor as
a silent gate: an error rolls the managed update back. Only after that gate does it
refresh the editor and shell integrations (Boost, VS Code, the Cursor
statusline, Codex Remote Control), the recorded memory backup, and the memory
vault's commit and push checks, which it installs when absent or outdated and
never writes over a hook Agentbot does not own; each reports its own row and
none of them can fail the update.

The update prints a four-column report — component, installed, available,
action — confirms, applies, and then prints the same four columns with a
result. Timing comes last.

Use `agentbot update --dry-run` before an interactive update. `agentbot full`
runs install and update together.

## Repository update gate

Repository maintenance validates the expected origin, inspects local changes,
fetches, and classifies the checkout as current, ahead, behind, or diverged. A
clean confirmed behind checkout advances with a fast-forward-only pull.

Replacing dirty, ahead, or diverged state requires explicit authorization.
Before replacement, Agentbot preserves tracked and untracked changes in a
stash and local commits on a timestamped `recovery/agentbot-*` branch. It
verifies those backups before reset. It does not run `git clean`, delete
recovery data, commit, push, or force-push.

When an update changes the checkout, the old process exits with status 2 so a
caller can restart from the new code. `agentbot full` restarts itself by
`exec`-ing `install.sh`, which is the only thing that loads a script a pull has
replaced — it used to loop over its own in-memory functions, which were the
pre-pull ones. The restart count rides across the replacement so the budget of
one survives it. Detached HEAD, missing upstream,
declined recovery, failed fetch, or failed backup stops downstream work.

`dotfiles full-update` is the system-maintenance orchestrator. It can authorize
the documented repository recovery, restart Agentbot after a self-update, and
run the non-interactive lifecycle update.

Only `dotfiles full-update` and the bootstrap reach the complete end state
(Review 2, answer 2, 2026-10-08). Agentbot's own entries are deliberately
partial: **Install** sets up the selected components and the baseline, without
the workspace refresh or backup that the update pass does, and **Update** runs
that pass without any Dotfiles work or the full update's closing Doctors.

`agentbot update --components L` narrows the update pass the way `install
--components` narrows an install: the listed components are configured, and
the rest are inspected and reported, never configured. Managed outputs,
workspaces, Codex Remote Control, the memory backup, the vault checks and Doctor are the baseline
and always run. The bootstrap uses this so the update after a narrowed install
does not set up what the operator deselected (Review 2, answer 1).

## Contracts a calling run may set

These are for a caller sequencing Agentbot inside a longer run — `dotfiles
full-update` and `bootstrap.sh` are the only ones today. Unset, each leaves
behaviour exactly as it is.

| Variable | Effect |
|---|---|
| `AGENTBOT_INSTALL_CONFIRM=yes` | pre-approve the install the caller already asked about |
| `AGENTBOT_INSTALL_GATE_ONLY=1` | run the repository gate and stop |
| `AGENTBOT_INSTALL_SELECTION_FILE=PATH` | a successful `install` (menu or `--components`) writes the chosen component keys there, one per line, so the caller can pass them to `update --components` |
| `AGENTBOT_QUIET=1` | drop the `[info]` lines meant for someone running Agentbot directly |
| `AGENTBOT_TIMING_FILE=PATH` | `agentbot full` appends one `<stage> <seconds>` line per stage, so a caller can report its own sections instead of timing the whole command as one |
| `REPO_UPDATE_CALLER_RESTARTS=1` | the caller restarts the run itself, so the repository gate must not tell the operator to run setup again |

`agentbot install --menu` exits **4** when the operator backs out of the
selector. Nothing was installed and nothing is broken, which a caller has to be
able to tell apart from a completed install. A moved checkout still outranks it:
exit 2 means restart.
