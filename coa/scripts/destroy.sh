#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

# Full CDK teardown, orchestrated step by step so nothing CFN doesn't own
# blocks the CDK stack destroy:
#
#   1. Delete AgentCore Runtimes (serve + mcp) via the API, to start the ENI-detach clock early.
#   2. Check those Runtimes' ENIs without waiting; AgentCore releases them up to ~8 h later.
#   3. Delete VKG's per-namespace ECS services and task definitions, each namespace's Athena
#      workgroup and each Glue source's event rule (all created outside CFN, at runtime).
#   4. Delete the Cloud Map services inside the private DNS namespace (also created outside CFN).
#   5. Have the sources service's federation provisioner delete the federated Glue connections
#      with their catalogs and Lake Formation registrations, and take back the Lake Formation
#      grants it made on Glue databases: its role created them, and Lake Formation lets nobody
#      else drop or revoke them short of a data lake administrator. Anything it leaves stops the
#      run here (exit 1), before a stack is deleted: step 6 deletes that role. With the function
#      already gone the caller deletes them, and a catalog the caller is refused stops the run
#      here too: the network stack cannot go while its connection exists. Then start deleting
#      the integ suites' AOSS inspect stack.
#   6. Destroy every stack but network with the CDK CLI, re-running it past known failures
#      (see fix_failed_stack).
#   7. Finish the network stack: wait up to 30 minutes for Glue to release the connections'
#      ENIs. While AgentCore still holds ENIs, CloudFormation deletes only the NAT gateway,
#      Elastic IP and VPC endpoints and the script exits 3. GuardDuty Runtime Monitoring's
#      endpoint and security group are deleted only with SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1;
#      without it they fail the run (exit 1) and the script prints how to remove them.
#
# Whose VPC it is. A VPC is deleted only with the stack that owns it, never by a call
# of this script. The network stack of an environment that was deployed into a VPC it
# was handed (SCL_VPC_ID) owns none, so step 7 deletes that stack and leaves the VPC
# alone. What GuardDuty put into the VPC is then looked for only when the VPC is ours
# to delete: SCL_DESTROY_VPC_STACK=<stack> names the stack that owns it. The script
# checks that this stack has one VPC among its resources and that it is the VPC this
# deployment is recorded in (<prefix>/<env>/network/vpc-id, the network stack's
# parameter; once that stack is gone, the SCL_VPC_ID given to this run). Then it
# treats GuardDuty's endpoint and security group there as in step 7, with the same
# checks and the same flag: they would block the deletion of that stack. Anything
# else in the VPC (a host of another component) makes it leave them and say so; run
# it again when the VPC is empty. A stack it cannot recognize is not touched, with
# the reason. Without the variable nothing in such a VPC is looked at: a VPC the
# operator brought has no stack of ours, and nothing in it is ours to clean.
#
# A deployment keeps its data unless it was deployed with SCL_DATA_RETENTION=ephemeral
# (infra/lib/utils/environment-policy.ts): its tables, buckets, graph database, search
# domain, identity-provider database and secrets carry a retain policy, and deleting
# their stack leaves them in the account. This script never deletes them. Before it
# deletes anything it records what each stack keeps (scripts/lib/retained_resources.py),
# and at its end it lists what was kept and what can be done with it
# (scripts/lib/kept_resources.py; a later deploy from this host reads the same record
# and refuses to create stacks over what was kept). The kept
# databases and the search domain stay attached to the VPC, so such a teardown ends
# with the network stack (and a stack whose security group they use) not deleted:
# to remove everything, data included, redeploy once with SCL_DATA_RETENTION=ephemeral
# and run this again. That redeploy does not reach the deletion protection of the
# tables (it is set outside the templates), so this script turns it off, before it
# deletes anything, for the tables and databases the deployed templates delete with
# their stack (scripts/cn_data_protection.py --disable). It never does for one a
# template keeps.
#
# Such a deployment is also deployed with termination protection on the stacks that
# hold a table or a database (DATA_STACKS in the same file), and every deploy sets it
# again. This script never turns it off. It looks before it deletes anything, and when
# a stack is protected it stops there, names the stacks and prints the two ways on:
# redeploy as ephemeral (which turns the protection off), or turn it off yourself
# with the commands it prints, to delete the stacks and keep the data.
#
# Exit status: 0 everything deleted, 3 deferred (run again later), anything
# else a failure (2: refused, no deployment named, a frozen one, or stacks that are
# protected against deletion). `make destroy ENV=<env>` reports any non-zero status as 2.
#
# Mirrors deploy.sh's context resolution so `make destroy ENV=<env>` tears
# down exactly what `make deploy ENV=<env>` created.
set -uo pipefail

ENV="${1:-}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Which deployment: the deployments of an account are told apart by name only, so
# neither name has a default (the environment is the first argument, the prefix is
# SCL_PREFIX), and a frozen live environment is refused
# (platform/guard/frozen-environments.json). Before anything is read or deleted.
python3 "${REPO_ROOT}/scripts/lib/deploy_target.py" target --tool destroy.sh \
  --prefix="${SCL_PREFIX:-}" --env="$ENV" || exit 2
# Resolved the way the CDK CLI resolves it, the profile's region included, so the
# pre-cleanup steps below act on the region `cdk destroy` tears down.
# shellcheck source=lib/resolve-region.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/resolve-region.sh"
REGION="$(coa_resolve_region)"
# The CDK CLI reads AWS_REGION first, this resolver CDK_DEFAULT_REGION: refuse a
# split instead of acting on two regions, then pin one for every child process.
for REGION_VAR in AWS_REGION AWS_DEFAULT_REGION CDK_DEFAULT_REGION; do
  if [ -n "${!REGION_VAR:-}" ] && [ "${!REGION_VAR}" != "$REGION" ]; then
    echo "ERROR: $REGION_VAR=${!REGION_VAR} but the region resolves to $REGION; set them to the same region." >&2
    exit 1
  fi
done
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" CDK_DEFAULT_REGION="$REGION"
PREFIX="$SCL_PREFIX"
STACK_PREFIX="${PREFIX}-${ENV}"
NETWORK_STACK="${STACK_PREFIX}-network"
SSM_PREFIX="/${PREFIX}"

# Validate inputs that will be interpolated into shell commands.
# These are controlled env vars, not user input.
if [[ ! "$ENV" =~ ^[a-zA-Z0-9_-]+$ ]]; then
  echo "ERROR: ENV must be alphanumeric/dash/underscore, got: $ENV" >&2; exit 1
fi
if [[ ! "$PREFIX" =~ ^[a-zA-Z0-9_-]+$ ]]; then
  echo "ERROR: SCL_PREFIX must be alphanumeric/dash/underscore, got: $PREFIX" >&2; exit 1
fi
for KNOB in SCL_ENI_WAIT_MAX_SECONDS SCL_ECS_WAIT_MAX_SECONDS \
    SCL_CLOUDMAP_WAIT_MAX_SECONDS SCL_INSPECT_DELETE_WAIT_MAX_SECONDS SCL_DESTROY_CONCURRENCY; do
  if [ -n "${!KNOB:-}" ] && [[ ! "${!KNOB}" =~ ^(0|[1-9][0-9]*)$ ]]; then
    echo "ERROR: $KNOB must be a whole number, got: ${!KNOB}" >&2; exit 1
  fi
done
if [ -n "${SCL_PROJECT_TAG:-}" ] && [[ ! "$SCL_PROJECT_TAG" =~ ^[a-zA-Z0-9_.:-]+$ ]]; then
  echo "ERROR: SCL_PROJECT_TAG contains invalid characters: $SCL_PROJECT_TAG" >&2; exit 1
fi
# The stack that owns the VPC this deployment was handed, when there is one (see above).
VPC_STACK="${SCL_DESTROY_VPC_STACK:-}"
if [ -n "$VPC_STACK" ] && [[ ! "$VPC_STACK" =~ ^[a-zA-Z][a-zA-Z0-9-]*$ ]]; then
  echo "ERROR: SCL_DESTROY_VPC_STACK must be a stack name, got: $VPC_STACK" >&2; exit 1
fi
if [ -n "${SCL_VPC_ID:-}" ] && [[ ! "$SCL_VPC_ID" =~ ^vpc-[0-9a-z]+$ ]]; then
  echo "ERROR: SCL_VPC_ID must be a VPC ID (vpc-...), got: $SCL_VPC_ID" >&2; exit 1
fi

# An SCL_* switch value the CDK app would refuse stops here, as in deploy.sh.
# See scripts/lib/deployment-switches.sh.
# shellcheck source=lib/deployment-switches.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/deployment-switches.sh"
coa_validate_switches "$REGION" || exit 1

CONTEXT="--context env=$ENV --context resource_prefix=$PREFIX"
[ -n "${SCL_PROJECT_TAG:-}" ] && CONTEXT="$CONTEXT --context project_tag=$SCL_PROJECT_TAG"
# Not the VPC: destroy only lists and deletes stacks, and whose VPC they are in changes
# neither their names nor their number. So SCL_VPC_ID and the variables that describe
# that VPC are not context here, and none of them has to be at hand (nothing is
# deployed from this synth). SCL_VPC_ID itself is still read below, to find the
# deployment's network interfaces once the network stack is gone.
# The app refuses to synthesize without its model gateway. Destroy only lists and
# deletes stacks, so when the two values are not at hand it passes stand-ins (never
# used: nothing is deployed from this synth).
# A value that is not a secret's ARN may be the key itself: refused, never printed
# (this script prints its context further down).
coa_llm_secret_arn_ok || exit 1
CONTEXT="$CONTEXT --context llm_base_url=${SCL_LLM_BASE_URL:-https://not-needed-for-destroy.invalid/v1}"
CONTEXT="$CONTEXT --context llm_api_key_secret_arn=${SCL_LLM_API_KEY_SECRET_ARN:-arn:$(coa_partition "$REGION"):secretsmanager:${REGION}:000000000000:secret:not-needed-for-destroy}"
# The identity stack allocates no address and the app refuses to
# synthesize without the three it is handed: the entry's Elastic IP and the Launchpad
# console's origin, from the addresses stack (platform/addresses). Destroy only lists
# and deletes stacks, so when they are not at hand it passes stand-ins from the
# documentation address range (never used: nothing is deployed from this synth).
# The addresses themselves are the addresses stack's and are never touched here.
CONTEXT="$CONTEXT --context entry_eip_allocation_id=${SCL_ENTRY_EIP_ALLOCATION_ID:-eipalloc-00000000}"
CONTEXT="$CONTEXT --context entry_ip_address=${SCL_ENTRY_IP_ADDRESS:-192.0.2.1}"
CONTEXT="$CONTEXT --context launchpad_origin=${SCL_LAUNCHPAD_ORIGIN:-https://192.0.2.2:8443}"
# Explicitly set deployment switches, so the synth here lists the same stacks deploy created.
while IFS= read -r SWITCH_PAIR; do
  [ -n "$SWITCH_PAIR" ] && CONTEXT="$CONTEXT --context $SWITCH_PAIR"
done <<<"$(coa_switch_context_pairs)"

# What a deployment leaves behind on purpose, reported once the stacks are gone:
#   - the temporary-password secrets of users added after deployment
#     (<prefix>-<env>-idp/users/*), which no stack owns. They are deleted only when
#     asked: SCL_DESTROY_DELETE_IDP_USER_SECRETS=true;
#   - the credentials of login clients (<prefix>-<env>-idp/login/*, the Launchpad
#     console's among them), which the identity provider's initializer writes and no
#     stack owns either. They are deleted only when asked:
#     SCL_DESTROY_DELETE_IDP_LOGIN_SECRETS=true;
#   - the deployment config /<prefix>/config, which is never removed here;
#   - the log groups and the SSM parameters under this deployment's names that no
#     stack owns (report_unowned_leftovers). They are deleted only when asked:
#     SCL_DESTROY_DELETE_LEFTOVERS=true.
# The entry's Elastic IP and the Launchpad console's are not this deployment's: they
# belong to the addresses stack (platform/addresses), which outlives it, so nothing
# here looks for, reports or releases an address.
# The identity provider's secrets under one name prefix that no stack owns: each is
# named and kept, or deleted when its own variable asks for that.
#   $1 name prefix   $2 what they are (singular)   $3 "true" to delete them
report_idp_secrets() {
  local prefix="$1" what="$2" delete="$3" out name
  if out=$(aws secretsmanager list-secrets --region "$REGION" \
      --filters "Key=name,Values=${prefix}" \
      --query 'SecretList[].Name' --output text 2>&1); then
    for name in $out; do
      [ "$name" != "None" ] || continue
      if [ "$delete" = true ]; then
        if aws secretsmanager delete-secret --region "$REGION" --secret-id "$name" \
            --force-delete-without-recovery >/dev/null 2>&1; then
          ok "Deleted the identity-provider $what secret $name"
        else
          warn "Could not delete the identity-provider $what secret $name."
        fi
      else
        echo "Kept: identity-provider $what secret $name. Delete it with:"
        echo "    aws secretsmanager delete-secret --region $REGION --secret-id $name --force-delete-without-recovery"
      fi
    done
  else
    warn "Could not look for identity-provider $what secrets (${prefix}): $out"
  fi
}

report_identity_leftovers() {
  local out
  echo "Kept: the entry's and the Launchpad console's Elastic IPs. They belong to the addresses"
  echo "  stack (platform/addresses), not to this deployment: redeploy with the same"
  echo "  SCL_ENTRY_EIP_ALLOCATION_ID, SCL_ENTRY_IP_ADDRESS and SCL_LAUNCHPAD_ORIGIN."
  report_idp_secrets "${STACK_PREFIX}-idp/users/" user "${SCL_DESTROY_DELETE_IDP_USER_SECRETS:-false}"
  report_idp_secrets "${STACK_PREFIX}-idp/login/" login-client "${SCL_DESTROY_DELETE_IDP_LOGIN_SECRETS:-false}"
  # The deployment config belongs to no stack, so it is still there, and its
  # oidcSettings name the issuer of the entry that was just destroyed. It is
  # never removed here (it also holds the model names); deploy.sh refuses a
  # later deploy whose identity stack does not match it (cn_deploy_config.py --check).
  if out=$(aws ssm get-parameter --region "$REGION" --name "/${PREFIX}/config" \
      --query 'Parameter.Value' --output text 2>&1); then
    case "$out" in
      *'"oidcSettings"'*)
        echo ""
        echo "WARNING: SSM parameter /${PREFIX}/config REMAINS and still holds oidcSettings:"
        echo "    $(printf '%s' "$out" | grep -o '"issuerUrl" *: *"[^"]*"' | head -n 1)"
        echo "  That issuer is on the entry's address, which the addresses stack keeps. On a"
        echo "  redeployment deploy phase 1 with the same addresses, then store the settings of"
        echo "  the new identity stack before phase 2:"
        echo "    scripts/cn_deploy_config.py --env $ENV --models <file> --write"
        echo "  scripts/deploy.sh refuses phase 2 while the two do not match."
        ;;
    esac
  elif [[ "$out" != *ParameterNotFound* ]]; then
    warn "Could not read SSM parameter /${PREFIX}/config to see whether it still holds oidcSettings: $out"
  fi
  return 0
}

