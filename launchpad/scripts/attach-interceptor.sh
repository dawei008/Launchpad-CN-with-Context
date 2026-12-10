#!/usr/bin/env bash
# attach-interceptor.sh — on the console host: attach the Gateway interceptor to this
# environment's gateway (contract amendment 18). Dry run unless --apply.
#
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad            # dry run
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --apply    # attach
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --check    # read-only: is the sealed path whole?
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --check --coa-runtime-arn <arn>
#
# The work is backend/scripts/attach_policy_interceptor.py (the gateway's first seal key,
# the engine key object, the gateway role's grant, a live gateway bundle, UpdateGateway
# with its read-back, then the hub's ledger). This wrapper only gives it what the backend
# service has: the host's environment file (root-only) and the checkout owner's identity —
# the same way host-update.sh runs the bootstrap. `lpcoa-deploy up` / `upgrade` run it as
# a step; it is also the command an operator runs by hand.
#
# --check exits 0 only when the sealed path is whole (attach_policy_interceptor.py --verify):
# the live gateway carries this environment's interceptor and the hub's ledger says so; the
# function runs THIS release's code, configured for this gateway and the data target's name;
# the hub can seal (a seal key the live bundle names); the target of the data service's name
# is the data service (--coa-runtime-arn: exactly that runtime); AgentCore delivers no
# application logs of the gateway or that runtime (they record the person's token; --apply
# refuses the same; a read that failed prints NOT CONFIRMED). "Attached" says none of these.
#
# Environment: LAUNCHPAD_ENV_FILE (/etc/launchpad/env) · UV · LAUNCHPAD_OWNER_HOME.
set -euo pipefail

die() { echo "attach-interceptor: $*" >&2; exit 1; }

ROOT_RAW="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="plan"
RUNTIME_ARN=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --coa-runtime-arn) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--coa-runtime-arn needs an ARN"; RUNTIME_ARN="$2"; shift 2 ;;
    --root) [ "$#" -ge 2 ] || die "--root needs a directory"; ROOT_RAW="$2"; shift 2 ;;
    --apply) MODE="apply"; shift ;;
    --check) MODE="check"; shift ;;
    -h|--help) sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -d "$ROOT_RAW/backend" ] || die "$ROOT_RAW has no backend/ — give the Launchpad directory with --root"
ROOT="$(cd "$ROOT_RAW" && pwd)"
ENV_FILE="${LAUNCHPAD_ENV_FILE:-/etc/launchpad/env}"
[ -r "$ENV_FILE" ] || die "$ENV_FILE is not readable — run as root on the console host"

# -L: on a host $ROOT is a symlink into the checkout — the owner is the directory's
OWNER="$(stat -L -c %U "$ROOT")"
if [ -n "${LAUNCHPAD_OWNER_HOME:-}" ]; then
  OWNER_HOME="$LAUNCHPAD_OWNER_HOME"
else
  OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
  [ -n "$OWNER_HOME" ] || OWNER_HOME="$HOME"
fi
export HOME="$OWNER_HOME"
UV="${UV:-}"
if [ -z "$UV" ]; then
  for cand in "$(command -v uv || true)" /usr/local/bin/uv "$OWNER_HOME/.local/bin/uv"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then UV="$cand"; break; fi
  done
fi
[ -n "$UV" ] || die "uv not found (PATH, /usr/local/bin/uv, $OWNER_HOME/.local/bin/uv) — set UV=/path/to/uv"

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

# The whole environment goes down through `runuser -m` — never VAR=value on a command
# line, which /proc/<pid>/cmdline would expose.
as_owner_env() {
  if [ "$(id -un)" = "$OWNER" ]; then "$@"; else runuser -u "$OWNER" -m -- "$@"; fi
}
run_step() { (cd "$ROOT/backend" && as_owner_env "$UV" run --frozen python scripts/attach_policy_interceptor.py "$@"); }

case "$MODE" in
  plan)
    echo "attach-interceptor: dry run — nothing is changed" >&2
    run_step
    ;;
  apply)
    run_step --apply
    ;;
  check)
    if [ -n "$RUNTIME_ARN" ]; then
      run_step --verify --coa-runtime-arn "$RUNTIME_ARN" || die "the sealed path is not whole (see the lines above)"
    else
      run_step --verify || die "the sealed path is not whole (see the lines above)"
    fi
    echo "attach-interceptor: attached, and the sealed path is whole" >&2
    ;;
esac
