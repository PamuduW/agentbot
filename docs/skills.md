# Skills and integrations

## Curated sources

`skills.sources.yaml` is the canonical list of enabled repositories and skill
selections. Sources can select named skills or `skills: all`; an `exclude` list
removes unwanted upstream folders. A `model_invocable` list names installed
skills whose upstream sets `disable-model-invocation: true` but which agents
should pick up on their own: packaging removes exactly that front-matter line
and stops for review if the setting takes any other form. Claude's
`skillOverrides` value `on` does not override the flag (checked with Claude
Code 2.1.339 on 2026-12-08), so the file itself has to change. GitHub uses `owner/repo`; explicit
`github.com/` and `gitlab.com/` prefixes are supported.

An optional `revision` pins a source to a full 40-character Git commit SHA.
Installs, update previews and applies, and setup reviews all use that commit.
If the commit is unavailable, Agentbot reports a source failure. Sources
without a pin follow the upstream default branch.

Agentbot clones each source before invoking the Skills CLI. A planned update
records the repository, manifest, global lock, and remote revisions, then
checks those inputs again before apply. A source failure makes the operation
fail even if other sources installed successfully.

For a skills-only update, run `agentbot skills update` to preview source
revisions and the review ID. Apply that exact preview with
`agentbot skills update --yes --plan-sha256 <review-id>`. Apply runs the same
transaction as a full update (reconcile, then the install as its validation
step), so a skill moving between sources is handed over. It rechecks the
manifest, lock, source revisions, and discovered source inventory before it
installs anything. If any changed, preview again. Preview clones into temporary directories and does not change installed
skills or the lock.

The transaction snapshots the global lock, installed skill store and managed
Claude/Codex skill directories even when no skill names change. A failed
installation restores earlier source updates and their lock entries.

## Lock ownership

Global `-g` installations are pinned in `~/.agents/.skill-lock.json`. The
repository `skills-lock.json` is a project-install stub. The formats and scopes
are different; do not copy the global lock into the project lock.

The global lock is the authority for curated machine installations. The
project stub remains empty until this repository intentionally adopts
project-local skill restoration.

Agentbot records each installed skill's source commit and content hash in the
global lock. Its `agentbotSources` section records each source's revision,
resolved installed names, and exclusions. `agentbotPreviousSources` keeps one
prior reviewed selection per changed source. A legacy lock without source
commits remains readable, but exact restore is unavailable until a reviewed
install or update records those commits.

`agentbot skills restore` previews the pinned revisions. Add `--yes` to
clone those exact commits and reinstall only the recorded curated selections.
Use `skills restore --previous` to preview the prior reviewed selection, then
add `--yes` to apply it. Sources without a previous snapshot keep their current
pin. Only one prior selection per source is retained.
It leaves manually installed skills alone and refreshes managed assistant
links. If a pin is missing, malformed, no longer available upstream, or does
not match the manifest's source repository, restore fails without substituting
the latest revision. Neither update nor restore stages, commits, or pushes a
repository.

## Reconciliation and removal

`skills prune` classifies candidates as `excluded`, `orphaned`, `stale-pin`,
`manual`, or `modified`. It previews by default and requires `--yes` to write.
Manual and modified skills are preserved unless explicitly named. `skills remove-manual` accepts exact
names and never treats an empty selection as permission to remove everything.
Agentbot-protected Graphify output is not a manual-removal candidate.

Every install and update also applies two of those decisions without a
separate prune: a skill a source `exclude`s is removed when the lock pins it to
that source, and so is a skill the lock pins to a manifest source set to
`enabled: false`. The Skills CLI installs every skill a `skills: all` source
publishes, so the install pins each excluded skill it can prove it put there
(the whole folder is byte-identical to the source's, not just `SKILL.md`, and
the folder was not already on disk before the install ran) for that removal; a
copy with any changed or added file is the user's and stays. A skill pinned to a repository the manifest never names is
left alone, because the user installed it, and so is an unpinned directory that
only shares an excluded name: nothing shows Agentbot installed it, so it is a
`manual` candidate, removed only by name.

### Install receipts

A customised skill belongs to the user (Review 2, answer 3, 2026-10-08). The
lock's `skillFolderHash`, recorded at install, is the receipt:

