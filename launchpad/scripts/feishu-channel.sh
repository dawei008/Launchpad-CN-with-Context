#!/usr/bin/env bash
# The operator's command for the Feishu channel, on the console host, as root.
# Contract: docs/cn/interfaces/channels.md; the runbook: docs/cn/interfaces/deploy.md §16.
#
#   sudo scripts/feishu-channel.sh register --agent <agent id> --name <bot name> --app-id <cli_…>
#                                           [--tenant-key <organization key>]
#       Registers the channel for that ONE Agent of this environment, stores the channel
#       key where only root can read it (it is never shown), writes the process's settings
#       and installs and starts the process. One channel per host.
#   sudo scripts/feishu-channel.sh set-tenant --tenant-key <organization key>
#       Says which organization's members may write to the bot. Until it is set the bot
#       answers nobody; the process logs the organization of a message it ignored.
#   sudo scripts/feishu-channel.sh end
#       STOP-LOSS: stops the process, ends the channel — its key stops working and every
#       binding ends, with its kept sign-in revoked — and removes the key from the host.
#       Then reset the application secret at the chat platform.
#   sudo scripts/feishu-channel.sh restart
#       After the application secret was changed in the parameter store: fetch it again
#       and restart the process.
#   sudo scripts/feishu-channel.sh status | list
#   sudo scripts/feishu-channel.sh bindings [--account <name>] [--sender <id or its end>] [--limit N]
#       The record of who was bound to which sender, when, and when and why it ended.
#
# Nothing here prints a secret. The application secret is read from the SecureString
# launchpad-feishu-<environment>-app-secret by root's own unit, never by this script.
set -euo pipefail
die() { echo "feishu-channel: $*" >&2; exit 1; }
ROOT_RAW="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ "$#" -ge 1 ] || { sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
ACTION="$1"; shift
case "$ACTION" in -h|--help) sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;; esac
[ -d "$ROOT_RAW/backend" ] || die "$ROOT_RAW has no backend/"
ROOT="$(cd "$ROOT_RAW" && pwd)"
ENV_FILE="${LAUNCHPAD_ENV_FILE:-/etc/launchpad/env}"
[ -r "$ENV_FILE" ] || die "$ENV_FILE is not readable — run as root on the console host"
ETC="${LAUNCHPAD_FEISHU_ETC:-/etc/launchpad-feishu}"
STATE_DIR="${LAUNCHPAD_FEISHU_STATE:-/var/lib/launchpad-feishu}"
SECRET_DIR="${LAUNCHPAD_FEISHU_RUN:-/run/launchpad-feishu-secret}"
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
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
BACKEND_PORT="${LAUNCHPAD_BACKEND_PORT:-8000}"

# the ledger is read and written as the back end's own user: a root-owned journal file
# beside it would stop the back end
ledger() {
  if [ "$(id -un)" = "$OWNER" ]; then (cd "$ROOT/backend" && "$UV" run --frozen python scripts/feishu_channel.py "$@")
  else (cd "$ROOT/backend" && runuser -u "$OWNER" -m -- "$UV" run --frozen python scripts/feishu_channel.py "$@"); fi
}
field() { python3 -c 'import json,sys; v=json.load(sys.stdin).get(sys.argv[1]); print("" if v is None else v)' "$1"; }
setting() { [ -r "$ETC/channel.env" ] && sed -n "s/^$1=//p" "$ETC/channel.env" | head -n 1; }
write_env() {   # <channel id> <agent id> <app id> <tenant key or empty>
  [ -n "$REGION" ] || die "no region in $ENV_FILE (AWS_REGION): the secret's unit needs it"
  umask 022
  cat >"$ETC/channel.env.new" <<ENVFILE
# Written by scripts/feishu-channel.sh. Nothing here is secret.
LAUNCHPAD_CHANNEL_ID=$1
LAUNCHPAD_AGENT_ID=$2
FEISHU_APP_ID=$3
FEISHU_TENANT_KEY=$4
LAUNCHPAD_URL=http://127.0.0.1:$BACKEND_PORT
FEISHU_SECRET_PARAMETER=launchpad-feishu-$LAUNCHPAD_ENV_NAME-app-secret
AWS_REGION=$REGION
ENVFILE
  mv -f "$ETC/channel.env.new" "$ETC/channel.env"
}

