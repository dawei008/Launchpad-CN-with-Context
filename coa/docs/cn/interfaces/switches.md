# Interface: deployment switches

A deployment switch is a setting of the CDK app with a default. Every switch resolves the same way:

1. an explicit CDK context value wins (`cdk ... -c <key>=<value>`; the deploy scripts pass `SCL_<KEY>` as that context);
2. otherwise the switch's default applies.

COA deploys to the China partition (`aws-cn`). What the partition fixes is not a switch: it is written into the stacks, and no context key or variable selects another behaviour (§2).

| Side | File | Entry points |
|---|---|---|
| CDK | `infra/lib/utils/deployment-switches.ts` | `resolveDeploymentSwitches(scope)`, `this.switches` on every `SCLStack` |
| Shell | `scripts/lib/deployment-switches.sh` | `coa_switch <key>`, `coa_switch_enabled <key>`, `coa_validate_switches` |

The two tables are kept equal by `infra/test/utils/deployment-switches.test.ts`.

## 1. The switches

| Switch (`DeploymentSwitches` field) | Context key | `SCL_` variable | Values | Default | Controls |
|---|---|---|---|---|---|
| `neptuneInstanceClass` | `neptune_instance_class` | `SCL_NEPTUNE_INSTANCE_CLASS` | any instance class | `db.r7g.large` | Neptune primary instance class. Ningxia offers no r8g; it also offers `db.r6g.large` and `db.t4g.medium` |
| `queryTraceHistory` | `query_trace_history` | `SCL_QUERY_TRACE_HISTORY` | boolean | `false` | The query trace history: one stored record per query, the two read actions of serve, and the web app's "Query history" page (`query-trace-history.md`) |

Value handling:

- Booleans accept `true/false`, `on/off`, `yes/no`, `1/0`, any case. Anything else fails synth with the key and variable named. A blank value counts as unset.
- The free-form `neptune_instance_class` passes through as given: only an absent key takes the default.
- The shell twin refuses exactly what the CDK module refuses (`coa_validate_switches`), and `coa_switch_context_pairs` forwards the resolved value (trimmed, canonical spelling), never the raw one.

Also on the resolved object: `deployRegion` and `partition` (`aws-cn` in a deployment). They are for messages and for the partition helpers (ARNs, DNS suffixes, VPC endpoint service names; `partition.md`).

Which region decides `deployRegion`: the stack's own region when it is concrete (an explicit `env`, e.g. in a unit test), otherwise `CDK_DEFAULT_REGION`, otherwise `cn-northwest-1`. In a real deploy these agree.

## 2. What is fixed

Nothing below is a switch. There is one behaviour, and no context key or `SCL_` variable selects another, in the CDK app or in any script.

| Fixed to | Where it lives |
|---|---|
| Models are served by an OpenAI-compatible gateway, the only model path in the code; no Bedrock model call, no content screening; batch inference does not exist in the code | `modelProviderEnvironment`, `SCLStack.modelProvider`; `model-provider.md` |
| The catalog of projects and data assets is a DynamoDB table in the namespace stack | `metadata-store.md` |
| The vector store is one OpenSearch Service domain in the VPC | `vector-store.md` |
| No AgentCore Memory resource, and no code in serve that would use one. A playground session's turns (a follow-up's context, `getRecentSession`, `getSessionHistory`) are the asker's own records in the query trace history | serve stack; `query-trace-history.md` §12 |
| The identity provider is COA's own OIDC provider, and the UI and API are reached through the unified entry, both in the identity stack | `idp.md`, `entry.md` |
| The REST API is `PRIVATE`, reached through the VPC's `execute-api` interface endpoint; the entry authenticates `/api/` and signs the call, every method is `AWS_IAM` | `api-auth.md` |
| The AgentCore runtimes take IAM inbound authentication and run on platform version `V2` | `runtime-inbound-auth.ts`, `AGENTCORE_PLATFORM_VERSION_PROPS` |
| No stack sets the region's account-level API Gateway CloudWatch role (`AWS::ApiGateway::Account`): it is one per account and region, and an account may already have one that is somebody else's. Stage logging relies on a role being configured | API stack |
| Lambda event source mappings do not inherit the stack tags (whether they take tags in `aws-cn` is not verified) | `TAG_EXCLUDED_RESOURCE_TYPES` |
| No custom resource installs the AWS SDK from the public npm registry at execution time | `CUSTOM_RESOURCE_SDK_PROPS` |
| No VPC endpoint for a service Ningxia lacks (bedrock-runtime, datazone, neptune-graph, neptune-graph-data, aoss, aoss-data); no edge-waf stack in `us-east-1` | network stack, `bin/app.ts` |
| Preflight does not log the container engine in to ECR Public (a `us-east-1` API) | `scripts/preflight-deploy.sh` |