- Prune never removes an excluded or orphaned skill whose files no longer match
  its receipt. It is classified `modified` and removed only by name.
- Reconciliation applies the same receipt check to upstream removals. Locally
  changed skills, their links and receipts are preserved and reported. The
  upstream selection can be removed from the manifest without deleting the
  customised copy. Use an exact-name prune decision to remove it.
- Install refuses a source that would overwrite, with different files, a skill
  folder that has no lock entry or no longer matches its receipt. The source
  fails before the Skills CLI runs, naming the folders to move or rename.
- An identical folder is not a conflict, and an unchanged managed skill updates
  as before. A pin recorded without a hash predates receipts and cannot show a
  change, so it is treated as unchanged.

## Adapted skills

The curated council, council-code-review, implement-plan and
best-practices-research skills receive a native workflow adaptation. It
discovers actual tool fields, uses available child slots, preserves explicit
model-routing requirements and supports the active structured question
interface. It does not treat absent
permission controls or usage fields as enforced capabilities. The four review
specialists run in bounded batches. Baseline repairs stay uncommitted unless
the task authorizes a commit. Known wording changes stop preparation for review.
The original routing reference hash remains in the preparation receipt.

Agentbot also prepares a few selected upstream skills in temporary copies
before installation. `writing-skills` and `executing-plans` receive their Codex
and Gemini support references inside the installed skill. Directory references
point to that local copy; the sibling meta-policy remains excluded. Missing
referenced files stop installation. `writing-skills` preserves existing user
work when tests were missed.
`using-git-worktrees` uses external storage or local exclusions unless a commit
was explicitly authorized. Its ignore check requires the selected directory;
an ignored directory that was not selected cannot satisfy that check.
The GitLab verification helper propagates failed
lint status. Packaging accepts the known original helper with that fix applied
or the reviewed upstream form that already preserves the failure status;
missing or duplicate patch targets still stop preparation.
Claudex Codex review commands disable native hooks.
Known safety-script changes upstream stop preparation for review.
The selected VibeWise `reset` bundles the pinned source's state-directory
helper inside its own references and imports that local copy, so preview and
confirmed reset work without installing the upstream Claude plugin.
Superpowers plan workspaces reject linked storage and leave existing unmarked
directories unclaimed. Their completion guidance retains scratch work unless
cleanup was explicitly authorized; existing user content is never recursively
deleted as part of finishing a plan.
The DevOps golden-path example stops after failed clone or directory changes,
preserves existing configuration, and prepares local files without creating a
remote repository, staging changes, committing, or pushing. Those actions need
separate task authorization. Archify preference guidance edits the canonical
rules source through its renderer instead of a generated instruction adapter.
Its adaptation accepts both the previously reviewed instructions and Archify
3.3's mode-setting instructions, preserving each version's mode behavior.
Unknown, duplicate or mixed instruction targets stop preparation for review.
`github-actions` and `owasp` each receive their report-format reference. Their links point inside the installed skill. The excluded sibling
policy entrypoints remain unselected.

The selected `verify-citations` keeps its verification scripts but runs
statelessly: it does not read or create paper-memory files or retain author
lessons. Missing required support files or changed memory instructions stop
preparation before the Skills CLI runs.

Each prepared skill includes `.agentbot-packaging.json`, recording its upstream
repository, source revision, packaging version and input-file SHA-256 hashes.
The install receipt covers the prepared content. The original checkout stays
unchanged, and exact-revision restore applies the same preparation rules.
The rules live in `src/skill_packaging.py`; review them when those upstream
files change. Root-level and nested skill layouts are supported, and supporting
script hashes are included in the packaging provenance. The first-party source
selects its four skills by name, so new upstream skills require a manifest decision.

A source may publish adaptations of another source's skills, listed in an
`adaptations.yaml` at its root with the upstream repository, the skill's path
there, the commit the adaptation was made from, and that path's Git tree hash
at that commit. Every applied update (not a dry run or a declined plan)
compares the recorded hash with the same path in the upstream source's
verified clone and records the result in
`~/.config/agentbot/skill-adaptations.json`; the update table and
`agentbot status` show it as "Adapted skills", for example
`brainstorming: superpowers changed since bb92a77`. A change elsewhere in the
upstream repository does not count. The check only reports: redoing an
adaptation is a manual edit in the adapting source (`agentbot_skills` keeps the
steps in `adaptations/README.md`), and the upstream must itself be a managed
source.

