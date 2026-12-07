#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

# Pre-deploy validation — catches common silent failures before CDK runs.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ERRORS=0
# Deploy environment, as passed to deploy.sh; names the stacks checked below.
# Neither it nor the prefix (SCL_PREFIX) has a default, and a frozen live
# environment is refused: this script reads the named deployment's stacks.
DEPLOY_ENV="${1:-}"
python3 "$REPO_ROOT/scripts/lib/deploy_target.py" target --tool preflight-deploy.sh \
  --prefix="${SCL_PREFIX:-}" --env="$DEPLOY_ENV" || exit 2

err() { echo "ERROR: $1" >&2; ERRORS=$((ERRORS + 1)); }
warn() { echo "WARN:  $1" >&2; }
ok() { echo "  OK:  $1"; }

echo "=== Pre-deploy preflight checks ==="
echo ""

# Deploy region, resolved the way the CDK CLI resolves it (the profile's region
# included), so preflight validates the region CDK will actually deploy to.
# shellcheck source=lib/resolve-region.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/resolve-region.sh"
REGION="$(coa_resolve_region)"
# Deployment switches: an SCL_* value the CDK app would refuse is reported here.
# See scripts/lib/deployment-switches.sh.
# shellcheck source=lib/deployment-switches.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/deployment-switches.sh"
if SWITCH_ERRORS="$(coa_validate_switches "$REGION" 2>&1)"; then
  ok "Deployment switches valid for $REGION ($(coa_partition "$REGION") partition)"
else
  err "Invalid deployment switch value: ${SWITCH_ERRORS}"
fi

# ── 1. Required toolchain versions (Node, uv, Java 17+, pnpm) ──────────
# Node and uv minimums come from package.json "engines" and pyproject.toml
# "required-version" (see check-tool-version.sh). uv is checked because an old uv
# does not stop `cdk synth`: the Python Lambda bundling falls back to Docker
# after printing uv's version error.
for _tool in node uv; do
  if TOOL_CHECK="$("$REPO_ROOT/scripts/check-tool-version.sh" "$_tool")"; then
    ok "$TOOL_CHECK"
  else
    err "$TOOL_CHECK"
  fi
done

if JAVA_CHECK="$("$REPO_ROOT/scripts/check-java-version.sh")"; then
  ok "$JAVA_CHECK"
else
  err "$JAVA_CHECK"
fi

if command -v pnpm >/dev/null 2>&1; then
  ok "pnpm $(pnpm --version) found"
else
  err "pnpm not found. Run: mise install (or npm install -g pnpm)"
fi

# ── 2. Python pip availability ────────────────────────────────────────────
if command -v pip >/dev/null 2>&1 && pip --version >/dev/null 2>&1; then
  ok "pip functional: $(pip --version 2>&1)"
elif command -v pip3 >/dev/null 2>&1 && pip3 --version >/dev/null 2>&1; then
  ok "pip3 functional (bundler resolves this automatically)"
else
  warn "Neither pip nor pip3 is functional. Docker bundling required."
fi

# ── 3. Container engine (Docker or Finch) ─────────────────────────────────
# A missing engine is an error: five stacks build container images, and there is
# no local fallback for an image (see the helper for the opt-out).
# shellcheck source=lib/container-engine.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/container-engine.sh"
coa_check_container_engine

# ── 3b. ARM64 image builds (vkg, serve, mcp) ──────────────────────────────
# Those stacks pin Platform.LINUX_ARM64 for their image assets. On an x86_64
# host without a qemu-aarch64 binfmt handler the engine pulls the arm64 base
# image and the first RUN step dies with `exec /bin/sh: exec format error` —
# ~20 minutes into the deploy, surfaced only as "Failed to build asset ...".
# Checked offline (no test image pull). On Linux the kernel's binfmt registry
# is authoritative for Docker and Finch alike. Elsewhere (Docker Desktop's VM)
# fall back to buildx, counting only platforms a *running* node detected: a
# trailing `*` (e.g. `linux/arm64*` on a stopped docker-container builder)
# marks a platform someone configured, not one the host can execute.
_arm64_binfmt_registered() {
  for _bf in "${1:-/proc/sys/fs/binfmt_misc}"/qemu-aarch64*; do
    [ -f "$_bf" ] && head -n 1 "$_bf" 2>/dev/null | grep -q '^enabled' && return 0
  done
  return 1
}
# Reads `buildx ls` output on stdin.
_buildx_lists_runnable_arm64() {
  grep -E '[[:space:]]running[[:space:]]' | grep -Eq 'linux/arm64(/v8)?([,[:space:]]|$)'
}
if [ -n "$CONTAINER_ENGINE" ]; then
  HOST_ARCH="$(uname -m)"
  HOST_OS="$(uname -s)"
  if [ "$HOST_ARCH" = "aarch64" ] || [ "$HOST_ARCH" = "arm64" ]; then
    ok "Host is $HOST_ARCH — arm64 image assets build natively"
  elif [ "$HOST_OS" = "Linux" ] && _arm64_binfmt_registered; then
    ok "arm64 emulation available on $HOST_ARCH host (qemu-aarch64 binfmt registered)"
  elif "$CONTAINER_ENGINE" buildx ls 2>/dev/null | _buildx_lists_runnable_arm64; then
    ok "arm64 emulation available on $HOST_ARCH host (buildx lists linux/arm64)"
  elif [ "$HOST_OS" = "Linux" ]; then
    err "Host is $HOST_ARCH and $CONTAINER_ENGINE cannot build linux/arm64 images (needed by the vkg, serve and mcp stacks). Register emulation: docker run --privileged --rm tonistiigi/binfmt --install arm64 — see docs/cn/interfaces/dev-setup.md §6.1"
  else
    warn "Could not confirm $CONTAINER_ENGINE can build linux/arm64 images on this $HOST_ARCH host. Verify with: $CONTAINER_ENGINE run --rm --platform linux/arm64 alpine uname -m (should print aarch64)"
  fi
