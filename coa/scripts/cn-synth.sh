#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# Synthesize the whole CDK app for ONE region without AWS credentials, and prove
# the templates are for that region's partition.
#
# Why a script: the CDK CLI overwrites CDK_DEFAULT_REGION with the region it
# resolves itself (AWS_REGION, AWS_DEFAULT_REGION, the profile, else us-east-1).
# Setting only CDK_DEFAULT_REGION therefore synthesizes for another region and
# exits 0, whatever region was meant. This script sets all three variables, blocks every
# credential source so the app makes no AWS call and takes its credentialless
# path, and then checks the synthesized network template for the partition's
# VPC endpoint service names, so a synth of the wrong region fails here.
#
# Usage:
#   scripts/cn-synth.sh [-o <outdir>] <region> resource_prefix=<prefix> env=<env> [<context-key>=<value> ...]
#
#   scripts/cn-synth.sh cn-northwest-1 resource_prefix=<prefix> env=<env>
#   scripts/cn-synth.sh -o /tmp/cn-out cn-northwest-1 resource_prefix=<prefix> env=<env> query_trace_history=true
#
# Exit status: 0 synthesized for the right partition; 1 synth failed; 3 the
# templates are not for the requested region's partition; 2 usage error.
# The CDK output directory is printed at the end (default: a new temp directory).
#
# The deployment is named: the app has no default prefix or environment, so both
# resource_prefix=<prefix> and env=<env> must be among the context pairs.
#
# The addresses a deployment with the self-hosted identity provider is handed by
# the addresses stack (entry_eip_allocation_id, entry_ip_address, launchpad_origin)
# are not known to a credentialless synth. Each one not given gets a stand-in from
# the documentation ranges, so the templates this script writes are for checks
# (lint, comparison), never for a deployment.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib/partition.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/partition.sh"

usage() {
  sed -n '16,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

# Stand-ins for the address inputs (RFC 5737 documentation addresses, a made-up allocation id).
STAND_IN_ADDRESSES=(
  "entry_eip_allocation_id=eipalloc-0123456789abcdef0"
  "entry_ip_address=203.0.113.10"
  "launchpad_origin=https://203.0.113.20:8443"
)

OUTDIR=""
while getopts ":o:h" opt; do
  case "$opt" in
    o) OUTDIR="$OPTARG" ;;
    *) usage ;;
  esac
done
shift $((OPTIND - 1))
[ $# -ge 1 ] || usage
REGION="$1"
shift
if [[ ! "$REGION" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]+$ ]]; then
  echo "cn-synth: '$REGION' is not a region name" >&2
  exit 2
fi
CONTEXT=()
GIVEN_KEYS=" "
for pair in "$@"; do
  if [[ "$pair" != *=* ]]; then
    echo "cn-synth: context must be <key>=<value>, got '$pair'" >&2
    exit 2
  fi
  # A key with an empty value names nothing.
  [ -n "${pair#*=}" ] && GIVEN_KEYS+="${pair%%=*} "
  CONTEXT+=(--context "$pair")
done
for name in resource_prefix env; do
  if [[ "$GIVEN_KEYS" != *" $name "* ]]; then
    echo "cn-synth: no ${name}=<...> given, and the app has no default prefix or environment:" \
      "name the deployment to synthesize (resource_prefix=<prefix> env=<env>)" >&2
    exit 2
  fi
done
STAND_INS=()
for pair in "${STAND_IN_ADDRESSES[@]}"; do
  if [[ "$GIVEN_KEYS" != *" ${pair%%=*} "* ]]; then
    STAND_INS+=("$pair")
    CONTEXT+=(--context "$pair")
  fi
done
[ -n "$OUTDIR" ] || OUTDIR="$(mktemp -d "${TMPDIR:-/tmp}/coa-synth-${REGION}-XXXXXX")"

