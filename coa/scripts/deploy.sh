#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

# Full CDK deployment — preflight, build, synth, deploy.
# CDK handles stack ordering via addDependency() in bin/app.ts.
set -euo pipefail

ENV="${1:-}"
[ $# -gt 0 ] && shift
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# ── Which deployment, from which checkout ────────────────────────────────
# The deployments of an account are told apart by name only, so neither name has
# a default: the environment is the first argument and the prefix is SCL_PREFIX.
# A frozen live environment is refused (platform/guard/frozen-environments.json).
# What is deployed is the commit named in SCL_EXPECT_COMMIT and nothing else:
# the checkout must be at it, with no changed or untracked file.
python3 "$REPO_ROOT/scripts/lib/deploy_target.py" target --tool deploy.sh \
  --prefix="${SCL_PREFIX:-}" --env="$ENV" || exit 2
python3 "$REPO_ROOT/scripts/lib/deploy_target.py" checkout --tool deploy.sh \
  --repo "$REPO_ROOT" --expect-commit="${SCL_EXPECT_COMMIT:-}" || exit 2

# Options after the environment name:
#   --phase 1|2              Deployment phase. Phase 1 deploys the network, eni-warm
#                            and identity stacks only; then the deployment config is
#                            written from the identity stack's outputs
#                            (scripts/cn_deploy_config.py); phase 2 deploys
#                            everything. Also SCL_DEPLOY_PHASE.
#   --publish-assets-first   Build and publish every image and file asset of the
#                            selected stacks before the first stack deploys, so a slow
#                            or failed push shows before any stack depends on it.
#                            Also SCL_PUBLISH_ASSETS_FIRST=true.
#   --publish-assets-only    Publish the assets and stop.
# Image builds use the container engine named by CDK_DOCKER (a wrapper script works).
DEPLOY_PHASE="${SCL_DEPLOY_PHASE:-}"
PUBLISH_ASSETS_FIRST="${SCL_PUBLISH_ASSETS_FIRST:-false}"
PUBLISH_ASSETS_ONLY=false
while [ $# -gt 0 ]; do
  case "$1" in
    --phase)
      [ $# -ge 2 ] || { echo "ERROR: --phase needs a value (1 or 2)" >&2; exit 1; }
      DEPLOY_PHASE="$2"; shift 2 ;;
    --publish-assets-first) PUBLISH_ASSETS_FIRST=true; shift ;;
    --publish-assets-only) PUBLISH_ASSETS_FIRST=true; PUBLISH_ASSETS_ONLY=true; shift ;;
    *) echo "ERROR: unknown argument '$1' (usage: deploy.sh <env> [--phase 1|2] [--publish-assets-first|--publish-assets-only])" >&2; exit 1 ;;
  esac
done
case "$DEPLOY_PHASE" in
  "" | 1 | 2) ;;
  *) echo "ERROR: the deployment phase must be 1 or 2, got '$DEPLOY_PHASE'" >&2; exit 1 ;;
esac
case "$PUBLISH_ASSETS_FIRST" in
  true | false) ;;
  *) echo "ERROR: SCL_PUBLISH_ASSETS_FIRST must be true or false, got '$PUBLISH_ASSETS_FIRST'" >&2; exit 1 ;;
esac

