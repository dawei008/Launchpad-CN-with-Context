# Teardown / 资源清理

Cleaning up has two distinct scopes: the **demo resources** you create while
using the platform (agents, datasets, canaries), and the **environment's infra**
bootstrap provisioned once. Retire demo resources first, then the infra.

中文版: [teardown.zh-CN.md](teardown.zh-CN.md)

> **Safety rule.** Never delete resources you did not create. Teardown only
> touches the `launchpad*` / `launchpad_*` resources of the ONE environment you name;
> it will not remove another environment's or anything else in your account. Review the dry-run output before you confirm.

## 1. Demo resources (per-agent, reversible from the platform)

These are created through the console or API and removed the same way — the
environment's infra is not affected.

| Resource | How to remove |
|---|---|
| **Agents** | Console agent list, or `DELETE /api/agents/{id}`. This tears down the agent's runtime resources, soft-deletes the ledger row and deletes the agent's own A2A registry record. |
| **Eval datasets** | Console Evaluation page, or `DELETE /api/eval/datasets/{id}`. |
| **Eval runs / runtime canaries** | Runs and canaries are ledger rows over AWS-side artifacts. Remove a run that produced no result (`failed` / `stopped`) with `DELETE /api/eval/runs/{run_id}`; completed runs are the evaluation history and stay. Use a canary's **cleanup** action (`POST /api/runtime-canaries/{id}/action` with `{"action":"cleanup"}`) to remove its two endpoints, the per-arm online-evaluation configurations and the superseded zips. |
| **Registry records** | Disable a record from the Registry console, or `POST /api/registry/records/{id}/action` with `{"action":"disable"}` — this moves it to `DEPRECATED` (terminal). |
| **`/v1` access credentials** | Each person revokes their own on the **API access** page (`DELETE /api/auth/api-credentials/{id}`, or all at once with `DELETE /api/auth/api-credentials`); disabling or deleting the account ends them too. |

Delete demo agents when you are done with them so you stop paying for their
runtime and stored artifacts. The golden-path E2E
(`backend/scripts/e2e_golden_path.py`) does exactly this in its cleanup step:
delete the dataset, disable the registry record it registered, delete the agents.

## 2. The environment's infra (bootstrap-provisioned, one command)

Everything `make bootstrap` created for **one named environment** is removed by
`scripts/teardown.py`, in reverse creation order so dependents go first. It also sweeps
that environment's per-agent IAM roles, including the orphans a failed agent deletion
can leave behind.

There is no default environment. An account may also hold a deployment whose
resources carry no suffix, so the script must be told which environment it is in, twice:
`--env <name>` on the command line and `LAUNCHPAD_ENV_NAME` of the process (on the host:
the values of `/etc/launchpad/env`). If either is missing, they differ, or the name is a
reserved one (empty, `default`), it exits with status 2 before listing or deleting
anything. Every name below ends in `-<env>`:

```
Gateway targets of launchpad-gw-<env>                    # dependents of the gateway
   → Gateway launchpad-gw-<env>                            # matched by name; waits for targets to drop out
      → Credential provider launchpad-gw-m2m-<env>         # OAuth2
         → Evaluation worker runtime, then its log groups
            → Policy interceptor                           # function launchpad-policy-interceptor-<env>, its log group
               → Code-evaluator functions, roles, log groups   # launchpad-evalfn-* tagged launchpad:managed AND launchpad:env=<env>
            → Per-agent IAM roles                          # launchpad-agent-* tagged launchpad:agent-id AND launchpad:env=<env>
               → Model credentials, then Connections       # launchpad-*-<env>, lpconn-<env>-*
               → Policy decisions log group /launchpad/policy/decisions-<env>
                  → (wait for the interceptor's network interfaces to be released)
                  → The interceptor's role                 # after the wait: Lambda removes the interfaces with it
                  → Host stack                             # only when LAUNCHPAD_EC2_STACK_NAME names it; must end in -<env>; waited on
                     → CDK stack launchpad-memory-<env>      # queue, extractor Lambda
                        → CDK stack launchpad-base-<env>      # S3 auto-empties, ECR force-deletes
                           → CDK stack launchpad-memory-domain-<env>   # the environment's own OpenSearch domain
                              → Log groups /aws/lambda/<one of the three stack names>-…   # the stacks' own functions, last
```

