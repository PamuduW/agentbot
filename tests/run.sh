#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# The suites are written for Bash 5 and GNU tools. On a Mac this restarts under
# Homebrew's, the way the product's own entry points do.
# shellcheck source=scripts/lib/shared_resolve.sh
source "$ROOT/scripts/lib/shared_resolve.sh"
dotfiles_shared_require "$ROOT" || exit 1
# shellcheck source=/dev/null
source "$DOTFILES_SHARED_LIB/macos_session.sh"
macos_session_enter "${BASH_SOURCE[0]}" "$@" || exit 1

# Prefer the repository virtualenv so a local run uses the same Ruff and
# coverage that CI installs. Without this the guards below silently skip both
# and still report success.
if [[ -d "$ROOT/.venv/bin" ]]; then
	PATH="$ROOT/.venv/bin:$PATH"
	export PATH
fi

# A missing check is a failure, not a skip. Set AGENTBOT_ALLOW_SKIP=1 to
# downgrade it on a machine that deliberately lacks the tool.
require_tool() {
	local tool="$1" hint="$2" install="${3:-python3 -m pip install -r requirements-dev.txt}"
	command -v "$tool" >/dev/null 2>&1 && return 0
	if [[ "${AGENTBOT_ALLOW_SKIP:-0}" == 1 ]]; then
		printf '\n==> %s (skipped: %s is not installed)\n' "$hint" "$tool"
		return 1
	fi
	printf '\n==> %s: %s is not installed.\n' "$hint" "$tool" >&2
	printf '    Install it (%s) or rerun with AGENTBOT_ALLOW_SKIP=1.\n' "$install" >&2
	exit 1
}

mapfile -t SHELL_SUITES < <(
	find "$ROOT/tests" -type f -name 'test_*.sh' \
		! -path "$ROOT/tests/lib/*" -print | sort
)

bash_syntax() {
	local file
	for file in "$@"; do
		bash -n "$file" || return $?
	done
}

if [[ "${AGENTBOT_TEST_RUNNER_SOURCE_ONLY:-0}" == 1 ]]; then
	return 0
fi

# No test sees the real home. One that forgot to isolate itself would
# otherwise read or write this machine's ~/.config/agentbot, its Git config,
# or the live memory vault named by AGENTBOT_MEMORY_DIR.
# The temporary folder is behind a link on a Mac; a real home is not.
TMPDIR="$(cd "${TMPDIR:-/tmp}" && pwd -P)"
export TMPDIR
TEST_HOME="$(mktemp -d)"
trap 'rm -rf "$TEST_HOME"' EXIT
export HOME="$TEST_HOME/home" XDG_CONFIG_HOME="$TEST_HOME/config"
export XDG_CACHE_HOME="$TEST_HOME/cache" XDG_DATA_HOME="$TEST_HOME/data"
mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME"
unset AGENTBOT_MEMORY_DIR AGENTBOT_MEMORY_ROOT GIT_CONFIG_GLOBAL

# One failure does not hide the rest: every check runs, and the end lists what
# failed. Bash ignores `set -e` in a function called this way, so a check that
# is a function returns its own status.
failed_checks=()
run_check() {
	local label="$1" started=$SECONDS elapsed
	shift
	printf '\n==> %s\n' "$label"
	"$@" || failed_checks+=("$label")
	elapsed=$((SECONDS - started))
	printf '<== %s (%ss)\n' "$label" "$elapsed"
}

mapfile -t shell_files < <(
	find "$ROOT" \
		-path "$ROOT/.git" -prune -o \
		-type f -name '*.sh' -print | sort
)
production_shell_files=()
for shell_file in "${shell_files[@]}"; do
	[[ "$shell_file" == "$ROOT/tests/"* ]] || production_shell_files+=("$shell_file")
done

cd "$ROOT"
total_started=$SECONDS
if require_tool ruff "Ruff"; then
	run_check "Ruff" ruff check src tests
fi
if require_tool mypy "Types"; then
	run_check "Types" mypy
fi
# The Python suite in parallel, one process per test file, largest first. A free
# worker takes the next file, so one slow file does not hold up a fixed share.
# -b keeps a passing test's output out of the log; a failing file's full output
# is printed. AGENTBOT_SLOW_TESTS=1 adds the slow lane.
python_unit_tests() {
	local jobs log_dir log status=0
	jobs="${AGENTBOT_TEST_JOBS:-$(nproc 2>/dev/null || echo 2)}"
	((jobs > 4)) && jobs=4
	log_dir="$(mktemp -d)"
	# shellcheck disable=SC2016 # The worker expands these, not this shell.
	find tests -name 'test_*.py' -exec stat -c '%s %n' {} + | sort -rn | cut -d' ' -f2- |
		sed -e 's|\.py$||' -e 's|/|.|g' |
		xargs -P "$jobs" -I '{}' bash -c '
			log="$1/$2" && shift 2
			"$@" >"$log.log" 2>&1 || mv -- "$log.log" "$log.failed"
		' _ "$log_dir" '{}' "$@" -m unittest -b '{}' || status=1
	for log in "$log_dir"/*.failed; do
		[[ -e "$log" ]] || continue
		status=1
		log="${log##*/}"
		printf '\n--- %s failed ---\n' "${log%.failed}"
		cat "$log_dir/$log"
	done
	cat "$log_dir"/* | awk '
		/^Ran [0-9]+ test/ { files++; tests += $2 }
		match($0, /skipped=[0-9]+/) { skipped += substr($0, RSTART + 8, RLENGTH - 8) }
		END { printf "  Ran %d tests in %d files, %d skipped\n", tests, files, skipped }'
	rm -rf "$log_dir"
	return "$status"
}

if require_tool coverage "Coverage"; then
	coverage erase
	run_check "Python unit tests with coverage" python_unit_tests coverage run -p
	run_check "Coverage data" coverage combine -q
	run_check "Coverage" coverage report
else
	run_check "Python unit tests" python_unit_tests python3
fi
for suite in "${SHELL_SUITES[@]}"; do
	run_check "$(basename "$suite")" bash "$suite"
done
run_check "Bash syntax" bash_syntax "${shell_files[@]}"
if require_tool shellcheck "ShellCheck"; then
	run_check "ShellCheck" shellcheck "${production_shell_files[@]}"
fi
if require_tool shfmt "Formatting"; then
	run_check "Formatting" shfmt -d "${shell_files[@]}"
fi
if require_tool zizmor "Workflow security" "Dotfiles' zizmor component"; then
	run_check "Workflow security" zizmor --offline --quiet .github/workflows
fi
run_check "Shared contract" bash "$ROOT/tests/check_shared_contract.sh"
run_check "Whitespace errors" git diff --check

if ((${#failed_checks[@]} > 0)); then
	printf '\nFailed Agentbot checks:\n' >&2
	printf '  %s\n' "${failed_checks[@]}" >&2
	exit 1
fi
printf '\nAll Agentbot checks passed in %ss.\n' "$((SECONDS - total_started))"