# Required: SCL_PREFIX (the resource prefix) and SCL_EXPECT_COMMIT (above).
# Optional context overrides via environment variables:
# The VPC to deploy into. An environment is deployed into a VPC it is handed by ID:
# the network stack creates no VPC, subnet, route, gateway or endpoint in it and looks
# nothing up, so everything that describes the VPC is given, on every deploy:
#   SCL_VPC_ID=vpc-0123456789abcdef0                  the VPC
#   SCL_VPC_CIDR_BLOCK=10.1.0.0/16                    its primary CIDR
#   SCL_VPC_AZS=<zone-a>,<zone-b>                     two Availability Zones
#   SCL_VPC_PUBLIC_SUBNET_IDS=subnet-...,subnet-...   one public subnet per zone, in the zones' order
#   SCL_VPC_PRIVATE_SUBNET_IDS=subnet-...,subnet-...  one private subnet per zone (with a default route out)
#   SCL_EXECUTE_API_VPC_ENDPOINT_ID=vpce-...          its execute-api interface endpoint, private DNS on
#   SCL_VPC_PRIVATE_ROUTE_TABLE_IDS=rtb-...[,rtb-...] optional: the private subnets' route tables, when
#                                                     cross-network JDBC routes may be written to them
# The entry's load balancer goes in the first public subnet, everything else in the
# private ones. Without SCL_VPC_ID the network stack creates the VPC itself; that is only
# for an environment whose network stack already owns its VPC, which keeps being deployed
# without SCL_VPC_ID and with the SCL_VPC_CIDR it was created with (never change or drop
# it: that replaces the VPC). scripts/cn_deploy_config.py refuses a deploy that would move
# a deployed environment from one kind to the other.
# What the deployment does with its data (default retain: tables, buckets, the graph
# database, the search domain, the identity provider's database and the secrets stay
# when a stack is deleted; deletion protection of the tables and databases is turned
# on after the deploy by scripts/cn_data_protection.py, see the end of this script). A probe
# or trial deployment that is thrown away is declared ephemeral; its data goes with it:
#   SCL_DATA_RETENTION=ephemeral make deploy ENV=<env>
# After `make destroy` of a deployment that kept its data, a deploy under the same
# names from this host is refused until what was kept is imported or deleted
# (scripts/lib/kept_resources.py; the message says how).
# Full request and response logging of the REST API (default false; tokens included):
#   SCL_API_DATA_TRACE=true make deploy ENV=<env>
# Database scan enrichment timeout (minutes; raise for very large sources):
#   SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES=180 make deploy ENV=<env>
# Tier-1 curated metric SQL timeout (seconds; default 35):
#   SCL_TIER1_METRIC_TIMEOUT_SECONDS=75 make deploy ENV=<env>
# Lambda reserved concurrency (default 5; set 0 to disable reserving on
# accounts whose Lambda concurrent-executions quota is the reduced default 10):
#   SCL_LAMBDA_RESERVED_CONCURRENCY=0 make deploy ENV=<env>
# Tier-2 flat NL→SQL ontology FK expansion (on by default; false turns it off)
# and how many walked tables it may append (default 8):
#   SCL_NL2SQL_GRAPH_EXPAND=false make deploy ENV=<env>
#   SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES=12 make deploy ENV=<env>
# Deep-reasoning stop signals (all off by default; see deploying.md
# "Deep-reasoning stop signals"). Confidence and similarity are 0-1 floats,
# stability steps an int 1-20 (default 2), telemetry true/false (default false):
#   SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE=0.7 make deploy ENV=<env>
#   SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD=0.95 SCL_DEEP_REASONING_STABILITY_STEPS=2 make deploy ENV=<env>
#   SCL_DEEP_REASONING_STOP_TELEMETRY=true make deploy ENV=<env>
# Graph sources (RDF_SPARQL: Neptune graphs queried directly). Off by default;
# on/true/1/yes turns them on. Set it on EVERY deploy: an unset value turns them off.
#   SCL_GRAPH_SOURCES=on make deploy ENV=<env>
# Prefer IPv4 in the Python service images (on by default; false keeps
# glibc's IPv6-first order):
#   SCL_PREFER_IPV4=false make deploy ENV=<env>
# Deployment switches (docs/cn/interfaces/switches.md):
#   SCL_NEPTUNE_INSTANCE_CLASS, SCL_QUERY_TRACE_HISTORY
CONTEXT=(--context "env=$ENV")
# Context for every SCL_* setting that is set (shared with deploy-serve.sh).
# shellcheck source=lib/cdk-context.sh source-path=SCRIPTDIR
source "$REPO_ROOT/scripts/lib/cdk-context.sh"

# Parallel image builds (SCL_ASSET_BUILD_CONCURRENCY, default 1). CDK starts no
# image build at all for 0 or a non-number, so reject those before any work.
ASSET_BUILD_CONCURRENCY="${SCL_ASSET_BUILD_CONCURRENCY:-1}"
[[ "$ASSET_BUILD_CONCURRENCY" =~ ^[1-9][0-9]*$ ]] || {
  echo "ERROR: SCL_ASSET_BUILD_CONCURRENCY must be a positive integer (got '$ASSET_BUILD_CONCURRENCY')" >&2
  exit 1
}

# ── Deploy region and deployment switches ────────────────────────────────
# An SCL_* switch value the CDK app would refuse stops here, before anything is
# built (cdk-context.sh sourced the helper).
# shellcheck source=lib/resolve-region.sh source-path=SCRIPTDIR
source "$REPO_ROOT/scripts/lib/resolve-region.sh"
DEPLOY_REGION="$(coa_resolve_region)"
coa_validate_switches "$DEPLOY_REGION" || exit 1

