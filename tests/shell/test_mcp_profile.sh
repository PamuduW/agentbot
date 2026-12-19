#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tests/lib/harness.sh
source "$ROOT/tests/lib/harness.sh"
test_harness_setup "$ROOT"
trap 'cd "$ROOT" && test_harness_cleanup' EXIT
unset CODEX_HOME CLAUDE_CONFIG_DIR CURSOR_CONFIG_DIR
# shellcheck source=install.sh
AGENTBOT_SOURCE_ONLY=1 source "$ROOT/install.sh"

run_install_repo_gate() { :; }
run_agentbot_install_backend() { :; }
agentbot_repo_gate() { :; }
github_token_child() { return "${backend_rc:-0}"; }
run_cli() { :; }

run_install
shortcut="$HOME/bin/mcp-profile"
[[ -L "$shortcut" && "$shortcut" -ef "$ROOT/bin/agentbot" ]]
cd "$HOME"
output=$("$shortcut" personal --client codex)
[[ "$output" == *"personal | Managed registrations only"* && "$output" == *"codex"* ]]
[[ "$output" == *"Absent without exclusion"* && "$output" != *"cursor"* ]]

mv "$shortcut" "$HOME/installed-link"
run_update_backend_as update --dry-run
[[ ! -L "$shortcut" ]]
rc=0
backend_rc=7 run_update_backend_as update --yes || rc=$?
[[ $rc == 7 && ! -L "$shortcut" ]]
run_update_backend_as update --yes
[[ "$shortcut" -ef "$ROOT/bin/agentbot" ]]
mv "$shortcut" "$HOME/updated-link"
ln -s "$HOME/missing" "$shortcut"
run_install
[[ "$(readlink "$shortcut")" == "$HOME/missing" ]]
mv "$shortcut" "$HOME/foreign-link"
printf 'custom' >"$shortcut"
run_update_backend_as update --yes
[[ ! -L "$shortcut" && "$(<"$shortcut")" == custom ]]
printf 'ok - profile shortcut works outside the checkout and preserves existing paths\n'
