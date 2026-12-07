# LangGraph extraction fixtures

Each file is a set of span records that the extraction tests read
(`tests/evaluation/test_langgraph_extraction.py`, `test_typescript_extraction.py`,
`test_skill_catalog.py`).

| File | What it holds |
|---|---|
| `doc_examples.json` | The example spans of the AgentCore Evaluations documentation page on LangGraph (both instrumentation libraries, both delivery modes), and hand-written cases the page omits: a turn that ends after a tool call, a checkpointer's replayed history, block-list content. |
| `recorded_create_agent.json` | One three-turn session of a BYOC LangGraph `create_agent` agent on AgentCore Runtime (ADOT with opentelemetry-instrumentation-langchain 0.62). The third turn ends on a `return_direct` tool. |
| `recorded_return_direct.json` | One session of a BYOC LangGraph agent on AgentCore Runtime whose third turn ends on its `return_direct` weather tool. |
| `typescript.json` | One three-turn session per TypeScript agent, run locally under ADOT Node with the traces exporter pointed at a sink that writes `aws/spans`-shaped records: Strands Agents TS, and a LangGraph.js `createReactAgent` under each of the three TypeScript LangChain instrumentations. Each case carries the agent's own replies, which are the truth for the answers. |
| `typescript_runtime.json` | The same four agents as BYOC containers on AgentCore Runtime, one three-turn session each, read from `aws/spans`. The truth is the reply the console streamed. |
| `deepagents_split.json`, `deepagents_unified.json` | A Deep Agents agent with `SkillsMiddleware` over a real file system and a scripted offline model, made by `make_deepagents.py`. Node spans of middleware other than `SkillsMiddleware` are left out to keep the files small; the mapper ignores node spans either way. |

Every conversation in the recorded files was driven with three fixed test prompts against
test agents: each user message is one of those prompts. The identifiers in them are made up.
Account ids, microVM host names, trace ids, span ids, session ids, request ids and the
runtimes' names were replaced, the same value by the same made-up value throughout, and
resources are reduced to `service.name`.
