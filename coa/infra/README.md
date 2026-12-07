# CDK Infrastructure

AWS CDK (TypeScript) infrastructure for the Context Ontology Accelerator.

## Structure

```
infra/
├── bin/app.ts              # CDK app entry point — instantiates all stacks
├── lib/
│   ├── constants.ts        # Shared constants and context key names
│   ├── context.ts          # CDK context helpers (prefix, env)
│   ├── paths.ts            # Portable monorepo path resolution
│   ├── solution.ts         # Stack wiring for the solution
│   ├── types.ts            # Shared TypeScript types
│   ├── constructs/         # Reusable CDK constructs
│   ├── aspects/            # CDK aspects
│   ├── lambdas/            # Lambda handlers the stacks bundle
│   ├── utils/
│   │   └── api-utils.ts    # OpenAPI spec enrichment (integrations, auth)
│   └── stacks/
│       ├── foundation/     # Network, identity (identity provider and entry), auth, storage, authnz, the entry's public files
│       └── services/       # API, namespace, sources, ontology, serve, metric, VKG, MCP, data layer
└── test/                   # Jest CDK tests
```

## Adding a New API Route with Lambda Proxy

The API stack uses a **Smithy-generated OpenAPI spec** with Lambda proxy integrations injected at CDK synth time. To add a new API route:

### 1. Define the operation in Smithy

Add your operation to the appropriate `.smithy` file in `models/src/main/smithy/`:

```smithy
@http(method: "POST", uri: "/widgets", code: 201)
operation CreateWidget {
    input := {
        @required
        name: String
    }
    output := {
        @required
        widget: WidgetDetail
    }
    errors: [ValidationError, AccessDeniedError]
}
```

Register it in the service's `operations` list in `control-plane.smithy`:

```smithy
service ControlPlaneService {
    operations: [
        // ... existing operations
        CreateWidget
    ]
}
```

Rebuild the Smithy model to regenerate the OpenAPI spec:

```bash
cd models && ./gradlew clean build
```

### 2. Create the Lambda handler

Create a Python Lambda in the appropriate package (e.g., `packages/control-plane/`). The handler receives API Gateway Lambda proxy events:

```python
def handler(event, context):
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"widget": {...}}),
    }
```

### 3. Define the Lambda in CDK

In the relevant service stack (or create a new one), define the Lambda function:

```typescript
const widgetFn = new lambda.Function(this, "WidgetFn", {
  functionName: this.prefixed("widget-handler"),
  runtime: lambda.Runtime.PYTHON_3_12,
  handler: "my_package.widget.handler",
  code: lambda.Code.fromAsset(Paths.controlPlane),
  vpc: props.vpc,
  vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
});
```

### 4. Wire the Lambda to the API path

In `bin/app.ts`, pass the Lambda to the `ApiStack` via `pathHandlers`:

```typescript
const api = new ApiStack(app, `${stackPrefix}-api`, {
  // ... other props
  pathHandlers: {
    "/widgets": widgetFn,
    "/widgets/{widgetId}": widgetByIdFn,
    // All HTTP methods on a path route to the same Lambda.
    // The Lambda inspects event.httpMethod to dispatch internally.
  },
});
```

Any Smithy-defined path **not** in `pathHandlers` or `ssmPathHandlers`
automatically falls through to a 501 "Not Implemented" stub Lambda. The custom
authorizer protects all routes unless explicitly listed in `unsecuredPaths`.

When handler wiring is supplied, `ApiStack` fails synth if an undeclared path
would reach that stub:

```text
API paths would fall through to the 501 stub: <paths>.
Add an ssmPathHandlers entry in infra/bin/app.ts, or list the path in
INTENTIONALLY_STUBBED if it is deliberately unimplemented.
```

Resolve the error by wiring the path to its Lambda in `pathHandlers` or
`ssmPathHandlers`. Add a path to `INTENTIONALLY_STUBBED` in
`lib/stacks/services/api-stack.ts` only when the Smithy operation intentionally
has no backend yet. The allowlist is temporary: remove its entry in the same
change that lands the backend wiring, so a completed operation cannot continue
returning 501 unnoticed.

### 5. Deploy and verify

```bash
cd infra && npx cdk deploy <prefix>-<env>-api -c resource_prefix=<prefix> -c env=<env>
```

