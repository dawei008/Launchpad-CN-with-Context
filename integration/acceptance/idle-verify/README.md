# idle-verify: does a turn still get its answer after its runtime has been idle?

AgentCore ends a runtime session's environment about 912 seconds after the session's last activity, and still
gives it the requests that arrive from about 907 seconds on. These three scripts send a second turn after a
chosen idle time on each path and read back what the logs say.

| Script | What it does |
|---|---|
| `iv.py` | Creates the round's own accounts (a test administrator in the provider's console-administrators group, and members), one Harness agent with COA's gateway tools, and runs trials: `chat` (the console's conversation page), `v1` (the public API with the member's own credential), `tool` (the console's "try a tool": gateway → COA's dedicated MCP service). Cleans up what it created. |
| `mcp.py` | The same idea at the entry's MCP endpoint as one of the round's members: one MCP session per waiting time; `k<seconds>` keeps the MCP runtime busy so that only the question service idles. |
| `logs.py` | Read-only: COA's audit lines of the dedicated runtime (`audit`), cut / refusal / resend / start-up events of the runtimes and the entry (`events`), raw lines (`raw`). Masks ids, addresses, e-mail addresses and tokens. |
| `judge.py` | No network: prints the round's plan (`plan`, `plan --mcp`) and judges the result files of the two scripts above — every turn after the wait must be answered; one that is not is marked `aws-text` when the caller read AgentCore's words. |

Rules built in: every identifier comes from the deployment's variable file; the prefix of everything created must
start with `e2e-`; the administrator is this round's own test administrator, never the built-in one and never
the owner's account; state (generated passwords, the agent's id, API credentials) lives outside the git checkout,
readable by the owner only, and nothing secret is printed.

```sh
export IV_ENV_FILE=<the deployment's variable file> IV_STATE_DIR=<a directory outside the checkout>
export IV_CA_FILE=<the CA of the console and the entry> IV_PROFILE=<an AWS profile>   # IV_PREFIX defaults to e2e-idle
python3 iv.py accounts-create && python3 iv.py agent-create && python3 iv.py credentials-create b g
python3 iv.py trials plan.json        # [{"path": "chat", "user": "a", "idle": 1020}, {"path": "tool", "user": "d", "idle": 906}, …]
python3 mcp.py h 903 908 910 k908 k910
python3 logs.py audit 10:28:30 10:47:30 && python3 logs.py events 10:43:30 10:45:10
python3 iv.py conversations && python3 iv.py cleanup-credentials && python3 iv.py cleanup-agent && python3 iv.py cleanup-accounts
```

A trial's `idle` is the time between the end of the warm turn and the start of the turn after the wait.
`fresh_session_before: N` sends that turn in a new conversation warmed N seconds earlier (the agent's runtime is
warm, only COA's side of the user's session is idle); `then_retry: N` asks again every N seconds, three times at
most, when the turn after the wait did not answer. On the `tool` path the question service receives the call
about 3 seconds after the turn starts, and on `chat` / `v1` about 4 seconds after (a warm agent).

## The round (cases A, B, C)

On a deployed environment (both
products: the console's back end, and COA's entry and MCP images):

```sh
python3 iv.py accounts-create && python3 iv.py agent-create && python3 iv.py credentials-create b g e
python3 judge.py plan > "$IV_STATE_DIR/plan.json"              # 11 trials, one member each: chat 898-906, v1 902-908, tool 909-912
python3 iv.py trials "$IV_STATE_DIR/plan.json" &               # about 19 minutes
python3 mcp.py h 903 907 908 909 910 911 k908 k909 k910 k911 k912   # the same list: judge.py plan --mcp
wait
python3 judge.py "$IV_STATE_DIR"/trials-*.json "$IV_STATE_DIR"/mcp-*.json   # exit 0: every turn after the wait was answered
python3 logs.py events <first turn after the wait, UTC> <last answer, UTC> && python3 logs.py audit <the same two>
```

What must be seen, per case:

| | Trials | A turn that is not sent again or waited out | What must be seen | In the logs |
|---|---|---|---|---|
| A | `chat` 901, 904, 906; `v1` 902, 905 (898 and 908 are the two sides of the window) | failed after about 5 s with AgentCore's sentence | answered, 15–45 s | the back end's journal on the console host: `agentcore_runtime_not_ready … sent_again=true`, then `agentcore_runtime_not_ready_recovered … agentcore_resends=N total_ms=…` (`journalctl -u launchpad-backend --since … \| grep agentcore_runtime_not_ready`) |
| B | `mcp.py` 907, 908 (both runtimes idle) | "The answer was interrupted", 9 s | answered, about 30 s | entry: `agentcore_answer_cut sent_again=true` → `agentcore_answer_cut_recovered attempts≥2`; no `agentcore_call_failed status=200` |
| C | `tool` 909–912; `mcp.py` k908–k912 | `CM 424 …` with AgentCore's sentence, 5–7 s | answered, 20–35 s | MCP service: `cm_invoke_not_ready retry=true` → `cm_invoke_stream_cut_recovered first=refused`; audit line `cm_stream_retries ≥ 1`, `outcome=ok`, still one line per call. Entry (when its own first answer is the refusal): `agentcore_runtime_not_ready sent_again=true` → `agentcore_runtime_not_ready_recovered` |

A trial that lands outside the window (no cut and no refusal in the logs) proves nothing either way: the
platform decides to the second, so repeat it with the neighbouring second. A turn that is not answered must
still read one of the products' own sentences (`judge.py` marks it `our-sentence`); `aws-text` is a defect
whatever the cause. Not covered by these scripts, to do by hand: the Playground and the data pages (through
the entry to the question service: a streamed question in the window shows "The service is starting" or "The
answer was interrupted" with Retry), a BYOC agent and an A2A agent (their turn is not sent again: the
conversation shows "The agent is starting. Ask again in a moment." and asking again answers).