## 3. Using the module in CDK

```ts
// Inside any stack (they all extend SCLStack):
this.switches.neptuneInstanceClass
this.switches.partition            // for an ARN or a DNS suffix, through the partition helpers

// Outside a stack (bin/app.ts, a construct, a helper):
import { resolveDeploymentSwitches } from "../lib/utils/deployment-switches";
const switches = resolveDeploymentSwitches(app);     // or any construct
```

Other exports of the module, so a rule is written once:

| Export | Meaning |
|---|---|
| `TAG_EXCLUDED_RESOURCE_TYPES` | `["AWS::Lambda::EventSourceMapping"]`: the resource types the stack-level tags leave out |
| `AGENTCORE_PLATFORM_VERSION_PROPS` | `{ platformVersion: V2 }`; spread into an AgentCore `Runtime`'s props |
| `CUSTOM_RESOURCE_SDK_PROPS` | `{ installLatestAwsSdk: false }`; spread into an `AwsCustomResource`, or passed as the options of an `events-targets` `CloudWatchLogGroup` |
| `TELEMETRY_OPT_OUT_ENVIRONMENT` | `{ DO_NOT_TRACK: "1" }`; spread into the environment of a unit that bundles a third-party library with usage telemetry |
| `IDP_POSTGRES_VERSION_DEFAULT` | Full PostgreSQL version of the identity provider's database when `idp_postgres_version` is not set |
| `resolveModelGateway(scope)` | The model gateway: address and key-secret ARN from context, validated; see §7 |
| `modelProviderEnvironment(gateway)` | `COA_LLM_BASE_URL`, `COA_LLM_API_KEY_SECRET_ARN`. A stack uses `this.modelProvider.environment` and `this.modelProvider.grantKeyRead(grantee)` (SCLStack) |
| `interfaceEndpointService(switches, stock, region)` | An explicitly named service in `aws-cn` (CDK cannot pick the `cn.` prefix for an environment-agnostic stack); the CDK constant elsewhere |
| `interfaceEndpointServiceName(switches, shortName, region)` | `cn.com.amazonaws.<region>.<svc>` for athena, ecr.api, ecr.dkr, execute-api, lambda, monitoring, s3, sqs, states, sync-states, sts, xray in `aws-cn`; `com.amazonaws.<region>.<svc>` otherwise |

Adding a VPC endpoint in a new construct: `service: interfaceEndpointService(this.switches, ec2.InterfaceVpcEndpointAwsService.X, this.region)`. The `cn.` table is verified for cn-northwest-1 only.

A run-time choice reaches run-time code as an environment variable named in the owning interface file; run-time code never reads a region to decide.

## 4. Using switches in shell

```bash
source "${REPO_ROOT}/scripts/lib/deployment-switches.sh"   # also defines coa_partition, coa_dns_suffix
coa_validate_switches || exit 1                            # exit status 2 on an invalid SCL_* value
if coa_switch_enabled query_trace_history; then ...; fi
coa_switch_context_pairs                                   # key=value per explicitly set SCL_* switch
```

`scripts/lib/cdk-context.sh` (sourced by `deploy.sh` and `deploy-serve.sh`) and `destroy.sh` forward every explicitly set switch as CDK context. Unset switches are not forwarded: the CDK app applies the same default. CDK context is not persisted, so an explicit switch must be set on every deploy and on destroy.

Always synthesize through `scripts/cn-synth.sh <region>`, not a bare `cdk synth`: the CDK CLI overwrites `CDK_DEFAULT_REGION` with the region it resolves itself (`dev-setup.md` §4).

`network.aossSecurityGroup` is the OpenSearch domain's security group (its name and description say "AOSS VPC endpoint": changing them would replace the group).

