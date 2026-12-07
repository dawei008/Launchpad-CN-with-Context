# Deploying the China distribution

This is the entry point for deploying a new Launchpad environment from the
`launchpad-coa-cn` repository (Launchpad is its `launchpad/` subdirectory). Use the same
release tag for the operator checkout and the host checkout. Do not copy an existing
installation's database, YAML or credentials.

The example configuration creates a named environment with its own OpenSearch domain
and a public NLB. The orchestrator waits for the host bootstrap, uploads
the policy binary to the new environment's private artifact bucket, installs both engine
shards and checks OpenSearch, the backend, control sockets and the NLB target/auth. A console login page alone is not
full deployment acceptance.

## Prerequisites

* An AWS China account with credentials for infrastructure provisioning in `cn-northwest-1`.
* An operator machine with Git, AWS CLI, uv, Rust and the ARM64 cross compiler
  (`gcc-aarch64-linux-gnu`). Python and Node dependencies on the EC2 are installed by
  the template. Rust compilation occurs on the operator machine, not the CN host.
* Model access: models are reached through the model gateway, registered in the
  console after deployment; the platform's KB and memory bootstrap also use
  model/embedding credentials. Nothing is built in and the deploy configuration names no
  model key (a configuration that carries a key the host template does not declare is
  refused, naming the key. A model-key parameter is such a key, and so are `MemoryDomainMode`,
  `AuthPasswordPolicy` and `AuthPasswordMinLength`). Store the chosen console admin password as a **flat-named SSM SecureString
  parameter in the destination China region**. Model credential names carry the
  environment name; never reuse another environment's credentials.
* A private S3 release bucket in the destination account/region. Enable Block Public
  Access; do not grant anonymous access. The operator uploads the CloudFormation
  template here. The engine artifact is uploaded to the environment-owned bucket
  after bootstrap, so the host needs no permission on the release bucket.
* Network access from the new host to S3, package mirrors and the selected model
  endpoint. Configure `AllowedCidr` for the operator's actual IPv4 egress.
* The release's code bundle in the environment's artifact bucket (`parameters.CodeBucket`):
  `bundles/<commit>.bundle` and its `.sha256`, put there from the operator's checkout
  (`platform/buildhost/buildhost.py send-bundle`; `docs/cn/interfaces/deploy.md` §1). The
  host takes its code from that object and reaches no git host; only the operator's
  machine needs access to the repository.
* The console's Elastic IP from the addresses stack (`platform/addresses/` at the
  repository root) when the entry is `public_nlb`.

Build the engine and install operator dependencies:

```bash
git checkout <release tag>        # in a fresh clone used only to deploy
cd launchpad
cd backend && uv sync --frozen && cd ..
make policy-engine-artifact
```

`scripts/deploy_cn.py` refuses a checkout that is not exactly the configured release
(`parameters.GitCommit`, the full commit id of the tag) or that holds a modified,
staged or untracked file.

The artifact and adjacent SHA256 file are written under `policy-engine/dist/`.
Do not use an unrelated precompiled binary with this release.

## Plan, deploy and resume

Copy `config/deploy-cn.example.json` outside the source tree. Set all placeholders,
including the destination account, bucket, CIDR, SSM parameter names and an **absolute**
`engine_artifact` path. Config files contain parameter names, never secret values.

**The environment is always named.** `environment` is 1–3 lowercase letters/digits (the first a letter) and
`stack_name` must end in `-<environment>`. There is no default environment: an account
may also hold a deployment whose resources carry no suffix, so an empty name, `default`
and the unsuffixed stack names are refused before any AWS call
(`scripts/env_guard.py`). The example's placeholders are refused as they stand.

The example selects `console_entry: "public_nlb"`:

* `public_nlb` creates `launchpad-cn-console-nlb-<env>` from the
  `infra/ec2/launchpad-console-nlb.yaml` template, on the Elastic IP named by
  `console_address` (the stack allocates none). Only the console listener (8443 by
  default) is open to all IPv4 sources. The host admits that listener from the NLB
  security group; `AllowedCidr` still limits the separate direct EC2 entry.
  The NLB stack allocates no address: `console_address` (`allocation_id`, `ip_address`)
  is required and names the console's Elastic IP, the `ConsoleAllocationId` /
  `ConsoleIpAddress` outputs of the addresses stack (`platform/addresses`, deployed before
  everything else). The host stack allocates none either: `host_address`
  (`allocation_id`, `ip_address`) names the host's own Elastic IP, the `HostAllocationId` /
  `HostIpAddress` outputs of the same stack — the address COA's entry was deployed with
  (`SCL_LAUNCHPAD_HOST_ADDRESS`), so COA is not redeployed once the host exists. A config
  without it is accepted only for an environment whose host stack already exists and owns
  its address (`docs/cn/interfaces/deploy.md` §8.2 "Elastic IP"). The address therefore
  survives any number of NLB stack re-creations,
  and the shared identity provider can register it before the console exists.
