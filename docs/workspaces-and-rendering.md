# Workspaces and rendering

## Policy sources

`base/AGENTS.md` is the canonical repository scaffold. `base/CLAUDE.md` is its
Claude compatibility template. `global/AGENTS.md` is the sole authored
machine-wide baseline.

Agentbot-generated repository policy is delimited by:

```text
<!-- BEGIN AGENTBOT MANAGED BASELINE -->
...
<!-- END AGENTBOT MANAGED BASELINE -->
```

Resync replaces only that managed block and preserves project-owned content.
An existing unmarked `AGENTS.md` whose prefix differs from the template is
treated as custom and left untouched.

## Workspace surfaces

Every managed workspace has `AGENTS.md`. Claude and Cursor are optional
compatibility targets selected by the workspace profile. Codex and `agents`
refer to the canonical `AGENTS.md`; Agentbot does not create a separate Codex
policy file. Cursor receives a pointer rule instead of a duplicate policy copy.

`agentbot boot PATH` previews or applies one workspace render and registers a
successful apply. `agentbot resync` refreshes registered workspaces; so does every update. A
registered folder that no longer exists is skipped, never a failure, and stays
registered until you remove it (`agentbot workspaces --remove PATH`, or the
Workspaces menu). Both flows
preview unless `--yes` authorizes writes. Removing a registry record never
deletes workspace files.

When a schema 3 memory vault is configured and the target is a Git
repository, a successful `boot` also registers it for project memory, the same
as `agentbot memory project register`, and syncs that registration. The report
gains a `Project memory` row: `applied` for a new project, `ok` when the
repository already has one, `skipped` without a vault, on an older schema, or
outside a repository, and `conflict` on a registry collision. Memory never
changes boot's exit code. `--no-memory` skips the step.

Relative paths -- including `boot`'s current-directory default -- resolve
against the directory the command was invoked from, not the Agentbot checkout.
`boot` renders the active profile's `default_targets` unless a selector flag
overrides them.

## Global outputs

Global Codex and Claude policy adapters, Claude skill links, and the managed
Claude statusline are rendered from canonical sources. Use install, update, or
the relevant resync/setup flow to reconcile them.

On a fresh machine, Boost can create `~/.codex/AGENTS.md` containing only
`@BOOST.md` before Agentbot renders its baseline. Agentbot replaces that exact
stub with the generated baseline and embeds the canonical Boost awareness
when `BOOST.md` is a regular file. Codex loads the policy as part of `AGENTS.md`;
it does not need to expand an `@BOOST.md` reference. The renderer uses Agentbot
source rather than copying potentially stale instructions from the awareness
file. Removing the file removes the embedded awareness on the next render.
`boost init --codex` appends `@BOOST.md` to the file again on every run, so
Boost setup removes that line from an Agentbot-generated `~/.codex/AGENTS.md`
afterwards; otherwise each update would rewrite the file. Symlink targets are not adopted. This also repairs existing stubs through
`agentbot global` or resync. Files with custom instructions remain untouched, including files
that combine a Boost import with user rules. Doctor warns if the active Codex
policy still contains only the Boost import.

Antigravity (`agy`) gets two global outputs once it is installed (the
`~/.local/bin/agy` binary, or an existing `~/.gemini/antigravity-cli/` or
`~/.gemini/config/`): the merged baseline at `~/.gemini/config/AGENTS.md`,
and one entry in `~/.gemini/config/skills.json` that points at the shared
`~/.agents/skills` store, so it needs no per-skill links. Other entries and
keys in `skills.json` are kept; an unreadable file or a symlink is reported
and left alone. Nothing is written to `~/.gemini/GEMINI.md`, which the Gemini
CLI also reads. Repository policy reaches Antigravity through each
repository's `AGENTS.md`, so there is no `antigravity` workspace target.

Cursor has no global output. Its user-level rules live only in its settings
screen, and neither the editor nor the Cursor CLI reads a user-level rules
file from disk; both read a repository's `.cursor/rules`, `AGENTS.md`, and
`CLAUDE.md`. Cursor therefore gets Agentbot policy per repository, from
`agentbot boot` (its `cursor` target). To carry the machine policy into
repositories that are not booted, paste `global/AGENTS.md` into Cursor's
User Rules by hand.
