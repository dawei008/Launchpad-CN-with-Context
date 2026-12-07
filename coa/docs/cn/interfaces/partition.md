# Interface: partition and DNS suffix

COA runs in two partitions. Nothing in source may write either form by hand.

| | commercial | China |
|---|---|---|
| partition | `aws` | `aws-cn` |
| ARN prefix | `arn:aws:` | `arn:aws-cn:` |
| DNS suffix | `amazonaws.com` | `amazonaws.com.cn` |
| AgentCore data plane | `https://bedrock-agentcore.<region>.amazonaws.com` | `https://bedrock-agentcore.<region>.amazonaws.com.cn` |

`scripts/cn_lint.sh` enforces this (see the last section). Run it before every commit.

## 1. CDK (`infra/`)

Module: `infra/lib/utils/partition.ts`.

```ts
import { partitionOf, dnsSuffixOf, partitionForRegion, dnsSuffixForRegion } from "../../utils/partition";

partitionOf(scope: IConstruct): string        // partition of scope's stack
dnsSuffixOf(scope: IConstruct): string        // DNS suffix of scope's stack, no leading dot
partitionForRegion(region?: string): string   // when you hold a region, not a construct
dnsSuffixForRegion(region?: string): string
```

What they return:

- **Environment-agnostic stack** (the normal case; every COA stack as the app creates them): the CloudFormation pseudo parameter, `cdk.Aws.PARTITION` / `cdk.Aws.URL_SUFFIX`. The template then contains `{"Ref": "AWS::Partition"}` / `{"Ref": "AWS::URLSuffix"}` and works in either partition.
- **Stack with a concrete region** (a unit test that passes `env`): the literal for that region (`aws` / `aws-cn`, `amazonaws.com` / `amazonaws.com.cn`).
- `partitionForRegion("*")`, `partitionForRegion(undefined)` or a token region: the pseudo parameter.

Both forms are correct in both partitions. The split exists so that unit tests which pin `env: { region: "us-east-1" }` keep seeing `arn:aws:...` strings.

Examples:

```ts
// IAM resource
resources: [`arn:${partitionOf(this)}:dynamodb:${this.region}:${this.account}:table/${name}`],

// kms:ViaService and other service host names
conditions: { StringEquals: { "kms:ViaService": `s3.${this.region}.${dnsSuffixOf(this)}` } },

// a helper with no construct in reach
const uri = `arn:${partitionForRegion(opts.region)}:apigateway:${opts.region}:lambda:path/...`;
```

`this.formatArn({...})` and `cdk.Stack.of(x).formatArn` are also fine; they use `AWS::Partition`.

Rules:

1. Never `arn:aws:` or `amazonaws.com` in a template string. Use the helpers.
2. **Service principals stay as they are**: `new iam.ServicePrincipal("lambda.amazonaws.com")`, `"iam:PassedToService": "ecs-tasks.amazonaws.com"`, `"aws:CalledVia": "athena.amazonaws.com"`. These are IAM identifiers, not hosts. CDK 2.273 writes `<service>.amazonaws.com` in every partition. The lint allows a quoted `"<service>.amazonaws.com"` under `infra/lib/`.
3. Do not use `cdk.Aws.PARTITION` directly in new code; go through `partitionOf` so a concrete-region stack gets a literal. (Four lines that upstream already wrote with `cdk.Aws.PARTITION` are left alone.)
4. Do not test the region or the partition to choose behaviour. That is what switches are for: `docs/cn/interfaces/switches.md`.
5. In a unit test for a China template, set `process.env.CDK_DEFAULT_REGION = "cn-northwest-1"` (what the CDK CLI does) or give the stack `env: { account, region: "cn-northwest-1" }`. Assert `{"Ref": "AWS::Partition"}` in the first case and `arn:aws-cn:` in the second. `infra/test/partition-regression.test.ts` shows both, and has a `synthApp(region, context)` helper that synthesizes the whole app in a credentialless child process.

## 2. Python run-time code

Module: `coa_common.partition` (`libs/common/src/coa_common/partition.py`).

```python
from coa_common.partition import (
    aws_partition, aws_dns_suffix, agentcore_data_plane_endpoint, partition_of_arn,
)

aws_partition(region: str | None = None) -> str        # "aws" | "aws-cn" | "aws-us-gov"
aws_dns_suffix(region: str | None = None) -> str       # "amazonaws.com" | "amazonaws.com.cn"
agentcore_data_plane_endpoint(region: str | None = None) -> str   # no trailing slash
partition_of_arn(arn: str) -> str | None               # partition field of an ARN
```

`region=None` (or `""`) means `AWS_REGION`, then `AWS_DEFAULT_REGION`; with neither set the answer is the commercial partition. Lambda, ECS and the AgentCore runtime all set `AWS_REGION`.

```python
arn = f"arn:{aws_partition(region)}:glue:{region}:{account}:connection/{name}"
url = f"{agentcore_data_plane_endpoint(region)}/runtimes/{quote(runtime_arn, safe='')}/invocations?qualifier=DEFAULT"
host = f"{domain}.{region}.es.{aws_dns_suffix(region)}"

# Rebuilding an ARN from one AWS returned: keep its partition.
partition = partition_of_arn(caller_arn) or aws_partition(region)
```