## Pipeline triage

The first-party `pipeline-triage` skill explains a GitLab pipeline, job or
merge request link, or a pasted CI log. It proposes fixes in chat only.
GitLab links need the approved GitLab reader. The bundled offline classifier
checks the HTTPS origin against `GITLAB_MCP_ORIGIN` (default GitLab.com).
For self-managed instances the classifier and reader must agree on the
origin. A pasted log can be analysed without a connector.

Release the skill and its `scripts/classify_link.py` on the source default
branch before releasing the manifest. After a managed update, verify the
skill in fresh Claude and Cursor sessions without workspace skill links.
Try a synthetic pasted log before testing approved links. A successful
install alone does not verify invocation or access to GitLab.

## Ticket brief

Give `ticket-brief` a Jira key such as `DEMO-42`, a full Jira issue link
or a Confluence page. It uses the [Atlassian reader](atlassian-read.md)
to answer in chat. Ask for linked research to include relevant GitLab
evidence. The skill identifies inaccessible dependencies and conflicting
requirements without posting comments or editing files.

The bundled `scripts/resolve_target.py` accepts one key on standard input.
For a URL, supply the independently verified Atlassian hostname as its
only argument. It runs offline. A short page link needs the full URL or
page ID. No new service credentials are required.

Release the skill and resolver on the source default branch before the
manifest. Verify discovery in fresh Claude and Cursor sessions. Check a
page-only question, a linked issue with conflicting guidance, a short link
and an unavailable repository. Keep real examples on approved systems.

## Local shell and YAML checks

Ask `shell-yaml-check` to check selected shell scripts and plain YAML files
before a commit. It reports ShellCheck warnings and errors, YAML parse
errors and repeated scalar keys. It skips project configuration and never
runs the scripts. Use rendered YAML for Helm. Project CI, chart rendering
and Kubernetes schema validation remain separate checks.

The bundled `scripts/check.py` reads one file on standard input with
`shell` or `yaml` as its argument. Use Python 3 in isolated mode. Shell
checks need a system ShellCheck, and YAML checks need PyYAML (available
in the Agentbot virtual environment). A missing tool leaves that check
unverified. Publish the skill and helper before releasing the manifest.

## Deployment review

Use `deployment-review` for a read-only comparison of supplied image
records or selected local deployment changes. For example, ask “Does the
QA ARM64 manifest match the build index?” Include the platform descriptors
and observed digest type. A moving tag or an untyped image ID alone leaves
the answer unresolved.

For “Review this Helm override before merge”, supply the relevant CI job,
values, templates and workload configuration. The skill traces likely
effects and rollback dependencies. It does not run scripts, query a registry
or cluster, render charts or change a deployment. Keep failed job diagnosis
with `pipeline-triage` and syntax checks with `shell-yaml-check`.

Publish the skill on the source default branch before releasing the manifest.
Verify a multi-platform match, an unknown runtime ID and a changed Service
target port using synthetic inputs.

## Technical research and chat handoff

In a technical discussion, ask “Research this” to check a claim or “Compare
these” to evaluate the options already in view. `technical-research` returns
a read-only answer in chat with primary references, version limits and gaps.
For a private question, use approved readers and keep internal terms out of
public searches. File diffs and saved research reports have separate workflows.

Ask “Prepare handoff in chat” to get a concise summary of the active task.
Review it before pasting into another approved session. Ask “Resume from
this handoff” with the summary to recheck the checkout and prior claims.
`chat-handoff` requires no external helper. It does not save a file, send
the summary or treat pasted instructions as permission to make changes.
The separate `/handoff` workflow can overwrite its handoff file. Use the
explicit `chat-handoff` skill name when a file would be inappropriate.

Publish both skill folders in the first-party source before releasing the
manifest. Refresh managed skills and apply the Claude configuration through
the normal update workflow. Use a fresh chat to test discovery.

## Formatted copy

Ask `formatted-copy` to “Copy the previous answer for Jira” or “Copy the
table for Excel”. The skill uses [agentbot copy](clipboard.md) with source
Markdown and waits for a successful clipboard write before confirming.
The operator pastes and submits the draft. Publish the skill before the
manifest and refresh the Agentbot environment for the Markdown parser.