## 5. What a deployment looks like

With defaults, for `cn-northwest-1` (`scripts/cn-synth.sh cn-northwest-1`): 16 stacks. Phase 1 is `network`, `eni-warm`, `identity`; everything else is phase 2.

- VPC endpoints: gateway `s3`, `dynamodb`; interface `bedrock-agentcore`, `logs`, `ecr.api`*, `ecr.dkr`*, `ssm`, `secretsmanager`, `sts`*, `events`, `sqs`*, `states`*, `athena`*, `glue`, `lambda`*, `ecs`, `execute-api`* (* = `cn.` prefix). None for bedrock-runtime, datazone, neptune-graph, neptune-graph-data, aoss, aoss-data.
- Identity stack: the entry (one internet-facing network load balancer with one listener on 8443, on the Elastic IP the stack is handed; the entry service, its certificate and site bucket) and the self-hosted identity provider. The stack allocates no address (`platform/addresses` does). The entry's task role is the one value the other stacks take from it.
- REST API: `PRIVATE`, associated with the `execute-api` endpoint; every method `AWS_IAM`; resource policy: Allow the entry's role, Deny calls outside the endpoint, Deny every other principal. The eight integration Lambdas run behind `coa_common.api_auth_wrapper`. No `AWS::ApiGateway::Account`.
- Both AgentCore runtimes: IAM inbound authentication, `PlatformVersion: V2`; only the entry, the data-layer function and the MCP runtime may invoke a runtime, each by exact ARN.
- No resource of Cognito, DataZone, OpenSearch Serverless, Bedrock Guardrails, CloudFront or AgentCore Memory in any template, and no `aoss:`, `datazone:`, `bedrock:` or `aws-marketplace:` permission.
- Vector store: one OpenSearch Service domain in the VPC. Catalog: one DynamoDB table in the namespace stack. The `auth` stack publishes the identity provider's OIDC settings. The `web` stack only deploys the site and `runtime-config.json` into the entry's bucket.
- Downloads are one-time tickets under `download-tickets/` in the ontology artifacts and metric OSI buckets, redeemed by the entry.
- Event source mappings: no `Tags`. Neptune: `db.r7g.large`, engine `1.4.7.0`.
- No custom resource installs the AWS SDK at execution time. A new `AwsCustomResource`, or a new `targets.CloudWatchLogGroup`, sets `installLatestAwsSdk: false` itself or takes `CUSTOM_RESOURCE_SDK_PROPS`; `partition-regression` fails if any custom resource in a template has the property with another value.
- No `edge-waf` stack; no cross-region read. Every hand-built ARN uses `AWS::Partition`; `kms:ViaService` uses `AWS::URLSuffix`.
- Nothing else is public: every bucket blocks public access, the data stores are VPC-only, and the entry's port is the only security-group rule open to the internet.
- The entry authenticates `/api/` itself (`ENTRY_API_AUTH=entry-iam`): it asks the authorizer Lambda, signs the call to the private API, and redeems `/files/` download tickets. Its role's permissions on second-phase resources (authorizer, API, the two ticket buckets, the two runtimes) are policies of the stacks that own those resources, attached to the role, built from the entry construct's statement functions; its seven parameters are written with the construct's `registerEntryBackends`, and the construct lets the role read them.

**Limit to know before adding a variable:** an AgentCore runtime takes at most 50 environment variables. The stack leaves out the twelve variables whose value is the fallback the serve code already has (`SERVE_CODE_DEFAULTS` in `serve-stack.ts`; a test reads the fallbacks from `packages/context-manager/src/coa_serve` and pins each pair). That gives 33 variables at the defaults (34 with the metric namespace prefix, which the test counts). Every option then adds one: seven feature options (`graph_sources`, `serve_nl2sql_graph_expand`, `serve_nl2sql_graph_expand_max_tables`, `serve_deep_reasoning_default_options`, `serve_vkg_translation_timeout_s`, `query_trace_history` with `QUERY_TRACES_TABLE`, and `query_trace_retention_days` with `QUERY_TRACE_RETENTION_DAYS` when it is not 30 and the history is on), `allowedOverrideModels` in the deployment config, `QUERY_TRACE_SERVICE_LABELS` when the history is on and a service identity is configured, and eleven tuning options that bring a left-out variable back when set away from the fallback. All feature options and the config key together give 41 (42 with a service identity); all eleven tuning options together give 44; **every one of the twenty at once would be 53 and fails synth** with CDK's `Too many environment variables` (nothing is deployed). The MCP runtime has 19 and no option adds to it. Tests: `infra/test/cn-wiring.test.ts`, "AgentCore runtimes: at most 50 environment variables".