## Path Resolution

All file paths use `infra/lib/paths.ts` which resolves from the monorepo root (found by walking up to `pnpm-workspace.yaml`). This works identically on local machines, CI runners, and fresh clones. Never use `__dirname` with relative `../` chains.

```typescript
import { Paths, fromRoot } from "../paths";

// Pre-built paths
Paths.controlPlane; // packages/control-plane
Paths.controlPlaneOpenApiSpec; // models/build/.../ControlPlaneService.openapi.json

// Custom one-off path
fromRoot("packages/my-new-package");
```

## Commands

Every command that acts on a deployment names it: `SCL_PREFIX=<prefix>` in the
environment and `ENV=<env>` on the command line for the `make` targets,
`-c resource_prefix=<prefix> -c env=<env>` for the CDK CLI. Neither name has a
default, in the scripts or in the app, and a frozen environment is refused
(`platform/guard/frozen-environments.json`). A deploy also names the commit it
deploys (`SCL_EXPECT_COMMIT`, the full commit id) and runs only from a clean
checkout of it.

```bash
SCL_PREFIX=<prefix> SCL_EXPECT_COMMIT=<commit id> make deploy ENV=<env>   # Full deploy: preflight → build → synth → deploy all stacks
SCL_PREFIX=<prefix> make destroy ENV=<env>   # Teardown; the VPC and two security groups stay until AWS releases the AgentCore ENIs (~8 h), then run it again
make gc-assets           # Print (or with GC_ACTION=full, prune) stale CDK asset images
SCL_PREFIX=<prefix> make preflight ENV=<env>   # Run pre-deploy checks only (pip, Docker, Smithy, pending teardown, network quotas)
npx cdk synth -c resource_prefix=<prefix> -c env=<env>            # Synthesize CloudFormation templates
npx cdk deploy <stack> -c resource_prefix=<prefix> -c env=<env>   # Deploy a specific stack
npx cdk diff <stack> -c resource_prefix=<prefix> -c env=<env>     # Preview changes
npx jest                 # Run CDK tests
```

### Region

The app is written for the China partition (`cn-northwest-1`; `cn-north-1` is
not verified). The scripts take the region from `AWS_REGION` /
`AWS_DEFAULT_REGION` or the profile. Bootstrap CDK there first:
`cdk bootstrap aws://<account>/<region>`. Always synthesize through
`scripts/cn-synth.sh`, never a bare `cdk synth` (`docs/cn/interfaces/dev-setup.md` §4).

### Pre-deploy preflight

`make deploy ENV=<env>` runs `scripts/preflight-deploy.sh <env>` before building. It validates:

- **Toolchain** — Node, uv, Java and pnpm at the versions the repository pins
- **pip** — detects macOS Xcode stubs that look like pip but fail at runtime
- **Container engine** — Docker or Finch, and that it can build `linux/arm64` images (vkg, serve, mcp)
- **Smithy artifacts** — `smithy-generated/` is present and current with the models
- **Pending teardown** — blocks when a `make destroy ENV=<env>` of the same prefix and environment is still waiting for AgentCore to release its ENIs (the network stack is mid-delete or `DELETE_FAILED`, which CloudFormation cannot deploy over), and says when they go. Deploy under another `SCL_PREFIX` meanwhile.
- **Network quotas** — blocks when the region has no room for the VPC, Internet gateway or Elastic IP a new VPC takes, when the deploy would create a VPC (not on updates, and not with `SCL_VPC_ID`, which deploys into a VPC it is handed). Warns instead when a count or quota can't be read
- **Lambda concurrency** — headroom for the reserved concurrency the stacks ask for
- **CDK bootstrap** in the deploy region
- **Deployment inputs** — the model gateway's address and key secret, the OpenSearch service-linked role, the identity provider's administrator e-mail
- **Stale `cdk.context.json`**

### Tearing down (`make destroy`)

`make destroy ENV=<env>` runs `scripts/destroy.sh <env>`, which orchestrates the
teardown of resources CFN doesn't fully own before running `cdk destroy`,
rather than relying on CFN's own delete handlers or custom resources for
these:

