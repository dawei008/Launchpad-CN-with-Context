# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
# shellcheck shell=bash

# Deployment switches for the shell scripts — the shell twin of
# infra/lib/utils/deployment-switches.ts:
#
#   source "${REPO_ROOT}/scripts/lib/deployment-switches.sh"
#   if coa_switch_enabled query_trace_history; then ...; fi
#   class="$(coa_switch neptune_instance_class)"
#
# Resolution is the same as in CDK: an explicitly set SCL_* variable wins,
# otherwise the default applies. The table below must stay equal to
# DEPLOYMENT_SWITCH_SPECS; infra/test/utils/deployment-switches.test.ts
# compares them. Interface: docs/cn/interfaces/switches.md.
#
# Sourced, not run. Plain bash 3.2 (no associative arrays).

# The partition helpers (coa_partition, coa_dns_suffix, ...) come with this file.
_coa_switches_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=partition.sh source-path=SCRIPTDIR
source "${_coa_switches_dir}/partition.sh"

# context_key|SCL variable|kind|default
# kind: bool or string
_COA_SWITCH_TABLE='
neptune_instance_class|SCL_NEPTUNE_INSTANCE_CLASS|string|db.r7g.large
query_trace_history|SCL_QUERY_TRACE_HISTORY|bool|false
'

_coa_lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# Prints the table row of a context key; returns 1 when the key is unknown.
_coa_switch_row() {
  local row
  while IFS= read -r row; do
    [ -n "$row" ] || continue
    if [ "${row%%|*}" = "$1" ]; then
      printf '%s\n' "$row"
      return 0
    fi
  done <<<"$_COA_SWITCH_TABLE"
  return 1
}

# Every context key, one per line.
coa_switch_keys() {
  local row
  while IFS= read -r row; do
    [ -n "$row" ] && printf '%s\n' "${row%%|*}"
  done <<<"$_COA_SWITCH_TABLE"
  return 0
}

# coa_switch <context_key>
# Prints the resolved value: the SCL_* variable when it is set, otherwise the
# default. Returns 2 (with a message on stderr) for an unknown key or an SCL_*
# value the switch does not accept. Further arguments are ignored.
coa_switch() {
  local key="${1:-}" row env_var kind default raw word
  if ! row="$(_coa_switch_row "$key")"; then
    echo "deployment-switches: unknown switch '$key'" >&2
    return 2
  fi
  IFS='|' read -r _ env_var kind default <<<"$row"
  raw="${!env_var:-}"
  # Trim surrounding whitespace, as the CDK side does.
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  if [ -z "$raw" ]; then
    printf '%s\n' "$default"
    return 0
  fi
  case "$kind" in
    string)
      printf '%s\n' "$raw"
      ;;
    bool)
      word="$(_coa_lower "$raw")"
      case "$word" in
        true | on | yes | 1) printf '%s\n' "true" ;;
        false | off | no | 0) printf '%s\n' "false" ;;
        *)
          echo "deployment-switches: $key ($env_var) must be true or false, got \"$raw\"" >&2
          return 2
          ;;
      esac
      ;;
  esac
}

# coa_switch_enabled <context_key> — success when the switch resolves to true.
# An invalid value is reported on stderr and counts as not enabled; call
# coa_validate_switches first to turn it into a hard error. Further arguments
# are ignored.
coa_switch_enabled() {
  local value
  value="$(coa_switch "$1")" || return 1
  [ "$value" = "true" ]
}