fi

# ── 4. Smithy-generated artifacts present AND current ────────────────────
# smithy-generated/ is gitignored, so `git pull` leaves it at the previous
# commit's output. Checking only that specs exist would ship handlers against a
# stale generated model — e.g. a renamed enum member fails the Lambda at import.
# Regenerate whenever any codegen input changed since the last generation.
FINGERPRINT="$REPO_ROOT/scripts/smithy-fingerprint.sh"
SMITHY_STATE="$("$FINGERPRINT" state "$REPO_ROOT")"
case "$SMITHY_STATE" in
  current) ok "Smithy generated artifacts are current with the models" ;;
  missing) warn "smithy-generated/ is missing or empty — running 'make generate'..." ;;
  unstamped) warn "smithy-generated/ predates input fingerprinting — regenerating once with 'make generate'..." ;;
  stale) warn "smithy-generated/ is stale (Smithy models or codegen changed since it was generated) — running 'make generate'..." ;;
  *) err "Could not determine the state of smithy-generated/ ($SMITHY_STATE)" ;;
esac

if [ "$SMITHY_STATE" = missing ] || [ "$SMITHY_STATE" = unstamped ] || [ "$SMITHY_STATE" = stale ]; then
  if (cd "$REPO_ROOT" && make generate); then
    if [ "$("$FINGERPRINT" state "$REPO_ROOT")" = current ]; then
      ok "Smithy code generation complete"
    else
      err "'make generate' ran but smithy-generated/ is still not current with the models."
    fi
  else
    err "'make generate' failed. Fix Smithy/Gradle errors above before deploying."
  fi
fi

# ── 5. Pending teardown and network quotas (requires AWS credentials) ────
# REGION was resolved at the top, the way the CDK CLI resolves it.
# A teardown of this deployment that is still waiting for AgentCore to release
# its ENIs leaves the network stack undeployable for up to 8 hours.
TEARDOWN_CHECK="$("$REPO_ROOT/scripts/check-teardown-pending.sh" "$REGION" "$SCL_PREFIX" "$DEPLOY_ENV")"
case $? in
  0) ok "$TEARDOWN_CHECK" ;;
  2) warn "$TEARDOWN_CHECK" ;;
  *) err "$TEARDOWN_CHECK" ;;
esac

VPC_CHECK="$("$REPO_ROOT/scripts/check-vpc-limit.sh" "$REGION" "${SCL_PREFIX}-${DEPLOY_ENV}-network")"
case $? in
  0) ok "$VPC_CHECK" ;;
  2) warn "$VPC_CHECK" ;;
  *) err "$VPC_CHECK" ;;
esac