**Always dry-run first** to see exactly what would be removed:

```bash
cd backend
uv run python ../scripts/teardown.py --env <name> --dry-run   # list targets, delete nothing
uv run python ../scripts/teardown.py --env <name> --yes       # delete
```

Flags: `--env <name>` (required), `--region <region>` (defaults to the configured
region), `--dry-run` (list only), `--yes` (required to actually delete — without it,
teardown behaves as a dry-run).

The console NLB stack is not part of this script. Delete it first with
`scripts/delete_console_nlb.py --env <name> --stack-name launchpad-cn-console-nlb-<name>`
(a dry run unless `--yes` is given). The console's Elastic IP belongs to the addresses
stack and is not released by either script.

Notes:

- Deletion is **ordered dependents-first**: gateway targets are
  deleted before their gateway (the gateway delete waits, bounded, for the
  targets to disappear and retries once the API stops reporting a conflict), and
  everything before the CDK stacks. A step that fails does not stop the ones after it,
  but the run ends with `teardown NOT complete`, names each failed step with its reason
  and exits 1. A run that deleted everything ends with `teardown complete` and exits 0.
  Run it again after a failure: what is gone is skipped.
- The host stack's deletion is waited on (up to 40 minutes). If the stack ends in
  `DELETE_FAILED`, the step fails with the resources CloudFormation could not delete and
  its reason for each.
- The base stack deletion runs `cdk destroy --force` with the environment's context;
  the S3 artifacts bucket auto-empties and the ECR repo force-deletes as part of the
  stack. The memory and domain stacks are deleted through CloudFormation and waited on.
  The log groups Lambda created for these stacks' own functions
  (`/aws/lambda/<stack name>-…`, the custom-resource handlers) belong to no stack and are
  deleted after the last of them.
- The five unsuffixed stack names (`launchpad-base`,
  `launchpad-memory`, `launchpad-memory-domain`, `launchpad-cn-ec2`,
  `launchpad-cn-console-nlb`) are refused by the deletion step itself, whatever the
  configuration says.
- Targets are discovered by exact name or exact name shape — the gateway by **name**
  (never by the ids in `config/launchpad.yaml`, which may be stale), the credential
  provider, the stacks, and the evaluation worker Runtime by the exact shape
  `<base>_<6 hex>` of its env-suffixed name — resources outside those names are never
  touched.
- Model credentials are removed for **this environment only**: the AgentCore
  Identity API-key providers named `launchpad-*-<env>` (the built-in
  `launchpad-<provider>-<env>` of every registered provider) and the SSM
  key parameters `launchpad-*-<env>-api-key` the console wrote (tagged
  `launchpad:managed`). A key parameter without that tag was created by the
  operator and is listed as kept — delete it by hand. Another environment's
  names (the unsuffixed ones, another suffix) are never matched, and neither is a
  parameter of the operator's that the deployment named for the model gateway's key
  (`ModelKeyParameter`): it was read, never owned, and it stays.
- Connections are removed for this environment only: the Identity credential providers
  (API key and OAuth2) named `lpconn-<env>-…`. The prefix is the rule, and it is checked
  again right before each delete.
- The policy interceptor is removed by exact name: the Lambda function and the role
  `launchpad-policy-interceptor-<env>` and the log group `/aws/lambda/<function>`. The
  function and the role must also carry the `launchpad:managed` tag bootstrap puts on
  them; one that does not is reported as kept. The function is attached to two private
  subnets of the environment's VPC, behind a security group of the host stack. Lambda
  releases its network interfaces some minutes after the function is
  gone, and it deletes them with the function's own role, so the role is deleted after
  the wait and not with the function. The run waits — up to 20 minutes — until none is
  left in the function's security group. An interface Lambda has let go of and not
  deleted (unattached, described `AWS Lambda VPC ENI-<function name>-…`) is deleted by
  the run: that is what is left when the role was deleted before Lambda released them, and
  the run finds such interfaces through the host stack's security group. If the wait
  runs out, the role and the host stack are left as they are and the run fails.
