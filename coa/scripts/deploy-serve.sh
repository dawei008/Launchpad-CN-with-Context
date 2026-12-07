#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

set -euo pipefail

# Deploy the Serve layer (Context Manager on AgentCore Runtime).
#
# Steps:
#   1. Build arm64 Docker image and push to ECR
#   2. CDK deploy serve stack with the image URI as context
#      (CDK creates/updates CfnRuntime + CfnRuntimeEndpoint)
#
# Prerequisites:
#   - AWS credentials configured
#   - Docker with buildx (arm64 emulation via QEMU or native)
#   - pnpm installed (for CDK)
#   - The rest of the environment already deployed (`make deploy ENV=<env>`); only the
#     serve stack is updated (--exclusively)
#   - The same SCL_* variables used for `make deploy ENV=<env>`: CDK context is not
#     persisted, so an unset one goes back to its default
#
# Usage (neither the environment nor the prefix has a default):
#   SCL_PREFIX=<prefix> SCL_EXPECT_COMMIT=<commit id> ./scripts/deploy-serve.sh <env>
#   SKIP_BUILD=1 ... ./scripts/deploy-serve.sh <env>   # skip Docker build, redeploy with last image
#   IMAGE_TAG=<tag> ... ./scripts/deploy-serve.sh <env>   # default: v<VERSION>-<short commit id>
#   SCL_REQUIRE_APPROVAL=broadening ... ./scripts/deploy-serve.sh <env>   # ask before a change that
#       widens IAM or security-group access (never, the default, | broadening | any-change). The
#       environment's name decides nothing: an environment called "prod" is asked no more than
#       any other. Asking needs a terminal; the CDK CLI stops without one.

ENV="${1:-}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# ── Which deployment, from which checkout ────────────────────────────────────
# The deployments of an account are told apart by name only, so neither name has
# a default: the environment is the first argument and the prefix is SCL_PREFIX.
# A frozen live environment is refused (platform/guard/frozen-environments.json).
# What is deployed is the commit named in SCL_EXPECT_COMMIT and nothing else:
# the checkout must be at it, with no changed or untracked file.
python3 "${REPO_ROOT}/scripts/lib/deploy_target.py" target --tool deploy-serve.sh \
  --prefix="${SCL_PREFIX:-}" --env="$ENV" || exit 2
python3 "${REPO_ROOT}/scripts/lib/deploy_target.py" checkout --tool deploy-serve.sh \
  --repo "$REPO_ROOT" --expect-commit="${SCL_EXPECT_COMMIT:-}" || exit 2
PREFIX="$SCL_PREFIX"

ECR_REPO="${PREFIX}-${ENV}-context-manager"
# Default: the release version (the repository's VERSION, one level above this product)
# and the short commit id. The version says which release the image belongs to; the commit
# keeps the reference immutable, so two builds of one version never share a tag.
if [ -z "${IMAGE_TAG:-}" ]; then
  RELEASE_VERSION="$(tr -d '[:space:]' < "${REPO_ROOT}/../VERSION" 2>/dev/null || true)"
  if [ -z "$RELEASE_VERSION" ]; then
    echo "ERROR: cannot read the release version from ${REPO_ROOT}/../VERSION; the image tag is built from it." >&2
    exit 1
  fi
  IMAGE_TAG="v${RELEASE_VERSION}-$(git -C "${REPO_ROOT}" rev-parse --short HEAD)"
fi

# Resolved the way the CDK CLI resolves it, the profile's region included, so
# this script pushes the ECR image to the same region CDK will deploy the
# stack into.
# shellcheck source=lib/resolve-region.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/resolve-region.sh"
REGION="$(coa_resolve_region)"
# Registry and AgentCore hosts carry the partition's DNS suffix.
# shellcheck source=lib/partition.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/partition.sh"
# An SCL_* switch value the CDK app would refuse stops here, before an image is
# built or pushed (same check as deploy.sh).
# shellcheck source=lib/deployment-switches.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/deployment-switches.sh"
coa_validate_switches "$REGION" || exit 1
# Before anything is installed or built (scripts/lib/cdk-context.sh uses it later).
coa_bundling_index_ok || exit 1
# A tracked file of an image's build context that differs from the committed one
# renames the image (same check as deploy.sh, see scripts/lib/image-inputs.sh).
# shellcheck source=lib/image-inputs.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/image-inputs.sh"
coa_check_image_inputs "$REPO_ROOT" || exit 1
coa_bundling_mirror_notice
# The stored config must name the issuer the identity stack serves: the serve
# runtime verifies tokens against it. The addresses this deploy is given must be
# that stack's too: the whole app is synthesized with them, the serve stack
# included (same check as deploy.sh outside phase 1, see
# scripts/cn_deploy_config.py --check).
if ! python3 "${REPO_ROOT}/scripts/cn_deploy_config.py" --check --env "$ENV" \
    --prefix "$PREFIX" --region "$REGION"; then
  echo "ERROR: Refusing to deploy: /${PREFIX}/config or the addresses do not fit the identity stack, or the check could not run (above)." >&2
  exit 1