# ── 6. Lambda reserved-concurrency headroom (requires AWS credentials) ────
# The VKG-reload and doc-preprocessing Lambdas each reserve
# `lambda_reserved_concurrency` (default 5) executions. Lambda refuses ANY
# reservation that would drop account-wide unreserved concurrency below its
# floor of 10 — the reduced default AWS applies to some new accounts. We check
# ACTUAL unreserved headroom (not the raw L-B99A9384 quota) because other
# functions' existing reservations already reduce it. Without this, deploy runs
# ~30 min then fails and rolls back on coa-dev-vkg / coa-dev-sources.
RESERVED_PER_FN="${SCL_LAMBDA_RESERVED_CONCURRENCY:-5}"
if [[ "$RESERVED_PER_FN" =~ ^[0-9]+$ ]] && [ "$RESERVED_PER_FN" -gt 0 ]; then
  if command -v aws >/dev/null 2>&1 && aws sts get-caller-identity >/dev/null 2>&1; then
    NUM_RESERVED_FNS=2 # VkgReloadFn + SourcesPreProcessingFn
    NEEDED=$((RESERVED_PER_FN * NUM_RESERVED_FNS))
    MIN_UNRESERVED=10 # Lambda's hard floor; binding on reduced-quota accounts
    UNRESERVED=$(aws lambda get-account-settings --region "$REGION" \
      --query 'AccountLimit.UnreservedConcurrentExecutions' --output text 2>/dev/null || echo "?")
    if [[ "$UNRESERVED" =~ ^[0-9]+$ ]]; then
      if [ "$((UNRESERVED - NEEDED))" -lt "$MIN_UNRESERVED" ]; then
        err "Lambda concurrency headroom too low in $REGION: $UNRESERVED unreserved, deployment reserves $NEEDED."
        err "Lambda rejects reservations that leave fewer than $MIN_UNRESERVED unreserved executions account-wide."
        err "Fix: request an increase for quota L-B99A9384, or deploy without reservations:"
        err "  SCL_LAMBDA_RESERVED_CONCURRENCY=0 make deploy ENV=<env>"
      else
        ok "Lambda concurrency headroom: $UNRESERVED unreserved, reserving $NEEDED in $REGION"
      fi
    else
      warn "Could not read Lambda account settings — skipping concurrency headroom check"
    fi
  else
    warn "AWS credentials not available — skipping Lambda concurrency check"
  fi
else
  ok "Lambda reserved concurrency disabled (lambda_reserved_concurrency=0) — skipping headroom check"
fi

# ── 7. CDK bootstrap in the deploy region ─────────────────────────────────
# Every stack deploys to the deploy region, so that is the one region checked.
if command -v aws >/dev/null 2>&1 && aws sts get-caller-identity >/dev/null 2>&1; then
  if aws cloudformation describe-stacks --stack-name CDKToolkit --region "$REGION" \
      >/dev/null 2>&1; then
    ok "CDK bootstrapped in $REGION"
  else
    err "CDK is not bootstrapped in $REGION."
    err "Run: npx cdk bootstrap aws://\$(aws sts get-caller-identity --query Account --output text)/$REGION"
  fi
else
  warn "AWS credentials not available — skipping CDK bootstrap check"
fi

# ── 8. Model gateway, OpenSearch service-linked role, identity provider ───

# OpenAI-compatible model gateway: its endpoint root and the ARN of the secret that
# holds its key. The CDK app refuses to synthesize without them.
if [ -n "${SCL_LLM_BASE_URL:-}" ] && [ -n "${SCL_LLM_API_KEY_SECRET_ARN:-}" ]; then
  ok "Model gateway configured (SCL_LLM_BASE_URL, SCL_LLM_API_KEY_SECRET_ARN)"
  case "$SCL_LLM_BASE_URL" in
    http://*) warn "SCL_LLM_BASE_URL is http://: the gateway key would travel unencrypted. Use https:// unless the gateway is reached over a private link only." ;;
  esac
else
  err "The model gateway is not configured: set SCL_LLM_BASE_URL (the gateway's endpoint root, such as https://<host>/v1) and SCL_LLM_API_KEY_SECRET_ARN (the ARN of the Secrets Manager secret that holds its key; never the key itself)."
fi

# OpenSearch Service domain in the VPC: its service-linked role must exist before the
# domain is created; the stacks do not create it (a second creation fails).
if command -v aws >/dev/null 2>&1 && aws sts get-caller-identity >/dev/null 2>&1; then
  if _slr_err="$(aws iam get-role --role-name AWSServiceRoleForAmazonOpenSearchService 2>&1 >/dev/null)"; then
    ok "OpenSearch Service service-linked role exists"
  elif [[ "$_slr_err" == *NoSuchEntity* ]]; then
    err "The service-linked role AWSServiceRoleForAmazonOpenSearchService does not exist, and a VPC domain cannot be created without it. Create it once per account (command below)."
    echo "         aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com" >&2 # cn-lint: allow (an IAM service principal in a hint shown to the operator, not a host)
  else
    warn "Could not check the OpenSearch Service service-linked role (AWSServiceRoleForAmazonOpenSearchService): ${_slr_err}"
  fi
else
  warn "No AWS credentials: the OpenSearch Service service-linked role was not checked."
fi

