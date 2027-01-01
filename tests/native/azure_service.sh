#!/usr/bin/env bash
# The Azure service on a real Mac: set it up, try to get at it, remove it.
# It creates and deletes a system account, so it runs only on a throwaway
# GitHub runner. The token is made up; Azure is asked once and refuses it.
set -euo pipefail
if [[ "${GITHUB_ACTIONS:-}" != true || "$OSTYPE" != darwin* ]]; then
	echo 'This changes system accounts. It runs only on a GitHub Mac runner.' >&2
	exit 64
fi

cd "$(dirname -- "${BASH_SOURCE[0]}")/../.."
python="$PWD/.venv/bin/python"
owner="$(id -u)"
account=_agentbot_azure
label="com.agentbot.azure.$owner"
folder="/Library/Application Support/Agentbot/azure-$owner"
plist="/Library/LaunchDaemons/$label.plist"
socket="/var/run/agentbot-azure-$owner.sock"
work="$(mktemp -d)"
failed=0
check() {
	if [[ "$2" == "$3" ]]; then echo "ok - $1"; else
		echo "not ok - $1: $2"
		failed=1
	fi
}
azure() { "$python" -m src.cli azure "$@" 2>&1; }
# ps, because pgrep cannot see the arguments of another user's process here.
service_pid() { ps -axww -o pid= -o command= | awk -v run="$folder/run.py" 'index($0, run) && !/awk/ { print $1 }'; }
yes_if() { if "$@" >/dev/null 2>&1; then echo yes; else echo no; fi; }

"$python" - >"$work/token" <<'PY'
import base64, json, time
part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
claims = {"aud": "https://management.azure.com/", "exp": int(time.time()) + 3600,
          "tid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "upn": "reader@example.test"}
print(f"{part({'alg': 'RS256'})}.{part(claims)}.c2lnbmF0dXJl")
PY

csrutil status || true
check 'locked before setup' "$(azure status)" '  Azure is locked.'
azure unlock --stdin <"$work/token" >"$work/early" || true
check 'unlock names the setup' "$(grep -c 'agentbot azure setup' "$work/early")" 1

azure setup || failed=1
check 'hidden account' "$(dscl . -read "/Users/$account" IsHidden | awk '{ print $NF }')" 1
check 'account cannot sign in' "$(dscl . -read "/Users/$account" UserShell | awk '{ print $NF }')" /usr/bin/false
check 'account is no administrator' "$(yes_if dseditgroup -o checkmember -m "$account" admin)" no
check 'code belongs to root' "$(find "$folder" "$plist" ! -user root | wc -l | tr -d ' ')" 0
check 'code is not writable' "$(find "$folder" "$plist" -perm +022 | wc -l | tr -d ' ')" 0
check 'owner cannot change the code' "$(yes_if touch "$folder/run.py")" no
check 'socket' "$(/usr/bin/stat -f '%u %Lp' "$socket")" "$owner 600"
check 'locked after setup' "$(azure status)" '  Azure is locked.'

azure unlock --stdin <"$work/token" | tee "$work/unlock"
check 'unlocked' "$(grep -c 'Azure unlocked until' "$work/unlock")" 1
check 'status' "$(azure status | grep -c 'Azure is unlocked until')" 1
pid="$(service_pid)"
if [[ ! "$pid" =~ ^[0-9]+$ ]]; then
	echo "not ok - one service process: '$pid'"
	exit 1
fi
check 'runs under its own account' "$(ps -o user= -p "$pid" | tr -d ' ')" "$account"

# An agent is a program of the owner. None of these may work without sudo.
check 'owner cannot signal it' "$(yes_if kill -0 "$pid")" no
check 'owner cannot map its memory' "$(yes_if vmmap "$pid")" no
check 'owner cannot sample it' "$(yes_if sample "$pid" 1)" no
cat >"$work/memory.py" <<'PY'
import ctypes, sys
libc = ctypes.CDLL(None)
libc.mach_task_self.restype = ctypes.c_uint32
port = ctypes.c_uint32()
result = libc.task_for_pid(libc.mach_task_self(), int(sys.argv[1]), ctypes.byref(port))
print("open" if result == 0 and port.value else "refused")
PY
check 'the memory test works, for root' "$(sudo "$python" "$work/memory.py" "$pid")" open
check 'kernel refuses its memory' "$("$python" "$work/memory.py" "$pid")" refused
gtimeout 60 lldb --batch -p "$pid" -o 'memory region --all' >"$work/lldb" 2>&1 </dev/null || true
check 'debugger cannot attach' "$(grep -c 'attach failed' "$work/lldb" | sed 's/^[1-9][0-9]*$/refused/')" refused
# ps rather than a token search: no environment and no token in the arguments.
ps eww -p "$pid" | tail -1 >"$work/ps"
check 'no token in its arguments' "$(grep -cFf "$work/token" "$work/ps" || true)" 0

ask() { "$python" -c '
import sys
from src import azure_broker
try:
    print(azure_broker.request_sync({"op": "call", "name": sys.argv[1], "arguments": {}}, timeout=90))
except Exception as error:
    print(error)
' "$1" 2>&1; }
check 'Azure refuses the made-up token' "$(ask azure_subscriptions | grep -c 'is not accepted; unlock again')" 1
check 'no write exists' "$(ask azure_vm_start | grep -ci 'unknown\|not ')" 1
sudo -u nobody "$python" -c 'print(1)' >/dev/null 2>&1 || echo '# nobody cannot run this Python; using perl instead'
# shellcheck disable=SC2016  # Perl's variables.
check 'another user cannot connect' "$(sudo -u nobody perl -MIO::Socket::UNIX -e 'print IO::Socket::UNIX->new(Peer => $ARGV[0]) ? "connected" : "refused"' "$socket")" refused

check 'lock' "$(azure lock)" '  Azure locked.'
for _ in 1 2 3 4 5; do
	[[ -n "$(service_pid)" ]] || break
	sleep 1
done
check 'the process that held the token is gone' "$(yes_if kill -0 "$pid")$(ps -p "$pid" | grep -c run.py || true)" no0
check 'locked again' "$(azure status)" '  Azure is locked.'

before="$(dscl . -read "/Users/$account" UniqueID)"
azure setup || failed=1
check 'a second setup keeps the account' "$(dscl . -read "/Users/$account" UniqueID)" "$before"
check 'and unlocks' "$(azure unlock --stdin <"$work/token" | grep -c 'Azure unlocked until')" 1

azure remove || failed=1
check 'nothing is left' "$(find "$folder" "$plist" "$socket" '/Library/Application Support/Agentbot' -maxdepth 0 2>/dev/null | wc -l | tr -d ' ')" 0
check 'the account is gone' "$(yes_if id "$account")" no
check 'no process is left' "$(service_pid)" ''
check 'removing again is harmless' "$(azure remove | grep -c 'service removed')" 1
rm -rf "$work"
exit "$failed"