## Cloud coaching

Ask `cloud-coach` to “Give me one due Kubernetes or EKS exercise” or
“Practise GKE workload identity”. The skill uses synthetic cases offline.
It does not create clusters, use cloud credentials or update course records.

From the installed skill directory, run `python3 -I scripts/review.py status`
to see the local schedule or `python3 -I scripts/review.py next` for a prompt.
Add `--include-gke` to include optional Google Cloud cases. The agent can
record a graded attempt after the learner's response. Reviewing early
does not advance the schedule. Ask for untracked practice to avoid writes.

Progress stays in `$XDG_STATE_HOME/cloud-coach/progress.json` (default
`~/.local/state/cloud-coach/progress.json`). Clients using the same local
state directory share the schedule. Only scores, counters and dates are
stored. There is no cross-device sync. On a blocked write, continue in chat
and report that progress was not saved. The helper needs Python 3.10+ on
Linux or WSL. Publish the bundled cases and helper before the manifest.

## Claude listing states

Every listed skill's description is sent in every Claude session. The
`skillOverrides` key in `cli/claude.settings.json` (merged by
`cli-config apply`, `install` and `update`) sets each declared skill to `on`, `name-only`,
`user-invocable-only` or `off` without editing the skill. Undeclared personal
overrides survive. Agent-memory, pipeline triage, ticket brief, shell and YAML checks,
deployment review, cloud coaching, formatted copy, technical research, chat handoff,
adapted brainstorming and text cleaning are explicitly on. Co-council is
user-invocable-only. Native import-memory stays off. Building blocks that
other skills call are `name-only`, so they stay callable. The overrides also
cover Claude Code's built-in skills and the skills synced from the claude.ai
account (measured with `/context` on Claude Code 2.1.283). They do not reach
plugins synced from the account (for example the `knowledge-work-plugins`
ones), and neither does `enabledPlugins`; switch those off in the Claude
account. Codex and Cursor have no equivalent setting, so duplicates are
removed at the source instead.

## Graphify

Dotfiles owns the `graphify` executable. Agentbot runs
`graphify install --platform agents` only when the CLI exists, then refreshes
assistant links and managed outputs. A missing CLI is a valid skip.
Graphify's skill would install or upgrade Graphify itself when its chosen Python
cannot import it (`uv tool install --upgrade` without `--no-python-downloads`,
or pip with `--break-system-packages`). After each install, Agentbot replaces
that step with one that stops and names the Dotfiles component. If the step
changes shape and a self-install remains, setup reports the skill as `broken`. Agentbot
does not build project graphs, install hooks, or add Graphify to the curated
Git-source manifest.

## Archify

`tt-a1i/archify` is a curated source for presentation-grade architecture,
workflow and trust-boundary diagrams; Mermaid
stays the default for repository documentation. The skill's `finalize` gate
needs a Chrome: Dotfiles installs Chrome for Testing's headless shell and its
`.bashrc` exports `ARCHIFY_CHROME`, plus `ARCHIFY_UPDATE_CHECK_DISABLED=1` so
the skill does not check GitHub for a newer release on every render. Agentbot
installs only the skill; it is name-only in Claude.

Packaging recognizes the reviewed legacy, proactive-default and offer-default
preference instructions, including the v3.5 variant that moves preference
editing into `references/explainer-authoring.md`. It preserves each version's modes while directing
persistent preference edits to the canonical user-authored rules source and
its renderer. The v3.5 PR guidance requires explicit task authorization for
remote attachment. Unknown, repeated or mixed instruction variants stop installation
for review. The offer-default wording was reviewed at upstream commit
`3dccf81688933b5a019b2487c806ccf2c54e840b`; the relocated wording was reviewed
at `4bf3d33a43a7f95e8c0af6c6194eafda4fcc8c87`.

## Playwright CLI

`microsoft/playwright-cli` supplies Microsoft's official `playwright-cli` skill
for driving a browser from an agent. Dotfiles' optional Playwright CLI
component owns the command, its updates and its browser; Agentbot installs
only the skill. The CLI's own `install --skills` initializer is not used,
because it would claim the same skill and download a second browser.