# coa_validate_switches — returns 2 for what the CDK app refuses: an invalid
# SCL_* switch value, a graph_base_uri whose host is an IP address, and a
# query_trace_retention_days that is not a whole number of days from 1 to 90.
# Arguments are ignored.
coa_validate_switches() {
  local key rc=0 raw
  while IFS= read -r key; do
    coa_switch "$key" >/dev/null || rc=2
  done <<<"$(coa_switch_keys)"
  [ "$rc" -eq 0 ] || return "$rc"

  # graph_base_uri with an IP-literal host (bracketed IPv6, or numbers and dots
  # only: dotted, shortened, single decimal or hexadecimal, trailing dot):
  # ontology IRIs built on it appear in API requests, and the API's web ACL
  # blocks URLs that contain an IP address (as in CDK).
  raw="${SCL_GRAPH_BASE_URI:-}"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  if printf '%s' "$raw" | grep -Eiq '^[a-z][a-z0-9+.-]*://([^/?#@]*@)?(\[[^]/?#]*\]|(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}\.?)([:/?#]|$)'; then
    echo "deployment-switches: graph_base_uri \"$raw\" is refused: its host is an IP address" \
      "(SCL_GRAPH_BASE_URI). Use a host name; it need not resolve." >&2
    return 2
  fi

  # Retention of query traces: a whole number of days from 1 to 90, as in CDK
  # (resolveQueryTraceRetentionDays), whether or not query_trace_history is on.
  raw="${SCL_QUERY_TRACE_RETENTION_DAYS:-}"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  if [ -n "$raw" ]; then
    if ! [[ "$raw" =~ ^[0-9]{1,3}$ ]] || [ "$((10#$raw))" -lt 1 ] || [ "$((10#$raw))" -gt 90 ]; then
      echo "deployment-switches: query_trace_retention_days (SCL_QUERY_TRACE_RETENTION_DAYS)" \
        "must be a whole number of days from 1 to 90, got \"$raw\"" >&2
      rc=2
    fi
  fi
  return "$rc"
}