# ── Image inputs ─────────────────────────────────────────────────────────
# A tracked file of an image's build context that differs from the committed
# one renames the image. Refuse the one case that is never meant (a package
# mirror rewrote uv.lock); say so for any other.
# shellcheck source=lib/image-inputs.sh source-path=SCRIPTDIR
source "$REPO_ROOT/scripts/lib/image-inputs.sh"
coa_check_image_inputs "$REPO_ROOT" || exit 1
coa_bundling_mirror_notice

# ── Which stacks ─────────────────────────────────────────────────────────
# Everything, unless phase 1 is asked for. The phases exist because the deployment
# config every other stack is synthesized with (issuer, key address) is written
# from the identity stack as deployed.
STACK_PREFIX="${SCL_PREFIX}-${ENV}"
DEPLOY_STACKS=()
if [ "$DEPLOY_PHASE" = "1" ]; then
  DEPLOY_STACKS=("${STACK_PREFIX}-network" "${STACK_PREFIX}-eni-warm" "${STACK_PREFIX}-identity")
fi

# ── The addresses and the stored config against the identity stack ───────
# The identity stack allocates no address: the entry's Elastic IP and the
# Launchpad console's origin come from the addresses stack (platform/addresses)
# as SCL_ENTRY_EIP_ALLOCATION_ID, SCL_ENTRY_IP_ADDRESS and SCL_LAUNCHPAD_ORIGIN,
# and the app refuses to synthesize without them. They never change for an
# environment. A deploy given other values than the deployed identity stack has
# (another environment's variables file) would move the entry without any error
# at synth or deploy, and the issuer, both certificates and the registered
# redirect URI with it: every phase refuses that first. One read of the stack.
#
# The same read answers one more question: would this deploy replace the entry's
# certificate authority? SCL_ENTRY_CA_GENERATION (1 when unset) against the
# deployed stack's EntryCaGeneration. Every client has imported that authority's
# certificate, so another generation is refused unless
# SCL_ENTRY_CA_REPLACE_CONFIRM names it. SCL_ENTRY_CERTIFICATE_GENERATION, which
# only renews the server certificates, needs no confirmation. The refusal lines
# below keep their wording (tests quote them); the reason is the
# check's own output above them.
#
# /<prefix>/config belongs to no stack and survives a destroy. Its issuer holds
# the entry's address; deployed against another identity stack, every token
# verifier would get an issuer nobody serves. Phase 1 is exempt from that half:
# it deploys the identity stack the config is rebuilt from.
if [ "$DEPLOY_PHASE" = "1" ]; then
  echo "Checking the addresses this deploy is given against the identity stack..."
  if ! python3 "$REPO_ROOT/scripts/cn_deploy_config.py" --check-addresses --env "$ENV" \
      --prefix "$SCL_PREFIX" --region "$DEPLOY_REGION"; then
    echo "ERROR: Refusing to deploy phase 1: it would move the identity stack to other addresses, or the check could not run (above)." >&2
    exit 1
  fi
else
  echo "Checking /${SCL_PREFIX}/config and the addresses against the identity stack..."
  if ! python3 "$REPO_ROOT/scripts/cn_deploy_config.py" --check --env "$ENV" \
      --prefix "$SCL_PREFIX" --region "$DEPLOY_REGION"; then
    echo "ERROR: Refusing to deploy: /${SCL_PREFIX}/config or the addresses do not fit the identity stack, or the check could not run (above)." >&2
    exit 1
  fi
fi

# ── Query trace history against what is deployed ─────────────────────────
# The switch is not remembered between deployments: refuse to turn the history
# off by omission, or to create its table over one kept from before
# (coa_query_trace_guard in scripts/lib/deployment-switches.sh). Phase 1 does not deploy the serve stack.
if [ "$DEPLOY_PHASE" != "1" ]; then
  coa_query_trace_guard "$ENV" "$DEPLOY_REGION" full || exit 1
fi

# ── VPC peering context from the test-databases stack (if deployed) ──
coa_add_jdbc_peering_context

# ponytail: CDK_DOCKER selection — only pick Finch if its daemon is actually
# reachable, matching preflight's check. Otherwise CDK falls back to docker.
# (A bare `command -v finch` would pin a down daemon and fail preflight even
# when Docker is up.)
if [ -z "${CDK_DOCKER:-}" ]; then
  if command -v finch >/dev/null 2>&1 && finch info >/dev/null 2>&1; then
    export CDK_DOCKER=finch
  fi