## 6. Deploy blockers

A stack that would deploy values that are stand-ins synthesizes normally but cannot be deployed: `SCLStack.blockDeployment(id, reason)` adds a parameter `DeployBlockerState` that admits only the value `blocked`, and a rule `DeployBlocker<Id>` in the template's `Rules` section that requires it to be `deployable`. CloudFormation validates rules before it creates or updates any resource, so the refusal holds for any way of deploying the template. It comes at execution, not earlier (measured in Ningxia): a change set for a blocked template can still be created and shows as available; executing it, or a direct create-stack or update-stack, fails with `Parameter validation failed: assertion error: NOT DEPLOYABLE (<Id>): …` before any resource is created. Someone who only prepares a change set (`cdk deploy --method=prepare-change-set`, the console) therefore learns of the blocker only when they execute it. `scripts/deploy.sh` reads the same rules from the synth output (`scripts/cn_deploy_blockers.py`) and refuses first, with the reasons.

| Blocker | On | Goes away when |
|---|---|---|
| `OidcSettings` | auth | `/<prefix>/config` holds `oidcSettings` (written between the two deployment phases) |
| `ModelMap` | serve, ontology, sources, metric-service | `/<prefix>/config` names the models the gateway serves |
| `LlmGateway` | the same four | never present in a deploy: a credentialless synth without the gateway keys only |
| `IdpAdminEmail` | identity | `idp_admin_username` or `idp_admin_email` is set |

`infra/test/cn-wiring.test.ts` pins the set per stack.

## 7. Context keys that are not switches

Inputs of the deployment. Each has an `SCL_` variable that `scripts/lib/cdk-context.sh` forwards.

