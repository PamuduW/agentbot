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
rm -f -- "$tmp/brew/bin/flock"
# Source-only, so that a gate which missed the session stops there too.
if output="$(on_mac env AGENTBOT_TEST_RUNNER_SOURCE_ONLY=1 bash "$ROOT/tests/run.sh")" || [[ "$output" != *"$tmp/brew/bin/brew install flock"* ]]; then
	printf 'not ok - the test gate enters the same session: %s\n' "$output" >&2
	exit 1
fi
printf 'ok - the test gate enters the same session\n'

# An app starts its agents with only the system's folders on PATH. Each entry
# point must still find what Dotfiles installed, spaces in the path included.
home="$tmp/a home"
mkdir -p -- "$home/bin" "$home/.local/bin" "$home/.nvm/alias" "$home/.nvm/versions/node/v26.1.0/bin" "$tmp/chosen"
printf 'v26.1.0\n' >"$home/.nvm/alias/default"
for program in "$home/.local/bin/graphify" "$home/.nvm/versions/node/v26.1.0/bin/npx" "$tmp/chosen/npx"; do
	printf '#!/bin/sh\nexit 0\n' >"$program"
	chmod +x -- "$program"
done
printf '#!/bin/sh\necho "$PATH"\n' >"$tmp/show-path"
chmod +x -- "$tmp/show-path"
path_seen() {
	env -u AGENTBOT_HOME -u DOTFILES_SHARED_LIB PATH="$1" HOME="$home" AGENTBOT_PYTHON="$tmp/show-path" \
		DOTFILES_SHARED_DIR="$DOTFILES_SHARED_ROOT" NO_COLOR=1 "$2" status 2>&1 | tail -1
}
added="$home/bin:$home/.local/bin"
node="$home/.nvm/versions/node/v26.1.0/bin"
# Folders that have no npx of their own, whatever this machine installs, and a
# Linux answer everywhere: on a Mac the session would add Homebrew's folders.
mkdir -p -- "$tmp/system"
printf '#!/bin/sh\ncase "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac\n' >"$tmp/system/uname"
chmod +x -- "$tmp/system/uname"
for tool in bash cat dirname env readlink; do ln -s -- "$(type -P "$tool")" "$tmp/system/$tool"; done
for entry in "$ROOT/bin/agentbot" "$ROOT/install.sh"; do
	name="${entry##*/}"
	while IFS='|' read -r label given expected; do
		actual="$(path_seen "$given" "$entry")"
		if [[ "$actual" != "$expected" ]]; then
			printf 'not ok - %s %s: %s\n' "$name" "$label" "$actual" >&2
			exit 1
		fi
		printf 'ok - %s %s\n' "$name" "$label"
	done <<CASES
finds installed programs when an app starts it|$tmp/system|$tmp/system:$added:$node
keeps the Node.js the caller chose|$tmp/chosen:$tmp/system|$tmp/chosen:$tmp/system:$added
adds nothing twice|$tmp/system:$added:$node|$tmp/system:$added:$node
CASES
done
