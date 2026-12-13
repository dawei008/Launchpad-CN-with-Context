# Interface: deploy

This is the contract of how a Launchpad host is built, updated and removed: the template
parameters, what the first boot does, the update script, the environment-name rule and
the console NLB. Four rules hold throughout:

1. **A host is created by `scripts/deploy_cn.py`**, not by hand-typed
   `aws cloudformation deploy` commands. See [distribution.md](../distribution.md). The
   commands in §3 show which parameters the template takes. They are not the procedure.
2. **Every environment is named. There is no default environment.** An empty `EnvName` /
   `LAUNCHPAD_ENV_NAME` and `default` are refused by the template, the CDK app, the
   backend and every script (`scripts/env_guard.py`), before any AWS call. No script
   here creates a resource without the suffix.
3. **Every environment owns its OpenSearch domain**: stack
   `launchpad-memory-domain-<env>`, domain `lp-memory-<region>-<env>`, admin role
   `launchpad-memory-admin-<region>-<env>`, SSM path
   `/launchpad/memory-domain/<region>/<env>/`. No domain is shared between environments.
4. **Nothing here bootstraps CDK, and no name here is unsuffixed.** The CDK CLI version is
   pinned in `infra/ec2/cdk-cli.sh` and installed by the host itself. The account's shared
   bootstrap stack (CDKToolkit) is only read by a host: creating or upgrading it is a
   separate, recorded operator action, never a step of a deployment. The SSM parameters
   an environment reads carry names chosen for that environment. An unsuffixed name such
   as `launchpad-console-password` is not an environment's and must not be created,
   overwritten or deleted. The procedure for an environment, with the names it uses,
   is the deployment guide (`docs/deployment-guide/` in the repository root).

The code is the `launchpad/` subdirectory of the `launchpad-coa-cn` repository; a
release is one immutable tag of that repository. Every command assumes the shell's
current directory is `launchpad/` (`cd` back there explicitly after any step that
changes directory — called out inline below) at the release being deployed.

## 0. Prerequisites

- `aws sts get-caller-identity --profile cn-northwest-1` resolves to the target
  account.
- The CDK CLI is **not** something the operator installs for a deployment. The host
  installs exactly the version pinned in `infra/ec2/cdk-cli.sh`
  (`LAUNCHPAD_CDK_CLI_VERSION`) and checks it before anything deploys; never install an
  unpinned `aws-cdk`, on a host or anywhere else that deploys into this account.
- A model gateway (an OpenAI-compatible endpoint, LiteLLM) and an API key for it — obtained out of band, never committed, never passed on a command line (shell
  history, `ps`, `/proc/<pid>/cmdline` would all expose it). It is not part of the
  deployment: an administrator registers it in the console afterwards (Settings → Model
  Providers); until then the model list is empty and nothing is built in.
- A console admin password — **generated, not chosen** (Step 1 does it:
  `openssl rand -base64 30`). The sign-in it protects is reachable from the
  internet once the NLB is up, so the backend refuses to start in production
  with a password of fewer than 20 characters, fewer than 8 different ones,
  one kind of character, or one containing the user name, and first boot stops
  on fewer than 20 characters. **This is not optional.** UserData
  sets `LAUNCHPAD_RUN_MODE=prod` unconditionally, and
  `backend/app/main.py::_assert_production_is_authenticated` refuses to even
  build the FastAPI app when `run_mode=="prod"` and no password is configured
  — without one, `uvicorn` crash-loops under systemd, the health-check loop in
  UserData times out, `signal_stack FAILURE` fires, and CloudFormation rolls
  the whole stack back. The template's `ConsolePasswordParameter` has no
  `Default` for exactly this reason — `aws cloudformation deploy` in Step 3
  will not proceed without one. (A second, independent reason the password
  matters even once the stack is up: nginx reverse-proxies to the backend's
  own loopback address, so `backend/app/routers/auth.py::_peer_is_loopback`
  — which decides whether to refuse an unauthenticated non-loopback caller —
  always sees `127.0.0.1`, nginx's own connection, and deliberately ignores
  `X-Forwarded-For`. The `auth.open_console_refused` safeguard `docs/
  setup.md`'s "Console login" section describes therefore never fires behind
  this template; the password is the *only* gate.)
- An operator-chosen `AllowedCidr` (your current egress IP as a `/32`, or an
  office/VPN CIDR) — **not** `0.0.0.0/0` and **not any `/0`**: the template's
  `AllowedPattern` restricts the prefix to `/1`–`/32`.
- The host never runs `cdk bootstrap` (§2). Its `make bootstrap` (`cdk deploy`) runs
  under the EC2 ops role (`launchpad-cn-ops-<region>-<env>`, `infra/ec2/launchpad-
  cn-ec2.yaml`). Under CDK v2's modern bootstrap, `cdk deploy` first tries to
  **assume** the bootstrap's own `cdk-<qualifier>-deploy-role-…` (and the
  file-publishing/lookup roles), so that CloudFormation actually executes
  under `cdk-<qualifier>-cfn-exec-role-…`, not under the ops role's own
  credentials. The ops role's inline policy therefore grants it
  `sts:AssumeRole` on the bootstrap's four roles, by name, for the pinned qualifier
  and the stack's region (Sid `CdkAssumeBootstrapRoles`; not `role/cdk-*`) — without
  that grant the AssumeRole is denied, the CLI silently falls back to the ops
  role's own credentials, and CloudFormation then needs every target-resource
  permission (OpenSearch, SQS, Lambda, …) directly on the ops
  role instead of on the cfn-exec role, which this least-privilege role does
  not have — it holds no CloudFormation write at all (§14). Do not widen the ops role
  with those broad service actions as a workaround — deploys must run through the
  cfn-exec role. What that means for whoever controls the host is in §14.3.
- The self-hosted Memory OpenSearch domain is **the environment's own**: CDK stack
  `launchpad-memory-domain-<env>` owns the domain `lp-memory-<region>-<env>` and its
  FGAC master, the stack-owned role `launchpad-memory-admin-<region>-<env>`; the
  environment's `launchpad-memory-<env>` stack adds its SQS queue, extractor Lambda
  and IAM, and re-exports the domain endpoint/ARN and `MemoryAdminRoleArn`.
  The hub (running as the EC2 ops role) **assumes** that admin role for every
  OpenSearch call — bootstrap of its own indices + FGAC role, console
  reads/writes — so the ops role's inline policy grants `sts:AssumeRole` on that one
  role, `role/launchpad-memory-admin-<region>-<env>` (Sid `MemoryAdminAssume`; by name —
  the role trusts the whole account, so a `launchpad-memory-admin-*` prefix would be every
  environment's administrator). Nothing is
  needed from the operator: UserData writes `LAUNCHPAD_ENV_NAME=<EnvName>` and
  `LAUNCHPAD_CDK_CONTEXT=env_name=<EnvName>,…` to `/etc/launchpad/env`.
  **Off-host runs** (a laptop, CI runner): the identity running `make
  bootstrap` needs `sts:AssumeRole` on
  `arn:<partition>:iam::<account>:role/launchpad-memory-admin-<region>-<env>` — the
  role trusts the account root, so any identity policy that allows it works.
  Index names carry the environment too (`launchpad-<env>-…`), with an FGAC role
  limited to that prefix; the EnvName `kb` is reserved (its prefix would collide
  with the unsuffixed `launchpad-kb-*` indices) and refused by all
  three layers.

## 1. Store the secrets in SSM (cn-northwest-1)

One `SecureString` parameter: the console password decided in §0. (A model provider's
key is not one: it is typed in the console when the provider is registered, or stored
beforehand as `launchpad-<provider>-<EnvName>-api-key` — "Model-provider keys" below. The
host holds no key for a git host either. Its code is a bundle in a bucket, see "The code"
at the end of this section.) **The name is this environment's own** — written `<console password
parameter>` below, the value the deployment config names (`ConsolePasswordParameter`).
Choose a name that carries the environment name. The unsuffixed
`launchpad-console-password` is not an environment's: where it exists `put-parameter` on it fails
(and `--overwrite` would replace another deployment's secret), so never use
it. **Read it from an environment variable or an interactive
`read -s` prompt — never type the value as a literal in a command you'll
keep, and never pass it as a `--parameter-overrides` value** (those are
visible in plain text via `describe-stacks`/the console; a `NoEcho`
CloudFormation parameter does not help either — `Fn::Sub` still bakes a
`NoEcho` value into the UserData text, which `describe-instance-attribute
--attribute userData` can read back regardless of the console's own masking).

Use a **flat** (non-hierarchical) name — no leading `/`, and the
template enforces this with an `AllowedPattern` on the parameter. The
reason: the `ReadLaunchpadSecretParameters` IAM statement builds each resource
ARN as `arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/
${name}` (literal `parameter/` immediately before the substitution). Per
AWS's own SAM policy-template pair (`SSMParameterReadPolicy` vs.
`SSMParameterWithSlashPrefixReadPolicy`, docs.aws.amazon.com/serverless-
application-model/.../serverless-policy-template-list.html), that
`parameter/${name}` form is correct **only** when `name` has no leading
slash — a hierarchical name such as `/launchpad/console-password` would
make the resource ARN `…:parameter//launchpad/console-password` (double
slash), which does **not** match the parameter's real ARN, and UserData's
`aws ssm get-parameter --with-decryption` call would fail `AccessDenied`
partway through the 60-minute boot window.

**Model-provider keys.** Every OpenAI-compatible provider an administrator
registers in the model registry (the model gateway) reads its key from an SSM
`SecureString` named **`launchpad-<provider>-<EnvName>-api-key`** (flat, same rules as above;
the environment name is part of the name because several environments share the account's
Parameter Store — `backend/app/core/model_credential_names.py`). The console host reads it itself (`aws_clients.ssm_client` →
`GetParameter`), hands it once to AgentCore Identity and records only the parameter
*version*; the ops role's `ReadLaunchpadSecretParameters` statement therefore carries
the pattern `parameter/launchpad-*-${EnvName}-api-key` — this environment's parameters
only — next to the explicit parameters. The
parameter may be created **after** the hosts are up: Settings → Model Providers →
*Register credential* (or the next `make bootstrap`, stage `model-providers`) picks it
up — no reboot, no re-bootstrap. No such provider has a template parameter or a line in
`/etc/launchpad/env` (§8.6; `docs/cn/interfaces/model-registry.md` §8–9).

