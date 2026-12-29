#!/usr/bin/env bash
# Both Agentbot entry points on a simulated Mac: a stubbed uname and a fixture
# Homebrew prefix. The session itself is tested in Dotfiles; this proves each
# entry point enters it, and before any newer Bash syntax or Python is reached.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib/shared_resolve.sh
source "$ROOT/scripts/lib/shared_resolve.sh"
dotfiles_shared_require "$ROOT" || exit 1

tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p -- "$tmp/bin" "$tmp/home" "$tmp/brew/bin" \
	"$tmp/brew/opt/coreutils/libexec/gnubin" "$tmp/brew/opt/grep/libexec/gnubin"
printf '#!/bin/sh\ncase "$1" in -s) echo Darwin ;; -m) echo arm64 ;; esac\n' >"$tmp/bin/uname"
printf '#!/bin/sh\nexit 0\n' >"$tmp/brew/bin/brew"
chmod +x -- "$tmp/bin/uname" "$tmp/brew/bin/brew"
for tool in bash git python3; do ln -s -- "$(command -v "$tool")" "$tmp/brew/bin/$tool"; done
ln -s -- "$ROOT/bin/agentbot" "$tmp/bin/agentbot"

on_mac() {
	(cd / && env -u AGENTBOT_HOME -u DOTFILES_SHARED_LIB PATH="$tmp/bin:/usr/bin:/bin" HOME="$tmp/home" \
		HOMEBREW_PREFIX="$tmp/brew" DOTFILES_SHARED_DIR="$DOTFILES_SHARED_ROOT" NO_COLOR=1 "$@" 2>&1)
}

for entry in "$tmp/bin/agentbot" "$ROOT/install.sh"; do
	rm -f -- "$tmp/brew/bin/flock"
	if output="$(on_mac "$entry" help)" || [[ "$output" != *"$tmp/brew/bin/brew install flock"* ]]; then
		printf 'not ok - %s names the missing package: %s\n' "${entry##*/}" "$output" >&2
		exit 1
	fi
	printf 'ok - %s names the missing package\n' "${entry##*/}"
	ln -s -- "$(type -P true)" "$tmp/brew/bin/flock"
	if ! output="$(on_mac "$entry" help)" || [[ "$output" != *install* ]]; then
		printf 'not ok - %s starts on a prepared Mac: %s\n' "${entry##*/}" "$output" >&2
		exit 1
	fi
	printf 'ok - %s starts on a prepared Mac\n' "${entry##*/}"
done