# Guard for the query trace history (deployment switch query_trace_history,
# docs/cn/interfaces/query-trace-history.md section 9.5), run by deploy.sh and
# deploy-serve.sh before anything is built or deployed.
#
# The switch is off by default and CDK context is not persisted: a deployment
# says on every run whether the feature is on. The table is retained and
# deletion-protected, so forgetting the variable cannot lose records, but it
# would silently turn the feature off and leave the table outside its stack.
# This function compares what is asked for with what is deployed:
#
#   deploy.sh (mode `full`)
#     - the table is in the serve stack and SCL_QUERY_TRACE_HISTORY is not set:
#       refuse. `true` keeps the feature, an explicit `false` turns it off.
#     - the feature is being turned on and a table of that name already exists
#       outside the stack (kept from an earlier deployment): refuse, because
#       CloudFormation cannot create a table that exists.
#   deploy-serve.sh (mode `serve`)
#     - the switch differs from what is deployed: refuse. That script deploys
#       the serve stack alone; turning the feature on or off also changes the
#       namespace stack (the deletion step's permission) and the entry's
#       runtime-config.json (the `-web` stack).
#
# A deployment that never set the switch and has no such table gets one
# read-only CloudFormation call and no output, and goes on. When the
# deployed state cannot be read, the function does not refuse (the table is
# protected anyway, and a host that may not read the stack must still be able
# to deploy), but it always says so, whatever the variable is.
#
# coa_query_trace_guard <env> <region> <full|serve>
# Returns 0 go on; 1 refused; 2 usage error or an invalid switch value.
coa_query_trace_guard() {
  local env_name="${1:-}" region="${2:-}" mode="${3:-}"
  if [ -z "$env_name" ] || [ -z "$region" ] || { [ "$mode" != "full" ] && [ "$mode" != "serve" ]; }; then
    echo "usage: coa_query_trace_guard <env> <region> <full|serve>" >&2
    return 2
  fi
  local prefix="${SCL_PREFIX:-}"
  if [ -z "$prefix" ]; then
    echo "coa_query_trace_guard: SCL_PREFIX is not set and there is no default prefix: name the deployment" >&2
    return 2
  fi
  local table="${prefix}-${env_name}-query-traces" serve_stack="${prefix}-${env_name}-serve"
  local desired explicit deployed exists count error_file
  desired="$(coa_switch query_trace_history "$region")" || return 2
  explicit="${SCL_QUERY_TRACE_HISTORY:-}"
  explicit="${explicit#"${explicit%%[![:space:]]*}"}"
  error_file="$(mktemp)"

  # Is the table a resource of the serve stack? yes, no or unknown. The AWS
  # CLI's error text is only searched, never shown.
  if count="$(aws cloudformation list-stack-resources --stack-name "$serve_stack" --region "$region" \
    --query "length(StackResourceSummaries[?ResourceType=='AWS::DynamoDB::Table' && PhysicalResourceId=='${table}'])" \
    --output text 2>"$error_file")"; then
    # With text output the CLI applies the query to each page of the answer, so
    # a stack with more than a page of resources gives several counts (a line
    # or a column each): add them up. Anything that is not a count is not an
    # answer this check can read.
    local word total=0 counted=no
    local -a words=()
    deployed=""
    # Split on blanks and line ends, without file-name expansion.
    read -r -a words <<<"${count//[$'\n\t']/ }" || true
    for word in ${words[@]+"${words[@]}"}; do
      if [[ "$word" =~ ^[0-9]+$ ]]; then
        total=$((total + 10#$word))
        counted=yes
      else
        deployed=unknown
      fi
    done
    if [ -z "$deployed" ]; then
      if [ "$counted" != "yes" ]; then
        deployed=unknown
      elif [ "$total" -eq 0 ]; then
        deployed=no
      else
        deployed=yes
      fi
    fi
  elif grep -q "does not exist" "$error_file"; then
    deployed=no # no serve stack yet: a first deployment
  else
    deployed=unknown
  fi

  if [ "$deployed" = "unknown" ]; then
    rm -f "$error_file"
    # Said whatever the variable is: this is the one case the guard exists for
    # and cannot judge. It does not refuse (a host that may not read the stack
    # must still be able to deploy), but it must not be silent either.
    echo "NOTE: query trace history: could not read the resources of stack ${serve_stack}" \
      "(cloudformation:ListStackResources on that stack; docs/cn/interfaces/dev-setup.md section 6.5)," \
      "so this deployment was not compared with what is deployed. Going on." >&2
    if [ "$desired" = "true" ]; then
      echo "  SCL_QUERY_TRACE_HISTORY=true: if the history is not deployed yet and a table ${table} exists outside" \
        "the stack, the serve stack will fail to create it." >&2
    else
      echo "  SCL_QUERY_TRACE_HISTORY is ${explicit:-not set}: if the history IS deployed, this deployment turns it" \
        "off without further notice and leaves the table ${table} (retained, deletion-protected, records intact)" \
        "outside the stack. Set SCL_QUERY_TRACE_HISTORY=true if it is meant to stay on." >&2
    fi
    return 0
  fi

  if [ "$mode" = "serve" ]; then
    rm -f "$error_file"
    if [ "$desired" = "true" ] && [ "$deployed" = "no" ]; then
      echo "ERROR: Refusing to deploy: SCL_QUERY_TRACE_HISTORY=true, but the query trace history is not deployed." >&2
      echo "  deploy-serve.sh updates the serve stack alone. Turning the history on also changes the namespace" >&2
      echo "  stack (the namespace deletion step's permission on the table) and the entry's runtime-config.json (the -web stack)." >&2
      echo "  Use scripts/deploy.sh ${env_name} with SCL_QUERY_TRACE_HISTORY=true." >&2
      return 1
    fi
    if [ "$desired" != "true" ] && [ "$deployed" = "yes" ]; then
      echo "ERROR: Refusing to deploy: the query trace history is deployed (table ${table}), but" \
        "SCL_QUERY_TRACE_HISTORY is ${explicit:-not set}." >&2
      echo "  This deployment would turn it off in the serve stack only. Set SCL_QUERY_TRACE_HISTORY=true to keep it;" >&2
      echo "  to turn it off use scripts/deploy.sh ${env_name} with SCL_QUERY_TRACE_HISTORY=false." >&2
      return 1
    fi
    return 0
  fi

  if [ "$deployed" = "yes" ] && [ -z "$explicit" ]; then
    rm -f "$error_file"
    echo "ERROR: Refusing to deploy: the query trace history is deployed (table ${table}), but" \
      "SCL_QUERY_TRACE_HISTORY is not set." >&2
    echo "  Deployment switches are not remembered between deployments: without the variable this deployment" >&2
    echo "  would turn the history off (the table and its records are kept, outside the stack)." >&2
    echo "  Set SCL_QUERY_TRACE_HISTORY=true to keep it, or SCL_QUERY_TRACE_HISTORY=false to turn it off on purpose." >&2
    return 1
  fi
  if [ "$deployed" = "yes" ] && [ "$desired" != "true" ]; then
    rm -f "$error_file"
    echo "NOTE: SCL_QUERY_TRACE_HISTORY=false: the query trace history is turned off. The table ${table} and its" \
      "records are kept (retained, deletion-protected) and are no longer part of any stack; to remove them see" \
      "docs/cn/interfaces/query-trace-history.md section 9.5."
    return 0
  fi
  if [ "$deployed" = "no" ] && [ "$desired" = "true" ]; then
    # Does a table of that name exist outside the stack?
    if aws dynamodb describe-table --table-name "$table" --region "$region" \
      --query "Table.TableStatus" --output text >/dev/null 2>"$error_file"; then
      exists=yes
    elif grep -q "ResourceNotFoundException" "$error_file"; then
      exists=no
    else
      exists=unknown
    fi
    rm -f "$error_file"
    case "$exists" in
      yes)
        echo "ERROR: Refusing to deploy: SCL_QUERY_TRACE_HISTORY=true, but a table ${table} already exists outside" \
          "stack ${serve_stack}: kept from an earlier deployment, or left (empty) by a first deployment of the" \
          "history that rolled back. CloudFormation cannot create a table that exists." >&2
        echo "  Either delete it (turn its deletion protection off first; its records are lost), or adopt it into" >&2
        echo "  the stack with 'cdk import'. See docs/cn/interfaces/query-trace-history.md section 9.5." >&2
        return 1
        ;;
      unknown)
        echo "NOTE: could not check whether a table ${table} already exists; if one was kept from an earlier" \
          "deployment the serve stack will fail to create it (docs/cn/interfaces/query-trace-history.md section 9.5)." >&2
        ;;
    esac
    return 0
  fi
  rm -f "$error_file"
  return 0
}

