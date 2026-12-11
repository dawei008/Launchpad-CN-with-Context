#!/usr/bin/env bash
# The walk on the local console as a step of the repository's gate (tools/check/gates.py, section
# lp-verify): the browser-driven acceptance items against the real console of this checkout and a
# real Keycloak, where tests/ only has hand-written stand-ins.
#
#   gate.sh [--evidence DIR] [walk.sh arguments]
#       build the Keycloak image, env.sh up, walk.sh (by default the nine items and teardown), down;
#       --evidence: copy the walk's evidence (results, screenshots) to DIR before the state goes
#
# Every run is its own: its containers, its image tag and its state directory carry a suffix made
# for the run, and it takes a port shift nobody holds (one of the harness's ten, a lock file per
# shift, every port checked free), so it runs beside another walk, a person's env.sh and the
# identity provider's own local gate. Whatever happens, it removes what it made and then checks
# that nothing of it is left.
#
# Needs launchpad/frontend/dist and a synced launchpad/backend (the gate's lp-setup and make verify
# leave both), nginx, and python3 with playwright and chromium. Without Docker or nginx it does not
# walk: it says so and exits 77, which the gate records as a step that did not run.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
SKIP=77
KEEP=""
if [ "${1:-}" = --evidence ]; then KEEP="$2"; shift 2; fi

skip() { echo "console walk: not run: $*" >&2; exit "$SKIP"; }
command -v docker >/dev/null 2>&1 || skip "docker is not installed"
docker info >/dev/null 2>&1 || skip "the Docker daemon does not answer (docker info)"
command -v nginx >/dev/null 2>&1 || skip "nginx is not installed"
[ -s "$REPO/launchpad/frontend/dist/index.html" ] || { echo "console walk: launchpad/frontend/dist is not built" >&2; exit 2; }

RUN="cw$(date +%s)$$"
NAME="coa-e2e-walk-$RUN"
IMAGE="$NAME-keycloak:local"
STATE="${TMPDIR:-/tmp}/$RUN"
LOCKS="${COA_E2E_WALK_LOCKS:-/tmp/coa-e2e-walk-locks}"

ports_of() {  # the harness's ports at a shift (launchpad/tests/e2e/oidc-local/env.sh)
  local s=$1
  echo $((28443 + s)) $((28444 + s)) $((28080 + s)) $((28900 + s)) $((28432 + s)) $((28800 + s)) $((28801 + s)) $((28446 + s))
}
free() { local p; for p in "$@"; do ss -ltnH "sport = :$p" 2>/dev/null | grep -q . && return 1; done; return 0; }

mkdir -p "$LOCKS"
SHIFT=""
for s in 0 10 20 30 40 50 60 70 80 90; do
  exec {lock}>"$LOCKS/shift-$s.lock"
  if flock -n "$lock" && free $(ports_of "$s"); then SHIFT=$s; break; fi
  exec {lock}>&-
done
[ -n "$SHIFT" ] || { echo "console walk: every port shift is held or its ports are in use" >&2; exit 1; }

export OIDC_E2E_STATE="$STATE" OIDC_E2E_PORT_SHIFT="$SHIFT" \
  OIDC_E2E_PG_NAME="$NAME-pg" OIDC_E2E_KC_NAME="$NAME-kc" OIDC_E2E_KC_IMAGE="$IMAGE"

cleanup() {
  local left=""
  "$HERE/env.sh" down >/dev/null 2>&1 || true
  docker rm -f -v "$NAME-pg" "$NAME-kc" >/dev/null 2>&1 || true
  docker rmi -f "$IMAGE" >/dev/null 2>&1 || true
  rm -rf "$STATE"
  sleep 1
  for n in "$NAME-pg" "$NAME-kc"; do docker container inspect "$n" >/dev/null 2>&1 && left="$left container:$n"; done
  docker image inspect "$IMAGE" >/dev/null 2>&1 && left="$left image:$IMAGE"
  [ -e "$STATE" ] && left="$left dir:$STATE"
  free $(ports_of "$SHIFT") || left="$left ports of shift $SHIFT"
  if [ -n "$left" ]; then echo "console walk: cleanup incomplete:$left" >&2; return 1; fi
  echo "console walk: cleaned up: no container, image, state directory or listener of run $RUN left"
}

echo "console walk: run $RUN, port shift $SHIFT, state $STATE"
status=0
docker build --network host -q -t "$IMAGE" "$REPO/coa/idp/keycloak" >/dev/null || status=$?
if [ "$status" -eq 0 ]; then "$HERE/env.sh" up || status=$?; fi
if [ "$status" -eq 0 ]; then
  E2E_EVIDENCE_DIR="$STATE/evidence" "$HERE/walk.sh" "$@" || status=$?
  if [ -n "$KEEP" ] && [ -d "$STATE/evidence" ]; then
    mkdir -p "$KEEP" && cp -r "$STATE/evidence/." "$KEEP/"
    # what the stand-in was asked (a route it does not answer is marked "unknown") and the console's log
    cp "$STATE/coa-requests.jsonl" "$STATE/backend.log" "$KEEP/" 2>/dev/null || true
  fi
  # what the walk found, kept in the gate's log: the state directory goes with the cleanup
  python3 - "$STATE/evidence" <<'PY' || true
import json
import pathlib
import sys

for result in sorted(pathlib.Path(sys.argv[1]).glob("*/item*/attempt-*/result.json")):
    data = json.loads(result.read_text())
    failed = [c["name"] for c in data.get("checks", []) if c.get("status") != "pass"]
    why = f" — {data.get('reason')}" if data.get("status") != "pass" and data.get("reason") else ""
    print(f"  {result.parent.parent.name}: {data.get('status')}{why}" + (f" (failed: {'; '.join(failed)})" if failed else ""))
PY
fi
if ! cleanup && [ "$status" -eq 0 ]; then status=1; fi
echo "console walk: exit $status"
exit "$status"
