#!/usr/bin/env bash
# Rotate the built-in administrator's password on a running Launchpad host.
#
#   sudo scripts/rotate-admin-password.sh [--parameter <ssm-name>] [--dry-run]
#
# The password lives in an SSM SecureString (the host stack's ConsolePasswordParameter).
# A host reads it ONCE, at first boot, into /etc/launchpad/env; scripts/host-update.sh
# never reads it again. So a rotation is two steps:
#
#   1. the operator writes the new password into that parameter (from a machine that may:
#      `aws ssm put-parameter --name <name> --type SecureString --overwrite --value …`,
#      a generated secret — e.g. `openssl rand -base64 30`);
#   2. this script, on the host, as root: reads the parameter with the instance role,
#      checks the value against the rule the backend enforces in production (at least 20
#      characters, at least 8 different, two kinds of character, not the user name —
#      app/core/config.py admin_password_problem), rewrites the one line
#      LAUNCHPAD_AUTH_PASSWORD= of /etc/launchpad/env, restarts the backend and proves the
#      result: the new password signs in, the old one does not.
#
# What changes for whom: only the built-in administrator. Its session cookie carries a
# digest of the password, so every administrator session opened with the old password
# stops working at the restart. Accounts of the identity provider and /v1 access credentials are
# not touched (their sessions survive the restart: the session secret does not change).
#
# Nothing is changed when the parameter still holds the current password, or holds one
# the backend would refuse. If the backend does not come back healthy with the new
# password, the previous env file is put back and the backend restarted on it.
#
# The password is never printed, never passed on a command line (not to sed, curl or
# python: a process's arguments are readable by every user of the host) and never
# written anywhere but the env file (root, 0600) and its one previous copy.
#
# Test / ops knobs: LAUNCHPAD_ENV_FILE, LAUNCHPAD_BOOTSTRAP_ENV, LAUNCHPAD_BACKEND_UNIT,
# LAUNCHPAD_HEALTH_TIMEOUT (seconds, default 180), LAUNCHPAD_BACKEND_URL.
set -Eeuo pipefail

ENV_FILE="${LAUNCHPAD_ENV_FILE:-/etc/launchpad/env}"
BOOTSTRAP_ENV="${LAUNCHPAD_BOOTSTRAP_ENV:-/etc/launchpad/bootstrap.env}"
BACKEND_UNIT="${LAUNCHPAD_BACKEND_UNIT:-launchpad-backend}"
HEALTH_TIMEOUT="${LAUNCHPAD_HEALTH_TIMEOUT:-180}"
BACKEND_URL="${LAUNCHPAD_BACKEND_URL:-http://127.0.0.1:8000}"
PARAMETER=""
DRY_RUN=0

