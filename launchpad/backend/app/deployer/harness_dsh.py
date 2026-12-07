"""DeepSeek Harness template of the Harness method (`AgentSpec.harness_template == "deepseek"`).

The self-built Harness bundle is rendered exactly as for the default template — model
block, Gateway MCP clients (SigV4 + principal carrier), knowledge-base tools, builtins, A2A
peers, the memory library, the skills fetcher, the config-bundle reader — and this module
then swaps the agent loop: three files are added (`launchpad_dsh_engine.py`, the loopback
MCP bridge and the dsh overlay) and one block is grafted in front of the entrypoint that
REDEFINES `_launchpad_invoke_unscoped` to drive the DeepSeek Harness runtime. The Strands
`Agent` is never built; everything above the block stays byte for byte, so a platform fix
to any shared module reaches both templates.

Why a code zip and not a container: measured on an AgentCore code-zip runtime
(PYTHON_3_13, aarch64, glibc 2.34) — the SDK's bundled runtime binary (182 MB) keeps its
exec bit through `build_zip`, runs from /var/task, cold start ≈ 6 s, warm ≈ 1.3 s, RSS
72 MB; the package is 120 MB zipped. Contract: docs/cn/interfaces/harness-template.md.
"""

from __future__ import annotations

from pathlib import Path

from app.schemas.agent import AgentSpec

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates" / "harness_dsh"
# One pin for the SDK and its same-version runtime wheel (`deepseek-harness-runtime-bin`,
# an exact dependency of the SDK). The engine module states the version it was verified
# against (`DSH_SDK_VERSION`); a test keeps the two equal.
DSH_SDK_VERSION = "0.2.2rc2"
DSH_REQUIREMENTS = [f"deepseek-harness-sdk=={DSH_SDK_VERSION}"]
ENGINE_FILES = {
    "launchpad_dsh_engine.py": "engine.py.tmpl",
    "launchpad_dsh_bridge.py": "bridge.py.tmpl",
    "launchpad_dsh_overlay.yml": "overlay.yml.tmpl",
}
ENGINE_START = "# <launchpad-dsh-engine:v1>"
ENGINE_END = "# </launchpad-dsh-engine:v1>"
ENTRYPOINT_ANCHOR = "@app.entrypoint"
# With the principal carrier the Strands loop is already `_launchpad_invoke_unscoped` and
# the entrypoint is the carrier's wrapper around it; without it the entrypoint is the loop.
CARRIER_TURN = "async def _launchpad_invoke_unscoped("
PLAIN_ENTRYPOINT = "\n@app.entrypoint\nasync def invoke(payload, context):\n"
STRANDS_LOOP = "\nasync def _launchpad_strands_invoke(payload, context):\n"
MAIN_GUARD = '\nif __name__ == "__main__":'


class DshGraftError(ValueError):
    """The rendered Harness main no longer has the shape this graft relies on."""


def engine_files() -> dict[str, str]:
    """The three bundle files of the template, keyed by their path in the bundle."""
    return {
        name: (TEMPLATE_DIR / source).read_text(encoding="utf-8")
        for name, source in ENGINE_FILES.items()
    }