| Context key | `SCL_` variable | Used with | Meaning |
|---|---|---|---|
| `llm_base_url` | `SCL_LLM_BASE_URL` | always | Endpoint root of the model gateway (`https://<host>/v1`). Validated at synth: http(s), no credentials, query string or fragment |
| `llm_api_key_secret_arn` | `SCL_LLM_API_KEY_SECRET_ARN` | same | ARN of the Secrets Manager secret holding the gateway key. The ARN only; the key never enters a template, a context file, `cdk.out` or a log. A value that is not a Secrets Manager ARN of the deploy partition is refused without being echoed |
| | | | Both are required at an account-bound synth (every deploy). `destroy.sh` passes stand-ins when they are unset; a credentialless synth gets placeholders and the `LlmGateway` blocker |
| `mcp_service_identities` | `SCL_MCP_SERVICE_IDENTITIES` | optional | JSON array of service identities of the MCP endpoint (`mcp-service-identity.md` §2): per entry `name`, `principal`, `callerRoleArn`, optional limits. Unset (default): no service runtime, counter table, `mcp-service-reader` seed or service audience in any template. Validated at synth; an unknown key, a role pattern or a role of another partition stops it. **Not `namespaces`**: which namespaces a service runtime serves is set after the deployment, in the identity's control item (`mcp-service-identity.md` §2b), so the value does not change when the namespace does. **It has to be given at every deployment of all stacks**: context is not stored, and a deployment without it removes the service runtime. Holds no secret |
| `query_trace_retention_days` | `SCL_QUERY_TRACE_RETENTION_DAYS` | `queryTraceHistory` | Days a query trace is kept before DynamoDB's TTL deletes it: a whole number from 1 to 90, default 30. A value outside that is refused at synth and by `coa_validate_switches`, whether or not the switch is on. It reaches the serve runtime as `QUERY_TRACE_RETENTION_DAYS` only when it is not 30. It applies to records written from then on: a record keeps the expiry it was written with. Forwarded by `deploy.sh` and `deploy-serve.sh`; `destroy.sh` does not need it |
| `vpc_id` | `SCL_VPC_ID` | an environment that is deployed into a VPC it is handed | The VPC to deploy into. The network stack then creates no VPC, subnet, route, gateway or endpoint and looks nothing up; the keys of the next three rows are required with it, and a synth without one of them fails naming the variable. Unset: the network stack creates the VPC, which is only for an environment whose network stack already owns its VPC. `scripts/cn_deploy_config.py` refuses a deploy that would move a deployed environment from one to the other |
| `vpc_cidr_block`, `vpc_azs` | `SCL_VPC_CIDR_BLOCK`, `SCL_VPC_AZS` | `vpc_id` (required with it) | The VPC's primary CIDR, which the rules that admit "the VPC" are written with, and its two Availability Zones, comma-separated |
| `vpc_public_subnet_ids`, `vpc_private_subnet_ids` | `SCL_VPC_PUBLIC_SUBNET_IDS`, `SCL_VPC_PRIVATE_SUBNET_IDS` | `vpc_id` (required with it) | One subnet per zone each, comma-separated, in the zones' order. The entry's load balancer is placed in the first public subnet and its task in the private subnet of the same zone; every other function, task, runtime and database uses the private subnets. No other subnet of the VPC is used |
| `execute_api_vpc_endpoint_id` | `SCL_EXECUTE_API_VPC_ENDPOINT_ID` | `vpc_id` (required with it) | The VPC's `execute-api` interface endpoint, private DNS enabled |
| `vpc_private_route_table_ids` | `SCL_VPC_PRIVATE_ROUTE_TABLE_IDS` | `vpc_id`, optional | The private subnets' route tables, comma-separated. Given, the routes of cross-network JDBC connectivity (`jdbc_peer_*`, `jdbc_tgw_*`) are written to them; left out, as for a VPC whose route tables are somebody else's, no such connectivity is created |
| `vpc_cidr` | `SCL_VPC_CIDR` | no `vpc_id` | The CIDR of the VPC the network stack creates. It must stay on every deploy of an environment that was created with it: changed or dropped, the VPC is replaced |
| `graph_base_uri` (stock key) | `SCL_GRAPH_BASE_URI` | always | Base URI of ontology IRIs, default `http://<brand>.amazon.com`. **A value whose host is an IP literal (bracketed IPv6, or numbers and dots only: dotted IPv4, shortened forms such as `127.1`, a single decimal or hexadecimal number, a trailing dot) is refused** at synth and by `coa_validate_switches`: the IRIs appear in API requests and the web ACL's `GenericRFI` rules block URLs that contain an IP address. The only routes are CDK context (`-c`, `cdk.json`, `cdk.context.json`, `~/.cdk.json`, or this variable); the deployment config in SSM has no such key |
| `api_waf_excluded_rules` | `SCL_API_WAF_EXCLUDED_RULES` | the API stack creates its web ACL (no `api_web_acl_id`) | Comma-separated rule names of `AWSManagedRulesCommonRuleSet` to put in count mode in addition to the stock `SizeRestrictions_QUERYSTRING`. Default: none, the web ACL is the stock one. Use it to exclude one rule without a code change if a real deployment proves it blocks real requests (candidates: `GenericRFI_BODY`, `GenericRFI_QUERYARGUMENTS`, `SizeRestrictions_URIPATH`). A value with blanks inside a name is refused; `deploy.sh` and `deploy-serve.sh` forward it, `destroy.sh` does not need it |
| `opensearch_operator_principal_arns` | `SCL_OPENSEARCH_OPERATOR_PRINCIPAL_ARNS` | the vector store | Comma-separated IAM principals admitted to the domain besides the deployment's roles. Each must be `arn:<this partition>:iam::<12-digit account>:role/<name>` or `:user/<name>`, the name not starting with a wildcard; anything else fails synth (an entry matching every principal would empty the domain policy's Deny) |
| `opensearch_tls_security_policy`, `opensearch_engine_version` | `SCL_OPENSEARCH_TLS_SECURITY_POLICY`, `SCL_OPENSEARCH_ENGINE_VERSION` | same | Override the domain construct's defaults where a region does not accept them |
| `ontology_task_cpu`, `ontology_task_memory_mib` | `SCL_ONTOLOGY_TASK_CPU`, `SCL_ONTOLOGY_TASK_MEMORY_MIB` | any | Size of the ontology engine task (default 8192 / 32768) |
| `identity_provider` | `SCL_IDENTITY_PROVIDER` | the identity stack, every verifier | `bundled` (default, also when unset): the identity provider deployed with the product. `external`: an OpenID Connect provider somebody else runs; the identity stack then holds the entry alone and the provider's settings are read from `/<prefix>/config`, written before phase 1 (`external-idp.md`). Any other value is refused. An environment keeps the kind it was first deployed with: `cn_deploy_config.py` refuses a deploy that would change it. `mcp_service_identities` needs `bundled` |
| `idp_admin_username` | `SCL_IDP_ADMIN_USERNAME` | the identity provider | Login name of the first administrator when it is not an e-mail address (`admin`); cannot be changed afterwards. One of this and `idp_admin_email` is required (`idp.md` §8) |
| `idp_admin_email` | `SCL_IDP_ADMIN_EMAIL` | the identity provider | E-mail of the first administrator. Optional with a login name: the account then gets `<login name>@platform.invalid`. Without a login name the e-mail is the login name |
| `entry_eip_allocation_id`, `entry_ip_address`, `launchpad_origin` | `SCL_ENTRY_EIP_ALLOCATION_ID`, `SCL_ENTRY_IP_ADDRESS`, `SCL_LAUNCHPAD_ORIGIN` | the entry | **Required, all three.** The entry's Elastic IP (allocation id and address) and the Launchpad console's origin (`https://<IPv4>:<port>`, no path). The identity stack allocates no address: both come from the addresses stack (`platform/addresses`, the first stack of an environment; `addresses.py vars` writes the three variables), and synth fails without any of them. The issuer and the entry's certificate are on the first; the Launchpad client's redirect URI and the console's certificate are for the second. They never change for an environment: `deploy.sh` refuses, before anything else, values other than the deployed identity stack's (`cn_deploy_config.py --check-addresses` in phase 1, `--check` otherwise). `destroy.sh` passes them too, or stand-ins when they are not at hand, and never touches an address |
| `launchpad_host_address` | `SCL_LAUNCHPAD_HOST_ADDRESS` | the entry | The Launchpad host's own Elastic IP (IPv4): the addresses stack's output `HostIpAddress`, written by `platform/addresses/addresses.py vars` together with the three addresses above, so the first phase 1 carries it and nothing is redeployed once the host exists (the host stack associates that address and allocates none). In an environment whose addresses stack has no host address it is the host stack's output `PublicIp`, known once the host exists, and phase 1 is redeployed with it. **Required for COA's pages to work at all**: the entry accepts the token the console's back end forwards only from this address (`ENTRY_OIDC_CONSOLE_ADDRESSES`), and without it every request of the pages is 401 (`idp.md` §2b). Before the address is released or the host moves to another one, take the variable out (or put the new address in) and redeploy phase 1 **first**. Deleting a host stack that was handed its address releases nothing — the address stays the addresses stack's; a host stack that owns its address releases it when deleted. It also sets the larger allowance: the console's host forwards every console user's request to the entry from this address, and without it they all share one ordinary address's allowance (50 connections). Given, the entry is told that the address is shared (`ENTRY_SHARED_ADDRESSES`): it may hold half of each per-address total (`entry.md` §2). The certificate the entry's authority issues for the console also names it, so that the built-in administrator who reaches the host directly gets a certificate that matches. Not the entry's address and not the console's. No redirect URI and no security-group rule follows it. Like every context key it must be on every deploy once set (the stack output `LaunchpadCertificateAddresses` shows it); after a redeploy that changes it the host fetches the new certificate (`launchpad/infra/ec2/entry-tls-refresh.sh`); a host created after the first phase 1 finds the certificate with its address already there |
| `entry_certificate_generation` | `SCL_ENTRY_CERTIFICATE_GENERATION` | the entry | Generation of the entry's and the Launchpad console's server certificates: a short label (`2`, `2027-11`), `1` when unset. A value not used before issues both again from the same authority (renewal; they are valid 397 days and nothing renews them by itself), and nobody has to import anything; afterwards the Launchpad host fetches its new certificate (`scripts/host-update.sh`, step 12a). Must be on every deploy once set. Stack outputs `EntryCertificateGeneration`, `EntryServerCertificateNotAfter`, `LaunchpadCertificateNotAfter` (`entry.md` §3) |
| `entry_ca_generation` | `SCL_ENTRY_CA_GENERATION` (confirmed by `SCL_ENTRY_CA_REPLACE_CONFIRM`, which is not context) | the entry | Generation of the entry's certificate authority, `1` when unset. **Leave it alone to renew certificates.** Another value than the deployed stack's (`EntryCaGeneration`) replaces the authority: every client must import the new CA certificate and the Launchpad host needs it written by hand. `deploy.sh` refuses that unless `SCL_ENTRY_CA_REPLACE_CONFIRM` names the same value, and a deploy that lost the variable is refused the same way (it would restore the replaced authority). Stack output `EntryCaNotAfter` (`entry.md` §3) |
| `entry_memory_mib` | `SCL_ENTRY_MEMORY_MIB` | the entry | Memory of the entry task: 1024, 2048, 3072 or 4096. Default: the construct's 4096 (the largest size for the task's 512 CPU units), which its connection cap and body budgets need at their measured peak of about 3.2 GiB (`entry.md` §14.6). Nothing in the entry is sized from it |
| `entry_api_body_budget_bytes`, `entry_api_body_user_share_bytes`, `entry_api_body_address_share_bytes` | `SCL_ENTRY_API_BODY_BUDGET_BYTES`, `SCL_ENTRY_API_BODY_USER_SHARE_BYTES`, `SCL_ENTRY_API_BODY_ADDRESS_SHARE_BYTES` | the entry | The entry's request-body budgets in bytes (`entry.md` §14.4). Unset: no variable is set and the entry's own defaults apply (256 MiB, 40 MiB, 80 MiB) |
| `idp_postgres_version` | `SCL_IDP_POSTGRES_VERSION` | the identity provider | Full PostgreSQL version of the identity provider's database. Default: `16.13` (the default for major 16 offered in `cn-northwest-1`; `IDP_POSTGRES_VERSION_DEFAULT` in the switches module) |

