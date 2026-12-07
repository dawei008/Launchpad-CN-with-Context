"""A new Managed Harness starts with both native tools; stored/API specs never gain them."""

from pathlib import Path

from app.schemas.agent import AgentSpec

FRONTEND = Path(__file__).resolve().parents[2] / "frontend/src"
BOTH = ["shell", "file_operations"]


def test_the_api_spec_default_stays_empty_so_redeploys_never_gain_shell():
    spec = AgentSpec(name="api-agent", method="harness", system_prompt="Be careful.")
    assert spec.native_tools == []


def test_the_create_wizard_starts_from_the_shared_default():
    defaults = (FRONTEND / "lib/agent-defaults.ts").read_text(encoding="utf-8")
    assert 'DEFAULT_HARNESS_NATIVE_TOOLS = ["shell", "file_operations"]' in defaults
    form = (FRONTEND / "lib/agent-spec.ts").read_text(encoding="utf-8")
    assert 'nativeTools: method === "harness" ? [...DEFAULT_HARNESS_NATIVE_TOOLS] : [],' in form
