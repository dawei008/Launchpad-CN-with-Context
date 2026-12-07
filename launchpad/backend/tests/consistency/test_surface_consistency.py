"""Cross-module consistency layer: the console surface against the
server's declarations, in one file.

Every assertion is a *differential*: two sources that the contracts say must agree are
read independently and compared — nothing here copies a number or a list out of either.
The frontend sources are read as text (the backend suite has no TypeScript runtime), the
backend sources are imported.

Sections and the contract each one cites:

* (a) **navigation ↔ route policy ↔ capabilities** — `docs/cn/interfaces/features.md`
  ("Both nav tables carry `feature`; `FeatureGate` renders NotFound for a hidden module's
  URL", `featureForPath` mapping), the sidebar's
  items equal the `features` array of `GET /api/capabilities`, `core/route_policy.py`
  (`ADMIN` marks user / workspace management, announcement publication …).
* (b) **UI option lists ⊆ server-declared sets** — the frontend comments that name their
  backend twin ("mirrors backend …STAGE_ORDER exactly", "mirrors
  `opensearch_http.MERGE_SETTINGS_*`", "same rule as the backend's …"); a constant with no
  server twin is listed as such, so the review can see the whole inventory.
* (c) **`apiErrors.*` locale keys ↔ backend error codes** — `core/errors.py` ("the frontend
  translates [codes] into the active locale"), `lib/api.ts::localizedMessage`.
* (d) **locale keys used by the code vs present** — `scripts/i18n_check.py --strict`
  (key-usage audit), with i18next plural suffixes understood.
* (e) **the data pages** (`frontend/src/coa`, COA's pages, mounted by
  `frontend/src/coa-shell`; contract: `frontend/src/coa-shell/README.md`). They keep COA's
  addresses, call COA's API (authorized by COA, absent from `ROUTE_POLICY`) and carry COA's
  message catalogue (the English sentence is the key). Sections (a) and (d) therefore read
  the console's own entries and sources, and this section holds the data pages to THEIR two
  tables: sidebar entry ↔ `coa-shell/routes.tsx` ↔ `coa-shell/paths.ts` ↔ `App.tsx`, and
  every `t("…")` message ↔ `coa/i18n/messages.zh-CN.ts`; and to the runtime configuration
  the console's host writes for them: keys the pages may read ↔ `infra/ec2/data-pages.sh` ↔
  COA's own `RuntimeConfig`.

A failing differential is a finding, kept
as `xfail(strict=True)` until the product catches up — never weakened to go green.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core import errors as errors_mod
from app.core.config import get_settings
from app.core.features import FEATURES
from app.core.route_policy import (
    ADMIN,
    BUSINESS_USER_WRITES,
    MEMBER,
    PUBLIC,
    ROUTE_POLICY,
    permission_keys,
)
from app.main import create_app
from app.services.users import PERMISSION_DEFAULTS

ROOT = Path(__file__).resolve().parents[3]
FRONTEND = ROOT / "frontend" / "src"
BACKEND_APP = ROOT / "backend" / "app"
LOCALES = FRONTEND / "locales"


# ─── frontend source readers (text, no TS runtime) ────────────────────────────


def _read(rel: str) -> str:
    return (FRONTEND / rel).read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def ts_string_array(rel: str, name: str) -> list[str]:
    """The string literals of `export const NAME(: T)? = [ ... ]`."""
    text = _strip_comments(_read(rel))
    match = re.search(rf"export const {name}\b[^=]*=\s*\[(.*?)\]", text, re.S)
    assert match is not None, f"{rel}: no `export const {name} = [...]`"
    return re.findall(r'"([^"]+)"', match.group(1))


def ts_record(rel: str, name: str) -> dict[str, Any]:
    """`export const NAME: Record<…> = { key: value, … }` with scalar / tuple values."""
    text = _strip_comments(_read(rel))
    match = re.search(rf"export const {name}\b[^=]*=\s*\{{(.*?)\n\}}", text, re.S)
    assert match is not None, f"{rel}: no `export const {name} = {{...}}`"
    out: dict[str, Any] = {}
    for key, raw in re.findall(r"([\w$.]+):\s*(\[[^\]]*\]|null|-?\d+(?:\.\d+)?)", match.group(1)):
        if raw == "null":
            out[key] = None
        elif raw.startswith("["):
            out[key] = tuple(int(v) for v in re.findall(r"-?\d+", raw))
        else:
            out[key] = float(raw) if "." in raw else int(raw)
    return out


def nav_items() -> list[dict[str, Any]]:
    """Every sidebar entry of `v2/nav.ts`: {to, feature, admin, permissions, group}."""
    text = _strip_comments(_read("v2/nav.ts"))
    body = text.split("export const V2_NAV", 1)[1].split("\n];", 1)[0]

    def permissions_of(rest: str) -> tuple[str, ...]:
        """`permissions: ["a", "b"]`, or `permissions: NAME` of a `const NAME… = [...]`."""
        found = re.search(r"permissions:\s*(\[[^\]]*\]|\w+)", rest)
        if not found:
            return ()
        value = found.group(1)
        if not value.startswith("["):
            named = re.search(rf"const {value}\b[^=\n]*=\s*(\[[^\]]*\])", text)
            assert named, f"nav.ts: permissions: {value} names no array constant"
            value = named.group(1)
        keys = tuple(re.findall(r'"([^"]+)"', value))
        assert keys, f"nav.ts: an empty permissions list ({rest.strip()[:60]})"
        return keys

    items: list[dict[str, Any]] = []
    group = None
    for match in re.finditer(r'key:\s*"(\w+)"|\{\s*to:\s*"([^"]+)"([^}]*)\}', body):
        if match.group(1):
            group = match.group(1)
            continue
        rest = match.group(3)
        feature = re.search(r'feature:\s*"(\w+)"', rest)
        items.append({
            "to": match.group(2),
            "feature": feature.group(1) if feature else None,
            "admin": "admin: true" in rest,
            "permissions": permissions_of(rest),
            "group": group,
        })
    assert items, "nav.ts parsed no entries"
    return items


def data_page_prefixes() -> list[str]:
    """`coa-shell/paths.ts::COA_PREFIXES` — the addresses the shell treats as data pages."""
    prefixes = ts_string_array("coa-shell/paths.ts", "COA_PREFIXES")
    assert prefixes, "coa-shell/paths.ts lists no prefix"
    return prefixes


def is_data_page(path: str) -> bool:
    """Re-implements `isCoaPath`."""
    return any(path == p or path.startswith(f"{p}/") for p in data_page_prefixes())


def data_page_routes() -> set[str]:
    """The data pages' own route table: every `<Route path>` of `coaRoutes()`."""
    text = _strip_comments(_read("coa-shell/routes.tsx"))
    body = text.split("export function coaRoutes()", 1)[1]
    routes = {f"/{p}" for p in re.findall(r'<Route path="([^"]+)"', body)}
    assert routes, "coa-shell/routes.tsx parsed no route"
    return routes


def console_nav_items() -> list[dict[str, Any]]:
    """The sidebar entries of the console's own pages (on Launchpad's API)."""
    return [item for item in nav_items() if not is_data_page(item["to"])]


def data_nav_items() -> list[dict[str, Any]]:
    """The sidebar entries of the data pages (on COA's API)."""
    return [item for item in nav_items() if is_data_page(item["to"])]