fi

if [ "${#DEPLOY_STACKS[@]}" -gt 0 ]; then
  echo "=== Deploying to $ENV: phase 1 (${DEPLOY_STACKS[*]}) ==="
else
  echo "=== Deploying to $ENV${DEPLOY_PHASE:+: phase $DEPLOY_PHASE (all stacks)} ==="
fi
echo "CDK context: ${CONTEXT[*]}"

cd "$REPO_ROOT"

# ── Preflight ────────────────────────────────────────────────────────────
echo ""
./scripts/preflight-deploy.sh "$ENV"

# ── Dependencies ─────────────────────────────────────────────────────────
# Install exactly what pnpm-lock.yaml pins. After `git pull`, node_modules still
# holds the previous release's packages; pnpm 10 would build against them, and
# pnpm 11+ runs a plain `pnpm install` before the first `pnpm nx`, which on the
# public repo rewrites pnpm-lock.yaml (it lists workspace packages the mirror
# leaves out) and makes the next `git pull` fail on local changes.
echo ""
echo "Installing locked Node dependencies..."
pnpm install --frozen-lockfile

# ── Build ────────────────────────────────────────────────────────────────
echo ""
echo "Building all packages..."
pnpm nx run-many -t build

# ── CDK synth + deploy ───────────────────────────────────────────────────
echo ""
echo "Synthesizing CDK stacks..."
# From here on only `cdk` commands and read-only checks run (scripts/lib/cdk-context.sh).
coa_export_bundling_index
pnpm --filter coa-infra exec cdk synth "${CONTEXT[@]}" >/dev/null

# ── Build contexts ───────────────────────────────────────────────────────
# Files git does not track inside an image's build context or a Lambda
# function's plain code directory (test output and the like) rename the asset:
# the image would be rebuilt and its service rolled, the function's code
# updated, for no change. The synth just staged them all; look at what is there.
echo ""
echo "Checking the build contexts of images and Lambda code for untracked files..."
coa_check_image_contexts "$REPO_ROOT" "$REPO_ROOT/infra/cdk.out" || exit 1

# ── File modes of what is published ──────────────────────────────────────
# Images and Lambda packages carry the file modes found here. Files other users
# cannot read (a checkout or a synth made under umask 077) give an image that
# cannot read its code and a function that fails at its first import, and the
# asset bucket then keeps that package under the name of the good one.
echo ""
echo "Checking that other users can read the files of the image build contexts and Lambda packages..."
coa_check_asset_modes "$REPO_ROOT" "$REPO_ROOT/infra/cdk.out" || exit 1

# ── Deploy blockers ──────────────────────────────────────────────────────
# A stack whose wiring is incomplete, or that was synthesized with stand-in
# values, carries a rule that makes CloudFormation refuse it. CloudFormation
# does so only when a change set is executed (one can still be created for such
# a stack), so refuse here first, with the reasons, before any image is built
# or any stack is touched.
echo ""
echo "Checking the selected stacks for deploy blockers..."
BLOCKER_RC=0
python3 "$REPO_ROOT/scripts/cn_deploy_blockers.py" "$REPO_ROOT/infra/cdk.out" ${DEPLOY_STACKS[@]+"${DEPLOY_STACKS[@]}"} || BLOCKER_RC=$?
if [ "$BLOCKER_RC" -eq 1 ]; then
  echo "ERROR: Refusing to deploy: the stack(s) above are not deployable yet (reasons above)." >&2
  exit 1
elif [ "$BLOCKER_RC" -ne 0 ]; then
  # Anything but a clean "no blocker" stops here: the synth output could not be
  # read, a selected stack is not in it, or the check itself could not run.
  # CloudFormation enforces the same rules, but this script does not lean on it.
  echo "ERROR: Refusing to deploy: the deploy-blocker check did not complete (exit $BLOCKER_RC)." >&2
  echo "       It reads $REPO_ROOT/infra/cdk.out with python3; see the message above." >&2
  exit 1
fi