# Which identity provider the deployment signs in at (SCL_IDENTITY_PROVIDER): the one
# deployed with the product unless the variable says "external".
case "${SCL_IDENTITY_PROVIDER:-bundled}" in
bundled | external) ;;
*) err "SCL_IDENTITY_PROVIDER must be 'bundled' or 'external' (got '${SCL_IDENTITY_PROVIDER}'): a misspelt value must not deploy the default" ;;
esac
if [ "${SCL_IDENTITY_PROVIDER:-bundled}" = "external" ]; then
  # Nothing of an identity provider is deployed: no first administrator to name, no image
  # of it to build. Its settings are checked by cn_deploy_config.py --check, which
  # deploy.sh runs before every phase but the first, and by the synth itself.
  ok "Identity provider: external (SCL_IDENTITY_PROVIDER). None is deployed with this environment; its settings are read from /<prefix>/config (scripts/cn_deploy_config.py --external-provider)"
  if [ -n "${SCL_IDP_ADMIN_USERNAME:-}${SCL_IDP_ADMIN_EMAIL:-}" ]; then
    warn "SCL_IDP_ADMIN_USERNAME / SCL_IDP_ADMIN_EMAIL are set but name nobody here: accounts are the external identity provider's"
  fi
else
  # Self-hosted identity provider: the first administrator, and the two public registries
  # its images are built from (a mirror can be named with a build argument).
  # The first administrator is named by a login name (SCL_IDP_ADMIN_USERNAME, e.g. admin),
  # by an e-mail (SCL_IDP_ADMIN_EMAIL), or by both. A login name in the e-mail variable is
  # what the synth refuses; it is said here first, before anything is built.
  _admin_login="${SCL_IDP_ADMIN_USERNAME:-}"
  _admin_email="${SCL_IDP_ADMIN_EMAIL:-}"
  if [ -n "$_admin_email" ] && ! printf '%s' "$_admin_email" | grep -Eq '^[^@[:space:]]+@[^@[:space:]]+$'; then
    err "SCL_IDP_ADMIN_EMAIL is not an e-mail address ($_admin_email): put a login name that is not an e-mail address into SCL_IDP_ADMIN_USERNAME; the e-mail is then optional"
  elif [ -n "$_admin_login" ] && ! printf '%s' "$_admin_login" | grep -Eiq '^([a-z0-9][a-z0-9._-]{2,31}|[^@[:space:]]+@[^@[:space:]]+)$'; then
    err "SCL_IDP_ADMIN_USERNAME is not a login name ($_admin_login): use 3 to 32 characters, a letter or a digit, then letters, digits, '.', '_' or '-'"
  elif [ -n "$_admin_login" ]; then
    if [ -n "$_admin_email" ]; then
      ok "Identity provider administrator set: signs in as $_admin_login (SCL_IDP_ADMIN_USERNAME), e-mail from SCL_IDP_ADMIN_EMAIL"
    else
      ok "Identity provider administrator set: signs in as $_admin_login (SCL_IDP_ADMIN_USERNAME); no e-mail given, the account gets a placeholder address that receives nothing"
    fi
  elif [ -n "$_admin_email" ]; then
    ok "Identity provider administrator set (SCL_IDP_ADMIN_EMAIL): the e-mail is the login name"
  else
    warn "Neither SCL_IDP_ADMIN_USERNAME nor SCL_IDP_ADMIN_EMAIL is set: the first administrator's e-mail must then be initialAdminEmail in the deployment config (SSM /<prefix>/config). Without any of them, the identity stack carries a deploy blocker and deploy.sh refuses it."
  fi
  if command -v curl >/dev/null 2>&1; then
    # The two images' stock base images, and the variable that names another
    # one (docs/cn/interfaces/dev-setup.md §6). A registry whose image is taken
    # from elsewhere is not probed.
    for _pair in "quay.io|SCL_IMAGE_KEYCLOAK_IMAGE|identity provider" "registry-1.docker.io|SCL_IMAGE_NGINX_IMAGE|JWKS proxy"; do
      IFS='|' read -r _registry _override _what <<<"$_pair"
      if [ -n "${!_override:-}" ]; then
        ok "The ${_what}'s base image comes from ${_override}"
        continue
      fi
      # Any HTTP answer (401 included) means the registry is reachable.
      if curl -s -o /dev/null --max-time 15 "https://${_registry}/v2/"; then
        ok "Image registry reachable: ${_registry}"
      else
        warn "Cannot reach ${_registry} from this host: the ${_what}'s image is built from it. Build where it is reachable, or set ${_override} to the same image in a registry this host reaches (with its digest)."
      fi
    done
  fi
fi

# ── 9. Stale cdk.context.json ────────────────────────────────────────────
if [ -f "$REPO_ROOT/infra/cdk.context.json" ]; then
  warn "infra/cdk.context.json exists — cached lookups may be stale."
  warn "If deploy fails with 'resource not found', delete it: rm infra/cdk.context.json"
fi

# ── Summary ──────────────────────────────────────────────────────────────
echo ""
if [ $ERRORS -gt 0 ]; then
  echo "PREFLIGHT FAILED: $ERRORS error(s) found. Fix before deploying."
  exit 1
else
  echo "Preflight passed."
fi
