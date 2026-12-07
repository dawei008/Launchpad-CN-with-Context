#!/usr/bin/env bash
# API smoke for the Launchpad-CN console. Read-only; prints one line per probe.
#   LAUNCHPAD_E2E_BASE_URL   https://<host>:8443          REQUIRED — no default target
#   LAUNCHPAD_E2E_FROZEN_HOSTS  hosts of the frozen environment(s); a base URL on one is refused
#   LAUNCHPAD_E2E_ENV_NAME   the environment under test (its EnvName)  REQUIRED — credential
#                            names carry it; the frozen environments are refused
#   LAUNCHPAD_E2E_MODEL_PROVIDER  the model provider registered there (e.g. litellm)  REQUIRED —
#                            nothing is built in
#   LAUNCHPAD_E2E_PASSWORD   console admin password — env only, never echoed
set -u
: "${LAUNCHPAD_E2E_BASE_URL:?name the console under test explicitly (https://<host>:8443); there is no default target}"
BASE="${LAUNCHPAD_E2E_BASE_URL%/}"
# Same refusals as cn/target.ts: the placeholder address, and every
# host recorded as frozen on this machine.
BASE_HOST="${BASE#*://}"; BASE_HOST="${BASE_HOST%%[:/]*}"
FROZEN_HOSTS="${LAUNCHPAD_E2E_FROZEN_HOSTS:-}"
for frozen in 198.51.100.10 ${FROZEN_HOSTS//,/ }; do
  if [ "${BASE_HOST,,}" = "${frozen,,}" ]; then
    echo "LAUNCHPAD_E2E_BASE_URL points at $BASE_HOST, a placeholder or frozen environment — refused" >&2
    exit 2
  fi
done
# Same rule as cn/target.ts::requireEnvName. The account's Identity vault is shared, and a
# credential without a suffix (`launchpad-<provider>`) is another environment's.
ENV_NAME="${LAUNCHPAD_E2E_ENV_NAME:-}"
case "$ENV_NAME" in
  ""|default) echo "LAUNCHPAD_E2E_ENV_NAME is '${ENV_NAME}': name the environment under test (e.g. v3); there is no default and the frozen environments are refused" >&2; exit 2 ;;
esac
if ! [[ "$ENV_NAME" =~ ^[a-z][a-z0-9]{0,2}$ ]]; then
  echo "LAUNCHPAD_E2E_ENV_NAME must be 1-3 lowercase letters or digits" >&2; exit 2
fi
# the model gateway an administrator registered (cn/target.ts::gatewayProvider): no default
MODEL_PROVIDER="${LAUNCHPAD_E2E_MODEL_PROVIDER:-}"
if ! [[ "$MODEL_PROVIDER" =~ ^[a-z][a-z0-9-]{0,31}$ ]]; then
  echo "LAUNCHPAD_E2E_MODEL_PROVIDER is '${MODEL_PROVIDER}': name the model provider registered in the environment under test (e.g. litellm); no provider is built in, so there is no default" >&2; exit 2
fi
MODEL_CREDENTIAL="launchpad-${MODEL_PROVIDER}-${ENV_NAME}"
# the built-in administrator (backend: core/config.BUILTIN_ADMIN_USERNAME); never `admin`
USER_NAME="${LAUNCHPAD_E2E_USERNAME:-local-admin}"
: "${LAUNCHPAD_E2E_PASSWORD:?set LAUNCHPAD_E2E_PASSWORD in-process (e.g. from SSM), never in a file}"
JAR="$(mktemp)"; trap 'rm -f "$JAR"' EXIT
fail=0
ok()   { printf 'PASS  %-44s %s\n' "$1" "$2"; }
bad()  { printf 'FAIL  %-44s %s\n' "$1" "$2"; fail=1; }
get()  { curl -sk -b "$JAR" -w '\n%{http_code}' "$BASE$1"; }

code=$(curl -sk -o /dev/null -w '%{http_code}' "$BASE/")
[ "$code" = 200 ] && ok "GET /" "$code" || bad "GET /" "$code"