def path_feature_map() -> dict[str, str]:
    """`lib/capabilities.ts::PATH_FEATURE` — the gate's first-segment → feature table."""
    text = _strip_comments(_read("lib/capabilities.ts"))
    block = text.split("const PATH_FEATURE", 1)[1].split("};", 1)[0]
    return dict(re.findall(r'"?([\w-]+)"?:\s*"(\w+)"', block))


def feature_for_path(path: str, table: dict[str, str]) -> str | None:
    """Re-implements `featureForPath` so the gate and the sidebar can be compared."""
    parts = [p for p in path.split("?", 1)[0].split("/") if p]
    if parts and parts[0] == "v2":
        parts = parts[1:]
    head = parts[0] if parts else None
    return table.get(head) if head else None


def routed_v2_paths() -> set[str]:
    app = _read("App.tsx")
    v2_block = app.split('path="v2"', 1)[1].split("<Route element={<ConsoleShell />}>", 1)[0]
    return {"/v2"} | {f"/v2/{p}" for p in re.findall(r'<Route path="([^"*]+)"', v2_block)}


def flatten(obj: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(flatten(value, path))
        else:
            out[path] = value
    return out


def locale_keys(lang: str = "en") -> dict[str, Any]:
    return flatten(json.loads((LOCALES / lang / "common.json").read_text(encoding="utf-8")))


def routes_under(prefix: str) -> dict[tuple[str, str], str]:
    return {
        key: role for key, role in ROUTE_POLICY.items()
        if key[1] == prefix or key[1].startswith(f"{prefix}/")
    }


# ─── (a) navigation ↔ route policy ↔ capabilities ─────────────────────────────

# The API surface each sidebar page is built on. The page → prefix relation is the only
# hand-written input of section (a); the roles and the feature flags are read from the two
# sources being compared.
NAV_API_PREFIXES: dict[str, tuple[str, ...]] = {
    "/v2": ("/api/overview", "/api/announcements"),
    "/v2/agents": ("/api/agents",),
    "/v2/registry": ("/api/registry",),
    "/v2/knowledge-bases": ("/api/knowledge-bases",),
    "/v2/chat": ("/api/chat",),
    "/v2/memory": ("/api/memory",),
    "/v2/connections": ("/api/identity",),
    # a person's `/v1` access credentials and the pairing of a program (routers/api_access.py)
    "/v2/api-access": ("/api/auth/api-credentials", "/api/auth/pairings"),
    # what the caller's own account may do: read off the answer every page already has
    # (the role, the permissions, the validity). Their roles in the data service come from
    # COA's API, which the route table does not hold (section (e)). The page writes nothing.
    "/v2/my-access": ("/api/auth/status",),
    # the page's two tabs: the gateways, and the tool catalogue with its two demos
    "/v2/governance": ("/api/governance", "/api/tools", "/api/demos"),
    "/v2/policy": ("/api/policy-engines",),
    "/v2/observability": ("/api/observability",),
    "/v2/eval/insights": ("/api/eval",),
    "/v2/eval/plan": ("/api/eval/plan-sources",),
    "/v2/eval/data": ("/api/eval",),
    "/v2/eval/tasks": ("/api/eval",),
    "/v2/eval/online": ("/api/eval",),
    "/v2/eval/evaluators": ("/api/eval",),
    "/v2/eval/experiments": ("/api/runtime-canaries",),
    "/v2/workspaces": ("/api/workspaces",),
    "/v2/users": ("/api/users",),
    "/v2/settings/model-providers": ("/api/settings",),
    "/v2/videos": ("/api/videos",),
}


def test_every_nav_feature_is_a_declared_feature_and_the_two_enums_agree():
    """features.md: `FEATURES` is the closed set a console may show; the frontend's
    `ALL_FEATURES` filters the server's list, so a feature missing on either side is a
    module one side can never show."""
    frontend = ts_string_array("lib/capabilities.ts", "ALL_FEATURES")
    assert set(frontend) == set(FEATURES), {
        "frontend_only": sorted(set(frontend) - set(FEATURES)),
        "backend_only": sorted(set(FEATURES) - set(frontend)),
    }
    for item in nav_items():
        assert item["feature"] is None or item["feature"] in FEATURES, item


def test_every_nav_entry_is_routed_and_maps_to_a_classified_api_prefix():
    """The console's own entries. The data pages' entries have their own route table and no
    `ROUTE_POLICY` prefix (COA's API authorizes them): section (e) holds those."""
    routed = routed_v2_paths()
    for item in console_nav_items():
        assert item["to"] in routed, f"{item['to']} is in the sidebar but not in App.tsx"
        assert item["to"] in NAV_API_PREFIXES, f"{item['to']}: add its API prefix above"
        for prefix in NAV_API_PREFIXES[item["to"]]:
            assert routes_under(prefix), f"{prefix} has no ROUTE_POLICY entry"


def test_admin_only_nav_entries_match_admin_only_write_routes():
    """route_policy.py: `ADMIN` marks user / workspace management (and the hub-global
    model registry); the sidebar hides exactly those entries from members. Admin item
    ⇒ every write route under its API is ADMIN; member item ⇒ members can read it.
    (The console's own entries; a data-page entry carries no console role at all, section (e).)"""
    for item in console_nav_items():
        roles = {}
        for prefix in NAV_API_PREFIXES[item["to"]]:
            roles.update(routes_under(prefix))
        writes = {k: v for k, v in roles.items() if k[0] != "GET"}
        reads = {k: v for k, v in roles.items() if k[0] == "GET"}
        if item["admin"]:
            non_admin_writes = sorted(k for k, v in writes.items() if v != ADMIN)
            assert not non_admin_writes, (item["to"], non_admin_writes)
        else:
            member_reads = [k for k, v in reads.items() if v in (MEMBER, PUBLIC)
                            or v.startswith("perm:")]
            assert member_reads, (item["to"], "no member-readable GET under its API")


# ─── (a2) navigation ↔ member permissions ────────────────────────────────────
#
# The sidebar lists, and the route gate opens, what the signed-in
# person's permissions reach (`v2/nav.ts` `permissions`, any one of them; `navAccess`). The
# permission an entry asks for must be one its own API asks for, so that nobody is shown a
# page whose requests they would be refused and nobody holding a permission is kept from the
# page where it is used. The routes' side is `ROUTE_POLICY` (`perm:<key>`); what a member may
# write with no permission at all is `BUSINESS_USER_WRITES`.

# `agents.deploy` on an entry whose API does not ask for it: "this person builds agents"
# (a member without it is a business user), for pages a builder reads.
BUILDER = "agents.deploy"

# A permission the entry's API asks for on some route, deliberately NOT asked for by the
# entry: the page is for people without it too and offers that action to its holders only.
SECONDARY_ACTIONS: dict[str, dict[str, str]] = {}

# A read under an entry's API that is an ADMINISTRATOR's whatever permission lists the
# entry: it lists what the cloud ACCOUNT holds (every log group, every service name in its
# spans), other environments' among it. The page offers it to administrators only — the
# log source of the task wizard (`TaskWizard.tsx`, `run.log_source_admin_only`).
ADMIN_ONLY_READS = {
    ("GET", "/api/eval/log-groups"),
    ("GET", "/api/eval/log-services"),
}


def gated_writes(to: str) -> dict[str, list[tuple[str, str]]]:
    """permission key → the write routes under the entry's API that require it."""
    out: dict[str, list[tuple[str, str]]] = {}
    for prefix in NAV_API_PREFIXES[to]:
        for key, role in routes_under(prefix).items():
            if key[0] != "GET":
                for permission in permission_keys(role):  # an any-of row: each key gates it
                    out.setdefault(permission, []).append(key)
    return out


def gated_reads(to: str) -> dict[tuple[str, str], tuple[str, ...]]:
    """The GET routes under the entry's API that ask for a permission, with the permissions
    each accepts (any one of them)."""
    return {
        key: permission_keys(role)
        for prefix in NAV_API_PREFIXES[to]
        for key, role in routes_under(prefix).items()
        if key[0] == "GET" and permission_keys(role)
    }


def test_nav_permissions_are_real_keys_some_route_asks_for():
    """A typo, or the key no route uses (`agents.convert`), would hide the entry from every
    member for good."""
    asked = {key for role in ROUTE_POLICY.values() for key in permission_keys(role)}
    for item in nav_items():
        for key in item["permissions"]:
            assert key in PERMISSION_DEFAULTS, (item["to"], key, "not a member permission")
            assert key in asked, (item["to"], key, "no route requires it")
        both = item["admin"] and item["permissions"]
        assert not both, (item["to"], "an admin entry needs no permissions")


def test_an_entry_every_member_sees_leads_to_nothing_a_business_user_is_refused():
    """No `permissions` (and not `admin`) = listed for a business user. Then every write a
    member can reach under its API is one a business user may make — or a registered
    secondary action of the page."""
    for item in console_nav_items():
        if item["admin"] or item["permissions"]:
            continue
        refused = set(gated_writes(item["to"])) - set(SECONDARY_ACTIONS.get(item["to"], {}))
        assert not refused, (item["to"], "declare permissions for it in nav.ts", {
            key: gated_writes(item["to"])[key] for key in sorted(refused)})
        member_writes = {
            key for prefix in NAV_API_PREFIXES[item["to"]]
            for key, role in routes_under(prefix).items() if key[0] != "GET" and role == MEMBER
        }
        beyond = sorted(member_writes - BUSINESS_USER_WRITES)
        assert not beyond, (item["to"], beyond)


def test_an_entry_asks_for_the_permissions_its_own_api_asks_for():
    """`permissions` on an entry ⇒ (1) at least one of them gates a write under the entry's
    API; (2) every permission that gates a write there opens the entry, unless registered as
    a secondary action; (3) the only permission an entry may ask for that its API does not is
    `agents.deploy`, the builder's."""
    for item in console_nav_items():
        if not item["permissions"]:
            continue
        declared, gated = set(item["permissions"]), gated_writes(item["to"])
        assert declared & set(gated), (
            item["to"], "none of", sorted(declared), "gates a write of",
            NAV_API_PREFIXES[item["to"]])
        locked_out = set(gated) - declared - set(SECONDARY_ACTIONS.get(item["to"], {}))
        assert not locked_out, (
            item["to"], "holders of these cannot open the page they act on",
            {key: gated[key] for key in sorted(locked_out)})
        foreign = declared - set(gated) - {BUILDER}
        assert not foreign, (
            item["to"], "asks for a permission its API never asks for", sorted(foreign))


def test_whoever_is_shown_an_entry_may_make_its_pages_reads():
    """A read can ask for a permission (`route_policy` `OBSERVABILITY_READ`,
    `EVALUATION_READ`, `MEMORY_READ`, the policy decisions). Then the sidebar and the route
    must name the same people: every permission that lists the entry passes every gated GET
    of the entry's API (nobody is shown a page that answers them 403), and an entry every
    member sees has no gated GET at all. The other direction is the reason the reads were
    gated — a member the sidebar spares the entry is refused by these routes as well:
    the entry's permissions are exactly the route's."""
    gated_somewhere = False
    for item in console_nav_items():
        reads = gated_reads(item["to"])
        if item["admin"]:
            continue
        if not item["permissions"]:
            assert not reads, (item["to"], "every member sees it, yet these reads are gated",
                               sorted(reads))
            continue
        for key, accepted in reads.items():
            gated_somewhere = True
            shown_but_refused = set(item["permissions"]) - set(accepted)
            assert not shown_but_refused, (item["to"], key, sorted(shown_but_refused))
    assert gated_somewhere
    # the three pages whose every read is somebody's activity: entry and reads agree exactly
    for to, prefix in (("/v2/observability", "/api/observability"), ("/v2/memory", "/api/memory"),
                       ("/v2/eval/tasks", "/api/eval")):
        item = next(i for i in console_nav_items() if i["to"] == to)
        gets = {k: permission_keys(v) for k, v in routes_under(prefix).items()
                if k[0] == "GET" and k not in ADMIN_ONLY_READS}
        assert gets and all(set(keys) == set(item["permissions"]) for keys in gets.values()), (
            to, {k: v for k, v in gets.items() if set(v) != set(item["permissions"])})
    for key in ADMIN_ONLY_READS:
        assert ROUTE_POLICY[key] == ADMIN, (key, "no longer an administrator's: drop the row")
    # the Chat page's trace rail reads the caller's own conversation: no permission
    assert ROUTE_POLICY[("GET", "/api/traces/{session_id}")] == MEMBER


def test_secondary_actions_are_real_and_still_secondary():
    for to, actions in SECONDARY_ACTIONS.items():
        item = next(i for i in console_nav_items() if i["to"] == to)
        for key, reason in actions.items():
            assert reason
            assert key in gated_writes(to), (
                to, key, "no write under the entry's API requires it any more")
            assert key not in item["permissions"], (to, key, "the entry asks for it: drop the row")


def nav_visible_to(granted: set[str]) -> list[str]:
    """Re-implements `navAccess` for a member holding `granted` (console entries only)."""
    return [
        item["to"] for item in console_nav_items()
        if not item["admin"] and (not item["permissions"] or granted & set(item["permissions"]))
    ]


def test_a_newly_approved_member_sees_the_business_user_menu():
    """`services/users.PERMISSION_DEFAULTS` (what an approval grants when nothing is ticked)
    against the navigation: the workbench, chat, the member's own authorizations and the
    videos — the business user — plus the access credentials for calling an agent
    from a program (what chat is, from somewhere else) and the page that says what their
    account may do ("My access"). In the order of `nav.ts`: the top bar's two pages, the Agent
    centre, the configuration centre, Help."""
    default = {key for key, on in PERMISSION_DEFAULTS.items() if on}
    assert default == {"identity.grant"}
    assert nav_visible_to(default) == [
        "/v2", "/v2/chat", "/v2/connections", "/v2/api-access", "/v2/my-access", "/v2/videos"]
    # and a member holding everything sees all but the administrator's pages
    everything = set(PERMISSION_DEFAULTS)
    hidden = {item["to"] for item in console_nav_items()} - set(nav_visible_to(everything))
    admin_only = {item["to"] for item in console_nav_items() if item["admin"]}
    assert hidden == admin_only == {"/v2/workspaces", "/v2/users"}


def test_the_data_pages_entries_are_not_filtered_by_console_permissions():
    """Their visibility is COA's (its own grants, decided inside the pages): no `admin`, no
    `permissions`."""
    for item in data_nav_items():
        assert not item["admin"] and not item["permissions"], item


def test_sidebar_feature_flags_agree_with_the_route_gate():
    """features.md: the nav entry carries `feature`, `FeatureGate` maps the URL's first
    segment to a feature; the same URL must be gated identically by both. (Entries the
    gate never covers — `/v2`, model providers — carry no feature on the sidebar either.)"""
    table = path_feature_map()
    disagreements = {
        item["to"]: {"nav": item["feature"], "gate": feature_for_path(item["to"], table)}
        for item in nav_items()
        if item["to"] not in UNGATED_ENTRIES  # strict xfail below
        and feature_for_path(item["to"], table) != item["feature"]
    }
    assert disagreements == {}, disagreements


# sidebar entries whose URL the gate classifies under another feature (or none).
UNGATED_ENTRIES = {"/v2/eval/experiments": "optimization"}


@pytest.mark.xfail(
    strict=True,
    reason="/v2/eval/experiments (nav: optimization) is hidden from the sidebar "
    "when its feature is off but the URL gate classifies it as `evaluation` (PATH_FEATURE "
    "keys on the first segment only)",
)
@pytest.mark.parametrize(("to", "nav_feature"), sorted(UNGATED_ENTRIES.items()))
def test_the_sidebar_entry_url_is_gated_like_its_sidebar_entry(to, nav_feature):
    table = path_feature_map()
    item = next(i for i in nav_items() if i["to"] == to)
    assert item["feature"] == nav_feature  # the sidebar side of the row, pinned
    assert feature_for_path(to, table) == nav_feature


def test_the_gate_table_names_only_declared_features():
    assert set(path_feature_map().values()) <= set(FEATURES)


def _app_without(monkeypatch, feature: str):
    kept = [f for f in FEATURES if f != feature]
    monkeypatch.setenv("LAUNCHPAD_FEATURES", json.dumps(kept))
    get_settings.cache_clear()
    try:
        yield TestClient(create_app())
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("feature", FEATURES)
def test_a_disabled_feature_is_absent_from_capabilities(monkeypatch, feature):
    """features.md: `GET /api/capabilities.features` lists the enabled modules — the one
    source both navigations render from."""
    for client in _app_without(monkeypatch, feature):
        body = client.get("/api/capabilities").json()
        assert feature not in body["features"], body["features"]
        assert set(body["features"]) <= set(FEATURES)


# features.md "Backend boundaries": the router is mounted only with the feature
# (evaluation / optimization / policy → a hidden module answers 404), or its backend is
# registered only with the feature (memory / registry / knowledge_bases → 503
# `feature.unavailable`). The probe is the first GET under the module's prefix.
BACKEND_GATES: dict[str, tuple[str, int, str]] = {
    "evaluation": ("/api/eval", 404, "http.404"),
    "optimization": ("/api/runtime-canaries", 404, "http.404"),
    "policy": ("/api/policy-engines", 404, "http.404"),
    "memory": ("/api/memory", 503, "feature.unavailable"),
    "registry": ("/api/registry", 503, "feature.unavailable"),
    "knowledge_bases": ("/api/knowledge-bases", 503, "feature.unavailable"),
}


def _first_get(prefix: str) -> str:
    candidates = sorted(
        path for (method, path), _ in routes_under(prefix).items()
        if method == "GET" and "{" not in path
    )
    assert candidates, prefix
    return candidates[0]


@pytest.mark.parametrize("feature", sorted(BACKEND_GATES))
def test_a_disabled_feature_closes_its_backend_boundary(monkeypatch, feature):
    prefix, status, code = BACKEND_GATES[feature]
    for client in _app_without(monkeypatch, feature):
        res = client.get(_first_get(prefix))
        assert res.status_code == status, (feature, res.status_code, res.text)
        assert res.json()["code"] == code


# ─── (b) hard-coded UI option lists ⊆ server-declared sets ───────────────────


def _server_sets() -> dict[str, Any]:
    """The backend twins, imported — one lookup per frontend constant."""
    from typing import get_args

    from app import harness_tool_access
    from app.evaluation import online_evaluators, run_coverage
    from app.policy.interceptor import core as interceptor
    from app.routers import memory_resources
    from app.routers import tools as tools_router
    from app.schemas import agent as agent_schema
    from app.services import governance, opensearch_http, registry_local, workspace_bootstrap
    from app.services import users as users_service
    from app.services.strands_eval import evaluators as builtin_evaluators

    return {
        "NATIVE_HARNESS_TOOLS": set(harness_tool_access.NATIVE_HARNESS_TOOLS),
        "BUILTIN_TOOLS": {t["name"] for t in tools_router.BUILTIN_TOOLS},
        "SUPPORTED_ACTING_MODES": set(agent_schema.SUPPORTED_ACTING_MODES),
        "AGENT_SPEC_FIELDS": set(agent_schema.AgentSpec.model_fields),
        "TOOL_REF_FIELDS": set(agent_schema.ToolRef.model_fields),
        "RATE_LIMIT_FIXED_KEYS": set(governance.RATE_LIMIT_FIXED_KEYS),
        "RATE_LIMIT_METRICS": set(governance.RATE_LIMIT_PERIODS),
        "ALLOWED_MODEL_IDS": set(agent_schema.allowed_model_ids()),
        "ONLINE_EVAL_DEFAULT": list(online_evaluators.ONLINE_EVAL_DEFAULT),
        "BUILTIN_EVALUATORS": set(builtin_evaluators.LEVELS),
        "FAILURE_CLASSES": list(run_coverage.FAILURE_CLASSES),
        # every reason a refused data call names to the person who asked
        "DATA_IDENTITY_REASONS": set(interceptor.COA_REASON_SENTENCES),
        "BOOTSTRAP_STAGES": list(workspace_bootstrap.STAGE_ORDER),
        "EXTRACTED_STRATEGIES": set(opensearch_http.EXTRACTED_STRATEGIES),
        "MERGE_DEFAULTS": dict(opensearch_http.MERGE_SETTINGS_DEFAULTS),
        "MERGE_BOUNDS": dict(opensearch_http.MERGE_SETTINGS_BOUNDS),
        "REGISTRY_TYPES": set(registry_local.DESCRIPTOR_KINDS),
        "BYOC_KINDS": set(get_args(agent_schema.ByocArtifactKind)),
        "BYOC_PYTHON_VERSIONS": set(get_args(agent_schema.ByocPythonVersion)),
        "AGENT_PERMISSIONS": set(users_service.AGENT_PERMISSIONS),
        "DEFAULT_MEMORY_STRATEGIES": list(
            memory_resources.CreateMemoryResourceRequest.model_fields["strategies"]
            .default_factory()  # type: ignore[misc]
        ),
        "KB_SUPPORTED_EXT": set(_lambda_literal("NATIVE_TEXT_EXT")) | {".pdf"},
    }


LAMBDA_HANDLER = ROOT / "backend" / "lambdas" / "memory_extractor" / "handler.py"


def _lambda_literal(name: str) -> Any:
    """A module-level literal of the ingestion Lambda, read as text (the handler is not an
    `app` module and its import pulls the Lambda-side dependencies)."""
    import ast

    text = LAMBDA_HANDLER.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\s*=\s*(.+)$", text, re.M)
    assert match is not None, f"{LAMBDA_HANDLER}: no `{name} = …`"
    return ast.literal_eval(match.group(1))


def ts_number(rel: str, name: str) -> int:
    """`export const NAME = 2_000_000;` → 2000000."""
    text = _strip_comments(_read(rel))
    match = re.search(rf"export const {name}\b[^=]*=\s*([\d_]+)\s*;", text)
    assert match is not None, f"{rel}: no `export const {name} = <number>`"
    return int(match.group(1).replace("_", ""))


@pytest.mark.parametrize(
    ("ui_name", "lambda_name"),
    [("KB_MAX_DOC_BYTES", "MAX_DOC_BYTES"), ("KB_MAX_CHUNKS", "MAX_CHUNKS")],
)
def test_the_kb_form_states_the_lambda_limits(ui_name, lambda_name):
    """The data-source form tells the user the ingestion limits — the
    numbers it shows must be the Lambda's own (`docs/cn/interfaces/knowledge-backend.md`
    "Supported document types and limits")."""
    assert ts_number("lib/knowledgeBases.ts", ui_name) == _lambda_literal(lambda_name)


@pytest.fixture(scope="module")
def server():
    return _server_sets()


# (frontend file, constant) → how it relates to which server set. `None` = a UI-only
# vocabulary with no server twin by nature (URL parameter names, wizard steps, marketing
# placeholders): listed so the inventory is complete and reviewable.
INVENTORY: dict[tuple[str, str], tuple[str, str] | None] = {
    ("lib/agent-defaults.ts", "DEFAULT_HARNESS_NATIVE_TOOLS"): ("==", "NATIVE_HARNESS_TOOLS"),
    ("lib/api.ts", "HARNESS_NATIVE_TOOLS"): ("==", "NATIVE_HARNESS_TOOLS"),
    ("lib/agent-spec.ts", "BUILTIN_TOOLS"): ("==", "BUILTIN_TOOLS"),
    ("lib/agent-spec.ts", "SUPPORTED_ACTING_MODES"): ("==", "SUPPORTED_ACTING_MODES"),
    ("lib/agent-spec.ts", "REPUBLISH_CARRIED_FIELDS"): ("<=", "AGENT_SPEC_FIELDS"),
    ("lib/agent-spec.ts", "REPUBLISH_CARRIED_TOOL_FIELDS"): ("<=", "TOOL_REF_FIELDS"),
    ("lib/governanceRateLimits.ts", "RATE_LIMIT_FIXED_KEYS"): ("==", "RATE_LIMIT_FIXED_KEYS"),
    ("lib/governanceRateLimits.ts", "RATE_LIMIT_METRICS"): ("==", "RATE_LIMIT_METRICS"),
    ("lib/canary.ts", "ONLINE_EVAL_DEFAULT"): ("==list", "ONLINE_EVAL_DEFAULT"),
    # the unscored-row causes, in the server's order
    ("lib/evaluation.ts", "FAILURE_CLASSES"): ("==", "FAILURE_CLASSES"),
    # the Chat page's notice has a sentence per reason (`v2.chat.dataIdentity.reason.*`)
    ("lib/data-identity.ts", "DATA_IDENTITY_REASONS"): ("==", "DATA_IDENTITY_REASONS"),
    ("lib/workspaces.ts", "BOOTSTRAP_STAGES"): ("==list", "BOOTSTRAP_STAGES"),
    ("lib/memory.ts", "MEMORY_STRATEGY_KEYS"): ("==", "EXTRACTED_STRATEGIES"),
    ("lib/memory.ts", "MERGE_KEYS"): ("==", "MERGE_DEFAULTS"),
    # the console registers / filters the three GA kinds; `CUSTOM` (inline content) is
    # server-side only, so the UI list is a subset by design
    ("lib/registry.ts", "REGISTRY_TYPES"): ("<=", "REGISTRY_TYPES"),
    ("lib/agent-spec.ts", "BYOC_KINDS"): ("==", "BYOC_KINDS"),
    ("lib/agent-spec.ts", "BYOC_PYTHON_VERSIONS"): ("==", "BYOC_PYTHON_VERSIONS"),
    ("lib/api.ts", "AGENT_PERMISSIONS"): ("==", "AGENT_PERMISSIONS"),
    ("lib/memory.ts", "DEFAULT_MEMORY_STRATEGIES"): ("==list", "DEFAULT_MEMORY_STRATEGIES"),
    ("lib/capabilities.ts", "ALL_FEATURES"): None,  # covered by the enum test above
    ("lib/workspaces.ts", "WORKSPACE_REGIONS"): None,  # covered by the partition test
    ("lib/evaluation-url.ts", "CANARY_PARAMS"): None,  # URL parameter names
    # the picker's type list = the ingestion Lambda's native text set + `.pdf` (console upload
    # extracts the text into a `_text/` sidecar)
    ("lib/knowledgeBases.ts", "KB_SUPPORTED_EXT"): ("==", "KB_SUPPORTED_EXT"),
    ("lib/agent-spec.ts", "A2A_SKILL_SEEDS"): None,  # form seed rows (name / description)
    ("lib/agent-spec.ts", "FILESYSTEM_METHODS"): None,  # which methods show the card; no tuple
    ("lib/governance.ts", "POLICY_PREFILLS"): None,  # editor prefill templates
    # the DISPLAY order of the ingestion statistic keys the extractor Lambda writes
    # (`handler.planner_counts` + the fan-out tallies) — no exported server tuple; an unknown
    # key still renders (humanized), so drift costs a label, never a value
    ("lib/knowledgeBases.ts", "STAT_ORDER"): None,
    # the console's interface languages, in the order the top-bar switch lists them. The
    # choice lives in the browser (`localStorage`); the server stores and negotiates none
    ("lib/language.ts", "LANGUAGES"): None,
}


def test_the_inventory_covers_every_exported_string_array_in_lib():
    """Every `export const X = [ "…", … ]` under `lib/*.ts` must be classified above —
    a new hard-coded list cannot ship without naming its server twin (or its absence)."""
    found: set[tuple[str, str]] = set()
    for path in sorted((FRONTEND / "lib").glob("*.ts")):
        if path.name.endswith(".test.ts"):
            continue
        text = _strip_comments(path.read_text(encoding="utf-8"))
        for name, body in re.findall(r"export const (\w+)\b[^=\n]*=\s*\[([^\]]*)\]", text):
            if re.search(r'"[^"]+"', body) and not re.search(r"\w+\(", body):
                found.add((f"lib/{path.name}", name))
    unclassified = sorted(found - set(INVENTORY))
    assert not unclassified, unclassified
    stale = sorted(set(INVENTORY) - found)
    assert not stale, stale


def _relate(relation: str, ui: list[str], twin: Any) -> tuple[bool, Any]:
    if relation == "==":
        return set(ui) == set(twin), {"ui_only": sorted(set(ui) - set(twin)),
                                      "server_only": sorted(set(twin) - set(ui))}
    if relation == "==list":
        return list(ui) == list(twin), {"ui": list(ui), "server": list(twin)}
    if relation == "<=":
        return set(ui) <= set(twin), {"ui_not_on_server": sorted(set(ui) - set(twin))}
    raise ValueError(relation)


TWINNED = sorted(k for k, v in INVENTORY.items() if v is not None)
# Differentials that currently fail, kept strict. Empty until the next drift.
KNOWN_DRIFT: dict[tuple[str, str], str] = {}


@pytest.mark.parametrize(("rel", "name"), TWINNED, ids=[f"{r}:{n}" for r, n in TWINNED])
def test_hard_coded_ui_lists_match_their_server_twin(server, rel, name, request):
    relation, twin_name = INVENTORY[(rel, name)]  # type: ignore[misc]
    ui = ts_string_array(rel, name)
    ok, detail = _relate(relation, ui, server[twin_name])
    if (rel, name) in KNOWN_DRIFT:
        if ok:
            pytest.fail(f"{KNOWN_DRIFT[(rel, name)]} — now agrees: remove it from KNOWN_DRIFT")
        pytest.xfail(KNOWN_DRIFT[(rel, name)])
    assert ok, (rel, name, relation, twin_name, detail)


def test_memory_merge_defaults_and_bounds_match_the_backend(server):
    """`lib/memory.ts` says it mirrors `opensearch_http.MERGE_SETTINGS_*`."""
    assert ts_record("lib/memory.ts", "MERGE_DEFAULTS") == server["MERGE_DEFAULTS"]
    assert ts_record("lib/memory.ts", "MERGE_BOUNDS") == server["MERGE_BOUNDS"]


def test_workspace_region_suggestions_are_china_partition_regions():
    """`lib/workspaces.ts::WORKSPACE_REGIONS` is a picker suggestion list; every entry must
    be a region the backend resolves to the `aws-cn` partition (partition.md)."""
    from app.services import aws_clients

    for region in ts_string_array("lib/workspaces.ts", "WORKSPACE_REGIONS"):
        assert aws_clients.partition_for_region(region) == "aws-cn", region


# ─── (c) apiErrors.* locale keys ↔ backend error codes ───────────────────────

_CODE = r"[a-z][a-z0-9_]*\.[a-z0-9_.]+"
# Codes the console synthesises itself (`lib/api.ts`): no backend emitter by design.
FRONTEND_ORIGIN_CODES = {"network", "http.invalid_json"}
FRONTEND_ORIGIN_PATTERNS = (re.compile(r"^http\.\d{3}$"),)


def backend_error_registry() -> tuple[set[str], list[re.Pattern[str]], set[str]]:
    """(static codes raised through AppError/NotFoundError/envelope, dynamic f-string
    code patterns, every dotted-code-shaped literal anywhere in app/)."""
    static: set[str] = set()
    dynamic: list[re.Pattern[str]] = []
    literals: set[str] = set()
    raise_re = re.compile(
        r'(?:AppError|NotFoundError|envelope|super\(\)\.__init__)\(\s*(f?)"('
        + _CODE + r'|[a-z_.]*\{[^"]*)"'
    )
    # `def _error(code, …): return AppError(f"byoc.{code}", …)` — the helper's callers
    # carry the real suffixes, so every `_error("suffix")` in app/ is a static code.
    helper_re = re.compile(
        r"def (\w+)\((\w+)[^)]*\)[^\n]*\n(?:[^\n]*\n){0,3}?"
        r"[^\n]*AppError\(\s*f\"([a-z_]+)\.\{\2\}\""
    )
    texts = {path: path.read_text(encoding="utf-8") for path in BACKEND_APP.rglob("*.py")}
    helpers: list[tuple[str, str]] = []
    for text in texts.values():
        literals |= set(re.findall(r'"(' + _CODE + r')"', text))
        for is_f, code in raise_re.findall(text):
            if is_f or "{" in code:
                parts = re.split(r"\{[^}]*\}", code)
                dynamic.append(re.compile("^" + "[a-z0-9_]+".join(map(re.escape, parts)) + "$"))
            else:
                static.add(code)
        helpers += [(name, prefix) for name, _, prefix in helper_re.findall(text)]
    for name, prefix in helpers:
        for text in texts.values():
            static |= {f"{prefix}.{suffix}"
                       for suffix in re.findall(rf'(?<![\w.]){name}\(\s*"([a-z0-9_]+)"', text)}
    static |= {code for _, code in errors_mod.AWS_ERROR_MAP.values()}
    static |= set(errors_mod.OPENSEARCH_ERROR_MESSAGES)
    static.add("validation.invalid_request")
    return static, dynamic, literals


def _emitted(code: str, static: set[str], dynamic: Iterable[re.Pattern[str]],
             literals: set[str]) -> bool:
    return code in static or code in literals or any(p.match(code) for p in dynamic)


def api_error_keys() -> set[str]:
    return {k.removeprefix("apiErrors.") for k in locale_keys() if k.startswith("apiErrors.")}


@pytest.mark.xfail(
    strict=True,
    reason="seven apiErrors.* keys name codes no backend path raises any more "
    "(dead copy)",
)
def test_every_api_error_locale_key_has_a_backend_emitter():
    """A key no backend code can produce is dead copy; the console would never show it."""
    static, dynamic, literals = backend_error_registry()
    dead = sorted(
        key for key in api_error_keys()
        if key not in FRONTEND_ORIGIN_CODES
        and not any(p.match(key) for p in FRONTEND_ORIGIN_PATTERNS)
        and not _emitted(key, static, dynamic, literals)
        and not _emitted(re.sub(r"_(one|other)$", "", key), static, dynamic, literals)
    )
    assert dead == [], {"dead_apiErrors_keys": dead}


@pytest.mark.xfail(
    strict=True,
    reason="backend error codes raised through AppError without console copy — "
    "the toast falls back to the operator-facing English log message",
)
def test_every_backend_error_code_has_console_copy():
    static, _, _ = backend_error_registry()
    keys = api_error_keys()
    unmapped = sorted(code for code in static if code not in keys)
    assert unmapped == [], {"count": len(unmapped), "by_prefix": _by_prefix(unmapped)}


def _by_prefix(codes: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for code in codes:
        out[code.split(".", 1)[0]] = out.get(code.split(".", 1)[0], 0) + 1
    return dict(sorted(out.items()))


def test_the_console_copy_covers_the_announcement_video_observability_and_validation_codes():
    """Codes of the announcements, videos and observability pages, and the validation
    refusal: the UI must translate each."""
    keys = api_error_keys()
    page_codes = {
        "announcements.conflict", "announcements.not_found",
        "videos.conflict", "videos.not_found",
        "observability.trace_not_found", "observability.session_not_found",
        "observability.session_spans_missing", "validation.invalid_request",
    }
    assert page_codes <= keys, sorted(page_codes - keys)


def test_the_observability_fault_codes_have_console_copy():
    """The observability pages name these codes, so they have console copy (the other
    codes without copy stay registered)."""
    assert {"observability.query_failed", "observability.bad_id"} <= api_error_keys()


def test_the_memory_page_and_the_record_pages_have_console_copy():
    """What a person on the
    memory page, or on a registry record's detail / edit page, can be answered with has
    console copy; without it the Chinese console shows the backend's English sentence. Left out on
    purpose: `registry.skill_invalid` (its message lists what is wrong with the bundle) and
    the codes only a hand-written request meets (`registry.nothing_to_update`,
    `field_conflict`, `field_type_mismatch`, `unknown_action`, `invalid_upload`, …)."""
    codes = {
        "memory.actor_not_found", "memory.backend_unavailable", "memory.default_protected",
        "memory.in_use", "memory.invalid_page_token", "memory.name_exists",
        "memory.namespace_required", "memory.not_found", "memory.not_provisioned",
        "memory.unavailable", "memory.unknown_strategy",
        "registry.not_editable", "registry.record_deprecated", "registry.record_not_found",
        "registry.skill_not_staged", "registry.upload_too_large", "registry.version_exists",
        "registry.invalid_transition", "registry.not_reimportable",
    }
    static, dynamic, literals = backend_error_registry()
    gone = sorted(c for c in codes if not _emitted(c, static, dynamic, literals))
    assert gone == [], gone  # each is still a code the backend raises
    assert codes <= api_error_keys(), sorted(codes - api_error_keys())


def _registry_status_reasons() -> set[str]:
    """Every sentence the backend records as a registry record's ``status_reason``: the
    `*_REASON` constants of `registry_console`, and in `registry_local` the literal given as
    ``status_reason=`` or beside a status in a call."""
    import ast

    from app.services import registry_console

    statuses = {"DRAFT", "PENDING_APPROVAL", "APPROVED", "REJECTED", "DEPRECATED"}
    reasons = {
        value for name, value in vars(registry_console).items()
        if name.endswith("_REASON") and isinstance(value, str)
    }
    tree = ast.parse((BACKEND_APP / "services" / "registry_local.py").read_text(encoding="utf-8"))
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        for keyword in call.keywords:
            if keyword.arg == "status_reason" and isinstance(keyword.value, ast.Constant):
                if isinstance(keyword.value.value, str):
                    reasons.add(keyword.value.value)
        texts = [a.value for a in call.args
                 if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        if statuses & set(texts):
            reasons.update(t for t in texts if t not in statuses and " " in t)
    return reasons


def test_every_registry_status_reason_is_said_in_the_console_language():
    """A record's page shows why the record is in its state. The backend records that as a
    fixed English sentence and `registry/common.ts` says the ones it knows in the console's
    language — any other text is shown as written. A new sentence is added to that table,
    with its words in both languages, or this fails."""
    reasons = _registry_status_reasons()
    assert len(reasons) >= 8, sorted(reasons)  # the scan still finds them
    source = _read("v2/pages/registry/common.ts")
    table = source[source.index("const STATUS_REASONS"):]
    table = table[: table.index("};")]
    known = dict(re.findall(r'^\s+"(.+)": "(\w+)",$', table, flags=re.M))
    assert reasons <= set(known), sorted(reasons - set(known))
    for lang in ("en", "zh-CN"):
        keys = locale_keys(lang)
        missing = sorted(k for k in set(known.values())
                         if f"v2.registry.statusReason.{k}" not in keys)
        assert missing == [], {lang: missing}


# ─── (d) locale keys used by the code vs present ──────────────────────────────

T_CALL_RE = re.compile(r"""[^\w.]t\(\s*(["'`])(.+?)\1""")
PLURAL_SUFFIXES = ("_zero", "_one", "_two", "_few", "_many", "_other")


DATA_PAGES = FRONTEND / "coa"


def _all_source_files() -> list[Path]:
    return [p for p in sorted(FRONTEND.rglob("*.ts*"))
            if "node_modules" not in p.parts and not p.name.endswith((".test.ts", ".test.tsx"))]


def _source_files() -> list[Path]:
    """The sources whose `t()` reads the console's catalogue: everything but the data pages
    (`coa/`), whose `t()` is COA's and reads COA's catalogue — section (e)."""
    return [p for p in _all_source_files() if DATA_PAGES not in p.parents]


def _usage() -> tuple[set[str], set[str], set[str]]:
    used: set[str] = set()
    dynamic_prefixes: set[str] = set()
    literals: set[str] = set()
    for path in _source_files():
        text = path.read_text(encoding="utf-8")
        literals |= set(re.findall(r"""["'`]([\w.\-]+)["'`]""", text))
        for _, key in T_CALL_RE.findall(text):
            if "${" in key:
                dynamic_prefixes.add(key.split("${", 1)[0])
            else:
                used.add(key)
    return used, dynamic_prefixes, literals


def _resolves(key: str, present: set[str]) -> bool:
    return key in present or any(f"{key}{s}" in present for s in PLURAL_SUFFIXES)


def test_every_static_t_key_resolves_in_both_locales():
    """Plural-aware twin of `scripts/i18n_check.py --strict`'s usage audit: a `t("k",
    {count})` call resolves through `k_one` / `k_other`."""
    used, _, _ = _usage()
    for lang in ("en", "zh-CN"):
        present = set(locale_keys(lang))
        missing = sorted(k for k in used if not _resolves(k, present))
        assert missing == [], {lang: missing}


def test_no_locale_key_is_dead():
    """A key no `t()` call, data literal or dynamic prefix can reach is dead copy.
    Plural variants count as used through their base key."""
    used, prefixes, literals = _usage()
    present = set(locale_keys())
    reachable = used | literals

    def base(key: str) -> str:
        for suffix in PLURAL_SUFFIXES:
            if key.endswith(suffix):
                return key[: -len(suffix)]
        return key

    dead = sorted(
        k for k in present
        if base(k) not in reachable and not any(k.startswith(p) for p in prefixes)
    )
    assert dead == [], {"count": len(dead), "dead": dead[:80]}


def test_zh_cn_has_exactly_the_en_keys():
    assert set(locale_keys("zh-CN")) == set(locale_keys("en"))


# ─── (e) the data pages: their own route table and message catalogue ──────────

# Addresses the web server or the console itself already answers; a data-page prefix that
# took one of them would shadow it (infra/ec2/nginx-site.sh, coa-shell/README.md).
RESERVED_FIRST_SEGMENTS = {"api", "v1", "assets", "media", "coa", "idp", "authenticate"}


def test_the_data_pages_are_mounted_inside_the_shell_from_their_own_route_table():
    app = _strip_comments(_read("App.tsx"))
    assert 'from "./coa-shell/routes"' in app
    shell = app.index("<V2Shell />")
    classic = app.index("<V2Shell classic />")
    assert shell < app.index("{coaRoutes()}") < classic, (
        "coaRoutes() must render inside the main shell's route group"
    )


def test_every_data_page_nav_entry_is_a_route_of_the_data_pages():
    entries = data_nav_items()
    assert entries, "the sidebar lists no data page"
    routes = data_page_routes()
    for item in entries:
        assert item["to"] in routes, f"{item['to']}: in the sidebar, not in coa-shell/routes.tsx"


def test_the_shell_recognises_exactly_the_addresses_of_the_data_pages():
    """`paths.ts` (what the shell keeps mounted and gives the whole content area) and
    `routes.tsx` (what is routed) are two lists of the same addresses."""
    prefixes = data_page_prefixes()
    routes = data_page_routes()
    unrecognised = sorted(r for r in routes if not is_data_page(r))
    assert unrecognised == [], unrecognised
    dead = sorted(p for p in prefixes if not any(r == p or r.startswith(f"{p}/") for r in routes))
    assert dead == [], dead


def test_data_page_addresses_do_not_collide_with_the_console():
    app = _strip_comments(_read("App.tsx"))
    console_segments = {p.split("/", 1)[0] for p in re.findall(r'<Route\s+path="([^"*]+)"', app)}
    gate_segments = set(path_feature_map())
    for prefix in data_page_prefixes():
        head = prefix.strip("/").split("/", 1)[0]
        assert head not in console_segments, f"{prefix} is also a console route"
        assert head not in gate_segments, f"{prefix} is gated as a console feature"
        assert head not in RESERVED_FIRST_SEGMENTS, f"{prefix} is answered by the web server"


def test_data_page_nav_entries_carry_no_console_role_or_feature():
    """COA's API decides who may see a data domain. The console's roles and its capability
    list say nothing about these pages, so an `admin` or `feature` flag on their entries
    would hide a link without protecting anything behind it."""
    table = path_feature_map()
    for item in data_nav_items():
        assert not item["admin"], item
        assert item["feature"] is None, item
        assert feature_for_path(item["to"], table) is None, item


_TS_STRING = r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
DATA_T_CALL_RE = re.compile(r"[^\w.]t\(\s*" + _TS_STRING)
DATA_CATALOGUE_KEY_RE = re.compile(
    r"""^\s{2}("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[A-Za-z_$][\w$]*)\s*:""", re.M
)


def _ts_literal(token: str) -> str:
    """The value of a TypeScript string literal or a bare property name."""
    if token[0] not in "\"'`":
        return token
    body = token[1:-1]
    if token[0] == "`":
        return body.replace("\\`", "`")
    if token[0] != '"':
        body = body.replace("\\" + token[0], token[0]).replace('"', '\\"')
    return json.loads(f'"{body}"')


def data_page_catalogue() -> set[str]:
    """The keys of `coa/i18n/messages.zh-CN.ts`: the English messages that have a Chinese text."""
    text = (DATA_PAGES / "i18n" / "messages.zh-CN.ts").read_text(encoding="utf-8")
    return {_ts_literal(m.group(1)) for m in DATA_CATALOGUE_KEY_RE.finditer(text)}


def test_every_static_message_of_the_data_pages_is_in_their_catalogue():
    """The data pages' twin of `test_every_static_t_key_resolves_in_both_locales`: their
    `t("English sentence")` shows the sentence itself in English and its entry in
    `messages.zh-CN.ts` in Chinese, so a sentence without an entry is English in a Chinese
    console."""
    catalogue = data_page_catalogue()
    assert len(catalogue) > 1000, len(catalogue)
    used: dict[str, str] = {}
    for path in _all_source_files():
        if DATA_PAGES not in path.parents:
            continue
        text = path.read_text(encoding="utf-8")
        for token in DATA_T_CALL_RE.findall(text):
            if token[0] == "`" and "${" in token:
                continue  # a computed message: not a catalogue key
            used.setdefault(_ts_literal(token), str(path.relative_to(FRONTEND)))
    assert len(used) > 1000, len(used)
    missing = {message: where for message, where in used.items() if message not in catalogue}
    assert missing == {}, missing


# ─── (e) continued: the runtime configuration the data pages read ─────────────
#
# Three lists of the same keys, read independently. A page that reads a key the console's
# host never writes sees `undefined` and silently takes its "off" branch: a key that only
# COA's entry writes would hide query history that way.

# Declared for the pages, not written by the console's host — each with what a page then does.
NOT_WRITTEN_BY_THE_HOST = {
    "mcpRuntimeArn": "only the fallback of `mcpEndpoint`, which the host always writes",
    "version": "no page reads it: the console shows its own version in the shell",
    "graphSourcesEnabled": "COA's deployment switch `graph_sources`, which this product's "
    "environment does not turn on; absent means off, on both sides",
}

# Keys COA's entry may write that no page may read: a word pattern, why, and the one file
# (if any) that may still name the key.
NOT_READ_BY_THE_PAGES: dict[str, tuple[str, str, str | None]] = {
    "queryTraceHistoryEnabled": (
        r"\bqueryTraceHistoryEnabled\b",
        "query history is always there",
        None,
    ),
    "serveRuntimeArn": (
        r"\bserveRuntimeArn\b",
        "questions go to `agentCoreEndpoint`, a path on the console's own address",
        "coa/utils/runtime-endpoints.ts",  # drops the key from a loaded file
    ),
    "stage": (
        r"(?i:context|config)\)?\??\.stage\b",
        "the pages never named the stage",
        None,
    ),
}


def _ts_interface_keys(text: str, name: str) -> set[str]:
    match = re.search(rf"export interface {name} \{{(.*?)\n\}}", _strip_comments(text), re.S)
    assert match is not None, f"no `export interface {name}`"
    keys = set(re.findall(r"^\s+readonly (\w+)\??:", match.group(1), re.M))
    assert keys, f"`{name}` declares no key"
    return keys


def pages_runtime_keys() -> set[str]:
    """What the data pages may read: `coa/components/RuntimeContext` `RuntimeContext`."""
    return _ts_interface_keys(_read("coa/components/RuntimeContext/index.tsx"), "RuntimeContext")


def entry_runtime_keys() -> set[str]:
    """What COA's entry may write into ITS runtime-config.json: `@coa/shared` `RuntimeConfig`."""
    shared = ROOT / "frontend" / "vendor" / "coa-shared" / "types.ts"
    return _ts_interface_keys(shared.read_text(encoding="utf-8"), "RuntimeConfig")


def host_runtime_keys() -> set[str]:
    """What the console's host writes: the `config = {…}` of `infra/ec2/data-pages.sh`."""
    script = (ROOT / "infra" / "ec2" / "data-pages.sh").read_text(encoding="utf-8")
    match = re.search(r"\nconfig = \{\n(.*?)\n\}\n", script, re.S)
    assert match is not None, "infra/ec2/data-pages.sh: no `config = {…}`"
    keys = set(re.findall(r'^\s+"(\w+)":', match.group(1), re.M))
    assert keys, "infra/ec2/data-pages.sh writes no key"
    return keys


def _data_page_sources() -> list[Path]:
    shell = FRONTEND / "coa-shell"
    return [p for p in _all_source_files() if DATA_PAGES in p.parents or shell in p.parents]


def test_the_data_pages_read_no_runtime_config_key_the_host_does_not_write():
    declared, written = pages_runtime_keys(), host_runtime_keys()
    assert written <= declared, sorted(written - declared)
    assert declared - written == set(NOT_WRITTEN_BY_THE_HOST), (
        "a key the pages read and the console's host does not write: write it in "
        "infra/ec2/data-pages.sh, stop reading it, or say here what the page then does",
        sorted((declared - written) ^ set(NOT_WRITTEN_BY_THE_HOST)),
    )


def test_every_key_of_coas_runtime_config_is_decided_for_the_console():
    """A key COA adds to its own file reaches no page by itself: it is either declared for the
    pages (and then written by the host or listed above) or listed as not read."""
    declared, entry = pages_runtime_keys(), entry_runtime_keys()
    assert not set(NOT_READ_BY_THE_PAGES) & declared, sorted(set(NOT_READ_BY_THE_PAGES) & declared)
    assert entry == (entry & declared) | set(NOT_READ_BY_THE_PAGES), (
        sorted(entry - declared - set(NOT_READ_BY_THE_PAGES)),
        sorted(set(NOT_READ_BY_THE_PAGES) - entry),
    )


def test_no_data_page_source_reads_a_runtime_config_key_listed_as_not_read():
    sources = _data_page_sources()
    assert len(sources) > 100, len(sources)
    found = []
    for key, (pattern, _why, allowed) in NOT_READ_BY_THE_PAGES.items():
        for path in sources:
            rel = str(path.relative_to(FRONTEND))
            if rel != allowed and re.search(pattern, path.read_text(encoding="utf-8")):
                found.append(f"{rel}: {key}")
    assert found == [], found


def test_no_data_page_source_reads_the_runtime_config_around_its_type():
    """A cast (`(runtimeContext as …).queryTraceHistoryEnabled`) is how a read of a key
    outside `RuntimeContext` compiles. The loaded file is read through its declared type
    only."""
    cast = re.compile(r"\b[rR]untime(?:Context|Config)\s+as\b|RuntimeConfigContext\)\s+as\b")
    found = [str(p.relative_to(FRONTEND)) for p in _data_page_sources()
             if cast.search(_strip_comments(p.read_text(encoding="utf-8")))]
    assert found == [], found


def test_query_history_is_always_in_the_sidebar():
    """No switch and no runtime flag in front of it. The entry is one
    of the data pages' (routed by test_every_data_page_nav_entry_is_a_route_of_the_data_pages,
    unfiltered by test_the_data_pages_entries_are_not_filtered_by_console_permissions)."""
    assert "/query-history" in {item["to"] for item in data_nav_items()}
    assert {"/query-history", "/query-history/:namespaceId/:requestId"} <= data_page_routes()
