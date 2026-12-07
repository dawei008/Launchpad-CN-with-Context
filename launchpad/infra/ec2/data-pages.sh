#!/usr/bin/env bash
# What the console's data pages need from the host — sourced (never executed) by
#   infra/ec2/bootstrap-host.sh   first boot, before the nginx site is rendered
#   scripts/host-update.sh        every update, before its nginx step (12)
#
#   refresh_data_pages <env-file> [state-dir] [run-hook] [attempts]
#
# The data pages (frontend/src/coa-shell/README.md) are COA's pages inside the console. They
# read /runtime-config.json at the console's address and call COA's API through the console's
# address with the console's session and nothing else (infra/ec2/nginx-site.sh forwards a
# fixed list of paths to COA's entry, each after the back end named the session's token —
# docs/cn/interfaces/deploy.md §11.0). Both follow from two deployment parameters of the
# host stack — CoaEntryOrigin and DataPagesClientId — which the template keeps in ONE SSM
# parameter, /launchpad/<EnvName>/data-pages:
#     {"entryOrigin": "https://<entry address>:<port>", "clientId": "coa-mcp-cli"}
# (a String, not a secret; the instance role may read exactly this one). Reading it here,
# rather than passing it through UserData, costs the first-boot stub nothing and lets a
# changed parameter reach a running host on its next update.
#
#   <env-file>   /etc/launchpad/env: LAUNCHPAD_ENV_NAME, LAUNCHPAD_REGION and
#                LAUNCHPAD_OIDC_ISSUER (the issuer the console itself signs in at — the back
#                end gets the pages' token from the same realm)
#   [state-dir]  /etc/nginx/launchpad-data-pages (readable by nginx's workers; /etc/launchpad
#                is root-only). Written here, each only when its content changed:
#                  runtime-config.json  what the pages fetch: region; the same-origin paths
#                                       of COA's API and question answering (the only two
#                                       addresses the pages send requests to — a path, never
#                                       another host) and of the CA certificate; and, for
#                                       the MCP page to SHOW to people who set up an MCP
#                                       client of their own: the entry's own MCP address,
#                                       the issuer and COA's public client id. The pages
#                                       themselves sign in nowhere with them
#                  data-pages.env       COA_ENTRY_ORIGIN=…, read by refresh_nginx_site
#   [run-hook]   the caller's command wrapper (host-update's `run`: --dry-run prints)
#   [attempts]   how often a read that fails for another reason than "no such parameter" is
#                tried, 10 s apart (default 1; first boot passes more — the permission the
#                same stack grants may not have reached the instance yet)
#
# Never aborts its caller, always returns 0:
#   the parameter does not exist   → "no data pages"; files of an earlier configuration removed
#   it cannot be read / is unusable → WARNING, the previous files stay
#   no issuer in <env-file>        → WARNING (the data pages need unified sign-in)

DATA_PAGES_DEFAULT_DIR=/etc/nginx/launchpad-data-pages

_data_pages_exec() { "$@"; }

# The value of KEY in an env file (last line wins), or nothing.
_data_pages_env() {   # <file> <key>
  grep -E "^$2=" "$1" | tail -1 | cut -d= -f2- || true
}