case "$ACTION" in
  register)
    [ "$(id -u)" = 0 ] || die "run as root"
    [ ! -e "$ETC/channel-key" ] || die "this host already has a channel ($(setting LAUNCHPAD_CHANNEL_ID)): end it first"
    install -d -m 0755 -o root -g root "$ETC"
    umask 077
    ANSWER="$(ledger register --emit-key "$@")" || { printf '%s\n' "$ANSWER" | field message >&2; die "the channel was not registered"; }
    CHANNEL_ID="$(printf '%s' "$ANSWER" | field channel_id)"
    [ -n "$CHANNEL_ID" ] || die "the channel was not registered"
    printf '%s\n' "$(printf '%s' "$ANSWER" | field key)" >"$ETC/channel-key.new"
    chmod 0600 "$ETC/channel-key.new"; chown root:root "$ETC/channel-key.new"
    mv -f "$ETC/channel-key.new" "$ETC/channel-key"
    write_env "$CHANNEL_ID" "$(printf '%s' "$ANSWER" | field agent_id)" \
      "$(printf '%s' "$ANSWER" | field app_id)" "$(printf '%s' "$ANSWER" | field tenant_key)"
    ANSWER=""
    echo "feishu-channel: channel $CHANNEL_ID registered; its key is in $ETC/channel-key (root only, not shown)"
    bash "$ROOT/scripts/install_feishu_channel.sh" --root "$ROOT"
    [ -n "$(setting FEISHU_TENANT_KEY)" ] || echo "feishu-channel: no organization yet — the bot answers nobody. Write to it once in Feishu, read the organization from 'journalctl -u launchpad-feishu', then: feishu-channel.sh set-tenant --tenant-key <key>"
    ;;
  set-tenant)
    [ "$(id -u)" = 0 ] || die "run as root"
    CHANNEL_ID="$(setting LAUNCHPAD_CHANNEL_ID)"; [ -n "$CHANNEL_ID" ] || die "no channel on this host"
    [ "${1:-}" = "--tenant-key" ] && [ -n "${2:-}" ] || die "set-tenant --tenant-key <organization key>"
    ledger set-tenant --channel "$CHANNEL_ID" --tenant-key "$2" >/dev/null || die "the organization was not set (already set to another one?)"
    write_env "$CHANNEL_ID" "$(setting LAUNCHPAD_AGENT_ID)" "$(setting FEISHU_APP_ID)" "$2"
    systemctl restart launchpad-feishu.service
    echo "feishu-channel: organization set; the process was restarted"
    ;;
  end)
    [ "$(id -u)" = 0 ] || die "run as root"
    CHANNEL_ID="$(setting LAUNCHPAD_CHANNEL_ID)"; [ -n "$CHANNEL_ID" ] || die "no channel on this host"
    systemctl disable --now launchpad-feishu.service launchpad-feishu-secret.service 2>/dev/null || true
    ledger end --channel "$CHANNEL_ID"
    rm -f "$ETC/channel-key" "$SECRET_DIR/app-secret"
    mv -f "$ETC/channel.env" "$ETC/channel.env.ended"
    case "$STATE_DIR" in */launchpad-feishu*) rm -rf "$STATE_DIR" ;; esac   # the process's own store, nothing else
    echo "feishu-channel: channel $CHANNEL_ID ended — its key and every binding are over, the process is stopped and its store removed."
    echo "feishu-channel: now reset the application secret in the chat platform's developer console."
    ;;
  restart)
    [ "$(id -u)" = 0 ] || die "run as root"
    systemctl restart launchpad-feishu-secret.service
    systemctl is-active --quiet launchpad-feishu.service || systemctl restart launchpad-feishu.service
    echo "feishu-channel: the application secret was fetched again and the process restarted"
    ;;
  status)
    echo "channel: $(setting LAUNCHPAD_CHANNEL_ID || true)  agent: $(setting LAUNCHPAD_AGENT_ID || true)  application: $(setting FEISHU_APP_ID || true)  organization: $(setting FEISHU_TENANT_KEY || true)"
    systemctl is-active launchpad-feishu-secret.service launchpad-feishu.service || true
    ;;
  list) ledger list ;;
  bindings)
    ledger bindings "$@"
    ;;
  *) die "unknown action: $ACTION (register | set-tenant | end | restart | status | list | bindings)" ;;
esac