body=$(curl -sk -c "$JAR" -H 'content-type: application/json' -w '\n%{http_code}' \
  --data-binary "$(jq -cn --arg u "$USER_NAME" --arg p "$LAUNCHPAD_E2E_PASSWORD" '{username:$u,password:$p}')" \
  "$BASE/api/auth/login")
code=${body##*$'\n'}
[ "$code" = 200 ] && ok "POST /api/auth/login" "$code role=$(printf '%s' "${body%$'\n'*}" | jq -r .role)" || bad "POST /api/auth/login" "$code"

body=$(get /api/auth/status); code=${body##*$'\n'}
[ "$(printf '%s' "${body%$'\n'*}" | jq -r .authenticated)" = true ] && ok "GET /api/auth/status" "authenticated" || bad "GET /api/auth/status" "$code"

body=$(get /api/capabilities); feats=$(printf '%s' "${body%$'\n'*}" | jq -c .features)
# Known feature lists: the ten kept modules, 12 (+ evaluation, optimization) and
# 13 (12 + policy — the default on a host with the Cedar engine registered). When
# LAUNCHPAD_E2E_FEATURES is set (a JSON array) it is the only accepted list.
want="${LAUNCHPAD_E2E_FEATURES:-}"
want10='["agents","chat","registry","memory","knowledge_bases","identity","gateway","observability","workspaces","users"]'
want12='["agents","chat","registry","memory","knowledge_bases","identity","gateway","observability","workspaces","users","evaluation","optimization"]'
want13='["agents","chat","registry","memory","knowledge_bases","identity","gateway","observability","workspaces","users","evaluation","optimization","policy"]'
if [ -n "$want" ]; then
  [ "$(printf '%s' "$feats" | jq -S .)" = "$(printf '%s' "$want" | jq -S .)" ] && ok "GET /api/capabilities" "$(printf '%s' "$feats" | jq length) features (LAUNCHPAD_E2E_FEATURES)" || bad "GET /api/capabilities" "$feats (want LAUNCHPAD_E2E_FEATURES=$want)"
elif [ "$(printf '%s' "$feats" | jq -S .)" = "$(printf '%s' "$want13" | jq -S .)" ]; then ok "GET /api/capabilities" "13 features (12 + policy)"
elif [ "$(printf '%s' "$feats" | jq -S .)" = "$(printf '%s' "$want12" | jq -S .)" ]; then ok "GET /api/capabilities" "12 features (evaluation + optimization)"
elif [ "$(printf '%s' "$feats" | jq -S .)" = "$(printf '%s' "$want10" | jq -S .)" ]; then ok "GET /api/capabilities" "10 features (the ten kept modules)"
else bad "GET /api/capabilities" "$feats"; fi

body=$(get /api/workspaces); st=$(printf '%s' "${body%$'\n'*}" | jq -r '.workspaces[] | select(.is_default) | .bootstrap_status')
[ "$st" = ready ] && ok "GET /api/workspaces" "default bootstrap_status=ready" || bad "GET /api/workspaces" "$st"

for p in /api/agents /api/system-agents /api/identity/connections /api/governance/gateways /api/tools \
         /api/registry/records /api/knowledge-bases /api/memory/overview /api/memory/resources \
         /api/observability/dashboard /api/overview; do
  body=$(get "$p"); code=${body##*$'\n'}
  [ "$code" = 200 ] && ok "GET $p" "$code $(printf '%s' "${body%$'\n'*}" | head -c 60 | tr '\n' ' ')…" || bad "GET $p" "$code"
done

body=$(get /api/identity/connections)
printf '%s' "${body%$'\n'*}" | jq -e --arg name "$MODEL_CREDENTIAL" '.connections[] | select(.name==$name and .kind=="api_key")' >/dev/null \
  && ok "identity provider $MODEL_CREDENTIAL" "present (api_key)" || bad "identity provider $MODEL_CREDENTIAL" "missing"

body=$(get /api/governance/gateways)
# the bootstrap creates the gateway and no target (the platform ships no tool of its own): the
# probe is the gateway itself; what is attached to it is the environment's business
printf '%s' "${body%$'\n'*}" | jq -e '.gateways[0] | select((.id // "") != "")' >/dev/null \
  && ok "platform gateway" "present" || bad "platform gateway" "missing"

exit $fail