PARTITION="$(coa_partition "$REGION")"
echo "cn-synth: region ${REGION} (${PARTITION}), context: ${*:-none}, output: ${OUTDIR}"
if [ "${#STAND_INS[@]}" -gt 0 ]; then
  echo "cn-synth: stand-in addresses (not for deployment): ${STAND_INS[*]}"
fi

# No credential source may be reachable: AWS_PROFILE must be UNSET (a dummy name
# makes the SDKs fail with ProfileNotFound), the key variables unset, the shared
# files pointed at /dev/null and instance metadata disabled. SCL_* and CDK_*
# settings of the caller must not leak into the synth either.
ENV_ARGS=(-u AWS_PROFILE -u AWS_DEFAULT_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY
  -u AWS_SESSION_TOKEN -u AWS_ROLE_ARN -u AWS_WEB_IDENTITY_TOKEN_FILE
  -u AWS_CONTAINER_CREDENTIALS_RELATIVE_URI -u AWS_CONTAINER_CREDENTIALS_FULL_URI
  -u CDK_DEFAULT_ACCOUNT)
while IFS='=' read -r name _; do
  case "$name" in SCL_*) ENV_ARGS+=(-u "$name") ;; esac
done < <(env)

cd "${REPO_ROOT}/infra"
set +e
env "${ENV_ARGS[@]}" \
  AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
  AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" CDK_DEFAULT_REGION="$REGION" \
  pnpm exec cdk synth --quiet --output "$OUTDIR" --no-version-reporting --no-notices \
  ${CONTEXT[@]+"${CONTEXT[@]}"} >"${OUTDIR}.log" 2>&1
SYNTH_RC=$?
set -e
if [ "$SYNTH_RC" -ne 0 ]; then
  echo "cn-synth: cdk synth failed (exit ${SYNTH_RC}); log: ${OUTDIR}.log" >&2
  grep -m1 -E '^Error:|Error: ' "${OUTDIR}.log" | cut -c1-400 >&2 || true
  exit 1
fi

# ── Proof that the templates are for the requested partition ────────────────
# The network stack's interface endpoints for STS and ECR exist in every
# configuration with a created VPC. Their service names carry the `cn.` prefix in
# the China partition and never in the others.
NETWORK_TEMPLATE="$(find "$OUTDIR" -maxdepth 1 -name '*-network.template.json' | head -n 1)"
if [ -z "$NETWORK_TEMPLATE" ]; then
  echo "cn-synth: no network stack template in ${OUTDIR}" >&2
  exit 3
fi
CN_NAMES="$({ grep -o 'cn\.com\.amazonaws\.' "$NETWORK_TEMPLATE" || true; } | wc -l | tr -d ' ')"
ENDPOINTS="$({ grep -o '"AWS::EC2::VPCEndpoint"' "$NETWORK_TEMPLATE" || true; } | wc -l | tr -d ' ')"
if [ "$ENDPOINTS" -eq 0 ]; then
  echo "cn-synth: the network template has no VPC endpoints (imported VPC?), so the partition cannot be proven from it" >&2
  exit 3
fi
if [ "$PARTITION" = "aws-cn" ] && [ "$CN_NAMES" -eq 0 ]; then
  echo "cn-synth: asked for ${REGION} but the network template has no cn.com.amazonaws endpoint service: this is not a China synth" >&2
  exit 3
fi
if [ "$PARTITION" != "aws-cn" ] && [ "$CN_NAMES" -ne 0 ]; then
  echo "cn-synth: asked for ${REGION} but the network template has ${CN_NAMES} cn.com.amazonaws endpoint service(s): this is a China synth" >&2
  exit 3
fi

STACKS="$(find "$OUTDIR" -maxdepth 1 -name '*.template.json' | wc -l | tr -d ' ')"
echo "cn-synth: OK — ${STACKS} stacks for ${REGION} (${PARTITION}); ${ENDPOINTS} VPC endpoints, ${CN_NAMES} with a cn. service name"
echo "cn-synth: templates in ${OUTDIR}"