**The model gateway's key in a parameter the operator already has.** The model gateway
belongs to no environment, so its key need not be copied into a
`launchpad-<provider>-<EnvName>-api-key` parameter of each one. A deployment may name ONE
existing SecureString instead: `parameters.ModelKeyParameter` of the deployment config (the
host template's `ModelKeyParameter`; a flat name, at most 128 characters, in the host's
region, encrypted with the account's default key `alias/aws/ssm` — the role holds no
`kms:Decrypt`). `scripts/deploy_cn.py` reads the parameter's metadata before it creates
anything (`DescribeParameters`: it exists, it is a SecureString, it is under the default key;
never the value), passes the name to the host stack and writes it into the back end's
settings as `model_key_parameter` (`config/launchpad.yaml`; not through UserData, whose text
every deployed host was started with), and the host verification checks the running back end
holds it. The stack then gives the ops role `ssm:GetParameter` on exactly
`parameter/<that name>` in its own region and exempts it from `SsmReadsNoOtherParameter`;
no write statement names it. In the console an administrator points a shared provider at it
by entering the name as the provider's SSM parameter (it is never a default: a provider
registered without a name keeps its own `launchpad-<provider>-<EnvName>-api-key`, so the
gateway's key is not sent to another provider's address because a key was left empty). The
console reads it and never writes, tags or deletes it: a key typed for such a provider is
`409 model_provider.key_parameter_read_only` before anything is probed or stored, deleting
the provider or changing its address leaves the parameter, and `scripts/teardown.py` neither
lists nor deletes it. Without the key in the config no parameter is sent to
the stack, the role's policies carry no statement for it and no setting is written. The name is
fixed when the host stack is created (a resumed deployment with another name is refused,
like the password's parameter).

**Provider endpoints — no allowlist precondition.** An
OpenAI-compatible provider's `base_url` needs no operator action: any public https
host is accepted and the console host resolves it before every request, refusing loopback /
private / link-local / IMDS addresses and internal names. Two optional `config/launchpad.yaml`
keys exist for operators who want a boundary: `model_provider_allowed_hosts` (non-empty =
**lock mode**, only the listed hosts, exact or `*.suffix`; default `[]`) and
`model_provider_denied_hosts` (always refused). Both are read at start (`LAUNCHPAD_`-prefixed
env works too) and never editable from the console.

```bash
# generated, never typed: it goes straight into the SecureString parameter (read it back
# from there, with decryption, into your password manager when you first need it)
CONSOLE_PASSWORD="$(openssl rand -base64 30)"
aws ssm put-parameter \
  --name <console password parameter> \
  --type SecureString \
  --value "$CONSOLE_PASSWORD" \
  --region cn-northwest-1 \
  --profile cn-northwest-1
unset CONSOLE_PASSWORD
```

Verify it is a `SecureString` and not readable without decryption, and
sanity-check the ARN the IAM policy will end up matching against:

```bash
aws ssm get-parameter --name "<console password parameter>" \
  --region cn-northwest-1 --profile cn-northwest-1 \
  --query '[Parameter.Type,Parameter.ARN]' --output text
# expect: SecureString   arn:aws-cn:ssm:cn-northwest-1:<account>:parameter/<name>
# (single slash after "parameter" — if you see anything else, the
# ConsolePasswordParameter value in step 3 won't match this ARN and the boot will 403)
```

**The code is a git bundle in a bucket.** A host reaches no git server, at first boot or
later, and has no key for one. The operator's machine, the one that reaches the
repository, packs the release into a bundle and puts it, with its checksum, into a
bucket of this account and region, the environment's artifact bucket:

```
s3://<CodeBucket>/bundles/<commit>.bundle           the bundle: the whole history of the commit
s3://<CodeBucket>/bundles/<commit>.bundle.sha256    "<sha256>  <commit>.bundle", as sha256sum prints it
```

`platform/buildhost/buildhost.py send-bundle --repo <checkout> --ref <tag> --commit
<commit>` writes both into the build host stack's bucket, after checking that the tag is at
the commit; `lpcoa-deploy up` and `upgrade` run it as their `send-bundle` step. By hand,
from a checkout of the tag:

```bash
C=$(git rev-parse 'v<version>^{commit}')
git bundle create "$C.bundle" "refs/tags/v<version>"
sha256sum "$C.bundle" > "$C.bundle.sha256"
aws s3 cp "$C.bundle" "s3://<CodeBucket>/bundles/" --region cn-northwest-1 --profile cn-northwest-1
aws s3 cp "$C.bundle.sha256" "s3://<CodeBucket>/bundles/" --region cn-northwest-1 --profile cn-northwest-1
```

The host role reads `bundles/*` of `CodeBucket` and nothing else of that bucket (§14).
A bundle is about 63 MB. `scripts/deploy_cn.py` asks for both objects before it
creates anything, and stops when one is missing.

## 2. The CDK bootstrap stack is a precondition, not a step

There is no `cdk bootstrap` in a deployment, and nothing is pre-provisioned by hand.

- **CDKToolkit is shared by everything that deploys with CDK in the account and
  region** — its asset bucket, image repository and deploy / publishing / execution
  roles. `cdk bootstrap` rewrites that stack whenever the CLI running it ships a newer
  bootstrap template, so running it "on the way" upgrades shared infrastructure under
  whatever else is deploying. A host therefore only **reads** it: first boot and
  `host-update.sh --with-cdk` call `require_cdk_toolkit` (`infra/ec2/cdk-cli.sh`), which
  checks that the stack exists and that `/cdk-bootstrap/<qualifier>/version` is recent
  enough for what `infra/app.py` synthesizes, and stops with instructions when it is not.
  No host role can create or change it.
- **Bootstrapping or upgrading CDKToolkit is a separate operator action**, run from the
  operator's machine with the pinned CLI and recorded. It is never part of creating,
  updating or tearing down an environment; the deployment guide
  only checks, as a precondition, that the stack
  exists and is recent enough.
- **The environment's CDK stacks are deployed by its host**, with its name: first boot
  and `host-update.sh --with-cdk` pass `-c env_name=<env>` and deploy
  `launchpad-memory-domain-<env>`, `launchpad-base-<env>` and `launchpad-memory-<env>`.
  The app refuses to synthesize without `env_name`, so there is no command that deploys
  the unsuffixed `launchpad-base` / `launchpad-memory-domain`.

(Pass `-c base_image_mirror_enabled=true` only after Step 6 below has mirrored
the base image — it defaults off, so every Dockerfile's own `ARG
BASE_IMAGE` public default applies unchanged until then.)

## 3. EC2 stack parameters

Run from `launchpad/` (`--template-file infra/ec2/launchpad-cn-ec2.yaml` is relative to
it). Pass
`--disable-rollback` on the **first** attempt against a given account/region:
if UserData fails partway through, the instance and `/var/log/launchpad-
bootstrap.log` survive for diagnosis instead of CloudFormation tearing
everything down and erasing the evidence; delete the stack by hand afterward
if that happens (Step 7 covers normal teardown of a stack that *did* come up).

```bash
aws cloudformation deploy \
  --template-file infra/ec2/launchpad-cn-ec2.yaml \
  --stack-name launchpad-cn-ec2-<env> \
  --capabilities CAPABILITY_NAMED_IAM \
  --disable-rollback \
  --region cn-northwest-1 --profile cn-northwest-1 \
  --parameter-overrides \
    EnvName=<env> \
    VpcId=<vpc-…> PublicSubnetId=<subnet-…> \
    PrivateSubnetIds=<subnet-…,subnet-…> S3PrefixListId=<pl-…> \
    AllowedCidr=<your-cidr>/32 \
    CodeBucket=<the environment's artifact bucket> \
    GitCommit=<full commit id of the release tag> \
    ConsolePasswordParameter=<console password parameter> \
    TlsMode=selfsigned \
    ConsolePort=8443
```

`ConsolePort` (default 8443) is the only inbound port the security group opens
and the port nginx listens on. **Do not use 80 or 443**: in the China partition
inbound 80/443 to a public IP is blocked unless the site has an ICP filing
(备案) — a console on 443 is unreachable, one on 8443 reachable;
the template's `Rules` block rejects 80/443 outright.

**The network is given, by id.** The stack creates no VPC, subnet, route table, route,
gateway or endpoint, and changes or tags none: an environment has ONE VPC — its own
(`platform/network`) or one the operator already has — and the host stack is placed in it
by four required parameters, none with a default:

| Parameter | What it is |
|---|---|
| `VpcId` | the VPC; the stack creates its two security groups in it |
| `PublicSubnetId` | a public subnet of that VPC (its route table sends `0.0.0.0/0` to an internet gateway). The instance is placed here and asks for a public address itself, so the subnet need not assign one. The host's data volume must be in this subnet's availability zone: `deploy_cn.py` reads the zone and creates the host state stack there (§12.2) |
| `PrivateSubnetIds` | exactly two private subnets of that VPC, in two availability zones, comma separated: where the gateway policy interceptor function runs. The host's role may attach a function to these two and to no other (§14.1) |
| `S3PrefixListId` | the AWS-managed prefix list of S3 in the region (`aws ec2 describe-prefix-lists`, the one named `com.amazonaws.<region>.s3`) |

`scripts/deploy_cn.py` takes the four from the deployment config's `parameters` and refuses
a config without one of them when it reads it; before anything is created it reads the
three subnets back (they exist, they are subnets of `VpcId`, the interceptor's two are in
two zones). The console's load balancer stack (§9) gets the same `VpcId` and
`PublicSubnetId`. What the network itself must be — routes, free addresses, DNS — is
checked where the network is made or accepted (`platform/network`), not here.

The stack's own part of the network is two security groups. The console's admits
`ConsolePort` from `AllowedCidr` (and from `IdentityProviderCidr`). The interceptor's lets
out exactly two things: the policy engine's two ports on the host (7443-7444, a pair of
rules between the two groups) and HTTPS to the S3 prefix list. The private subnets usually
have a route to the Internet, so it is this group, not the route table, that keeps the
function from reaching anything else. Which objects the function may read in S3 is not
decided in the network at all: it is the function role's policy (`s3:GetObject` on
`policy/gateway/*` of the environment's artifacts bucket, under the permissions boundary).

A host stack that owns its network has a VPC of its own (`10.44.0.0/16`, thirteen network
resources). It is told apart by that fact — an `AWS::EC2::VPC` among its resources — and
is moved onto this template once, with its own VPC and subnets as the parameter values:
"A stack that owns its network" in §8.2.

The instance role is always the scoped one of §14, pinned to the stack's region, so a
same-account workspace in another region fails at `validate-access` (the hermetic twin is
`backend/tests/consistency/test_workspace_permissions.py`, which renders this template's
role for a hub region and checks every bootstrap stage's IAM needs for a workspace region —
testing.md §6.10).

Optional parameters, omitted above because their defaults fit the common case:
`HostEipAllocationId` + `HostIpAddress` (the host's own
Elastic IP, handed in from the addresses stack and associated here so the address
survives a stop/start, the in-place update path and a rebuild of the host; COA's entry
is told that address and trusts it, before the host exists. `deploy_cn.py` gives the
pair from the config's `host_address` and creates no host stack without it; empty only
on a host stack that owns its address — see "Elastic IP" in §8.2). `AmiId` is not
optional: `deploy_cn.py` passes it on the create, and an update by hand passes
`AmiId=<running AMI>` — see "AMI pin" next.

**AMI pin — `AmiId` is required and the template has no image lookup.**
`scripts/deploy_cn.py` looks the newest Canonical Ubuntu 24.04
arm64 AMI up **once**, when it first creates the host stack (the public SSM parameter
`/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id`),
records it in the state file (`ami_id`) and passes the literal id; a config may name one
instead (`parameters.AmiId`). The stack therefore carries a fixed image id from its
first minute, and an update that keeps the previous parameter value — which is all
`scripts/host_stack_update.py` ever does (§12.5) — cannot touch the `Instance`. The
parameter is a `String`, not `AWS::EC2::Image::Id`: that type makes CloudFormation
re-check on every update that the image still exists, and a retired image must not
block an unrelated update of a running host.

The template looks no image up because a lookup is a CloudFormation *dynamic reference*,
and dynamic references are re-resolved on **every** stack update: every change set
against the stack would mark the `Instance` `Replacement: Conditional`, and the day
Canonical publishes a newer 24.04 arm64 AMI any unrelated update — an IAM statement —
would **replace the instance**: a new host, with everything on the instance's own disk
gone (`/etc/launchpad`, the checkout). An update made by hand therefore reads the AMI the
instance runs and passes it as `AmiId=<running AMI>` (the operator runs this; nothing on
the host needs it):

```bash
INSTANCE_ID=$(aws cloudformation describe-stacks --stack-name launchpad-cn-ec2-<env> \
  --region cn-northwest-1 --profile cn-northwest-1 \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
aws ec2 describe-instances --instance-ids "$INSTANCE_ID" \
  --region cn-northwest-1 --profile cn-northwest-1 \
  --query 'Reservations[0].Instances[0].ImageId' --output text        # -> ami-…
```

With the running AMI passed, `ImageId` does not differ between the deployed
template and the new one, so the `Instance` does not appear in the change
set. The template's `AllowedPattern` accepts only `ami-` + 8–17 hex digits.
**A change set that shows a `Replacement` on `Instance` must
never be executed** — §8.2 spells out the preview gate; the usual cause is an
update run with a different `AmiId`. Moving an environment
to a newer AMI is a *maintenance* (a new host on the same data, §12.4) — never a
side effect of another change.

**Public origin.** UserData writes
`LAUNCHPAD_PUBLIC_BASE_URL=<scheme>://<public-ipv4>:<ConsolePort>` into
`/etc/launchpad/env` — scheme `https` for `TlsMode=selfsigned`, `http` for
`none`; the public IPv4 read over IMDSv2 — i.e. exactly the `ConsoleUrl`
output. The backend derives the Identity 3LO (as-user OAuth) return URL from it
(`{public_base_url}/auth/return`). **A custom
hostname must override it:** if the console is fronted by a DNS name, a reverse
proxy or an ICP-filed domain, the template cannot know that origin — edit the
`LAUNCHPAD_PUBLIC_BASE_URL=` line in `/etc/launchpad/env` (root, mode 0600) to
`https://<hostname>[:<port>]`, `sudo systemctl restart launchpad-backend`, and
register the same `/auth/return` URL with every OAuth2 provider used by as-user
tools. **If the public IP changes** — the first boot ran on the auto-assigned address
and the Elastic IP is associated only once it has ended, or the host is moved onto
another Elastic IP (§8.2 "Elastic IP") — the file keeps the
boot-time address until `scripts/host-update.sh` runs: its step 12b (§8.1) re-reads
IMDSv2 `public-ipv4` (which reports the associated Elastic IP) and rewrites the
line when its host part is an IPv4 literal that differs; a hostname set by hand is
never touched. The `PublicIp` / `ConsoleUrl` stack outputs show the Elastic IP.

(`CodeBucket`, `GitCommit` and `EnvName` have no default: where the code comes from,
which version and which environment a host runs are always explicit. `GitCommit` is a
full commit id, and the bundle in `CodeBucket` is named after it (§1). The host checks
out only the repository's `launchpad/` subdirectory. The template has no model-key parameter: the host reaches every model
through the model gateway registered in the console, and `scripts/deploy_cn.py` refuses a
configuration that names a key that is no longer a parameter. `TlsMode=selfsigned` is the template default: the session cookie is
*always* `Secure` in production — `routers/auth.py::cookie_secure()` is
`auth_cookie_secure OR run_mode=="prod"`, and this template always sets
`run_mode=prod` — so a `Secure` cookie is simply never sent back over plain
HTTP, meaning sign-in **cannot work** against a direct `http://<public-ip>`
visit regardless of `TlsMode`. With `selfsigned`, the console is
`https://<public-ip>:<ConsolePort>`; the browser must be told to trust the self-signed
certificate once. If you must use `TlsMode=none`, the only way to actually
sign in is through an SSM port-forward to `localhost` — browsers treat
`http://localhost` as a secure context and still send `Secure` cookies there:
`aws ssm start-session --target <instance-id> --region cn-northwest-1
--profile cn-northwest-1 --document-name AWS-StartPortForwardingSession
--parameters portNumber=<ConsolePort>,localPortNumber=8080` (default ConsolePort is 8443), then open
`http://localhost:8080`. **Never** visit the plain `http://<public-ip>`
`ConsoleUrl` directly under `TlsMode=none` — login will silently fail there.)

Watch it come up:

```bash
aws cloudformation describe-stack-events --stack-name launchpad-cn-ec2-<env> \
  --region cn-northwest-1 --profile cn-northwest-1 --max-items 10
```

Expect `CREATE_COMPLETE` within the template's `PT60M` signal timeout (a cold environment takes ~35–40 min, dominated by the OpenSearch domain) — the
instance's first boot checks the CDK bootstrap stack (§2), runs `make bootstrap` and builds the
frontend before signaling success, so the stack genuinely isn't done until the
console answers `/api/health`. If it signals `FAILURE` instead, the bootstrap
already dumped `journalctl -u launchpad-backend --no-pager -n 60` to
`/var/log/launchpad-bootstrap.log` before failing — fetch it over SSM (Step 4
shows how) rather than guessing; with `--disable-rollback` the instance is
still there to inspect.

**Two-stage first boot.** EC2 caps instance user data at
16,384 bytes (`User data is limited to 16384 bytes`), which the whole
bootstrap exceeds, so the first boot is split:

| stage | where it lives | what it does |
|---|---|---|
| **stub** | the template's `Instance.Properties.UserData` (`Fn::Sub`, 3.9 KB rendered with the defaults, 5.7 KB worst case) | `apt` the minimum (`git`, `curl`, `python3-pip`) + `awscli` from `PipIndexUrl`; export the region; arm an `EXIT` trap that signals `FAILURE` to the stack on *any* failure; write `/etc/launchpad/bootstrap.env`; copy the bundle of `GitCommit` from `CodeBucket` and compare it with its checksum; fetch from it and check the commit out (sparse, below) into `/home/ubuntu/launchpad-coa-cn` as `ubuntu`, with `/home/ubuntu/launchpad` a symlink to its `launchpad/`; `exec bash /home/ubuntu/launchpad/infra/ec2/bootstrap-host.sh` |
| **body** | `infra/ec2/bootstrap-host.sh` **in the repo**, run from the fresh checkout | everything after the checkout: the rest of the toolchain (nginx, node, uv from the PyPI mirror, cdk), the secrets → `/etc/launchpad/env` (0600), `uv sync`/`npm install`/the CDK bootstrap check/`make bootstrap`/`npm run build` as `ubuntu` via `runuser -m`, the systemd unit, nginx, the `/api/health` wait, `signal-resource SUCCESS`/`FAILURE` |

`/etc/launchpad/bootstrap.env` (root, 0600) is the contract between the two: one
`LAUNCHPAD_BOOT_<NAME>=<value>` line per template parameter / pseudo parameter the
body needs — `REGION`, `STACK_NAME`, `SIGNAL_RESOURCE` (`Instance`), `ENV_NAME`,
`TLS` (`true|false`), `CONSOLE_PORT`, `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`,
`CODEBUILD_PIP_INDEX_URL`, `CODEBUILD_PIP_FALLBACK_INDEX_URL`, `NPM_REGISTRY`,
`CONSOLE_PASSWORD_PARAMETER`. It carries **no secret
values**: the last one is the SSM parameter *name*; the body reads the value
with the instance role. The body declares the keys it
requires at its top (`: "${LAUNCHPAD_BOOT_…:?}"`) and
`infra/tests/test_ec2_template.py` asserts the stub writes exactly that set, that
the worst-case rendered stub stays under the limit with margin, and that the body
is shellcheck-clean with no `${Param}` token left in it.

**What the host checks out, and how.** The stub copies
`s3://<CodeBucket>/bundles/<GitCommit>.bundle` and its `.sha256` with the instance role
and compares the digest. A missing object or another digest stops the stub, which signals
`FAILURE`, before a repository exists. It then makes an empty repository in
`/home/ubuntu/launchpad-coa-cn`, sets the sparse rules, fetches the commit from the bundle
file and checks it out detached. The copy stays inside the region and takes seconds, so
the first boot has no retry loop and no time budget for the code.

* The bundle carries the whole history of the commit. The repository on the host is
  complete and has no remote, so nothing later asks a git server for an object it lacks.
* The sparse rules decide what is written to disk: `launchpad/` without
  `launchpad/docs` and `launchpad/tests` (the Playwright e2e suite, never
  run on the host), and one file of the repository root, `VERSION`, the product version
  the backend reads at import (`app/core/version.py`).
  Nothing on the host reads the excluded trees at runtime or during `make bootstrap` /
  `host-update.sh --verify` (`backend/tests/test_docs_tracked_links.py` skips when
  `docs/` is absent).
* `scripts/host-update.sh` never re-applies the sparse set, so the host's checkout keeps
  the shape the stub gave it.

Where to look when a cold start fails:

* **Before the checkout (stub)** — the stack goes `CREATE_FAILED` quickly with a
  `FAILURE` signal (the trap covers the explicit `exit 1` paths too).
  `/var/log/launchpad-bootstrap.log`
  ends inside the stub: `apt`/pip output, `could not copy s3://…/bundles/<commit>.bundle:
  send the bundle first` (it was never sent, or was removed after `deploy_cn.py plan`),
  `the bundle has SHA-256 …, the checksum sent with it says …`, a git error (the bundle
  under that key does not carry the commit), or
  `/home/ubuntu/launchpad/infra/ec2/bootstrap-host.sh missing: <commit> has no launchpad/
  host bootstrap`. The last one means the commit has no `infra/ec2/bootstrap-host.sh`:
  deploy a release that carries it. If the log
  is empty or the stack timed out instead, the stub died before `awscli` existed
  (no network to the apt/PyPI mirrors) — the EC2 console output shows the
  cloud-init error.
* **After the checkout (body)** — same log, now past `exec bash …/bootstrap-host.sh`;
  the body's sections are the ones documented above (toolchain, secrets,
  `make bootstrap`, nginx, health). The checkout is on disk, so after fixing the
  cause you can re-run the body by hand for diagnosis —
  `sudo bash /home/ubuntu/launchpad/infra/ec2/bootstrap-host.sh` appends to the
  same log and re-reads `/etc/launchpad/bootstrap.env`; note it ends with a
  `signal-resource` call, which CloudFormation rejects once the stack has left
  `CREATE_IN_PROGRESS` (harmless, logged).

### 3.1 Several environments in one account (`EnvName`)

Every CloudFormation stack and most physical resource names of a Launchpad
environment are fixed (the base and memory stacks, the shared execution role, the
gateway, the ECR repository, the SQS queue, this template's ops role, ...). With
`EnvName=t1` **every** fixed name gets `-t1` appended at its END, in all three
layers, so several complete environments fit in one account and region: a second
one can be created while the first is still being inspected or torn down.

| Layer | How the suffix is set | Examples with `t1` |
|---|---|---|
| EC2 template (this stack) | parameter `EnvName=t1` | ops role `launchpad-cn-ops-cn-northwest-1-t1`; the instance's and the interceptor security group's `Name` tags |
| CDK app (what the host deploys) | `-c env_name=t1`, written by UserData into `LAUNCHPAD_CDK_CONTEXT=env_name=t1` | stacks `launchpad-base-t1`, `launchpad-memory-t1`, `launchpad-memory-domain-t1`; `launchpad-agent-execution-role-cn-northwest-1-t1`, `launchpad-agents-t1`, `launchpad-memory-extract-cn-northwest-1-t1`; OpenSearch indices `launchpad-t1-memory` / `-jobs` / `-kb-docs` / `-kb-<id>` on the domain `lp-memory-cn-northwest-1-t1` |
| Backend + scripts | `LAUNCHPAD_ENV_NAME=t1` (UserData writes it to `/etc/launchpad/env`; `Settings.env_name`) | `launchpad-gw-t1`, `launchpad-agent-builder-t1`, per-agent roles `launchpad-agent-<name>-<id8>-t1` |

Rules:

* **There is no default.** `EnvName` has no default value and an empty one is
  refused — the unsuffixed names are never an environment's
  (`infra/tests/test_naming.py`, `scripts/tests/test_env_guard.py`).
* **Allowed values: `^[a-z][a-z0-9]{0,2}$`** (1–3 lowercase letters/digits, the first a letter: a name of digits only would end like a region does, and `*-1` would match every unsuffixed name that ends in `…-cn-northwest-1`),
  validated identically by the template's `AllowedPattern`, the CDK context and
  `Settings.env_name`, so a bad value is refused before anything is created.
  The three-character cap comes from the environment's own domain name
  (`lp-memory-cn-northwest-1-` is 25 of the 28 allowed). **`kb` is reserved**: an
  environment's indices are `launchpad-<EnvName>-…`, and `launchpad-kb-…` is the
  unsuffixed per-KB index pattern — refused by the template rule
  `EnvNameIsNotReserved`, the CDK context and `Settings.env_name` alike. `default`
  is refused as a reserved name.
* **One OpenSearch domain per environment.** `cdk deploy --all` creates
  `launchpad-base-<env>`, `launchpad-memory-domain-<env>` and
  `launchpad-memory-<env>`; the ~16-minute domain creation is part of every
  environment's cold start (≈ 27 min). Inside the domain the environment owns the
  indices `launchpad-<env>-memory` / `-jobs` and a FGAC role
  `launchpad_memory_rw_<env>` whose index permissions cover exactly that
  prefix — `backend/tests/test_index_naming.py` proves no environment's role
  matches another's indices. Generated agents and the extractor Lambda learn
  the prefix from `LAUNCHPAD_ENV_NAME`. That role is the hub's and the extraction
  function's; an agent with memory has a read-only role of its own there,
  `launchpad_memory_agent_<env>_<agent id>` (`memory-backend.md`, "What an agent's role
  may do with memory").
* **The IAM patterns end in the name.** The ops role's resource patterns carry the
  suffix at their end (`repository/launchpad-*-<EnvName>`,
  `project/launchpad-*-<EnvName>`, `launchpad-memory-extract-*-<EnvName>`; roles by
  name and permissions boundary, §14.1), so they cover this environment's resources
  and no other's (asserted in `infra/tests/test_ec2_template.py`).
* **One `EnvName` per environment, everywhere.** `scripts/bootstrap.py`
  appends `--context env_name=<Settings.env_name>` to `cdk deploy` itself and
  refuses a `LAUNCHPAD_CDK_CONTEXT` that names a different `env_name`, so the
  backend can never bootstrap against another environment's stacks. When you
  run the scripts by hand (not via this template), export
  `LAUNCHPAD_ENV_NAME=t1` first — that single variable drives both.
* **The boot-path SSM secret is a name you pass in.** `ConsolePasswordParameter` (§1)
  is not derived from `EnvName`. Give every environment its own and pick distinct
  `--stack-name`s for the two EC2 stacks.
* **Never shared: model credentials.** Every Identity API-key provider and SSM key
  parameter of a model provider carries the environment name
  (`launchpad-<provider>-<EnvName>`, `launchpad-<provider>-<EnvName>-api-key`).
  Bootstrap re-registers providers on every run and the console overwrites and deletes
  provider keys, so a shared name would be every environment's key at once
  (`backend/app/core/model_credential_names.py`; an empty `EnvName` is refused). The ops
  role may write and delete only `parameter/launchpad-*-${EnvName}-api-key`, and
  `teardown.py` removes this environment's providers and console-written parameters.
* **Shared on purpose:** the `CDKToolkit` bootstrap stack and
  Transaction Search (account/region-wide observability).
* **Teardown is per environment** (§7): run `teardown.py --env <EnvName>` with the
  same `LAUNCHPAD_ENV_NAME`; it discovers only `launchpad-*-<EnvName>` stacks,
  gateways and providers, and only per-agent roles tagged `launchpad:env=<EnvName>`
  (untagged roles are not this environment's and are left alone).

An environment named `t1` is the §3 command with `EnvName=t1` and
`--stack-name launchpad-cn-ec2-t1`.

## 4. First login

```bash
INSTANCE_ID="$(aws cloudformation describe-stacks --stack-name launchpad-cn-ec2-<env> \
  --region cn-northwest-1 --profile cn-northwest-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`InstanceId`].OutputValue' --output text)"
aws ssm start-session --target "$INSTANCE_ID" --region cn-northwest-1 --profile cn-northwest-1
```

Inside that session (shell access with no inbound port at all —
`SessionManagerCommand` output repeats this same command):

```bash
sudo tail -n 100 /var/log/launchpad-bootstrap.log
systemctl status launchpad-backend nginx   # no separate frontend unit — nginx
                                            # serves frontend/dist statically
curl -s localhost:8000/api/health
curl -s localhost:8000/api/capabilities    # expect the ten kept features
```

The username/password are already live — the first boot wrote `LAUNCHPAD_AUTH_
USERNAME=local-admin` and `LAUNCHPAD_AUTH_PASSWORD=<the SSM value from Step 1>`
into `/etc/launchpad/env` before `launchpad-backend` ever started (§0/§1
above), so sign-in works on first boot without any post-boot step. From a
machine inside `AllowedCidr`, open the `ConsoleUrl` stack output (`https://
<public-ip>` under the recommended `TlsMode=selfsigned`) and sign in with
`local-admin` (the built-in administrator) / the password you stored in the environment's
console password parameter.

**Rotating the password later** is `scripts/rotate-admin-password.sh` (§12.6): there
is no CloudFormation update path for a value that lives only in `/etc/launchpad/env`.

## 5. Verification commands

```bash
# idempotence: a second bootstrap run must report everything already reused —
# same command `make bootstrap` runs, executed the same way inside the SSM
# session as root (via sudo) from /home/ubuntu/launchpad:
sudo -u ubuntu bash -lc 'cd /home/ubuntu/launchpad/backend && uv run python ../scripts/bootstrap.py'
# -> the "══ bootstrap summary ══" table's "gateway state" / "target <name>"
#    rows must all say "reused", never "created"
#    (scripts/bootstrap.py:main — the words it actually prints; "transaction
#    search" instead reports "enabled" or a status string, not reused/created)

# private-access checks
aws s3api get-public-access-block --bucket "launchpad-artifacts-${ACCOUNT_ID}-cn-northwest-1-<env>" \
  --region cn-northwest-1 --profile cn-northwest-1
# expect all four BlockPublic* fields true

# OpenSearch access policy (the domain name is in memory-backend.md, or
# `aws opensearch list-domain-names` shows it)
aws opensearch describe-domain --domain-name <memory-domain-name> \
  --region cn-northwest-1 --profile cn-northwest-1 --query 'DomainStatus.AccessPolicies'
# expect scoped to the execution/control-plane roles only, no "*" principal
```

## 6. (Optional) Mirror the base image into ECR

Run from the repository root, on any machine with `docker` and the
`cn-northwest-1` profile (not necessarily the EC2 host itself):

```bash
AWS_REGION=cn-northwest-1 AWS_PROFILE=cn-northwest-1 bash scripts/mirror_base_images.sh
# then re-deploy launchpad-base-<env> (host-update.sh --with-cdk) with -c base_image_mirror_enabled=true
```

### 6.1 PyPI mirrors — the host index and the optional secondary one

Every Python install that runs **on the host** reads the same primary index: the host's
`uv sync`/`pip` (`/etc/launchpad/env`: `PIP_INDEX_URL`, `UV_INDEX_URL`,
`UV_DEFAULT_INDEX`) and the zip-runtime resolve (`uv pip compile` →
`Settings.pip_index_url`). The default is **`https://pypi.tuna.tsinghua.edu.cn/simple`**
in both places that set it (`Settings.pip_index_url`, EC2 parameter `PipIndexUrl`).
Installs that run **inside CodeBuild** — the agent image builder — read a *different*
index: the build mirror of §6.2.

How the public mirrors behave from cn-northwest-1:

| mirror | `uv` (PEP 658 metadata) | from CodeBuild's NAT egress | verdict |
|---|---|---|---|
| `https://pypi.tuna.tsinghua.edu.cn/simple` | complete | immediate **4xx** | host default; **never** for CodeBuild |
| `https://mirrors.aliyun.com/pypi/simple` | advertises `.metadata` files it does **not** serve (404) → `uv sync` / `uv pip` hard-fail | — | **never** use with uv (pip tolerates it) |
| `https://mirrors.ustc.edu.cn/pypi/simple` | redirects files to tuna | — | same single point of failure as tuna |
| `https://mirror.nju.edu.cn/pypi/web/simple` | complete (its metadata hops to files.pythonhosted.org) | — | **CodeBuild default**; recommended host secondary |
| `https://mirrors.cloud.tencent.com/pypi/simple` | pip + uv clean | — | **CodeBuild fallback** |

The optional **secondary index** is empty by default and is set in one place per layer:

| layer | knob | effect |
|---|---|---|
| backend / host | `LAUNCHPAD_PIP_EXTRA_INDEX_URL` (→ `Settings.pip_extra_index_url`) | the zip resolve and the workspace CodeBuild project get `UV_INDEX` + `PIP_EXTRA_INDEX_URL` |
| CDK (`launchpad-base`) | `-c pip_extra_index_url=https://mirror.nju.edu.cn/pypi/web/simple` (or in `LAUNCHPAD_CDK_CONTEXT`) | the shared CodeBuild project env |
| EC2 template | parameter `PipExtraIndexUrl` | written to `/etc/launchpad/env` as `PIP_EXTRA_INDEX_URL`, `UV_INDEX` and `LAUNCHPAD_PIP_EXTRA_INDEX_URL` (only when non-empty) |

It is an *additional* index: uv/pip still resolve from the primary first, so a healthy
primary is unaffected and an outage degrades to the secondary instead of failing the
deploy. Pick only a uv-complete mirror for it (NJU; not Aliyun). When a resolve does
fail, the `package` stage appends the resolver's own words to its summary
(`… (resolver output: … certificate has expired …)`), so a TLS or index fault is
readable in the job log instead of hiding behind "no matching distribution".

### 6.2 Host mirror vs build mirror — CodeBuild resolves from NJU

tuna answers the CodeBuild (NAT) egress class with an immediate 4xx while the EC2 hosts
get 200 from the same URL: inside CodeBuild a
`pip install … --index-url https://pypi.tuna.tsinghua.edu.cn/simple` fails 0.2 s after
"Looking in indexes", with `No matching distribution found` and **no retry or TLS line**.
Every install that runs inside CodeBuild is affected: the worker image, and BYOC
container builds, whose uv-based Dockerfiles take `--build-arg PIP_INDEX_URL` from the
CodeBuild project env. The build mirror is therefore its **own knob**, and the host keeps
tuna:

| layer | host mirror (host-side `uv`/`pip`, zip resolve) | build mirror (CodeBuild projects) |
|---|---|---|
| backend | `Settings.pip_index_url` (tuna) | `Settings.codebuild_pip_index_url` (NJU) + `codebuild_pip_fallback_index_url` (Tencent) — `LAUNCHPAD_CODEBUILD_PIP_INDEX_URL` / `LAUNCHPAD_CODEBUILD_PIP_FALLBACK_INDEX_URL` |
| CDK (`launchpad-base`) | — (the stack has no host-side install) | `-c codebuild_pip_index_url=… -c codebuild_pip_fallback_index_url=…`; the project env gets `PIP_INDEX_URL` / `UV_INDEX_URL` / `UV_DEFAULT_INDEX` from the first and `PIP_FALLBACK_INDEX_URL` from the second |
| workspace bootstrap (spoke project) | — | the same five variables from the two settings |
| EC2 template | `PipIndexUrl` → `PIP_INDEX_URL` / `UV_INDEX_URL` / `UV_DEFAULT_INDEX` in `/etc/launchpad/env` | `CodeBuildPipIndexUrl` / `CodeBuildPipFallbackIndexUrl` → the two `LAUNCHPAD_CODEBUILD_*` lines **and** `codebuild_pip_index_url=…,codebuild_pip_fallback_index_url=…` appended to `LAUNCHPAD_CDK_CONTEXT`, so the hub project the host deploys with `cdk deploy` gets the same pair (`scripts/bootstrap.py` and `scripts/host-update.sh` split that variable on commas) |

Picking a build mirror: it must be uv-complete (NJU is; Aliyun is not — §6.1), and the
first CodeBuild run against it *is* the egress probe — read the pre-flight line in the
build log. To move the build mirror on a running environment, set the two
`LAUNCHPAD_CODEBUILD_*` lines in `/etc/launchpad/env` (spoke projects on
the next bootstrap) and re-deploy `launchpad-base` with the two `-c` context values
(hub project); the host's own `PIP_INDEX_URL` stays untouched.

## 7. Teardown (reverse order)

`scripts/teardown.py` has no `--profile` flag — it builds boto3 clients via
the default session, so export `AWS_PROFILE` instead. The environment is named
twice and the two must agree; with either missing, or a reserved name, the script
exits with status 2 before it lists anything:

```bash
export AWS_PROFILE=cn-northwest-1
export LAUNCHPAD_ENV_NAME=<env>
export LAUNCHPAD_EC2_STACK_NAME=launchpad-cn-ec2-<env>     # must end in -<env>
cd backend
# the console NLB stack first (§9.3); a dry run unless --yes is given
uv run python ../scripts/delete_console_nlb.py --env <env> --stack-name launchpad-cn-console-nlb-<env>
uv run python ../scripts/teardown.py --env <env> --dry-run --region cn-northwest-1
# review the ec2-stack target appears BEFORE cdk-stack, then:
uv run python ../scripts/teardown.py --env <env> --yes --region cn-northwest-1
cd ..
```

Order (reverse of creation): gateway targets → gateway → credential provider →
evaluation worker runtime → policy interceptor (function, role, log group) →
code-evaluator functions → per-agent roles → model credentials and Connections →
(wait for the interceptor's network interfaces) → EC2 stack → `launchpad-memory-<env>`
(waited) → `launchpad-base-<env>` →
`launchpad-memory-domain-<env>` (the environment's own domain, last, waited — domain
deletion takes ~10 min). A stack name without the `-<env>` suffix is no environment's
(rule 2 at the top of this document). The deletion step itself refuses the five such
names: `launchpad-cn-ec2`, `launchpad-cn-console-nlb`, `launchpad-base`,
`launchpad-memory` and `launchpad-memory-domain`.

The stacks retain no IAM role
and change no account-wide setting — the base stack ships no REST API, hence no
`AWS::ApiGateway::Account` and no API Gateway CloudWatch role — so there is no role-shaped
residue to remove.

`teardown.py` does not delete the console password parameter from
Step 1 (it has no record of its name), and it never touches the `CDKToolkit`
bootstrap stack (shared by everything that deploys with CDK in the account and
region — §2). The environment's model key parameters (`launchpad-*-<env>-api-key`
written by the console) are removed by the script; one created by hand is listed as
kept. If this is a final teardown, delete **this environment's** parameter by the
name its deployment config used:

```bash
aws ssm delete-parameter --name "<console password parameter>" \
  --region cn-northwest-1 --profile cn-northwest-1
```

A parameter whose name carries no environment suffix, such as
`launchpad-console-password`, is no environment's (rule 4 at the top of this document).
Never delete it.
Leave `CDKToolkit` in place.

## 8. Updating an existing environment

A running environment takes changes by two different paths. **Code** (`backend/`,
`frontend/`, `scripts/`, the CDK app under `infra/stacks/` + `infra/app.py`) is
pulled and applied on the host in place — §8.1; the CDK-owned part of it (the app and
the Lambda asset directories it packages) is applied only when that run is given
`--with-cdk`, and the script says so when it is not (§8.1 "CDK-owned
paths and --with-cdk"). **The EC2 template**
(`infra/ec2/launchpad-cn-ec2.yaml`: the ops role's IAM, UserData, security-group
rules) can only be applied with a CloudFormation stack update from outside the host,
and some of those updates restart the instance — §8.2. The memory admin role the
CDK step depends on is §8.3.

### 8.1 Code-only path — `scripts/host-update.sh`

Run it on the host, inside the SSM session, as root — root is used only for `systemctl` /
`journalctl` and to read `/etc/launchpad/env`; every step that writes under the checkout
(`uv sync`, `npm`, the bootstrap, `cdk`, `make verify`) runs as the checkout owner through
`as_owner_env` (`runuser -m`, the sourced environment travels), exactly as the stack's own
UserData ran the first `make bootstrap`; git runs as the owner too. The code
comes from a bundle in the environment's artifact bucket (§1), named on every invocation,
because a host has no git remote.

```bash
cd /home/ubuntu/launchpad
U=(sudo scripts/host-update.sh --ref <tag> --bundle s3://<CodeBucket>/bundles/<commit>.bundle)
"${U[@]}"                    # code + deps + build + bootstrap --skip-cdk + nginx site + restart + health
"${U[@]}" --with-cdk         # ...and apply pulled CDK-owned changes (CDK app + Lambda assets) with an explicit `cdk deploy --all`
"${U[@]}" --verify           # run `make verify` before the restart
"${U[@]}" --dry-run          # print the plan (no root needed; the bundle is not copied)
"${U[@]}" --fix-ownership    # once, on a host that holds root-owned files under the checkout
"${U[@]}" --interrupt-jobs   # update and restart although a deploy or repair is in flight (steps 1 and 13)
"${U[@]}" --engine-artifact s3://<artifacts-bucket>/policy-engine/<commit>/launchpad-policy-engine-<version>-aarch64.tar.gz \
     --engine-sha256 <hex>   # a release written for a newer policy engine: install it before the interceptor is republished (step 9a)
```

`--bundle` takes the `s3://` address the instance role can read, or a file already on the
host; either way the checksum is read from `<bundle>.sha256` beside it and compared before
git reads the bundle. `--ref` is a tag or a full commit id the bundle carries (`--branch
<name>` instead, for a bundle made from a branch).

**A host stack that has no `CodeBucket` parameter.** Its role has no statement for the
artifact bucket, so step 4 cannot copy the bundle. Before the host's first update from a
bundle, give the role that read through one inline policy, which changes nothing else and
needs no restart:

```bash
aws iam put-role-policy --role-name <the host stack's output OpsRoleName> --policy-name code-bundles \
  --policy-document '{"Version":"2012-10-17","Statement":[{"Sid":"CodeBundles","Effect":"Allow",
    "Action":"s3:GetObject","Resource":"arn:aws-cn:s3:::<CodeBucket>/bundles/*"}]}'
```

After that update, apply this checkout's template to the stack and name the two
parameters it lacks: `host_stack_update.py apply … --stack host --current-template --set
CodeBucket=<bucket> --set GitCommit=<the commit the host is on> --allow-instance-change`.
The stack's `UserData` differs from the template's, so the host is stopped and started
once (§8.2, "the restart"). The role then reads the bundles by the template's own
statement. Remove the inline policy (`delete-role-policy`).

The sequence, and what each step guards against:

| # | step | note |
|---|---|---|
| 1 | preflight: root, the checkout, `uv`, `/etc/launchpad/env`; then the ledger is asked for **jobs in flight** — `queued` or `running` rows of `deploy_agent` (a deploy or a repair, a system preset's automatic repair included), `bootstrap_workspace`, `uninstall_system_agent` | the restart of step 13 kills the backend under such a job. One in flight stops the update here, before anything changed, with the job named (type, status, agent, id, since when): wait for it and run the command again. `--interrupt-jobs` goes on regardless; `--no-restart` is not asked. A restart that lands in the middle of an automatic eval-worker repair leaves the preset `failed` until an administrator repairs it. Only these three types — each is resumed at every backend start, so a row of them is a job that is really there, never a leftover that would block every later update; the short cleanup jobs (`log_group_settle`, `kb_cleanup`) re-run from recorded checkpoints and are not waited for. A ledger that cannot be asked is not "no jobs": the update stops too. Last, one read of the host state stack's outputs (`RoleBoundaryArn`): the release makes a role only under the environment's permissions boundary, and on a state stack without it the update stops here, with what to run first (§14.4) |
| (2) | the script numbers no step 2 | nothing copies the ledger, here or anywhere (§12.3): step 10 migrates it in place and no step takes that back. The ledger is the only state the host owns, and it grows: `chat_turn_events` keeps every frame of every console chat turn (the `delta` rows duplicate the `ChatMessage` text, roughly 2× the transcript) and nothing prunes it — watch the data volume (`data/` is on it, §12) |
| 3 | `git checkout -- backend/uv.lock infra/uv.lock` | A host-side `uv sync`, or a `uv run` *without* `--frozen` (the unit's `ExecStart=uv run uvicorn`, an operator's `uv run`), rewrites the committed locks: a different `uv` writes a different lock revision, and a re-lock records the index it resolved against — the env file's CN mirror (`UV_DEFAULT_INDEX`) instead of the committed `pypi.org` — so the `source = { registry = … }` lines change while names, versions and hashes do not. The committed locks are the only locks a host may run, so this step discards such a rewrite. Any *other* local change aborts the update — it is never discarded. Steps 9 / 10 and step 12c run everything frozen. |
| 4 | copy the bundle named by `--bundle` and its `.sha256` (`aws s3 cp`, or a file on the host), compare the digest, then `git fetch <bundle> <what>` as the owner: the tag (`refs/tags/<tag>:refs/tags/<tag>`), the commit, or the branch into `origin/<branch>` | a missing bundle, another digest or a bundle that does not carry what `--ref` names stops the update here, with nothing changed. A tag the bundle has on another commit than the host knows it by is refused by git, never followed. The copy is inside the region (63 MB in seconds) |
| 5 | `git checkout --detach <commit>` with `--ref` (`git merge --ff-only origin/<branch>` with `--branch`), then `git diff --name-only --no-renames <old> <new> -- <CDK_PATHS>` | never a merge commit on a host. The diff restricted to the CDK-owned paths decides what step 9 and the summary say; without `--with-cdk` a non-empty result prints the multi-line `WARNING: CDK-owned files changed in <old>..<new> but --with-cdk was not given — these are NOT applied: …` on stdout **and** stderr — never an abort. A `--dry-run` plans against the fetched `origin/<branch>` tip (when it is a fast-forward of HEAD) so it reports the same set. |
| 6 | `scripts/uv_lock_fresh.py <project>`, then `uv sync --frozen` in `backend/` and `infra/`; `npm ci` when `package-lock.json` changed | `--frozen` installs exactly the committed lock and never rewrites it. The locks are universal (`uv lock --check` is clean on x86_64 with uv 0.9.10; the resolution markers are platform-independent), so the arm64 host needs no lock of its own. `--frozen` also never *checks* the lock: a `pyproject.toml` whose dependencies changed without `uv lock` would install the old set silently. `uv lock --check` / `--locked` cannot stand in on a host — they resolve against the env's mirror index and report every committed lock as stale — so the step first compares the project's own requirements recorded in the lock (`[package.metadata] requires-dist` / `requires-dev`, `requires-python`) with `pyproject.toml` (stdlib only, no index, no network) and aborts on a difference: run `uv lock` on a dev machine, commit, update again (never `uv lock` on a host). |
| 7 | `npm run build` whenever `frontend/dist/.launchpad-build` is missing, names an unknown commit, or `frontend/` differs between that commit and HEAD (`--full` forces 6+7) | Every build writes the commit it was built from into `dist/.launchpad-build`. The decision compares that commit's `frontend/` tree with HEAD, not the range this run fast-forwards: a backend-only range keeps `dist/`, and a `dist/` built from an older commit is rebuilt, so the restart never serves a stale UI. It is printed either way (`rebuilding frontend/dist: …` / `frontend/dist built from <sha> … — keeping dist/`), also under `--dry-run`. nginx serves `frontend/dist` in place. |
| 7b | write `data/build-info.json` `{sha, built_at, branch, dist_built_from}` (as the owner, every run) | `GET /api/health` serves it as `build{sha, short, built_at, source: "file"}` (`backend/app/services/build_info.py`; falls back to `LAUNCHPAD_BUILD_SHA` in the env, then to the dist stamp's sha + mtime, else nulls) — **as the backend read it when it started**: an update that ends without restarting the backend rewrites this file all the same, and the running process keeps answering with the commit it was started on, so the console never claims code the process does not run and the V2 console shows `Build <short>` — a demo's `recorded_version` is verified off the console, no ssh. `sha` is HEAD after the fast-forward (what the restarted backend runs); `dist_built_from` is the commit `dist/` was built from (= `sha` after a rebuild, the stamp's commit when `dist/` was kept). health also serves `build.dist_sha` (the dist stamp, else `dist_built_from`); `vite build` compiles the checkout HEAD (or `LAUNCHPAD_BUILD_SHA`) into the bundle (`frontend/vite.config.ts` `define`, `src/v2/buildSha.ts`), and an open V2 tab whose bundle sha differs from `dist_sha` shows the non-blocking reload banner (`src/v2/NewVersionBanner.tsx`) — so the stamp must keep naming the commit `dist/` was built from |
| 8 | `make verify` (`--verify`) | with `AWS_REGION` / `AWS_DEFAULT_REGION` / `LAUNCHPAD_REGION` unset |
| 9 | `uv run --frozen cdk deploy --all --require-approval never <context>` (`--with-cdk` only; the precondition below is `uv run --frozen` too) | `make bootstrap` deploys CDK only when a stack is *missing*; a pulled change to `infra/stacks/*` — or to a Lambda asset directory — is otherwise never applied. With the flag the step first prints `cdk: <n> CDK-owned files changed — deploying` or `cdk: no CDK-owned changes — deploy is a no-op` (the deploy still runs: a migration or a drifted/missing stack is applied); without it, `skipped — <n> CDK-owned file(s) changed … NOT applied …; pass --with-cdk`. The context is rebuilt the way `scripts/bootstrap.py` builds it: every `k=v` of `LAUNCHPAD_CDK_CONTEXT` plus `env_name=<LAUNCHPAD_ENV_NAME>`; a conflicting `env_name` is refused. Before the deploy the step runs `scripts/bootstrap.py --check-memory-admin` (as the owner): `memory-admin precondition: ok` / `denied` / `unknown`. `denied` — this host's ops role cannot assume `launchpad-memory-admin-<region>-<env>` (a host role without the `MemoryAdminAssume` statement) — aborts the run with the §8.3 reason before anything is deployed; `unknown` (the caller is not a role, or its policies cannot be read) warns and continues. |
| 9a | policy engine — `engine_plan` (decided in step 5, before the checkout moves) and `policy-engine/packaging/install.sh` | Step 10 republishes the gateway interceptor whenever its source changed, and a new interceptor must not be left talking to the engine of the release before, which does not read what that interceptor sends for a value it cannot carry (`policy-principal-contracts.md` Amendment 15 §10). So the version the installed engine reports (`/opt/launchpad-policy-engine/bin/launchpad-policy-engine version`) is compared with the one the target commit is written for (`policy-engine/crates/lp-policy-engine/Cargo.toml`): equal — nothing to do; the host's **older** — the update stops in step 5, nothing changed, unless `--engine-artifact <s3-uri\|file>` names `launchpad-policy-engine-<that version>-aarch64.tar.gz` with `--engine-sha256 <hex>`; the host's **newer** (a rollback of the code) — it stays and the step says so (an engine serves the interceptor and the hub of an earlier release), unless that release's artifact is named. The artifact is fetched (`aws s3 cp` with the instance role, or a file on the host) and its sha256 checked in step 5 too. Here the checkout's installer runs with the shard count the host already has (`/etc/launchpad-policy-engine/engine.env`) — a rolling restart of the shards — and the installed binary is asked its version again; a failure stops the update before the interceptor is republished or the backend restarted, and, when the installer itself failed, puts the previous binary back on disk (the installer replaces the file before it restarts the shards; left in place, the next run would read the new version off the file and publish the interceptor over shards still running the old engine). When the installer finished and the binary reports another version than asked for, the file stays as installed — it is what the shards run — and the update stops all the same. An **earlier** engine is installed in step 10a instead, after the bootstrap has published the earlier interceptor. Versions are release numbers (`N.N.N`): anything else stops the update in step 5. A host with no engine has nothing to update (`scripts/install_policy_host.sh` is the first install). The operator's part: `make policy-engine-artifact` on a machine with Rust and the ARM64 cross-compiler, `aws s3 cp policy-engine/dist/launchpad-policy-engine-<version>-aarch64.tar.gz s3://<artifacts-bucket>/policy-engine/<commit>/`, and the `.sha256` beside it for the flag. Summary: `· engine: <old> -> <new>` |
| 10 | `uv run --frozen python ../scripts/bootstrap.py --skip-cdk` | idempotent — the summary must read `reused`; it aborts if a stack is missing (then you wanted `--with-cdk`). Stages, in order: `model-credential` → registry id → `memory` → `evaluation` → `gateway` → `observability` → **`policy`** (Cedar engine + the CloudWatch decisions log group `/launchpad/policy/decisions-<env>`, 90-day retention; `policy decisions log  … · reused` on a re-run) → `registry` defaults |
| 11 | ownership check: list anything under `data/`, `config/`, `backend/.venv`, `infra/.venv`, `frontend/dist`, `frontend/node_modules`, `backend/app`, the owner's `~/.cache/uv`, `~/.cache/npm`, `~/.npm` (depth 3) not owned by the checkout owner | A step run as root would leave `backend/.venv`, `frontend/dist` and `backend/app/**/__pycache__` root-owned, and the backend service (`User=ubuntu`) would then fail a repair with `PermissionError`. Steps 6/7/8/9/10 run as the owner (`as_owner_env`), so nothing new can be root-owned; `restore_ownership` (a `chown -R` of a path only when it holds a stray) runs as a safety net after steps 7 and 10, and this step only *asserts* — a leftover is a `WARNING`, never an abort. A host that carries root-owned files under the checkout would make the owner-run steps fail: step 1 refuses with the hint and `--fix-ownership` repairs them once (`chown -R <owner>` of each affected top-level path). Agent packages are built under the checkout's `data/builds/<agent>/` (git-ignored), not `/tmp`. The owner's caches are written by *other* processes while the scan runs (uv/npm stage downloads as `.tmpXXXX` entries that live for seconds), so a `.tmp*` entry younger than 60 s is not a stray and every candidate is `stat`ed once more before it counts — one that vanished is never reported; a real root-owned file (any name, or an old `.tmp*`) still is. `LAUNCHPAD_OWNER_HOME=<dir>` overrides the owner's passwd home for this scan (and `--fix-ownership`) — a test/ops knob: the hermetic dry-run tests point it at a scratch directory so they never read the live home; an operator can point it at the real home of a service user whose passwd entry says `/nonexistent`. |
| 12 | nginx site refresh — `refresh_nginx_site` from `infra/ec2/nginx-site.sh`: render `/etc/nginx/sites-available/launchpad` (TLS and port read from the live site's `listen` line, dist root = this checkout's `frontend/dist`, backend port 8000), and **only when the rendered file differs**: `nginx -t` on the *current* config, `install` the previous file as `launchpad.prev`, `install` the rendering, `nginx -t`, `systemctl reload nginx`. **This step never aborts the update**: if the current config already fails `nginx -t` it prints `WARNING: nginx config already failing before our change — site refresh skipped` and continues; if the rendering fails `nginx -t` it restores `launchpad.prev`, prints `WARNING: the rendered nginx site failed nginx -t — restored <site> from <site>.prev (nginx not reloaded; the service restart still runs)` and continues; if an `install` itself fails (read-only `/etc`, ENOSPC) it prints `WARNING: could not write <site> — nginx not reloaded`, or — when the *restore* after a rejected rendering fails — `WARNING: restore of <site> from <site>.prev FAILED — <site> may be invalid; fix before the next nginx reload` (the rejected file is still on disk), and continues; if the reload itself fails (a stopped nginx passes `nginx -t`) it prints `WARNING: nginx reload failed (is nginx running?) — <site> is installed and valid; reload or start nginx by hand` and continues — step 13 restarts the backend in every case | The site rule set lives in one file that `bootstrap-host.sh` renders on first boot and this step re-renders on every update, so a rule change reaches a running host without a rebuild. An unchanged host prints `unchanged — nginx not reloaded` and never touches nginx (not even `nginx -t`); a host whose site differs prints the unified diff it is about to install, also under `--dry-run` (where every root-run command is only printed). The first run on such a host therefore prints the diff, two `nginx -t` results (before and after the install) and one `systemctl reload nginx`. **Why never abort:** steps 5–10 have already fast-forwarded the checkout, rebuilt `dist/` and run the bootstrap by the time step 12 runs; an abort here would skip step 13 and leave the *old* backend serving the *new* dist — exactly the mismatch the update exists to avoid. Skipped with a note when the host has no site file (not an nginx host; `LAUNCHPAD_NGINX_SITE` overrides the path for tests). A checkout without `infra/ec2/nginx-site.sh` is not a release tree: the update stops here and says so. The function is unit-tested with fake `nginx` / `systemctl` / `install` binaries (`infra/tests/test_nginx_site.py`) — unchanged, install + reload, rollback, pre-existing failure, dry run. See "Asset caching" below. |
| 12b | public origin — `refresh_public_base_url`: read the `LAUNCHPAD_PUBLIC_BASE_URL=` line of `/etc/launchpad/env`; when its host part is an IPv4 literal, probe IMDSv2 `public-ipv4` (`--max-time 2`, never fatal) and, if the address differs, rewrite that one line with the same scheme and port (`sed -i`, mode preserved) and print the new `/auth/return` URL to re-register with the as-user OAuth2 providers | The first boot caches `<scheme>://<public-ipv4>:<port>` (§3 "Public origin"), and the address can change afterwards: the Elastic IP is associated only when that boot has ended, and a host can be moved onto another one (§8.2 "Elastic IP"). This step repoints the host; IMDS `public-ipv4` returns the Elastic IP once it is associated, so no separate lookup is needed. Prints `unchanged — … matches IMDS public-ipv4`, `kept — …: host is not an IPv4 literal` (an operator-set DNS name / reverse-proxy origin is never rewritten), or `skipped — …` (no env file, no line — origin set through a systemd drop-in — or no public IPv4 from IMDS). Runs before the restart so the backend comes up with the right 3LO return URL. `LAUNCHPAD_PUBLIC_IP` / `LAUNCHPAD_IMDS_ENDPOINT` override / redirect the probe (test/ops knobs; the hermetic tests never reach `169.254.169.254`). Numbered 12b to keep the `1..14` step labels stable. |
| 12c | uv frozen — `ensure_uv_frozen_env` + `ensure_uv_frozen_unit`: append `UV_FROZEN=1` to `/etc/launchpad/env` once (an existing `UV_FROZEN=<other>` is corrected in place; mode preserved), and rewrite every `ExecStart=… uv run uvicorn` in `/etc/systemd/system/launchpad-backend.service` and its `.service.d/*.conf` drop-ins to `uv run --frozen uvicorn`, then `systemctl daemon-reload` | Without it the service (on every restart) and any operator `uv run` re-lock against the mirror and leave `uv.lock` rewritten in the checkout, which hides a real local edit in `git status`. Prints `unchanged — …` on a host already frozen, `skipped — …` without an env file or without a `uv run uvicorn` ExecStart; runs before the restart so the restarted service is already frozen. `LAUNCHPAD_SYSTEMD_DIR` (default `/etc/systemd/system`) is a test/ops knob. The first-boot path (`infra/ec2/bootstrap-host.sh`) writes neither line: the first host update after boot applies them. |
| 13 | `systemctl daemon-reload`, then `systemctl restart launchpad-backend` | **Skipped only when the backend is known to run the code on disk, on the configuration on disk.** The repository's commit id also moves when only `coa/` changed; such an update moves no Launchpad code (step 5 compares the Launchpad subtree of both commits, `git rev-parse <commit>:launchpad`) and does not restart — provided `data/backend-tree` names that subtree **and** what a backend reads once, when it starts, is what this one was restarted with: `/etc/launchpad/env`, `config/launchpad.yaml`, the unit `launchpad-backend.service` and its drop-ins in `/etc/systemd/system`. Steps 9–12c rewrite those "before the restart" — the bootstrap the config (10), a new public address the env file (12b), the unit (12c) — and somebody may have edited one since the last update; the same code on other values is not the backend that is running, so any difference restarts, also in an update that only changed COA. The files are compared twice: in step 5, before this run rewrites anything (a backend started by the first boot of a new instance, by a reboot or by hand on values the run then happens to put back must not pass), and here, for what the run changed itself. The entry CA is not one of them: the backend builds its TLS context from that file at every call to the provider, so a replaced CA (12a) reaches the running process by itself. Two things cost one restart more, never one less: the running backend also rewrites `config/launchpad.yaml` itself (an administrator setting a model-provider key, a workspace bootstrap), and a restart by hand writes no record. Not covered: an `EnvironmentFile=` other than `/etc/launchpad/env`, systemd drop-in directories other than `/etc/systemd/system/launchpad-backend.service.d`, and a change that somebody made, restarted the unit on and then undid by hand without another restart. That file is one line: the Launchpad subtree the backend was last restarted on and one sha256 over those files as they were at that restart (path and content digest of each; only the combined digest is kept or printed — the env file holds secrets — and the record is written owner-only, mode 0600). Step 14 writes it once the restarted backend answered; step 5 removes it — before the checkout moves — in any run that moves the Launchpad code or finds it naming other code than the checkout holds, and this step removes it before every restart (a record that cannot be removed stops the update right there, before the checkout or the restart, naming the file to remove by hand — left in place it could later pass for the code the backend runs). An update that moved the code and ended without a restart (`--no-restart`, exit status 3 below, a failure after step 5) therefore leaves no record, and the next update restarts whatever it changed (comparing only the two commits of the current run, a COA-only update after such an update would skip the restart and report success with the old process still serving). No record (a host this script has not restarted yet), or one that cannot be read, is "not known" and restarts; a restart by hand writes no record and removes none; the summary reads `· launchpad unchanged, not restarted` only when the restart was skipped. The jobs in flight are asked for again right before it (one may have started while the update ran — an automatic preset repair starts on its own). With one there **nothing is restarted**: the summary reads `══ host-update incomplete · … · backend NOT restarted: <n> job(s) in flight ══` and the exit status is `3`. The checkout, the dependencies and the console bundle are the new ones, the backend still runs the previous code; when the job has finished run the same command again (it restarts) or restart the unit. `--interrupt-jobs` restarts over it. What a restart over a job does: `resume_pending_jobs()` re-enters interrupted deploy stages; a resumed `deploy` adopts the runtime the dead process created and writes nothing to IAM when the role is already right, and it resolves the agent's execution role again by re-running the idempotent `provision` stage — that stage's result lives in the dead process's memory only. Workspace bootstrap jobs the restart cut short are swept first: a full job still `running` is resumed (idempotent stages), a validate-only probe is marked `failed` ("interrupted by a backend restart …") and its workspace handed back the status it had, and a row stuck `bootstrapping` with no live job is restored from its newest job — so a restart never leaves a workspace that answers `409 workspace.bootstrap_conflict` forever (the smoke of "After each host update" would otherwise fail on it) |
| 14 | poll `/api/health`, count `error|traceback` journal lines; then write `data/backend-tree` (subtree + digest of the start-up files) | want 0. The record is written only after the restarted backend answered: a restart that was skipped or blocked by a job records nothing, and one that did not come up leaves no record at all (step 13 removed the earlier one). A record that cannot be written is a `WARNING`, not a failed update — it costs the next update a restart |

**A run that stops midway says how far it got.** Whatever the exit status (other than 0, and 3 for a
restart held back by a job), the last lines on stderr are `══ host-update STOPPED in step <n> (exit
<status>) ══` followed by three facts read at that moment: `checkout:` (still at the old commit, or
moved to which one), `ledger:` (`not touched by this run`, or `OPENED BY THE NEW CODE in step 10` — it
may have been migrated, and there is no copy of what it was) and `backend:` (not restarted and still
running the code it ran before, or restarted on the new code). Nothing is undone: the way on is to
fix what the step reported and run the same command again (§12.3). A dry run and a refusal before
the first step print no such report.

**CDK-owned paths and --with-cdk.** A plain update to a commit that changed
`backend/lambdas/memory_extractor/handler.py` leaves the deployed extractor Lambda on the old
code: the handler is a CDK asset of `launchpad-memory-<env>`, step 9 runs only with
`--with-cdk`, and nothing else redeploys Lambda code.
The script therefore owns one list of **CDK-owned paths**, `CDK_PATHS` in
`scripts/host-update.sh` (the single source of truth; this paragraph mirrors it and
`backend/tests/test_host_update_script.py` fails on drift): `infra/app.py`, `infra/cdk.json`,
`infra/pyproject.toml`, `infra/uv.lock`, `infra/stacks/` (the CDK app) and the directory
it packages as a Lambda asset — `backend/lambdas/` (the memory extractor, `memory_stack.py`). Deliberately *not* CDK-owned: `infra/ec2/` (the EC2 template, applied
with CloudFormation from outside the host — §8.2 — and the UserData/nginx scripts the host
runs directly), `infra/spoke/` (the spoke-account CloudFormation template) and
`infra/tests/`. After the fast-forward (step 5) the script diffs `<old>..<new>` against that
list:

- **changed, no `--with-cdk`** → the WARNING above on stdout and stderr (every file
  listed, then `re-run with --with-cdk`), the step-9 `skipped — … NOT applied` line, and
  the run ends with `cdk: pending (<n> files — re-run with --with-cdk)` in the summary.
  The exit code stays **0** — code, deps, dist, bootstrap and the restart are valid; only
  the CDK half is outstanding. Re-run with `--with-cdk` (idempotent; the second run finds
  everything else `reused`);
- **changed, `--with-cdk`** → `cdk: <n> CDK-owned files changed — deploying` before the
  deploy, `cdk: deployed (<n> files)` in the summary;
- **unchanged** → `cdk: no CDK-owned changes` in step 5; the summary reads `cdk: no
  changes` (or `cdk: deployed (no CDK-owned changes)` when the flag was given anyway).

The summary line of a finished update is therefore always `══ host-update done · <old> -> <new> · branch
<name> · cdk: <no changes | pending (…) | deployed (…)> ══` (`host-update incomplete`, exit
status 3, only when step 13 did not restart over a job in flight) — grep for `cdk: pending`
in an update log to find a host whose stacks lag its code. `--dry-run` prints the same
detection: it plans against the `origin/<branch>` tip the last fetch left (only when that
tip is a fast-forward of HEAD, mirroring `--ff-only`; otherwise HEAD → HEAD). Take the
pre-deploy `cdk diff` gate on the NEW tree (a temporary worktree of the fetched tip), not on
the pre-fast-forward checkout — the checkout still carries the old assets and the diff is
vacuous.

**A skipped CDK change stays pending until `--with-cdk`.** The `<old>..<new>`
diff alone forgets: a change in `infra/stacks/base_stack.py`
skipped by a plain update (`cdk: pending`) is no longer in the range of the next plain update,
which would report `cdk: no changes` while the base stack still drifts. A plain
update appends every CDK-owned file it skipped to `data/cdk-pending` (one
`<old>..<new> <path>` line, written as the checkout owner), and EVERY later update reads it:
without `--with-cdk` it prints `WARNING: CDK-owned changes skipped by an earlier plain update
are still NOT applied (data/cdk-pending):` with the lines, on stdout and stderr; step 9 says
`skipped — <n> carried CDK-owned files still NOT applied`; the summary reads
`cdk: pending (<n> carried files — re-run with --with-cdk)` (or `<m> files + <n> carried
files`). With `--with-cdk`, step 5 says `step 9 applies <n> carried CDK-owned files … too`, the
marker is removed only AFTER `cdk deploy --all` succeeded, and the summary reads
`cdk: deployed (…; <n> carried files applied)`. A failed deploy keeps the marker. To reset a
host whose stacks were brought up to date out of band, delete `data/cdk-pending` after a
`cdk diff` showed no difference.

**Asset caching.** Vite writes content-hashed chunks under `frontend/dist/assets/`;
a rebuild (step 7) replaces them, and a tab that was open across the update still holds
the old `index.html` with the old chunk names. The nginx site therefore has two rules:
`location /assets/ { try_files $uri =404; add_header
Cache-Control "public, max-age=31536000, immutable"; }` (a hashed chunk is cached for a
year, and one nginx no longer has answers **404**, never `index.html` as `text/html`, which the
browser cannot parse as a module script) and `Cache-Control: no-cache` on `location /`
(the entry `index.html` and the few non-hashed files are revalidated on every load). The
console's route boundary (`frontend/src/layout/RouteChunk.tsx`) reloads the tab **once** on a
stale chunk (a `sessionStorage` mark per path, cleared when the page renders) and only then
shows the manual "reload" state, so the user does not see
`加载失败：本页面的代码 …` after a host update.
The site has a further rule, `location /media/` — the self-hosted demo-video
media, aliased from `/home/ubuntu/launchpad-media/` outside the checkout with the same
immutable caching (§8.8); step 12 rolls it onto a live host like any other rule change.

**Running a NEW version of the script — copy-then-run.** The fast-forward
in step 5 must never rewrite the file that is executing (bash reads a script
incrementally; a rewritten file mid-run executes garbage). So whenever the update you are
pulling changes `scripts/host-update.sh` itself — or whenever you are not sure — run the
*incoming* copy from outside the checkout and point it at the checkout with `--root`
(`LAUNCHPAD_ROOT` is the env equivalent; the flag wins; with neither, the script still
defaults to the checkout it lives in, so the in-checkout invocations above work as written):

```bash
cd /home/ubuntu/launchpad
B=s3://<CodeBucket>/bundles/<commit>.bundle
W=$(mktemp -d) && chmod 755 "$W"                                             # the owner reads the bundle
R=cn-northwest-1                                                             # root's CLI has no region configured on the host
aws s3 cp "$B" "$W/code.bundle" --only-show-errors --region $R && aws s3 cp "$B.sha256" "$W/code.bundle.sha256" --only-show-errors --region $R
sudo -u ubuntu git fetch "$W/code.bundle" 'refs/tags/<release tag>:refs/tags/<release tag>'   # the new code, as the owner
sudo -u ubuntu git show '<release tag>:launchpad/scripts/host-update.sh' > /root/host-update-<sha>.sh
chmod +x /root/host-update-*.sh
sudo /root/host-update-<sha>.sh --root /home/ubuntu/launchpad --ref <release tag> --bundle "$W/code.bundle" --dry-run   # plan only
sudo /root/host-update-<sha>.sh --root /home/ubuntu/launchpad --ref <release tag> --bundle "$W/code.bundle" [--fix-ownership]
rm -rf "$W"
```

(The script compares the bundle with `code.bundle.sha256` itself, before it reads it.
`lpcoa-deploy upgrade` does the same steps as its `console-plan` and `console-update`.)

Preflight also refuses an env file that sets `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS` (any
value; a commented-out line is not one): the file is loaded with `set -a` and step 10 keeps
the environment, so the line would make the bootstrap of EVERY update delete the shared
replay partitions instead of listing them (`memory-backend.md`, "Replay partitions"). The
switch is given once, in front of the command — `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete
host-update.sh …` — and the script does nothing else with it. The check is here and not in
the bootstrap because the bootstrap runs as the checkout owner and cannot read the
root-only env file.

Preflight prints which source named the checkout (`1/14 preflight (/home/ubuntu/launchpad ·
from --root)`); a copy run from `/root` without `--root` / `LAUNCHPAD_ROOT` stops in step 1
with `… is not a git checkout — pass --root <checkout> …` instead of touching anything. The
copy is throw-away: the fast-forward installs the same version under `scripts/` for the next
in-checkout run.

**Reading the backend log afterwards.** The unit's stderr goes to journald, and every
record carries its level and logger name (`app/core/logging.py::configure_logging`,
format `LEVEL logger: message`; uvicorn's access lines keep uvicorn's format). Useful
greps on the host:

```bash
sudo journalctl -u launchpad-backend --since "-30 min" --no-pager | grep -E "^(WARNING|ERROR)"
sudo journalctl -u launchpad-backend --since "-30 min" --no-pager | grep opensearch_retry   # OpenSearch retries
```

A retry line reads `WARNING app.services.opensearch_retry: opensearch POST
https://…/launchpad-jobs/_search: ReadTimeoutError — retry 1/1 in 1s`.


**After each host update — the second-region release smoke.** Once step
14 reads healthy, prove that the hub can still provision a workspace in the OTHER CN region
(the EC2 role's scoped policy is pinned to the
stack's region). The smoke registers a throwaway workspace `smoke-<region>-<stamp>`, runs the
bootstrap in validate-only mode (`POST /api/workspaces/{id}/bootstrap {"validate_only": true}`
— the `validate-access` stage alone, nothing provisioned, api.md "Console Workspaces API —
bootstrap"), waits for the job and purges the workspace again whatever happened. What the stage
probes, by name: `bedrock-agentcore-control ListGateways` and
`s3 ListBuckets` (granted on `*`), `ecr DescribeRepositories` on the `launchpad-agents-<env>`
repository, `codebuild BatchGetProjects` on the `launchpad-agent-builder-<env>` project and
`iam GetRole` on the `launchpad-agent-execution-role-<region>-<env>` role — the exact resources
the storage / codebuild / iam stages create, so a `RepositoryNotFoundException` / `NoSuchEntity`
/ an empty `projects` list reads as "usable" and the scoped `launchpad-bootstrap` policy grants
every probe in the stack's own region (the other region still trips the `${AWS::Region}`-pinned
ECR / CodeBuild statements, exit `2` by design):

```bash
cd /home/ubuntu/launchpad/backend
LAUNCHPAD_E2E_USERNAME=<console admin> LAUNCHPAD_E2E_PASSWORD=<password> \
  uv run python scripts/e2e_workspace_region_smoke.py --region cn-north-1   # on a cn-northwest-1 hub
echo RC=$?
```

Read the exit code, not the log: `0` = the job SUCCEEDED (the host can provision there);
`2` = the job FAILED with an access denial — **by design** for the other region of the
account: the host's role is least-privilege, its statements are pinned to the stack's region,
and no parameter makes it an administrator (the message says so and prints the stage detail;
the hermetic twin pins the same denial); `1` = anything else (a non-denial failure, a timeout, a
refused registration, or the purge failing — then the printed workspace id must be purged by
hand: `POST /api/workspaces/<id>/purge`). The script needs the console admin credentials
(`backend/scripts/_e2e_client.py`) and runs against `http://127.0.0.1:8000` by default; it is
real AWS and never part of `make verify`. The hermetic twin that runs in the gate is
`backend/tests/consistency/test_workspace_permissions.py` (testing.md §6.10).

**Reading a `validate-access` failure — the four verdicts.** The stage detail (also the job's
`error`, and what the smoke prints) is one of four sentences; each names a different operator
action. The cause in parentheses is `core.errors.redacted_error` — the exception type / code and
the operation, never botocore's message with the endpoint URL:

| the detail says | what happened | retried? | do |
|---|---|---|---|
| `<service> <Operation> failed in <region>: <Code> — the hub's credentials must be able to provision this workspace` | the service answered with a refusal (`AccessDenied…`, any other 4xx code) | no (the stage-level AccessDenied propagation retry aside) | fix the hub role's policy for that action / resource (`services/workspace_permissions.py` lists every need; §8.2 updates the template) |
| `<service> is not usable in <region> (<Operation>: <Code>) — region not supported; register the workspace in a region where …` | endpoint RESOLUTION failed (`UnknownServiceError`, `NoRegionError`) or the service's own "not here" code (`UnrecognizedClientException`, `OptInRequired`, …) | no — a retry cannot make a region appear | register the workspace in a region where AgentCore and its dependencies exist |
| `<service> <Operation> failed in <region> after 2 attempts (<cause>) — transient — retry the bootstrap; neither the region nor the hub's permissions are in question` | a transport timeout (`ReadTimeoutError`, `ConnectTimeoutError`), a throttle or a server-side 5xx, twice | once (2 s) | re-run the bootstrap (`POST /api/workspaces/{id}/bootstrap`); nothing to change |
| `<service> endpoint (<service> · <region>) unreachable from this host after 2 attempts (<Operation>: EndpointConnectionError) — network/DNS, not the region: check the hub host's egress and DNS resolution …` | the endpoint resolved but the connect failed twice — the HUB's network or DNS (a supported region during an outage raises exactly this) | once (2 s) | on the hub host: `getent hosts <service>.<region>.amazonaws.com.cn`, the NAT / security-group egress, the VPC endpoints if any; then re-run — never re-register elsewhere |

A fifth text, `cannot assume this workspace's role (…)`, is STS's and means the spoke role / external
id of the workspace registration (architecture.md "Workspaces", `infra/spoke/launchpad-workspace-role.yaml`), not the probed service.

### 8.2 Template path — `infra/ec2/launchpad-cn-ec2.yaml`

> **Use `scripts/host_stack_update.py` (§12.5), not `aws cloudformation deploy`.** It
> keeps every parameter's previous value — `AmiId` included — makes the update as a change
> set, reads it, and refuses to execute one that replaces the `Instance`: a change set that
> shows a `Replacement` on `Instance` must never be executed, and the script enforces that
> instead of leaving it to the operator's eye. The by-hand procedure below is what the
> script automates; it stays here as the explanation.

Template changes are applied by re-running the §3 command against the **same**
stack name with the **same** parameter values **plus `AmiId=<running AMI>`**
(`aws cloudformation deploy --template-file infra/ec2/launchpad-cn-ec2.yaml
--stack-name <name> --capabilities CAPABILITY_NAMED_IAM --parameter-overrides
<exactly as created> AmiId=<running AMI>` — §3 "AMI pin" has the
`describe-instances` command that reads it; the "AMI pin" bullet below says why
it is not optional). Always preview first:

```bash
aws cloudformation deploy ... --no-execute-changeset          # prints the change-set ARN
aws cloudformation describe-change-set --change-set-name <arn> \
  --query 'Changes[].ResourceChange.[LogicalResourceId,Action,Replacement]' --output table
```

**Preview gate.** Read the `Instance` row before anything else. No `Instance` row,
or `Replacement: False` — fine. **`Replacement: True` or `Conditional` on
`Instance` is a STOP: the change set must never be executed.** It means `ImageId`
is about to change — `AmiId` was omitted or differs from the running AMI ("AMI pin"
below) — or UserData was edited; find out which with
`aws cloudformation describe-change-set --change-set-name <arn> --query
'Changes[?ResourceChange.LogicalResourceId==`Instance`].ResourceChange.Details[].Target.Name'`
(`ImageId` in that list = the AMI, fix the parameter and re-create the change set;
`UserData` only = a stop and start, see "the restart" below). Delete a
refused change set with `aws cloudformation delete-change-set --change-set-name <arn>`;
`deploy --no-execute-changeset` leaves it pending otherwise.

* **IAM-only changes update in place.** A change to the ops role's policies shows
  `Replacement: False`; the instance is untouched and the new permissions are
  effective within seconds.
  The `iam:UpdateAssumeRolePolicy` grant is two
  statements, each with a resource-tag Condition so IAM enforces what the code's tag
  check enforces (`workspace_iam.ensure_role` refuses an untagged role): `IamAdoptAgentRoles`
  covers `role/launchpad-agent-*-<env>` under
  `Condition: {StringLike: {"iam:ResourceTag/launchpad:agent-id": "*"}}` (the tag
  `agent_iam.ensure_role` sets in its `CreateRole` call), and `IamAdoptWorkspaceRoles`
  names the workspace bootstrap's execution, gateway and CodeBuild roles under
  `Condition: {StringLike: {"iam:ResourceTag/launchpad:workspace": "*"}}` (the tag
  `workspace_iam.ensure_role` sets in its `CreateRole` call — before any trust write — and
  re-stamps with `TagRole` when it adopts a retired workspace's role, also before the write).
  Both also require the environment's permissions boundary on the role (§14.1).
  The hub's CDK-made gateway role and shared execution role
  (tagged `launchpad:managed` only) are denied the trust rewrite by IAM itself, and
  `ensure_role` adopting a role whose tags it could
  not read (`ListRoleTags` denied AND `GetRole` without `Tags`) fails that
  adopt with `AccessDenied` on `UpdateAssumeRolePolicy` when the role really is untagged, which
  is the correct outcome. Verify with
  `aws iam get-role-policy --role-name <ops role> --policy-name <inline name> | grep -A3 IamAdoptWorkspaceRoles`.
  The spoke template `infra/spoke/launchpad-workspace-role.yaml` (`IamOnLaunchpadRoles`)
  grants the action on `role/launchpad-*` unconditionally: the cross-account spoke owns every
  role in its account.
* **AMI pin — pass `AmiId=<running AMI>` on every update.** `AmiId` is a required
  `String` (`AllowedPattern` `ami-` + 8–17 hex digits) and `ImageId` is `!Ref AmiId`, a
  literal. The template has no image lookup, because a lookup is a dynamic reference and
  CloudFormation re-resolves dynamic references
  on every update: the first newer Canonical
  24.04 arm64 AMI would turn any unrelated update into an instance replacement
  (`infra/tests/test_ec2_template.py` asserts the template has no `UseLatestAmi`
  condition). The procedure, **every** update by hand:
  1. Read the running AMI once per stack and keep it with the stack's parameter
     values (§3 "AMI pin"):
     `aws ec2 describe-instances --instance-ids <id> --query
     'Reservations[0].Instances[0].ImageId' --output text`.
  2. Add `AmiId=<running AMI>` to `--parameter-overrides`, preview with
     `--no-execute-changeset`, and apply the preview gate above: an `Instance` row
     with `Replacement: True`/`Conditional` is a STOP.
  Moving to a newer AMI is a deliberate maintenance (a new host on the same data,
  §12.4), never a side effect.
* **The first-boot body is a code change, not a template change.** The UserData is only
  the **stub** (§3 "Two-stage first boot")
  and rarely changes — a new parameter the body needs, a change to how the code is
  taken. **The body, `infra/ec2/bootstrap-host.sh`, is a
  CODE change**: it is checked out and run by the *next cold start*
  of whatever `GitCommit` the stack points at, so editing it neither
  produces a change set nor touches a running host — and `scripts/host-update.sh` does
  **not** re-run it. The first boot runs the bootstrap — and `uv sync`, `npm install`,
  `npm run build` — as `ubuntu` through `runuser -m`, so nothing under the checkout is ever
  root-owned; `host-update.sh` keeps the same rule for every later update.
  Changing both at once (a new `LAUNCHPAD_BOOT_*` key) means: body first,
  then the stack update, so the commit a new instance checks out
  already declares the key the new stub writes — the template test enforces the
  parity within one commit. What a change of `UserData` does to a running host is
  "the restart" below.
* **Elastic IP — the host's own fixed address, handed in.** The host
  calls out from one address that never changes: COA's entry is told it
  (`SCL_LAUNCHPAD_HOST_ADDRESS`) — the console's tokens are accepted from that address
  alone, it may hold half of every per-address allowance, and the console's certificate
  names it. The address is an Elastic IP of the **addresses stack**
  (`platform/addresses/`, outputs `HostAllocationId` / `HostIpAddress`), which exists
  before COA and before this stack, so COA is deployed with the address once and is not
  redeployed when the host appears. The template takes it as `HostEipAllocationId` +
  `HostIpAddress` (`host_address {allocation_id, ip_address}` in the deploy config;
  `scripts/deploy_cn.py` checks that the two belong together and that nothing else uses
  the address) and associates it through `HostAddressAssociation`, a resource of its own:
  the `Instance` is never touched by it, and the stack neither allocates nor releases
  the address — a new host on the same data (`host_rebuild`, §12) keeps it. The NIC
  still auto-assigns a public IPv4, because the first boot needs egress and the
  association is created only when that boot has signalled (the `Instance` has a
  `CreationPolicy`): everything the first boot fetches leaves from the auto-assigned
  address, and nothing in it calls COA's entry. `PublicIp` / `ConsoleUrl` show the
  Elastic IP from the start. There is no way to create a host without a fixed address.

  **A stack that owns its address.** A host stack whose parameter `HostEipAllocationId`
  is empty allocates the Elastic IP itself (`ElasticIp` + `ElasticIpAssociation`), and
  its config has no `host_address`. `deploy_cn.py` never creates such a stack. The
  template carries those two resources behind the condition `OwnsHostAddress`
  (`HostEipAllocationId` empty), so a stack in that state:

  - is updated in place — `host_stack_update.py … --current-template` names no
    address parameter, the two address parameters take their empty defaults, a
    parameter the template does not declare is dropped, and the change set must show **no row** for
    `ElasticIp` or `ElasticIpAssociation` (a `Remove` of either is refused unless named
    with `--allow-replace`);
  - is read with its config and state file as they are (`deploy_cn.py` loads a config
    without `host_address`, and refuses only to *create* a host stack from one);
  - loses its address when the stack is deleted — rebuilding that host means a new
    address from the addresses stack (`addresses.py add-host-address`, then
    `host_address` in the new config) and one more COA phase 1 with it.

  It can also be moved onto an address of the addresses stack without a new host. **This
  path is untested on a real stack; rehearse it on a throwaway stack first.** In this order, because
  COA's entry accepts the console's tokens from one address only (between steps 2 and 4
  the data pages answer 401): (1) `addresses.py add-host-address`, and put the two new
  values into the variables; (2) COA phase 1 with the new `SCL_LAUNCHPAD_HOST_ADDRESS`;
  (3) `host_stack_update.py apply --stack host --current-template` if the stack's
  template differs from this checkout's (no address row in the change set), then
  `host_stack_update.py apply --stack host --set HostEipAllocationId=<id> --set
  HostIpAddress=<address> --allow-replace ElasticIp --allow-replace
  ElasticIpAssociation` — the change set is `Add HostAddressAssociation`, `Remove
  ElasticIpAssociation`, `Remove ElasticIp`, nothing on `Instance`; the old address is
  released for good; (4) `scripts/host-update.sh` on the host (step 12a takes the
  reissued certificate, 12b the new address), then the host verification. Doing (3)
  before (2) leaves the host on an address the entry does not know: the data pages are
  401 until (2) is done. The config and state file are not rewritten by this; the next
  new host (`host_rebuild`) gets a config with `host_address`.

  **What exists only for such a stack.** In the template: `ElasticIp`,
  `ElasticIpAssociation`, the `OwnsHostAddress` condition, the `ElasticIpAllocationId`
  output, the empty defaults of the two parameters and the rule
  `AStackThatOwnsItsAddressIsGivenNone`. In `deploy_cn.py`: the acceptance of a config
  without `host_address`. In `platform/addresses/`: the stack shape without the host's
  outputs, and `add-host-address`. A template without them cannot be applied to such a
  stack unnoticed. The in-place update is refused (a required parameter the stack does
  not have; a `Remove` of `ElasticIp`).

  Security posture: the console is still private on the host's own address — inbound
  is only `ConsolePort` from `AllowedCidr` — so the Elastic IP creates no
  world-accessible entry point. Default quota: five Elastic
  IPs per region per account; an environment takes four (three in the addresses stack,
  one for COA's NAT gateway), and the deployment preflight checks the headroom before
  the addresses stack is created.
* **The first-boot script (`UserData`) does not change between releases.** An instance
  whose `UserData` changes is stopped and started by the update (below), for a text that
  host never runs — first boot is over. `infra/tests/test_ec2_template.py` pins the stub:
  what a later release's first boot needs is read by the body
  (`infra/ec2/bootstrap-host.sh`) from the stack's own parameters, not handed over in
  `UserData`. A release that really must change it says in its upgrade steps
  (`integration/deploy/upgrades`) that every host restarts. The stub is what takes the
  code, and it copies a bundle from the artifact bucket. The body cannot do that for it,
  because the body is in the checkout.
* **A host stack whose `UserData` differs from the template's — the restart.** Applying
  the release's template to it changes `UserData` and nothing else of the instance.
  CloudFormation lists that as
  `Modify Instance`, `Replacement: Conditional`: an instance whose root volume is on EBS —
  this template's always is — is **stopped, given the new text and started**; the same
  instance, the same volumes, the same Elastic IP, and the script is not run again
  (CloudFormation template reference, `AWS::EC2::Instance`, `UserData`). The association
  of the host's address is listed as `Conditional` next to it, only because it refers to
  the instance. `host_stack_update.py` reads the change set's details and asks EC2 for the
  instance's root device: `UserData` alone on an EBS root is announced as a stop and start
  and needs `--allow-instance-change`; the association needs no flag; anything else that
  could recreate the instance is refused as before, whatever is passed. The property
  decides, not why its text changes: a script that names a parameter the stack is only
  now given (`CodeBucket`, `GitCommit`) is listed once per parameter
  (`ChangeSource: ParameterReference`) beside the template's own edit, and is the same
  restart. A change of what is
  attached to the instance (`Volumes`, the data volume) is refused like a replacement,
  though CloudFormation does not call it one. The console is
  down for the minutes of the restart; the back end and nginx come up by themselves (the
  data volume's mounts are in `fstab`), and jobs that were running resume. Before it:
  no deploy, repair or evaluation job running; not inside the host's unattended-upgrade
  window (§8.9 "Unattended-upgrades reboot window"). After it: `apply` has read back the same instance id, `running`, and the
  protections; check the console's health (`/api/health`) and run the upgrade's
  `lpcoa-preflight post 4b`. This restart is untested on a real host, and so is a reboot of
  a host with the data-volume layout (§12.7 item 4). What that item guards is the
  failure mode: the back end's unit requires the ledger directory to be a mount point
  (`AssertPathIsMountPoint`), so a volume that did not mount leaves the console down, not
  serving an empty ledger. Then: `sudo mount -a`, `findmnt /var/lib/launchpad-state`, and
  `sudo systemctl start launchpad-backend`.
* **An inline policy the role already has.** CloudFormation does not take over an inline
  role policy that exists under the name an `AWS::IAM::Policy` resource is about to create
  — one put on the role by hand. The create
  fails ("already exists") and the whole update rolls back. `host_stack_update.py` looks
  on the role for every such resource a change set adds, with the document resolved from
  the template (`scripts/stack_template.py`), and refuses when it finds one:
  * **word for word the template's** — pass `--replace-role-policy <LogicalId>`. `apply`
    keeps the document in the state file (`stack_updates[].replaced_role_policies`),
    deletes the policy right before it executes the change set, and the stack creates it
    again. In between — a minute or two — the role is without
    that permission (for `launchpad-identity-applications`: the Users page cannot list or
    decide applications). If the update fails, the script puts the kept one back and says
    so; if the script itself is interrupted after the change set was executed and the
    update then rolls back, put it back by hand from the state file:
    `aws iam put-role-policy --role-name <role> --policy-name <name> --policy-document file://<the kept document>`.
  * **says something else** — never deleted by the script; both documents are printed.
    Decide which is right. The hand-made one: keep it under another name first
    (`put-role-policy` under a new name, `delete-role-policy` the old), then update, then
    remove what the new template makes redundant. The template's: delete the hand-made one
    yourself and update at once; the same gap applies.
  A policy whose name or role the script cannot resolve is reported as `NOT CHECKED` and the
  update goes on; this release's template has none (a test resolves every one).
* **A stack whose last update rolled back** (`UPDATE_ROLLBACK_COMPLETE`) is what it was
  before that update and takes the next one: `host_stack_update.py`, the host state
  stack's inspection and the upgrade's `post 4b` accept it. `apply` waits a rollback out,
  reads the instance and the protections back, prints CloudFormation's reasons and exits 3.
* A stack left in `CREATE_FAILED` with rollback disabled cannot be updated — delete it and recreate (§7 order: the EC2 stack
  before the CDK stacks it bootstrapped).

#### A stack that owns its network

A host stack that owns its network has a VPC `10.44.0.0/16`,
an internet gateway and its attachment, a public subnet with its route table, default
route and association, and — for the policy interceptor — two private subnets, their
route table, two associations and an S3 gateway endpoint. Thirteen resources. This
release's template has none of them (§3: the network is given by id), so it cannot be
applied to such a stack as an ordinary update: CloudFormation would delete the network
under the running host. The stack is told apart by what it has — an `AWS::EC2::VPC` among
its resources — and is moved onto this template **once**, in two updates. Afterwards it
is on the same template as a new environment; the only difference is the parameter
values, which are its own VPC and subnets. Nothing of the network is deleted, changed or
re-created, and neither security group nor the instance is replaced.

Before: the stack has every parameter this template declares except the four that name
the network (the second update refuses a stack that lacks one and names it), and the
host holds the two interceptor settings (§8.12).
`C` and `S` are the config and state file the environment was deployed with.

```bash
cd backend
# 1. the thirteen are marked: they are kept when they leave the stack
uv run --frozen python ../scripts/host_stack_update.py plan  --config C --state S --stack host --owned-network retain
uv run --frozen python ../scripts/host_stack_update.py apply --config C --state S --stack host --owned-network retain
# 2. the stack takes this release's template; the thirteen leave it
uv run --frozen python ../scripts/host_stack_update.py plan  --config C --state S --stack host --owned-network release --s3-prefix-list-id <pl-…>
uv run --frozen python ../scripts/host_stack_update.py apply --config C --state S --stack host --owned-network release --s3-prefix-list-id <pl-…>
```

**Step 1, `retain`.** The template is the stack's own, taken from the stack, with one
line added to each of the thirteen resources — `DeletionPolicy: Retain` — and not another
character changed (the script edits the text, parses the result and refuses unless it is
exactly that). Every parameter keeps its value. The change set is thirteen rows, each
`Modify <resource> … replacement=False` whose scope is `DeletionPolicy` alone; any other
row, or a row that touches a property, is refused. Nothing in the account changes.

**Step 2, `release`.** The template is this checkout's. `VpcId`, `PublicSubnetId` and
`PrivateSubnetIds` are **read from the stack's own resources** (`Vpc`, `PublicSubnet`,
`PolicyPrivateSubnetA` and `B`, in that order) — they cannot be passed: that the values
are the ones the stack already uses is what the conversion rests on. `S3PrefixListId` is
given (`aws ec2 describe-prefix-lists`, the list named `com.amazonaws.<region>.s3`) and
checked against EC2. No `--set`, template or `--allow-*` flag is accepted with
`--owned-network`. The step is refused while the stack's template does not retain all
thirteen.

One change set, read twice, because the two readings differ and only one is what
CloudFormation then does:

| Reading | What it lists for this update |
|---|---|
| plain (`DescribeChangeSet`) | the thirteen as `Remove … policy=Retain` — and `Modify … replacement=True policy=ReplaceAndDelete` for `ConsoleSecurityGroup`, `PolicyInterceptorSecurityGroup`, `Instance`, the association of the host's address (`ElasticIpAssociation` or `HostAddressAssociation`), `PolicyInterceptorToEngineEgress`, `PolicyEngineFromInterceptorIngress`, `IdentityProviderIngress`; `Modify HostRoleRunsCode … replacement=False` |
| property-level (`IncludePropertyValues`) | the thirteen as `Remove … policy=Retain`; `Modify PolicyInterceptorSecurityGroup … replacement=False` (its HTTPS rule: from every address to the S3 prefix list — the one value this release changes); and CloudFormation's note that a replacement the plain reading detected is not in the property-level result |

The plain reading does not compare values: a property that named a resource of the stack
and now names a parameter is listed as changed (for a VPC id or a subnet id: as a
replacement), and everything that names such a resource follows. The property-level
reading compares the values and lists what really changes. The script judges by it — the
thirteen retained removals and the in-place changes of the interceptor group's rule and
of the role's policy text may be there, nothing else, never the instance — and lets the
plain reading's extra rows through only on the resources above and only for the
properties that carry the rewritten reference (`VpcId`; `NetworkInterfaces`;
`PolicyDocument`; an association's `InstanceId`; a rule's group ids). One more resource,
one more property, a removal that is not retained, an addition: refused, with the row.
Every refusal means the same thing — CloudFormation counts something as changed that the
conversion says is only written another way, or the update changes something else — and
nothing was executed. No flag relaxes it. The rule for every other update is unchanged:
applied with `--current-template`, the same rows are a replacement of the instance and
are never executed.

On a stack that holds its own Elastic IP, the executed step also updates `ElasticIp` in
place, and neither reading lists it: the resource loses its `DependsOn` on the gateway
attachment, which has left the stack. The stack's events show the update (1.4 s on the one
such stack it ran on); the address, its allocation and its association stay the same.

`plan` prints every row of both readings and deletes the change set. `apply`, when
nothing is refused:

1. sets a **stack policy** that denies `Update:Replace` and `Update:Delete` on the
   instance, both security groups, the stack's own Elastic IP, the address association
   and the three rules — those of them the stack has, read from its resources — and
   reads it back; without it nothing is executed. (CloudFormation refuses a stack policy
   that names a resource the stack does not have, and a resource its template declares
   behind a condition that is false is one it does not have: a host stack has its own
   Elastic IP or the association of an address handed in, never both.) Should
   CloudFormation try a replacement after all, it refuses the update itself before it
   touches the resource and rolls back;
2. executes the change set, records the attempt in the state file (`stack_updates`) and
   waits (a rollback is waited out: exit 3, the stack is what it was, the policy of the
   attempt stays for the next one). An attempt that stops before the change set is
   executed changes nothing and leaves nothing in the state file;
3. records the thirteen physical ids in the state file (`network_left_behind`) once they
   have left the stack. A state file that records them as left behind while the stack
   still holds all thirteen is put right by the next `apply`, which says so;
4. reads back: the instance's id, launch time, network interface, subnet and security
   group, both groups' ids, the address associated with the instance — each the same as
   before — and the thirteen in EC2: the VPC and the three subnets available, the gateway
   attached, the default route active, the three associations and the endpoint there.
   Anything else is an error, not a success;
5. replaces the stack policy by the one rule that holds for the life of a host stack:
   no replacement or deletion of `Instance`. (A stack policy cannot be removed once set.
   A stack that already has one this script did not set is refused: decide what becomes
   of it first.)

**Afterwards.** The stack's outputs are what they were (`PolicySubnetIds`,
`PolicyInterceptorSecurityGroupId` included), so the host's settings stay right. The
thirteen resources are in the account, outside any stack, unchanged and still in use:
the host and the interceptor run in them. They carry the tags CloudFormation gave them —
`aws:cloudformation:stack-name` is the host stack's name, `aws:cloudformation:logical-id`
the name above — and their ids are in the state file. They are deleted by hand when the
environment is uninstalled, after the host stack: the endpoint, the three subnets, the
two route tables, the internet gateway (detached, then deleted), the VPC — each only
after its `aws:cloudformation:stack-name` tag was read. No script deletes a VPC or a
subnet.

**There is no way back after step 2** short of a new host stack: a resource that left a
stack is not taken back by an update. Step 1 alone changes nothing and needs no undoing.
An environment whose conversion is refused stays on the host template it has; this
release's back end needs no permission that template's role lacks.

**What has been verified, and what has not.** On a small stack of this shape (both
kinds of host address, the identity provider's ingress rule, the change of the
interceptor group's HTTPS rule and the stack policy set beforehand) the groups, the
instance, the associations and the role's policy are untouched, the interceptor's group
is updated in place and keeps its id, the network resources are skipped, and the two
readings are as in the table. Under the stack policy a real replacement is refused within
seconds and rolled back. Not verified: a full-size host stack with its `UserData`.

### 8.3 The memory admin role and the `--with-cdk` precondition

The memory stage of the bootstrap reaches the environment's OpenSearch domain by assuming
the stack-owned admin role `launchpad-memory-admin-<region>-<env>`;
the grant is the `MemoryAdminAssume` statement of the EC2 template
(`infra/ec2/launchpad-cn-ec2.yaml`, `sts:AssumeRole` on that one role, by name).
When the assumption is refused the memory stage does not treat the denial as "AccessDenied
right after an IAM change (propagation)" and retry: it stops at the first denial, skips the
substrate probe (every OpenSearch call would fail the same way) and records

```
memory substrate unavailable — cannot assume the memory admin role
arn:aws-cn:iam::<account>:role/launchpad-memory-admin-<region>-<env> (AccessDenied on
sts:AssumeRole) — the caller <ops role ARN> lacks the `MemoryAdminAssume` statement
(sts:AssumeRole on role/launchpad-memory-admin-<region>-<env> — this environment's, by name;
infra/ec2/launchpad-cn-ec2.yaml); a host stack whose role has no such statement is updated
to the current template before `--with-cdk` (deploy.md §8.3)
```

as `memory_unavailable_reason` (the console degrades to `memory.not_provisioned`; the other
stages still run — the fix is §8.2, the EC2 stack update, then `make bootstrap` again).

**Precondition.** The same gap is caught *before* the deploy, so a run
does not spend ~16 min on the domain to end in a degraded memory stage: `scripts/bootstrap.py` runs the
check before `cdk deploy` (and `scripts/host-update.sh --with-cdk` runs
`scripts/bootstrap.py --check-memory-admin` in step 9 — exit 1 aborts the update before
step 10/13). When the environment's domain stack already exists the admin role is assumed once
for real; when it does not exist yet (the first deploy creates
the role) the caller role's inline policies are read for the `MemoryAdminAssume` statement
(`iam:ListRolePolicies` / `iam:GetRolePolicy`, which the ops role
has). The verdict is one line, `memory-admin precondition: ok|denied|unknown — <detail>`;
`denied` prints the reason above and aborts; `unknown` (an IAM user as caller, no
permission to read the policies, an STS error that is not a denial) warns and continues.
A host role without the statement therefore needs §8.2 (the EC2 stack update that adds
it) **before** its first `--with-cdk`.

**A degraded memory stage never aborts the update.** When the precondition
was undecided (or something else fails the stage — a FGAC call, an unreachable endpoint,
the refused AssumeRole above), the memory stage degrades on *any* error: the probe
decides between "healthy, step skipped" (WARN) and "unavailable" (reason recorded), and
the evaluation / gateway / observability / policy / registry stages run as usual.
`scripts/bootstrap.py` exits 0 and prints a `memory stage DEGRADED  <reason> — the stages
after memory ran; fix the cause and re-run \`make bootstrap\`` row, so step 10 of
`host-update.sh` completes and the restart (step 13) happens; the console answers
`memory.not_provisioned` until the cause is removed and `make bootstrap` is re-run.

### 8.4 Log-group retention

Without the retention settings nothing bounds CloudWatch Logs retention: the Runtime creates
`/aws/bedrock-agentcore/runtimes/<runtime_id>-DEFAULT` itself with no retention, and a
Lambda logs into a service-created
`/aws/lambda/<fn>` group with none either. Three mechanisms apply the same 90 days:

- **Per-runtime groups — the deploy stage.** `Settings.log_group_retention_days`
  (default `90`; `LAUNCHPAD_LOG_GROUP_RETENTION_DAYS`; must be a value
  `PutRetentionPolicy` accepts, `0` disables the step) is applied by the last step of the
  zip / Harness / BYOC deploy stage: `CreateLogGroup` (idempotent —
  `ResourceAlreadyExistsException` is the redeploy answer) then `PutRetentionPolicy`,
  through the workspace's funnel `logs` client. Fail-soft: a denied call is one
  `log-group retention WARN: … keeps the account default (never expires)` line in the
  deploy log, never a failed deploy. The EC2 ops role carries `logs:*`; the spoke
  workspace role carries `logs:CreateLogGroup` + `logs:PutRetentionPolicy`
  (`infra/spoke/launchpad-workspace-role.yaml`), and where a spoke role lacks them the WARN
  line names the two grants. A runtime whose group has no retention
  picks it up on its next redeploy; the teardown sweeps the group.
- **Policy decisions group — the `policy` bootstrap stage.** The self-hosted
  Policy module mirrors every decision row to `/launchpad/policy/decisions-<env>`
  (`services/policy_audit.py`); `make bootstrap` creates that group with the same
  `Settings.log_group_retention_days` (hub: `ensure_policy_decisions`; a console-registered
  spoke workspace: its `policy` bootstrap stage, under the workspace role — which carries Sid
  `PolicyDecisionsLog` for `logs:CreateLogStream` + `logs:PutLogEvents`). Fail-soft: a denied
  create is a `policy decisions log WARN` summary row, decisions stay in the ledger and
  `GET /api/policy-engines/{engine_id}/decisions` reports `runtime_channel: missing`. `scripts/teardown.py` deletes
  the group (`policy-log-group` target); the `policy/` S3 prefix goes with the bucket.
- **Stack Lambdas — CDK.** Each `lambda_.Function` is pointed at an explicit
  `logs.LogGroup` (`RetentionInDays: 90`, deleted with the stack —
  `base_stack.lambda_log_group`). The group is CDK-named on purpose: where a
  service-created `/aws/lambda/<fn>` group already exists
  CloudFormation would refuse to create one of that name. Such a group keeps its lines and
  stays unbounded until deleted by hand (`aws logs delete-log-group --log-group-name
  /aws/lambda/<fn>`).

### 8.5 The continuation cap

`LAUNCHPAD_CONTINUATION_MAX_TOKENS=<n>` on the host (`Settings.continuation_max_tokens`,
default 0 = off) is injected into every re-deployed generated agent. A value of 0 removes
it on the next deploy.

### 8.6 Model-provider credentials from SSM (IAM-only template update)

The console registers model-provider keys from SSM parameters named
`launchpad-<provider>-<EnvName>-api-key` (§1 "Model-provider keys"; `docs/cn/interfaces/model-registry.md`
§8–9). The ops role reads them through one resource of its
`ReadLaunchpadSecretParameters` statement (`infra/ec2/launchpad-cn-ec2.yaml`),
`parameter/launchpad-*-${EnvName}-api-key`. A change to that statement is an IAM-only
template update (§8.2): one `Modify` row on the role, `Replacement: False`, effective
within seconds with no restart.

* **Bootstrap** — `make bootstrap` prints the stage line
  `bootstrap stage model-providers`: for a registered provider `<name>` whose
  `launchpad-<name>-<EnvName>-api-key` is present → `api-key credential provider
  launchpad-<name>-<EnvName> created` (second run: `reused · key rotated from SSM parameter
  launchpad-<name>-<EnvName>-api-key (version n)`); without it → `model-credential
  launchpad-<name>-<EnvName> not configured — SSM
  parameter … does not exist …` and the stage still succeeds. **No key value
  appears in the output** — if one does, that is a bug.
* **A registered provider's key (once its parameter exists)** — *Register
  credential* on the provider's row → `configured · key version n`; **Probe** → `ok` +
  `models_seen` (`failed · credential_unavailable` until a key is registered); add /
  re-probe a model → `tools` / `temperature` findings (Kimi-style
  `temperature ✗` is a finding, not an error). The console host needs **no**
  provider key in `/etc/launchpad/env`; a rotation is: update the
  parameter value → *Register credential* again (`rotated: true`, version increments; the hub's
  cached copy is invalidated at once, runtimes pick it up on their next `GetResourceApiKey`).

### 8.9 Provider keys typed in the console (IAM-only template update)

A member or administrator may type a model provider's API key on Settings →
Model Providers; the **console host** writes it to the row's SSM SecureString itself
(`launchpad-<name>-<EnvName>-api-key`, or `launchpad-user-<uid>-<name>-<EnvName>-api-key` for
a personal provider) and deletes it with the provider (`model-registry.md` §8.1). The ops role therefore
carries the write twin of `ReadLaunchpadSecretParameters`
(`infra/ec2/launchpad-cn-ec2.yaml`):

```yaml
- Sid: SsmWriteLaunchpadSecretParameters
  Effect: Allow
  Action:
    - ssm:PutParameter
    - ssm:DeleteParameter
    - ssm:AddTagsToResource
  Resource:
    - !Sub "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/launchpad-*-${EnvName}-api-key"
```

No KMS statement: SecureStrings under the default `alias/aws/ssm` key need none (the read grant
relies on that too).

**Verify** — as an administrator add an OpenAI-compatible provider WITH a key: the card
reads `configured · ****abcd`; `aws ssm get-parameter --name launchpad-<name>-<EnvName>-api-key` shows
a SecureString tagged `launchpad:managed=true` (do NOT print the value); the journal
(`?view=changes`) shows `provider.create`, `provider.credential`, `provider.key` with the
last four characters only. A `502 model_provider.ssm_write_failed` naming
`SsmWriteLaunchpadSecretParameters` means the host role lacks the statement. Delete the provider: the
parameter is gone; its `provider.delete` journal note says `SSM parameter … deleted`.

**Operator note:** changing the `base_url` of a shared provider whose key is
registered — operator-created parameter or console-typed — without re-entering the key deletes
the provider's Identity API-key provider and stops **every deployed agent of that provider at
once** (`GetResourceApiKey` fails until a key is entered again); the change is administrators
only and the drawer warns before the save, so re-enter the key in the same save when the agents
must keep running (`model-registry.md` §8.1).

### 8.7 Model catalog propagation + embeddings

The memory extractor Lambda reads the `embedding` descriptor of each queue message
(`backend/lambdas/memory_extractor/handler.py`), and its role may read the environment's
`launchpad-*` Identity provider family (`infra/stacks/memory_stack.py`). Both are
CDK-owned (§8.1): a change to either reaches a host with `host-update.sh --with-cdk`, and
a plain update ends with `cdk: pending`. What to check after such an update:

1. `GET /api/system-agents` shows `catalog_version.installed == current` and the Settings
   page has no `preset_snapshot_behind` warning (a preset whose template changed is
   repaired once, ≈ 5 min).
2. One memory extraction lands (the SQS message carries
   `embedding: {...}`); the extractor log shows the usual `outcome=ok` rows.
3. Agent detail: a redeploy of any agent pins `deployed with catalog vN`; editing a
   capability of **that** agent's model under Settings → Model Providers raises the
   *Model changed* tag / alert on the next list read; adding an unrelated model does not.
4. Embedding guard: with memory records present, setting another embedding row as
   default answers **409 `embedding.reindex_required`** naming `launchpad-<env>-memory`
   with its count.

### 8.8 Self-hosted demo-video media

The video library's recordings are **self-hosted on the console
host — no CDN**. nginx serves `/home/ubuntu/launchpad-media/` as `/media/` on the console
port (`infra/ec2/nginx-site.sh`): static files only, `autoindex off`, explicit MIME types
(`video/mp4`, `video/webm`, `text/vtt`, `image/jpeg` — Ubuntu's `mime.types` has no `text/vtt`
and `<track>` refuses captions served as anything else — plus `application/pdf` and
`text/html` for the library's workshop manuals, `docs/video-library.md` "Documents"), byte-range requests (nginx's
static default, `Accept-Ranges: bytes`), `Cache-Control: public, max-age=31536000, immutable`
and **no CORS headers** — the player fetches from the console's own origin. The directory is
**outside the git checkout**: `bootstrap-host.sh` creates it on first boot
(`install -d -m 0755 -o ubuntu -g ubuntu /home/ubuntu/launchpad-media`), and
`scripts/host-update.sh` never reads or writes it (every path it touches is under the
checkout; its ownership check lists `data/`, `config/`, the venvs, `frontend/dist`,
`frontend/node_modules`, `backend/app` and the owner's caches only). Path convention and the
origin rule: `docs/video-library.md` "Media hosting (CN build)".

**Rolling it onto a live host.** The `/media/` block reaches a running host through step 12 of
the next `host-update.sh` (the rendering differs → the diff is printed, `nginx -t`, one
`systemctl reload nginx`); a host without the media directory gets it by hand, exactly
as the bootstrap makes it:

```bash
sudo install -d -m 0755 -o ubuntu -g ubuntu /home/ubuntu/launchpad-media
```

**IAM — nothing to add.** The host's instance role reads and writes its own environment's
buckets and no other (§14), so a recording is staged through the environment's artifacts
bucket, `launchpad-artifacts-<ACCOUNT_ID>-<region>-<env>`, under the prefix `videos/` —
which no Agent's role reads. There is no separate bucket for this and no statement of its
own. This route is untested on a real host.

**Staging one recording** (producer machine → the environment's artifacts bucket → host).
One directory per revision; never overwrite a published revision — add a new one (the
year-long immutable cache would keep serving the old bytes to every browser that saw them):

```bash
# 1. producer machine (profile cn-northwest-1; the bucket is the environment's own)
REV=agents/20260101-v2                                # <section>/<YYYYMMDD-v2>
BUCKET=launchpad-artifacts-<ACCOUNT_ID>-cn-northwest-1-<env>
aws s3 cp ./first-agent.zh-CN.mp4 "s3://$BUCKET/videos/$REV/" --profile cn-northwest-1
aws s3 cp ./first-agent.zh-CN.webm "s3://$BUCKET/videos/$REV/" --profile cn-northwest-1   # optional
aws s3 cp ./first-agent.jpg        "s3://$BUCKET/videos/$REV/" --profile cn-northwest-1   # poster
aws s3 cp ./first-agent.zh-CN.vtt  "s3://$BUCKET/videos/$REV/" --profile cn-northwest-1   # captions

# 2. on the host (SSM session), as ubuntu — the pip-installed CLI v1 needs --region;
#    files land 0644 under ubuntu's umask 022, readable by www-data through the 0711 home
sudo -u ubuntu install -d -m 0755 "/home/ubuntu/launchpad-media/$REV"
sudo -u ubuntu aws s3 cp "s3://$BUCKET/videos/$REV/" \
  "/home/ubuntu/launchpad-media/$REV/" --recursive --region cn-northwest-1
sudo -u ubuntu chmod 0644 /home/ubuntu/launchpad-media/$REV/*

# 3. verify from anywhere the console is reachable: 206 + video/mp4 + Accept-Ranges + immutable
curl -ksI -H 'Range: bytes=0-99' "https://<console-host>:8443/media/$REV/first-agent.zh-CN.mp4"
curl -ksI "https://<console-host>:8443/media/$REV/first-agent.zh-CN.vtt"     # Content-Type: text/vtt
curl -ksI "https://<console-host>:8443/media/$REV/"                          # 403 — no listing
```

Then, as an administrator, enter `https://<console-host>:8443/media/<REV>/first-agent.zh-CN.mp4`
(and the `.webm` / `.jpg` / `.vtt` siblings) on the **Manage** tab of **Help → Video introductions** (`/v2/videos?view=manage`).
`<console-host>:8443` must be the host and port viewers use for the console (the NLB
address when they come through §9's NLB): the player requests media with
`crossOrigin="anonymous"`, so a URL on a different host is a cross-origin fetch that
`/media/` does not authorise. The backend's URL validator accepts a public IPv4 host with an
explicit port (`backend/tests/test_videos.py`) and refuses private /
loopback hosts, `http://`, query strings and non-media extensions. No backend restart and
no code change are involved in publishing a recording.

### 8.9 Unattended-upgrades reboot window

Left alone, a host reboots at an hour of Ubuntu's choosing — for example 02:04Z, which is
10:04 Beijing — once `unattended-upgrades` has installed a kernel update and
`Automatic-Reboot` fires at its default time. The security upgrades stay on; the reboot is
pinned to the maintenance window instead. `bootstrap-host.sh` writes
`/etc/apt/apt.conf.d/51-launchpad-upgrades` (sorted after `50unattended-upgrades`, so it wins)
with `Unattended-Upgrade::Automatic-Reboot "true";`, `Automatic-Reboot-Time "20:00"` (UTC =
04:00 Beijing) and `Automatic-Reboot-WithUsers "false"` (never while an SSM / SSH session is
open) — a plain overwrite of fixed content, idempotent, asserted by
`infra/tests/test_ec2_template.py`. The body is not re-run by `host-update.sh`, so **on a
host whose first boot wrote no such file the operator writes the same file by hand**:

```bash
sudo tee /etc/apt/apt.conf.d/51-launchpad-upgrades >/dev/null <<'APT'
// Launchpad-CN: reboot for unattended upgrades only in the maintenance window.
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "20:00";
Unattended-Upgrade::Automatic-Reboot-WithUsers "false";
APT
sudo chmod 0644 /etc/apt/apt.conf.d/51-launchpad-upgrades
sudo unattended-upgrade --dry-run --debug 2>&1 | grep -i reboot   # shows the effective settings
```

A pending reboot (`/var/run/reboot-required` present) then happens at the next 20:00 UTC with
no session open; the backend unit is `WantedBy=multi-user.target` and comes back on its own
(§8.1 step 14's health probe is the check).

The upgrade run itself (`apt-daily-upgrade.timer`) is not pinned, and it can restart the back
end, even twice within a minute. `systemctl list-timers
apt-daily-upgrade.timer` shows when it fires next, but not reliably: the timer has a
random delay (`systemctl cat apt-daily-upgrade.timer` shows its `RandomizedDelaySec`) and
can fire tens of minutes before the listed time. Keep an upgrade,
or a host-stack update that restarts the host, an hour clear of the listed time on both
sides.

### 8.10 Local build-directory retention

The package stage assembles every zip-based agent under the checkout's git-ignored
`data/builds/<agent name>/` (one directory per agent name, rebuilt on every build)
and without a bound it grows with every agent ever built, deleted ones included.
Two mechanisms bound it (`backend/app/deployer/build_dirs.py`), both
local-disk only and best-effort:

* **Agent delete** removes the agent's directory as the `build_dir` residue step of the delete
  report (between `registry_record` and `log_groups`; `deleted` with the byte count, `skipped`
  when there is none, `failed` with the reason — never blocking the delete).
* **Startup sweep** (before interrupted jobs are resumed, so no build is writing): directories of
  agents without a live ledger row go (a `deleted` row keeps its name reusable, not its scratch);
  each live agent keeps its newest `builds_keep_per_agent` directories; then the oldest go first
  until the root is under `builds_max_gb` GiB. One `launchpad.builds` INFO line (WARNING when a
  delete was refused) summarises counts and bytes — never a path:
  `build dirs: 66 scanned, 9 kept (1234567 bytes), 57 deleted (15000000000 bytes freed: 55 orphan, 0 over the per-agent keep, 2 over the total cap)`.

Operator keys of `config/launchpad.yaml` (or `LAUNCHPAD_BUILDS_*` in the environment; both
survive `make bootstrap`, which only rewrites the keys it owns):

| key | default | meaning |
|---|---|---|
| `builds_keep_per_agent` | `2` | newest directories kept per live agent (0–50). One directory exists per agent, so any value ≥ 1 keeps it; `0` purges the scratch of live agents too (the next deploy recreates it). |
| `builds_max_gb` | `10` | total cap for `data/builds` in GiB after the two rules above; the oldest directories go first. `0` = no cap. |

The sweep runs on every backend start, so applying a new value is `sudo systemctl restart
launchpad-backend` (§8.1 step 12 shape); read the one summary line with
`journalctl -u launchpad-backend --since -5m | grep "build dirs:"`. Dropping the directory of
a live agent is safe: the stage recreates it on the next deploy, and the deployed package is in
S3 (`agents/<name>/deployment_package.zip`), not here. The orphan check is by agent NAME across
all workspaces (the directory carries no workspace id).

### 8.12 Where the policy interceptor is attached — two settings

The back end attaches the gateway interceptor function where two of its settings say:
`policy_interceptor_subnet_ids` (two subnet ids) and `policy_interceptor_security_group_id`.
They are the host stack's outputs `PolicySubnetIds` and `PolicyInterceptorSecurityGroupId`.
Nothing is looked up by name or tag: the subnets are the VPC's — possibly the operator's
own — and carry no tag of ours. Without both, the `policy-interceptor` bootstrap stage
creates and changes no function and says which setting is missing.

* **A new environment** gets both with its other policy settings: `scripts/deploy_cn.py`
  reads the two outputs and `scripts/install_policy_host.sh` writes them into
  `config/launchpad.yaml`; the host acceptance check compares what the running back end
  holds with them.
* **A host that is already running and holds neither** has them written once, from the
  operator's machine, before the host is updated:

  ```bash
  cd backend
  uv run --frozen python ../scripts/host_interceptor_network.py plan  --config C --state S
  uv run --frozen python ../scripts/host_interceptor_network.py apply --config C --state S
  ```

  `C` and `S` are the config and state file the environment was deployed with. The tool
  reads the two outputs of the host stack the state file records (every host stack
  has them), asks the host what its `config/launchpad.yaml` holds, and — `apply` — merges
  the two settings into that file through SSM and reads them back; the file's other keys,
  owner and mode stay. Nobody copies an id by hand. The back end that is running ignores
  settings it does not know, so it is neither touched nor restarted, and the command can be
  repeated at any time (a host that already holds the stack's values is left alone). Exit
  status 0: the host holds both; 2: refused before anything was sent (the stack lacks the
  outputs or is not settled, the state file is another config's); 1: the command on the
  host failed or did not read back what was written.
* **`scripts/host-update.sh` checks first.** In its preflight — before the checkout moves,
  in a dry run too — it reads the two settings (the file, or the `LAUNCHPAD_`-prefixed
  variables of the environment file) on a host whose interceptor is on, and stops with
  "nothing was changed" and the command above when either is missing. Otherwise the update
  would leave the function as the previous release published it, under a hub that moved on.

## 9. Console NLB (fixed public IP)

The console gets a **fixed public entry** through a Network Load Balancer in front of the
environment's host: TCP passthrough on the console port (**8443**, no 80/443), **open to any
source IP** — the console sign-in is the only gate. `infra/ec2/launchpad-console-nlb.yaml` is
a second stack next to the host stack, deletable without touching the host. The host's own
Elastic IP and `AllowedCidr` rule stay exactly as they are — the NLB is an additional entry.

```text
browser (any IP)        → NLB on the console address :8443 (TCP passthrough) → host nginx :8443 (HTTPS, self-signed)
browser (AllowedCidr)   → host Elastic IP :8443                                   (the direct path)
```

**What the stack owns:** the internet-facing NLB mapped onto the host's single public subnet,
the NLB's security group, one TCP target group (`InstancePort` 8443, instance target, health
check `HTTPS GET /api/health` → 200 every 30 s, 2/2 thresholds,
`preserve_client_ip.enabled=false`, deregistration 30 s), one TCP listener on `ListenerPort`
(8443), and **one ingress rule on the host's security group** (`InstancePort` from the NLB
security group). No certificate is involved: the NLB forwards TCP and the host's self-signed
certificate terminates TLS — the browser trust step is the same as on the direct path.
Deletion protection off, access logs off, cross-zone off (one subnet). No IAM.

**What it does not own: the address.** The stack allocates no Elastic IP. The console's
address comes from the addresses stack (`platform/addresses/` at the repository root) and is
handed in as the required parameters `EipAllocationId` and `StaticIpAddress`
(`console_address` in the deploy config: the `ConsoleAllocationId` / `ConsoleIpAddress`
outputs of the addresses stack — the identity provider registers the console's redirect URI
and issues its certificate for that address before this stack exists). `scripts/deploy_cn.py`
first checks, read-only, that the allocation exists, is that address and is not in use by
anything else. Deleting or re-creating the NLB stack therefore neither moves the console nor
leaks an address.

**Access mode.** `AccessMode=OpenToInternet` (default, and what `scripts/deploy_cn.py`
passes) opens `ListenerPort` to `0.0.0.0/0` on the NLB security group — the only
world-reachable rule in the whole deployment. Consequences to keep in view: (1) the console
login is the only gate: people sign in at the identity provider, and the built-in
administrator's password is a generated secret (`users-and-ownership.md` §9.3); (2) the account's security monitoring
may flag an open port; (3) the `/v1` public API (a person's access credential) becomes reachable from
anywhere through the same port. `AccessMode=AllowedCidrs` needs
`AllowedCidrs=<1-4 comma-separated CIDRs>`: there is no default allowlist (rule
`AllowlistNeedsItsCidrs`), and the parameter's `AllowedPattern` refuses a fifth entry and any
`/0`, so opening the port is always the explicit `OpenToInternet` choice. Switching modes is an
in-place update of security-group rules.

**Client IP.** `preserve_client_ip.enabled=false` makes the host see the NLB's private address
instead of the client's, which is what lets the host's security group trust the NLB security
group alone. Trade-off: backend/nginx logs through the NLB show an address of the public
subnet, not the visitor;
the console records usernames, and the direct Elastic-IP path still logs real client IPs.

**ICP note.** 80/443 (and 8080) on a China-partition public endpoint may require an
ICP filing; 8443 works, so `ListenerPort` defaults to 8443 and the `Rules` block refuses
80/443/8080. **Idle timeout:** an NLB TCP flow idles out after 350 s; the console's turn streams
send a `heartbeat` event whenever nothing arrived for `HEARTBEAT_S = 1.0` s
(`backend/app/services/live_turns.py`), so SSE streams of any length stay alive.

**One stack per host.** The load balancer stands in the VPC and the public subnet the host
stack was given (a load balancer can only target instances in its own VPC). Each environment
has its own NLB stack, named `launchpad-cn-console-nlb-<env>`.

### 9.1 Create / update

`scripts/deploy_cn.py apply` creates the stack when the config says
`console_entry: "public_nlb"`, after the host stack: `VpcId` and `PublicSubnetId` are the
deployment config's parameters of the same names (the ones the host stack was given — the
host stack has no VPC or subnet of its own to be asked for), `InstanceId` and
`InstanceSecurityGroupId` are read from the host stack it owns; it passes the console
port and the configured address, tags the stack with this run's deployment token and waits.
A later `apply` with the same state file resumes it, and re-points the target at the new
instance when a host repair replaced it. It never touches an NLB stack its state file does
not own. There is no separate helper script and no default stack name.

### 9.2 Verify

`apply` does not report `platform_ready` until the NLB target is `healthy`, the public
`/api/health` answers 200 and an unauthenticated `/api/agents` answers 401. By hand:

```bash
CONSOLE_URL=$(aws cloudformation describe-stacks --stack-name launchpad-cn-console-nlb-<env> \
  --region cn-northwest-1 --profile cn-northwest-1 \
  --query "Stacks[0].Outputs[?OutputKey=='ConsoleUrl'].OutputValue" --output text)
curl -sk "$CONSOLE_URL/api/health"            # 200 - from any network in OpenToInternet mode
```

Expected: target `healthy` within ~1 min of `CREATE_COMPLETE`; `ConsoleUrl` =
`https://<console address>:8443`, the browser shows the host's self-signed certificate (same
trust prompt as on the direct path), sign-in works (`Secure` cookie, HTTPS origin), SSE turns
stream. `unhealthy` with `Target.FailedHealthChecks` means the NLB cannot reach 8443 on the
host — check the rule this stack added on `ConsoleSecurityGroup`. The `StaticIp` and
`EipAllocationId` outputs repeat the two parameters; the address itself belongs to the
addresses stack.

### 9.3 Delete (and the teardown order)

```bash
cd backend
uv run python ../scripts/delete_console_nlb.py --env <env> --stack-name launchpad-cn-console-nlb-<env>        # dry run
uv run python ../scripts/delete_console_nlb.py --env <env> --stack-name launchpad-cn-console-nlb-<env> --yes  # delete and wait
```

Both arguments are required, the stack name must end in `-<env>`, the reserved names
and the unsuffixed stack names are refused before any AWS call, and a stack that is not a
console NLB stack (it lacks that template's outputs) is refused as well. Without `--yes`
nothing is deleted.

**Order:** the NLB stack **first**, then (if at all) the host stack — the NLB stack owns the
rule on the host's security group, so deleting the host stack first fails on
`ConsoleSecurityGroup` still being in use (and its ENI stays in the public subnet, which
whoever owns the subnet could then not delete). **The console
address survives**: it belongs to the addresses stack and is not released by this script or
by `scripts/teardown.py`. `teardown.py` does not delete the NLB stack either: §7's teardown
must be preceded by this delete. Deleting the NLB stack leaves the host exactly as before
(its own Elastic IP, `AllowedCidr` rule and direct `ConsoleUrl` unchanged).

## 10. CI gate

There is no CI workflow. The gate is `make verify` (= `scripts/verify.sh`), run locally before
a merge, and optionally by the host update (`scripts/host-update.sh --verify`); the repository's root
`make verify` runs it as one of its sections.

## 11. Security headers & TLS

The console's browser security headers, its TLS settings and its certificate come from the two
files every host renders from (`infra/ec2/nginx-site.sh`, `infra/ec2/tls-cert.sh`), so nothing here
is hand-edited on a host. Without them nginx would answer with no browser security headers, HSTS
only on `/api` and `/v1` (the backend's middleware), its version banner, the distro's default
TLS 1.2 cipher list (static-RSA and CBC suites offered) and a certificate without a SAN.

### 11.0 The data pages — what nginx forwards to COA's entry

With the stack parameter `CoaEntryOrigin` set (`https://<entry address>:<port>`), the console
serves COA's data pages (`frontend/src/coa-shell/README.md`). **The browser holds no token
COA accepts**: a
data request carries the console's session cookie and nothing else, to the console's own
address; nginx asks the console's back end whether it may go and with which token, and only
then forwards it (`infra/ec2/nginx-site.sh`; `infra/tests/test_data_pages.py` runs these
rules against a real nginx with a stand-in back end and a stand-in entry):

| At the console's address | Goes to | Notes |
|---|---|---|
| `/runtime-config.json` | a file on the host | generated by `infra/ec2/data-pages.sh`: `region`; the two paths below a request goes to (`apiEndpoint`, `agentCoreEndpoint`) and the CA certificate's; and, only SHOWN on the MCP page, the entry's own MCP address, `authority` and `clientId`; `no-store` |
| `/api/coa/data/<rest>` | `<entry>/api/<rest>` | session required. The **raw** request URI — never decoded or re-encoded (the entry forwards `/api/` byte for byte); body ≤ 10 MiB, 60 s |
| `/api/coa/agentcore/serve/…` | `<entry>/agentcore/serve/…` | session required; unbuffered, 15 min read timeout |
| `/api/coa/files/<ticket>` | `<entry>/files/<ticket>` | session required. The one-time download tickets COA's API answers with (`/files/<ticket>`), redeemed by the pages under this prefix. GET / HEAD only, body ≤ 1k, served with `Content-Security-Policy: default-src 'none'; sandbox`; the entry's `Content-Disposition: attachment` and `no-store` pass |
| `/api/coa/authorize`, anything else under `/api/coa/`, `/coa/…`, `/files/…` | — | 404, nothing forwarded — not the entry's `/idp/`, not its MCP endpoint (an MCP client has no console session and talks to the entry itself) |
| `/questions/…`, `/downloads/…` | `<entry>`, same path | no session (public files of COA's site bucket). GET / HEAD only, body ≤ 1k, same sandbox policy, no credential forwarded, their own small pool of connections to the entry |

**Before a session-required request is forwarded**, in this order:

1. No session cookie, or one that does not look like a cookie the console issues
   (`<base64url>.<64 hex>` — so also the same cookie in quotes or with a backslash in it,
   which the back end would read as the same session) → `401 {"code": "auth.required"}` at
   once; the cookie sent twice → `400`. The back end is not asked.
2. The raw URI must start with the prefix and hold no `..` segment in any spelling
   (`%2e%2e`, `..%2f`, `..\`) → else `400`. nginx picks a location by the normalized path but
   forwards the raw one; the two cannot disagree. The public prefixes obey the same rule.
3. The one limit applied before the back end is asked is per cookie value: 20 requests/s
   (bursts of 60) → `429 {"code": "data_pages.too_many_requests"}` with `Retry-After`.
   Nothing is counted for everybody together at this point: a counter that is used up
   before nginx knows who is asking can be used up by people who are not signed in. A
   request that fails the session check spends its own cookie value's allowance, nobody
   else's. (Variables `LAUNCHPAD_COA_*` at the top of `nginx-site.sh`.)
4. `auth_request` → the back end's `GET /api/coa/authorize` (`services/data_pages.py`), a
   subrequest without the body. It answers from the ledger, per request: the session is
   valid (the account approved, not disabled, not expired, not signed out); the account is
   a person at the identity provider (the built-in administrator: `403
   data_pages.no_identity`); the request is the console's own (`Sec-Fetch-Site` must be
   `same-origin` when present, `Origin` the console's when present, and anything but
   GET / HEAD must carry `X-Launchpad-Data: 1`, or `retry` on the page's one repeat of a
   request the entry answered 401 → else `403 data_pages.cross_site`). Then it
   names a short-lived access token of exactly that person — traded with the refresh token
   their sign-in left server-side, for the optional client scope `coa-console` of
   `launchpad-web`, cached in memory per session, renewed two minutes before it ends,
   served only while the sign-in it was traded from is still kept, and passed over for
   that repeat —
   in a response header that nginx turns into the forwarded request's `Authorization`.
   Whatever the client sent as `Authorization` is gone. A second header names the account
   the session belongs to (`X-Coa-User`, the ledger's user id; like the token it never
   reaches a browser). Refusals come back as JSON
   `{code, message}`; an answer that cannot be had is `503 data_pages.unavailable` — and
   a provider that hangs does not hold the console: the back end waits 3 s for it, then
   asks nobody for 5 s (every data request is 503 at once, cached tokens are still
   served), and at most 16 requests wait for it at one time, one more is 503 at once; a
   sign-in older than the console's access to the data service is `401
   auth.sign_in_again` (the console then shows its sign-in page; nobody is signed out).
5. In flight per **account** — counted after step 4, by the account the back end named,
   so signing in several times or respelling a cookie does not multiply it: 12 requests
   at a time, of which 4 may be question answering (one answer may take 15 minutes); one
   more is the `429` of step 3. A request for which the back end named no account is not
   forwarded (`503`).
6. At most 200 connections to the entry for all users together (32 more for the public
   files) — counted after step 4, so only signed-in users can fill them, and none of them
   alone; one more is the `503` below.

The token never travels towards the browser: `/api/coa/authorize` is 404 from outside, the
back end answers it only to nginx's subrequest (the marker header is cleared on every client
request), and the header that carries the token is hidden on everything the back end answers
through `/api/`. Never forwarded to the entry: the console's cookies, the console's own
marker header, and headers a client could write to pose as something upstream of the entry
(`X-Forwarded-*`, `Forwarded`, `X-Real-IP`, `X-Coa-*`, `x-apigw-api-id`,
`X-Amz-Security-Token`, `X-Amz-Date`, `X-Amz-Content-Sha256`).

That is every path the pages request at the console's address. Uploads go straight to S3
with presigned URLs. The pages never call the identity provider.

**When the entry cannot be reached** — it refuses the connection or closes it at once (how
it sheds load at its connection limits), or its certificate does not check out — the user
gets `503` with `Retry-After: 5` and `{"code": "DataServiceUnavailable", "message": …}` (one
sentence, Chinese and English) instead of nginx's bare 502 page; no answer within the read
timeout is a `504` with `DataServiceTimeout`. Whatever the entry itself answers, 502 and 503
included, passes unchanged. The reason is in `/var/log/nginx/error.log`.

**Long silent answers.** Question answering may say nothing for up to 780 s before the first
word. Three things keep such an answer alive: the 15-minute read timeout above; the entry's
own TCP keepalive on the leg between the host and the entry; and `so_keepalive=60s:20s:3`
on nginx's listening socket for the leg between the browser and the host — the console's
load balancer drops a TCP flow that carries nothing for 350 s (its default; AWS's advice is
keepalive below that, not a longer timeout, which would also have to be matched on the
instance's network interface), and the kernel's probes reset that timer. The same probes
free the connections of clients that vanished. Idle connections to the entry are closed
after 50 s, before the entry's own 60 s.

One upstream, written into the site file: nothing in a request selects where it goes. The
entry's certificate is verified against the entry CA (`/etc/ssl/launchpad-entry-ca.pem`, the
CA unified sign-in already put on the host; the name checked is the entry's host — the entry
CA issues certificates whose subject is the address). The console's cookies are never
forwarded, a `Set-Cookie` from the entry is never passed back, and the entry's own copies of
the security headers are replaced by the console's.

**Where the settings live.** The template writes `CoaEntryOrigin` and `DataPagesClientId`
(default `coa-mcp-cli`, the client the MCP page shows) into one SSM parameter, `/launchpad/<EnvName>/data-pages` (a String; the
instance role may read exactly this one). `infra/ec2/data-pages.sh` reads it at first boot
and on every `scripts/host-update.sh` (just before step 12), and writes
`/etc/nginx/launchpad-data-pages/{runtime-config.json,data-pages.env}` — each only when
changed; the nginx step then re-renders the site. So nothing is added to UserData, and a
changed origin reaches a running host with its next update. No parameter: no data pages
(files of an earlier configuration are removed). A read that fails, or settings that are not
an https origin and a client id, change nothing and are a WARNING.

**What COA has to provide:** at the identity provider, on `launchpad-web`, the optional
client scope `coa-console` whose audience mapper adds the audience `coa-console` to the
access token (the console asks for the scope at sign-in only while the provider's metadata
lists it, so a console updated before its provider keeps signing people in and the data
pages answer `503 coa.delegation_misconfigured`); the entry must accept, on `/api/`,
`/agentcore/serve/` and `/files/`, an access token of this realm whose audience contains
`coa-console` and whose authorized party is `launchpad-web`, and must admit the host's
public address; buckets the browser uploads to must allow the console's origin (CORS).
All console users reach the entry from ONE address
(the host's), so the entry's per-address connection limit is shared by everyone using the
data pages; the limits above keep the console below it.

**The back end sends one request itself, a grant by login name.** A data domain's
Permissions page that cannot read the console's accounts (a data domain's owner who is not
a console administrator) cannot tell whether a login name's account has a mailbox. The
entry knows the person by the address on their token. So such a grant goes to
`POST /api/data-grants/{namespace_id}/by-login` (`services/login_grants.py`, the route in
`docs/api.md`). The back end finds the active account with that login name in the ledger.
It posts the page's `CreateGrant` to `<entry>/api/namespaces/{namespace_id}/grants` with
the account's address as the principal and the caller's token from `token_for` above, and
trades once more on the entry's 401, as the pages' retry does. The entry's origin comes from
the same `data-pages.env` nginx is rendered from (`Settings.data_pages_dir`). The entry CA is
`oidc_ca_bundle`, the same file. The request leaves from the host's own address, as nginx's
do, with no proxy, and a redirect is not followed. COA decides the grant as it decides the
page's own. Only COA's 201 with the grant it wrote counts as granted. The answer is
`{granted: true}` and nothing of COA's answer, since the grant and its id (COA builds it
from the key) both name the principal. For a login name no active account has, the back
end posts a `CreateGrant` without a principal and a role, as the caller. The entry asks the
authorizer before it reads a body (`coa_entry.api_auth`), so a caller who may not grant there
gets the authorizer's 403, the same as for a known name. A caller who may grant gets the
handler's 400, written before any table is touched, and the back end answers 422. On COA's
side such a call leaves the authorizer's decision line and the entry's request line with
status 400 or 403, and no grant. Every call counts, 30 per account in ten minutes, and is a
line of the `launchpad.data_grants` log.

### 11.1 What nginx sends (`infra/ec2/nginx-site.sh`)

Every response of every location (`/api/`, `/v1/`, `/assets/`, the SPA) carries, on every status
code (`always`, so a 401 or 404 is covered too):

| header | value | why |
|---|---|---|
| `Content-Security-Policy` | enforced, explicit allowlist — table below | XSS / injection containment |
| `X-Frame-Options` | `DENY` | legacy twin of `frame-ancestors 'none'` |
| `X-Content-Type-Options` | `nosniff` | no MIME sniffing of chunks or member uploads |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | CloudWatch / docs deep links learn the origin, never the path |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=(), payment=()` | the console uses none; clipboard is deliberately **not** restricted (copy buttons) |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` (TLS site only, no `preload`) | pins HTTPS from the first navigation; the backend's own `hsts` middleware stays for the dev proxy and nginx hides that upstream copy so a response carries exactly one |

Also: `server_tokens off` (no `nginx/x.y.z` banner), and on the TLS site `ssl_protocols TLSv1.2
TLSv1.3` with `ssl_ciphers` = the six ECDHE + AEAD suites (`ECDHE-{ECDSA,RSA}-AES{256,128}-GCM`,
`ECDHE-{ECDSA,RSA}-CHACHA20-POLY1305`), `ssl_prefer_server_ciphers on` — forward secrecy only, no
CBC, no static RSA, no ARIA / Camellia. TLS 1.3 suites are nginx's fixed AEAD set.

**CSP, directive by directive** — each source is a need read from the bundle, not a guess:

| directive | sources | needed by |
|---|---|---|
| `default-src` | `'self'` | fallback for everything not listed |
| `base-uri` / `form-action` | `'self'` | no `<base>` hijack; forms submit to the console only |
| `object-src` / `frame-src` / `frame-ancestors` | `'none'` | no plugins; the console frames nothing and may not be framed |
| `script-src` | `'self' 'wasm-unsafe-eval'` | Vite's hashed chunks; the DCV live view (Governance → Tools → browser) decodes video with WebAssembly — there is no `eval` / `new Function` anywhere in that SDK. No third-party script host |
| `style-src` | `'self' 'unsafe-inline'` | Cloudscape and the DCV SDK inject `<style>` elements and `style=""` attributes — the one concession |
| `font-src` | `'self' data:` | bundled `@fontsource` files |
| `img-src` | `'self' data: blob: https:` | inline SVG data URIs, screenshots / canvases, video posters: `/media/` is served from this host, and `https:` is allowed because a library entry may name another https host the operator runs |
| `media-src` | `'self' blob: https:` | the video library plays `<video>` / `<track>` from `/media/` on this host, or from another https host the operator runs that a library entry names |
| `connect-src` | `'self' data: https://*.amazonaws.com.cn wss://*.amazonaws.com.cn` | same-origin `fetch` + SSE (chat, the data pages); embedded `data:` decoder bytes; the AWS endpoints of the China partition — the DCV live view opens a presigned `wss://` stream on the AgentCore endpoint, the data pages PUT / GET presigned S3 URLs. No whole scheme: a page script cannot send what it reads to an arbitrary host. Not listed, because the browser never fetches them: the identity provider (navigations only) and COA's entry (reached through this origin) |
| `worker-src` | `'self' blob:` | DCV decoder workers (same origin under `/nice-dcv-web-client-sdk/`) |
| `manifest-src` | `'self'` | — |

Hermetic tests: `infra/tests/test_nginx_site.py` asserts the block in every location, the CSP
directives above, HSTS on the TLS site only (and hidden from the upstream), `server_tokens off`,
the cipher list, and — where a local `nginx` exists, as on the gate hosts — that the real binary
accepts both renderings (`nginx -t`).

The gate does not run the policy against a built bundle in a browser. The sources for the
DCV live view and for CDN video playback are read from their code, not exercised: both need
AWS or library data.

### 11.2 Applying it to a running host

The site reaches a host through `scripts/host-update.sh` step 12 (§8.1): the next update renders
the new site, prints the diff, runs `nginx -t` and reloads nginx; nothing else to do. Verify:

```bash
curl -sk -D - -o /dev/null https://<console-ip>:8443/ | grep -iE 'content-security|x-frame|nosniff|referrer|permissions|strict-transport|^server:'
curl -sk -D - -o /dev/null https://<console-ip>:8443/api/capabilities | grep -ic strict-transport   # 1, not 2
openssl s_client -connect <console-ip>:8443 -tls1_2 -cipher 'AES256-SHA' </dev/null 2>&1 | grep -c 'handshake failure'   # 1: static-RSA CBC refused
```

Rollback is the step-12 mechanism itself: `/etc/nginx/sites-available/launchpad.prev` holds the
previous site; `install -m 0644 launchpad.prev launchpad && nginx -t && systemctl reload nginx`.

### 11.3 The self-signed certificate — `infra/ec2/tls-cert.sh`

`bootstrap-host.sh` calls
`infra/ec2/tls-cert.sh --out-dir /etc/nginx/launchpad-tls --san IP:<this host's IPv4>` so the
certificate carries `subjectAltName = DNS:launchpad.internal, IP:<address>` (modern clients ignore
the CN). The Elastic IP is associated by a separate CloudFormation resource and the console NLB's
address (§9) is never known at first boot, so the boot-time SAN may be the pre-EIP address.
**A host whose certificate lacks the SAN**, or names the pre-EIP address, keeps it until an operator regenerates it — the cert is
read from disk by nginx only, so this is a reload, not a redeploy:

```bash
# on the host, inside the SSM session
cd /home/ubuntu/launchpad
sudo infra/ec2/tls-cert.sh --force --san IP:<PUBLIC_IP>,IP:<PUBLIC_IP>     # EIP, NLB IP — deploy-time values
sudo nginx -t && sudo systemctl reload nginx
openssl s_client -connect 127.0.0.1:8443 </dev/null 2>/dev/null | openssl x509 -noout -ext subjectAltName
```

`--san` takes `DNS:name` / `IP:addr` entries (bare host names and addresses are prefixed
automatically; comma-separated lists and repeats are fine), `--print` shows the extension without
writing anything, and without `--force` the script refuses to replace an existing key pair (exit 3).
Browsers that imported the previous certificate must import the new one. Nothing is committed:
the key pair exists only on the host (`infra/tests/test_tls_cert.py` also asserts no `.pem` is
tracked). An ICP-registered domain with an imported or ACM certificate remains the real fix
(80/443 stay closed).

### 11.4 Troubleshooting

- **A console page is blank, a feature stopped working, and DevTools shows `Refused to load … because it violates the following Content Security Policy directive`** — a resource the enforced CSP does not list. Read the directive and the blocked URL from the message, add the source to the directive table in `infra/ec2/nginx-site.sh` (one place; the test in `infra/tests/test_nginx_site.py` pins the lists, so update both), run `host-update.sh`. The usual suspects are a new third-party CDN (a `script-src` / `style-src` host), a new iframe (`frame-src` is `'none'` on purpose) or a new WebSocket endpoint on a non-`wss:` scheme. The browser live view fits the directives above; it also needs outbound internet from the client to the AgentCore endpoint (DCV).
- **After the host update the console is unreachable and `nginx -t` complains** — step 12 restores `launchpad.prev` itself and warns (§8.1); if nginx was reloaded onto a bad site anyway, restore it by hand as in §11.2.
- **Two `Strict-Transport-Security` headers on `/api/*`** — the upstream copy is no longer hidden: the proxy location lost its `proxy_hide_header`; re-render.

## 12. Host state — data volume, termination protection, no backup

A root disk is deleted with its instance. This section is what keeps a host's state off
it, and what it costs when that state is lost:
**the ledger has no backup** (§12.3).

### 12.1 What state a host holds — the inventory

| On the host | What it is | Can it be written again from elsewhere? | Where it is kept |
|---|---|---|---|
| `data/launchpad.db` | the SQLite ledger: users, agents, deployments, jobs, chat sessions and messages, access-credential hashes, model registry, policy rows | **no** — this is the state | data volume, the only copy |
| `data/session_secret`, `data/admin_session_generation` | signs session cookies; the built-in administrator's sign-out counter | no (losing them signs everyone out and re-derives the A2A actor keys) | data volume, the only copy |
| `data/cdk-pending` | CDK changes an update skipped | no | data volume, the only copy |
| `data/backend-tree` | what the backend was last restarted on: the Launchpad subtree and a digest of the files it reads when it starts (`host-update.sh` steps 5, 13 and 14, §8.1) | yes — the next update that restarts writes it again; without it an update restarts | data volume (it lives under `data/`). It outlives the instance with the volume: a host rebuilt on the same data starts its backend on the code it checked out, but the first boot of a new instance removes it (and `data/build-info.json`) before it starts its own backend — what an earlier instance wrote down about its process is not about this one — so the first update of a rebuilt host restarts |
| `data/builds/`, `data/.uv-cache`, `data/.npm-cache`, `data/locks/` | agent build directories, caches, lock files | yes (rebuilt on demand) | data volume (they live under `data/`) |
| `/home/ubuntu/launchpad-media/` | self-hosted demo-video files, staged by hand (§8.8) | only by staging them again | data volume (keep the sources) |
| `config/launchpad.yaml` | resource ids the bootstrap found or created, policy settings | yes — `make bootstrap` and `deploy_cn.py apply` write it again | root disk |
| `/etc/launchpad/env`, `/etc/launchpad/bootstrap.env` | the administrator's password, the login client's secret, names and addresses | yes — first boot reads them from SSM, Secrets Manager and the stack's parameters | root disk, on purpose (a copy that outlived its instance would be stale) |
| `/etc/nginx/launchpad-tls/`, `/etc/ssl/launchpad-entry-ca.pem` | console certificate and key, entry CA | yes — Secrets Manager / SSM at first boot | root disk |
| `/etc/launchpad-policy-engine/`, `/var/lib/launchpad-policy-engine/` | engine key, the engine's policy store and local audit lines | yes — the key from S3 at install; the store is re-installed from the ledger by the reconciler (startup + every 300 s); every decision is also a ledger row and a CloudWatch line | root disk |
| nginx site, systemd units, toolchain | rendered / installed | yes | root disk |

So: **the data volume holds `data/` and the media directory, and there is no second copy
of either.** Nothing else on a host is state.

### 12.2 The pieces

* **Host state stack** `launchpad-cn-host-state-<env>` (`infra/ec2/launchpad-host-state.yaml`):
  an encrypted gp3 volume (30 GiB by default) and the permissions boundary of the roles
  the host makes, `launchpad-role-boundary-<env>` (§14: an Agent's role outlives a host
  too) — nothing else. Both are kept when the stack is deleted (`RetainExceptOnCreate`:
  only a failed FIRST creation removes them). The volume's availability zone is the
  stack's `AvailabilityZone` parameter, without a default: `deploy_cn.py` reads the zone of
  the host's subnet (`PublicSubnetId`) and passes it — a volume attaches only within its
  own zone — and refuses to build a host on data that is in another zone than that subnet.
  A state stack that exists is never given another zone: `host_stack_update.py` reads the
  zone its volume is in from the stack itself (§12.5).
  `deploy_cn.py` creates the stack before the host stack and turns its termination
  protection on.
* **Host stack**: takes `DataVolumeId` (the state stack's output — never a config value)
  and attaches the volume (`Instance.Volumes`, `/dev/sdf`). It creates no volume: deleting
  the host stack, or the instance, detaches the volume and leaves it.
* **First boot** (`infra/ec2/data-volume.sh`, called by `bootstrap-host.sh` right after
  the environment guard, before anything is installed): reads the volume's id from the
  stack's own parameters (UserData has no room for it), waits up to 10 minutes for the
  device (found by its serial = the volume id), and then **either** uses the Launchpad
  filesystem that is already there **or** formats a volume that was never formatted.
  "Never formatted" is not read off the disk — a new encrypted EBS volume does not read
  as zeros, so a new volume and one whose filesystem is damaged look the same — but off a
  record kept outside it: right after formatting, the host writes the tag
  `launchpad:formatted` on the volume (the instance role may read volumes and tag this
  one volume with this one key). No record and nothing `blkid` recognises (asked twice):
  formatted and recorded. A record and nothing recognisable: **refused**, never formatted
  again — §12.3. A Launchpad filesystem without a record (a boot that stopped
  between the two): used as it is, and recorded. Another filesystem, a record that cannot
  be read, a volume marked for another environment: the boot stops with `FAILURE`. Mounted at `/var/lib/launchpad-state` by UUID (`nofail`), with `data/` and
  the media directory bind-mounted onto it. The backend unit has
  `RequiresMountsFor=` and `AssertPathIsMountPoint=` on `data/`: without the volume it
  does not start, instead of starting on an empty ledger on the root disk.
* **Termination protection**: not in the template (a protected instance cannot be
  removed by the rollback of its own failed creation). `deploy_cn.py apply` turns it on
  for the state stack, the host stack and the instance once each is complete, and reads
  each back; `platform_ready` is not reported otherwise.

### 12.3 There is no backup — a failed update, a lost ledger

The ledger has no backup, and the answer to
a ledger that is lost or broken is **to deploy the console again from code**. Nothing
copies the ledger, on the host or off it; whoever wants a copy before a risky
change takes one by hand (`Connection.backup` of Python's `sqlite3` module, run as the
checkout owner with the back end's own interpreter — the host has no `sqlite3` command —
never `cp` of a ledger the backend is writing).

**A failed update.** `host-update.sh` cannot take the ledger back, and does not say it
can. What an update has changed when it stops, by step (§8.1):

| Stopped | The checkout | The ledger | The running backend |
|---|---|---|---|
| in steps 1–4 | unchanged | unchanged | the previous code, still serving |
| in steps 5–9 | the new commit (dependencies, console bundle and — with `--with-cdk` — the CDK stacks as far as the step got) | unchanged | the previous code, still serving |
| in step 10 or later, before the restart | the new commit | **migrated by the new code** (`bootstrap.py` opens it: columns added, tables and rows the new code does not keep removed) — there is no copy of what it was | the previous code, still serving, now on the migrated ledger |
| at the restart or the health check (13–14) | the new commit | migrated | the new code, or not running |

The way out is forward: fix what the failing step reported and run the same command
again — every step is idempotent. Going back with `--ref <the previous tag>` takes the
code, its dependencies and the console bundle back and **not** the ledger: the older
backend then starts on a ledger a newer version has migrated, which works only as far
as that migration was additive. It is a code rollback, not a restore.

**When the ledger is lost or cannot be repaired: deploy again.** What that loses — it is
everything the console itself knows:

* the console's accounts: approvals, validity, roles that were set by hand, permissions,
  environment grants. People still exist at the identity provider; they sign in again,
  arrive as `pending` and are approved again (members of the provider's administrators
  group are administrators again at their next sign-in);
* every agent's record — its spec and versions, deployments and job logs — and with them
  the console's knowledge of the AgentCore runtimes it created: **those runtimes, their
  log groups and per-agent roles stay in the account with nothing naming them** and have
  to be removed (below);
* model providers, models and the model roles (the keys in SSM stay where the operator
  created them; the ones the console wrote are removed by the teardown);
* conversations, `/v1` access credentials (every program pairs again), evaluation data —
  datasets, evaluators, runs, scores, online configurations — policy engines, policies
  and gateway attachments, local registry records, connections, memory records, announcements, the audit journal;
* the session secret: everybody is signed out.

The steps (untested on a real environment):

1. While the old console still answers, delete its agents there, so that their runtimes
   go with them. When it does not, the runtimes are found by name afterwards and the
   ones that cannot be told apart are left.
2. Take the Launchpad half of the environment down: `scripts/delete_console_nlb.py`,
   then `scripts/teardown.py --env <env>` (`--dry-run` first), with termination
   protection turned off explicitly for the host stack and the instance, and only after
   COA's entry no longer trusts the host's address (the deployment guide,
   `docs/deployment-guide/uninstall.md`).
3. **The data volume still holds the old ledger**, and a host created with
   `host_rebuild: true` uses it as it is (§12.4) — right when only the host was lost,
   wrong when the ledger is what is broken. For an empty ledger remove the state stack
   as well (turn its termination protection off, delete it, then delete the retained
   volume by its id after reading its `launchpad:env` tag) and deploy without
   `host_rebuild`, as a first deployment.
4. Deploy the console again (`deploy_cn.py plan` / `apply`, model providers, one agent),
   then the steps that follow a rebuilt host or gateway role: the host's address to
   COA (phase 1), and the data service's wiring of the gateway when `launchpad-base-<env>`
   was rebuilt (the deployment guide, `docs/deployment-guide/install.md`).

### 12.4 A new host on the same data ("replacing the instance")

An instance is never replaced inside its stack: the replacement could not attach the
volume its predecessor still holds, and `host_stack_update.py` refuses such a change
set. A new host — failed hardware, a newer image — is a **new host stack on the same
state stack**:

1. Stop the backend (`sudo systemctl stop launchpad-backend`): the ledger is then at rest
   on the volume. There is no other copy of it (§12.3).
2. Turn termination protection off, explicitly, for the host stack and the instance;
   `scripts/delete_console_nlb.py`; delete the host stack. The state stack and its
   volume are not touched.
3. In the config add `"host_rebuild": true` (and `parameters.AmiId` only to choose an
   image; left out, the newest is looked up once). Use a **new** state file.
   `deploy_cn.py plan` then shows the existing state stack and its volume as free;
   `apply` creates the host on it. The first boot finds the filesystem and uses it as it is.
4. Sign in and look: the accounts and agents are the ones the old host left.
5. The host's own Elastic IP: with `host_address` in the config the new host is on the
   same address as the old one (it is the addresses stack's, the host stack only
   associates it), and COA needs nothing. A host stack that owned its address
   (§8.2 "Elastic IP") released it when it was deleted in step 2:
   **before step 3**, take the host's address from the addresses stack
   (`platform/addresses/addresses.py add-host-address`), put it into the new config as
   `host_address`, and redo COA phase 1 with it as `SCL_LAUNCHPAD_HOST_ADDRESS` —
   `deploy_cn.py` refuses to create a host from a config without `host_address`.

Without `host_rebuild`, `deploy_cn.py` refuses an environment whose state stack or CDK
stacks already exist — a first deployment never adopts data by accident.

### 12.5 In-place changes: `scripts/host_stack_update.py`

```bash
cd backend
uv run python ../scripts/host_stack_update.py plan  --config C --state S --stack host --set AllowedCidr=198.51.100.0/24
uv run python ../scripts/host_stack_update.py apply --config C --state S --stack host --set AllowedCidr=198.51.100.0/24
uv run python ../scripts/host_stack_update.py apply --config C --state S --stack nlb \
    --set AccessMode=AllowedCidrs --set AllowedCidrs=198.51.100.0/24,203.0.113.7/32
uv run python ../scripts/host_stack_update.py apply --config C --state S --stack host --current-template
uv run python ../scripts/host_stack_update.py apply --config C --state S --stack state --current-template
```

Every parameter keeps its previous value except the ones named (`host`: `AllowedCidr`,
`IdentityProviderCidr`, `CoaEntryOrigin`, `DataPagesClientId`; `nlb`:
`AccessMode`, `AllowedCidrs`, `IdentityProviderCidr`). The update is a change set that
is read first: replacing or removing the `Instance` is refused whatever flag is passed;
modifying it in place needs `--allow-instance-change`; replacing or removing another
resource needs `--allow-replace <LogicalId>`. A change of the instance's `UserData`
alone is a stop and start, not a replacement, and is allowed with the same
`--allow-instance-change`; an inline policy the change set adds and the role already has
is refused, or replaced with `--replace-role-policy <LogicalId>` (both in §8.2). `plan`
deletes the change set; `apply` executes it, waits — a rollback is waited out — then reads
back, whatever the outcome, that the instance id is unchanged and that termination
protection is on. Exit status: 0 done or nothing to change, 1 the change set was refused,
2 refused before any change set, 3 executed and not completed (rolled back: the stack is
what it was). A stack in `UPDATE_ROLLBACK_COMPLETE` is updated like a complete one. A
change set without one resource change is told apart, by `plan` and `apply` alike: when the
template and every parameter value are word for word the stack's it prints `no changes`,
deletes the change set and executes nothing; when only the template's text differs (a
description, an output's wording) or a value no resource reads, it prints `0 resource
changes` with what the update replaces, and `apply` executes it — the stack then carries
the template it was given. (The comparison is with the template as CloudFormation gives it
back, in which every character outside ASCII reads `?`.) An NLB access change is recorded in the state file (`nlb_access`), so
a later `deploy_cn.py apply` agrees; put it into the config's `console_access` as well
(`{"mode": "AllowedCidrs", "allowed_cidrs": [...]}`), which is what a rebuilt
environment's NLB is created with. `AllowedCidr` (host stack) is who may reach the
host's own address; the NLB's `AllowedCidrs` is who may reach the console's public one.

`--stack state` is the state stack (§12.2). It is updated with `--current-template` only,
takes no `--set` and no `--allow-*` flag, and only ever gains a resource this way: a change
set that modifies, replaces or removes anything the stack keeps — the volume, the boundary
— is refused. It is how a state stack without the permissions boundary gets it
(§14.4); afterwards the script reads back that the stack is still protected, names the
same data volume and has the `RoleBoundaryArn` output. Nothing leaves the stack this way,
not even as retained. The state template's `AvailabilityZone` parameter, the zone of the
data volume (§12.2), is one such a stack may lack.
The script fills it itself — the stack's `DataVolumeAvailabilityZone` output, checked
against the volume in EC2 — because a volume cannot move and there is no other value to
give. Whatever a change set then makes of the volume (the zone is the same value, written
as a parameter instead of by the template), the rule above stands: a `DataVolume` row of
any kind is refused, and nothing is executed.

CloudFormation does make a row of it. For a state stack whose own template wrote the zone
itself, the ordinary reading of the change set lists `Modify DataVolume`, replacement
`False`, for the property `AvailabilityZone` (a parameter reference, and a direct
modification it marks as dynamic); the same change set read with
`IncludePropertyValues`, which compares values, lists nothing. The state stack is judged
by the ordinary reading alone — unlike the conversion of a host stack that owns its
network (§8.2), which has to execute a change set the ordinary reading over-reports and
therefore reads both and sets a stack policy first, this path has no update it must carry
out — so `plan` and `apply` end with status 1, the change set is deleted and the stack is
untouched. **Such a state stack is not brought onto this checkout's template, and
nothing needs it there.** An existing state stack is only ever read: `deploy_cn.py`
(also for a new host on the same data, §12.4) and `host-update.sh` take its outputs —
`EnvName`, `DataVolumeId`, `DataVolumeAvailabilityZone`, `RoleBoundaryArn` — which it has
with the same values under either template, and the boundary policy it holds is the
document this checkout's template holds. Its own template is never applied to it again,
so the expression that template holds for the zone is not evaluated a second time. A
state stack created from a template that takes the zone keeps the parameter's value
like every other and has no such row.
Letting the volume's row through when the property-level reading lists nothing for it
would need that reading, a stack policy on the volume as the brake at execution and one
real run on a stack made for the purpose: it is not done here.

`--template-file PATH` (host stack only) applies the template in that file instead of
this checkout's: the way back to an earlier release's host template, with this release's
script and every refusal above. A parameter that template requires and the stack no
longer has is named with `--set` (nothing else beyond the list above is), and a resource
the way back removes with `--allow-replace`. §14.4 step 4 uses it.

### 12.6 Rotating the built-in administrator's password

```bash
# 1. anywhere with the right: a generated secret into the host stack's ConsolePasswordParameter
aws ssm put-parameter --name <ConsolePasswordParameter> --type SecureString --overwrite \
  --value "$(openssl rand -base64 30)" --region cn-northwest-1
# 2. on the host
sudo scripts/rotate-admin-password.sh            # --dry-run reads and checks only
```

A host reads the parameter once, at first boot; `host-update.sh` never re-reads it. The
script reads it with the instance role, applies the backend's production rule (≥ 20
characters, ≥ 8 different, two kinds, not the user name), rewrites the one
`LAUNCHPAD_AUTH_PASSWORD=` line of `/etc/launchpad/env`, restarts the backend and proves
the result: the new password signs in (200), the old one does not (401). A backend
that does not come back healthy gets the previous file back. Administrator sessions
opened with the old password end at the restart (the cookie carries a digest of the
password); identity-provider accounts and `/v1` access credentials are untouched. The password is
never printed or passed on a command line.

### 12.7 Not verified on a real account — check these the first time

Everything above is covered by hermetic tests (`infra/tests/test_host_state.py` runs
`data-volume.sh` against image files with the real `blkid` / `mkfs.ext4`; the deployment
side is stubbed). What only a real account shows — items 1 to 3 and the first half of 5
hold on a real deployment, the rest is untested:

1. **`Instance.Volumes` timing**: the
   volume is `attached` about 15 seconds after the instance reaches `running`, long
   before the first boot looks for it, with `DeleteOnTermination` false.
2. **The device's serial is the volume id**: `lsblk` shows
   `vol…` (no dash) for `/dev/nvme1n1` on `m7g.large`.
3. **`RetainExceptOnCreate`**: the state stack reaches
   `CREATE_COMPLETE` in about a minute and its termination protection reads back as on.
3a. **What a new volume looks like** — the reason for the
   `launchpad:formatted` record: a new encrypted EBS volume is **not** all zeros (first
   4096 bytes zero, then random-looking data; `blkid -p` exits 2). To check on a real host: the tag read
   (`ec2:DescribeVolumes`) and the tag write (`ec2:CreateTags` under the
   `aws:TagKeys` condition) with the instance role.
4. **`AssertPathIsMountPoint` / `RequiresMountsFor`** behave on Ubuntu 24.04 as intended:
   reboot the host once and confirm the backend starts only after the bind mount.
5. **Termination protection read-back**: `describe-instance-attribute
   disableApiTermination` after `modify-instance-attribute`; then try (and expect a
   refusal of) `delete-stack` on the host stack.
6. **The rebuild of §12.4 on a volume that already holds a ledger is untested.** Known risks to look at:
   the ops role is deleted and created again under the same name, so every trust or key
   policy that names it (the memory-admin role of `launchpad-memory-domain-<env>`, the
   gateway role's interceptor grant) may hold a stale principal — run
   `scripts/bootstrap.py --check-memory-admin` on the new host; the retained
   `PolicyPrincipalKey` of the old host stack stays behind as an orphan; the host's own
   Elastic IP changes. Rehearse it on a throwaway environment name before it is needed.
7. **`host_stack_update.py`**: the change-set fields it reads (`Replacement`,
   `Action`, `Details[].Target.Name`), and the "no changes" status reason, against a real
   stack; and executing a change set without a resource change (the template's text
   alone): CloudFormation answers such a change set as complete and executable, the
   execution itself is unverified.
8. **Deploying again after a lost ledger (§12.3)** is untested as well.

## 13. The identity provider's functions the host may invoke

With the bundled identity provider the host's instance role may invoke **two** Lambda
functions of COA's identity stack, and no other:

| Function | Granted by | What the backend asks it |
|---|---|---|
| `<prefix>-<env>-idp-directory` — the read-only function | `IdentityDirectoryInvoke`, on the name in the parameter `IdentityDirectoryFunctionName` | `get-user`: whether a person may still sign in, and their groups (`services/idp_directory.py`, `services/provider_roles.py`) |
| `<prefix>-<env>-idp-applications` — applications for an account | `IdentityApplicationsInvoke`, on a name **derived** from the same parameter: its `-idp-directory` replaced by `-idp-applications` | `list-applications`, `approve-application`, `reject-application` (`services/idp_applications.py`) |

The second has no parameter of its own, on purpose. A host learns its settings at first
boot (the UserData stub, which has no room left, writes `/etc/launchpad/env`), and a changed
UserData does not reach a running host; the name of the applications function follows from
one the host already has, so the backend derives it the same way
(`identity_provider.KeycloakProvider.applications_function`; `LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION`
overrides it) and only the instance role changes. `infra/tests/test_identity_directory.py`
keeps the template's derivation and the backend's equal, and holds the grant to one exact
function: never a pattern, never the administration function (`…-idp-init`), which can add,
disable and delete any account and stays out of the host's reach.

**A host stack without the policy** gets it by an in-place change of the host stack (one
`AWS::IAM::Policy` added; the `Instance` is not replaced), after COA's identity stack has the
function:

```bash
uv run python ../scripts/host_stack_update.py plan  --config "$WORK/deploy-cn.json" \
  --state "$WORK/launchpad-deployment.json" --stack host
# the change set must list IdentityApplicationsInvoke (Add) and nothing that replaces the Instance
uv run python ../scripts/host_stack_update.py apply --config "$WORK/deploy-cn.json" \
  --state "$WORK/launchpad-deployment.json" --stack host
```

then the usual `scripts/host-update.sh` for the backend and the console bundle. Until the
policy is there the Users page shows "could not read the account applications" above the
account list (`503 applications.unavailable`) and everything else works; until the identity
stack is updated the provider does not offer its registration page and the sign-in page
shows no "apply for an account". **Untested on a real account:** the change set of this
update, and the invoke permission taking effect on a running instance without a restart of
the backend (the backend builds its Lambda client per call path, and an instance role's new
policy is expected to apply to its existing credentials).

## 14. The host's role and the roles it makes (permissions boundary)

The instance role (`launchpad-cn-ops-<region>-<env>`) runs a product that makes IAM roles
and runs code under them: an Agent's runtime, a gateway, a Lambda, a build. Holding
"create a role, write its policy, pass it" on `role/launchpad-*` would be holding
everything in the account, because its OWN name begins with `launchpad-` (one
`iam:AttachRolePolicy` on itself), a new role's trust policy is free text, and
`cloudformation:*` on `*` changes any stack under the service role the stack already has.

### 14.1 What limits it

The role's statements are in **three documents**: the inline policy `launchpad-bootstrap`
and two customer managed policies of the host stack, `HostRoleMakesRoles` and
`HostRoleRunsCode`, attached through the role's `ManagedPolicyArns` (so they are there
before the instance is). One role's inline policies hold 10,240 characters in all and a
managed policy 6,144, white space not counted; neither can be raised. With every optional
policy on and every name at its longest the inline ones come to about 6,900 and the managed
ones to about 3,900 and 2,400 — `infra/tests/test_host_role_escalation.py` counts them and
keeps a quarter of each limit free. The count is of the rendered JSON; IAM's own count
may differ.

* **A permissions boundary.** `launchpad-role-boundary-<env>` is a managed policy of the host
  state stack (§12.2). The host's role may create a role only WITH it, and write or delete
  an inline policy, delete the role or rewrite its trust policy only on a role that CARRIES
  it (`iam:PermissionsBoundary`); it may never change or remove a role's boundary, nor
  rewrite any customer managed policy. So whatever the host writes into such a role, the
  role can do no more than the boundary lists: the data-plane actions the code under those
  roles calls — this environment's artifacts buckets, its OpenSearch domain and
  queue, **this environment's** secrets in the Identity vault (its model credentials and
  Connections, by name), logs and traces, invoking this environment's functions — and
  nothing that makes or changes an identity, a stack, a function or a build. **A grant the
  boundary does not cover is accepted by IAM and then has no effect**: when a role made by
  the host needs a new action, add it to the boundary first
  (`infra/ec2/launchpad-host-state.yaml`), and update the state stack (§12.5).
  `backend/tests/consistency/test_role_boundary.py` fails until the two agree.
* **Names, for this environment.** The roles it may create, write, tag, delete, re-trust
  and pass: `launchpad-agent-*-<env>`, `launchpad-gateway-role-*-<env>`,
  `launchpad-codebuild-role-*-<env>`, `launchpad-policy-interceptor-<env>` and
  `launchpad-evalfn-*`. Not its own role (explicitly denied), not the memory administrator,
  not a role the CDK stack names itself, not another environment's. `iam:TagRole` and
  `iam:PassRole` are the two actions for which IAM offers no boundary condition: for those
  the names are the limit.
* **An environment's name begins with a letter** (`^[a-z][a-z0-9]{0,2}$`). A name of digits
  only would end the way an unsuffixed name's region does, and `*-1` would match
  `…-cn-northwest-1`.
* **`iam:PassRole` to three services** — AgentCore, Lambda, CodeBuild — and to nothing else.
* **No managed policy, no instance profile.** The role holds no `iam:AttachRolePolicy` /
  `DetachRolePolicy` and no instance-profile action: nothing in the product calls them.
* **No stack write.** `cloudformation:DescribeStacks`, and `SignalResource` on its own stack
  (first boot). `cdk deploy` works through the bootstrap's deploy role.
* **Its own buckets.** `s3:*` on this environment's artifacts buckets
  (`launchpad-artifacts-<account>-*-<env>`); `s3:ListAllMyBuckets` for the workspace
  probe. No other bucket, read or write: the ledger has no backup bucket (§12.3).
* **Its own function, images, builds and queue.** The policy interceptor
  (`launchpad-policy-interceptor-<env>`), repositories and build projects
  `launchpad-*-<env>`, the queue `launchpad-memory-extract-*-<env>` — updating a function's
  code asks for no role, and a build started with its own commands runs under the
  project's role, so a prefix alone there would be every environment's.
* **A function only in the network this stack names for it.** The interceptor is created
  and reconfigured only in the two private subnets the stack was given (`PrivateSubnetIds`),
  behind the security group the stack made for it (`lambda:SubnetIds` /
  `lambda:SecurityGroupIds`); a code evaluator in no VPC at all.
* **The parameters it is given by name.** The SSM agent's managed policy grants
  `ssm:GetParameter(s)` on every parameter of the account; one denial takes back all but
  the ones the role's statements name (the console password, this
  environment's provider keys, the CDK bootstrap version, the entry's CA certificate, the
  data-page settings). Another environment's built-in administrator password is such a
  parameter.
* **One role to assume besides the CDK's**: this environment's memory administrator
  (`launchpad-memory-admin-<region>-<env>`), by name.
* **Never an administrator.** The role's managed policies are the SSM agent's and the
  stack's own two; the template has no parameter that attaches another.
* **The CDK bootstrap roles by name** (§0).

The hub's shared execution role and gateway role are made by the CDK stack with the same
boundary (`infra/stacks/base_stack.py`): the host writes the interceptor's invoke grant into
the gateway role and hands both to AgentCore. A gateway that somebody else made is governed
from the console (a policy engine attached to it) only when its role is named
`launchpad-gateway-role-<something>-<env>` and carries the boundary.

### 14.2 What each operation uses

| Operation | Grants of the host's role | With the boundary |
|---|---|---|
| Create / redeploy an Agent | `IamCreateBoundedRoles`, `IamTagHostMadeRoles` (tags), `IamWriteBoundedRolePolicies`, `IamReadLaunchpadRoles`, `IamAdoptAgentRoles`; `IamPassHostMadeRoles` → AgentCore; `AgentCoreControlPlane`; `ArtifactBuckets`; ECR / CodeBuild for an image | works; the role is created with the boundary |
| Delete an Agent | `IamReadLaunchpadRoles`, `IamWriteBoundedRolePolicies` (the policies, then the role) | works; needs the boundary on the role (§14.4 for a role without one) |
| Create a gateway, targets | `IamPassHostMadeRoles` → AgentCore (the gateway role), `AgentCoreControlPlane` | works |
| Attach / detach a policy engine | `IamWriteBoundedRolePolicies` on the gateway's role, `IamPassHostMadeRoles`, `LambdaForPolicyInterceptor` | works for a gateway role of this environment (name + boundary) |
| Policy interceptor (bootstrap stage) | the `Iam*` statements on `launchpad-policy-interceptor-<env>`, `IamPassHostMadeRoles` → Lambda, `LambdaForPolicyInterceptor` (in the two subnets the stack names and behind its security group), `ArtifactBuckets` | works |
| Code evaluators: publish, repair, clean up | the `Iam*` statements on `launchpad-evalfn-*`, `IamPassHostMadeRoles` → Lambda, `LambdaForCodeEvaluators` (never in a VPC), `LogsForCodeEvaluators` | works |
| Runtime canary | `AgentCoreControlPlane`, `IamPassHostMadeRoles` → AgentCore (the Agent's own role), `ArtifactBuckets` | works |
| Consent portal (operator-supplied role) | `IamPassHostMadeRoles` → AgentCore | works for a role named `launchpad-gateway-role-<name>-<env>`; any other name is refused (`docs/identity.md` §7.6) |
| Workspace bootstrap (another region) | the `Iam*` statements, `IamAdoptWorkspaceRoles`, `IamPassHostMadeRoles` → AgentCore / CodeBuild, `ArtifactBuckets`, `BucketNames`, ECR, CodeBuild | denied at `validate-access` — the region-pinned statements; nothing lifts it (§14.3) |
| First boot, `host-update.sh --with-cdk` | `CdkAssumeBootstrapRoles`, `StackOutputsRead`, `BootSignal`, `SsmReadCdkBootstrapVersion`, `MemoryAdminAssume` | works; no CloudFormation write of its own |

`backend/tests/consistency/test_workspace_permissions.py` and
`backend/tests/test_code_evaluator_enablement.py` evaluate the bootstrap stages, the
interceptor stage and the evaluator chain against the rendered role, with the boundary and
the passed-to service each call carries; `infra/tests/test_host_role_escalation.py` evaluates
what is refused.

### 14.3 What it does not limit

* **The CDK bootstrap.** The host assumes the account's shared bootstrap's deploy and
  publishing roles. The deploy role may create, update and DELETE any stack of the account
  — a stack that has a service role is changed under that role, whoever asks — and hand
  any template to the execution role, which a default `cdk bootstrap` makes an
  administrator; the file-publishing role writes the asset bucket other deployments read
  from. Whoever controls the host can therefore do what that execution role can, and
  change other products' stacks. **Giving the shared bootstrap a narrower execution policy
  is not enough**: the deploy role's CloudFormation statements stay on `*`. What ends it is
  a bootstrap of the product's own — its own qualifier, a deploy role limited to this
  environment's stack names, an execution role limited to this product's resources.
  `infra/ec2/launchpad-cdk-bootstrap.yaml` is that template for the first two points (the
  pinned CLI's own template with the deploy role's writes on the three stacks of the CDK
  app by name — `launchpad-base-`, `launchpad-memory-`, `launchpad-memory-domain-<env>`;
  not a `launchpad-*-<env>` pattern, which is also the host stack, its state stack and the
  console NLB stack — no
  cross-account pipeline statements, a required execution policy and no administrator
  fallback). **No deployment uses it**, and two things are missing before one
  can: the execution policy itself (it must let CloudFormation create a
  role only under a permissions boundary, which means every role of the CDK app carries
  one — two do), and the qualifier reaching the host template's
  `CdkAssumeBootstrapRoles`, `infra/ec2/cdk-cli.sh` and the CDK context
  (`@aws-cdk/core:bootstrapQualifier`). A deployed environment keeps the shared
  bootstrap.
* **The lookup and image-publishing roles of the CDK bootstrap** are granted although
  this app has no image asset and no context lookup: it is unconfirmed whether the pinned
  CLI leaves them alone. They can be removed once a `--with-cdk` update on a real host shows
  no `AssumeRole` on either (CloudTrail). The lookup role reads most of the account.
* **`bedrock-agentcore:*` and `logs:*` on `*`.** The host reaches every AgentCore resource
  and every log group of the account. Whether AgentCore checks `iam:PassRole` again when
  a runtime or gateway that somebody else made is UPDATED is not documented and is
  untested; if it does not, replacing such a runtime's code while keeping its role is a
  way to another identity. Test it with a throw-away runtime and a role outside the five
  names before relying on either answer.
* **Where a runtime is attached to the network.** AgentCore offers
  `bedrock-agentcore:subnets` / `securityGroups`; they are not used, because a member may
  put an Agent into subnets and security groups of their choosing (file-system mounts) and
  the host stack has no list of the ones that are legitimate.
* **Inside the boundary** a role still reads every log group it is given (the evaluation
  mirror writes to an operator-set prefix), calls AgentCore's data plane on `*` (the
  built-in tools are AWS-owned resources) and mounts any file system its policy names. A
  code evaluator's function carries no environment in its name: another environment's can
  be invoked and deleted from here (its role cannot — that needs this environment's
  boundary on it).
* **What the host makes is the host's.** A role's trust policy is free text: it may trust
  the host's own role (so everything inside the boundary is what a holder of the host can
  do), and it may trust another account — such a role outlives the host. Both stay inside
  the boundary.
* **A name somebody else took.** A role of one of the five names made by hand without the
  boundary can still be tagged and passed to the three services (not written, deleted or
  re-trusted).
* **A same-account workspace in the other region.** The scoped statements are pinned to
  the stack's region, so its bootstrap is denied at `validate-access`. No switch
  lifts this by making the host an administrator.
* **A cross-account workspace** names no boundary: there the hub acts as the spoke account's
  role, in an account that has no such policy (and the host's role holds no grant to assume
  a spoke role in the first place).

### 14.4 An environment whose roles have no permissions boundary

Its roles have no boundary, its state stack has no policy, and its host's role is not
limited as §14.1 describes. **Before anything**, read (nothing here changes the environment):

* **How the host stack's template differs from this one.** Step 4 applies this release's
  template, with every difference. A host stack whose first-boot script differs from this
  template's is restarted. CloudFormation restarts an instance whose `UserData` changes,
  the change set says `Modify Instance` with `Replacement: Conditional` (and the same for
  `ElasticIpAssociation`, which refers to the instance), and the script asks for
  `--allow-instance-change` (§8.2, "the restart"). The template also adds
  `IdentityApplicationsInvoke`: if the role was given `launchpad-identity-applications`
  by hand, CloudFormation does not take it over (§8.2, "An inline policy the role already
  has").
  Four parameters such a stack may have are not in the template (`HostBackupBucketName`,
  `HostBackupKeyArn`, `AllocateElasticIp`, `HubAdminAccess`) and are dropped without a
  line in the change set. **Write down the first two values before step 4** (they are the
  state stack's `BackupBucketName` / `BackupKeyArn` outputs, which step 1 removes): the way
  back from step 4 needs them.
* **Whether the environment has workspaces that only an administrator host could make** —
  a same-account workspace in the other region, a cross-account workspace. They were made
  with `HubAdminAccess=true`, a parameter this template does not have; after step 4 the host can no longer provision,
  redeploy into or clean up either. If the stack's `HubAdminAccess` parameter is `true`,
  stop: that is a decision of its own.
* **That the SSM agent does not need what step 4 denies — rehearsed before step 4.** The
  denial of every parameter read but the named ones applies to the agent too (it runs as
  the instance role), and the agent's own use of `ssm:GetParameter` is not established.
  So put the denial alone on the role first, as a temporary inline policy, from the
  operator's machine:

  ```bash
  ROLE=launchpad-cn-ops-<region>-<env>
  cat > ssm-rehearsal.json <<'JSON'
  {"Version": "2012-10-17", "Statement": [{
    "Sid": "SsmReadsNoOtherParameter", "Effect": "Deny", "Action": "ssm:GetParameter*",
    "NotResource": [
      "arn:aws-cn:ssm:<region>:<account>:parameter/<ConsolePasswordParameter>",
      "arn:aws-cn:ssm:*:<account>:parameter/launchpad-*-<env>-api-key",
      "arn:aws-cn:ssm:<region>:<account>:parameter/cdk-bootstrap/*",
      "arn:aws-cn:ssm:<region>:<account>:parameter<EntryCaCertificateParameter>",
      "arn:aws-cn:ssm:<region>:<account>:parameter/launchpad/<env>/data-pages"]}]}
  JSON
  aws iam put-role-policy --role-name "$ROLE" --policy-name ssm-rehearsal \
      --policy-document file://ssm-rehearsal.json
  ```

  Wait a minute, then: open a Session Manager session on the host, run one command through Run Command
  (the operator's usual wrapper), and on the host look at the agent's log — no errors about parameters.
  The agent's unit depends on how it was installed: `systemctl list-units | grep -i ssm`
  names it. On the Ubuntu images this template runs it is the snap's,
  `snap.amazon-ssm-agent.amazon-ssm-agent.service` (`sudo journalctl -u
  snap.amazon-ssm-agent.amazon-ssm-agent --since "-10 min"`); a unit called
  `amazon-ssm-agent` (the deb package's) that is not running there does not mean the
  agent is down. Then take it off again, whatever the result:
  `aws iam delete-role-policy --role-name "$ROLE" --policy-name ssm-rehearsal`. If the
  agent did need it, step 4 is done from a checkout in which the
  `SsmReadsNoOtherParameter` statement is removed, and the finding reported; the rest of
  step 4 stays.
* **Whether a gateway exists whose role is named**
  `launchpad-<scenario>-<env>-gateway` (below).

Then four steps, in this order — each leaves the environment working and each is undone on
its own. Steps 1, 2 and 4 are an operator's, from the operator's machine, with IAM
administration credentials; none of them replaces the instance.

1. **The policy.** First record the state stack's outputs. Then `host_stack_update.py
   plan`, then `apply`, `--stack state --current-template` (§12.5). The change set must
   show `Add RoleBoundary` and nothing else: nothing about `DataVolume`, and anything else
   is refused by the script. (With a checkout whose state template takes the volume's
   zone as a parameter, a state stack whose own template does not is refused for exactly
   that — a `DataVolume` row, §12.5: such a stack takes this step with the checkout of
   the last release whose state template wrote the zone itself.) Nothing uses the policy
   yet. Undo: none is needed (unused, it is harmless).
2. **The existing roles.** `scripts/role_boundary.py plan --env <env>`: lists this
   environment's roles and, for each, every statement the boundary would cut. Read that
   list. Then `apply` (naming a role with `--accept-outside` only after deciding its
   uncovered grant may go). The roles keep working: the boundary covers what they do.
   Undo: `role_boundary.py remove --env <env> --yes`.
3. **The release.** `host-update.sh --ref <this release's tag> --with-cdk` (§8.1,
   copy-then-run — the check below is in the NEW script only). The CDK step sets the same boundary on the hub's
   execution and gateway roles (already attached in step 2 — no change); the new back end
   names the boundary in every `CreateRole`, which the OLD host role allows. Undo: the
   previous release (§8).
4. **The host's role.** First `role_boundary.py plan --env <env>` once more: it must list
   **no role to bound**. Between steps 2 and 3 the old back end was still making roles
   without the boundary (an Agent created in that window), and after this step such a role
   can be neither redeployed nor deleted from the console; `apply` again if it lists one.
   Then `host_stack_update.py plan --stack host --current-template` and read the change
   set: `Add HostRoleMakesRoles`, `Add HostRoleRunsCode`, `Modify InstanceRole`
   (replacement `False`), and — only on a host stack whose first-boot script differs from
   this template's — `Modify Instance`
   (`Replacement: Conditional`, `UserData` alone: the restart of §8.2, with
   `--allow-instance-change`) and, with it, `Modify ElasticIpAssociation` listed as
   conditional because it refers to the instance. Apart from that one line, a line
   about `ElasticIp`, `ElasticIpAssociation` or `HostAddressAssociation` means the host's
   address would change: the script then asks for `--allow-replace` by name — stop, and do
   not allow it (§8.2 "Elastic IP"). If the script refuses a parameter the stack does not
   have, stop; if it refuses an inline policy the role already has, see §8.2. Then `apply`. The instance,
   its address and its profile are unchanged by the role's part: policies are replaced in
   place and apply to the running instance's credentials within seconds.

   Undo — the earlier release's template, applied with THIS release's script (the earlier
   release's own checkout cannot: its template requires the two backup parameters, which
   the stack no longer has, and its script refuses that):

   ```bash
   git show v<earlier release>:launchpad/infra/ec2/launchpad-cn-ec2.yaml > /tmp/launchpad-cn-ec2-earlier.yaml
   cd backend
   uv run python ../scripts/host_stack_update.py plan --config C --state S --stack host \
       --template-file /tmp/launchpad-cn-ec2-earlier.yaml \
       --set HostBackupBucketName=<recorded> --set HostBackupKeyArn=<recorded> \
       --allow-replace HostRoleMakesRoles --allow-replace HostRoleRunsCode
   ```

   The change set must show `Remove HostRoleMakesRoles`, `Remove HostRoleRunsCode`,
   `Modify InstanceRole` (replacement `False`) and nothing about the instance or an
   address; then the same command with `apply`. Without the two `--allow-replace` the
   script refuses and names each; without the two values it says which parameter the
   earlier template requires. The values are only names in the old role's statements: the
   bucket and the key need not exist any more. (`AllocateElasticIp` and `HubAdminAccess`
   return at that template's defaults, `true` and `false`.)

Then check, on the environment: Session Manager and Run Command once more (the
rehearsal above, now for real); create an Agent and delete it,
and see in IAM that its role is gone (deleting is under the boundary condition, which
is untested on `iam:DeleteRole`); attach and detach a policy engine; publish a code
evaluator (when enabled); `host-update.sh --with-cdk` once more (`up to date`; then look
in CloudTrail for an `AssumeRole` on the lookup or image-publishing role); a turn with an
Agent that has memory. A denial names the statement that is missing in
CloudTrail (`errorCode: AccessDenied`, the `launchpad-cn-ops-…` session).

Doing 4 before 2 leaves existing Agents' roles unwritable (redeploys and deletes fail with
`AccessDenied`, chats keep working) until 2 is done. Doing 3 before 1 would fail every new
Agent's `CreateRole` (`NoSuchEntity`: the policy does not exist), so it is refused:
`host-update.sh` reads the state stack's `RoleBoundaryArn` output in its preflight and stops
before anything changed when it is missing, and `deploy_cn.py` refuses such a state stack
before it creates anything. **`host-update.sh --dry-run` does not make that read** (a dry
run prints its commands), so a dry run that passes says nothing about it. Neither checks
step 2 — the host cannot see other roles' boundaries from where it stands;
`role_boundary.py plan` is the check.

A gateway made by a training kit has a role named
`launchpad-<scenario>-<env>-gateway`: its attachment keeps working, but the console can no
longer attach, detach or switch a policy engine on it after step 4. Before step 4 either
delete that gateway (with the kit's own cleanup script), or have an IAM administrator
make a role `launchpad-gateway-role-<scenario>-<env>` with the same trust and policies and the
environment's boundary, and `update-gateway` to that role.

**Not verified on a real account:** every step above; that CloudFormation's change set carries `PolicyAction` for the removed backup
resources in this partition (without it step 1 is refused, nothing changed); the way back
of step 4; IAM's own count of the policies'
size; `iam:PermissionsBoundary` on `DeleteRole` and `UpdateAssumeRolePolicy` (listed in the
Service Authorization Reference, untested); the three Lambda network keys as the
denials use them; `iam:PassedToService` as the three services report it in the China
partition (both spellings are allowed); whether a role that carries a boundary is deleted
without removing the boundary first; that the pinned CDK CLI assumes nothing but the deploy
and file-publishing roles for this app; that AgentCore, Lambda and CodeBuild make no call
on the caller's behalf that the narrowed S3 and CloudFormation statements refuse.

### 14.5 Agent roles made before an agent's role was confined to its own memory

A release up to 1.0.11 gave every agent with memory on the whole memory store in S3 and
mapped every agent role to the memory index's read-write role. This release's deploys
write the confined grant (`memory-backend.md`, "What an agent's role may do with
memory"); the roles and the mapping an earlier release wrote stay as they are until the
operator narrows them, on the console host:

```bash
sudo scripts/agent-memory.sh narrow            # read-only: what would change, per agent
sudo scripts/agent-memory.sh narrow --apply    # change it
sudo scripts/agent-memory.sh narrow            # read back: "nothing to change", exit status 0
```

The list names every agent whose role carries a memory grant, with the memory statements
of its role as they are and as they will be, whether its own role on the index and its
entry as a sender of extraction messages exist, and the agent roles the read-write mapping
still names — and any index role whose agent is gone or no longer has a memory grant.
`--apply` writes, per agent, the index role and the sender entry and then the narrowed
policy, removes those leftover index roles, and takes the agent roles out of the mapping
last — only when every agent has its own index role. No agent is deployed again and no runtime is touched. A
step that cannot be done is listed with its reason (`AccessDenied` on the role policy: the
role does not carry this environment's permissions boundary, §14.4 — deploying that agent
again makes the role anew) and the others go on; the exit status is 1 while anything is
left. The bootstrap of every update registers the sender entries by itself (they add
nothing to a role); it narrows nothing.

What the step cannot narrow it lists and does not pass over: an agent with memory on
whose runtime uses the shared execution role (`per_agent_execution_roles` off, or the
agent was published while it was off) is under `NOT NARROWED`, and the exit status stays 1
while there is one or while the switch is off — that agent's role still reaches the whole
store, and its long-term memory is no longer written. Per-agent roles on and the agent
published again is the way out. `backend/scripts/migrate_agent_roles.py` lists the same
agents for an environment without memory; it exits 1 when a runtime's role could not be
read. What "nothing to change" does NOT say is how far reading on the shared index is
confined: that is the engine's, measured per service software (`memory-backend.md`, "What
stays possible"; the upgrade checklist has the operator read the domain's version).

Two more commands of the same script are about memory filed under a user name that no
account has (an account deleted before deleting an account removed its memory):
`sudo scripts/agent-memory.sh unowned` lists it and deletes nothing;
`sudo scripts/agent-memory.sh forget --user-name <name>` counts what one such name holds
and, with `--apply`, deletes it — refused while an account of that name exists.

## 15. The Gateway interceptor and the person's data token

A person's COA token reaches COA through the Gateway interceptor: the hub seals
it into the principal token and the interceptor writes it onto the call
(`coa-delegation.md` §7, `policy-principal-contracts.md` amendment 18). So a gateway that
fronts the COA target needs the interceptor ATTACHED, whether or not a policy engine is.
The hub never attaches it on its own; a command does, and the hub only checks and reports.

### 15.1 The parts on a host

| Part | Where | Note |
|---|---|---|
| The artifacts bucket's policy: the seal-key prefix is readable by the interceptor's role and the hub's role only | `launchpad-base` stack | an update must run with `--with-cdk` (`lpcoa-deploy upgrade` always does) |
| The interceptor function's code (opens a sealed token) and the gateway's first seal key | the `policy-interceptor` bootstrap stage of `host-update.sh` | the function is updated before the backend restarts |
| The interceptor attached to the gateway | `scripts/attach-interceptor.sh --apply` on the host (`lpcoa-deploy up` / `upgrade`: steps `interceptor-plan`, `interceptor-attach`, `interceptor-check`, `interceptor-smoke`) | until it is attached nobody reads data through the gateway: the hub sends no person's token, every agent's data call is refused with the reason `interceptor_missing` (`coa-delegation.md` §3 and §7), and a replay of a data agent is refused. Releases before 1.0.10 handed a Harness runtime the token itself in that state |
| The data target's name (`coa_gateway_target`, default `coa`) is reserved | the console's create and delete of a gateway target | 409 `identity.target_reserved`; only the wiring tool makes and removes that target |

**While the gateway bundle names no seal key, data calls through an attached interceptor
are refused.** That is the time between a backend's start and its start-up reconcile
writing the bundle; if that reconcile could not write it, until the next one (at most
300 s). Other tools are not affected and nothing is answered under another identity. A
person reads a failed data tool call, and under it the Chat page's notice
`seal_unavailable` ("the console could not seal this person's token
for this gateway just now. Ask again in a few minutes"); asking again afterwards works,
without signing in again. A gateway without the interceptor reads no data until the attach
step (the notice then says `interceptor_missing`), which writes the bundle before it
attaches the function.

### 15.2 Before the first attach — read-only

1. `get-gateway` of the environment's gateway: `exceptionLevel` is not `DEBUG` (the attach
   refuses a gateway still on it), and `interceptorConfigurations` is empty or names only
   this environment's `launchpad-policy-interceptor-<env>`. Keep the whole answer: after the
   attach every field must read the same, with the interceptor entry added.
2. The function exists, and `/etc/launchpad/env` on the host has the policy interceptor
   switched on and the policy engine's endpoints set (`deploy_cn.py` writes both). Without
   them `attach-interceptor.sh` stops at `gateway.coa_interceptor_not_ready` and changes
   nothing.
3. The gateway target that carries the data target's name is the one the wiring tool made:
   an MCP-server target, outbound as the gateway's own role, whose endpoint is the data
   service's runtime. Anything else under that name: find out where it came from first.
4. No CloudWatch Logs delivery of the gateway's `APPLICATION_LOGS` exists (`aws logs
   describe-delivery-sources`, then `describe-deliveries`), nor one of the data service's
   runtime: such a delivery records every data call's request with the asking person's token
   in it, and the attach refuses a gateway that has one (`coa-delegation.md` §7, "What
   AgentCore records of the call the token is on").
5. `sudo scripts/attach-interceptor.sh --root <Launchpad directory>` — the dry run prints the
   `UpdateGateway` it would send and what it would create first.

### 15.3 Attaching, checking, going back

`--apply` does, in order: the gateway's first seal key; the engine key object; the gateway
role's grant to invoke the function; the gateway bundle (must be live before the function is
in the request path); `UpdateGateway` with every field `GetGateway` reported, only
`interceptorConfigurations` changed, and the read-back; then the ledger. It is idempotent —
on an attached gateway it changes nothing.

`--check [--coa-runtime-arn <arn>]` is read-only and passes only when the sealed path is
WHOLE — "attached" alone does not say so. It fails, naming each finding,
when: the live gateway does not carry the function or the ledger does not say so; the
function does not run this release's code (the digest the bootstrap stage stamps on it), its
last update did not succeed, or it is not configured for this gateway and the data target's
name; the hub cannot seal — no seal key, or the live gateway bundle does not name it; a
target carries the data target's name and is not the data service (an MCP-server target
called as the gateway's role at an AgentCore Runtime of this account and region — with
`--coa-runtime-arn`, exactly that runtime); AgentCore delivers application logs for the
gateway or the data service's runtime. When the deliveries cannot be read the check does not
fail for it and prints `NOT CONFIRMED` — which is not "none". `lpcoa-deploy` then reads data once through the
sealed path as the smoke test account, when the deployment's inputs name one
(`interceptor-smoke`: `coa-wiring smoke-user-token --require-interceptor`), and says what it
skipped when they do not.

After it, every tool call through the gateway passes the function twice. When the function
itself fails, a call of the COA target is never sent; another target's call is sent on where
no engine is attached or the mode is `LOG_ONLY`, and denied under `ENFORCE`.

Going back: `cd backend && uv run --frozen python scripts/attach_policy_interceptor.py
--detach --apply` (with the host's environment) takes the function out of the request path
and clears the ledger. That is for taking a broken function out of the way, not a way back
to an earlier behaviour: from that moment no person's token is sent and no agent reads data
through the gateway (`interceptor_missing`) until it is attached again. The key objects
and the bucket-policy statement that stay behind are harmless.

### 15.4 Which deployed agents must be redeployed

None, where the agent was deployed while the principal carrier was switched on (every
environment `deploy_cn.py` made): a Harness and a plain `zip_runtime` agent send the
principal token. An agent deployed while the switch was off has no carrier and is
redeployed once. Converted code bundles, BYOC and A2A agents read no data through COA
whatever is done to them.

### 15.5 Only a real gateway can show

Untested on a real gateway: that
the keys the function writes reach COA's container unchanged; the added latency, warm and
cold, and what a caller sees when the function times out or is throttled; whether the
gateway hands a JSON-RPC batch to the interceptor; whether a runtime's application logs
hold the request payload, as AgentCore's documentation says (the gateway's own application
logs do hold the rewritten request, where they are delivered — measured on the 1.0.10
candidate); that an `UpdateGateway` of a gateway with the COA target leaves every
other field unchanged; that a plain `zip_runtime` agent receives a renewal in a long turn.

## 16. The chat channel's process (Feishu)

The contract of the channel itself — the binding, the turn, what ends a binding — is
`channels.md`. This section is the host's side: a second process on the console host, how
it is kept apart from the console, the entrance's two rules, and the operator's command.

A host without a registered channel runs nothing of this: no unit is enabled, no file
under `/etc/launchpad-feishu` exists, and the only difference from before is the entrance
answering `404` under `/v1/channel/`.

### 16.1 What is on the host

| What | Where | Whose |
|---|---|---|
| The process's user | `launchpad-feishu` — a system user: no login, no home, no group but its own | made by `scripts/install_feishu_channel.sh` |
| The package | `/opt/launchpad-feishu/app/feishu_channel` (from `channels/feishu`) | root, read-only to the process |
| Its dependencies | `/opt/launchpad-feishu/venv`, from `channels/feishu/uv.lock` with hashes, on the system's `/usr/bin/python3` | root |
| Settings, none secret | `/etc/launchpad-feishu/channel.env`: the channel, its Agent, the application id, the organization, the back end's loopback address, the name of the secret's parameter, the region | root, world-readable |
| The channel key | `/etc/launchpad-feishu/channel-key` | root, `0600` |
| The application secret | `/run/launchpad-feishu-secret/app-secret` (a tmpfs), fetched at start by root | root, `0600` in a `0700` directory |
| The process's store | `/var/lib/launchpad-feishu/store.db`: bound senders' credentials (encrypted under a key derived from the channel key), requests under way, message ids | `launchpad-feishu`, `0700` |
| Units | `launchpad-feishu-secret.service` (root, oneshot) and `launchpad-feishu.service` | `channels/feishu/packaging/` |

The system python, not one of uv's: uv keeps its interpreters under `/home`, which the
process cannot see.

### 16.2 The two secrets, and why the process has no cloud identity

The application secret is a SecureString the environment's owner writes,
`launchpad-feishu-<EnvName>-app-secret`, under the account's default key. The host role
may read **that one parameter** (it is added to `ReadLaunchpadSecretParameters` and to the
exceptions of `SsmReadsNoOtherParameter`; it is in no write statement — the host never
writes, tags or deletes it).

It is read by **root**, in `launchpad-feishu-secret.service`
(`packaging/fetch-app-secret`): the one step of this feature that uses the host's role. The
value goes into the unit's runtime directory and from there, with the channel key, to the
process as **systemd credentials** (`LoadCredential=`): two files only that unit's
processes can read, for as long as it runs. The process's code has no cloud SDK and reads
no cloud setting (`channels/feishu/tests/test_process.py`); its environment file names no
secret.

A changed secret: overwrite the parameter, then `feishu-channel.sh restart` (the secret's
unit runs again and, being what the process is `PartOf`, restarts it).

### 16.3 What the process can reach

The process parses what a chat platform sends it, with a third-party SDK. Taking it over
must not be taking the host over. `launchpad-feishu.service` therefore gives it:

| | The unit says | So that |
|---|---|---|
| Its own user | `User=` / `Group=launchpad-feishu` | it is neither root nor the back end's user |
| No instance role | `IPAddressDeny=169.254.0.0/16`, `fd00:ec2::/32` | the instance metadata service (both addresses) does not answer it |
| No VPC | `IPAddressDeny=` the private ranges (`10/8`, `172.16/12`, `192.168/16`, `100.64/10`, `fc00::/7`, `fe80::/10`); `IPAddressAllow=localhost` | it reaches public addresses (the platform) and loopback (the back end, the resolver's stub) and nothing between |
| Nothing listening | `SocketBindDeny=any` | it opens no port — only where systemd enforces the line (250 and later, built with the BPF framework). The host the deploy command builds runs Ubuntu 24.04, whose systemd 255 is built without it (`systemctl --version` shows `-BPF_FRAMEWORK`): there the line is accepted and does nothing, and the process can listen. Measured on a real host. The probe below tries to listen and says which it is |
| Nothing of the console on disk | `ProtectHome=yes` (the checkout, the ledger, the session secret are under `/home`); `InaccessiblePaths=/etc/launchpad`, the data volume's mount point, the policy engine's directories, root's copy of the application secret; `ProtectSystem=strict`, `PrivateTmp=yes` | it reads neither the ledger nor a setting of the back end, and writes only its own state directory |
| No system bus | `InaccessiblePaths=` the system bus's and snapd's sockets | `AF_UNIX` stays — the event loop's own socket pair is one — but the two sockets every local user reaches are out of its sight |
| No privilege | `NoNewPrivileges=yes`, empty capability sets, `RestrictSUIDSGID`, `RestrictNamespaces`, the `Protect*` set, `SystemCallFilter=@system-service` without `@privileged` | it cannot become anything else |

**What is left to it**, and is not closed:

- **Listening, on hosts without BPF in systemd** (the deploy command's Ubuntu hosts). The
  process can open a port. Nothing outside reaches it: `IPAddressAllow=localhost` and the
  deny list leave only loopback. Taken over, it can open a port on `127.0.0.1` for other
  local processes. A rule that does not need BPF (a seccomp filter on `bind` / `listen`)
  is not done.
- **Loopback.** The back end's port (every route of which asks for a session or a
  credential) and whatever else listens on `127.0.0.1`. A port-level rule needs a packet
  filter by user; not done.
- **It is a neighbour the back end trusts for forwarding headers.** The back end's server
  takes `X-Forwarded-For` from `127.0.0.1` (the entrance is there), and so is this
  process. Taken over, it can state any source address on a request that carries no
  channel key (a request WITH the key and a forwarding header is refused,
  `channels.is_local`): it can trip, or stay under, the windows counted per source address
  — the built-in administrator's sign-in above all, whose password is a generated secret
  of twenty characters and more. It gains no identity by it; it can lock a source address
  out of that sign-in for five minutes at a time.
- **Other `AF_UNIX` sockets** a local user may open, beyond the two that are hidden.

`infra/tests/test_feishu_channel_unit.py` reads the unit line by line (every address of
the table is tried against the deny list), and `packaging/probe-isolation.sh` tries the
same on a real host: it starts a short-lived unit with the installed unit's restrictions
and reports, line by line, that the metadata service, the console's settings, `/home`,
the data volume, root's secret and the system bus are out of reach and whether it can
listen on a port, while the back end, name resolution and an event loop work. On a host
whose systemd shows `-BPF_FRAMEWORK` the listening line is FAIL, and that one FAIL is
expected (above).

### 16.4 The entrance

`infra/ec2/nginx-site.sh`:

- `location ^~ /v1/channel/` answers `404`: the channel's two routes are not served to the
  network. The prefix match is on the normalized path and stops the regular-expression
  locations.
- the `/(api|v1)/` location clears `X-Launchpad-Channel` and
  `X-Launchpad-Channel-Subject` on everything it forwards.

The back end keeps its own rule beside these (`channels.is_local`, `channels.md` §6): a
channel key counts only on a loopback connection that carries no forwarding header.
Either alone is enough; both are there.

### 16.5 The operator's command

`sudo scripts/feishu-channel.sh <action>` on the console host. One channel per host.

| Action | What it does |
|---|---|
| `register --agent <id> --name <bot name> --app-id <cli_…> [--tenant-key <key>]` | Registers the channel for that one Agent of this environment (`backend/scripts/feishu_channel.py`, as the back end's user — a root-owned file beside the ledger would stop the back end). The channel key is written to `/etc/launchpad-feishu/channel-key` and never shown; the settings file is written; the process is installed and started |
| `set-tenant --tenant-key <key>` | Sets the organization whose members may write to the bot — once. Until then the bot answers nobody, and the process logs the organization of a message it ignored (`journalctl -u launchpad-feishu`): that is where the key is read |
| `end` | **Stop-loss.** Stops and disables both units, ends the channel in the ledger — its key stops working, every binding's credential is deleted and its kept sign-in revoked — and removes the key, root's copy of the secret and the process's store |
| `restart` | After the application secret changed in the parameter store |
| `status`, `list` | The units; the channels in the ledger |
| `bindings [--account …] [--sender …] [--limit N]` | The record: who was bound to which sender (the whole id), when, and when and why it ended |

**When the bot may have been taken over, or the application secret leaked** — both, in
either order:

1. on the host: `sudo scripts/feishu-channel.sh end`;
2. at the chat platform: the application's owner resets the application secret.

To bring it back: the owner overwrites the parameter with the new secret, the operator
registers again, everybody binds again. `bindings` still answers who was bound before.

### 16.6 Install, update, upgrade

- `scripts/install_feishu_channel.sh` (root; `--dry-run` prints) makes the user, copies
  the package, syncs the environment, installs the units; it starts them only where a
  channel is registered. `feishu-channel.sh register` runs it.
- `scripts/host-update.sh` runs it after the back end is healthy, on a host that has a
  channel (`/etc/launchpad-feishu/channel.env`), so an update refreshes the code and
  restarts the process; a failure there is a WARNING, not a failed update. Messages that
  arrive while the process is down are pushed again by the platform (15 s, 5 min, 1 h,
  6 h) and are answered once.
- **An environment installed before this release** needs its host stack on this release's
  template before a channel can be registered: the role's inline policy gains the read of
  the one parameter. `scripts/host_stack_update.py plan --stack host --current-template`
  shows exactly one line — `Modify InstanceRole`, `replacement=False`, `Policies` — and
  `apply` executes it; the instance is not touched. An environment that will not attach a
  bot may leave its stack as it is: nothing else reads that statement.
