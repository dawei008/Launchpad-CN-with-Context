# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
# shellcheck shell=bash

# AWS partition and DNS suffix of a region, for the deploy, preflight and destroy
# scripts. The ONE place in shell that maps a region to a partition, so no script
# writes `arn:aws:` or a service host by hand (scripts/cn_lint.sh enforces it).
# Same table as libs/ts-shared/src/partition.ts and coa_common.partition.
#
# Sourced, not run. Plain bash 3.2:
#   source "${REPO_ROOT}/scripts/lib/partition.sh"
#   PARTITION="$(coa_partition "$REGION")"        # aws | aws-cn | aws-us-gov
#   DNS_SUFFIX="$(coa_dns_suffix "$REGION")"      # no leading dot

coa_partition() {
  case "${1:-}" in
    cn-*) printf '%s\n' "aws-cn" ;;
    us-gov-*) printf '%s\n' "aws-us-gov" ;;
    *) printf '%s\n' "aws" ;;
  esac
}

coa_dns_suffix() {
  case "${1:-}" in
    cn-*) printf '%s\n' "amazonaws.com.cn" ;;
    *) printf '%s\n' "amazonaws.com" ;;
  esac
}

# Registry host of the account's private ECR in a region.
#   coa_ecr_registry <account-id> <region>
coa_ecr_registry() {
  printf '%s.dkr.ecr.%s.%s\n' "$1" "$2" "$(coa_dns_suffix "$2")"
}

# Base URL of the Bedrock AgentCore data plane in a region (no trailing slash).
coa_agentcore_endpoint() {
  printf 'https://bedrock-agentcore.%s.%s\n' "$1" "$(coa_dns_suffix "$1")"
}
