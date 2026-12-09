# Agentbot technical documentation

This directory documents the current Agentbot implementation. The root README
is the operator entrypoint; these pages describe ownership, lifecycle, and
maintenance contracts.

Canonical policy templates live in `base/` and `global/`, the skill-source
manifest is `skills.sources.yaml`, and private workspace state lives under
`${XDG_CONFIG_HOME:-$HOME/.config}/agentbot`.

| Document | Purpose |
|---|---|
| [Architecture](architecture.md) | Runtime boundaries, code layout, design decisions and scope |
| [Skills and integrations](skills.md) | Source manifest, locks, reconciliation, Graphify, and Boost |
| [Workspaces and rendering](workspaces-and-rendering.md) | Policy ownership, generated surfaces, and registration |
| [Lifecycle and updates](lifecycle-and-updates.md) | Install, update, recovery, and transaction behavior |
| [VS Code](vscode.md) | Selected extensions and owned settings, per host |
| [Cursor statusline](cursor-statusline.md) | The managed Cursor CLI statusline |
| [Agent CLI configuration](cli-config.md) | Declared Claude, Codex, Cursor, and Antigravity config keys |
| [Atlassian read MCP](atlassian-read.md) | Scoped Jira and Confluence tokens, fixed read tools, and setup |
| [Azure read MCP](azure-read.md) | The token broker; fixed Azure and Azure DevOps reads, AKS cluster reads (off by default); the remaining risk |
| [Setup review](setup-review.md) | The recurring agent-run review, filed in Dotfiles' `reviews/` |
| [Validation](validation.md) | Complete and focused validation commands |

How every surface in this repository is laid out — headings, tables, colour,
rollups, prompts — is one contract shared with Dotfiles:
[`docs/presentation.md`](https://github.com/PamuduW/dotfiles-shared/blob/main/docs/presentation.md)
in dotfiles-shared.

Completed implementation plans are kept in [archive/](archive/2026-10-15-atlassian-read-plan.md).
They preserve release evidence and validation limits; current product pages
and source govern operation. A review of all four agent CLI settings and
Agentbot's apply behavior is active workspace TODO work, not yet completed.