# Validate the settings and print the two files' contents, separated by a line of `----`.
# Exit 1 with the reason on stderr when the settings are not usable.
_data_pages_render() {   # <settings-json> <issuer> <region>
  python3 - "$1" "$2" "$3" <<'PY'
import json
import re
import sys

raw, issuer, region = sys.argv[1:4]
try:
    settings = json.loads(raw)
except ValueError:
    sys.exit("the parameter is not JSON")
if not isinstance(settings, dict):
    sys.exit("the parameter is not a JSON object")
origin, client = settings.get("entryOrigin"), settings.get("clientId")
# an origin and nothing else: it is rendered into the nginx site as the one upstream
if not isinstance(origin, str) or not re.fullmatch(
    r"https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?", origin
):
    sys.exit("entryOrigin is not an https origin (https://host[:port])")
if not isinstance(client, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", client):
    sys.exit("clientId is not a client id")
config = {
    "region": region,
    # paths on the console's own address; infra/ec2/nginx-site.sh forwards them to the entry
    # with the token of the console session's user
    "apiEndpoint": "/api/coa/data",
    "agentCoreEndpoint": "/api/coa/agentcore/serve/",
    "entryCaCertificateUrl": "/downloads/coa-entry-ca.pem",
    # shown on the MCP page, never requested by it: an MCP client has no console session
    # and talks to the entry itself, signing in at the provider with COA's public client
    "mcpEndpoint": f"{origin}/agentcore/mcp/",
    "authority": issuer,
    "clientId": client,
}
print(json.dumps(config, indent=2))
print("----")
print(f"COA_ENTRY_ORIGIN={origin}")
PY
}

# Install <content> at <path> (0644) when it differs; prints what happened.
_data_pages_install() {   # <run-hook> <content> <path>
  local run="$1" content="$2" path="$3" staged
  if [ -f "$path" ] && [ "$(cat "$path")" = "$content" ]; then
    echo "  $(basename "$path") unchanged"
    return 0
  fi
  staged="$(mktemp)"
  printf '%s\n' "$content" >"$staged"
  if "$run" install -D -m 0644 "$staged" "$path"; then
    echo "  $(basename "$path") written"
  else
    echo "  WARNING: could not write $path" >&2
  fi
  rm -f "$staged"
}

refresh_data_pages() {
  local env_file="${1:?refresh_data_pages <env-file> [state-dir] [run-hook] [attempts]}"
  local dir="${2:-$DATA_PAGES_DEFAULT_DIR}" run="${3:-_data_pages_exec}" attempts="${4:-1}"
  local env_name region issuer name settings rendered error attempt=1
  if [ ! -r "$env_file" ]; then
    echo "  skipped — no readable $env_file"
    return 0
  fi
  env_name="$(_data_pages_env "$env_file" LAUNCHPAD_ENV_NAME)"
  region="$(_data_pages_env "$env_file" LAUNCHPAD_REGION)"
  issuer="$(_data_pages_env "$env_file" LAUNCHPAD_OIDC_ISSUER)"
  if [ -z "$env_name" ] || [ -z "$region" ]; then
    echo "  skipped — $env_file names no environment or region"
    return 0
  fi
  name="/launchpad/$env_name/data-pages"
  error="$(mktemp)"
  until settings="$(aws ssm get-parameter --name "$name" --region "$region" \
        --query Parameter.Value --output text 2>"$error")"; do
    if ! grep -q ParameterNotFound "$error" && [ "$attempt" -lt "$attempts" ]; then
      attempt=$((attempt + 1))
      sleep "${DATA_PAGES_RETRY_SECONDS:-10}"
      continue
    fi
    if grep -q ParameterNotFound "$error"; then
      echo "  no data pages for this environment ($name does not exist)"
      if [ -e "$dir/data-pages.env" ] || [ -e "$dir/runtime-config.json" ]; then
        "$run" rm -f "$dir/data-pages.env" "$dir/runtime-config.json" \
          && echo "  removed the files of an earlier configuration in $dir"
      fi
    else
      echo "  WARNING: $name could not be read ($(tr -d '\n' <"$error" | cut -c1-200));" \
        "the data pages keep their previous configuration" >&2
    fi
    rm -f "$error"
    return 0
  done
  rm -f "$error"
  if [ -z "$issuer" ]; then
    echo "  WARNING: $name is set but $env_file has no LAUNCHPAD_OIDC_ISSUER — the data pages" \
      "need unified sign-in; nothing written" >&2
    return 0
  fi
  if ! rendered="$(_data_pages_render "$settings" "$issuer" "$region" 2>&1)"; then
    echo "  WARNING: $name is not usable ($rendered); the data pages keep their previous" \
      "configuration" >&2
    return 0
  fi
  _data_pages_install "$run" "${rendered%%$'\n'----*}" "$dir/runtime-config.json"
  _data_pages_install "$run" "${rendered##*----$'\n'}" "$dir/data-pages.env"
  return 0
}
