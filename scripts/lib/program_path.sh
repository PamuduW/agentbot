# shellcheck shell=bash
# An app such as an editor starts its agents without the shell setup, so PATH
# has only the system's folders and the tools Dotfiles installed look missing.
# They are added last: whatever the caller already finds stays its choice.
agentbot_program_path() {
	local dir version=''
	for dir in "$HOME/bin" "$HOME/.local/bin"; do
		[[ -d "$dir" && ":$PATH:" != *":$dir:"* ]] && PATH="${PATH:+$PATH:}$dir"
	done
	# The default Node.js version that Dotfiles pins, as its .bashrc reads it.
	if ! command -v npx >/dev/null 2>&1 && [[ -r "$HOME/.nvm/alias/default" ]]; then
		IFS= read -r version <"$HOME/.nvm/alias/default" || true
		dir="$HOME/.nvm/versions/node/$version/bin"
		[[ -n "$version" && -x "$dir/npx" ]] && PATH="${PATH:+$PATH:}$dir"
	fi
	export PATH
}