* `direct` skips the NLB and publishes the restricted EC2 address.

Every environment owns its OpenSearch domain: stack `launchpad-memory-domain-<env>`,
its own domain, admin role and SSM parameters; bootstrap, the extractor Lambda, KB and
Memory use that domain. This is not a configuration choice — a config that carries
`MemoryDomainMode` is refused. Do not edit an active run's config to convert it into a
new deployment.

There is no password policy to configure: everyone signs in at the shared identity
provider, and a config that carries `AuthPasswordPolicy` or `AuthPasswordMinLength` is
refused. The built-in administrator's secret comes from its SSM parameter.

```bash
cd backend
uv run python ../scripts/deploy_cn.py plan \
  --config /absolute/path/deploy-cn.json --state /absolute/path/run/deployment.json
uv run python ../scripts/deploy_cn.py apply \
  --config /absolute/path/deploy-cn.json --state /absolute/path/run/deployment.json
```

`plan` reads AWS metadata but does not create resources. It checks account identity,
the release ref, SSM parameter existence, private-bucket ownership, NLB name conflicts
and the engine checksum. With `public_nlb` it also checks the console address: the
allocation exists in this account and region, is the address named, and is not
associated with anything unless this run's own NLB stack already exists. It prints the
selected entry and the name of the OpenSearch domain stack.
It also reads **the network the config names** and prints it: `parameters.VpcId`,
`PublicSubnetId`, `PrivateSubnetIds` and `S3PrefixListId` are required (the host stack
creates no VPC, subnet, route or gateway: it is placed in the environment's one VPC,
which is the environment's own — `platform/network` — or one the operator already has).
The three subnets must exist and be subnets of that VPC, and the policy interceptor's two
must be in two availability zones. The zone of the public subnet is where the host is —
and so where the host state stack's data volume is created; a host is not built on data
that is in another zone. No VPC or internet gateway is allocated by this script, so it
asks for no network quota: whether the account has room for a VPC is checked where one is
made. No Elastic IP is allocated either: the host's own address and the console's are
handed in from the addresses stack (`host_address`, `console_address`), whose quota the
deployment preflight checks before that stack is created. There is no way to deploy a
host without a fixed address: COA's entry is told the host's own address and trusts it,
so the address must not change hands at a stop/start.

`apply` re-reads these values before writing resources. The operator needs
`ec2:DescribeSubnets` and `ec2:DescribeAddresses` for these reads. They do not cover EC2
vCPU or instance availability, OpenSearch, AgentCore or any other AWS quota;
CloudFormation and final health checks remain authoritative. The orchestrator never
deletes existing resources to make space.

`apply` creates real billable AWS resources. Expect substantially longer than ten
minutes on a cold account: CDK bootstrap, OpenSearch provisioning and package downloads
can dominate. Progress is recorded in the state file and CloudFormation/SSM.

Run the same `apply` again after an interrupted terminal. It resumes only the stack
recorded in that state file; it refuses an unrelated existing stack, changed config
or moved release ref. A failed stack is kept for diagnosis, never silently deleted.
Correct a failed CloudFormation bootstrap using its events before retrying. `apply`
does not repair a `CREATE_FAILED` stack by guessing which infrastructure to replace.

A repaired owned host stack may replace its EC2 instance. Resume binds each installation
and verification command to its original instance and script; it waits for the previous
attempt to finish, archives its result under the state's `commands/` directory, and starts
the replacement attempt on the new instance. Keep these evidence files alongside the
state file.

For an owned NLB, resume can update the target instance and host security group within
the same VPC/subnet, preserving the existing template and public address. Changes to
VPC/subnet, listener port or access mode require explicit reconciliation. Host changes to
environment, release, console/auth configuration or policy-network settings
also stop resume; a hardware/AMI repair does not authorize a different deployment.

```bash
uv run python ../scripts/deploy_cn.py status \
  --config /absolute/path/deploy-cn.json --state /absolute/path/run/deployment.json
```

The console's built-in administrator is `local-admin`; its password is the value **you** placed in
`ConsolePasswordParameter`. The public URL and instance ID are in `outputs`. In NLB mode, `outputs.ConsoleUrl`
is the NLB static IP, `outputs.DirectConsoleUrl` is the restricted EC2 origin, and
`nlb_outputs` records the allocation ID, DNS name and target group. Both IPv4 addresses
are included in the host certificate. The published origin is also written to backend
configuration for OAuth callbacks. Self-signed TLS requires trusting the certificate.

### Isolation boundary

Each named environment has its own EC2, VPC (one, shared with the environment's data
service and build host), console ledger, Gateway, runtime resources,
policy shards and OpenSearch domain. Index prefixes are environment-specific as well.
The domain stack is
`launchpad-memory-domain-<env>`, the domain is `lp-memory-cn-northwest-1-<env>`, and
discovery parameters live under `/launchpad/memory-domain/cn-northwest-1/<env>/`.
No other environment's domain is read or written.

AWS account/region services (for example CDK bootstrap and AgentCore Identity), the
operator-supplied model credential and external model inference are still prerequisites;
an independent domain is not a separate AWS account.

The template's scoped host role is the only one: no parameter makes the host an
administrator. Gateway policies remain unattached until configured in the console.

## Verify the deployment

1. Confirm `platform_ready` and `policy-install.json` success, and compare the checked-out
   commit to the resolved release commit.
2. Log in. Confirm the destination region, available model, knowledge-base and memory
   capabilities. Create an Agent and verify an actual model answer.
3. Verify a single mixed `||` tool policy can validate, publish and simulate. Include both
   Agent and user permit baselines; test an allowed admin and a denied member/tool.

Neither copied screenshots nor successful unit tests substitute for steps 2–3.

### Demo contents and provisioning boundary

The examples are files under `samples/`: the BYOC HTTP and container examples, the
expense-report skill, knowledge-base documents, evaluation datasets, a Cedar policy and a
`/v1` API client. Deployment registers and deploys none of them, and the bootstrap creates
the environment's gateway without a target.

Existing installations' additional tools, third-party credentials, conversations and
uploaded documents are not copied by deployment.

### What keeps the host's state

Nothing to configure: `apply` creates the **host state stack**
`launchpad-cn-host-state-<env>` first (an encrypted data volume, kept when the stack is
deleted), creates the host on a literal image id it looks up once and records, and turns
termination protection on for the state stack, the host stack and the instance and
reads each back. Only then is the platform reported ready.
Optional config keys: `host_state` (`data_volume_gib`),
`console_access` (`{"mode": "AllowedCidrs", "allowed_cidrs": [...]}`; open by default)
and `host_rebuild: true` — a new host on the data of an environment whose host stack
was deleted. The inventory of what a host holds, in-place updates that can never replace
the instance, and the administrator-password rotation are
[deploy.md §12](interfaces/deploy.md#12-host-state--data-volume-termination-protection-no-backup).
**The ledger has no backup**: the data volume holds its only copy, and a lost or broken
ledger is answered by deploying the console again from code — what that loses is listed in
deploy.md §12.3.

## Updating and cleanup

This entry point is for **new installations**. An installed environment is updated with
`scripts/host-update.sh` ([deploy.md §8.1](interfaces/deploy.md)). The policy engine moves with the code:
when the release is written for a newer engine than the host runs, build and verify the new
artifact (`make policy-engine-artifact`), upload it to the environment's artifacts bucket
(`policy-engine/<commit>/launchpad-policy-engine-<version>-aarch64.tar.gz`) and pass
`--engine-artifact <s3-uri> --engine-sha256 <hex>` to the update — without them the update
stops before the checkout moves ([deploy.md §8.1](interfaces/deploy.md), step 9a).
The update does not copy the ledger. An operator who wants a copy before it takes one by
hand ([deploy.md §12.3](interfaces/deploy.md)). Do not point a new-install state file at the live console.

There is no automatic teardown after failure. Retain the deployment state; use [the teardown guide](../teardown.md) to remove only the named environment's
resources. The unsuffixed stacks (`launchpad-base`, `launchpad-memory`,
`launchpad-memory-domain`, `launchpad-cn-ec2`, `launchpad-cn-console-nlb`) are never an
environment's and the scripts refuse to delete them. KMS keys may be retained by the
template and require separate lifecycle management.

The host stack, its instance and the host state stack have **termination protection**:
`teardown.py`'s delete of the host stack is refused by CloudFormation until protection
is turned off, explicitly, for the stack and the instance. The host state stack (the data
volume) is not in `teardown.py`'s scope at all; the volume is
retained even when that stack is deleted, and removing it is a separate, deliberate step.

Delete the NLB stack **before** its host stack:
`scripts/delete_console_nlb.py --env <env> --stack-name launchpad-cn-console-nlb-<env>`
(a dry run unless `--yes`). Its Elastic IP belongs to the addresses stack and stays.
Then run `scripts/teardown.py --env <env>` with the environment's own
`LAUNCHPAD_ENV_NAME`; the two must agree. The environment's domain stack is deleted
last.