Deploy script options that belong with them: `scripts/deploy.sh <env> --phase 1|2` (or `SCL_DEPLOY_PHASE`), `--publish-assets-first` / `--publish-assets-only` (or `SCL_PUBLISH_ASSETS_FIRST=true`); `scripts/cn_deploy_config.py` builds the config between the phases.

## 8. Image build sources (not switches)

Eight optional context keys, `image_pip_index_url`, `image_torch_index_url`, `image_torch_find_links`, `image_spacy_model_url`, `image_ontop_base`, `image_maven_base`, `image_nginx_image`, `image_keycloak_image`, each with its `SCL_IMAGE_…` variable, name where the container images fetch packages and base images when they are built. They are about the host that builds, not about the deployment, so they are not deployment switches: unset, every image is built from the sources its Dockerfile names by default; set, the images that take a value get it as a build argument, which gives them a new asset hash, so they are rebuilt and rolled once. One module resolves them for every image asset (`infra/lib/utils/image-build-sources.ts`). Table and the in-region runbook: `dev-setup.md` §6.

Two script-side inputs live in the shell twin. `SCL_IMAGE_CONTEXT_LEFTOVERS` (`refuse` or `warn`, default `refuse`; `coa_image_context_leftovers_policy`) says what `deploy.sh` and `deploy-serve.sh` do when an image's build context holds files git does not track. A `uv.lock` that a package mirror rewrote is refused (`coa_rewritten_lock_policy`); `SCL_ALLOW_MODIFIED_IMAGE_INPUTS=true` makes it a warning. Neither has a CDK side. `dev-setup.md` §6.2.

`SCL_BUNDLING_PIP_INDEX_URL` is a deploy-script input of the same kind: no CDK context, no switch, no effect on any template or asset hash. `deploy.sh` and `deploy-serve.sh` put it into `UV_DEFAULT_INDEX` for their `cdk` commands, so that the synth's Lambda bundling (`uv pip install`, on the host) installs from that index (`scripts/lib/cdk-context.sh`, `coa_bundling_index_ok`, `coa_bundling_mirror_notice`). Unset by default. `dev-setup.md` §6.4.