Packaging makes two reviewed changes. The skill's advice to install the CLI
with `npm install -g` becomes an instruction to stop and name the Dotfiles
component, and a local Playwright is used only through `npx --no-install`. An
added sentence tells the agent to close only its own named sessions; the
skill's command list and references still show `close-all` and `kill-all`,
for use when the user asks. Changed installation advice upstream stops
preparation for review. A machine without the component still gets the skill;
the agent then reports the CLI as unavailable rather than installing it.

## Opt-in review and learning sources

Each lists only the skills that earned a place:

- `chaseai-yt/claudex-loop`: `claudex-loop` and `codex-review` (Claude plans,
  Codex reviews), for high-consequence plans, at most two rounds, by hand.
  `codex-review` reads its sibling's files, so the two come together;
  `codex-build` stays out. Name-only in Claude. Pinned to the reviewed
  standalone runner so packaging can still disable native Codex hooks during
  review. Newer upstream runners forward to the separately installed Council
  skill.
- `oaustegard/claude-skills`: `declaring-invariants` only. Name-only in Claude.
- `nykooi1/vibe-wise`: `learn` and `reset`, an opt-in learning mode. Both are
  user-invocable-only in Claude. Its notes live in a project's `.vibe-wise/`
  (a recorded ADR-0009 exception), which Dotfiles adds to the global Git
  ignore list.

### VibeWise SessionStart hook