Rules:

1. Prefer boto3 for endpoints: a client created with `region_name` already targets the right partition. Build a host by hand only when you sign or call a URL yourself (AgentCore invoke, OpenSearch).
2. A validator that accepts an ARN accepts both partitions: `^arn:(aws|aws-cn):...`. If the value must belong to the *deployment's* partition, compare with `aws_partition()`.
3. Parsing an ARN: split on `:`; do not test for the prefix `arn:aws:`.
4. A package must already depend on `coa-common` to import this. A stand-alone script that cannot import it takes the suffix from botocore instead: `resolver.get_partition_dns_suffix(resolver.get_partition_for_region(region))`.

## 3. TypeScript run-time code (web-app, tools)

Module: `@coa/shared` (`libs/ts-shared/src/partition.ts`).

```ts
import { awsPartition, awsDnsSuffix, agentCoreDataPlaneEndpoint } from "@coa/shared";

awsPartition(region: string): "aws" | "aws-cn" | "aws-us-gov"
awsDnsSuffix(region: string): string
agentCoreDataPlaneEndpoint(region: string): string   // no trailing slash
```

The SPA gets `region` from `runtime-config.json`; `buildQueryEndpoint` and `buildMcpEndpoint` already use `agentCoreDataPlaneEndpoint`. The entry adds an optional host override on top of that; when the override is absent this is the default.

`packages/mcp-proxy` is published without the workspace package, so it has its own two-line `awsDnsSuffix`; `packages/mcp-proxy/tests/config.test.ts` keeps it equal to the shared one. Do not add a third copy.

## 4. Shell scripts

File: `scripts/lib/partition.sh` (sourced; bash 3.2).

```bash
source "${REPO_ROOT}/scripts/lib/partition.sh"
coa_partition "$REGION"                 # aws | aws-cn | aws-us-gov
coa_dns_suffix "$REGION"                # amazonaws.com | amazonaws.com.cn
coa_ecr_registry "$ACCOUNT" "$REGION"   # <account>.dkr.ecr.<region>.<suffix>
coa_agentcore_endpoint "$REGION"        # https://bedrock-agentcore.<region>.<suffix>
```

A script that must *decide* something by partition does not call `coa_partition` for that; it asks a switch (`scripts/lib/deployment-switches.sh`, see `switches.md`).

## 5. Smithy and other static patterns

A Smithy `@pattern` cannot depend on the deploy region, so ARN patterns enumerate partitions. Current state:

| Shape | Pattern prefix |
|---|---|
| `S3BucketArn` | `^arn:(aws\|aws-cn):s3:::` |
| `IamRoleArn`, `SecretArn`, `BedrockModelArn` | `^arn:(aws\|aws-us-gov\|aws-cn):` |
| The Neptune Analytics graph id | `arn:aws[a-z-]*:` (upstream's) |

When you change a Smithy pattern, change its hand-written mirrors (Python and `launchpad/frontend/src/coa`) in the same commit and run `make generate`.

## 6. `scripts/cn_lint.sh`

Scans every file git tracks, and every untracked file git does not ignore, so a new directory (a new package, a new service, a Dockerfile, a JSON config) is covered from its first file. Not scanned, by an explicit list in the script: test code, documentation (`docs/`, `*.md`), lock files, `LICENSE`/`NOTICE`. It looks for:

- `arn:aws:`, `arn:aws-cn:`, `arn:aws-us-gov:`
- `amazonaws.com` in plain or regex-escaped form (so `amazonaws.com.cn` and `amazonaws\.com` too)

Exit 0 means clean. A violation prints `path:line:text`.

Legitimate occurrences are listed in `scripts/cn_lint_allowlist.txt`, one rule per line, `<path glob> :: <regex>`, each under a comment that states the reason. The categories in use: the four lookup tables; IAM service principals under `infra/lib/`; validators that accept both suffixes; messages, placeholders and docstrings; and a last section of occurrences outside this contract (example files).

Service principals are allowed only where the line shows the string is one: `ServicePrincipal("x.amazonaws.com")`, `principal:`, `"iam:PassedToService"`, `"aws:CalledVia"`, `"ec2:AuthorizedService"`, `eventSource: [...]`. A quoted `"s3.amazonaws.com"` anywhere else is reported. If you write a multi-line list of principals, either keep each on a line with its key or add a rule for that file naming the exact services (see the two existing ones for the namespace and sources stacks).

If new code needs an exemption, add the narrowest rule that covers it, with the reason. Do not widen an existing rule and do not add a rule to get new host- or ARN-building code through. `--list-allowed` prints which rule allowed each line; a rule that matches nothing is reported as stale (`--strict-allowlist` makes that an error, and `tests/unit/test_cn_lint.py` runs it that way).

How it runs: as `make cn-lint` (part of `make lint`), and inside `tests/unit/test_cn_lint.py` (strict mode). `pnpm nx run-many -t test` does not run it, so whoever runs only the nx gates must run `make cn-lint` as well.