def graft_engine(main: str, spec: AgentSpec) -> str:
    """`main` with the DeepSeek Harness turn in place of the Strands loop.

    With the principal carrier the block sits right before the entrypoint and REDEFINES
    `_launchpad_invoke_unscoped` (the carrier's wrapper looks the name up at call time).
    Without it the Strands entrypoint is renamed (dead code) and the block ends in a new
    entrypoint. Either way it reads only names the graft pipeline already put into `main`.
    """
    if ENGINE_START in main:
        return main
    for name in ("def resolve_system_prompt(", "def _launchpad_tool_descriptions(",
                 "def recall_context(", "resolve_s3_skills", "make_memory_hooks", "\ntools = "):
        if name not in main:
            raise DshGraftError(f"the rendered Harness main lacks {name.strip()!r}")
    index = main.rfind("\n" + ENTRYPOINT_ANCHOR)
    if index < 0:
        raise DshGraftError(f"no `{ENTRYPOINT_ANCHOR}` in the rendered Harness main")
    entrypoint = ""
    if CARRIER_TURN not in main:
        # no principal carrier: the entrypoint IS the Strands loop. It loses its decorator
        # and its name (dead code from here on) and a new entrypoint calls the DeepSeek turn.
        if PLAIN_ENTRYPOINT not in main[index:]:
            raise DshGraftError("the rendered Harness entrypoint is not the expected "
                                "`async def invoke(payload, context)`")
        main = main[:index] + main[index:].replace(PLAIN_ENTRYPOINT, STRANDS_LOOP, 1)
        index = main.rfind(MAIN_GUARD)
        if index < 0:
            raise DshGraftError('no `if __name__ == "__main__":` in the rendered Harness main')
        entrypoint = (
            "\n@app.entrypoint\nasync def invoke(payload, context):\n"
            "    async for event in _launchpad_invoke_unscoped(payload, context):\n"
            "        yield event\n\n"
        )
    block = f'''
{ENGINE_START}
# harness_template "deepseek": the turn runs in the DeepSeek Harness runtime (one `dsh`
# subprocess per session, driven by launchpad_dsh_engine). The Strands agent above is never
# built; the platform modules it would have used are handed to the engine instead.
import launchpad_dsh_engine as _launchpad_dsh
from model.load import MODEL_ID as _LAUNCHPAD_DSH_MODEL_ID
from model.load import MODEL_MAX_TOKENS as _LAUNCHPAD_DSH_MAX_TOKENS
from model.load import _capture_workload_token as _launchpad_dsh_capture_token
from model.load import _model_provider as _launchpad_dsh_model_provider
from model.load import _resolve_api_key as _launchpad_dsh_resolve_api_key


def _launchpad_dsh_model():
    """The agent's model for the runtime: its OpenAI-compatible provider row and the key
    AgentCore Identity holds for it (resolved on the request path, cached per process)."""
    provider = _launchpad_dsh_model_provider(_LAUNCHPAD_DSH_MODEL_ID)
    if provider.get("kind") != "openai_compatible" or not provider.get("base_url"):
        raise RuntimeError(
            "the DeepSeek Harness template needs a model served by an OpenAI-compatible "
            f"provider; {{_LAUNCHPAD_DSH_MODEL_ID!r}} is not one — pick such a model and "
            "re-publish the agent"
        )
    _launchpad_dsh_capture_token()
    return _launchpad_dsh.ModelRoute(
        model_id=_LAUNCHPAD_DSH_MODEL_ID,
        api_model_name=str(provider["api_model_name"]),
        base_url=str(provider["base_url"]),
        api_key=_launchpad_dsh_resolve_api_key(str(provider["credential_provider"])),
        max_tokens=int(_LAUNCHPAD_DSH_MAX_TOKENS),
    )


_LAUNCHPAD_DSH_DEPS = _launchpad_dsh.EngineDeps(
    agent_name={spec.name!r},
    tools=tools,
    model=_launchpad_dsh_model,
    system_prompt=resolve_system_prompt,
    tool_descriptions=_launchpad_tool_descriptions,
    recall=recall_context,
    recall_query=_launchpad_recall_query,
    memory_hooks=make_memory_hooks,
    skill_sources={list(spec.skills)!r},
    resolve_skills=resolve_s3_skills,
    timeout_seconds={spec.timeout_seconds!r},
)


async def _launchpad_invoke_unscoped(payload, context):  # noqa: F811 - the DeepSeek turn
    async for event in _launchpad_dsh.invoke(payload, context, _LAUNCHPAD_DSH_DEPS):
        yield event
{ENGINE_END}
'''
    return main[:index] + "\n" + block + entrypoint + main[index:]