1. **Delete AgentCore Runtimes** (serve + mcp) directly via
   `bedrock-agentcore-control delete-agent-runtime`, resolving each
   runtime's ID from the `/serve/runtime-arn` and `/mcp/runtime-arn` SSM
   parameters, and its security groups from the runtime
   (`networkConfiguration.networkModeConfig.securityGroups`) and by name.
   The deletion time is tagged onto the groups (`<prefix>:runtime-deleted-at`).
2. **Check the runtimes' ENIs, without waiting for them.** AgentCore
   provisions them outside CFN, shares them per (subnet, security group), and
   releases them up to 8 hours after the runtime is deleted ("the associated
   ENI may persist in your VPC for up to 8 hours", AgentCore VPC docs;
   a little over 8 hours on COA dev deployments). They hold only the
   two runtime security groups, the private subnets and the VPC, so nothing
   waits for them before step 7.
3. **Delete VKG's per-namespace ECS services** and wait for them to
   reach `INACTIVE`. These are created outside CFN by the VKG reload
   Lambda reacting to `ontology.published` events, so ECS's
   `DeleteCluster` fails with `ClusterContainsServicesException` while
   any are active.
4. **Delete the Cloud Map services** inside the private DNS namespace. CFN
   owns the namespace (network stack) but not the services the VKG reload
   Lambda registers in it, and `DeleteNamespace` fails while any remain.