# coa_image_context_leftovers_policy — prints `refuse` or `warn`: what a deploy
# script does when a container image's build context holds files git does not
# track (test output and the like, scripts/cn_image_context_check.py). Such
# files rename the image, so it is rebuilt and its service rolled for no change.
# SCL_IMAGE_CONTEXT_LEFTOVERS=refuse|warn decides when set. Otherwise `refuse`:
# a second deploy of one commit must change nothing.
# Returns 2 for any other value.
coa_image_context_leftovers_policy() {
  local explicit
  explicit="$(_coa_lower "${SCL_IMAGE_CONTEXT_LEFTOVERS:-}")"
  explicit="${explicit#"${explicit%%[![:space:]]*}"}"
  explicit="${explicit%"${explicit##*[![:space:]]}"}"
  case "$explicit" in
    refuse | warn) printf '%s\n' "$explicit" ;;
    "") printf 'refuse\n' ;;
    *)
      echo "deployment-switches: SCL_IMAGE_CONTEXT_LEFTOVERS must be refuse or warn, got \"${SCL_IMAGE_CONTEXT_LEFTOVERS}\"" >&2
      return 2
      ;;
  esac
}

# coa_rewritten_lock_policy — prints `refuse` or `warn`: what a deploy script
# does when uv.lock differs from the committed file only in download addresses
# (a package mirror rewrote it; scripts/lib/image-inputs.sh). `warn` when
# SCL_ALLOW_MODIFIED_IMAGE_INPUTS=true, otherwise `refuse`.
coa_rewritten_lock_policy() {
  if [ "${SCL_ALLOW_MODIFIED_IMAGE_INPUTS:-false}" = "true" ]; then
    printf 'warn\n'
  else
    printf 'refuse\n'
  fi
}