die() { printf 'rotate-admin-password: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --parameter) PARAMETER="${2:-}"; [ -n "$PARAMETER" ] || die "--parameter needs a value"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,36p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

[ "$(id -u)" = 0 ] || die "run as root (sudo): $ENV_FILE and systemctl need it"
[ -r "$ENV_FILE" ] || die "$ENV_FILE is not readable — this does not look like a Launchpad host"

# The value of KEY in an env file (last line wins), or nothing. Never echoed by callers
# for the password key.
env_value() { grep -E "^$2=" "$1" | tail -1 | cut -d= -f2- || true; }

# >>> environment guard
# This host's environment — no default. scripts/env_guard.py holds the same lists
# (scripts/tests/test_env_guard.py fails when a copy drifts).
FROZEN_ENV_NAMES="default"
RESERVED_ENV_NAMES="kb"
HOST_ENV_NAME="$(env_value "$ENV_FILE" LAUNCHPAD_ENV_NAME)"
if [ -z "$HOST_ENV_NAME" ]; then
  die "LAUNCHPAD_ENV_NAME is empty in $ENV_FILE: every resource name ends in -<name>, so an empty name is refused; there is no default"
fi
for word in $FROZEN_ENV_NAMES $RESERVED_ENV_NAMES; do
  [ "$HOST_ENV_NAME" != "$word" ] || die "LAUNCHPAD_ENV_NAME '$HOST_ENV_NAME' is a frozen or reserved environment"
done
[[ "$HOST_ENV_NAME" =~ ^[a-z][a-z0-9]{0,2}$ ]] ||
  die "LAUNCHPAD_ENV_NAME '$HOST_ENV_NAME' is not an environment name (1-3 lowercase letters/digits, the first a letter)"
unset word
# <<< environment guard

REGION="$(env_value "$ENV_FILE" LAUNCHPAD_REGION)"
[ -n "$REGION" ] || die "$ENV_FILE has no LAUNCHPAD_REGION"
USERNAME="$(env_value "$ENV_FILE" LAUNCHPAD_AUTH_USERNAME)"
[ -n "$USERNAME" ] || die "$ENV_FILE has no LAUNCHPAD_AUTH_USERNAME"
grep -qE '^LAUNCHPAD_AUTH_PASSWORD=' "$ENV_FILE" || die "$ENV_FILE has no LAUNCHPAD_AUTH_PASSWORD line"
if [ -z "$PARAMETER" ] && [ -r "$BOOTSTRAP_ENV" ]; then
  # written by the first boot: the host stack's ConsolePasswordParameter (a name)
  PARAMETER="$(env_value "$BOOTSTRAP_ENV" LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER)"
fi
[ -n "$PARAMETER" ] || die "no parameter name: $BOOTSTRAP_ENV does not name one; pass --parameter <ssm-name>"
[[ "$PARAMETER" =~ ^[A-Za-z0-9_.-]+$ ]] || die "the parameter name must be a flat SSM name (letters, digits, '_', '.', '-')"

echo "environment $HOST_ENV_NAME · administrator '$USERNAME' · parameter $PARAMETER ($REGION)"

NEW_PASSWORD="$(aws ssm get-parameter --name "$PARAMETER" --with-decryption \
  --query Parameter.Value --output text --region "$REGION")" ||
  die "the parameter $PARAMETER could not be read with the instance role"
OLD_PASSWORD="$(env_value "$ENV_FILE" LAUNCHPAD_AUTH_PASSWORD)"

# The backend's own rule (app/core/config.py admin_password_problem; a consistency test
# keeps the two in step). The password arrives on stdin, the user name as an argument.
PROBLEM="$(printf '%s' "$NEW_PASSWORD" | python3 -I -c '
import sys
password, username = sys.stdin.read(), sys.argv[1]
problem = ""
if len(password) < 20:
    problem = "it has fewer than 20 characters"
elif len(set(password)) < 8:
    problem = "it uses fewer than 8 different characters"
elif sum((any(c.islower() for c in password), any(c.isupper() for c in password),
          any(c.isdigit() for c in password), any(not c.isalnum() for c in password))) < 2:
    problem = "it uses only one kind of character (letters of one case, or only digits)"
elif username.strip() and username.strip().lower() in password.lower():
    problem = "it contains the administrator'"'"'s user name"
elif "\n" in password or "\r" in password:
    problem = "it contains a line break"
print(problem)
' "$USERNAME")" || die "the password rule could not be checked"
[ -z "$PROBLEM" ] || die "the password in $PARAMETER is refused: $PROBLEM. Nothing was changed; store a generated secret (e.g. openssl rand -base64 30) and run again"

if [ "$NEW_PASSWORD" = "$OLD_PASSWORD" ]; then
  echo "unchanged — $PARAMETER holds the password the host already uses; nothing to rotate"
  exit 0
fi
if [ "$DRY_RUN" = 1 ]; then
  echo "dry run: $PARAMETER holds a new, acceptable password; a real run would rewrite $ENV_FILE and restart $BACKEND_UNIT"
  exit 0
fi

# One sign-in attempt for the built-in administrator; prints the HTTP status only. The
# JSON body is built by python from the environment of THAT process and reaches curl on
# stdin — never an argument.
sign_in_status() {   # <password>
  ROTATE_USERNAME="$USERNAME" ROTATE_PASSWORD="$1" python3 -I -c '
import json, os
print(json.dumps({"username": os.environ["ROTATE_USERNAME"], "password": os.environ["ROTATE_PASSWORD"]}))
' | curl --silent --output /dev/null --write-out '%{http_code}' --max-time 15 \
      --header 'Content-Type: application/json' --data-binary @- "$BACKEND_URL/api/auth/login" || true
}
wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  until curl -fsS -o /dev/null --max-time 5 "$BACKEND_URL/api/health"; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 3
  done
}

# The new env file: the same lines, the one password line replaced. Written next to the
# old one (same filesystem, so the rename is atomic) at 0600 before any byte goes in.
PREVIOUS="$ENV_FILE.prev"
NEXT="$(mktemp "$ENV_FILE.XXXXXX")"
trap 'rm -f "$NEXT"' EXIT
chmod 0600 "$NEXT"
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    LAUNCHPAD_AUTH_PASSWORD=*) printf 'LAUNCHPAD_AUTH_PASSWORD=%s\n' "$NEW_PASSWORD" ;;
    *) printf '%s\n' "$line" ;;
  esac
done <"$ENV_FILE" >"$NEXT"
[ "$(grep -c '^LAUNCHPAD_AUTH_PASSWORD=' "$NEXT")" = 1 ] || die "the rewritten env file does not have exactly one password line; nothing was changed"
cp -p "$ENV_FILE" "$PREVIOUS" && chmod 0600 "$PREVIOUS"
chown --reference="$ENV_FILE" "$NEXT"
mv -f "$NEXT" "$ENV_FILE"
trap - EXIT

roll_back() {
  echo "putting the previous $ENV_FILE back and restarting $BACKEND_UNIT" >&2
  mv -f "$PREVIOUS" "$ENV_FILE"
  systemctl restart "$BACKEND_UNIT" || true
  wait_healthy || echo "WARNING: the backend is not healthy on the previous password either — inspect journalctl -u $BACKEND_UNIT" >&2
}

systemctl restart "$BACKEND_UNIT"
if ! wait_healthy; then
  roll_back
  die "the backend did not become healthy with the new password within ${HEALTH_TIMEOUT}s; the previous password is in force again"
fi
NEW_STATUS="$(sign_in_status "$NEW_PASSWORD")"
OLD_STATUS="$(sign_in_status "$OLD_PASSWORD")"
if [ "$NEW_STATUS" != 200 ]; then
  roll_back
  die "the new password does not sign in (HTTP $NEW_STATUS); the previous password is in force again"
fi
[ "$OLD_STATUS" = 401 ] || die "the old password is not refused (HTTP $OLD_STATUS) although the new one signs in — inspect the service"
# the rotation is proven: the copy with the old password has no further use
rm -f "$PREVIOUS"
unset NEW_PASSWORD OLD_PASSWORD
echo "rotated: the new password signs in (200), the old one is refused (401)."
echo "Every administrator session opened with the old password ended at the restart; other accounts are not affected."