5. **Delete the federated Glue connections** registered database sources left,
   as the API's source delete (`cleanup_federated_resources`) does: drop the
   federated catalog, deregister the connection from Lake Formation, delete the
   connection. Glue refuses to delete a connection its catalog still uses, and
   Lake Formation gives `DROP` on the catalog only to its creator, the
   provisioner role (which the API's delete assumes, and the operator cannot).
   A data lake admin operator grants itself `DROP` first; anyone else gets the
   `grant-permissions`/`delete-catalog` commands for an admin and exit 1, and
   the connection is left for the next run. The sources service creates these
   at runtime, so CFN has no record of them, and each keeps an ENI in the
   network stack's connector security group. A connection is deleted only when
   its name (`build_catalog_name`'s `<prefix><env>ds_<hash>`, derived in
   `scripts/lib/glue-catalog-name.sh`), its `ROLE_ARN`
   (`<prefix>-<env>-federated-catalog-role`) and its security group (the
   network stack's `ConnectorSG`) are all this deployment's: dropping dashes
   and case makes some prefix/env pairs share names. A connection still being
   created is waited out first, since Glue refuses to delete it.
6. **`cdk destroy` every stack except network**, with the deployment's names
   and switches as context (`SCL_PREFIX`, `SCL_PROJECT_TAG`). Whose VPC the
   stacks are in changes neither their names nor their number, so none of the
   variables that describe a VPC is needed here. Synthesized once into a per-run directory so a
   concurrent CDK command in the same checkout cannot block it. CDK stops at
   the first stack that fails to delete, so the script fixes the failures a
   teardown is known to hit and runs it again: a runtime security group
   AgentCore's ENIs still hold (retained: `RemovalPolicy.RETAIN` in
   `lib/utils/agentcore-teardown.ts`, or `--retain-resources` for a deployment
   created before that), a Runtime AgentCore is still deleting (retained), and
   an access-log bucket that refilled after its auto-delete (emptied). Getting
   serve deleted matters beyond serve: it imports exports from storage, authnz
   and network, and CFN deletes none of those while serve exists.

   Anything else stops the script. If a stack is still `DELETE_FAILED`, the
   script scans its stack events for two known upstream CDK
   `autoDeleteObjects` failure modes —
   `GetBucketTagging`/`NoSuchTagSet` (the custom resource's tag check
   racing bucket-policy propagation) and "bucket not empty" (the same
   race leaving objects undeleted) — and prints the exact remediation
   command for the specific bucket. These are a known upstream CDK
   limitation: the script detects them and prints the fix, it doesn't
   prevent them.
7. **Finish the network stack.** Delete any
   federated Glue connection created while step 6 ran, and wait up to 30
   minutes for Glue to release the deleted connections' ENIs (about 19 minutes
   after each delete). Glue deletes them itself; one whose connection role step
   6 deleted first is detached but left `available`, and is deleted here. ENIs
   still attached after the wait fail the run (exit 1): an account cannot
   detach an `ela-attach` attachment. Then delete detached Lambda ENIs of this
   deployment whose function is gone and the retained runtime security groups
   whose ENIs are gone, then the stack.
   While AgentCore still holds ENIs, CloudFormation deletes only its NAT
   gateway, Elastic IP and VPC endpoints, and the script exits **3** (only
   while AgentCore's own ENIs hold what is left); a later run deletes the
   rest.

   Before each delete of the network stack, it looks for the interface endpoint
   (`com.amazonaws.<region>.guardduty-data`) and the security group
   (`GuardDutyManagedSecurityGroup-<vpc-id>`) that GuardDuty Runtime Monitoring
   adds, tagged `GuardDutyManaged: true`, to a VPC running monitored Fargate
   tasks. CloudFormation does not know them, and they hold the subnets and the
   VPC. With `SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1` it deletes them, but only
   in the VPC the network stack created, owned by this account, with no subnet
   shared through RAM and no other workload's ENIs left; without it, the run fails
   (exit 1, never 3) and prints their IDs and the commands.

   A deployment that was handed its VPC (`SCL_VPC_ID`) has a network stack
   without a VPC: the stack is deleted and the VPC is left alone, with everything
   in it that is not this deployment's. When another stack of yours owns that VPC
   and is to be deleted next, name it with `SCL_DESTROY_VPC_STACK=<stack>`: after
   the network stack the script does the same for GuardDuty's endpoint and group
   in that VPC, under the same conditions, once it has checked that the stack
   owns one VPC and that it is the one this deployment is recorded in
   (`<prefix>/<env>/network/vpc-id`; on a later run, when the network stack is
   gone, `SCL_VPC_ID`). A stack it cannot recognize is not looked into, and the
   reason is printed. While anything else is in the VPC (another component's
   host, say) GuardDuty's resources stay and the run fails with the command to
   come back with. Without the variable nothing in such a VPC is looked at.

Prompts for confirmation before starting (skip with `SCL_DESTROY_YES=1`,
e.g. in CI). Every step is idempotent: re-running the script picks up from an
already-deleted or in-progress state. The variables are listed at the top of
`scripts/destroy.sh`.

CDK destroys stacks in reverse of the dependency graph: the `addDependency()`
calls in `bin/app.ts` plus the dependencies cross-stack references create
(storage → network, for example). This script does not hand-roll that
ordering; it only keeps network for step 7.

### Pruning stale asset images (`make gc-assets`)

`make deploy ENV=<env>` pushes every service image to the CDK bootstrap repository
`cdk-hnb659fds-container-assets-<account>-<region>`, tagged by content hash.
Nothing removes them (the bootstrap lifecycle rule only expires untagged
images), so the repository grows with every image change, and ECR scanning
reports CVEs for images no service runs any more.

`make gc-assets` runs `cdk gc --type=ecr` with the CLI version this repo pins.
`cdk gc` deletes only images that no CloudFormation template in the region
references, and only once they have been unreferenced for a buffer of days, so
a rollback can still pull the previous image. Do not put a count or age
lifecycle rule on this repository instead: it is shared by every COA service
and by every other CDK app in the account and region, and such a rule can
expire an image a running service still needs.

```bash
make gc-assets                           # read-only: print how many images a run would tag or delete
GC_ACTION=full make gc-assets            # tag unreferenced images, delete those tagged >= 30 days ago
GC_ACTION=full GC_ROLLBACK_BUFFER_DAYS=0 make gc-assets   # delete unreferenced images now (no rollback buffer)
```

The first `full` run only tags images; a run 30 days later deletes them, so run
it on a schedule (weekly is enough). `GC_YES=1` skips the confirmation prompt.
Other settings: `GC_CREATED_BUFFER_DAYS` (default 1, never touch younger
images) and `GC_TYPE` (`ecr`, `s3` or `all`; default `ecr`).

`cdk gc` cannot see images used outside CloudFormation. The per-namespace VKG
services are one case: the reload Lambda creates them, and one whose rollout
failed keeps running the previous image. Before a deleting run the script
therefore lists the image of every ECS service in the region and refuses if
any of them is an asset image no template references. It also refuses while a
stack is being deployed. It needs credentials that may delete ECR images
(`ecr:BatchDeleteImage`, `ecr:PutImage` to tag); `print` needs read access only.

## Deployment Architecture

Sixteen stacks, named `<prefix>-<env>-<stack>`, deployed in dependency order
(`addDependency()` in `bin/app.ts`) and in two phases: phase 1 is `network`,
`eni-warm` and `identity`; the deployment config is written from the identity
stack's outputs (`scripts/cn_deploy_config.py`); phase 2 is everything else.
What a deployment looks like, resource by resource: `docs/cn/interfaces/switches.md` §5.

| Stack | Resources |
| --- | --- |
| `network` | VPC, subnets, NAT gateway, gateway endpoints (S3, DynamoDB) and 15 interface endpoints, security groups, the private DNS namespace |
| `eni-warm` | Never-invoked VPC Lambdas, one per security-group set, that pre-create the Hyperplane ENIs the service stacks' Lambdas share |
| `identity` | The self-hosted OIDC identity provider (ECS service, PostgreSQL instance, secrets) and the unified entry (network load balancer on the Elastic IP it is handed, entry service, certificates, site bucket) |
| `auth` | The identity provider's OIDC settings as SSM parameters (issuer, client ids, group claim, JWKS URI) |
| `storage` | Neptune cluster, OpenSearch Service domain in the VPC, S3 buckets (ontology artifacts, access logs, Athena results and spill) |
| `authnz` | DynamoDB tables (roles, resource-role mappings, cache invalidation, idempotency) and the seeded roles |
| `namespace` | Namespace, roles and grants API Lambdas, the metadata table (the catalog), the namespaces table, the namespace deletion pipeline |
| `api` | Private REST API bound to the VPC's `execute-api` endpoint, regional web ACL, the authorizer Lambda the entry invokes, cache-invalidation Lambda with its DLQ |
| `sources` | Sources API and scan pipeline Lambdas, DynamoDB tables, queues, state machines, the enrichment and KG-build ECS tasks, per-data-source Glue connections and Athena catalogs (created during a scan) |
| `ontology` | Ontology engine ECS service, its API proxy Lambda, DynamoDB table |
| `metric-service` | Metric API and import worker Lambdas, OSI buckets, import jobs table |
| `vkg` | VKG ECS cluster and the reload Lambda that creates a service per published ontology |
| `serve` | The Context Manager on an AgentCore Runtime, the search-proxy Lambda, a DynamoDB table (plus the query trace table with `query_trace_history`) |
| `data-layer` | The data-layer API Lambda, which calls the serve runtime |
| `mcp` | The MCP server on an AgentCore Runtime |
| `web` | The entry's public files, deployed into the entry's site bucket: `runtime-config.json` (the deployment's description) and the MCP proxy's source bundle under `downloads/`. It publishes no web application (the pages are in the Launchpad console); the stack's name is upstream's |

### Reaching the runtimes

Both AgentCore runtimes take IAM inbound authentication. A browser reaches them
through the entry, which authenticates the user, signs the call and forwards the
user's token in a custom header; the data-layer Lambda and the MCP runtime call
the serve runtime the same way. No caller presents a bearer token to AgentCore
itself. Details: `docs/cn/interfaces/entry.md` and `docs/cn/interfaces/api-auth.md`.

| Symptom | Cause | Fix |
| --- | --- | --- |
| 403 from AgentCore on a direct call | The caller's role is not one of the three the runtime's resource policy and IAM admit (entry, data-layer function, MCP runtime) | Call through the entry |

## Operational Monitoring

Each service stack provisions CloudWatch dashboards and alarms via the shared
`SclMonitoring` construct (`lib/constructs/monitoring.ts`), a thin builder over
[`cdk-monitoring-constructs`](https://github.com/cdklabs/cdk-monitoring-constructs).
A stack instantiates it once and registers the resources it owns
(`monitorLambda`, `monitorApi`, `monitorFargateService`, `monitorQueueWithDlq`,
`monitorStateMachine`, `monitorTable`, `monitorClusterCpuMem`).

### Dashboards

One dashboard per service, named `{prefix}-{service}` (e.g. `coa-dev-sources`).
Find them in the CloudWatch console under **Dashboards**, or:

```bash
aws cloudwatch list-dashboards --query "DashboardEntries[?starts_with(DashboardName,'coa-')].DashboardName"
```

| Dashboard              | Covers                                                              |
| ---------------------- | ------------------------------------------------------------------ |
| `{prefix}-api`         | API Gateway (p99 latency, 5XX)                                     |
| `{prefix}-sources`     | 8 Lambdas, 3 Step Functions, 3 SQS queues + DLQs                   |
| `{prefix}-metric-service` | 2 Lambdas, import queue + DLQ, import-jobs table                |
| `{prefix}-ontology`    | Fargate service + ontology-engine table (+ pre-existing `-induction`) |
| `{prefix}-serve`       | Search-proxy Lambda                                                |
| `{prefix}-vkg`         | ECS cluster CPU/memory                                             |

> Ratio/rate widgets ("Time to drain", "TPS", "Producer vs Consumer") show a
> "data-points dropped (NaN)" note while a resource is **idle** — the expression
> divides by zero traffic. They render normally once the resource takes load;
> this is expected `cdk-monitoring-constructs` behavior, not a misconfiguration.

### Alarm thresholds

Thresholds are centralized as named constants at the top of
`lib/constructs/monitoring.ts` (single source of truth):

| Signal                     | Threshold        |
| -------------------------- | ---------------- |
| Lambda fault count         | > 1              |
| Lambda throttle count      | > 1              |
| API Gateway p99 latency    | > 5 s            |
| API Gateway 5XX count      | > 1              |
| Step Function failures     | > 1              |
| SQS DLQ message count      | > 1              |
| DynamoDB throttled events  | > 1              |
| ECS CPU / memory           | > 90%            |

### ⚠️ Alarms do not send notifications yet

Alarms are created **action-ready** (`actionsEnabled: true`) but with **no
notification destination wired** — they change state in the console but page no
one. Wiring is a single seam: `bin/app.ts` declares
`const alarmAction: IAlarmActionStrategy | undefined = undefined` and forwards it
to every stack. Supplying an `IAlarmActionStrategy` (SNS topic, chatbot) there
propagates to all dashboards/alarms with no per-stack change. Until then,
operators must watch the dashboards directly.

**Not covered:** Bedrock AgentCore Runtime *internal* health (MCP server, serve
context-manager) — `cdk-monitoring-constructs` has no native AgentCore support.

## Athena Federation Architecture

JDBC data sources (PostgreSQL, MySQL, Redshift, Oracle, SQL Server, Snowflake) are queryable via Amazon Athena federated query. Three pieces of infrastructure support this:

### Storage (Storage Stack)

| Bucket                             | Purpose                                                                                   | Retention | Encryption                                            | SSM Parameter                           |
| ---------------------------------- | ----------------------------------------------------------------------------------------- | --------- | ----------------------------------------------------- | --------------------------------------- |
| `{prefix}athena-results-{account}` | Athena query results, one subdirectory per namespace (`s3://.../{namespaceId}/`)          | 7 days    | S3-managed (SSE-S3), enforce SSL, block public access | `/{prefix}/query/athena-results-bucket` |
| `{prefix}athena-spill-{account}`   | Spill data for Athena federated connectors when query results exceed Lambda memory limits | 1 day     | S3-managed (SSE-S3), enforce SSL, block public access | `/{prefix}/query/athena-spill-bucket`   |

Both buckets follow the production retention pattern: `RemovalPolicy.RETAIN` on `prod`, `DESTROY` (with `autoDeleteObjects`) on non-prod.

### Networking (Network Stack)

The **Connector Security Group** (`{prefix}connector-sg`) is attached to every Glue Connection used for federated queries.

- **Direction**: outbound only (`allowAllOutbound: true`); no inbound rules.
- **Purpose**: lets Glue Connections initiate JDBC sessions to source databases (port-agnostic at the SG level since database engines vary).
- **Customer requirement**: source-database security groups (RDS, Redshift, etc.) must allow inbound traffic from this SG on the database port. The SG ID is exported via `/{prefix}/network/connector-sg-id` for cross-account / cross-VPC reference.

> **Single-AZ caveat:** Glue Connections take exactly one `SubnetId`, so each connection lives in a single AZ. The sources stack currently picks the first `PRIVATE_WITH_EGRESS` subnet, meaning all federated queries flow through one AZ. An AZ outage will impact federated queries until the connection is recreated against another subnet. Multi-AZ resilience is not implemented; customers needing HA today should provision a second connection in another subnet and switch the catalog when needed.

### Per-namespace workgroups (Namespace Service)

Each namespace gets its own Athena workgroup, named `{prefix}{namespaceId}`:

- **Lifecycle**: created during namespace creation; deleted (with `RecursiveDeleteOption=true`) during namespace deletion.
- **Configuration**: result location `s3://{athena-results-bucket}/{namespaceId}/`, S3-managed encryption, Athena engine v3, `EnforceWorkGroupConfiguration=true`, CloudWatch metrics enabled.
- **Tagging**: `{tag-prefix}:namespace=<namespaceId>`, `{tag-prefix}:managed=true` for cost allocation and ownership tracking.
- **Failure handling**: if the workgroup cannot be confirmed to exist (e.g., the SSM parameter for the results bucket is missing or Athena returns an unexpected error), the `athenaWorkgroupName` field is **not** stored on the namespace record. We never persist a name for a workgroup we did not create.

### Per-data-source resources (Sources Stack)

For every JDBC data source on first scan:

| Resource                           | Naming                                   |
| ---------------------------------- | ---------------------------------------- |
| Glue Connection                    | `{prefix}ds-{datasourceId}`              |
| Athena DataCatalog (type `LAMBDA`) | `{prefix}ds_{sha256(datasourceId)[:32]}` |

For JDBC sources, the platform creates a **managed AWS Glue Data Catalog federated connector**: a Glue Connection with `AthenaProperties.MANAGED_CONNECTION=true` (AWS runs the connector — no Lambda, no CloudFormation stack), registered with Lake Formation (`register-resource --with-federation`), then a Glue federated catalog (`create-catalog` with a `FederatedCatalog` block). The source is then queryable under Athena's default `AwsDataCatalog` as `AwsDataCatalog.<catalog>.<schema>.<table>`, governed by Lake Formation.

Per-environment shared resources (Sources Stack): a single Glue Data Catalog / Lake Formation role (`{prefix}federated-catalog-role`, trusted by Glue + Lake Formation) set as each connection's `ROLE_ARN`. No connector Lambda or SAR application is deployed.

Provisioning runs in a **dedicated `{prefix}sources-federation-provisioner` Lambda**, invoked as its own JDBC-only step in the scan pipeline (after discovery, before enrichment). It is intentionally separate from the discovery connector so the broad Lake Formation privilege stays isolated to a single-purpose role. The step is **fatal**: if provisioning fails, the pipeline's Catch marks the scan `FAILED` and the source `SCAN_FAILED`, since a source that isn't queryable is not a successful scan.

**LF data-lake admin registration (automatic — no bootstrap step):** creating a federated catalog from a per-source connection requires `DATA_LOCATION_ACCESS` on that connection, which only a Lake Formation **data-lake admin** can grant (a non-admin cannot self-grant, and hybrid-access mode does not bypass it). The federation provisioner role therefore has to be a data-lake admin. The `LakeFormationAdmin` custom resource (`infra/lib/constructs/lakeformation-admin.ts`) registers it non-destructively on every deploy — read `DataLakeAdmins` → append if absent → write back, preserving existing admins and all other settings.

This requires **no operator action on any account**, greenfield or otherwise. `PutDataLakeSettings` is authorized by the IAM permission `lakeformation:PutDataLakeSettings`, which the custom resource's Lambda role carries, *not* by the caller's own membership in `DataLakeAdmins`.

Two roles are involved and they are easy to confuse:

| Role | Purpose | Where it comes from |
| --- | --- | --- |
| Federation provisioner (`{prefix}sources-federation-provisioner`) | The **target** — registered as a data-lake admin, and needs that standing to grant `DATA_LOCATION_ACCESS` at scan time | Created by this stack; ARN published to `/{prefix}/sources/federation-provisioner-role-arn` |
| LF-admin custom resource's onEvent Lambda role | The **caller** — invokes `PutDataLakeSettings`. Needs the IAM permission and nothing more | Auto-created by this stack |

An `AccessDeniedException` from `PutDataLakeSettings` means the IAM action itself is denied — look for an SCP or a permission boundary blocking it, not a missing data-lake admin registration.

**Troubleshooting — `CreateCatalog` fails with `Insufficient Lake Formation permission(s): Required Create Catalog on Catalog`:** the federation provisioner role is not a data-lake admin, i.e. the custom resource did not run or did not succeed. This is a Lake Formation authorization error, **not** IAM — adding `glue:CreateCatalog` / `lakeformation:*` to the role's IAM policy will not fix it. Confirm the provisioner ARN is in the admin list:

```bash
aws lakeformation get-data-lake-settings \
  --query 'DataLakeSettings.DataLakeAdmins[].DataLakePrincipalIdentifier'
aws ssm get-parameter --name "/{prefix}/sources/federation-provisioner-role-arn" \
  --query Parameter.Value --output text
```

If it is missing, re-deploy the sources stack — the custom resource re-registers it — then re-trigger the scan.

**What COA changes about your LF settings:** exactly one principal is added to `DataLakeAdmins` (the federation provisioner role), and `cdk destroy` removes it again. Existing admins and every other setting — including the `IAM_ALLOWED_PRINCIPALS` defaults that make LF defer to IAM — are round-tripped untouched, so COA does not flip an account into strict LF mode. The read-modify-write has no compare-and-swap, so a governance tool reconciling LF settings concurrently could race with it.

The provisioning step is fatal, so a failed run marks the scan `FAILED` and the source `SCAN_FAILED`. After granting admin, re-trigger a scan on the affected source to retry. A failed attempt may leave an orphaned Glue connection (`{prefix}ds_*`); on retry it is reused via the handled `AlreadyExistsException`, or it can be deleted manually once it leaves the in-progress state.

Both per-source resources are deleted when the data source is deleted (the unified sources `_handle_delete` flow in `packages/sources/src/.../api/sources_handler.py`) and are surfaced to API consumers as `glueConnectionName` / `athenaDataCatalogName` on `GetSource` responses. See `packages/sources/README.md#athena-queryability` for end-user query examples.

## Upgrade Notes for Athena Federation

These notes apply to operators upgrading an existing deployment to a release that includes the Athena federation feature.

### What gets created automatically

- **Storage stack** provisions both new S3 buckets (`{prefix}athena-results-{account}` and `{prefix}athena-spill-{account}`) and their SSM parameters on the next `cdk deploy`.
- **Network stack** creates the `{prefix}connector-sg` security group and exports its ID under `/{prefix}/network/connector-sg-id` on the next `cdk deploy`.
- **Sources stack** picks up the connector SG and subnet wiring; no manual action needed.

No downtime is expected for these stack updates — all resources are additive.

### What does NOT change retroactively

- **Existing namespaces will NOT receive Athena workgroups.** The `_create_athena_workgroup` step runs only inside `CreateNamespace`. Namespaces created before the upgrade will have no `athenaWorkgroupName` and Athena queries against their federated catalogs are not yet supported. To enable federation on a legacy namespace, recreate it under a new name (or run a backfill workgroup-creation script — not provided).
- **Existing JDBC data sources will NOT have Glue Connections / Athena catalogs until the next successful scan.** Federation provisioning runs in the scan pipeline's provisioner step, at most once per source (idempotent — it skips if `glueConnectionName` is already populated). Triggering a scan on each source after the upgrade is sufficient; no DDB rewrite is required.
- **S3/Iceberg-backed Glue data sources are intentionally skipped.** Athena queries them natively via `AwsDataCatalog`, so no Glue Connection / federated catalog is created and `glueConnectionName` / `athenaDataCatalogName` remain null on those sources.

### Required customer action

- **Database security-group inbound rules must be updated** to allow traffic from `{prefix}connector-sg` on each database's listening port (e.g., PostgreSQL `5432`, MySQL `3306`, SQL Server `1433`, Oracle `1521`). Without this rule, scans will succeed (Glue Connection creation only validates configuration) but Athena `SELECT` queries will time out at connection time.
- The connector SG ID is published as `/{prefix}/network/connector-sg-id` in SSM Parameter Store for use in cross-account or external IaC.

### Rollback

- Removing the feature requires deleting per-namespace workgroups (`{prefix}{namespaceId}`) and per-source Glue Connections / Athena DataCatalogs (`{sanitizedPrefix}ds_{hash}`) before destroying the storage/network resources, otherwise CDK delete will fail. The namespace `delete_handler` and the unified sources `_handle_delete` flow handle this automatically when those resources are deleted via the API, and `make destroy ENV=<env>` deletes the federated Glue Connections still left at teardown (see [Tearing down](#tearing-down-make-destroy)).
