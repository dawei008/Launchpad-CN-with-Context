# The callers of the serve runtime

Who may invoke the serve runtime (the Context Manager) of a China-region deployment, and the
resource policy that says so. Since 1.0.11.

## 1. Why

Inbound to the serve runtime is IAM (`AGENTCORE_INBOUND_AUTH=iam`): a request is admitted
when its signature belongs to a principal that may perform
`bedrock-agentcore:InvokeAgentRuntime` on the runtime. Until 1.0.11 only identity policies
decided that, so every role of the account whose policy allows the action on this runtime -
or on `runtime/*`, as a role that invokes agents does - could send serve a request. Serve
then still requires a user's token (`coa_serve/auth.py`), so what stood between such a role
and a person's data was that the role holds no token of that person.

The resource policy removes the role instead. The runtime admits the roles this deployment
itself gave the invocation to and refuses everybody else with an explicit deny, whatever
their identity policy allows. Reading data then needs both: one of those roles, and a
person's token.

It is hardening of its own. Nothing else depends on it, and it changes nothing for the
callers: no request, header or answer is different.

## 2. The callers

Each stack that grants a role the invocation of the serve runtime records that role
(`infra/lib/utils/serve-callers.ts`), one SSM parameter per stack, under the environment's
own name:

| Parameter | Recorded by | Roles | What they do |
|---|---|---|---|
| `/<prefix>/<env>/serve/callers/entry` | serve stack | the entry's task role | forwards `/agentcore/serve/` (the data pages, the REST API) |
| `/<prefix>/<env>/serve/callers/data-layer` | data-layer stack | the data-layer API function's role | the data-layer API's queries |
| `/<prefix>/<env>/serve/callers/mcp` | MCP stack | the MCP runtime's role | the MCP tools, for users |
| `/<prefix>/<env>/serve/callers/mcp-service` | MCP stack, only where a service identity is configured (`mcp_service_identities`) | the role of every service runtime | the MCP tools, for a console's agents |

The value is the role ARNs, comma-separated. The first three are always there. The fourth
is a parameter of its own so that configuring a service identity adds resources to the MCP
stack and changes none; the same stack writes the third, so where the third is there and
the fourth is not, the deployment has no service runtime.

`infra/test/serve-callers.test.ts` reads the
synthesized templates and fails when a role is granted the invocation and not recorded,
when a statement could cover the serve runtime without naming it (`*`, `runtime/*`, a name
pattern), or when something is recorded that has no grant.

**Adding a caller.** A stack that lets another role invoke the serve runtime records it in
the same change: one more ARN in its group, or a new group - then add the group to
`SERVE_CALLER_GROUPS`, to `CALLER_GROUPS` of `scripts/cn_serve_runtime_policy.py` and to
the table above. A role that is granted and not recorded has every query refused once the
policy is on.

## 3. The policy

`AWS::BedrockAgentCore::ResourcePolicy` is not registered in `aws-cn`, so the policy is
written by an operator's script, `scripts/cn_serve_runtime_policy.py`, on the runtime and
on its DEFAULT endpoint. Four statements, the shape a service runtime's policy has
(`mcp-service-identity.md`, section 4), for several callers:

1. Allow the recorded roles `InvokeAgentRuntime`. Each has it by identity policy already;
   the statement hands out nothing.
2. Deny everyone who is none of those roles every invoke action
   (`ArnNotEquals` on `aws:PrincipalArn`, all the recorded ARNs).
3. Deny everyone, the callers included, the invoke actions that are not a plain invoke:
   commands and shells in the runtime, WebSocket invocations, invoking for a user. No
   caller uses one.
4. Deny everyone `InvokeAgentRuntime?*`: invoke actions AWS adds later.

Only invocations are denied: updating and deleting the runtime, and replacing or removing
the policy, stay with whoever deploys.

## 4. Operating it

```bash
python3 scripts/cn_serve_runtime_policy.py put    --region <region> --resource-prefix <prefix> --env <env>
python3 scripts/cn_serve_runtime_policy.py verify --region <region> --resource-prefix <prefix> --env <env>
python3 scripts/cn_serve_runtime_policy.py show   --region <region> --resource-prefix <prefix> --env <env>
python3 scripts/cn_serve_runtime_policy.py remove --region <region> --resource-prefix <prefix> --env <env>
```

| When | What |
|---|---|
| After every deployment of the stacks (an installation, an upgrade) | `put`, wait a minute, `verify`, then the smoke tests. A deployment may have replaced the runtime (a new runtime has no policy) or recorded another caller. The deployment tool does these as steps `serve-policy-put`, `serve-policy-verify`, `serve-policy-show`. |
| Periodically | `verify --check-only`: exit 1 when a policy is missing, was changed, or a caller is recorded that the policy does not admit. Sends no probe. |
| A caller's queries fail with `AccessDeniedException … explicit deny in a resource-based policy` | `show`: is the role among the recorded callers? If the stacks recorded it after the last `put`, run `put` again. If nothing records it, see "Adding a caller" - and `remove` restores the state before 1.0.11 at once. |
| Taking it off | `remove`. The runtime is then as open as before 1.0.11; nothing else changes. |

What each command reads and refuses:

- The runtime is read from `/<prefix>/serve/runtime-arn` and must be
  `<prefix>_<env>_context_manager` by name; the script touches no other runtime. (The
  parameter is shared by the environments of one prefix: where another environment was
  deployed last, the script refuses rather than write that one's policy.)
- The first three caller parameters must be there, each holding role ARNs of the runtime's
  account. A deployment that has not recorded them - one of an earlier release - gets no
  policy: one that left a caller out would refuse that caller's every query. The fourth
  may be missing (no service identity); if it cannot be read for another reason, nothing
  is written.
- `verify` proves that others are refused: it invokes the runtime as the operator (who
  must not be a recorded caller, and must be allowed by identity policy) and requires the
  refusal that names the explicit deny, three times in a row; the deny takes up to about
  40 seconds to apply. It cannot act as a caller. That the callers still reach the runtime
  is shown by what runs after it: a question on a data page (the entry), a question to an
  agent (a service runtime), a tool call on the MCP endpoint (the MCP runtime).

## 5. What it does not do

- It does not tell the callers apart: each recorded role may invoke as before, for any
  user whose token it presents.
- It does not replace the token check in serve.
- The identity policies of the callers are unchanged, and so are those of every other
  role: a role with `runtime/*` keeps that statement and is refused by this runtime's
  policy.
