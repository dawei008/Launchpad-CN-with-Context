"""A version of a platform-built runtime is assembled in ONE place, ``deployer/version_build``.

A package rendered beside the deploy stages can leave the principal carrier out, and a
promoted candidate or a rollback's restore version then calls the Gateway without the
asker's identity. So this is a scan, not a list of
files to remember: every call in ``app/`` of a function that renders an entrypoint, zips a
package, derives a runtime's arguments or publishes a version must be one of the sites
below, each with its reason. A new site — somebody assembling a package somewhere else —
fails here until it goes through ``version_build`` or is written down with a reason; a
site that is gone fails too, so the list stays what the code is.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from app.deployer import harness_local, version_build, zip_runtime
from app.deployer.pipeline import method_capabilities, package_renderer, registered_methods
from app.optimization import canary_infra

APP = Path(__file__).resolve().parents[1] / "app"

ONE_PLACE = "deployer/version_build.py"
#: function name → {(file under app/, enclosing function): why this site may call it}
SITES: dict[str, dict[tuple[str, str], str]] = {
    # ── the package: entrypoint renderers ──────────────────────────────────
    "package_renderer": {
        (ONE_PLACE, "render"): "the one caller of a method's package renderer",
    },
    "_generate_code": {
        ("deployer/zip_runtime.py", "_package"): "the zip_runtime method's package renderer",
        ("optimization/canary_routers.py", "_assert_candidate_differs"):
            "compares two renders of one generator to refuse an edit that changes nothing; "
            "packages and publishes nothing",
    },
    "render_main_py": {
        ("deployer/zip_runtime.py", "_generate_code"): "the Strands template, behind _package",
        ("templates/strands_agent/__main__.py", "main"):
            "developer command that prints the template for a spec file; publishes nothing",
    },
    "render_a2a_main_py": {
        ("deployer/zip_runtime.py", "_generate_code"): "the A2A template, behind _package",
    },
    "render_harness_bundle": {
        ("deployer/harness_local.py", "_package"): "the harness method's package renderer",
        ("deployer/harness_local.py", "check_template"):
            "the template self-check renders a probe spec to compile it; publishes nothing",
    },
    # ── the zip ────────────────────────────────────────────────────────────
    "build_zip": {
        (ONE_PLACE, "build"): "the one place a package becomes a zip",
    },
    "bundle_skills": {
        ("deployer/zip_runtime.py", "_stage"): "the zip_runtime package's build-time hook",
    },
    # ── the arguments of the call that publishes ───────────────────────────
    "runtime_environment": {
        (ONE_PLACE, "update_arguments"): "the one place a version's environment is derived",
        ("deployer/zip_runtime.py", "_stage_generate"):
            "the over-budget check before any AWS call; the value is not used",
        ("deployer/byoc.py", "_runtime_environment"):
            "BYOC: the member's own artifact, never built or re-built by the platform "
            "(no candidate_mint, so no canary publishes it)",
    },
    "filesystem_configurations": {
        (ONE_PLACE, "update_arguments"): "the one place a version's mounts are derived",
    },
    "update_arguments": {
        ("deployer/zip_runtime.py", "_kwargs"): "the deploy stage of zip_runtime and harness",
        ("optimization/canary_infra.py", "mint_candidate_version"):
            "a canary's candidate and restore versions",
    },
    # ── the publish itself ─────────────────────────────────────────────────
    "update_code_runtime": {
        ("deployer/zip_runtime.py", "_stage_deploy"): "re-publish; arguments from _kwargs",
        ("optimization/canary_infra.py", "mint_candidate_version"):
            "a canary's versions; arguments from version_build.update_arguments",
        ("deployer/byoc.py", "_stage_deploy"): "BYOC, as above",
    },
    "create_code_runtime": {
        ("deployer/zip_runtime.py", "_stage_deploy"): "first deploy; arguments from _kwargs",
        ("deployer/byoc.py", "_stage_deploy"): "BYOC, as above",
    },
}


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _sites(root: Path = APP) -> dict[str, set[tuple[str, str]]]:
    """Every call (or bare reference handed on, as ``rt.create_code_runtime if … else …``)
    of a watched name, by the innermost function that holds it."""
    found: dict[str, set[tuple[str, str]]] = {name: set() for name in SITES}

    def visit(node: ast.AST, rel: str, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = owner
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name
            name = None
            if isinstance(child, ast.Call):
                name = _called_name(child)
            elif isinstance(child, ast.Attribute) and child.attr in SITES:
                name = child.attr
            if name in SITES:
                found[name].add((rel, inner))
            visit(child, rel, inner)

    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        visit(ast.parse(path.read_text(encoding="utf-8")), rel, "<module>")
    return found


def test_every_site_that_assembles_or_publishes_a_version_is_a_listed_one():
    found = _sites()
    unlisted = {name: sorted(sites - set(SITES[name]))
                for name, sites in found.items() if sites - set(SITES[name])}
    assert unlisted == {}, (
        "a version is assembled outside deployer/version_build: route it through "
        "version_build.render / build / update_arguments, or list the site with its reason"
    )
    gone = {name: sorted(set(SITES[name]) - sites)
            for name, sites in found.items() if set(SITES[name]) - sites}
    assert gone == {}, "listed sites that no longer exist — remove them from SITES"


def test_the_scan_sees_a_second_assembly(tmp_path):
    """The guard is alive: a second assembly — a module of its own that renders and zips —
    is reported."""
    (tmp_path / "optimization").mkdir()
    (tmp_path / "optimization" / "own_mint.py").write_text(
        "from app.deployer.zip_runtime import _generate_code, build_zip\n"
        "def mint(spec, build_dir, control, rt):\n"
        "    code, _ = _generate_code(spec)\n"
        "    def _pkg(pkg_dir):\n"
        "        return None\n"
        "    build_zip(code, [], build_dir, on_pkg_ready=_pkg)\n"
        "    return rt.update_code_runtime(control, runtime_id='rt')\n",
        encoding="utf-8",
    )
    found = _sites(tmp_path)
    site = ("optimization/own_mint.py", "mint")
    assert {name for name, sites in found.items() if site in sites} == {
        "_generate_code", "build_zip", "update_code_runtime"}


def test_the_deploy_stages_and_the_canary_take_everything_from_the_one_place():
    """Not only "no second assembly": the publishers do call the one place."""
    mint = inspect.getsource(canary_infra.mint_candidate_version)
    for call in ("version_build.render(", "version_build.build(",
                 "version_build.update_arguments("):
        assert call in mint, call
    assert "version_build.render(" in inspect.getsource(zip_runtime._rendered)
    assert "version_build.build(" in inspect.getsource(zip_runtime._stage_package)
    assert "version_build.update_arguments(" in inspect.getsource(zip_runtime._stage_deploy)
    assert "version_build.stamp_live(" in inspect.getsource(zip_runtime._stage_deploy)
    # the two platform-built methods share the stages; only their renderer differs
    for stage in ("generate", "package", "deploy"):
        assert harness_local.STAGES[stage] is zip_runtime.STAGES[stage], stage


def test_every_method_a_canary_can_publish_registers_its_package_renderer():
    minting = [m for m in registered_methods() if method_capabilities(m).candidate_mint]
    assert sorted(minting) == ["harness", "zip_runtime"]
    for method in minting:
        assert callable(package_renderer(method)), method
    assert version_build.package_renderer is package_renderer
