"""strands-agents 1.56 breaks generated runtimes: no generated requirement set admits it.

The CN build's memory path is the self-hosted library (memory-runtime.md), not the SDK's
AgentCore Memory integration, so no import of that integration is pinned here.
"""

from packaging.requirements import Requirement

from app.deployer.zip_runtime import platform_requirements


def test_every_generated_strands_path_excludes_the_incompatible_release():
    for method, protocol in (("zip_runtime", "http"), ("zip_runtime", "a2a")):
        requirements = [
            Requirement(item) for item in platform_requirements(method, protocol)
        ]
        strands = next(item for item in requirements if item.name == "strands-agents")
        assert "1.47.0" in strands.specifier
        assert "1.56.0" not in strands.specifier