fi
# This script deploys the serve stack alone. Turning the query trace history on
# or off also changes the namespace and web stacks, so the switch must be what
# is deployed (coa_query_trace_guard); otherwise use deploy.sh.
coa_query_trace_guard "$ENV" "$REGION" serve || exit 1
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ECR_REGISTRY="$(coa_ecr_registry "${ACCOUNT}" "${REGION}")"
ECR_URI="${ECR_REGISTRY}/${ECR_REPO}"
IMAGE_FULL="${ECR_URI}:${IMAGE_TAG}"

echo "=== Deploying Serve Layer (Context Manager) ==="
echo "  Environment: ${ENV}"
echo "  Image:       ${IMAGE_FULL}"
echo "  Region:      ${REGION}"
echo ""

cd "${REPO_ROOT}"

# ── Dependencies, context and deploy blockers ────────────────────────────────
# All of this comes before the image is built: a serve stack that must not be
# deployed is refused before a repository is created or an image is pushed.

echo ""
echo "--- Installing locked Node dependencies ---"
# Same reason as scripts/deploy.sh: install what pnpm-lock.yaml pins, without
# rewriting it, before pnpm 11+ would run a plain install on its own.
pnpm install --frozen-lockfile

CONTEXT=(--context "env=${ENV}" --context "context_manager_image_uri=${IMAGE_FULL}")
# Same SCL_* settings as deploy.sh, so the serve stack synthesizes the way it was created.
# shellcheck source=lib/cdk-context.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/cdk-context.sh"
# serve-stack reads the peering CIDRs too (cross-VPC JDBC egress on its security
# group), so leaving them out would delete those rules on every serve deploy.
coa_add_jdbc_peering_context

# How much the CDK CLI asks before it applies: an explicit setting, `never` unless
# SCL_REQUIRE_APPROVAL says otherwise (as scripts/deploy.sh always deploys). The
# environment's name decides nothing.
case "${SCL_REQUIRE_APPROVAL:-never}" in
  never | broadening | any-change) APPROVAL="--require-approval=${SCL_REQUIRE_APPROVAL:-never}" ;;
  *)
    echo "ERROR: SCL_REQUIRE_APPROVAL must be never, broadening or any-change, got \"${SCL_REQUIRE_APPROVAL}\"" >&2
    exit 2
    ;;
esac

# ── Deploy blockers ──────────────────────────────────────────────────────────
# Same refusal as deploy.sh, for the one stack this script deploys: synthesize
# with the settings above and stop unless the serve template carries no deploy
# blocker. Anything but a clean "no blocker" stops the deploy.
SERVE_STACK="${PREFIX}-${ENV}-serve"
echo "Checking ${SERVE_STACK} for deploy blockers..."
# Lambda bundling during the synth (scripts/lib/cdk-context.sh). Nothing below runs uv.
coa_export_bundling_index
pnpm --filter coa-infra exec cdk synth "${CONTEXT[@]}" >/dev/null
# Untracked files in an image's build context rename the image (as in deploy.sh).
coa_check_image_contexts "$REPO_ROOT" "${REPO_ROOT}/infra/cdk.out" || exit 1
# Files other users cannot read would be built into the image (as in deploy.sh).
coa_check_asset_modes "$REPO_ROOT" "${REPO_ROOT}/infra/cdk.out" || exit 1
BLOCKER_RC=0
python3 "${REPO_ROOT}/scripts/cn_deploy_blockers.py" "${REPO_ROOT}/infra/cdk.out" "${SERVE_STACK}" || BLOCKER_RC=$?
if [ "$BLOCKER_RC" -eq 1 ]; then
  echo "ERROR: Refusing to deploy: the serve stack is not deployable yet (reasons above)." >&2
  exit 1
elif [ "$BLOCKER_RC" -ne 0 ]; then
  echo "ERROR: Refusing to deploy: the deploy-blocker check did not complete (exit $BLOCKER_RC)." >&2
  echo "       It reads ${REPO_ROOT}/infra/cdk.out with python3; see the message above." >&2
  exit 1
fi

# ── Docker Build & Push ──────────────────────────────────────────────────────

