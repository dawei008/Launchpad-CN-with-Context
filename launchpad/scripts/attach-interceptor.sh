#!/usr/bin/env bash
# attach-interceptor.sh — on the console host: attach the Gateway interceptor to this
# environment's gateway (contract amendment 18). Dry run unless --apply.
#
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad            # dry run
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --apply    # attach
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --check    # read-only: is the sealed path whole?
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --check --coa-runtime-arn <arn>
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --apply --coa-user-token-key <key arn>
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --check --require-data-key [--coa-user-token-key <key arn>]
#   sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --forget-data-key [--apply] [--application-logs-checked]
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
# --coa-user-token-key (amendment 20): the ARN of the data service's KMS key. It is probed
# and recorded for the gateway; from then on a person's token is encrypted for the data
# service before it is sealed for the gateway. Attaching again without it keeps the key.
# --check probes the recorded key; with --require-data-key "no key recorded" fails it too,
# and with --coa-user-token-key the recorded key must be exactly that one.
# --forget-data-key takes the gateway back to sealing the clear token: before the data
# service is taken back to a release that opens no envelope, and never otherwise. Refused
# while AgentCore delivers the application logs (they would record the clear token again),
# and when that cannot be read: look yourself, then add --application-logs-checked (it
# counts only where the state could not be read, and is written into the journal).
#
# Environment: LAUNCHPAD_ENV_FILE (/etc/launchpad/env) · UV · LAUNCHPAD_OWNER_HOME.
set -euo pipefail

die() { echo "attach-interceptor: $*" >&2; exit 1; }

ROOT_RAW="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="plan"
APPLY=""
RUNTIME_ARN=""
DATA_KEY=""
REQUIRE_KEY=""
LOGS_CHECKED=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --coa-runtime-arn) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--coa-runtime-arn needs an ARN"; RUNTIME_ARN="$2"; shift 2 ;;
    --root) [ "$#" -ge 2 ] || die "--root needs a directory"; ROOT_RAW="$2"; shift 2 ;;
    --coa-user-token-key) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--coa-user-token-key needs the key's ARN"; DATA_KEY="$2"; shift 2 ;;
    --require-data-key) REQUIRE_KEY="--require-data-key"; shift ;;
    --forget-data-key) MODE="forget"; shift ;;
    --application-logs-checked) LOGS_CHECKED="--application-logs-checked"; shift ;;
    --apply) APPLY="--apply"; shift ;;
    --check) MODE="check"; shift ;;
    -h|--help) sed -n '2,39p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
if [ "$MODE" != "forget" ] && [ -n "$LOGS_CHECKED" ]; then
  die "--application-logs-checked goes with --forget-data-key"
fi
if [ "$MODE" = "check" ]; then
  [ -z "$APPLY" ] || die "--check reads only; give it without --apply"
elif [ "$MODE" = "forget" ]; then
  [ -z "$DATA_KEY$REQUIRE_KEY$RUNTIME_ARN" ] || die "--forget-data-key is a step of its own (a dry run, or with --apply)"
else
  [ -z "$REQUIRE_KEY" ] || die "--require-data-key goes with --check"
  [ -z "$APPLY" ] || MODE="apply"
fi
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

KEY_ARGS=()
[ -z "$DATA_KEY" ] || KEY_ARGS=(--coa-user-token-key "$DATA_KEY")
CHECK_ARGS=(--verify)
[ -z "$RUNTIME_ARN" ] || CHECK_ARGS+=(--coa-runtime-arn "$RUNTIME_ARN")
[ -z "$REQUIRE_KEY" ] || CHECK_ARGS+=("$REQUIRE_KEY")
[ -z "$DATA_KEY" ] || CHECK_ARGS+=(--coa-user-token-key "$DATA_KEY")

case "$MODE" in
  plan)
    echo "attach-interceptor: dry run — nothing is changed" >&2
    run_step ${KEY_ARGS[@]+"${KEY_ARGS[@]}"}
    ;;
  apply)
    run_step --apply ${KEY_ARGS[@]+"${KEY_ARGS[@]}"}
    ;;
  check)
    run_step "${CHECK_ARGS[@]}" || die "the sealed path is not whole (see the lines above)"
    echo "attach-interceptor: attached, and the sealed path is whole" >&2
    ;;
  forget)
    [ -n "$APPLY" ] || echo "attach-interceptor: dry run — nothing is changed" >&2
    FORGET_ARGS=(--forget-data-key)
    [ -z "$APPLY" ] || FORGET_ARGS+=("$APPLY")
    [ -z "$LOGS_CHECKED" ] || FORGET_ARGS+=("$LOGS_CHECKED")
    run_step "${FORGET_ARGS[@]}"
    ;;
esac
