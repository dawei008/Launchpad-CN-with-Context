"""The console has no editor for a system preset (static contract of the pages).

A preset is installed, repaired and uninstalled on its card — nothing about its spec can
be changed from the console or from a request body (`tests/test_system_agents.py` holds
the route's side). This pins
what the pages may and may not contain: the card's only writes are the maintenance
routes, the ONE repair button forces a re-publish only after a failed deploy, the page
around the cards is the cards and nothing else, and the V2 list never offers EDIT on a
preset. The
behaviour itself is exercised by the vitest suites
(`SystemPresetsPanel.test.tsx`, `v2/pages/Agents.test.tsx`).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src"
PANEL = FRONTEND / "pages" / "create" / "SystemPresetsPanel.tsx"
PAGE = FRONTEND / "pages" / "SystemPresets.tsx"
KNOBS = FRONTEND / "lib" / "agent-knobs.ts"
SPEC = FRONTEND / "lib" / "agent-spec.ts"
API = FRONTEND / "lib" / "api.ts"
APP = FRONTEND / "App.tsx"
V2_AGENTS = FRONTEND / "v2" / "pages" / "Agents.tsx"
V2_AGENT_URLS = FRONTEND / "v2" / "pages" / "agents" / "classicUrl.ts"
V2_WIZARD = FRONTEND / "v2" / "pages" / "agents" / "AgentWizard.tsx"
V2_WIZARD_KIT = FRONTEND / "v2" / "pages" / "agents" / "wizardKit.tsx"

pytestmark = pytest.mark.skipif(not PANEL.is_file(), reason="frontend sources not present")


def _src(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_the_card_writes_through_the_maintenance_routes_only() -> None:
    panel = _src(PANEL)
    calls = sorted(set(re.findall(r"\bapi\s*\.\s*(\w+)\(", panel)))
    assert calls == ["getSystemPresetJob", "installSystemPreset", "listSystemPresets",
                     "uninstallSystemPreset"]
    # the body is `{}` — the server decides whether anything is re-published — except
    # after a failed deploy, where nothing it compares has changed
    assert 'const force = kind === "repair" && repairReason(preset) === "failed";' in panel
    assert "api.installSystemPreset(preset.key, force ? { force: true } : {}, startedIn)" in panel
    assert panel.count("force: true") == 1
    # one repair button, labelled by its reason
    assert panel.count("data-testid={`repair-${preset.key}`}") == 1


def test_the_install_body_type_carries_force_and_nothing_else() -> None:
    api = _src(API)
    assert "export interface SystemPresetInstallInput {\n  force?: boolean;\n}\n" in api
    info = api[api.index("export interface SystemPresetInfo {"):]
    info = info[: info.index("\n}\n")]
    assert 'method: "zip_runtime";' in info
    for field in ("settings", "defaults", "knowledge_bases", "allowed_tools", "memory:",
                  "model_origin", "skill_version"):
        assert field not in info, field


def test_the_page_is_the_cards_and_nothing_else() -> None:
    page = _src(PAGE)
    assert "<SystemPresetsPanel" in page
    # no form, no request of its own, no mode: an agent is created in the V2 wizard
    for word in ("api.", "fetch(", "useState", "useEffect", "mode", "step", "createAgent",
                 "redeployAgent", "installSystemPreset"):
        assert word not in page, word
    app = _src(APP)
    # `/agents/:id/edit` is a redirect to the V2 view, which sends a preset to its page
    route = app[app.index("function AgentsEditRoute()"):]
    route = route[: route.index("\n}\n")]
    assert "<Navigate to={agentId ? v2EditPath({ id: agentId })" in route
    assert "getAgent" not in route and "SystemPresets" not in route


def test_the_v2_list_never_offers_edit_on_a_preset() -> None:
    agents = _src(V2_AGENTS)
    assert 'canDeploy && a.status !== "deploying" && !a.system,' in agents
    assert "isAdmin" not in agents[agents.index("function useAgentPermissions()"):][:700]
    assert "const elsewhere = data && data.system ? SYSTEM_AGENTS_PATH : null;" in agents
    urls = _src(V2_AGENT_URLS)
    assert 'export const SYSTEM_AGENTS_PATH = "/agents/new";' in urls
    assert "/edit`" not in urls


def test_the_knob_helper_matches_the_backend_contract() -> None:
    knobs = _src(KNOBS)
    assert "MAX_TOKENS_CEILING = 131072" in knobs
    # the ordinary create defaults the shared form starts on = AgentSpec defaults
    assert "DEFAULT_MAX_ITERATIONS = 100" in knobs
    defaults = _src(FRONTEND / "lib" / "agent-defaults.ts")
    assert "DEFAULT_TIMEOUT_SECONDS = 3600" in defaults
    defaults_import = "import { DEFAULT_HARNESS_NATIVE_TOOLS, DEFAULT_TIMEOUT_SECONDS } from"
    assert f'{defaults_import} "./agent-defaults";' in _src(SPEC)
    from app.schemas.agent import MAX_TOKENS_CEILING, AgentSpec

    assert MAX_TOKENS_CEILING == 131072
    fields = AgentSpec.model_fields
    assert fields["max_iterations"].default == 100
    assert fields["timeout_seconds"].default == 3600


def test_the_shared_form_carries_the_harness_knobs() -> None:
    kit = _src(V2_WIZARD_KIT)
    for testid in ("v2-agent-max-tokens", "v2-agent-max-iterations", "v2-agent-timeout"):
        assert f'data-testid="{testid}"' in kit, testid
    # sent for the harness only (the other methods' schema refuses them): the spec builder
    # is the form model of the wizard
    spec = _src(SPEC)
    assert 'method === "harness" && intOrNull(maxTokens)' in spec
    assert "buildAgentSpec(form, specCatalogs)" in _src(V2_WIZARD)


def test_the_catalogues_have_the_cards_strings() -> None:
    panel = _src(PANEL)
    reasons = re.search(r'function repairReason\(preset: SystemPresetInfo\): ([^{]+)\{', panel)
    assert reasons is not None
    declared = sorted(re.findall(r'"(\w+)"', reasons.group(1)))
    assert declared == ["default", "failed", "release", "snapshot"]
    for locale in ("en", "zh-CN"):
        data = json.loads((FRONTEND / "locales" / locale / "common.json").read_text("utf-8"))
        create = data["create"]
        system = create["system"]
        assert sorted(system["repairHint"]) == declared, locale
        assert system["repair"] and system["repairSnapshot"], locale
        assert sorted(system["confirm"]) == ["install", "installTitle", "uninstall",
                                             "uninstallTitle"], locale
        # the knob group holds the messages the V2 wizard shows and nothing else
        assert sorted(create["knobs"]) == ["errors"], locale
        assert sorted(create["knobs"]["errors"]) == ["maxIterations", "maxTokens", "timeout"]
        errors = data["apiErrors"]
        for kept in ("system_agent.not_publishable", "system_agent.bundle_invalid",
                     "system_agent.uninstalling", "agent.system_managed"):
            assert errors.get(kept), (locale, kept)