if [ "${SKIP_BUILD:-}" != "1" ]; then
  echo "--- Building arm64 Docker image ---"

  # Ensure ECR repo exists
  aws ecr describe-repositories --repository-names "${ECR_REPO}" --region "${REGION}" > /dev/null 2>&1 || \
    aws ecr create-repository --repository-name "${ECR_REPO}" --image-scanning-configuration scanOnPush=true --region "${REGION}" > /dev/null

  # Login to ECR
  aws ecr get-login-password --region "${REGION}" | \
    docker login --username AWS --password-stdin "${ECR_REGISTRY}"

  # Ensure buildx builder with arm64 support
  BINFMT_TAG="qemu-v8.1.5"
  if ! docker buildx inspect arm64builder > /dev/null 2>&1; then
    docker run --privileged --rm "tonistiigi/binfmt:${BINFMT_TAG}" --install arm64 > /dev/null 2>&1 || true
    docker buildx create --name arm64builder --platform linux/arm64 > /dev/null 2>&1 || true
  fi
  docker buildx use arm64builder

  # With a package mirror set for the build host (SCL_IMAGE_PIP_INDEX_URL,
  # docs/cn/interfaces/dev-setup.md §6): the mirror as build arguments, as the
  # CDK image assets do (infra/lib/utils/image-build-sources.ts).
  IMAGE_BUILD_ARGS=()
  if [ -n "${SCL_IMAGE_PIP_INDEX_URL:-}" ]; then
    IMAGE_BUILD_ARGS=(--build-arg "PIP_INDEX_URL=${SCL_IMAGE_PIP_INDEX_URL}"
      --build-arg "UV_DEFAULT_INDEX=${SCL_IMAGE_PIP_INDEX_URL}")
  fi

  # Build and push
  docker buildx build \
    --platform linux/arm64 \
    -f packages/context-manager/Dockerfile \
    ${IMAGE_BUILD_ARGS[@]+"${IMAGE_BUILD_ARGS[@]}"} \
    -t "${IMAGE_FULL}" \
    --push .

  echo "  Pushed: ${IMAGE_FULL}"
else
  echo "SKIP_BUILD=1 — using existing image ${IMAGE_FULL}"
fi

# ── CDK Deploy ───────────────────────────────────────────────────────────────

echo ""
echo "--- Deploying CDK stack ---"

# --exclusively: only the serve stack. Without it CDK also deploys the stacks serve
# depends on (network, storage, auth, authnz, namespace). Needs those stacks already
# deployed; use `make deploy ENV=<env>` for a fresh environment.
# coa_cdk_publishing (lib/cdk-context.sh): once more when another deployment of the same
# commit published the same image to the account's asset repository meanwhile.
coa_cdk_publishing pnpm --filter coa-infra exec cdk deploy "${SERVE_STACK}" \
  --exclusively \
  "${CONTEXT[@]}" \
  ${APPROVAL}

# ── Post-deploy check ────────────────────────────────────────────────────────
# The runtime takes IAM inbound authentication and expects the user's token the entry forwards.
# Assert only that the runtime exists and is READY; this script runs no end-to-end query.

echo ""
echo "--- Post-deploy check ---"

# shellcheck disable=SC2016  # JMESPath backtick literal, not a shell expansion
RUNTIME_ARN=$(aws cloudformation describe-stacks \
  --stack-name "${PREFIX}-${ENV}-serve" \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentRuntimeArn`].OutputValue' \
  --output text 2>/dev/null || echo "")

if [ -z "${RUNTIME_ARN}" ] || [ "${RUNTIME_ARN}" = "None" ]; then
  echo "  FAILED: stack ${PREFIX}-${ENV}-serve has no AgentRuntimeArn output" >&2
  exit 1
fi
echo "  Runtime ARN: ${RUNTIME_ARN}"

RUNTIME_ID="${RUNTIME_ARN##*/}"
STATUS=""
for attempt in 1 2 3; do
  STATUS=$(aws bedrock-agentcore-control get-agent-runtime \
    --agent-runtime-id "${RUNTIME_ID}" \
    --query 'status' --output text 2>/dev/null || echo "")
  case "${STATUS}" in
    READY) break ;;
    CREATING|UPDATING) echo "  status=${STATUS}, waiting..." ;;
    "") echo "  could not read runtime status (attempt ${attempt}/3)" >&2 ;;
    *) echo "  status=${STATUS}" >&2 ;;
  esac
  [ "${attempt}" -lt 3 ] && sleep 10
done

if [ "${STATUS}" != "READY" ]; then
  echo "  FAILED: runtime ${RUNTIME_ID} is '${STATUS:-unknown}', expected READY" >&2
  echo "  (this script runs no end-to-end query: one needs an IdP token)" >&2
  exit 1
fi
echo "  Runtime status: READY"

# ── Summary ──────────────────────────────────────────────────────────────────

echo ""
echo "=== Serve Layer Deployment Complete ==="
echo "  Stack:    ${PREFIX}-${ENV}-serve"
echo "  Image:    ${IMAGE_FULL}"
echo "  Runtime:  ${RUNTIME_ARN}"
echo ""
# IAM inbound authentication: the entry signs the call and forwards the user's token.
echo "Users reach the runtime through the entry (docs/cn/interfaces/entry.md). Its own endpoint:"
echo "  $(coa_agentcore_endpoint "${REGION}")/runtimes/${RUNTIME_ID}/invocations?qualifier=DEFAULT"