# Log groups and SSM parameters under this deployment's names that no stack owns, so
# deleting every stack leaves them: the log groups Lambda makes for each function
# (/aws/lambda/<stack prefix>-*) and the ones of the runtimes, which outlive them
# (/aws/bedrock-agentcore/runtimes/<prefix>_<env>_*), and the parameters under
# /<prefix>/<env>/ (the deploy inputs and the deploy record of integration/deploy).
# They are named, and deleted only when asked: SCL_DESTROY_DELETE_LEFTOVERS=true. A sibling
# deployment whose name extends this one (env "dev-b" next to "dev") is left out.
report_unowned_leftovers() {
  local delete="${SCL_DESTROY_DELETE_LEFTOVERS:-false}" out name prefix sibling groups=() parameters=()
  for prefix in "/aws/lambda/${STACK_PREFIX}-" "/aws/bedrock-agentcore/runtimes/${STACK_PREFIX//-/_}_"; do
    if ! out=$(aws logs describe-log-groups --region "$REGION" --log-group-name-prefix "$prefix" \
        --query 'logGroups[].logGroupName' --output text 2>&1); then
      warn "Could not look for log groups under $prefix: $out"
      continue
    fi
    for name in $out; do
      [ "$name" != "None" ] || continue
      for sibling in $SIBLINGS; do
        [[ "$name" == "/aws/lambda/${sibling}"* || "$name" == "/aws/bedrock-agentcore/runtimes/${sibling//-/_}"* ]] && continue 2
      done
      groups+=("$name")
    done
  done
  if out=$(aws ssm get-parameters-by-path --region "$REGION" --path "${SSM_PREFIX}/${ENV}" --recursive \
      --query 'Parameters[].Name' --output text 2>&1); then
    for name in $out; do
      [ "$name" != "None" ] && parameters+=("$name")
    done
  else
    warn "Could not look for SSM parameters under ${SSM_PREFIX}/${ENV}/: $out"
  fi
  [ $(( ${#groups[@]} + ${#parameters[@]} )) -gt 0 ] || return 0
  echo ""
  if [ "$delete" = true ]; then
    for name in ${groups[@]+"${groups[@]}"}; do
      if aws logs delete-log-group --region "$REGION" --log-group-name "$name" >/dev/null 2>&1; then
        ok "Deleted log group $name"
      else
        warn "Could not delete log group $name."
      fi
    done
    for name in ${parameters[@]+"${parameters[@]}"}; do
      if aws ssm delete-parameter --region "$REGION" --name "$name" >/dev/null 2>&1; then
        ok "Deleted SSM parameter $name"
      else
        warn "Could not delete SSM parameter $name."
      fi
    done
    return 0
  fi
  echo "Left: ${#groups[@]} log group(s) and ${#parameters[@]} SSM parameter(s) under this deployment's names that no stack owns."
  echo "  Run this again with SCL_DESTROY_DELETE_LEFTOVERS=true to delete them, or one by one:"
  echo "    aws logs delete-log-group --region $REGION --log-group-name <name>"
  echo "    aws ssm delete-parameter --region $REGION --name <name>"
  for name in ${groups[@]+"${groups[@]}"}; do echo "  log group  $name"; done
  for name in ${parameters[@]+"${parameters[@]}"}; do echo "  parameter  $name"; done
  return 0
}

# The query trace history's table (deployment switch query_trace_history) is retained
# and deletion-protected on purpose: it holds what users asked and what was answered,
# so it outlives the serve stack and this script never deletes it. Left unsaid, the
# next deployment that turns the history on is refused, because CloudFormation cannot
# create a table that exists (coa_query_trace_guard). One read; it is said only when
# the table is there, whatever the switch is now (the history may have been turned off
# earlier and the table kept).
report_query_trace_table() {
  local table="${STACK_PREFIX}-query-traces" out
  if out=$(aws dynamodb describe-table --region "$REGION" --table-name "$table" \
      --query 'Table.TableStatus' --output text 2>&1); then
    echo "Kept: the query trace table $table and its records (retained and deletion-protected)."
    echo "  It belongs to no stack now. A redeployment with SCL_QUERY_TRACE_HISTORY=true is refused"
    echo "  while it exists: adopt it with 'cdk import', or delete it and its records for good:"
    echo "    aws dynamodb update-table --region $REGION --table-name $table --no-deletion-protection-enabled"
    echo "    aws dynamodb delete-table --region $REGION --table-name $table"
    echo "  See docs/cn/interfaces/query-trace-history.md section 9.5."
  elif [[ "$out" != *ResourceNotFoundException* ]]; then
    warn "Could not look for the query trace table $table: $out"
  fi
  return 0
}

# Statuses that mean "this stack still exists and owns resources", for step 5's listing of
# this prefix's stacks.
# REVIEW_IN_PROGRESS is deliberately absent: change-set-only stacks are not this deployment's to delete.
CFN_LIVE_STATUSES=(CREATE_COMPLETE UPDATE_COMPLETE UPDATE_ROLLBACK_COMPLETE ROLLBACK_COMPLETE
  CREATE_FAILED UPDATE_FAILED DELETE_FAILED ROLLBACK_FAILED UPDATE_ROLLBACK_FAILED
  IMPORT_COMPLETE IMPORT_ROLLBACK_COMPLETE IMPORT_ROLLBACK_FAILED)
# A deploy is still changing the stack: never deleted here, but listed, so a sibling
# deployment mid-deploy is recognised and a stack of ours still settling is reported.
CFN_BUSY_STATUSES=(CREATE_IN_PROGRESS ROLLBACK_IN_PROGRESS UPDATE_IN_PROGRESS
  UPDATE_COMPLETE_CLEANUP_IN_PROGRESS UPDATE_ROLLBACK_IN_PROGRESS UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS
  IMPORT_IN_PROGRESS IMPORT_ROLLBACK_IN_PROGRESS)
# 30 minutes, longer than the other budgets, because the integ suites' inspect stack is
# VPC-attached: its security group cannot be deleted until Lambda releases the function's ENIs,
# which can take up to 20 minutes. Giving up sooner leaves the group behind, and step 7 then fails
# to delete the VPC it sits in.
INSPECT_DELETE_WAIT_MAX_SECONDS="${SCL_INSPECT_DELETE_WAIT_MAX_SECONDS:-1800}"

# Step 7's wait for AgentCore's ENIs, after what runs continuously is deleted.
ENI_WAIT_MAX_SECONDS="${SCL_ENI_WAIT_MAX_SECONDS:-0}"
ECS_WAIT_MAX_SECONDS="${SCL_ECS_WAIT_MAX_SECONDS:-300}"
CLOUDMAP_WAIT_MAX_SECONDS="${SCL_CLOUDMAP_WAIT_MAX_SECONDS:-180}"
# Bound on each stack delete this script issues itself; the network stack's took ~20 minutes.
STACK_DELETE_WAIT_MAX_SECONDS=3600
# Wait for the Runtimes step 1 deleted (36 s – 6 min observed); step 6 handles stragglers.
RUNTIME_DELETE_WAIT_MAX_SECONDS=180
# Stacks deleted in parallel; independent stacks overlap their waits (~30 vs 81 min serially).
DESTROY_CONCURRENCY="${SCL_DESTROY_CONCURRENCY:-4}"
# `cdk destroy` runs again after each fix, while that makes progress.
DESTROY_MAX_PASSES=8
EXIT_DEFERRED=3
LOOKUP_FAILED=false

info() { echo "  ->   $1"; }
ok() { echo "  OK:  $1"; }
warn() { echo "WARN:  $1" >&2; }
err() { echo "ERROR: $1" >&2; }

cd "$REPO_ROOT" || { err "Failed to change to repository root: $REPO_ROOT"; exit 1; }

echo "=== Destroying $ENV ($STACK_PREFIX-*, region $REGION) ==="
echo ""

if ! command -v aws >/dev/null 2>&1 || ! aws sts get-caller-identity >/dev/null 2>&1; then
  err "AWS credentials not available. Configure credentials before destroying."
  exit 1
fi
ok "AWS credentials valid ($(aws sts get-caller-identity --query Account --output text 2>/dev/null))"

if [ -t 0 ] && [ "${SCL_DESTROY_YES:-}" != "1" ]; then
  echo ""
  read -r -p "Destroy all '${STACK_PREFIX}-*' stacks in $REGION? Type 'yes' to continue: " CONFIRM
  if [ "$CONFIRM" != "yes" ]; then
    echo "Aborted."
    exit 1
  fi
fi

# ── Helpers ──────────────────────────────────────────────────────────────

# Extract the trailing /<id> segment from an ARN.
arn_id() { echo "$1" | awk -F/ '{print $NF}'; }

# Add this deployment's runtime security groups to AGENTCORE_SG_IDS, by name: it outlives their stacks.
#
# CloudFormation names them "<stack name>-<logical id>-<suffix>" (stacks "${STACK_PREFIX}-serve" /
# "${STACK_PREFIX}-mcp", logical ids starting "AgentCoreSG" / "McpSG" / "McpServiceSG": every group
# infra gives to retainAgentCoreSecurityGroup, which tests/unit/test_destroy_runtime_sg_names.py
# compares with this list). Spell out the full stack name: ENV and the prefix may contain dashes,
# so a looser glob matches a sibling deployment.
find_runtime_sgs() {
  local sg out
  if ! out=$(aws ec2 describe-security-groups --region "$REGION" \
      --filters "Name=group-name,Values=${STACK_PREFIX}-serve-AgentCoreSG*,${STACK_PREFIX}-mcp-McpSG*,${STACK_PREFIX}-mcp-McpServiceSG*" \
      --query 'SecurityGroups[].GroupId' --output text 2>&1); then
    warn "Could not look up the runtime security groups: $out"
    return 1
  fi
  for sg in $out; do add_sg "$sg"; done
}
add_sg() { [[ " ${AGENTCORE_SG_IDS[*]-} " == *" $1 "* ]] || AGENTCORE_SG_IDS+=("$1"); }

# The output of the command "${@:2}"; GONE if it fails with "$1" in its error,
# UNKNOWN if it fails otherwise.
status_of() {
  local gone="$1" out
  shift
  if out=$("$@" 2>&1); then echo "$out"
  elif [[ "$out" == *"$gone"* ]]; then echo "GONE"
  else echo "UNKNOWN"; fi
}
stack_status() {
  status_of "does not exist" aws cloudformation describe-stacks --stack-name "$1" --region "$2" \
    --query 'Stacks[0].StackStatus' --output text
}
runtime_state() {
  status_of "ResourceNotFound" aws bedrock-agentcore-control get-agent-runtime \
    --agent-runtime-id "$1" --region "$2" --query status --output text
}
stack_gone() { [[ "$(stack_status "$1" "$2")" =~ ^(GONE|DELETE_COMPLETE)$ ]]; }
# Sets LAST_STATUS, so a wait decides from the lookup that ended it.
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
stack_settled() {
  LAST_STATUS=$(stack_status "$1" "$2")
  [[ "$LAST_STATUS" =~ ^(GONE|DELETE_COMPLETE|DELETE_FAILED)$ ]]
}

# Run "${@:3}" every $2 seconds until it succeeds; fail once $1 seconds have
# passed. Every wait here is bounded (AWS CLI v2's `cloudformation wait` is not).
poll() {
  local deadline=$(( $(date +%s) + $1 )) interval="$2"
  shift 2
  until "$@"; do
    [ "$(date +%s)" -ge "$deadline" ] && return 1
    sleep "$interval"
  done
}
wait_stack_deleted() {
  poll "${3:-$STACK_DELETE_WAIT_MAX_SECONDS}" 15 stack_settled "$1" "$2" \
    && [[ "$LAST_STATUS" =~ ^(GONE|DELETE_COMPLETE)$ ]]
}

# What holds a security group: none, agentcore (only AgentCore's ENIs), other
# (another ENI), or unknown (the lookup failed).
sg_holder() {
  local types type
  if ! types=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=group-id,Values=$1" \
      --query 'NetworkInterfaces[].InterfaceType' --output text 2>&1); then
    warn "Could not look up the ENIs of $1: $types"
    echo "unknown"
    return
  fi
  [ -z "$types" ] || [ "$types" == "None" ] && { echo "none"; return; }
  for type in $types; do [ "$type" == "agentic_ai" ] || { echo "other"; return; }; done
  echo "agentcore"
}

# ── The app's stacks ────────────────────────────────────────────────────
# Synthesized before anything is deleted, so a checkout that cannot synth stops the run here.
echo ""
echo "CDK context: $CONTEXT"
# One synth per run, in a directory of its own (CDK commands sharing
# infra/cdk.out block each other). `cdk ls` synthesizes without bundling.
CDK_OUT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/coa-destroy.XXXXXX")"
trap 'rm -rf "$CDK_OUT_DIR"' EXIT
CLASSIFIER="$REPO_ROOT/scripts/lib/teardown_failures.py"
# shellcheck disable=SC2086 # CONTEXT is a list of --context flags
if ! pnpm --filter coa-infra exec cdk ls $CONTEXT --output "$CDK_OUT_DIR" >/dev/null; then
  err "cdk synth failed, so this script cannot tell which stacks the app owns."
  exit 1
fi

# This app's exact stacks and their regions: a name prefix could also match a
# sibling deployment.
APP_STACKS=()
APP_STACK_REGIONS=()
NON_NETWORK_IDS=()
NON_NETWORK_STACKS=()
while IFS=$'\t' read -r ARTIFACT_ID NAME STACK_REGION; do
  [ -z "$NAME" ] && continue
  APP_STACKS+=("$NAME")
  APP_STACK_REGIONS+=("$STACK_REGION")
  [ "$NAME" == "$NETWORK_STACK" ] && continue
  NON_NETWORK_IDS+=("$ARTIFACT_ID")
  NON_NETWORK_STACKS+=("$NAME")
done < <(python3 "$CLASSIFIER" stacks "$CDK_OUT_DIR/manifest.json" --default-region "$REGION")
if [ ${#APP_STACKS[@]} -eq 0 ]; then
  err "The synthesized app has no stacks — check the CDK context above."
  exit 1
fi

region_of() {
  local i
  for i in "${!APP_STACKS[@]}"; do
    if [ "${APP_STACKS[$i]}" == "$1" ]; then echo "${APP_STACK_REGIONS[$i]}"; return; fi
  done
  echo "$REGION"
}

# ── What this deployment keeps ─────────────────────────────────────────────
# Read from the DEPLOYED templates before anything is deleted: afterwards a kept
# resource is in no stack, and only its name says whose it was. Recorded on this
# host (the path is printed), so a later run of a deferred teardown still knows.
# Reads only; a failed lookup is a warning and the teardown goes on.
RETAINED="$REPO_ROOT/scripts/lib/retained_resources.py"
KEPT="$REPO_ROOT/scripts/lib/kept_resources.py"
RETAINED_STACK_ARGS=()
for i in "${!APP_STACKS[@]}"; do
  RETAINED_STACK_ARGS+=(--stack "${APP_STACKS[$i]}@${APP_STACK_REGIONS[$i]}")
done
echo ""
python3 "$RETAINED" record --prefix "$PREFIX" --env "$ENV" --region "$REGION" "${RETAINED_STACK_ARGS[@]}" \
  || warn "Could not record what this deployment keeps; the teardown goes on."

# What the stacks that are gone by now kept: listed at the end of every run, whatever
# its outcome, with what can be done about it (import on a redeployment, or delete).
report_retained_resources() {
  local gone=() i
  for i in "${!APP_STACKS[@]}"; do
    stack_gone "${APP_STACKS[$i]}" "${APP_STACK_REGIONS[$i]}" && gone+=(--gone "${APP_STACKS[$i]}")
  done
  [ ${#gone[@]} -gt 0 ] || return 0
  echo ""
  # A kept resource deleted since (with the commands printed here) is dropped first: the
  # list says what exists now, and a later deploy from this host is not refused over it.
  python3 "$RETAINED" prune --prefix "$PREFIX" --env "$ENV" --region "$REGION" "${gone[@]}" \
    || warn "Could not look for what this deployment kept."
  python3 "$REPO_ROOT/scripts/lib/kept_resources.py" report --prefix "$PREFIX" --env "$ENV" \
    --region "$REGION" "${gone[@]}" \
    || warn "Could not list what this deployment kept."
  return 0
}

# ── Stacks protected against deletion ──────────────────────────────────────
# CloudFormation refuses to delete a stack with termination protection on. Going on
# would delete the runtimes, the Glue connections and the unprotected stacks and then
# stop at the first protected one, with the deployment half gone. So this is read
# here, before anything is deleted, and a protected stack ends the run: the protection
# says the stack's data is meant to stay, and taking it off is the operator's decision,
# not this script's. A lookup that fails ends the run too, for the same reason.
PROTECTED_STACKS=()
PROTECTION_UNREADABLE=()
for i in "${!APP_STACKS[@]}"; do
  if OUT=$(aws cloudformation describe-stacks --stack-name "${APP_STACKS[$i]}" \
      --region "${APP_STACK_REGIONS[$i]}" \
      --query 'Stacks[0].EnableTerminationProtection' --output text 2>&1); then
    [ "$OUT" == "True" ] && PROTECTED_STACKS+=("$i")
  elif [[ "$OUT" != *"does not exist"* ]]; then
    PROTECTION_UNREADABLE+=("${APP_STACKS[$i]}: $OUT")
  fi
done
if [ ${#PROTECTION_UNREADABLE[@]} -gt 0 ]; then
  err "Could not read whether these stacks are protected against deletion:"
  for LINE in "${PROTECTION_UNREADABLE[@]}"; do echo "    $LINE" >&2; done
  echo "  Nothing was deleted. Run this again once cloudformation:DescribeStacks answers." >&2
  exit 1
fi
if [ ${#PROTECTED_STACKS[@]} -gt 0 ]; then
  echo ""
  err "${#PROTECTED_STACKS[@]} stack(s) of $STACK_PREFIX have termination protection on, so CloudFormation will not delete them:"
  for i in "${PROTECTED_STACKS[@]}"; do echo "    ${APP_STACKS[$i]}" >&2; done
  {
    echo "  Nothing was deleted, and this script does not turn the protection off."
    echo "  A deployment that keeps its data (SCL_DATA_RETENTION=retain, the default) is deployed"
    echo "  with it on for the stacks that hold a table or a database, and every deploy sets it again."
    echo ""
    echo "  To remove the deployment and its data: deploy it once more with SCL_DATA_RETENTION=ephemeral"
    echo "  (that deploy turns termination protection and deletion protection off), then run this again."
    echo ""
    echo "  To delete the stacks and KEEP the data (tables, databases, buckets and secrets stay in the"
    echo "  account, in no stack), turn the protection off yourself, then run this again:"
    for i in "${PROTECTED_STACKS[@]}"; do
      echo "    aws cloudformation update-termination-protection --region ${APP_STACK_REGIONS[$i]} --no-enable-termination-protection --stack-name ${APP_STACKS[$i]}"
    done
  } >&2
  exit 2
fi

# ── Tables a stack deletes that are still protected against deletion ───────
# Deletion protection is turned on outside the templates (scripts/cn_data_protection.py
# --enable, after a deploy that keeps its data). The redeploy as ephemeral states `false`
# in the templates, which CloudFormation applies to the databases and not to such a table:
# the table stays protected and its stack ends in DELETE_FAILED. So what the DEPLOYED
# templates delete with their stack is unprotected here, before anything is deleted, and
# read back. What a template keeps is not touched: on a deployment that keeps its data
# this changes nothing.
echo ""
if ! python3 "$REPO_ROOT/scripts/cn_data_protection.py" --prefix "$PREFIX" --env "$ENV" --region "$REGION" --disable; then
  err "Nothing was deleted. Run this again once the cause above is gone."
  exit 1
fi

# ── Step 1: Delete AgentCore Runtimes ──────────────────────────────────────
echo ""
echo "=== Step 1/7: Delete AgentCore Runtimes ==="

# The pointers are per prefix, not per env: once this env's stacks are gone they can name
# another env's Runtimes. Ours are prefixed("context-manager"|"mcp-server"), dashes as underscores.
RUNTIME_ID_PATTERN="^${STACK_PREFIX//-/_}_(context_manager|mcp_server)-[A-Za-z0-9]+$"
RUNTIME_ARNS=()
for PARAM in "${SSM_PREFIX}/serve/runtime-arn" "${SSM_PREFIX}/mcp/runtime-arn"; do
  ARN=$(aws ssm get-parameter --name "$PARAM" --region "$REGION" \
    --query 'Parameter.Value' --output text 2>/dev/null || echo "")
  if [ -z "$ARN" ] || [ "$ARN" == "None" ]; then continue; fi
  if [[ "$(arn_id "$ARN")" =~ $RUNTIME_ID_PATTERN ]]; then
    RUNTIME_ARNS+=("$ARN")
  else
    warn "$PARAM names $(arn_id "$ARN"), not a Runtime of this deployment; leaving it."
  fi
done

# The Runtimes' security groups, read while the Runtimes exist (once one is
# deleted, the API may stop returning its networkConfiguration).
AGENTCORE_SG_IDS=()
DELETED_RUNTIME_IDS=()

# Record on a deleted Runtime's groups (which outlive it) when it was deleted, for
# the summary and the deploy preflight; an earlier time is kept.
tag_deletion_time() {
  local sg existing now
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  for sg in "$@"; do
    existing=$(aws ec2 describe-security-groups --region "$REGION" --group-ids "$sg" \
      --query "SecurityGroups[0].Tags[?Key=='${PREFIX}:runtime-deleted-at'].Value | [0]" --output text 2>/dev/null)
    [ -z "$existing" ] || [ "$existing" == "None" ] || continue
    aws ec2 create-tags --region "$REGION" --resources "$sg" \
      --tags "Key=${PREFIX}:runtime-deleted-at,Value=${now}" >/dev/null 2>&1 || true
  done
}

if [ ${#RUNTIME_ARNS[@]} -eq 0 ]; then
  ok "No AgentCore Runtime ARNs found in SSM — already deleted or never deployed."
else
  for ARN in "${RUNTIME_ARNS[@]}"; do
    RUNTIME_ID=$(arn_id "$ARN")
    # networkMode is the string VPC or PUBLIC; the groups are in networkModeConfig.
    RT_SGS=()
    for SG_ID in $(aws bedrock-agentcore-control get-agent-runtime \
        --agent-runtime-id "$RUNTIME_ID" --region "$REGION" \
        --query 'networkConfiguration.networkModeConfig.securityGroups[]' --output text 2>/dev/null); do
      [ "$SG_ID" != "None" ] && RT_SGS+=("$SG_ID") && add_sg "$SG_ID"
    done

    info "Deleting AgentCore Runtime $RUNTIME_ID ..."
    if aws bedrock-agentcore-control delete-agent-runtime \
        --agent-runtime-id "$RUNTIME_ID" --region "$REGION" >/dev/null 2>&1; then
      ok "Deleted $RUNTIME_ID"
      DELETED_RUNTIME_IDS+=("$RUNTIME_ID")
      tag_deletion_time ${RT_SGS[@]+"${RT_SGS[@]}"}
    else
      # Only a runtime that is really going may be left out of its stack's delete.
      RT_STATE=$(runtime_state "$RUNTIME_ID" "$REGION")
      case "$RT_STATE" in
        GONE|DELETING) DELETED_RUNTIME_IDS+=("$RUNTIME_ID"); info "$RUNTIME_ID is already $RT_STATE" ;;
        *) warn "Could not delete AgentCore Runtime $RUNTIME_ID (it is $RT_STATE); its stack's delete will try." ;;
      esac
    fi
  done
fi

# By name too: that also finds groups whose Runtime an earlier run deleted. Step 7
# looks again before deciding anything, so a failure here costs only step 2's check.
find_runtime_sgs

# ── Step 2: Check AgentCore Runtime ENIs ──────────────────────────────────
# AgentCore releases them up to about 8 hours after the Runtimes are deleted (a little over 8 has been seen). They hold
# only the runtime security groups, the subnets and the VPC, which step 7 finishes.
echo ""
echo "=== Step 2/7: Check AgentCore Runtime ENIs ==="

if [ ${#AGENTCORE_SG_IDS[@]} -eq 0 ]; then
  ok "No AgentCore security groups found."
else
  info "Runtime security group(s): ${AGENTCORE_SG_IDS[*]}"
  HELD_SGS=0
  for SG_ID in "${AGENTCORE_SG_IDS[@]}"; do
    [ "$(sg_holder "$SG_ID")" == "none" ] || HELD_SGS=$((HELD_SGS + 1))
  done
  if [ "$HELD_SGS" -eq 0 ]; then
    ok "No AgentCore ENIs attached."
  else
    info "ENIs still hold $HELD_SGS of them; AWS releases AgentCore's up to 8 h after the"
    info "Runtimes are deleted. Continuing: they hold only the subnets and security groups."
  fi
fi

# ── Step 3: Delete VKG ECS services and wait ──────────────────────────────
echo ""
echo "=== Step 3/7: Delete VKG cluster services ==="

VKG_CLUSTER="${STACK_PREFIX}-vkg-cluster"
SERVICE_ARNS=()
while IFS= read -r ARN; do
  [ -n "$ARN" ] && SERVICE_ARNS+=("$ARN")
done < <(aws ecs list-services --cluster "$VKG_CLUSTER" --region "$REGION" \
  --query 'serviceArns[]' --output text 2>/dev/null | tr '\t' '\n')

if [ ${#SERVICE_ARNS[@]} -eq 0 ]; then
  ok "VKG cluster '$VKG_CLUSTER' has no active services (or cluster not found)."
else
  info "Found ${#SERVICE_ARNS[@]} active service(s) in $VKG_CLUSTER — scaling to zero and deleting."
  for SVC in "${SERVICE_ARNS[@]}"; do
    SVC_ERR=$(mktemp)
    if ! aws ecs update-service --cluster "$VKG_CLUSTER" --service "$SVC" \
        --desired-count 0 --region "$REGION" >/dev/null 2>"$SVC_ERR"; then
      SVC_STDERR=$(cat "$SVC_ERR")
      if echo "$SVC_STDERR" | grep -q "ServiceNotFoundException\|ServiceNotActiveException\|ClusterNotFoundException"; then
        info "Service $(arn_id "$SVC") already gone — skipping."
        rm -f "$SVC_ERR"
        continue
      fi
      warn "update-service failed for $(arn_id "$SVC"): $SVC_STDERR"
    fi
    rm -f "$SVC_ERR"

    SVC_ERR=$(mktemp)
    if ! aws ecs delete-service --cluster "$VKG_CLUSTER" --service "$SVC" \
        --force --region "$REGION" >/dev/null 2>"$SVC_ERR"; then
      SVC_STDERR=$(cat "$SVC_ERR")
      if echo "$SVC_STDERR" | grep -q "ServiceNotFoundException\|ClusterNotFoundException"; then
        info "Service $(arn_id "$SVC") already deleted."
      else
        err "delete-service failed for $(arn_id "$SVC"): $SVC_STDERR"
        err "Cannot proceed — VKG cluster still has active services that"
        err "we failed to delete. Fix the error above and re-run."
        rm -f "$SVC_ERR"
        exit 1
      fi
    else
      ok "Deleted service $(arn_id "$SVC")"
    fi
    rm -f "$SVC_ERR"
  done

  # Prints the number of SERVICE_ARNS not yet INACTIVE. On a failed call it
  # prints the error on one line and returns 1, or returns 3 if the cluster is
  # gone; on output that is not a count, prints it and returns 2. Stderr is kept
  # apart: a CLI warning on a successful call is not a failure.
  # DescribeServices takes at most 10 services per call.
  vkg_services_left() {
    local i out errf left=0
    errf=$(mktemp)
    for (( i = 0; i < ${#SERVICE_ARNS[@]}; i += 10 )); do
      if ! out=$(aws ecs describe-services --cluster "$VKG_CLUSTER" \
          --services "${SERVICE_ARNS[@]:i:10}" --region "$REGION" \
          --query "length(services[?status!='INACTIVE'])" --output text 2>"$errf"); then
        tr -s '[:space:]' ' ' < "$errf" | sed 's/^ //; s/ $//'
        if grep -q 'An error occurred (ClusterNotFoundException)' "$errf"; then
          rm -f "$errf"
          return 3
        fi
        rm -f "$errf"
        return 1
      fi
      if [[ ! "$out" =~ ^[0-9]+$ ]]; then
        echo "$out" | tr -s '[:space:]' ' ' | sed 's/^ //; s/ $//'
        rm -f "$errf"
        return 2
      fi
      left=$(( left + out ))
    done
    rm -f "$errf"
    echo "$left"
  }

  info "Waiting for services to reach INACTIVE (up to ${ECS_WAIT_MAX_SECONDS}s)..."
  DEADLINE=$(( $(date +%s) + ECS_WAIT_MAX_SECONDS ))
  while true; do
    LEFT_RC=0
    REMAINING=$(vkg_services_left) || LEFT_RC=$?
    if [ "$LEFT_RC" -eq 3 ]; then
      ok "VKG cluster '$VKG_CLUSTER' no longer exists, so no services remain: $REMAINING"
      break
    fi
    if [ "$LEFT_RC" -ne 0 ]; then
      if [ "$LEFT_RC" -eq 1 ]; then
        warn "describe-services failed: $REMAINING"
      else
        warn "describe-services returned unexpected output instead of a count: '$REMAINING'"
      fi
      warn "Treating the services as still active and retrying, not as 0 remaining."
      sleep 10
      if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        warn "Could not count the VKG services through the ${ECS_WAIT_MAX_SECONDS}s"
        warn "wait budget — proceeding anyway; 'cdk destroy' will fail with"
        warn "ClusterContainsServicesException if services are still active."
        break
      fi
      continue
    fi

    if [ "$REMAINING" == "0" ]; then
      ok "All VKG services INACTIVE."
      break
    fi

    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
      warn "$REMAINING VKG service(s) still not INACTIVE after ${ECS_WAIT_MAX_SECONDS}s."
      warn "Proceeding anyway — 'cdk destroy' will fail on the VKG stack with"
      warn "ClusterContainsServicesException if they're still draining;"
      warn "re-run this script if that happens."
      break
    fi

    sleep 10
  done
fi

# The reload Lambda also registers a task-definition family per namespace, named
# like its service, outside CloudFormation. CloudFormation owns only the template family.
# ListTaskDefinitions takes a whole family name (its --family-prefix is not a prefix), so
# the families are listed first: ListTaskDefinitionFamilies is the call that matches a prefix.
VKG_TD_DEREGISTERED=0
VKG_TD_FAILED=0
if ! TD_FAMILIES=$(aws ecs list-task-definition-families --family-prefix "${STACK_PREFIX}-vkg-" --status ACTIVE \
    --region "$REGION" --query 'families[]' --output text 2>&1); then
  warn "Could not list the VKG task-definition families: $TD_FAMILIES"
  VKG_TD_FAILED=1
  TD_FAMILIES=""
fi
for TD_FAMILY in $TD_FAMILIES; do
  [ "$TD_FAMILY" != "None" ] || continue
  [ "$TD_FAMILY" != "${STACK_PREFIX}-vkg-service" ] || continue
  if ! TD_ARNS=$(aws ecs list-task-definitions --family-prefix "$TD_FAMILY" --status ACTIVE \
      --region "$REGION" --query 'taskDefinitionArns[]' --output text 2>&1); then
    warn "Could not list the task definitions of $TD_FAMILY: $TD_ARNS"
    VKG_TD_FAILED=$((VKG_TD_FAILED + 1))
    continue
  fi
  for TD in $TD_ARNS; do
    [[ "$TD" == *":task-definition/${TD_FAMILY}:"* ]] || continue
    if TD_ERR=$(aws ecs deregister-task-definition --task-definition "$TD" \
        --region "$REGION" 2>&1 >/dev/null); then
      VKG_TD_DEREGISTERED=$((VKG_TD_DEREGISTERED + 1))
    else
      warn "Could not deregister $TD: $TD_ERR"
      VKG_TD_FAILED=$((VKG_TD_FAILED + 1))
    fi
  done
done
if [ "$VKG_TD_FAILED" -gt 0 ]; then
  warn "$VKG_TD_FAILED VKG task-definition listing(s) or deregistration(s) failed; leftovers do not block the teardown."
else
  ok "Deregistered $VKG_TD_DEREGISTERED VKG task definition(s)."
fi

# Two more things the running services make outside CloudFormation, so no stack deletes them:
# an Athena workgroup per namespace (the namespace API, at creation) and an EventBridge rule
# per Glue source with event-driven rescans on (the sources API). Deleting a namespace or
# turning the rescans off removes them; a deployment torn down with its namespaces leaves them.
#
# A workgroup is this deployment's when all three hold: it is named <prefix>-<env>-<namespace>,
# it carries <prefix>:managed = true, and its <prefix>:namespace tag is that same namespace,
# a UUID as the namespace API makes them. The tags carry no environment, so the name and the
# tag have to agree: a sibling deployment's (env "dev-b" next to "dev") begins with this one's
# name and is tagged the same way. Its query history goes with it: Athena refuses to delete a
# workgroup that has any without the recursive option. Never fails the run: a workgroup or a
# rule left behind blocks nothing.
delete_namespace_workgroups() {
  local account partition token="" page names name tags managed namespace out
  local deleted=0 failed=0 pages=0 candidates=()
  local uuid='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
  partition="$(coa_partition "$REGION")"
  if ! account=$(aws sts get-caller-identity --query Account --output text 2>&1) \
      || [[ ! "$account" =~ ^[0-9]{12}$ ]]; then
    warn "Could not read the account to look for this deployment's Athena workgroups: $account"
    return 0
  fi
  # ListWorkGroups has no paginator in the CLI: one call is one page, so the token is followed here.
  while :; do
    if ! page=$(aws athena list-work-groups --region "$REGION" --max-results 50 \
        ${token:+--next-token "$token"} \
        --query '[NextToken, WorkGroups[].Name]' --output text 2>&1); then
      warn "Could not list the Athena workgroups: $page"
      warn "Any left under ${STACK_PREFIX}- can be deleted with: aws athena delete-work-group --region $REGION --work-group <name> --recursive-delete-option"
      return 0
    fi
    # Text output: the token (or None) on the first line, the names on the second.
    token=$(sed -n '1p' <<< "$page" | tr -d '[:space:]')
    names=$(sed -n '2,$p' <<< "$page")
    for name in $names; do
      [[ "$name" == "${STACK_PREFIX}-"* ]] && candidates+=("$name")
    done
    pages=$((pages + 1))
    { [ -z "$token" ] || [ "$token" = "None" ] || [ "$pages" -ge 200 ]; } && break
  done
  for name in ${candidates[@]+"${candidates[@]}"}; do
    if ! tags=$(aws athena list-tags-for-resource --region "$REGION" \
        --resource-arn "arn:${partition}:athena:${REGION}:${account}:workgroup/${name}" \
        --query "Tags[?Key=='${PREFIX}:managed' || Key=='${PREFIX}:namespace'].[Key,Value]" --output text 2>&1); then
      warn "Could not read the tags of the Athena workgroup $name, so it is left: $tags"
      failed=$((failed + 1))
      continue
    fi
    managed=$(awk -F'\t' -v k="${PREFIX}:managed" '$1 == k { print $2 }' <<< "$tags")
    namespace=$(awk -F'\t' -v k="${PREFIX}:namespace" '$1 == k { print $2 }' <<< "$tags")
    if [ "$managed" != "true" ] || [[ ! "$namespace" =~ $uuid ]] || [ "$name" != "${STACK_PREFIX}-${namespace}" ]; then
      continue  # a stack's own workgroup, a sibling deployment's, or somebody else's
    fi
    if out=$(aws athena delete-work-group --region "$REGION" --work-group "$name" \
        --recursive-delete-option 2>&1 >/dev/null); then
      deleted=$((deleted + 1))
    elif grep -qi "not found" <<< "$out"; then
      :  # gone since it was listed
    else
      warn "Could not delete the Athena workgroup $name: $out"
      warn "  aws athena delete-work-group --region $REGION --work-group $name --recursive-delete-option"
      failed=$((failed + 1))
    fi
  done
  if [ "$failed" -gt 0 ]; then
    warn "$failed Athena workgroup(s) of this deployment's namespaces could not be read or deleted; leftovers do not block the teardown."
  else
    ok "Deleted $deleted Athena workgroup(s) of this deployment's namespaces."
  fi
}

# A rule is this deployment's by its name: <prefix>-<env>-glue-rescan-<source>, the prefix the
# sources stack gives its API. EventBridge refuses to delete a rule that still has targets.
delete_glue_event_rules() {
  local rules rule ids out deleted=0 failed=0
  if ! rules=$(aws events list-rules --region "$REGION" --name-prefix "${STACK_PREFIX}-glue-rescan-" \
      --query 'Rules[].Name' --output text 2>&1); then
    warn "Could not list the Glue-event rules under ${STACK_PREFIX}-glue-rescan-: $rules"
    return 0
  fi
  for rule in $rules; do
    [ "$rule" != "None" ] || continue
    [[ "$rule" == "${STACK_PREFIX}-glue-rescan-"* ]] || continue
    if ! ids=$(aws events list-targets-by-rule --region "$REGION" --rule "$rule" \
        --query 'Targets[].Id' --output text 2>&1); then
      warn "Could not list the targets of the rule $rule, so it is left: $ids"
      failed=$((failed + 1))
      continue
    fi
    [ "$ids" = "None" ] && ids=""
    # shellcheck disable=SC2086  # the ids are separate arguments
    if [ -n "$ids" ] && ! out=$(aws events remove-targets --region "$REGION" --rule "$rule" \
        --ids $ids 2>&1 >/dev/null); then
      warn "Could not remove the targets of the rule $rule: $out"
      failed=$((failed + 1))
      continue
    fi
    if out=$(aws events delete-rule --region "$REGION" --name "$rule" 2>&1 >/dev/null); then
      deleted=$((deleted + 1))
    else
      warn "Could not delete the rule $rule: $out"
      failed=$((failed + 1))
    fi
  done
  if [ "$failed" -gt 0 ]; then
    warn "$failed Glue-event rule(s) of this deployment's sources could not be deleted; leftovers do not block the teardown."
  else
    ok "Deleted $deleted Glue-event rule(s) of this deployment's sources."
  fi
}
delete_namespace_workgroups
delete_glue_event_rules

echo ""
echo "=== Step 4/7: Delete Cloud Map services ==="

# Scoped by namespace NAME, which carries the prefix and env
# (`${this.prefixed("services")}.local` in network-stack.ts). Service names
# inside the namespace are per-SCL-namespace and carry no prefix, so filtering
# by name would be wrong — and with two deployments in one account it could
# match the other one's services. Always filter by namespace id.
CLOUDMAP_NS_NAME="${STACK_PREFIX}-services.local"
CLOUDMAP_NS_ID=$(aws servicediscovery list-namespaces --region "$REGION" \
  --query "Namespaces[?Name=='${CLOUDMAP_NS_NAME}'].Id | [0]" \
  --output text 2>/dev/null || echo "")

if [ -z "$CLOUDMAP_NS_ID" ] || [ "$CLOUDMAP_NS_ID" == "None" ]; then
  ok "No Cloud Map namespace '${CLOUDMAP_NS_NAME}' — nothing to clean up."
else
  info "Namespace $CLOUDMAP_NS_NAME ($CLOUDMAP_NS_ID)"
  CLOUDMAP_SERVICE_IDS=()
  while IFS= read -r SVC_ID; do
    [ -n "$SVC_ID" ] && CLOUDMAP_SERVICE_IDS+=("$SVC_ID")
  done < <(aws servicediscovery list-services --region "$REGION" \
    --filters "Name=NAMESPACE_ID,Values=${CLOUDMAP_NS_ID},Condition=EQ" \
    --query 'Services[].Id' --output text 2>/dev/null | tr '\t' '\n')

  if [ ${#CLOUDMAP_SERVICE_IDS[@]} -eq 0 ]; then
    ok "No Cloud Map services registered — CFN can delete the namespace."
  else
    info "${#CLOUDMAP_SERVICE_IDS[@]} service(s) to remove"
    CLOUDMAP_FAILED=0
    for SVC_ID in "${CLOUDMAP_SERVICE_IDS[@]}"; do
      # Deregister every instance first: DeleteService returns
      # ResourceInUse while any instance is still registered. ECS normally
      # deregisters its own instances when tasks stop (Step 3), but a service
      # whose tasks were already gone, or one registered by something other
      # than ECS, can still hold instances.
      while IFS= read -r INSTANCE_ID; do
        [ -z "$INSTANCE_ID" ] && continue
        if aws servicediscovery deregister-instance --region "$REGION" \
            --service-id "$SVC_ID" --instance-id "$INSTANCE_ID" >/dev/null 2>&1; then
          info "  deregistered $INSTANCE_ID from $SVC_ID"
        else
          warn "  could not deregister $INSTANCE_ID from $SVC_ID"
        fi
      done < <(aws servicediscovery list-instances --region "$REGION" \
        --service-id "$SVC_ID" --query 'Instances[].Id' --output text 2>/dev/null | tr '\t' '\n')

      # Deregistration is asynchronous, so retry the delete until the
      # instance count actually reaches zero rather than deleting once and
      # hoping. Bounded so a stuck service cannot hang the teardown.
      DEADLINE=$(( $(date +%s) + CLOUDMAP_WAIT_MAX_SECONDS ))
      while true; do
        DEL_ERR=$(mktemp)
        if aws servicediscovery delete-service --region "$REGION" \
            --id "$SVC_ID" >/dev/null 2>"$DEL_ERR"; then
          ok "Deleted Cloud Map service $SVC_ID"
          rm -f "$DEL_ERR"
          break
        fi
        DEL_STDERR=$(cat "$DEL_ERR"); rm -f "$DEL_ERR"

        # Already gone (concurrent teardown, or a previous run) is success.
        if echo "$DEL_STDERR" | grep -q "ServiceNotFound"; then
          ok "Cloud Map service $SVC_ID already gone"
          break
        fi
        if ! echo "$DEL_STDERR" | grep -q "ResourceInUse"; then
          warn "delete-service failed for $SVC_ID: $DEL_STDERR"
          CLOUDMAP_FAILED=$((CLOUDMAP_FAILED + 1))
          break
        fi
        if [ "$(date +%s)" -ge "$DEADLINE" ]; then
          COUNT=$(aws servicediscovery get-service --region "$REGION" --id "$SVC_ID" \
            --query 'Service.InstanceCount' --output text 2>/dev/null || echo "?")
          warn "Cloud Map service $SVC_ID still has $COUNT instance(s) after ${CLOUDMAP_WAIT_MAX_SECONDS}s."
          CLOUDMAP_FAILED=$((CLOUDMAP_FAILED + 1))
          break
        fi
        info "  $SVC_ID still in use, waiting 10s..."
        sleep 10
      done
    done

    if [ "$CLOUDMAP_FAILED" -gt 0 ]; then
      warn "$CLOUDMAP_FAILED Cloud Map service(s) could not be deleted."
      warn "'cdk destroy' will leave the network stack in DELETE_FAILED on"
      warn "DeleteNamespace while any service remains. Inspect with:"
      warn "  aws servicediscovery list-services --region $REGION \\"
      warn "    --filters Name=NAMESPACE_ID,Values=${CLOUDMAP_NS_ID},Condition=EQ"
    else
      ok "All Cloud Map services removed."
    fi
  fi
fi

# ── Step 5: Delete the federated Glue connections and the inspect stack ────
echo ""
echo "=== Step 5/7: Delete the federated Glue connections and the inspect stack ==="

# Stacks outside the CDK app whose delete this run started (or found in progress); awaited in
# step 7.
STACKS_DELETING=()
# "<name>\t<status>" of every stack under this prefix that is not deleted. The final check
# reports any of them the app does not synthesize.
list_prefix_stacks() {
  aws cloudformation list-stacks --region "$REGION" \
    --stack-status-filter "${CFN_LIVE_STATUSES[@]}" DELETE_IN_PROGRESS "${CFN_BUSY_STATUSES[@]}" \
    --query "StackSummaries[?starts_with(StackName, '${STACK_PREFIX}-')].[StackName,StackStatus]" --output text
}
# A sibling deployment whose name extends this one (env "dev-b" next to "dev") has stacks
# that match too: the name prefix of every other network stack, whatever its state.
siblings_in() {
  awk -v own="$NETWORK_STACK" '$1 ~ /-network$/ && $1 != own { sub(/network$/, "", $1); print $1 }' <<< "$1"
}
if ! PREFIX_LIST=$(list_prefix_stacks 2>&1); then
  err "Could not list the stacks under ${STACK_PREFIX}-: $PREFIX_LIST"
  LOOKUP_FAILED=true
  PREFIX_LIST=""
fi
SIBLINGS=$(siblings_in "$PREFIX_LIST")

# Federated Glue connections: the sources service creates one per registered database source at
# runtime (provision_federated_catalog), so no stack deletes them, and each keeps an ENI on the
# network stack's connector security group. Deleted in the order the API's source delete uses:
# federated catalog, Lake Formation registration, connection.
#
# Lake Formation gives DROP on a federated catalog to the role that created it, the federation
# provisioner function's, alone. So while that function exists the deleting is handed to it
# (teardown_federated_resources), and nothing it leaves may be passed over: step 6 deletes the
# function with its role. Only when the function is already gone (an earlier run got as far as
# step 6) does this script delete as the caller, who then has to be a data lake administrator.
# shellcheck source=lib/glue-catalog-name.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/glue-catalog-name.sh"
GLUE_NAME_PREFIX=$(coa_glue_catalog_prefix "$PREFIX" "$ENV")
GLUE_NAME_PATTERN=$(coa_glue_catalog_pattern "$PREFIX" "$ENV") || GLUE_NAME_PATTERN=""
# Glue deletes a connection's ENI about 19 minutes after DeleteConnection; step 7 waits that out.
GLUE_ENI_WAIT_MAX_SECONDS=1800
# A connection being created cannot be deleted; it took about 4.5 minutes to become READY.
GLUE_CONNECTION_SETTLE_MAX_SECONDS=600
GLUE_FAILED=false
GLUE_SG_IN_USE=false   # a connection that still exists uses the connector group: no wait helps
GLUE_LEFT=()           # commands for what could not be deleted: a failure; step 7 recomputes it
GLUE_DENIED=()         # commands for what was refused for want of permission: kept, never retried
GLUE_CATALOGS_LEFT=()  # catalogs whose connection is gone: reported, not a failure
CREATOR_FN="${STACK_PREFIX}-sources-federation-provisioner"
CREATOR_CALL="${REPO_ROOT}/scripts/lib/creator_teardown.py"
CREATOR_BATCH=10       # names a call (the function's timeout is 5 minutes)
CREATOR=""             # yes, GONE or UNKNOWN: whether the function exists, as of the last sweep
CREATOR_LEFT=()        # what the function was asked to remove and did not
CREATOR_OUTDATED=false # the function did not know the call: a creator function without the teardown call
CONNECTOR_SG_ID=""

GLUE_PARTITION="$(coa_partition "$REGION")"
GLUE_ACCOUNT=""
GLUE_ROLE_ARN=""
GLUE_PRINCIPAL=""

# The network stack's connector security group, which only federated Glue connections use.
find_connector_sg() {
  local out
  if ! out=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$(region_of "$NETWORK_STACK")" \
      --query "StackResourceSummaries[?ResourceType=='AWS::EC2::SecurityGroup' && starts_with(LogicalResourceId, 'ConnectorSG')].PhysicalResourceId" \
      --output text 2>&1); then
    [[ "$out" == *"does not exist"* ]] && return 0
    err "Could not look up the connector security group of $NETWORK_STACK: $out"
    return 1
  fi
  CONNECTOR_SG_ID=$(echo "$out" | tr '\t' '\n' | grep -m1 '^sg-') || :  # none: a network stack without one
}

# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
glue_connection_settled() {
  GLUE_STATUS=$(status_of EntityNotFoundException aws glue get-connection --name "$1" --region "$REGION" \
    --query 'Connection.Status' --output text)
  [ "$GLUE_STATUS" != "IN_PROGRESS" ]
}

# Hand the names "${@:2}" (maybe none) to the function whose role created them. "$1" = native:
# it also takes back the grants it made the query role on Glue databases.
creator_teardown() {
  local native="$1" dir out kind name what reason
  shift
  dir=$(mktemp -d) || { CREATOR_LEFT+=("could not make a temporary directory for the call to $CREATOR_FN"); return; }
  # shellcheck disable=SC2046  # --native-grants or nothing
  python3 "$CREATOR_CALL" request $([ "$native" == native ] && echo --native-grants) "$@" > "$dir/request.json"
  if ! out=$(aws lambda invoke --function-name "$CREATOR_FN" --region "$REGION" --cli-read-timeout 330 \
      --payload "fileb://$dir/request.json" "$dir/reply.json" 2>&1); then
    err "Could not invoke $CREATOR_FN: $out"
    CREATOR_LEFT+=("$CREATOR_FN could not be invoked, so nothing was deleted through it${*:+ (}${*}${*:+)}")
    rm -rf "$dir"
    return
  fi
  while IFS=$'\t' read -r kind name what reason; do
    case "$kind" in
      gone)
        ok "$name: its creator deleted the catalog, the registration and the connection;"
        ok "  Glue releases the connection's ENI about 20 minutes later." ;;
      left)
        err "$name: $what still there — $reason"
        GLUE_SG_IN_USE=true
        CREATOR_LEFT+=("$name: $what still there — $reason") ;;
      native-revoked) ok "$CREATOR_FN revoked the query role's Lake Formation grant on the Glue database $name" ;;
      native-left)
        err "the query role still holds a Lake Formation grant on the Glue database $name — $reason"
        CREATOR_LEFT+=("the query role still holds a Lake Formation grant on the Glue database $name — $reason") ;;
      note) info "$CREATOR_FN: $reason" ;;
      outdated|failed)
        err "$CREATOR_FN did not answer the teardown call. It answered: $reason"
        [ "$kind" == outdated ] && CREATOR_OUTDATED=true
        CREATOR_LEFT+=("$CREATOR_FN did not answer the teardown call${*:+ for }${*}") ;;
    esac
  done < <(python3 "$CREATOR_CALL" reply "$dir/reply.json" "$@")
  rm -rf "$dir"
}

# A connection being created cannot be deleted: wait for it. Fails when there is none to delete.
await_connection() {
  local name="$1" status="$2"
  [ "$status" == "IN_PROGRESS" ] || return 0
  info "Glue connection $name is still being created; waiting up to ${GLUE_CONNECTION_SETTLE_MAX_SECONDS}s ..."
  if ! poll "$GLUE_CONNECTION_SETTLE_MAX_SECONDS" 15 glue_connection_settled "$name"; then
    err "Glue connection $name is still $GLUE_STATUS after ${GLUE_CONNECTION_SETTLE_MAX_SECONDS}s."
    GLUE_SG_IN_USE=true
    glue_left "$GLUE_STATUS" "aws glue delete-connection --region $REGION --connection-name $name"
    return 1
  fi
  [ "$GLUE_STATUS" != "GONE" ]
}

# As the caller, for when the creator's function is gone. Lake Formation gives DROP on a federated
# catalog to its creator alone: a data lake administrator grants it to themselves first. For
# anyone else both calls fail.
drop_federated_catalog() {
  local revoke_error
  GLUE_DROP_ERROR=$(aws glue delete-catalog --catalog-id "$1" --region "$REGION" 2>&1) \
    && { ok "Deleted federated catalog $1"; return 0; }
  [[ "$GLUE_DROP_ERROR" == *EntityNotFoundException* ]] && return 0
  [[ "$GLUE_DROP_ERROR" == *"Lake Formation permission"* ]] && [ -n "$GLUE_PRINCIPAL" ] || return 1
  aws lakeformation grant-permissions --region "$REGION" --principal "DataLakePrincipalIdentifier=$GLUE_PRINCIPAL" \
    --resource "{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}" --permissions DROP >/dev/null 2>&1 || return 1
  if ! GLUE_DROP_ERROR=$(aws glue delete-catalog --catalog-id "$1" --region "$REGION" 2>&1); then
    [[ "$GLUE_DROP_ERROR" == *EntityNotFoundException* ]] && return 0  # deleted meanwhile, and the grant with it
    # Leave no grant behind.
    if ! revoke_error=$(aws lakeformation revoke-permissions --region "$REGION" --principal "DataLakePrincipalIdentifier=$GLUE_PRINCIPAL" \
        --resource "{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}" --permissions DROP 2>&1 >/dev/null); then
      err "Could not revoke the DROP this run granted $GLUE_PRINCIPAL on catalog $1, so the grant is still on it: $revoke_error"
      glue_left "$revoke_error" "aws lakeformation revoke-permissions --region $REGION --permissions DROP --principal DataLakePrincipalIdentifier=$GLUE_PRINCIPAL --resource '{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}'"
    fi
    return 1
  fi
  ok "Deleted federated catalog $1, after granting $GLUE_PRINCIPAL DROP on it"
}

# Record what could not be deleted ("$1": the error; then the commands that would): a refusal
# stands for the whole run, anything else may clear by step 7.
glue_left() {
  local error="$1"; shift
  GLUE_FAILED=true
  if [[ "$error" == *AccessDenied* || "$error" == *"Lake Formation permission"* ]]; then
    GLUE_DENIED+=("$@")
  else
    GLUE_LEFT+=("$@")
  fi
}

grant_drop_command() {
  echo "aws lakeformation grant-permissions --region $REGION --permissions DROP --principal" \
    "DataLakePrincipalIdentifier=<your-principal-arn> --resource '{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}'"
}

# The caller as Lake Formation names principals: a role's ARN, not its session's.
caller_principal() {
  local arn role
  arn=$(aws sts get-caller-identity --query Arn --output text 2>/dev/null) || return 0
  case "$arn" in
    *:assumed-role/*)
      role=${arn#*:assumed-role/}
      role=${role%%/*}
      aws iam get-role --role-name "$role" --query Role.Arn --output text 2>/dev/null \
        || echo "arn:${GLUE_PARTITION}:iam::${GLUE_ACCOUNT}:role/$role" ;;
    arn:*) echo "$arn" ;;
  esac
}

delete_federated_connection() {
  local name="$1" status="$2" out conn_arn
  conn_arn="arn:${GLUE_PARTITION}:glue:${REGION}:${GLUE_ACCOUNT}:connection/${name}"
  await_connection "$name" "$status" || return
  # Glue refuses to delete a connection its federated catalog still uses ("federated resources
  # associated with connection").
  if ! drop_federated_catalog "$name"; then
    err "Could not drop federated catalog $name, so its connection cannot be deleted either: $GLUE_DROP_ERROR"
    GLUE_SG_IN_USE=true
    glue_left "$GLUE_DROP_ERROR" "$(grant_drop_command "$name")" "aws glue delete-catalog --region $REGION --catalog-id $name"
    return
  fi
  if ! out=$(aws lakeformation deregister-resource --resource-arn "$conn_arn" --region "$REGION" 2>&1) \
      && [[ "$out" != *EntityNotFoundException* ]]; then
    err "Could not deregister $conn_arn from Lake Formation: $out"
    glue_left "$out" "aws lakeformation deregister-resource --region $REGION --resource-arn $conn_arn"
  fi
  if out=$(aws glue delete-connection --connection-name "$name" --region "$REGION" 2>&1) \
      || [[ "$out" == *EntityNotFoundException* ]]; then
    ok "Deleted federated Glue connection $name, left by a registered database source;"
    ok "  Glue releases its ENI about 20 minutes later."
  else
    err "Could not delete Glue connection $name: $out"
    GLUE_SG_IN_USE=true
    glue_left "$out" "aws glue delete-connection --region $REGION --connection-name $name"
  fi
}

# Delete this deployment's federated Glue connections, and Lake Formation registrations whose
# connection is gone. "$1" = quiet: say nothing when there is nothing to do.
sweep_federated_connections() {
  local out name status role sgs arn dereg listed=() found=0 note=warn handed=()
  [ "${1:-}" == quiet ] && note=:  # step 7: step 5 reported what it leaves
  GLUE_SG_IN_USE=false
  CREATOR_LEFT=()
  CREATOR=$(status_of ResourceNotFoundException aws lambda get-function --function-name "$CREATOR_FN" \
    --region "$REGION" --query Configuration.FunctionName --output text)
  case "$CREATOR" in
    GONE) ;;
    UNKNOWN)
      err "Could not tell whether $CREATOR_FN still exists."
      CREATOR_LEFT+=("whether $CREATOR_FN still exists is not known") ;;
    *) CREATOR=yes ;;
  esac
  if [ "${1:-}" == quiet ]; then  # step 7 starts over: only what is still left fails the run
    GLUE_LEFT=()
    GLUE_CATALOGS_LEFT=()
    GLUE_FAILED=false
    [ ${#GLUE_DENIED[@]} -eq 0 ] || GLUE_FAILED=true
  fi
  if [ -z "$GLUE_NAME_PATTERN" ]; then
    [ "${1:-}" == quiet ] && return 0
    warn "SCL_PREFIX '$PREFIX' starts with a digit, so the federated Glue connections of this deployment"
    warn "are not named ${GLUE_NAME_PREFIX}* and are not looked for. Check for them by hand:"
    warn "  aws glue get-connections --region $REGION --query 'ConnectionList[].Name'"
    [ "$CREATOR" == yes ] && creator_teardown native
    return 0
  fi
  find_connector_sg || { GLUE_FAILED=true; return 0; }
  if [ -z "$GLUE_ACCOUNT" ]; then
    GLUE_ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>/dev/null)
    GLUE_ROLE_ARN="arn:${GLUE_PARTITION}:iam::${GLUE_ACCOUNT}:role/${STACK_PREFIX}-federated-catalog-role"
    GLUE_PRINCIPAL=$(caller_principal)
  fi
  if ! out=$(aws glue get-connections --region "$REGION" --hide-password \
      --query "ConnectionList[].[Name, Status || '-', ConnectionProperties.ROLE_ARN || '-', join(' ', PhysicalConnectionRequirements.SecurityGroupIdList || \`[]\`) || '-']" \
      --output text 2>&1); then
    err "Could not list the Glue connections, so this deployment's federated ones are unknown: $out"
    glue_left "$out" "aws glue get-connections --region $REGION --query 'ConnectionList[?starts_with(Name, \`${GLUE_NAME_PREFIX}\`)].Name'"
    return 0
  fi
  # Ours only when the name, the role and the security group all are: dash-stripping and
  # lowercasing give "coa"/"dev-1" and "coa"/"dev1" the same names, but not the same role.
  while IFS=$'\t' read -r name status role sgs; do
    [ -z "$name" ] || [ "$name" == "None" ] && continue
    listed+=("$name")
    if [[ ! "$name" =~ $GLUE_NAME_PATTERN ]]; then
      if [ -n "$CONNECTOR_SG_ID" ] && [[ " $sgs " == *" $CONNECTOR_SG_ID "* ]]; then
        $note "Glue connection $name is not this deployment's but uses its connector security group"
        $note "  $CONNECTOR_SG_ID: $NETWORK_STACK cannot be deleted while it exists."
        GLUE_SG_IN_USE=true
      fi
    elif [ "$role" != "$GLUE_ROLE_ARN" ]; then
      $note "Leaving Glue connection $name: named like this deployment's, but its role is $role,"
      $note "  not $GLUE_ROLE_ARN (another deployment whose prefix and env sanitise the same way)."
      if [ -n "$CONNECTOR_SG_ID" ] && [[ " $sgs " == *" $CONNECTOR_SG_ID "* ]]; then
        $note "  It uses the connector security group $CONNECTOR_SG_ID: $NETWORK_STACK cannot be deleted while it exists."
        GLUE_SG_IN_USE=true
      fi
    elif [ -z "$CONNECTOR_SG_ID" ] || [[ " $sgs " != *" $CONNECTOR_SG_ID "* ]]; then
      $note "Leaving Glue connection $name: it does not use this deployment's connector security group"
      $note "  (${CONNECTOR_SG_ID:-none found in $NETWORK_STACK}; it uses $sgs)."
    elif [[ " ${GLUE_DENIED[*]-} " == *" --catalog-id $name "* || " ${GLUE_DENIED[*]-} " == *" --connection-name $name "* ]]; then
      GLUE_SG_IN_USE=true  # refused earlier in this run, and would be again
    else
      found=$((found + 1))
      case "$CREATOR" in
        yes) await_connection "$name" "$status" && handed+=("$name") ;;
        GONE) delete_federated_connection "$name" "$status" ;;
        *) GLUE_SG_IN_USE=true ;;  # not known whose job it is: leave it
      esac
    fi
  done <<< "$out"
  if [ "$CREATOR" == yes ]; then
    while [ ${#handed[@]} -gt "$CREATOR_BATCH" ]; do
      creator_teardown names "${handed[@]:0:CREATOR_BATCH}"
      handed=("${handed[@]:CREATOR_BATCH}")
    done
    creator_teardown native ${handed[@]+"${handed[@]}"}
  fi

  # Left by an earlier run whose deregistration failed, or by an API delete that stopped half-way.
  if ! out=$(aws lakeformation list-resources --region "$REGION" \
      --query "ResourceInfoList[?RoleArn=='${GLUE_ROLE_ARN}'].ResourceArn" --output text 2>&1); then
    err "Could not list the Lake Formation registrations: $out"
    glue_left "$out" "aws lakeformation list-resources --region $REGION --query \"ResourceInfoList[?RoleArn=='${GLUE_ROLE_ARN}']\""
  else
    for arn in $out; do
      name="${arn##*:connection/}"
      [[ "$arn" == *":connection/"* && "$name" =~ $GLUE_NAME_PATTERN ]] || continue
      [[ " ${GLUE_LEFT[*]-} ${GLUE_DENIED[*]-} " == *" --resource-arn $arn "* ]] && continue  # failed already
      [ "$(status_of EntityNotFoundException aws glue get-connection --name "$name" --region "$REGION" \
        --query Connection.Name --output text)" == "GONE" ] || continue
      found=$((found + 1))
      if dereg=$(aws lakeformation deregister-resource --resource-arn "$arn" --region "$REGION" 2>&1) \
          || [[ "$dereg" == *EntityNotFoundException* ]]; then
        ok "Deregistered $arn from Lake Formation (its connection was already deleted)"
      else
        err "Could not deregister $arn from Lake Formation: $dereg"
        glue_left "$dereg" "aws lakeformation deregister-resource --region $REGION --resource-arn $arn"
      fi
    done
  fi

  # Catalogs whose connection is gone bind to the next connection given their name: list them.
  # Only a Lake Formation admin sees federated catalogs here; to anyone else the list is empty.
  if out=$(aws glue get-catalogs --region "$REGION" --query 'CatalogList[].Name' --output text 2>/dev/null); then
    for name in $out; do
      [[ "$name" =~ $GLUE_NAME_PATTERN ]] || continue
      [[ " ${listed[*]-} " == *" $name "* ]] || GLUE_CATALOGS_LEFT+=("$name")
    done
  fi
  [ "$found" -eq 0 ] && [ "${1:-}" != quiet ] && ok "No federated Glue connections of this deployment (${GLUE_NAME_PREFIX}*)."
  return 0
}

# Step 7: true once no ENI of a deleted federated connection holds the connector security group.
# Glue's own release deletes them; one it detached but left (its connection role went first, in
# step 6) is deleted here. Attached ones are AWS's to release: an account cannot detach them.
# Returns 2 when the lookup fails.
glue_enis_released() {
  local out eni status vpc desc held=()
  if ! out=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=group-id,Values=$CONNECTOR_SG_ID" \
      --query "NetworkInterfaces[].[NetworkInterfaceId, Status, VpcId, Description || '-']" --output text 2>&1); then
    GLUE_HELD_ENIS="unknown (the lookup failed: $out)"
    return 2
  fi
  while IFS=$'\t' read -r eni status vpc desc; do
    [[ "$desc" =~ ^[0-9a-f]{12}-[A-Z][A-Z0-9_]*$ ]] || continue  # "<12 hex>-<ENGINE>": Glue's
    if [ "$status" == "available" ] && [ -n "$VPC_ID" ] && [ "$vpc" == "$VPC_ID" ] \
        && aws ec2 delete-network-interface --network-interface-id "$eni" --region "$REGION" >/dev/null 2>&1; then
      ok "Deleted ENI $eni ($desc), which Glue detached from a deleted federated connection but left"
      continue
    fi
    held+=("$eni")
  done <<< "$out"
  GLUE_HELD_ENIS="${held[*]-}"
  [ ${#held[@]} -eq 0 ]
}

# Polled: done once no ENI is held, or once the lookup fails (GLUE_ENI_RC tells which).
glue_enis_settled() {
  glue_enis_released
  GLUE_ENI_RC=$?
  [ "$GLUE_ENI_RC" -ne 1 ]
}

wait_for_glue_enis() {
  [ -n "$CONNECTOR_SG_ID" ] || return 0
  # A connection that still exists keeps its ENI, maybe an available one: delete none, wait for none.
  [ "$GLUE_SG_IN_USE" = true ] && return 0
  if ! glue_enis_settled; then
    info "Waiting up to ${GLUE_ENI_WAIT_MAX_SECONDS}s for Glue to release the ENIs of deleted federated"
    info "connections on $CONNECTOR_SG_ID ($GLUE_HELD_ENIS); it does about 20 minutes after each delete..."
    if poll "$GLUE_ENI_WAIT_MAX_SECONDS" 30 glue_enis_settled && [ "$GLUE_ENI_RC" -eq 0 ]; then
      ok "Glue released them."
      return 0
    fi
  fi
  [ "$GLUE_ENI_RC" -eq 0 ] && return 0
  if [ "$GLUE_ENI_RC" -eq 2 ]; then
    err "Could not tell whether Glue still holds ENIs of federated connections on $CONNECTOR_SG_ID: $GLUE_HELD_ENIS."
  else
    err "Glue is still releasing the ENIs of deleted federated connections on $CONNECTOR_SG_ID: $GLUE_HELD_ENIS."
    err "  $NETWORK_STACK cannot be deleted until they are gone; run this again in a few minutes."
  fi
  GLUE_FAILED=true
}

# What could not be deleted or looked up, as commands; and, when a catalog is among them, who can.
report_glue_left() {
  local left=(${GLUE_DENIED[@]+"${GLUE_DENIED[@]}"} ${GLUE_LEFT[@]+"${GLUE_LEFT[@]}"})
  [ ${#left[@]} -gt 0 ] || return 0
  err "Federated Glue resources this run could not delete or look up; with the permissions to, run:"
  printf '%s\n' "${left[@]}" | awk '!seen[$0]++ { print "ERROR:   " $0 }' >&2
  if [[ " ${left[*]} " == *" delete-catalog "* ]]; then
    err "The function whose role created these catalogs is gone. Lake Formation lets"
    err "only a data lake administrator grant DROP on them, and Glue deletes no connection its catalog"
    err "still uses. Have one run the commands above, or run this as one (it grants itself DROP); then"
    err "run this again to delete the connections. See \"destroy.sh 说联邦目录删不掉\" in"
    err "docs/deployment-guide/faq.md."
  fi
}

echo ""
echo "Federated Glue connections (${GLUE_NAME_PREFIX}*):"
sweep_federated_connections

# While the creator's function exists, nothing of the above may be left for later: step 6
# deletes the function, and after that only a data lake administrator could finish the job.
if [ "$CREATOR" != GONE ] && { [ "$GLUE_FAILED" = true ] || [ ${#CREATOR_LEFT[@]} -gt 0 ]; }; then
  err "Stopping before any stack is deleted. $CREATOR_FN, whose role created this deployment's"
  err "federated catalogs, still exists; deleting its stack now would leave what is listed here"
  err "and above with nobody who may delete it:"
  printf '%s\n' ${CREATOR_LEFT[@]+"${CREATOR_LEFT[@]}"} ${GLUE_LEFT[@]+"${GLUE_LEFT[@]}"} \
    ${GLUE_DENIED[@]+"${GLUE_DENIED[@]}"} | awk 'NF && !seen[$0]++ { print "ERROR:   " $0 }' >&2
  if [ "$CREATOR_OUTDATED" = true ]; then
    err "The function is from a version that has no teardown call."
    err "Upgrade the deployment to the version of this script (docs/deployment-guide/upgrade.md),"
    err "then run this again."
  else
    err "Run this again once the cause is gone: what is already deleted is skipped."
  fi
  err "No stack was deleted. See \"destroy.sh 说联邦目录删不掉\" in docs/deployment-guide/faq.md."
  exit 1
fi

# The function is gone and Lake Formation refused the caller a catalog. Nothing later in this run
# changes that: step 6 would pass over stacks an earlier run deleted, and step 7 would wait out a
# delete of the network stack that the catalogs' connections make fail. Say it here.
if [ "$CREATOR" == GONE ] && [[ " ${GLUE_DENIED[*]-} " == *" delete-catalog "* ]]; then
  report_glue_left
  err "Stopping before any stack is deleted: ${NETWORK_STACK} cannot be deleted while these"
  err "connections exist. What is already deleted is skipped when this is run again."
  exit 1
fi

# The integ suites' AOSS inspect stack (tests/cdk, stack_kind=aoss-inspect) puts a Lambda and
# a security group into this deployment's VPC, so the network stack cannot delete while it is
# there. Named after the resource prefix alone, like the /<prefix>/opensearch/* it reads.
INSPECT_STACK="${PREFIX}-integ-aoss-inspect"
# Its Lambda's name, for the ENI sweep in step 7. Same string today, but set separately in
# tests/cdk/lib/aoss-inspect-stack.ts, whose test checks both against these two lines.
INSPECT_FN="${PREFIX}-integ-aoss-inspect"
INSPECT_STATUS=$(stack_status "$INSPECT_STACK" "$REGION")
case "$INSPECT_STATUS" in
  GONE|DELETE_COMPLETE|REVIEW_IN_PROGRESS) ;;  # the last holds change sets only
  # Test-only stack: a failed lookup must not mark a customer's run unverified.
  UNKNOWN) warn "Could not check for the integ test inspect stack; the final check looks again." ;;
  DELETE_IN_PROGRESS) STACKS_DELETING+=("$INSPECT_STACK") ;;
  *_IN_PROGRESS) warn "$INSPECT_STACK is $INSPECT_STATUS — not deleting it; see the verification below." ;;
  *)
    echo "Deleting $INSPECT_STACK..."
    if aws cloudformation delete-stack --stack-name "$INSPECT_STACK" --region "$REGION"; then
      STACKS_DELETING+=("$INSPECT_STACK")
    else
      warn "delete-stack failed for $INSPECT_STACK — continuing."
    fi ;;
esac

# ── Step 6: cdk destroy every stack but network ───────────────────────────
# Network is left to step 7: its VPC is what AgentCore's ENIs keep in use.
echo ""
echo "=== Step 6/7: cdk destroy (every stack but network) ==="

# CloudFormation cannot delete a Runtime AgentCore is still deleting (AccessDenied),
# so give step 1's deletes a moment; fix_failed_stack handles stragglers.
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
runtime_gone() { [ "$(runtime_state "$1" "$REGION")" == "GONE" ]; }
DEADLINE=$(( $(date +%s) + RUNTIME_DELETE_WAIT_MAX_SECONDS ))
for RUNTIME_ID in ${DELETED_RUNTIME_IDS[@]+"${DELETED_RUNTIME_IDS[@]}"}; do
  if poll $(( DEADLINE - $(date +%s) )) 10 runtime_gone "$RUNTIME_ID"; then
    ok "AgentCore Runtime $RUNTIME_ID deleted"
  else
    info "AgentCore Runtime $RUNTIME_ID is still being deleted; continuing."
  fi
done

# Fix what a DELETE_FAILED stack is known to fail on (see teardown_failures.py)
# and delete it again. Returns 0 on progress, 1 when it needs a person.
fix_failed_stack() {
  local name="$1" stack_region="$2" action logical physical rtype bucket rows
  local retain=() buckets=() unknown=() kept_sgs=()
  for _ in 1 2 3; do
    buckets=()
    unknown=()
    rows=0
    while IFS=$'\t' read -r action logical physical rtype; do
      rows=$((rows + 1))
      # A Runtime is left out only while it is going away: an earlier run's delete
      # counts as much as step 1's, and one whose delete failed counts for nothing.
      if [ "$rtype" == "AWS::BedrockAgentCore::Runtime" ]; then
        case "$(runtime_state "$physical" "$stack_region")" in
          GONE|DELETING) action="retain-deleted-runtime" ;;
          UNKNOWN) ;;  # unreadable: step 1's record decides
          *) action="unknown" ;;
        esac
      fi
      # A security group kept out of the delete is this script's to delete later (step 7).
      [ "$action" == "retain-runtime-sg" ] && [[ " ${kept_sgs[*]-} " != *" $logical=$physical "* ]] \
        && kept_sgs+=("$logical=$physical")
      case "$action" in
        retain-*) [[ " ${retain[*]-} " == *" $logical "* ]] || retain+=("$logical") ;;
        empty-bucket) buckets+=("$physical") ;;
        *) unknown+=("$logical ($rtype)") ;;
      esac
    done < <(aws cloudformation list-stack-resources --stack-name "$name" --region "$stack_region" \
        --output json 2>/dev/null | python3 "$CLASSIFIER" classify \
        --runtime-sgs "${AGENTCORE_SG_IDS[*]-}" --deleted-runtimes "${DELETED_RUNTIME_IDS[*]-}")

    if [ "$rows" -eq 0 ]; then
      err "$name is DELETE_FAILED with no failed resource this script can fix."
      return 1
    fi
    if [ ${#unknown[@]} -gt 0 ]; then
      err "$name failed to delete for a reason this script does not handle: ${unknown[*]}"
      return 1
    fi
    for bucket in ${buckets[@]+"${buckets[@]}"}; do
      info "$name: access-log bucket $bucket refilled after its auto-delete — emptying it"
      # Server-access-log buckets are unversioned (constructs/access-logs-bucket.ts).
      aws s3 rm "s3://$bucket" --recursive --only-show-errors --region "$stack_region" || return 1
    done
    [ ${#retain[@]} -eq 0 ] && return 0  # emptied buckets: the next pass deletes it
    info "$name: deleting it again without ${retain[*]} (AgentCore still holds or deleted them)"
    if ! aws cloudformation delete-stack --stack-name "$name" --region "$stack_region" \
        --retain-resources "${retain[@]}"; then
      err "delete-stack failed for $name."
      return 1
    fi
    if wait_stack_deleted "$name" "$stack_region"; then
      ok "Deleted $name (kept ${retain[*]})"
      # In no stack from now on: recorded, so that every later run finds it again.
      [ ${#kept_sgs[@]} -eq 0 ] || python3 "$KEPT" keep --prefix "$PREFIX" --env "$ENV" --region "$REGION" \
        --stack "$name" "${kept_sgs[@]/#/--group=}" \
        || warn "Could not record the security groups kept out of $name's delete: ${kept_sgs[*]}"
      return 0
    fi
    [ "$LAST_STATUS" == "DELETE_FAILED" ] || { err "$name is still $LAST_STATUS; run this again."; return 1; }
    # A retained Runtime can let its security group fail next: look again.
  done
  err "$name still failed to delete after 3 attempts."
  return 1
}

# `cdk destroy` stops at the first stack that fails to delete: fix it and run
# again, while that makes progress.
DESTROY_EXIT=1
for PASS in $(seq "$DESTROY_MAX_PASSES"); do
  info "cdk destroy, pass $PASS (concurrency $DESTROY_CONCURRENCY)"
  pnpm --filter coa-infra exec cdk destroy "${NON_NETWORK_IDS[@]}" --exclusively \
    --app "$CDK_OUT_DIR" --force --concurrency "$DESTROY_CONCURRENCY"
  DESTROY_EXIT=$?
  [ "$DESTROY_EXIT" -eq 0 ] && break
  PROGRESS=false
  BLOCKED=false
  for NAME in "${NON_NETWORK_STACKS[@]}"; do
    STACK_REGION=$(region_of "$NAME")
    [ "$(stack_status "$NAME" "$STACK_REGION")" == "DELETE_FAILED" ] || continue
    if fix_failed_stack "$NAME" "$STACK_REGION"; then PROGRESS=true; else BLOCKED=true; fi
  done
  [ "$PROGRESS" = true ] && [ "$BLOCKED" = false ] || break
done

# ── Step 7: finish the network stack ──────────────────────────────────────
# Left until the ENIs in its subnets are gone: AgentCore's (up to ~8 h after the
# runtimes were deleted) and detached Lambda ones.
echo ""
echo "=== Step 7/7: Finish the network stack ==="

DEFERRED=false
NETWORK_FAILED=false
PENDING_SG_IDS=()  # held only by AgentCore's ENIs: the teardown can finish later
PROBLEM_SG_IDS=()  # kept by anything else: a failure
UNPLACED_SG_IDS=()  # of a gone stack of ours, outside the VPC this run knows: named, not deleted
OTHER_ENIS=""      # set by only_agentcore_enis, which a failure without AgentCore's ENIs never calls
NETWORK_REGION=$(region_of "$NETWORK_STACK")
# Only the VPC the network stack created, empty when the deployment was handed its VPC. GuardDuty's
# resources are looked for here, or in the VPC of the stack SCL_DESTROY_VPC_STACK names (below).
OWN_VPC_LOOKUP_ERROR=""  # why OWN_VPC_ID could not be looked up while the stack exists
if OWN_VPC_ID=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$NETWORK_REGION" \
    --query "StackResourceSummaries[?ResourceType=='AWS::EC2::VPC'].PhysicalResourceId" --output text 2>&1); then
  OWN_VPC_ID=$(tr '\t' '\n' <<< "$OWN_VPC_ID" | grep -m1 '^vpc-')
else
  [[ "$OWN_VPC_ID" == *"does not exist"* ]] || OWN_VPC_LOOKUP_ERROR="$OWN_VPC_ID"
  OWN_VPC_ID=""
fi
# That VPC or the one the deployment was handed: where the Lambda ENIs are. The network
# stack records it in a parameter; once the stack is gone, SCL_VPC_ID names it.
VPC_ID="$OWN_VPC_ID"
[ -z "$VPC_ID" ] && VPC_ID=$(aws ssm get-parameter --name "${SSM_PREFIX}/${ENV}/network/vpc-id" \
  --region "$NETWORK_REGION" --query 'Parameter.Value' --output text 2>/dev/null)
{ [ -z "$VPC_ID" ] || [ "$VPC_ID" == "None" ]; } && VPC_ID="${SCL_VPC_ID:-}"

# The VPC of the stack SCL_DESTROY_VPC_STACK names, once it is known to be the VPC this
# deployment was handed: that stack owns exactly one VPC, and it is the one recorded
# above. Empty otherwise, with the reason: an unrecognized VPC is never looked into.
VPC_STACK_VPC_ID=""
VPC_STACK_NOTE=""
if [ -n "$VPC_STACK" ]; then
  if [ -n "$OWN_VPC_ID" ]; then
    VPC_STACK_NOTE="$NETWORK_STACK owns this deployment's VPC ($OWN_VPC_ID) itself"
  elif [ -n "$OWN_VPC_LOOKUP_ERROR" ]; then
    VPC_STACK_NOTE="could not tell whether $NETWORK_STACK owns a VPC: $OWN_VPC_LOOKUP_ERROR"
  elif ! VPC_STACK_VPCS=$(aws cloudformation list-stack-resources --stack-name "$VPC_STACK" --region "$REGION" \
      --query "StackResourceSummaries[?ResourceType=='AWS::EC2::VPC' && ResourceStatus!='DELETE_COMPLETE'].PhysicalResourceId" \
      --output text 2>&1); then
    if [[ "$VPC_STACK_VPCS" == *"does not exist"* ]]; then
      VPC_STACK_NOTE="there is no stack $VPC_STACK in $REGION"
    else
      VPC_STACK_NOTE="could not list the resources of $VPC_STACK: $VPC_STACK_VPCS"
    fi
  else
    # shellcheck disable=SC2206  # split on whitespace: one ID per word, a line per page
    VPC_STACK_VPCS=( ${VPC_STACK_VPCS//None/} )
    if [ ${#VPC_STACK_VPCS[@]} -eq 0 ]; then
      VPC_STACK_NOTE="$VPC_STACK has no VPC among its resources"
    elif [ ${#VPC_STACK_VPCS[@]} -gt 1 ]; then
      VPC_STACK_NOTE="$VPC_STACK has more than one VPC (${VPC_STACK_VPCS[*]})"
    elif [ -z "$VPC_ID" ]; then
      VPC_STACK_NOTE="the VPC this deployment was in is not known: ${SSM_PREFIX}/${ENV}/network/vpc-id is gone and SCL_VPC_ID is not set"
    elif [ "${VPC_STACK_VPCS[0]}" != "$VPC_ID" ]; then
      VPC_STACK_NOTE="its VPC ${VPC_STACK_VPCS[0]} is not the VPC this deployment is recorded in ($VPC_ID)"
    else
      VPC_STACK_VPC_ID="$VPC_ID"
    fi
  fi
fi

# EC2 can still report a dependency for a moment after the last ENI is gone.
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
delete_runtime_sg() {
  SG_DELETE_ERROR=$(aws ec2 delete-security-group --group-id "$1" --region "$REGION" 2>&1 >/dev/null) \
    || [[ "$SG_DELETE_ERROR" == *InvalidGroup.NotFound* ]]
}

# Security groups CloudFormation made for this app's stacks that are in no stack now: a run
# before 1.0.10 kept them out of a delete without recording them. Only in this deployment's
# VPC are they deleted; found where the VPC is not known, they are named and left.
find_unowned_stack_sgs() {
  local out sg vpc stack filters
  filters=("Name=tag:aws:cloudformation:stack-name,Values=$(IFS=,; echo "${APP_STACKS[*]}")")
  [ -n "$VPC_ID" ] && filters+=("Name=vpc-id,Values=$VPC_ID")
  if ! out=$(aws ec2 describe-security-groups --region "$REGION" --filters "${filters[@]}" \
      --query "SecurityGroups[].[GroupId,VpcId,Tags[?Key=='aws:cloudformation:stack-name'].Value | [0]]" \
      --output text 2>&1); then
    warn "Could not look for security groups of this deployment's stacks: $out"
    return 1
  fi
  while read -r sg vpc stack; do
    { [ -z "$sg" ] || [ "$sg" == "None" ]; } && continue
    [[ " ${AGENTCORE_SG_IDS[*]-} " == *" $sg "* ]] && continue
    stack_gone "$stack" "$(region_of "$stack")" || continue  # its stack still has it
    if [ -n "$VPC_ID" ] && [ "$vpc" == "$VPC_ID" ]; then
      add_sg "$sg"
    else
      [[ " ${UNPLACED_SG_IDS[*]-} " == *" $sg "* ]] || UNPLACED_SG_IDS+=("$sg")
    fi
  done <<< "$out"
}

# Delete the security groups no live stack owns any more once nothing holds them: the runtime
# ones (retained, or left by an earlier run), and every one this script kept out of a delete.
sweep_runtime_sgs() {
  local sg owner out
  PENDING_SG_IDS=()
  PROBLEM_SG_IDS=()
  find_runtime_sgs || LOOKUP_FAILED=true
  if out=$(python3 "$KEPT" security-groups --prefix "$PREFIX" --env "$ENV" --region "$REGION"); then
    for sg in $out; do add_sg "$sg"; done
  else
    LOOKUP_FAILED=true
  fi
  find_unowned_stack_sgs || LOOKUP_FAILED=true
  for sg in ${UNPLACED_SG_IDS[@]+"${UNPLACED_SG_IDS[@]}"}; do
    warn "Security group $sg was made for one of this deployment's stacks, which is gone. Not deleted:"
    if [ -n "$VPC_ID" ]; then
      warn "  it is not in $VPC_ID, the VPC this deployment is recorded in."
    else
      warn "  the VPC this deployment was in is not known. Set SCL_VPC_ID to it and run this again."
    fi
    [[ " ${PROBLEM_SG_IDS[*]-} " == *" $sg "* ]] || PROBLEM_SG_IDS+=("$sg")
  done
  for sg in ${AGENTCORE_SG_IDS[@]+"${AGENTCORE_SG_IDS[@]}"}; do
    if ! owner=$(aws ec2 describe-security-groups --region "$REGION" --group-ids "$sg" \
        --query "SecurityGroups[0].Tags[?Key=='aws:cloudformation:stack-name'].Value | [0]" \
        --output text 2>&1); then
      [[ "$owner" == *InvalidGroup.NotFound* ]] && continue  # already deleted
      warn "Could not look up runtime security group $sg: $owner"
      PROBLEM_SG_IDS+=("$sg")
      continue
    fi
    if [ -n "$owner" ] && [ "$owner" != "None" ]; then
      case "$(stack_status "$owner" "$REGION")" in
        GONE|DELETE_COMPLETE) ;;
        UNKNOWN) warn "Could not look up $owner, the stack of $sg"; PROBLEM_SG_IDS+=("$sg"); continue ;;
        *) continue ;;  # its stack deletes it
      esac
    fi
    case "$(sg_holder "$sg")" in
      agentcore) PENDING_SG_IDS+=("$sg") ;;
      none)
        if poll 60 10 delete_runtime_sg "$sg"; then
          ok "Deleted retained security group $sg"
        else
          warn "Could not delete runtime security group $sg: $SG_DELETE_ERROR"
          PROBLEM_SG_IDS+=("$sg")
        fi ;;
      other) warn "ENIs other than AgentCore's hold runtime security group $sg"; PROBLEM_SG_IDS+=("$sg") ;;
      *) PROBLEM_SG_IDS+=("$sg") ;;  # the lookup failed, as sg_holder said
    esac
  done
}

# Detached Lambda ENIs of this deployment's deleted functions; Lambda reclaims
# them on its own schedule, sometimes hours later.
sweep_detached_lambda_enis() {
  [ -z "$VPC_ID" ] && return 0
  local eni desc fn out
  while IFS=$'\t' read -r eni desc; do
    [ -z "$eni" ] && continue
    fn="${desc#AWS Lambda VPC ENI-}"
    # Only once its function is gone: a live one may still use the ENI.
    out=$(aws lambda get-function --function-name "$fn" --region "$REGION" 2>&1 >/dev/null) && continue
    [[ "$out" == *ResourceNotFoundException* ]] || continue
    if out=$(aws ec2 delete-network-interface --network-interface-id "$eni" --region "$REGION" 2>&1); then
      ok "Deleted detached Lambda ENI $eni ($fn)"
    else
      warn "Could not delete detached Lambda ENI $eni: $out"
    fi
  done < <(aws ec2 describe-network-interfaces --region "$REGION" \
    --filters "Name=vpc-id,Values=$VPC_ID" "Name=status,Values=available" \
      "Name=description,Values=AWS Lambda VPC ENI-${STACK_PREFIX}-*,AWS Lambda VPC ENI-${INSPECT_FN}*" \
    --query 'NetworkInterfaces[].[NetworkInterfaceId,Description]' --output text 2>/dev/null)
}

# GuardDuty Runtime Monitoring adds an interface endpoint and a security group to each VPC
# running a monitored task. CloudFormation knows neither, and both keep the subnets and the VPC.
GUARDDUTY_SERVICE="com.amazonaws.${REGION}.guardduty-data"
# Where the sweep looks, and the stack that owns that VPC (its NAT gateway and endpoints
# are not "somebody else's"): the network stack's own VPC, or later the VPC of the stack
# SCL_DESTROY_VPC_STACK names. Empty: nowhere.
GUARDDUTY_VPC_ID="$OWN_VPC_ID"
GUARDDUTY_VPC_STACK="$NETWORK_STACK"
GUARDDUTY_VPC_STACK_REGION="$NETWORK_REGION"
GUARDDUTY_RERUN_VARS=""  # what a re-run needs besides the prefix and the region to find that VPC again
GUARDDUTY_ENDPOINT_DELETE_WAIT_SECONDS=600
GUARDDUTY_SG_DELETE_WAIT_SECONDS=300
GUARDDUTY_ENDPOINTS=()
GUARDDUTY_SGS=()
GUARDDUTY_LEFT=""  # why GuardDuty's resources are still in the VPC: a failure, never a deferral
GUARDDUTY_ASK=false  # left only because SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT is unset
GUARDDUTY_DELETE_FAILED=false  # GUARDDUTY_LEFT says why a delete failed, not a lookup
guardduty_denied() { [[ "$GUARDDUTY_LEFT" == *UnauthorizedOperation* || "$GUARDDUTY_LEFT" == *AccessDenied* ]]; }

# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
guardduty_endpoint_gone() {
  local out
  if out=$(aws ec2 describe-vpc-endpoints --region "$REGION" --vpc-endpoint-ids "$1" \
      --query "VpcEndpoints[?State!='deleted'].VpcEndpointId" --output text 2>&1); then
    [ -z "$out" ] || [ "$out" == "None" ]
  else
    [[ "$out" == *InvalidVpcEndpointId.NotFound* ]]
  fi
}

# Why GuardDuty's endpoint must stay, if anything else may use the VPC: its subnets are shared
# through RAM, or ENIs other than our AgentCore's, ours and those of the stack that owns the VPC
# are left ($@: the endpoints).
guardduty_vpc_in_use() {
  local subnets shared subnet stack_ids out eni desc groups sg foreign=()
  subnets=$(aws ec2 describe-subnets --region "$REGION" --filters "Name=vpc-id,Values=$GUARDDUTY_VPC_ID" \
    --query 'Subnets[].SubnetId' --output text 2>&1) || { echo "could not list its subnets: $subnets"; return; }
  shared=$(aws ram list-resources --region "$REGION" --resource-owner SELF --resource-type ec2:Subnet \
    --query 'resources[].arn' --output text 2>&1) || { echo "could not check for RAM-shared subnets: $shared"; return; }
  # Paginated text output puts each page on a line of its own.
  for subnet in $subnets; do
    [[ " ${shared//[$'\t\n']/ } " == *"/$subnet "* ]] && { echo "subnet $subnet is shared through AWS RAM"; return; }
  done
  stack_ids=$(aws cloudformation list-stack-resources --stack-name "$GUARDDUTY_VPC_STACK" --region "$GUARDDUTY_VPC_STACK_REGION" \
    --query 'StackResourceSummaries[].PhysicalResourceId' --output text 2>&1) \
    || { echo "could not list $GUARDDUTY_VPC_STACK: $stack_ids"; return; }
  out=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$GUARDDUTY_VPC_ID" \
    --query "NetworkInterfaces[?InterfaceType!='agentic_ai' && !starts_with(Description || '', 'AWS Lambda VPC ENI-${STACK_PREFIX}-')].[NetworkInterfaceId,InterfaceType,Description]" \
    --output text 2>&1) || { echo "could not list the ENIs in $GUARDDUTY_VPC_ID: $out"; return; }
  while IFS=$'\t' read -r eni _ desc; do
    [ -n "$eni" ] || continue
    case "$desc" in
      "VPC Endpoint Interface "*|"Interface for NAT Gateway "*)
        [[ " $* ${stack_ids//[$'\t\n']/ } " == *" ${desc##* } "* ]] && continue ;;
    esac
    foreign+=("$eni")
  done <<< "$out"
  # AgentCore's ENIs count as ours only on this deployment's runtime security groups.
  out=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$GUARDDUTY_VPC_ID" \
    --query "NetworkInterfaces[?InterfaceType=='agentic_ai'].[NetworkInterfaceId,join(' ', Groups[].GroupId)]" \
    --output text 2>&1) || { echo "could not list AgentCore's ENIs in $GUARDDUTY_VPC_ID: $out"; return; }
  while IFS=$'\t' read -r eni groups; do
    [ -n "$eni" ] || continue
    for sg in ${groups:-none}; do
      [[ " ${AGENTCORE_SG_IDS[*]-} " == *" $sg "* ]] || { foreign+=("$eni"); break; }
    done
  done <<< "$out"
  [ ${#foreign[@]} -eq 0 ] || echo "other ENIs are still in the VPC: ${foreign[*]}"
}

# Delete GuardDuty's endpoint and security group from GUARDDUTY_VPC_ID, once nothing else can
# use that VPC, if SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1; else say why they stay. That is the
# VPC the network stack created, or the one of the stack SCL_DESTROY_VPC_STACK names. A VPC that
# belongs to neither is not deleted with this deployment, so they block nothing there.
sweep_guardduty_endpoints() {
  local out account id service vpc owner tag reason="" deadline unconfirmed=()
  local sg_name="GuardDutyManagedSecurityGroup-${GUARDDUTY_VPC_ID}"
  GUARDDUTY_LEFT=""
  GUARDDUTY_ASK=false
  GUARDDUTY_DELETE_FAILED=false
  GUARDDUTY_ENDPOINTS=()
  GUARDDUTY_SGS=()
  if [ -n "$OWN_VPC_LOOKUP_ERROR" ]; then
    GUARDDUTY_LEFT="Could not look up the network stack's VPC to check it for GuardDuty's resources: $OWN_VPC_LOOKUP_ERROR"
    return 0
  fi
  [ -n "$GUARDDUTY_VPC_ID" ] || return 0
  account=$(aws sts get-caller-identity --query Account --output text 2>/dev/null)
  if ! out=$(aws ec2 describe-vpc-endpoints --region "$REGION" \
      --filters "Name=vpc-id,Values=$GUARDDUTY_VPC_ID" "Name=service-name,Values=$GUARDDUTY_SERVICE" \
      --query "VpcEndpoints[?State!='deleted'].[VpcEndpointId,ServiceName,VpcId,OwnerId,Tags[?Key=='GuardDutyManaged'].Value | [0]]" \
      --output text 2>&1); then
    GUARDDUTY_LEFT="Could not look up GuardDuty's endpoint in $GUARDDUTY_VPC_ID: $out"
    return 0
  fi
  while IFS=$'\t' read -r id service vpc owner tag; do
    [ -n "$id" ] && [ "$service" == "$GUARDDUTY_SERVICE" ] && [ "$vpc" == "$GUARDDUTY_VPC_ID" ] || continue
    if [ "$owner" == "$account" ] && [ "$tag" == "true" ]; then GUARDDUTY_ENDPOINTS+=("$id"); else unconfirmed+=("$id"); fi
  done <<< "$out"
  if ! out=$(aws ec2 describe-security-groups --region "$REGION" \
      --filters "Name=vpc-id,Values=$GUARDDUTY_VPC_ID" "Name=group-name,Values=$sg_name" \
      --query "SecurityGroups[].[GroupId,GroupName,VpcId,OwnerId,Tags[?Key=='GuardDutyManaged'].Value | [0]]" \
      --output text 2>&1); then
    GUARDDUTY_LEFT="Could not look up GuardDuty's security group in $GUARDDUTY_VPC_ID: $out"
    return 0
  fi
  while IFS=$'\t' read -r id service vpc owner tag; do
    [ -n "$id" ] && [ "$service" == "$sg_name" ] && [ "$vpc" == "$GUARDDUTY_VPC_ID" ] || continue
    if [ "$owner" == "$account" ] && [ "$tag" == "true" ]; then GUARDDUTY_SGS+=("$id"); else unconfirmed+=("$id"); fi
  done <<< "$out"
  [ $(( ${#GUARDDUTY_ENDPOINTS[@]} + ${#GUARDDUTY_SGS[@]} + ${#unconfirmed[@]} )) -gt 0 ] || return 0

  if [ ${#unconfirmed[@]} -gt 0 ]; then
    reason="${unconfirmed[*]} look like GuardDuty's but are not tagged GuardDutyManaged=true in this account"
  elif ! out=$(aws ec2 describe-vpcs --region "$REGION" --vpc-ids "$GUARDDUTY_VPC_ID" \
      --query 'Vpcs[0].OwnerId' --output text 2>&1); then
    [[ "$out" == *InvalidVpcID.NotFound* ]] && return 0
    reason="could not look up $GUARDDUTY_VPC_ID: $out"
  elif [ "$out" != "$account" ]; then
    reason="$GUARDDUTY_VPC_ID belongs to account $out"
  else
    reason=$(guardduty_vpc_in_use ${GUARDDUTY_ENDPOINTS[@]+"${GUARDDUTY_ENDPOINTS[@]}"})
  fi
  local what=""
  [ ${#GUARDDUTY_ENDPOINTS[@]} -gt 0 ] && what="endpoint ${GUARDDUTY_ENDPOINTS[*]}"
  [ ${#GUARDDUTY_SGS[@]} -gt 0 ] && what="${what:+$what and }security group ${GUARDDUTY_SGS[*]}"
  what="GuardDuty Runtime Monitoring left ${what:-resources} in $GUARDDUTY_VPC_ID, outside CloudFormation"
  if [ -n "$reason" ]; then
    GUARDDUTY_LEFT="$what. Not deleting them: $reason."
    return 0
  fi
  if [ "${SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT:-}" != "1" ]; then
    GUARDDUTY_LEFT="$what; the VPC cannot be deleted while they exist."
    GUARDDUTY_ASK=true
    return 0
  fi

  if [ ${#GUARDDUTY_ENDPOINTS[@]} -gt 0 ]; then
    info "Deleting GuardDuty's endpoint ${GUARDDUTY_ENDPOINTS[*]} (SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1) ..."
    # A refused delete comes back in Unsuccessful, with exit status 0.
    if ! out=$(aws ec2 delete-vpc-endpoints --region "$REGION" --vpc-endpoint-ids "${GUARDDUTY_ENDPOINTS[@]}" \
        --query 'Unsuccessful[].[ResourceId,Error.Code,Error.Message]' --output text 2>&1) \
        || { [ -n "$out" ] && [ "$out" != "None" ]; }; then
      GUARDDUTY_LEFT="Could not delete GuardDuty's endpoint ${GUARDDUTY_ENDPOINTS[*]}: $out"
      GUARDDUTY_DELETE_FAILED=true
      return 0
    fi
    for id in "${GUARDDUTY_ENDPOINTS[@]}"; do
      if ! poll "$GUARDDUTY_ENDPOINT_DELETE_WAIT_SECONDS" 15 guardduty_endpoint_gone "$id"; then
        GUARDDUTY_LEFT="GuardDuty's endpoint $id was still being deleted after ${GUARDDUTY_ENDPOINT_DELETE_WAIT_SECONDS}s; run this again."
        return 0
      fi
      ok "Deleted GuardDuty's endpoint $id"
    done
  fi
  # The group stays in use for a short while after the endpoint is gone.
  for id in ${GUARDDUTY_SGS[@]+"${GUARDDUTY_SGS[@]}"}; do
    deadline=$(( $(date +%s) + GUARDDUTY_SG_DELETE_WAIT_SECONDS ))
    until out=$(aws ec2 delete-security-group --region "$REGION" --group-id "$id" 2>&1 >/dev/null) \
        || [[ "$out" == *InvalidGroup.NotFound* ]]; do
      if [[ "$out" != *DependencyViolation* ]] || [ "$(date +%s)" -ge "$deadline" ]; then
        GUARDDUTY_LEFT="Could not delete GuardDuty's security group $id: $out"
        GUARDDUTY_DELETE_FAILED=true
        return 0
      fi
      sleep 10
    done
    ok "Deleted GuardDuty's security group $id"
  done
}

# What to do about GUARDDUTY_LEFT, with the commands for what the last sweep found.
report_guardduty_left() {
  local id
  err "$GUARDDUTY_LEFT"
  if [ "$GUARDDUTY_ASK" = true ]; then
    err "They belong to GuardDuty, so this script deletes them only when asked. Run it again with:"
    err "  SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 ${GUARDDUTY_RERUN_VARS}SCL_PREFIX=$PREFIX AWS_REGION=$REGION ./scripts/destroy.sh $ENV"
  fi
  if guardduty_denied && [ "$GUARDDUTY_DELETE_FAILED" = true ]; then
    err "An IAM policy or SCP denies it. Deleting them needs ec2:DeleteVpcEndpoints and ec2:DeleteSecurityGroup"
    err "on resources tagged GuardDutyManaged=true."
  elif guardduty_denied; then
    [[ "$GUARDDUTY_LEFT" =~ perform:\ ([a-z0-9-]+:[A-Za-z0-9]+) ]] \
      || [[ "$GUARDDUTY_LEFT" =~ calling\ the\ ([A-Za-z0-9]+)\ operation ]]
    err "An IAM policy or SCP denies ${BASH_REMATCH[1]:-a lookup}, which this script needs to find them and check the VPC."
  fi
  if [ $(( ${#GUARDDUTY_ENDPOINTS[@]} + ${#GUARDDUTY_SGS[@]} )) -gt 0 ]; then
    # Copy-pasted as they are: EC2 has no waiter for endpoints, and the group stays in use until one is gone.
    err "Or delete them yourself, the security group once the endpoint is gone (about 2 minutes), then run this again:"
    for id in ${GUARDDUTY_ENDPOINTS[@]+"${GUARDDUTY_ENDPOINTS[@]}"}; do
      err "  aws ec2 delete-vpc-endpoints --region $REGION --vpc-endpoint-ids $id"
      err "  while aws ec2 describe-vpc-endpoints --region $REGION --vpc-endpoint-ids $id --query 'VpcEndpoints[].State' --output text 2>/dev/null | grep -qv deleted; do sleep 15; done"
    done
    for id in ${GUARDDUTY_SGS[@]+"${GUARDDUTY_SGS[@]}"}; do
      err "  aws ec2 delete-security-group --region $REGION --group-id $id"
    done
    err "  ${GUARDDUTY_RERUN_VARS}SCL_PREFIX=$PREFIX AWS_REGION=$REGION ./scripts/destroy.sh $ENV"
    err "Or disable GuardDuty Runtime Monitoring, an account-wide setting; GuardDuty then deletes them itself"
    err "(disabling only its automated agent configuration does not)."
  fi
}

# True while the network stack still has a NAT gateway, Elastic IP or VPC
# endpoint, or that cannot be looked up.
billable_left() {
  local out
  if ! out=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" \
      --region "$NETWORK_REGION" \
      --query "StackResourceSummaries[?contains(['AWS::EC2::NatGateway','AWS::EC2::EIP','AWS::EC2::VPCEndpoint'], ResourceType) && ResourceStatus!='DELETE_COMPLETE'].LogicalResourceId" \
      --output text 2>&1); then
    [[ "$out" != *"does not exist"* ]]
    return
  fi
  [ -n "$out" ] && [ "$out" != "None" ]
}

# True when the network stack failed to delete only what ENIs hold, and none of
# its NAT gateways, Elastic IPs and VPC endpoints is left.
network_failed_only_on_enis() {
  local action rows=0 others=0
  OTHER_ENIS=""
  [ "$(stack_status "$NETWORK_STACK" "$NETWORK_REGION")" == "DELETE_FAILED" ] || return 1
  while IFS=$'\t' read -r action _ _ rtype; do
    rows=$((rows + 1))
    # AgentCore's ENIs carry only the runtime groups, whose rules name CIDRs: they
    # can hold subnets and the VPC, never one of the network stack's own groups.
    [ "$action" == "eni-pinned" ] && [ "$rtype" != "AWS::EC2::SecurityGroup" ] || others=$((others + 1))
  done < <(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" \
      --region "$NETWORK_REGION" --output json 2>/dev/null | python3 "$CLASSIFIER" classify)
  [ "$rows" -gt 0 ] && [ "$others" -eq 0 ] && ! billable_left && only_agentcore_enis
}

# True when the only ENIs left in the VPC are AgentCore's (and Lambda's for this
# deployment's deleted functions); OTHER_ENIS gets the rest, or the lookup error.
only_agentcore_enis() {
  OTHER_ENIS=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$VPC_ID" \
    --query "NetworkInterfaces[?InterfaceType!='agentic_ai' && !starts_with(Description || '', 'AWS Lambda VPC ENI-${STACK_PREFIX}-')].[NetworkInterfaceId,InterfaceType,Description]" \
    --output text 2>&1) && [ -z "$OTHER_ENIS" ]
}

# Only AgentCore's ENIs keep what is left, and AWS releases those on its own.
agentcore_hold() { [ ${#PENDING_SG_IDS[@]} -gt 0 ] && [ ${#PROBLEM_SG_IDS[@]} -eq 0 ]; }
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
runtime_enis_released() {
  local sg
  for sg in "${PENDING_SG_IDS[@]}"; do [ "$(sg_holder "$sg")" == "none" ] || return 1; done
}

# Delete the network stack and wait for CloudFormation's result, retrying once after
# a Lambda ENI sweep. Skipped while it fails only on what AgentCore's ENIs hold: a
# delete would end there again.
finish_network_stack() {
  local out attempt
  stack_gone "$NETWORK_STACK" "$NETWORK_REGION" && return 0
  # Before every delete, as a deferred teardown's re-run comes hours later.
  sweep_guardduty_endpoints  # what it leaves is reported once, at the end
  agentcore_hold && network_failed_only_on_enis && return 0
  for attempt in 1 2; do
    [ "$attempt" -eq 1 ] || sweep_guardduty_endpoints
    info "Deleting $NETWORK_STACK ..."
    if ! out=$(aws cloudformation delete-stack --stack-name "$NETWORK_STACK" \
        --region "$NETWORK_REGION" 2>&1); then
      err "delete-stack failed for $NETWORK_STACK: $out"
      NETWORK_FAILED=true
      return 0
    fi
    if ! poll "$STACK_DELETE_WAIT_MAX_SECONDS" 15 stack_settled "$NETWORK_STACK" "$NETWORK_REGION"; then
      err "$NETWORK_STACK is still $LAST_STATUS after ${STACK_DELETE_WAIT_MAX_SECONDS}s; run this again."
      NETWORK_FAILED=true
      return 0
    fi
    [ "$LAST_STATUS" == "DELETE_FAILED" ] || return 0
    agentcore_hold && network_failed_only_on_enis && return 0  # a retry would end the same way
    # So would one with GuardDuty's resources left for want of the flag or a permission; other refusals may clear.
    { [ "$GUARDDUTY_ASK" = true ] || guardduty_denied; } && return 0
    sweep_detached_lambda_enis  # Lambda can detach more while the stack deletes
  done
}

if [ "$DESTROY_EXIT" -ne 0 ]; then
  warn "Step 6 left stacks behind — not touching the network stack (see the verification below)."
else
  # The inspect stack from step 5 sits in the VPC (Lambda ENIs, a security group).
  FAILED_STACKS=()
  for DELETING_STACK in ${STACKS_DELETING[@]+"${STACKS_DELETING[@]}"}; do
    if wait_stack_deleted "$DELETING_STACK" "$REGION" "$INSPECT_DELETE_WAIT_MAX_SECONDS"; then
      ok "Deleted $DELETING_STACK"
    elif [ "$LAST_STATUS" == "DELETE_FAILED" ]; then
      FAILED_STACKS+=("$DELETING_STACK")
    else
      warn "$DELETING_STACK did not finish deleting — see the verification below."
    fi
  done
  sweep_detached_lambda_enis
  # Its security group can wait on a Lambda ENI the sweep just deleted.
  for DELETING_STACK in ${FAILED_STACKS[@]+"${FAILED_STACKS[@]}"}; do
    info "Deleting $DELETING_STACK again ..."
    if aws cloudformation delete-stack --stack-name "$DELETING_STACK" --region "$REGION" \
        && wait_stack_deleted "$DELETING_STACK" "$REGION" "$INSPECT_DELETE_WAIT_MAX_SECONDS"; then
      ok "Deleted $DELETING_STACK"
    else
      warn "$DELETING_STACK did not finish deleting — see the verification below."
    fi
  done
  sweep_federated_connections quiet  # any created while step 6 ran
  wait_for_glue_enis
  sweep_runtime_sgs
  finish_network_stack
  if [ "$ENI_WAIT_MAX_SECONDS" -gt 0 ] && agentcore_hold && [ -z "$GUARDDUTY_LEFT" ] \
      && { stack_gone "$NETWORK_STACK" "$NETWORK_REGION" || network_failed_only_on_enis; }; then
    info "Waiting up to ${ENI_WAIT_MAX_SECONDS}s for AgentCore to release its ENIs..."
    poll "$ENI_WAIT_MAX_SECONDS" 15 runtime_enis_released
    sweep_detached_lambda_enis
    sweep_runtime_sgs
    finish_network_stack
  fi
  # Deferred only while AgentCore's own ENIs hold what is left; anything else fails.
  if [ "$NETWORK_FAILED" = true ] || [ ${#PROBLEM_SG_IDS[@]} -gt 0 ]; then
    NETWORK_FAILED=true
  elif ! stack_gone "$NETWORK_STACK" "$NETWORK_REGION"; then
    # GuardDuty's group holds the VPC without an ENI, which the classifier would count as AgentCore's.
    if agentcore_hold && network_failed_only_on_enis && [ -z "$GUARDDUTY_LEFT" ]; then
      DEFERRED=true
    else
      NETWORK_FAILED=true
      err "$NETWORK_STACK is not deleted, and not only because of AgentCore's ENIs:"
      aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$NETWORK_REGION" \
        --query "StackResourceSummaries[?ResourceStatus=='DELETE_FAILED'].[LogicalResourceId,ResourceStatusReason]" \
        --output text 2>&1 | sed 's/^/  /' >&2
      # shellcheck disable=SC2001  # sed prefixes every line of multi-line output; ${var//…} can't do a per-line prefix
      [ -n "$OTHER_ENIS" ] && { err "ENIs in $VPC_ID other than AgentCore's:"; echo "$OTHER_ENIS" | sed 's/^/  /' >&2; }
      # A VPC that "has dependencies" names none of them. A group no stack deleted is the usual one.
      if [ -n "$VPC_ID" ]; then
        LEFT_SGS=$(aws ec2 describe-security-groups --region "$REGION" --filters "Name=vpc-id,Values=$VPC_ID" \
          --query "SecurityGroups[?GroupName!='default'].[GroupId,GroupName]" --output text 2>/dev/null)
        if [ -n "$LEFT_SGS" ] && [ "$LEFT_SGS" != "None" ]; then
          err "Security groups still in $VPC_ID (the VPC is not deleted while one is left):"
          # shellcheck disable=SC2001
          echo "$LEFT_SGS" | sed 's/^/  /' >&2
        fi
      fi
    fi
  elif [ ${#PENDING_SG_IDS[@]} -gt 0 ]; then
    DEFERRED=true
  else
    ok "Deleted $NETWORK_STACK and the runtime security groups."
  fi
  if [ -n "$GUARDDUTY_LEFT" ] && ! stack_gone "$NETWORK_STACK" "$NETWORK_REGION"; then
    NETWORK_FAILED=true
    report_guardduty_left
  fi
  # The VPC this deployment was handed, when a stack of ours owns it (SCL_DESTROY_VPC_STACK):
  # what GuardDuty left there blocks that stack's deletion. After the network stack, so that
  # this deployment's own interfaces are out of the way. What is left fails the run, as above.
  if [ -n "$VPC_STACK" ] && [ -z "$VPC_STACK_VPC_ID" ]; then
    warn "SCL_DESTROY_VPC_STACK=$VPC_STACK: not looking for GuardDuty's resources in a VPC, because $VPC_STACK_NOTE."
  elif [ -n "$VPC_STACK" ]; then
    info "Looking for what GuardDuty left in $VPC_STACK_VPC_ID, the VPC of $VPC_STACK ..."
    GUARDDUTY_VPC_ID="$VPC_STACK_VPC_ID"
    GUARDDUTY_VPC_STACK="$VPC_STACK"
    GUARDDUTY_VPC_STACK_REGION="$REGION"
    GUARDDUTY_RERUN_VARS="SCL_DESTROY_VPC_STACK=$VPC_STACK SCL_VPC_ID=$VPC_STACK_VPC_ID "
    sweep_guardduty_endpoints
    if [ -n "$GUARDDUTY_LEFT" ]; then
      NETWORK_FAILED=true
      report_guardduty_left
      err "$VPC_STACK cannot be deleted while they are in its VPC. Run this again, with the variables above,"
      err "once nothing but that stack's own resources is left in $VPC_STACK_VPC_ID."
    fi
  fi
fi

# ── Verify ────────────────────────────────────────────────────────────────
echo ""
echo "=== Post-destroy verification ==="
REMAINING=""
note_remaining() {
  local status
  status=$(stack_status "$1" "$2")
  case "$status" in
    GONE|DELETE_COMPLETE|REVIEW_IN_PROGRESS) ;;  # the last holds change sets only
    UNKNOWN) LOOKUP_FAILED=true ;;
    *) REMAINING="${REMAINING}$1"$'\t'"$status"$'\n' ;;
  esac
}
for i in "${!APP_STACKS[@]}"; do
  note_remaining "${APP_STACKS[$i]}" "${APP_STACK_REGIONS[$i]}"
done
# Looked up again, so one that step 5 could not see is still reported; customers never have it,
# so a failed lookup only warns instead of marking their run unverified.
INSPECT_STATUS=$(stack_status "$INSPECT_STACK" "$REGION")
case "$INSPECT_STATUS" in
  GONE|DELETE_COMPLETE|REVIEW_IN_PROGRESS) ;;
  UNKNOWN) warn "Could not check for the integ test inspect stack." ;;
  *) REMAINING="${REMAINING}${INSPECT_STACK}"$'\t'"${INSPECT_STATUS}"$'\n' ;;
esac
# Any other stack under this prefix (one the app no longer synthesizes, or one still
# being created at step 5) is a leftover too; a sibling deployment's are not ours.
while IFS=$'\t' read -r NAME _; do
  [ -z "$NAME" ] || [[ " ${APP_STACKS[*]} " == *" $NAME "* ]] && continue
  for SIBLING in $SIBLINGS; do [[ "$NAME" == "$SIBLING"* ]] && continue 2; done
  note_remaining "$NAME" "$REGION"
done <<< "$PREFIX_LIST"
REMAINING=$(echo "$REMAINING" | sed '/^$/d')
if [ ${#GLUE_CATALOGS_LEFT[@]} -gt 0 ]; then
  warn "Federated catalogs left whose connection is gone. They hold nothing up, but a catalog binds"
  warn "to whichever connection is next given its name. Matched by name alone, they may belong to another"
  warn "deployment whose prefix and env sanitise to the same name: check that before running, as a Lake"
  warn "Formation data lake administrator:"
  for NAME in $(printf '%s\n' "${GLUE_CATALOGS_LEFT[@]}" | awk '!seen[$0]++'); do
    warn "  $(grant_drop_command "$NAME")"
    warn "  aws glue delete-catalog --region $REGION --catalog-id $NAME"
  done
fi
if [ ${#CREATOR_LEFT[@]} -gt 0 ]; then  # step 7's sweep, with the function's stack not deleted
  GLUE_FAILED=true
  err "Left by $CREATOR_FN, which was asked to delete or revoke it:"
  printf '%s\n' "${CREATOR_LEFT[@]}" | awk '!seen[$0]++ { print "ERROR:   " $0 }' >&2
fi
report_glue_left
if [ "$LOOKUP_FAILED" = true ]; then
  err "Could not look up everything the teardown needs — cannot verify it. Check manually:"
  err "  aws cloudformation list-stacks --region $REGION"
  exit 1
fi

OTHER_REMAINING=$(echo "$REMAINING" | awk -v network="$NETWORK_STACK" 'NF && $1 != network')
if [ "$DEFERRED" = true ] && [ "$NETWORK_FAILED" = false ] && [ "$GLUE_FAILED" = false ] && [ -z "$OTHER_REMAINING" ]; then
  NETWORK_LEFT=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" \
    --region "$NETWORK_REGION" \
    --query "StackResourceSummaries[?ResourceStatus!='DELETE_COMPLETE'].[ResourceType,PhysicalResourceId]" \
    --output text 2>/dev/null)
  DELETED_AT=None
  [ ${#PENDING_SG_IDS[@]} -gt 0 ] && DELETED_AT=$(aws ec2 describe-security-groups --region "$REGION" \
    --filters "Name=group-id,Values=$(IFS=,; echo "${PENDING_SG_IDS[*]}")" \
    --query "SecurityGroups[].Tags[?Key=='${PREFIX}:runtime-deleted-at'].Value | [] | [0]" --output text 2>/dev/null)
  echo ""
  echo "=== Teardown deferred: AWS still holds the AgentCore Runtimes' ENIs ==="
  echo "Deleted what this script runs continuously: Neptune, OpenSearch, the Fargate"
  echo "services, and the NAT gateway and VPC endpoints of a VPC COA created itself."
  echo "A VPC the deployment tool's VPC stack created keeps its NAT gateways, interface"
  echo "endpoints and Elastic IPs, billed until that stack is deleted (the uninstall"
  echo "guide's VPC and address stack steps, after this script exits 0)."
  echo "A database or search domain this deployment keeps (listed at the end, if it keeps"
  echo "any) was not deleted and goes on running."
  echo "What this script still deletes on its next run is network configuration AWS does"
  echo "not charge for (COA's network stack, the security groups the runtimes' ENIs hold):"
  [ -n "$NETWORK_LEFT" ] && echo "  $NETWORK_STACK: ${NETWORK_LEFT//$'\n'/$'\n'  $NETWORK_STACK: }"
  for SG_ID in ${PENDING_SG_IDS[@]+"${PENDING_SG_IDS[@]}"}; do echo "  security group held by the runtimes' ENIs: $SG_ID"; done
  echo ""
  if [ -n "$DELETED_AT" ] && [ "$DELETED_AT" != "None" ]; then
    echo "The runtimes were deleted at $DELETED_AT; AWS releases their ENIs up to about 8 hours later (a little over 8 has been seen)."
  fi
  echo "Then run this again to delete the rest:"
  RERUN_VARS="SCL_PREFIX=$PREFIX AWS_REGION=$REGION"
  [ -n "${SCL_VPC_ID:-}" ] && RERUN_VARS="$RERUN_VARS SCL_VPC_ID=$SCL_VPC_ID"
  echo "  $RERUN_VARS ./scripts/destroy.sh $ENV"
  echo "Or by hand, once those ENIs are gone:"
  for SG_ID in ${PENDING_SG_IDS[@]+"${PENDING_SG_IDS[@]}"}; do
    echo "  aws ec2 delete-security-group --region $REGION --group-id $SG_ID"
  done
  [ -n "$NETWORK_LEFT" ] && echo "  aws cloudformation delete-stack --region $NETWORK_REGION --stack-name $NETWORK_STACK"
  report_retained_resources
  exit "$EXIT_DEFERRED"
fi

if [ -n "$REMAINING" ]; then
  echo "The following stacks did not fully delete:" >&2
  echo "$REMAINING" >&2
  echo "" >&2
  # S3 autoDeleteObjects can fail on a tag-propagation race (GetBucketTagging AccessDenied,
  # NoSuchTagSet) that this script cannot prevent. Print remediation for each failed stack.
  while IFS=$'\t' read -r STACK_NAME _; do
    [ -z "$STACK_NAME" ] && continue
    EVENTS=$(aws cloudformation describe-stack-events --stack-name "$STACK_NAME" \
      --region "$(region_of "$STACK_NAME")" \
      --query "StackEvents[?ResourceStatus=='DELETE_FAILED']" --output json 2>/dev/null || echo "[]")

    while IFS=$'\t' read -r LOGICAL_ID PHYSICAL_ID REASON; do
      [ -z "$LOGICAL_ID" ] && continue
      case "$REASON" in
        *GetBucketTagging*AccessDenied*|*NoSuchTagSet*)
          echo "KNOWN ISSUE: $STACK_NAME/$LOGICAL_ID — S3 autoDeleteObjects" >&2
          echo "  custom-resource race (upstream CDK; not fixable in this repo)." >&2
          echo "  Bucket: $PHYSICAL_ID" >&2
          echo "  Fix: re-tag the bucket so the custom resource recognizes it," >&2
          echo "  then re-run this script:" >&2
          echo "    aws s3api put-bucket-tagging --bucket $PHYSICAL_ID --region $REGION \\" >&2
          echo "      --tagging 'TagSet=[{Key=aws-cdk:auto-delete-objects,Value=true}]'" >&2
          echo "" >&2
          ;;
        *BucketNotEmpty*|*"bucket is not empty"*|*"not empty"*)
          echo "KNOWN ISSUE: $STACK_NAME/$LOGICAL_ID — bucket not empty" >&2
          echo "  (autoDeleteObjects custom resource didn't fully clear it —" >&2
          echo "  same upstream CDK race as above). Bucket: $PHYSICAL_ID" >&2
          echo "  Fix: empty it manually (handles versioned buckets too)," >&2
          echo "  then re-run this script:" >&2
          echo "    aws s3api delete-objects --bucket $PHYSICAL_ID --region $REGION --delete \"\$(" >&2
          echo "      aws s3api list-object-versions --bucket $PHYSICAL_ID --region $REGION \\" >&2
          echo "        --output json --query '{Objects: Versions[].{Key:Key,VersionId:VersionId}}')\"" >&2
          echo "" >&2
          ;;
      esac
    done < <(echo "$EVENTS" | python3 -c "
import json, sys
for e in json.load(sys.stdin):
    print(f\"{e.get('LogicalResourceId','')}\t{e.get('PhysicalResourceId','')}\t{e.get('ResourceStatusReason','')}\")
" 2>/dev/null)
  done < <(echo "$REMAINING")

  echo "Check aws cloudformation describe-stack-events --stack-name <name> for" >&2
  echo "the full failure detail, then re-run this script: every step picks up" >&2
  echo "where the last run left off." >&2
  echo "If what holds a stack is a database or search domain this deployment keeps" >&2
  echo "(listed below), that is the kept data, not a fault: see the top of this script." >&2
  report_retained_resources
  exit 1
fi

if [ "$DESTROY_EXIT" -ne 0 ] || [ "$NETWORK_FAILED" = true ] || [ "$GLUE_FAILED" = true ]; then
  err "The teardown did not finish; see the errors above."
  if [ ${#PROBLEM_SG_IDS[@]} -gt 0 ]; then
    err "  Security groups left: ${PROBLEM_SG_IDS[*]}. Once nothing holds one (see above), delete it:"
    for SG_ID in "${PROBLEM_SG_IDS[@]}"; do err "    aws ec2 delete-security-group --region $REGION --group-id $SG_ID"; done
  fi
  report_retained_resources
  exit 1
fi

echo "All $STACK_PREFIX stacks deleted."
report_identity_leftovers
report_query_trace_table
report_unowned_leftovers
report_retained_resources
exit 0
