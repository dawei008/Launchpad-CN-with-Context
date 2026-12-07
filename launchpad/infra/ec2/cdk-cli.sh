#!/bin/bash
# The AWS CDK CLI a Launchpad host runs — pinned here, in one place — and the account's
# shared CDK bootstrap stack (CDKToolkit), which a host only ever READS.
#
#   infra/ec2/bootstrap-host.sh   first boot:  require_cdk_toolkit, install_cdk_cli,
#                                              require_cdk_cli — before anything deploys
#   scripts/host-update.sh        --with-cdk:  the same three, before `cdk deploy`
#
# CDKToolkit is one stack per account and region. Everything that deploys with CDK there
# shares it: its asset bucket, its image repository, its deploy / publishing / execution
# roles. `cdk bootstrap` rewrites that stack whenever the CLI that runs it ships a newer
# bootstrap template, and `npm install --global aws-cdk` without a version is "whatever was
# published today" — so a new host that ran it would upgrade the shared stack as a side
# effect of its first boot, under whatever else is deploying at the time. Two rules follow:
#
#   1. The CLI version is pinned (LAUNCHPAD_CDK_CLI_VERSION). It moves only by a commit
#      that changes this file; `host-update.sh --with-cdk` brings a host to the new pin.
#   2. A host never runs `cdk bootstrap`. It checks that the stack exists and is recent
#      enough for what `infra/app.py` synthesizes, and stops with instructions when it is
#      not. Bootstrapping or upgrading CDKToolkit is a separate operator action, run from
#      the operator's machine with administrator-equivalent credentials and recorded —
#      never something a host does on the way to something else. No host's role has the
#      permission: not this one (launchpad-cn-ec2.yaml), and not the build host's either
#      (platform/buildhost; it assumes the CDK roles to deploy and cannot bootstrap).
#
# Sourced, never executed: no `set` options are changed here. Every function reports on
# stdout / stderr and returns non-zero on failure; the caller decides how to stop.

# Same version as coa/pnpm-lock.yaml resolves for COA's infra (one CLI for both products).
# It reads the cloud assembly the pinned aws-cdk-lib in infra/uv.lock writes; a lib upgrade
# that needs a newer CLI fails `cdk deploy` with a schema-version message — bump this then.
LAUNCHPAD_CDK_CLI_VERSION=2.1127.0
# CDK's default qualifier and the version every stack and asset manifest of infra/app.py
# asks for (`requiresBootstrapStackVersion`); infra/tests/test_cdk_cli.py synthesizes the
# app and fails when either stops matching.
LAUNCHPAD_CDK_BOOTSTRAP_QUALIFIER=hnb659fds
LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION=6

_cdk_cli_exec() { "$@"; }

# cdk_cli_version → stdout: the version of the `cdk` on PATH, empty when there is none.
cdk_cli_version() {
  local out
  out="$(cdk --version 2>/dev/null | head -n 1)" || true
  printf '%s' "${out%% *}"
}

# require_cdk_cli → 0 when the `cdk` on PATH is exactly the pin, 1 (with the reason) otherwise.
require_cdk_cli() {
  local have
  have="$(cdk_cli_version)"
  if [ "$have" = "$LAUNCHPAD_CDK_CLI_VERSION" ]; then
    echo "  cdk cli: $have (the version pinned in infra/ec2/cdk-cli.sh)"
    return 0
  fi
  echo "  cdk cli: ${have:-not installed}, but infra/ec2/cdk-cli.sh pins $LAUNCHPAD_CDK_CLI_VERSION" >&2
  return 1
}

# install_cdk_cli [run-hook] → `npm install --global` of exactly the pinned version.
#   Root-only (a global install). The npm cache is root's own, named explicitly: the
#   caller may have pointed npm at the checkout owner's cache (host-update.sh does), and a
#   root-run install must not leave root-owned entries there.
#   <run-hook> (default: execute) lets a dry run print the command instead.
install_cdk_cli() {
  local run="${1:-_cdk_cli_exec}"
  "$run" npm install --global --no-audit --no-fund --cache /root/.npm \
    "aws-cdk@${LAUNCHPAD_CDK_CLI_VERSION}"
}

# require_cdk_toolkit [region] → 0 when this account's CDK bootstrap stack is present in
#   <region> (default: the AWS CLI's own region) at LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION or
#   newer; 1 with what the operator has to do otherwise. One read of the SSM parameter the
#   bootstrap stack publishes and CloudFormation itself resolves on every `cdk deploy` —
#   nothing is created, changed or bootstrapped here, on any path.
require_cdk_toolkit() {
  local region="${1:-}" name out have
  local -a region_args=()
  name="/cdk-bootstrap/${LAUNCHPAD_CDK_BOOTSTRAP_QUALIFIER}/version"
  if [ -n "$region" ]; then region_args=(--region "$region"); fi
  if ! out="$(aws ssm get-parameter --name "$name" "${region_args[@]}" \
      --query Parameter.Value --output text 2>&1)"; then
    case "$out" in
      *ParameterNotFound*)
        echo "  cdk bootstrap stack: NOT FOUND — $name does not exist${region:+ in $region}." >&2 ;;
      *)
        echo "  cdk bootstrap stack: could not read $name${region:+ in $region}:" >&2
        printf '%s\n' "$out" | sed 's/^/    /' >&2 ;;
    esac
    _cdk_toolkit_instructions >&2
    return 1
  fi
  have="$out"
  case "$have" in
    ''|*[!0-9]*)
      echo "  cdk bootstrap stack: $name holds '$have', not a version number" >&2
      _cdk_toolkit_instructions >&2
      return 1 ;;
  esac
  if [ "$have" -lt "$LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION" ]; then
    echo "  cdk bootstrap stack: version $have, but the Launchpad stacks need $LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION or newer" >&2
    _cdk_toolkit_instructions >&2
    return 1
  fi
  echo "  cdk bootstrap stack: version $have (>= $LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION needed) — read only; this host never bootstraps or upgrades it"
}

_cdk_toolkit_instructions() {
  cat <<'EOF'
  A Launchpad host never runs `cdk bootstrap`: CDKToolkit is shared by everything that
  deploys with CDK in this account and region, and a host must not create or upgrade it on
  the way to something else. Bootstrap (or upgrade) it once, on purpose, from the
  operator's machine with administrator-equivalent credentials (no host's role can, the
  build host's included), with nothing else deploying, and record that it was done —
  then start this again.
EOF
}