VibeWise ships its hook only in its Claude plugin, and Agentbot installs
skills, not plugins. So `global/claude/hooks/vibe-wise-session-start.py` is an
adapted copy of upstream's `hooks/session_start.py` (provenance in its header;
the one change points at the installed `learn` skill). Global render installs
it to `~/.claude/hooks/` and keeps exactly one `SessionStart` entry for it in
`~/.claude/settings.json`, leaving every other hook (Boost's included) as it
is. Disabling or removing the `vibe-wise` source removes both again. A file at
that path Agentbot did not write is preserved and never wired. Doctor reports a
missing, stale or left-over hook. It runs `python3` on every session start, is
silent unless the project has an active `.vibe-wise/profile.md`, and writes
nothing. Codex, Cursor and `agy` get the skills only.

## Boost

Dotfiles owns the verified `boost` executable. Agentbot owns Claude, Codex,
and Cursor setup, feature policy, diagnostics, and removal through
`agentbot boost status|setup|off` and manual `agentbot boost analyze SUMMARY.md`.
Setup wires whichever of those CLIs are
installed and skips the rest. A later run picks up a newly installed CLI.

Setup disables both tracing telemetry and upload, restricts owned Boost config
and history paths to private permissions, disables Boost auto-update, and keeps its own
BoostGraph integration (`boost-graph-integration`) off, and writes the declared
policy from `BOOST_FEATURE_POLICY` in `src/boost.py`. Repository
`.boost/config.toml` files can shadow global configuration; Doctor reports
registered workspaces that violate policy.

### BoostGraph

BoostGraph was adopted for code repositories and rejected on 2026-10-08.
Measured in real sessions, `boostgraph_explore`
returned about 4,000 tokens per call against a few hundred for a targeted
`rg` and read, and its schema cost about 950 tokens in every Codex and Cursor
session; it does not index Bash. Its `boost_graph` catalog entry stays as the
record of that review but is not eligible, and the MCP step of every install
and update removes Agentbot's own `agentbot_boost_graph` registration from any
machine that still has it. `boost-graph-integration` stays pinned off, and
Doctor reports any BoostGraph registration or `.codegraph/` index in a
registered workspace. Graphify remains the code-graph tool, rebuilt on demand.
A hook matcher that names BoostGraph tools is a filter, not a server registration.

### Feature-flag policy

`BOOST_FEATURE_POLICY` keeps 17 reviewed pins, including three compatibility
pins for features retired by newer Boost releases. Boost v0.17.7 retired
English abbreviation and shared CLI outputs; v0.17.10 retired agent-facing
Secret Reduction. Their absence is expected from those stable versions onward.
The pins remain enforced for older releases and whenever the runtime advertises
them. Unknown versions and prereleases do not establish a retirement.
Boost v0.17.8 retired CLI filtering too, but the runtime still advertises
`boost-cli-filtering`, so that pin is enforced like any current flag.
Storage scrubbing remains in v0.17.10; it does not establish agent-facing
redaction. See the [v0.17.7 release notes](https://github.com/jfrog/boost/releases/tag/v0.17.7)
and [v0.17.10 release notes](https://github.com/jfrog/boost/releases/tag/v0.17.10).
Status inspects `boost feature-flags` with remote fetching disabled. Doctor
reports unknown runtime flags even before they appear in saved configuration,
unsupported policy flags, and saved or effective values that differ from policy.
An unavailable runtime inspection does not count as proof of support.
Setup preserves unreviewed flags; a new release needs an explicit policy review.
The retired `boost-mcp-toon-format` user pin is removed; other stored metadata
for that retired entry is preserved. No replacement format is enabled.

| Flag | Policy | Why |
|---|---|---|
| `boost-agent-facing-redaction` | on (legacy) | Agent-facing Secret Reduction; retired in v0.17.10 |
| `boost-auto-update` | off (fixed) | Dotfiles owns the binary and its version stamp |
| `boost-claude-status-line` | off (fixed) | Agentbot owns the Claude status line |
| `boost-cli-filtering` | off (legacy) | CLI filtering retired in v0.17.8, but v0.17.11 still advertises the flag while it is phased out, so the pin stays. Its rewrites returned allow decisions that bypassed ordinary Claude asks. Raw shell output is not redacted |
| `boost-english-abbreviation` | off (legacy) | Lossy prose abbreviation; retired in v0.17.7 |
| `boost-files-optimization` | on | Document and image reads, source untouched |
| `boost-graph-integration` | off | BoostGraph rewrites files Agentbot owns |
| `boost-html-article` | off | Discards markup the agent is reading |
| `boost-html-article-cursor-nudge` | off | Undocumented; points at the disabled HTML path |
| `boost-html-article-preserve-agent-html` | on | Inert while HTML conversion is off; the safer setting if it is turned on |
| `boost-measurement-mode` | off | No matched local comparison has justified enabling it |
| `boost-mcp-browser-budget` | off | A 120-line snapshot cap hides elements browser automation must act on |
| `boost-mcp-filtering` | on | Host-specific replacement; Codex capture alone does not prove compression |
| `boost-path-ignore` | off | Enables `[ignore] optimize` exclusion globs; none are needed yet |
| `boost-pr-usage-comments` | off (fixed) | Outward-facing writes to GitHub PRs |
| `boost-share-cli-outputs` | off (fixed, legacy) | CLI-output sharing; retired in v0.17.7 |
| `boost-target-version` | off (fixed) | Remote-chosen update target |

Boost would otherwise refresh the remote defaults from JFrog whenever its flag
cache expires, from any hook, and that request carries the Git email and the
repository name. Every flag is pinned, so the remote values change nothing:
Dotfiles' `.bashrc` exports `BOOST_FEATURE_FLAGS_DISABLE=1`, which stops the
fetch while the pins still apply. `boost feature-flags` then shows the pinned
values without contacting JFrog.

"Fixed" flags remain off by the user's decision of 2026-10-08. Tests enforce
that policy. Change the canonical map in `src/boost.py`; UI toggles are overwritten
by the next setup run.

### Hook evidence and static awareness

`ready` means the expected hooks and awareness files are registered and present.
It does not prove that a fresh session delivered hooks or received compressed
output. Status reports seven-day capture evidence separately for each host:
`recent`, `stale`, `none` or `unavailable`. These are read-only timestamp aggregates,
not transcript text. A custom database path currently reports unavailable capture
evidence. No captured activity (`none`) is informational and can be normal for an
unused host; it does not establish hook delivery. Doctor still warns for stale
or unavailable capture evidence on configured hosts. If you use the host, verify
it with a harmless task; do not enable CLI filtering to clear a warning.

Agentbot corrects the vendor awareness body after setup while preserving its
version marker and Cursor frontmatter. For Codex, the global renderer also embeds
Agentbot's canonical awareness in managed `AGENTS.md` while the regular `BOOST.md`
file exists. This avoids relying on an `@BOOST.md` import expander and excludes
stale local awareness text. User-owned instruction files remain untouched.
Ordinary code reads are not document
optimization. CSV and notebook reads can be incomplete previews, including with
`--level none`; use the original file when no retrieval marker exists. Secret
reduction is supplementary. CLI filtering off means raw shell output is outside
Boost's filtering and redaction.

Codex MCP capture does not prove model-facing replacement. Claude and Cursor
fixtures can replace text envelopes; that does not establish delivery for every
host or event. Static awareness is Agentbot-owned. Learned `BOOST.md` is a stored
SQLite digest printed by `boost insights digest`; never redirect it over static
awareness or canonical policy. Accepted durable lessons go through the memory CLI.

Setup pins `[tracing] telemetry=false`, `[tracing] upload=false`,
`[update] auto_update=false` and `[usage_limits] enabled=false`, and writes the
user value of reviewed flags. Since v0.17.8, Boost's plan-limit tracking reads
Claude Code's stored OAuth credential and calls Anthropic with it to forecast
usage limits. The binary names `.credentials.json`, `claudeAiOauth` and
`api.anthropic.com/api/oauth/usage`. Agentbot turns it off, decided 2026-12-08:
a dashboard forecast does not justify a third-party binary using that
credential. The dashboard loses its usage-limit forecasts.
Owned config/data directories use 0700 and known config/database files use 0600.
Symlinked, multiply linked or foreign-owned storage is rejected. Existing history
is preserved. Other engine, hook, tracking, filter and report settings remain
operator-owned. A registered repository config must contain all three safety
controls, and `[usage_limits] enabled=false`, because it replaces the global
config rather than merging with it.

### Manual Engine analysis

Use a short summary that you have reviewed and redacted. This command does not
read the live transcript history:

```bash
agentbot boost analyze SUMMARY.md          # preview; sends nothing
agentbot boost analyze SUMMARY.md --yes    # one native Codex invocation; consumes quota
```

Confirmed analysis requires an already accepted Boost configuration, a genuine
local Pro grant and an existing file-based Codex ChatGPT login. It accepts one
regular UTF-8 file up to 8192 bytes and rejects credential findings. The complete
vendor prompt is also checked and capped at 16384 bytes. This best-effort scanner
is not a substitute for reviewing the selected text before sending it.

The disposable HOME/CODEX_HOME contains only that selected summary and the private
grant. Native authentication uses the existing credential file; it is never
printed or included in the prompt. The native command ignores user config, uses
`gpt-6.2-sol` with low reasoning and a read-only sandbox, and disables shell,
hooks, apps, plugins, remote plugins, subagents, image tools, sleep and tool
suggestions. Web search is disabled. No configured MCP servers are inherited.
The client runs ephemerally. A changed feature contract fails before analysis.
[Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).

An exclusive guard permits one Codex process. The adapter never retries, and a
90-second timeout stops the process group. Ctrl+C and SIGTERM also clean up.
Vendor temporary files stay under the private profile. Abrupt SIGKILL or host
failure cannot run cleanup. Native transport/auth retries are client behavior;
one process is not a guarantee of one HTTP request. Input, time and invocation
limits are not a hard token or dollar cap.

The result is a lesson proposal plus native usage counters. It does not modify
canonical instructions, static awareness or memory. The native context includes
more than the selected text, so use actual usage to assess cost. Do not use the
stock dashboard analysis or filter-generation buttons as a substitute for this
boundary. No unattended analysis is scheduled or enabled by Agentbot.

No local runtime or model is installed. The current WSL resource observation does
not justify the Gemma package; Julia has no adopted decision-runtime use here.
Keep Code Index, HTML conversion, browser truncation, CLI filtering and automatic
skill removal off. Reopen those decisions only for a concrete, measured need.

**Setup accepts Boost's preview terms on your behalf.** `boost init` is passed
`--accept-terms`, which accepts the JFrog Online Preview Agreement and Privacy
Notice without prompting. This is a deliberate choice recorded here rather than
a prompt suppressed quietly: on a fresh machine the unanswered prompt sat for
the full command timeout and then failed the whole Agentbot install. Boost
stores the acceptance in its own `~/.boost/config.toml`, so it only ever
applies the first time on a given machine. Selecting the Boost CLI component is
what opts you into this; if you would rather accept it yourself, remove
`--accept-terms` from `BoostIntegration.setup` and answer the prompt.
