#!/usr/bin/env bash
# Walks the browser-driven acceptance items on the local environment (env.sh up), with the
# runner as it is: run.py against the console's address, the realm behind the stand-in entry,
# and the stand-in for COA's API.
#
#   walk.sh [run.py arguments]        without --items etc.: the nine items in round order, then teardown
#
# Who signs in (all synthetic, made by the harness): the realm's administrator of COA, whose
# initial password is temporary (the first walk chooses one and remembers that it did); the
# console's built-in administrator, who approves accounts at their first sign-in; and a user
# without any grant for item 9 (VIEWER, default the one whose password is temporary too).
# After a walk that changed passwords, `env.sh down && env.sh up` starts from scratch.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
eval "$("$HERE/env.sh" vars | sed 's/^/L_/')"
# The console's built-in (emergency) administrator: the one place its name is taken from. It is
# whatever the harness starts the console with, so a rename there is followed here.
CONSOLE_ADMIN="${CONSOLE_ADMIN:-$(sed -n 's/^ *export LAUNCHPAD_AUTH_USERNAME=\([A-Za-z0-9._-]*\).*$/\1/p' "$HERE/../../../../launchpad/tests/e2e/oidc-local/env.sh" | head -1)}"
[ -n "$CONSOLE_ADMIN" ] || { echo "the harness does not say what the console's built-in administrator is called; set CONSOLE_ADMIN" >&2; exit 2; }
CHOSEN="Chosen-Admin-Password-1"
VIEWER="${VIEWER:-erin@example.com}"
export NO_PROXY='*' E2E_ADMIN_USER=coa.admin@example.com
if [ -e "$L_STATE/admin-password-chosen" ]; then
  export E2E_ADMIN_PASSWORD="$CHOSEN"
else
  E2E_ADMIN_PASSWORD="$(cat "$L_SECRETS/coa-admin-password")"; export E2E_ADMIN_PASSWORD E2E_ADMIN_NEW_PASSWORD="$CHOSEN"
fi
E2E_CONSOLE_PASSWORD="$(cat "$L_SECRETS/launchpad-admin-password")"
E2E_VIEWER_PASSWORD="$(VIEWER="$VIEWER" python3 -c 'import json, os, sys; print(json.load(open(sys.argv[1]))[os.environ["VIEWER"]]["password"])' "$L_STATE/users.json")"
export E2E_CONSOLE_USER="$CONSOLE_ADMIN" E2E_CONSOLE_PASSWORD E2E_CONSOLE_WORKSPACE=default
# A user whose password was temporary chose this one in an earlier walk that got as far as item 9.
if [ -e "$L_STATE/viewer-password-chosen-$VIEWER" ]; then E2E_VIEWER_PASSWORD="Chosen-Viewer-Password-1"; fi
export E2E_VIEWER_USER="$VIEWER" E2E_VIEWER_PASSWORD E2E_VIEWER_NEW_PASSWORD="Chosen-Viewer-Password-1"
# The test data is named, not made: the stand-in "scans" whatever it is told.
export E2E_GLUE_CATALOG_ID=000000000000 E2E_GLUE_REGION=cn-northwest-1 \
  E2E_GLUE_DATABASE="${L_PREFIX}_${L_ENVNAME}_e2e_retail_en" E2E_ZH_GLUE_DATABASE="${L_PREFIX}_${L_ENVNAME}_e2e_retail_zh" \
  E2E_ZH_NAMES=ascii E2E_JDBC_HOST=e2e-pg.example.internal E2E_JDBC_DATABASE=e2esupply \
  E2E_JDBC_SECRET_ARN="arn:aws-cn:secretsmanager:cn-northwest-1:000000000000:secret:${L_PREFIX}/${L_ENVNAME}/e2e/jdbc-supply-AbCdEf"
export E2E_T_SCAN=120 E2E_T_INDUCTION=120 E2E_T_ANSWER=60 E2E_T_DOCS=120
# The external MCP client's id (item 7): a deployment keeps it in a parameter the runner reads;
# here there is no AWS, and the realm was made by the initializer, whose constant it is.
E2E_MCP_CLIENT_ID="$(PYTHONPATH="$HERE/../../../idp/init" python3 -c 'import idp_init; print(idp_init.DEFAULT_CLIENT_ID)')"
export E2E_MCP_CLIENT_ID

case " $* " in
  *" --items "*|*" --round "*|*" --teardown "*|*" --summary "*|*" --drop "*) ;;
  *) set -- "$@" --items 2,3,4,5,8,6,7,9,12 --expect 2,3,4,5,8,6,7,9,12 --teardown ;;   # the default walk
esac
status=0
python3 "$HERE/../../run.py" --prefix "$L_PREFIX" --env "$L_ENVNAME" --region cn-northwest-1 \
  --base-url "$L_KC_ORIGIN" --console-url "$L_LP_ORIGIN" --ca-file "$L_CA_FILE" \
  --evidence-dir "${E2E_EVIDENCE_DIR:-$L_STATE/evidence}" --execute "$@" || status=$?
# The realm keeps the password the first sign-in chose, whatever else the walk did: item 2 says
# whether it was asked for one (so the first walk on a fresh environment includes item 2).
python3 - "${E2E_EVIDENCE_DIR:-$L_STATE/evidence}" "$L_STATE/admin-password-chosen" \
    "$L_STATE/viewer-password-chosen-$VIEWER" "$(cat "$L_STATE/users.json")" "$VIEWER" <<'PY'
import json
import pathlib
import sys

evidence, admin_marker, viewer_marker, users, viewer = sys.argv[1:6]
asked = "the identity provider asked for a new password at this sign-in (first sign-in)"
for result in pathlib.Path(evidence).glob("*/item02/attempt-*/result.json"):
    seen = json.loads(result.read_text()).get("observations", [])
    if any(o.get("name") == asked and o.get("value") is True for o in seen):
        pathlib.Path(admin_marker).touch()
# The user of item 9: once it signed in, a temporary password has been replaced by the chosen one.
signed_in = "non-admin user can sign in to the console"
if json.loads(users).get(viewer, {}).get("temporary"):
    for result in pathlib.Path(evidence).glob("*/item09/attempt-*/result.json"):
        checks = json.loads(result.read_text()).get("checks", [])
        if any(c.get("name") == signed_in and c.get("status") == "pass" for c in checks):
            pathlib.Path(viewer_marker).touch()
PY
exit "$status"