# ── Resources an earlier deployment kept ─────────────────────────────────
# A deployment keeps its data when it is destroyed, unless it was declared
# ephemeral (SCL_DATA_RETENTION, infra/lib/utils/environment-policy.ts): its
# tables, buckets, databases, search domain and secrets stay in the account, in
# no stack, under the same names this deployment gives its own. CloudFormation
# cannot create a resource whose name is taken, so a stack created over them
# fails and rolls back. destroy.sh records what it kept on the host it runs on;
# while that record lists resources of the selected stacks, refuse here, saying
# which they are and what can be done (import them, delete them, or use another
# environment name). It reads that file and makes no AWS call.
echo ""
echo "Checking this host's record of resources an earlier ${STACK_PREFIX} kept..."
KEPT_RC=0
python3 "$REPO_ROOT/scripts/lib/kept_resources.py" blocking --prefix "$SCL_PREFIX" --env "$ENV" \
  --region "$DEPLOY_REGION" ${DEPLOY_STACKS[@]+"${DEPLOY_STACKS[@]/#/--stack=}"} || KEPT_RC=$?
if [ "$KEPT_RC" -eq 1 ]; then
  echo "ERROR: Refusing to deploy: the stack(s) above would be created over the resources listed." >&2
  exit 1
elif [ "$KEPT_RC" -ne 0 ]; then
  echo "ERROR: Refusing to deploy: the check of the kept-resources record did not complete (exit $KEPT_RC)." >&2
  exit 1
fi

# The stacks to act on: `--all`, or the phase's stacks and nothing else.
if [ "${#DEPLOY_STACKS[@]}" -gt 0 ]; then
  STACK_ARGS=("${DEPLOY_STACKS[@]}" --exclusively)
else
  STACK_ARGS=(--all)
fi

# ── Publish assets first (optional) ──────────────────────────────────────
# SCL_ASSET_BUILD_CONCURRENCY builds that many images at once. Default 1: each
# parallel build needs its own memory, and on small hosts builds fail or swap.
if [ "$PUBLISH_ASSETS_FIRST" = true ]; then
  echo ""
  echo "Publishing assets..."
  coa_cdk_publishing pnpm --filter coa-infra exec cdk publish-assets --unstable=publish-assets "${STACK_ARGS[@]}" "${CONTEXT[@]}" \
    --concurrency "$ASSET_BUILD_CONCURRENCY"
  if [ "$PUBLISH_ASSETS_ONLY" = true ]; then
    echo ""
    echo "=== Assets for $ENV published; nothing deployed (--publish-assets-only) ==="
    exit 0
  fi
fi

echo ""
echo "Deploying ${DEPLOY_STACKS[*]:-all stacks}..."
# Stacks deploy in parallel where the dependency graph allows. Override with
# SCL_CDK_CONCURRENCY (1 deploys one stack at a time).
# SCL_ASSET_BUILD_CONCURRENCY builds that many images at once. Default 1: each
# parallel build needs its own memory, and on small hosts builds fail or swap.
# coa_cdk_publishing (lib/cdk-context.sh): once more when another deployment of the same
# commit published the same image to the account's asset repository meanwhile.
coa_cdk_publishing pnpm --filter coa-infra exec cdk deploy "${STACK_ARGS[@]}" "${CONTEXT[@]}" --require-approval=never \
  --concurrency "${SCL_CDK_CONCURRENCY:-3}" \
  --asset-build-concurrency "$ASSET_BUILD_CONCURRENCY"

echo ""
echo "=== Deployment to $ENV complete ==="

# ── What is left to do: deletion protection ──────────────────────────────
# The tables, the graph database and the identity provider's database of a
# deployment that keeps its data are meant to be protected against deletion,
# but the templates do not say so: a protected resource cannot be deleted by
# the rollback of a failed first creation, which would leave the stack in
# ROLLBACK_FAILED. It is turned on, and read back, by a step of its own once
# the stacks exist. That step changes the resources themselves, so it runs
# with an operator's credentials: this host's role only deploys through the
# CDK roles (docs/cn/interfaces/dev-setup.md section 6.5).
if [ "$(printf '%s' "${SCL_DATA_RETENTION:-retain}" | tr '[:upper:]' '[:lower:]')" != "ephemeral" ]; then
  echo ""
  echo "NEXT: turn on, and check, the deletion protection of this deployment's tables and databases."
  echo "  It is not in the templates, so that a failed first creation can roll back. With an operator's"
  echo "  credentials (not this host's), from a checkout of the same commit:"
  echo "    scripts/cn_data_protection.py --prefix $SCL_PREFIX --env $ENV --region $DEPLOY_REGION${DEPLOY_PHASE:+ --phase $DEPLOY_PHASE} --enable"
  echo "  The deployment is not finished until that command exits 0."
fi