- Code-evaluator functions (`launchpad-evalfn-…`, created only while
  `eval_code_evaluators_enabled` is on), their roles and their log groups have no
  environment in their names. Each is matched by its own tags — `launchpad:managed`
  **and** `launchpad:env` = this environment — and checked again right before the delete.
  One without the `launchpad:env` tag is never matched.
- The host stack keeps its token-signing KMS key on purpose (`DeletionPolicy: Retain`)
  and deletes the alias that names it. When the host stack is a target, the run prints
  the key id and the command that schedules its deletion; it never deletes the key.
- Per-agent IAM roles are swept only when the name starts with `launchpad-agent-`,
  the role carries the `launchpad:agent-id` tag **and** its `launchpad:env` tag is this
  environment. The stack-owned `launchpad-agent-execution-role-…` is never matched.
  Every per-agent role is tagged at creation, so the sweep also lists the roles of
  agents you have not deleted yet. Delete demo agents first (section 1) and review the
  dry-run before confirming.
- Deployed agent runtimes are demo-scoped (section 1) and are not touched by the
  script. X-Ray Transaction Search is account-wide observability and stays out of
  scope.

## After the script: what is left to remove by hand

`teardown.py` deletes what it can prove belongs to the environment. What it leaves, and
how to find it:

| What | Why it is left | How to remove it |
|---|---|---|
| The console NLB stack `launchpad-cn-console-nlb-<env>` | a separate script, and it must go **before** the host stack | `scripts/delete_console_nlb.py --env <env> --stack-name …` (dry run unless `--yes`) |
| The token-signing KMS key of the host stack | retained by the template; after the stack is gone it has no alias | the run prints its id: `aws kms schedule-key-deletion --key-id <id> --pending-window-in-days 30` |
| The console password SSM parameter, and any model key parameter created by hand | the script has no record of the first; the second is not tagged `launchpad:managed` (the run lists it as kept) | `aws ssm delete-parameter --name <the name this environment's config used>` — never an unsuffixed one |
| Runtimes and their log groups (`/aws/bedrock-agentcore/runtimes/<id>-*`) of agents that were not deleted first | the ledger that knows them goes with the host | delete agents in the console before the teardown (section 1) |
| A function or role named `launchpad-policy-interceptor-<env>` without the `launchpad:managed` tag; `launchpad-evalfn-…` resources without the `launchpad:env` tag | not provably this environment's (the run reports the first kind as kept) | check who created them, then delete by hand |
| Log groups under `eval_results_log_group_prefix`, when that setting was used | the prefix is the operator's and carries no environment | `aws logs delete-log-group` per group |
| Resources of additional workspaces in other regions or accounts (artifacts bucket `launchpad-artifacts-<account>-<region>-<env>`, ECR repository `launchpad-agents-<env>`, CodeBuild project `launchpad-agent-builder-<env>`, the three `launchpad-…-role-<region>-<env>` roles, the gateway) | the script works on one region with the caller's own credentials | by name in that account and region; every name ends in `-<env>` |
| Network interfaces of the policy interceptor, if the wait ran out | Lambda still holds them (`in-use`) | nothing: run the teardown again; it removes the ones Lambda let go of and then the role and the host stack |
| The host state stack `launchpad-cn-host-state-<env>`, its data volume and the permissions boundary `launchpad-role-boundary-<env>` | never a target (the run says so); the stack retains both | turn the stack's termination protection off, delete it, then `aws ec2 delete-volume` and `aws iam delete-policy` for the two ids its resources list |

Never part of an environment's teardown: the addresses stack (the console's Elastic IP),
the account's CDK bootstrap stack, X-Ray Transaction Search, the release bucket, and
everything with an unsuffixed name. The identity provider and the
rest of COA's side have their own list: `coa/scripts/destroy.sh` reports what each stack
keeps.

## Order of operations (recommended)

1. Delete demo **agents** (console or `DELETE /api/agents/{id}`).
2. Disable the **registry records** you registered, delete **eval datasets** and run
   each canary's **cleanup**.
3. Delete the console NLB stack (`scripts/delete_console_nlb.py`, dry run first).
4. Run `scripts/teardown.py --env <name> --dry-run`, review, then `--yes`.
5. Go through "After the script" above.