# coa_bundling_index_ok — success when SCL_BUNDLING_PIP_INDEX_URL is unset or is
# an https:// URL that can be put into a command's environment as it is.
# Otherwise prints why and returns 1.
coa_bundling_index_ok() {
  local url="${SCL_BUNDLING_PIP_INDEX_URL:-}"
  [ -n "$url" ] || return 0
  if [[ "$url" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/+-]*)?$ ]]; then
    return 0
  fi
  echo "ERROR: SCL_BUNDLING_PIP_INDEX_URL must be the https:// address of a package index" \
    "(such as https://pypi.tuna.tsinghua.edu.cn/simple), without credentials, query or blanks," \
    "got \"${url}\"." >&2
  return 1
}

# coa_bundling_mirror_notice — says so when the synth is about to install the
# bundled Lambda functions' dependencies from the default package index, which
# a host inside China cannot use. A notice only: the host may be outside China,
# or reach the index another way.
coa_bundling_mirror_notice() {
  [ -z "${SCL_BUNDLING_PIP_INDEX_URL:-}${UV_DEFAULT_INDEX:-}${UV_INDEX_URL:-}" ] || return 0
  echo "NOTE: SCL_BUNDLING_PIP_INDEX_URL is not set. The synth installs the dependencies of the bundled" \
    "Lambda functions on this host (uv pip install) from pypi.org; on a host inside China that stalls." \
    "Set it to a package mirror there (docs/cn/interfaces/dev-setup.md §6.4)." >&2
}

# coa_llm_secret_arn_ok — success when SCL_LLM_API_KEY_SECRET_ARN is unset or has
# the shape of a Secrets Manager secret ARN. Otherwise prints why and returns 1
# WITHOUT showing the value: a value that is not an ARN may be the key itself.
# Call it before a script prints its context or puts it on a command line.
coa_llm_secret_arn_ok() {
  case "${SCL_LLM_API_KEY_SECRET_ARN:-}" in
    "" | arn:*:secretsmanager:*:*:secret:?*) return 0 ;;
  esac
  echo "ERROR: SCL_LLM_API_KEY_SECRET_ARN must be the ARN of a Secrets Manager secret" \
    "(arn:<partition>:secretsmanager:<region>:<account>:secret:<name>), never the key itself." \
    "The value is not shown." >&2
  return 1
}

# Prints `key=value`, one per line, for every switch whose SCL_* variable is set:
# the CDK context that reproduces the caller's explicit choices. Unset switches
# are left to the CDK app, which applies the same default.
# neptune_instance_class is left out: scripts/lib/cdk-context.sh already forwards it.
coa_switch_context_pairs() {
  local row key env_var value
  while IFS= read -r row; do
    [ -n "$row" ] || continue
    key="${row%%|*}"
    [ "$key" = "neptune_instance_class" ] && continue
    IFS='|' read -r _ env_var _ <<<"$row"
    if [ -n "${!env_var:-}" ]; then
      # The resolved value, not the raw one: trimmed and in canonical spelling,
      # so it holds no blank and reads the same in CDK. An invalid value is
      # left out here; coa_validate_switches is what reports it.
      if value="$(coa_switch "$key" 2>/dev/null)"; then
        printf '%s=%s\n' "$key" "$value"
      fi
    fi
  done <<<"$_COA_SWITCH_TABLE"
  return 0
}
