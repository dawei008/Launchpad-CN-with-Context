#!/usr/bin/env bash
# The operator's checks of agent memory, on the console host, as root.
#
#   sudo scripts/agent-memory.sh narrow
#       READ-ONLY. Lists, per agent, what narrowing its execution role to its own memory
#       changes (the role's memory statements now and after, its own role on the memory
#       index, its entry as a sender of extraction messages) and the agent roles the
#       index's read-write mapping still names. Exit status 1 while something is left.
#   sudo scripts/agent-memory.sh narrow --apply
#       Does what the list says. No agent is deployed again and no runtime is touched.
#       What could not be done is listed; run the list again afterwards.
#   sudo scripts/agent-memory.sh unowned
#       READ-ONLY. Lists the memory filed under a user name that no account has. Deletes
#       nothing.
#   sudo scripts/agent-memory.sh forget --user-name <name>
#       READ-ONLY. Counts the memory filed under one user name.
#   sudo scripts/agent-memory.sh forget --user-name <name> --apply
#       Deletes it. Refused while an account of that name exists.
#
# The work is backend/scripts/agent_memory.py; this wrapper gives it what the back end has:
# the host's environment file (root-only) and the checkout owner's identity.
#
# Environment: LAUNCHPAD_ENV_FILE (/etc/launchpad/env) · UV · LAUNCHPAD_OWNER_HOME.
set -euo pipefail
die() { echo "agent-memory: $*" >&2; exit 1; }
usage() { sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }
ROOT_RAW="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ "$#" -ge 1 ] || { usage; exit 2; }
case "$1" in
  -h|--help) usage; exit 0 ;;
  narrow) [ "$#" -eq 1 ] || { [ "$#" -eq 2 ] && [ "$2" = "--apply" ]; } || die "narrow takes --apply and nothing else" ;;
  unowned) [ "$#" -eq 1 ] || die "unowned takes no argument" ;;
  forget)
    { [ "$#" -ge 3 ] && [ "$2" = "--user-name" ] && [ -n "$3" ]; } || die "forget needs --user-name <name>"
    [ "$#" -eq 3 ] || { [ "$#" -eq 4 ] && [ "$4" = "--apply" ]; } || die "forget takes --user-name <name> and --apply" ;;
  *) die "unknown command: $1 (narrow | unowned | forget)" ;;
esac
[ -d "$ROOT_RAW/backend" ] || die "$ROOT_RAW has no backend/"
ROOT="$(cd "$ROOT_RAW" && pwd)"
ENV_FILE="${LAUNCHPAD_ENV_FILE:-/etc/launchpad/env}"
[ -r "$ENV_FILE" ] || die "$ENV_FILE is not readable — run as root on the console host"
# -L: on a host $ROOT is a symlink into the checkout — the owner is the directory's
OWNER="$(stat -L -c %U "$ROOT")"
OWNER_HOME="${LAUNCHPAD_OWNER_HOME:-$(getent passwd "$OWNER" | cut -d: -f6)}"
[ -n "$OWNER_HOME" ] || OWNER_HOME="$HOME"
export HOME="$OWNER_HOME"
UV="${UV:-}"
if [ -z "$UV" ]; then
  for cand in "$(command -v uv || true)" /usr/local/bin/uv "$OWNER_HOME/.local/bin/uv"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then UV="$cand"; break; fi
  done
fi
[ -n "$UV" ] || die "uv not found — set UV=/path/to/uv"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
[ -n "${LAUNCHPAD_ENV_NAME:-}" ] || die "$ENV_FILE names no environment (LAUNCHPAD_ENV_NAME)"
# The ledger is read as the back end's own user, and the whole environment goes down
# through `runuser -m` — never VAR=value on a command line.
cd "$ROOT/backend"
if [ "$(id -un)" = "$OWNER" ]; then exec "$UV" run --frozen python scripts/agent_memory.py "$@"
else exec runuser -u "$OWNER" -m -- "$UV" run --frozen python scripts/agent_memory.py "$@"; fi
