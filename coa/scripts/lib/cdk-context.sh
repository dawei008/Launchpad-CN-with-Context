# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.
# shellcheck shell=bash

# Source this from a deploy script that has already set CONTEXT=(--context "env=...").
# It appends one `--context key=value` pair for every SCL_* setting that is set, so
# deploy.sh and deploy-serve.sh synthesize with the same settings. CDK context is not
# persisted between deploys: a key a script leaves out goes back to its default.
# The SCL_* variables are documented at the top of scripts/deploy.sh.
# It also defines coa_add_jdbc_peering_context and coa_cdk_publishing, which both scripts call.

# No default prefix: the scripts that source this have refused to run without
# SCL_PREFIX (scripts/lib/deploy_target.py), and the prefix always goes to the app.
CONTEXT+=(--context "resource_prefix=${SCL_PREFIX:?SCL_PREFIX is not set and there is no default prefix: name the deployment}")
[ -n "${SCL_PROJECT_TAG:-}" ]   && CONTEXT+=(--context "project_tag=$SCL_PROJECT_TAG")
# The VPC to deploy into, by ID, and what describes it (infra/lib/stacks/foundation/network-stack.ts).
# With SCL_VPC_ID the network stack creates no network resource and looks nothing up, so the
# app refuses to synthesize unless the VPC's CIDR, its two zones, a public and a private
# subnet in each (in the zones' order) and its execute-api endpoint
# (SCL_EXECUTE_API_VPC_ENDPOINT_ID, below) are all given. The private route tables are
# optional: given, cross-network JDBC routes are written to them. Like every context key
# these must be on every deploy; cn_deploy_config.py refuses a deploy that would move a
# deployed environment between a VPC of its own and one it is handed.
[ -n "${SCL_VPC_ID:-}" ]        && CONTEXT+=(--context "vpc_id=$SCL_VPC_ID")
[ -n "${SCL_VPC_CIDR_BLOCK:-}" ] && CONTEXT+=(--context "vpc_cidr_block=$SCL_VPC_CIDR_BLOCK")
[ -n "${SCL_VPC_AZS:-}" ] && CONTEXT+=(--context "vpc_azs=$SCL_VPC_AZS")
[ -n "${SCL_VPC_PUBLIC_SUBNET_IDS:-}" ] && CONTEXT+=(--context "vpc_public_subnet_ids=$SCL_VPC_PUBLIC_SUBNET_IDS")
[ -n "${SCL_VPC_PRIVATE_SUBNET_IDS:-}" ] && CONTEXT+=(--context "vpc_private_subnet_ids=$SCL_VPC_PRIVATE_SUBNET_IDS")
[ -n "${SCL_VPC_PRIVATE_ROUTE_TABLE_IDS:-}" ] && CONTEXT+=(--context "vpc_private_route_table_ids=$SCL_VPC_PRIVATE_ROUTE_TABLE_IDS")
# Only without SCL_VPC_ID, for an environment whose network stack owns its VPC: the CIDR
# that VPC was created on. It must stay on every deploy of such an environment: left out,
# the VPC goes back to the default CIDR, which replaces it.
[ -n "${SCL_VPC_CIDR:-}" ]      && CONTEXT+=(--context "vpc_cidr=$SCL_VPC_CIDR")
[ -n "${SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES:-}" ] && CONTEXT+=(--context "dbScanEnrichmentTimeoutMinutes=$SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES")
[ -n "${SCL_TIER1_METRIC_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "tier1_metric_timeout_s=$SCL_TIER1_METRIC_TIMEOUT_SECONDS")
[ -n "${SCL_DEEP_REASONING_TIME_BUDGET_SECONDS:-}" ] && CONTEXT+=(--context "deep_reasoning_time_budget_s=$SCL_DEEP_REASONING_TIME_BUDGET_SECONDS")
[ -n "${SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE:-}" ] && CONTEXT+=(--context "deep_reasoning_sufficiency_min_confidence=$SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE")
[ -n "${SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD:-}" ] && CONTEXT+=(--context "deep_reasoning_progress_similarity_threshold=$SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD")
[ -n "${SCL_DEEP_REASONING_STABILITY_STEPS:-}" ] && CONTEXT+=(--context "deep_reasoning_stability_steps=$SCL_DEEP_REASONING_STABILITY_STEPS")
[ -n "${SCL_DEEP_REASONING_STOP_TELEMETRY:-}" ] && CONTEXT+=(--context "deep_reasoning_stop_telemetry=$SCL_DEEP_REASONING_STOP_TELEMETRY")
[ -n "${SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "deep_reasoning_ontology_timeout_s=$SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS")
[ -n "${SCL_NEPTUNE_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "neptune_timeout_s=$SCL_NEPTUNE_TIMEOUT_SECONDS")
[ -n "${SCL_RESOLVE_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "resolve_timeout_s=$SCL_RESOLVE_TIMEOUT_SECONDS")
[ -n "${SCL_NEPTUNE_INSTANCE_CLASS:-}" ] && CONTEXT+=(--context "neptune_instance_class=$SCL_NEPTUNE_INSTANCE_CLASS")
[ -n "${SCL_LAMBDA_RESERVED_CONCURRENCY:-}" ] && CONTEXT+=(--context "lambda_reserved_concurrency=$SCL_LAMBDA_RESERVED_CONCURRENCY")
[ -n "${SCL_NL2SQL_GRAPH_EXPAND:-}" ] && CONTEXT+=(--context "serve_nl2sql_graph_expand=$SCL_NL2SQL_GRAPH_EXPAND")
[ -n "${SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES:-}" ] && CONTEXT+=(--context "serve_nl2sql_graph_expand_max_tables=$SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES")
[ -n "${SCL_PREFER_IPV4:-}" ] && CONTEXT+=(--context "prefer_ipv4=$SCL_PREFER_IPV4")
[ -n "${SCL_GRAPH_SOURCES:-}" ] && CONTEXT+=(--context "graph_sources=$SCL_GRAPH_SOURCES")
# Optional: enables the OoPS! pitfall scan, which sends the serialised ontology to this endpoint.
[ -n "${SCL_OOPS_ENDPOINT:-}" ] && CONTEXT+=(--context "oops_endpoint=$SCL_OOPS_ENDPOINT")

# OpenAI-compatible model gateway: its endpoint root and the ARN of the Secrets
# Manager secret that holds its key. The ARN only: the key itself must never be put
# in a variable, a context value or a file.
[ -n "${SCL_LLM_BASE_URL:-}" ] && CONTEXT+=(--context "llm_base_url=$SCL_LLM_BASE_URL")
# Checked before any script prints its context or puts it on a command line: a
# value that is not a secret's ARN may be the key itself, so it is refused
# without being shown.
# shellcheck source=deployment-switches.sh source-path=SCRIPTDIR
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deployment-switches.sh"
coa_llm_secret_arn_ok || exit 1
[ -n "${SCL_LLM_API_KEY_SECRET_ARN:-}" ] && CONTEXT+=(--context "llm_api_key_secret_arn=$SCL_LLM_API_KEY_SECRET_ARN")
# Operators admitted to the OpenSearch domain: comma-separated IAM ARNs.
[ -n "${SCL_OPENSEARCH_OPERATOR_PRINCIPAL_ARNS:-}" ] && CONTEXT+=(--context "opensearch_operator_principal_arns=$SCL_OPENSEARCH_OPERATOR_PRINCIPAL_ARNS")
# The execute-api interface endpoint of the VPC named by SCL_VPC_ID: the private API admits only it.
[ -n "${SCL_EXECUTE_API_VPC_ENDPOINT_ID:-}" ] && CONTEXT+=(--context "execute_api_vpc_endpoint_id=$SCL_EXECUTE_API_VPC_ENDPOINT_ID")
# OpenSearch domain: TLS policy and engine version, when the region does not accept
# the defaults (docs/cn/interfaces/vector-store.md §9 item 2).
[ -n "${SCL_OPENSEARCH_TLS_SECURITY_POLICY:-}" ] && CONTEXT+=(--context "opensearch_tls_security_policy=$SCL_OPENSEARCH_TLS_SECURITY_POLICY")
[ -n "${SCL_OPENSEARCH_ENGINE_VERSION:-}" ] && CONTEXT+=(--context "opensearch_engine_version=$SCL_OPENSEARCH_ENGINE_VERSION")
# Ontology engine task size (default 8192 CPU units / 32768 MiB).
[ -n "${SCL_ONTOLOGY_TASK_CPU:-}" ] && CONTEXT+=(--context "ontology_task_cpu=$SCL_ONTOLOGY_TASK_CPU")
[ -n "${SCL_ONTOLOGY_TASK_MEMORY_MIB:-}" ] && CONTEXT+=(--context "ontology_task_memory_mib=$SCL_ONTOLOGY_TASK_MEMORY_MIB")
# Identity provider: the first administrator's e-mail, and
# the two public addresses of the environment. The identity stack allocates no address:
# the entry's Elastic IP (allocation id and address) and the Launchpad console's origin
# (https://<address>:<port>) come from the addresses stack (platform/addresses, written
# as these variables by `addresses.py vars`), and the app refuses to synthesize without
# all three.
# SCL_IDENTITY_PROVIDER: which identity provider the deployment signs in at. Unset or
# "bundled": the one deployed with the product (the administrator below is its first
# account). "external": an OpenID Connect provider somebody else runs; the identity stack
# then holds the entry alone and the provider's settings are read from /<prefix>/config
# (docs/cn/interfaces/external-idp.md). Like every context key it must be on every deploy
# once set; cn_deploy_config.py refuses a deploy that would change it on a deployed environment.
[ -n "${SCL_IDENTITY_PROVIDER:-}" ] && CONTEXT+=(--context "identity_provider=$SCL_IDENTITY_PROVIDER")
[ -n "${SCL_IDP_ADMIN_USERNAME:-}" ] && CONTEXT+=(--context "idp_admin_username=$SCL_IDP_ADMIN_USERNAME")
[ -n "${SCL_IDP_ADMIN_EMAIL:-}" ] && CONTEXT+=(--context "idp_admin_email=$SCL_IDP_ADMIN_EMAIL")
[ -n "${SCL_ENTRY_EIP_ALLOCATION_ID:-}" ] && CONTEXT+=(--context "entry_eip_allocation_id=$SCL_ENTRY_EIP_ALLOCATION_ID")
[ -n "${SCL_ENTRY_IP_ADDRESS:-}" ] && CONTEXT+=(--context "entry_ip_address=$SCL_ENTRY_IP_ADDRESS")
[ -n "${SCL_LAUNCHPAD_ORIGIN:-}" ] && CONTEXT+=(--context "launchpad_origin=$SCL_LAUNCHPAD_ORIGIN")
# The Launchpad host's own Elastic IP: the only address the entry accepts the console's
# tokens from, and a second address on the console's certificate (for the administrator
# who reaches the host directly). It comes from the addresses stack with the three above
# (platform/addresses/addresses.py vars), so the first deploy already carries it and no
# redeploy follows the host's creation. Optional here because an addresses stack without
# the host's address gives no value for it. Like every
# context key it must be given on every deploy: a deploy without it issues the console's
# certificate for the console's address alone again and the data pages answer 401.
[ -n "${SCL_LAUNCHPAD_HOST_ADDRESS:-}" ] && CONTEXT+=(--context "launchpad_host_address=$SCL_LAUNCHPAD_HOST_ADDRESS")
# Renewal of the entry's certificates (docs/cn/interfaces/entry.md §3). Both are labels of
# the operator's choosing, "1" when unset, and like every context key they must be on
# every deploy once set.
#   SCL_ENTRY_CERTIFICATE_GENERATION  a changed value issues the two server certificates
#       (the entry's and the Launchpad console's) again from the same authority: clients
#       keep the CA certificate they imported.
#   SCL_ENTRY_CA_GENERATION  a changed value replaces the authority itself: every client
#       must import the new CA certificate. scripts/deploy.sh refuses a value other than
#       the deployed stack's unless SCL_ENTRY_CA_REPLACE_CONFIRM names the same value
#       (cn_deploy_config.py; that variable is read there, it is not context).
[ -n "${SCL_ENTRY_CERTIFICATE_GENERATION:-}" ] && CONTEXT+=(--context "entry_certificate_generation=$SCL_ENTRY_CERTIFICATE_GENERATION")
[ -n "${SCL_ENTRY_CA_GENERATION:-}" ] && CONTEXT+=(--context "entry_ca_generation=$SCL_ENTRY_CA_GENERATION")
# The entry task's memory (1024, 2048, 3072 or 4096 MiB; default 2048) and its
# request-body budgets in bytes (docs/cn/interfaces/entry.md §14.4, §14.6).
[ -n "${SCL_ENTRY_MEMORY_MIB:-}" ] && CONTEXT+=(--context "entry_memory_mib=$SCL_ENTRY_MEMORY_MIB")
[ -n "${SCL_ENTRY_API_BODY_BUDGET_BYTES:-}" ] && CONTEXT+=(--context "entry_api_body_budget_bytes=$SCL_ENTRY_API_BODY_BUDGET_BYTES")
[ -n "${SCL_ENTRY_API_BODY_USER_SHARE_BYTES:-}" ] && CONTEXT+=(--context "entry_api_body_user_share_bytes=$SCL_ENTRY_API_BODY_USER_SHARE_BYTES")
[ -n "${SCL_ENTRY_API_BODY_ADDRESS_SHARE_BYTES:-}" ] && CONTEXT+=(--context "entry_api_body_address_share_bytes=$SCL_ENTRY_API_BODY_ADDRESS_SHARE_BYTES")
# Full PostgreSQL version of the identity provider's database, when the region does not
# accept the default (major version 16).
[ -n "${SCL_IDP_POSTGRES_VERSION:-}" ] && CONTEXT+=(--context "idp_postgres_version=$SCL_IDP_POSTGRES_VERSION")

# Base URI of ontology IRIs (default http://<brand>.amazon.com). A host that is an
# IP address is refused (coa_validate_switches).
[ -n "${SCL_GRAPH_BASE_URI:-}" ] && CONTEXT+=(--context "graph_base_uri=$SCL_GRAPH_BASE_URI")

# Service identities of the MCP endpoint: a JSON array (docs/cn/interfaces/idp.md
# section 8, infra/lib/utils/mcp-service-identity.ts). Unset: no service runtime,
# table, seed role or extra audience anywhere. It holds names, a principal id,
# namespace ids and a role ARN; never a secret.
[ -n "${SCL_MCP_SERVICE_IDENTITIES:-}" ] && CONTEXT+=(--context "mcp_service_identities=$SCL_MCP_SERVICE_IDENTITIES")

# Days a query trace is kept (query_trace_history): 1 to 90, default 30. The switch
# itself (SCL_QUERY_TRACE_HISTORY) is forwarded with the other switches below.
[ -n "${SCL_QUERY_TRACE_RETENTION_DAYS:-}" ] && CONTEXT+=(--context "query_trace_retention_days=$SCL_QUERY_TRACE_RETENTION_DAYS")

# What the deployment does with its data and its request logs. The environment's
# name decides neither (infra/lib/utils/environment-policy.ts):
#   SCL_DATA_RETENTION   retain (default) | ephemeral. `retain` keeps every table,
#                        bucket, database, search domain and secret when its stack is
#                        deleted, with deletion protection where the service has it.
#                        `ephemeral` is for a probe or trial deployment that is thrown
#                        away: the data goes with the stack.
#   SCL_API_DATA_TRACE   true | false (default). Log the full request and response of
#                        every REST API call, tokens and payloads included.
# Context is not persisted: a deploy that leaves SCL_DATA_RETENTION out is a `retain`
# deploy, also of a deployment that was created ephemeral.
[ -n "${SCL_DATA_RETENTION:-}" ] && CONTEXT+=(--context "data_retention=$SCL_DATA_RETENTION")
[ -n "${SCL_API_DATA_TRACE:-}" ] && CONTEXT+=(--context "api_data_trace=$SCL_API_DATA_TRACE")

# Further rules of the API web ACL's managed Common Rule Set to put in count mode
# (comma-separated rule names, e.g. GenericRFI_BODY). Unset: no further rule.
[ -n "${SCL_API_WAF_EXCLUDED_RULES:-}" ] && CONTEXT+=(--context "api_waf_excluded_rules=$SCL_API_WAF_EXCLUDED_RULES")

# Where the container images fetch their packages from when they are built, for a
# build host that cannot reach the default sources (docs/cn/interfaces/dev-setup.md §6;
# infra/lib/utils/image-build-sources.ts). Unset: the default sources.
# Setting one changes the asset hash of every image that uses it.
[ -n "${SCL_IMAGE_PIP_INDEX_URL:-}" ] && CONTEXT+=(--context "image_pip_index_url=$SCL_IMAGE_PIP_INDEX_URL")
[ -n "${SCL_IMAGE_TORCH_INDEX_URL:-}" ] && CONTEXT+=(--context "image_torch_index_url=$SCL_IMAGE_TORCH_INDEX_URL")
[ -n "${SCL_IMAGE_TORCH_FIND_LINKS:-}" ] && CONTEXT+=(--context "image_torch_find_links=$SCL_IMAGE_TORCH_FIND_LINKS")
[ -n "${SCL_IMAGE_SPACY_MODEL_URL:-}" ] && CONTEXT+=(--context "image_spacy_model_url=$SCL_IMAGE_SPACY_MODEL_URL")
[ -n "${SCL_IMAGE_ONTOP_BASE:-}" ] && CONTEXT+=(--context "image_ontop_base=$SCL_IMAGE_ONTOP_BASE")
[ -n "${SCL_IMAGE_MAVEN_BASE:-}" ] && CONTEXT+=(--context "image_maven_base=$SCL_IMAGE_MAVEN_BASE")
[ -n "${SCL_IMAGE_NGINX_IMAGE:-}" ] && CONTEXT+=(--context "image_nginx_image=$SCL_IMAGE_NGINX_IMAGE")
[ -n "${SCL_IMAGE_KEYCLOAK_IMAGE:-}" ] && CONTEXT+=(--context "image_keycloak_image=$SCL_IMAGE_KEYCLOAK_IMAGE")

# Package index for Lambda bundling. During a synth the CDK app installs the
# dependencies of every bundled Python function on this host with
# `uv pip install --no-config --require-hashes` (infra/lib/utils/python-bundling.ts).
# --no-config ignores uv's configuration files, not its environment: uv takes the
# index from UV_DEFAULT_INDEX. coa_export_bundling_index puts
# SCL_BUNDLING_PIP_INDEX_URL there. A deploy script calls it right before its
# first `cdk` command, after everything else it runs, so that only the `cdk`
# commands see it: a `uv sync` or `uv run` with that variable set would rewrite
# uv.lock, and no deploy script runs one. It is not CDK context and changes no
# asset hash and no template: the bundles are named by a hash of their sources
# and their lock, and the lock pins every file by its SHA-256, whatever index
# serves it. Unset: nothing is exported.
coa_bundling_index_ok || exit 1
coa_export_bundling_index() {
  [ -n "${SCL_BUNDLING_PIP_INDEX_URL:-}" ] || return 0
  export UV_DEFAULT_INDEX="$SCL_BUNDLING_PIP_INDEX_URL"
  echo "Lambda bundling installs from ${UV_DEFAULT_INDEX} (SCL_BUNDLING_PIP_INDEX_URL)"
}

# Deployment switches (SCL_QUERY_TRACE_HISTORY): one
# `--context` pair for each that is set. Unset ones take their default inside the
# CDK app. See scripts/lib/deployment-switches.sh.
# shellcheck source=deployment-switches.sh source-path=SCRIPTDIR
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deployment-switches.sh"
while IFS= read -r _coa_switch_pair; do
  [ -n "$_coa_switch_pair" ] && CONTEXT+=(--context "$_coa_switch_pair")
done <<<"$(coa_switch_context_pairs)"

# Appends the JDBC peering context (jdbc_peer_vpc_id, jdbc_peer_cidrs) when a
# test-databases stack exists. Both the network stack and the serve stack read
# these keys, so every deploy script that deploys either one calls this.
coa_add_jdbc_peering_context() {
  local TEST_STACK_NAME="${SCL_PREFIX:?SCL_PREFIX is not set and there is no default prefix: name the deployment}-integ-test-databases"
  if [ -z "${SCL_JDBC_PEER_VPC_ID:-}" ]; then
    SCL_JDBC_PEER_VPC_ID=$(aws cloudformation describe-stacks \
      --stack-name "$TEST_STACK_NAME" \
      --query "Stacks[0].Outputs[?OutputKey=='VpcId'].OutputValue" \
      --output text 2>/dev/null || echo "")
  fi
  if [ -z "${SCL_JDBC_PEER_CIDRS:-}" ]; then
    SCL_JDBC_PEER_CIDRS=$(aws cloudformation describe-stacks \
      --stack-name "$TEST_STACK_NAME" \
      --query "Stacks[0].Outputs[?OutputKey=='VpcCidr'].OutputValue" \
      --output text 2>/dev/null || echo "")
  fi
  if [ -n "${SCL_JDBC_PEER_VPC_ID:-}" ] && [ "$SCL_JDBC_PEER_VPC_ID" != "None" ] \
    && [ -n "${SCL_JDBC_PEER_CIDRS:-}" ] && [ "$SCL_JDBC_PEER_CIDRS" != "None" ]; then
    echo "Peering into test VPC ${SCL_JDBC_PEER_VPC_ID} (${SCL_JDBC_PEER_CIDRS})"
    CONTEXT+=(--context "jdbc_peer_vpc_id=$SCL_JDBC_PEER_VPC_ID" --context "jdbc_peer_cidrs=$SCL_JDBC_PEER_CIDRS")
  else
    # The stack is optional. Without these keys CloudFormation deletes any cross-VPC egress
    # rules a previous deploy created, hence the WARNING below.
    echo "No JDBC peering context (stack ${TEST_STACK_NAME} not found or has no VPC outputs) — skipping"
    echo "  WARNING: this REMOVES any cross-VPC JDBC egress rules an earlier deploy created."
    echo "           Deploy ${TEST_STACK_NAME} first if this environment runs JDBC integ tests."
  fi
}

# coa_cdk_publishing <command...>: run a CDK command that publishes images (deploy,
# publish-assets), once more when - and only when - it failed because another deployment
# published the same image meanwhile.
#
# Every deployment in an account publishes to the account's one CDK asset repository. An
# image's tag is the hash of what the image is built from, and the repository does not let
# a tag be overwritten. Two deployments of the same commit, running at the same time, build
# the same images: each looks, finds the tag missing, builds, and pushes, and the one that
# pushes second is refused. Nothing is wrong then: the image it meant to publish is in the
# repository, built from the same source. Run again, CDK finds it and does not push.
#
# Only that refusal by that repository, and only once. Any other failure, and the same
# refusal a second time, return CDK's own exit status. What CDK prints goes to stdout.
coa_cdk_publishing() {
  local log status repository
  log=$(mktemp)
  status=0
  "$@" 2>&1 | tee "$log" || status=${PIPESTATUS[0]}
  if [ "$status" -ne 0 ]; then
    repository=$(sed -nE "s/.*already exists in the '(cdk-[a-z0-9]+-container-assets-[0-9]+-[a-z0-9-]+)' repository and cannot be overwritten because the tag is immutable.*/\\1/p" "$log" | head -n 1)
    if [ -n "$repository" ]; then
      echo ""
      echo "Another deployment published the same image to $repository while this one was building it."
      echo "The tag is the hash of the image's source, so that image is this one. Running the same command once more:"
      echo "CDK finds the image there and does not push."
      status=0
      "$@" 2>&1 || status=$?
    fi
  fi
  rm -f "$log"
  return "$status"
}
