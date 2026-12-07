# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn_dockerfile_sources.py: an image Dockerfile fetches only through its build arguments.

The image Dockerfiles take every package source as a build argument, so a build host that
cannot reach the public sources names a mirror instead. A later edit that adds a download
outside those arguments must fail here, not at build time on such a host.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "cn_dockerfile_sources.py"
_spec = importlib.util.spec_from_file_location("cn_dockerfile_sources", _SCRIPT)
assert _spec and _spec.loader
sources = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sources)

_ENRICHMENT = "packages/sources/database/enrichment/Dockerfile"
_PREPROCESSING = "packages/sources/documents/preprocessing/Dockerfile"
_VKG = "packages/vkg/Dockerfile"


def _text(name: str) -> str:
    return (_ROOT / name).read_text(encoding="utf-8")


def _problems(name: str, addition: str = "") -> list[str]:
    return sources.problems_in(_text(name) + addition, sources.ALLOWED_IMPLICIT.get(name))


@pytest.mark.parametrize("name", sources.IMAGE_DOCKERFILES)
def test_every_image_dockerfile_fetches_only_through_its_build_arguments(name: str) -> None:
    assert _problems(name) == []


def test_the_check_covers_every_dockerfile_the_app_builds() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "*Dockerfile"], cwd=_ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    # No stack builds this one: it is a test fixture.
    not_built = {"packages/ontology-engine/tests/fixtures/data-catalog/Dockerfile"}
    assert sorted(set(tracked) - not_built) == sorted(sources.IMAGE_DOCKERFILES)


@pytest.mark.parametrize(
    ("name", "addition", "message"),
    [
        (
            _ENRICHMENT,
            "\nRUN curl -fsSL https://example.org/tool.tar.gz | tar -xz -C /opt\n",
            "https://example.org/tool.tar.gz is fetched from a fixed address",
        ),
        (
            _ENRICHMENT,
            "\nRUN pip install --no-cache-dir --index-url https://pypi.org/simple extra-package\n",
            "a package index is named on the command line",
        ),
        (
            _ENRICHMENT,
            "\nRUN python -m spacy download en_core_web_sm\n",
            "`spacy download` occurs 1 time(s), 0 of them",
        ),
        (
            _PREPROCESSING,
            "\nRUN python -m spacy download en_core_web_md\n",
            "`spacy download` occurs 2 time(s), 1 of them",
        ),
        (
            "packages/sources/documents/kg-build/Dockerfile",
            "\nRUN python -c \"import nltk; nltk.download('punkt')\"\n",
            "`nltk.download` occurs 1 time(s)",
        ),
        (
            "packages/ontology-engine/Dockerfile",
            "\nRUN git clone https://github.com/example/repo /opt/repo\n",
            "`git clone` occurs 1 time(s)",
        ),
        (
            _VKG,
            "\nRUN curl -fsSL https://repo1.maven.org/maven2/org/example/x/1/x-1.jar -o /opt/x.jar\n",
            "https://repo1.maven.org/maven2/org/example/x/1/x-1.jar is fetched from a fixed address",
        ),
        (_ENRICHMENT, "\nFROM docker.io/library/python:3.12\n", "the image docker.io/library/python:3.12 is not from"),
        (_ENRICHMENT, "\nFROM python:3.12 AS extra\n", "the image python:3.12 is not from public.ecr.aws/"),
        (
            _ENRICHMENT,
            "\nCOPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv\n",
            "the image ghcr.io/astral-sh/uv:latest is not from",
        ),
        (_ENRICHMENT, "\nRUN uv sync --frozen\n", "`uv sync` occurs 1 time(s)"),
        (_ENRICHMENT, "\nRUN pip install 'pkg @ git+ssh://git@example.org/pkg.git'\n", "`git+` occurs 1 time(s)"),
        (_ENRICHMENT, "\nRUN npm ci\n", "`npm ci` occurs 1 time(s)"),
        (_ENRICHMENT, "\nRUN playwright install chromium\n", "`playwright install` occurs 1 time(s)"),
        (
            "entry/Dockerfile",
            "\nRUN pip install -i https://pypi.org/simple extra-package\n",
            "a package index is named",
        ),
    ],
)
def test_a_dockerfile_that_gains_a_download_outside_its_build_arguments_fails(
    name: str, addition: str, message: str
) -> None:
    assert any(message in problem for problem in _problems(name, addition)), _problems(name, addition)


@pytest.mark.parametrize(
    "addition",
    [
        "\nFROM public.ecr.aws/amazonlinux/amazonlinux:2023-minimal AS second\nCOPY --from=second /etc/os-release /x\n",
        "\nFROM scratch\n",
        "\nCOPY --from=0 /etc/os-release /x\n",
        "\nARG EXTRA_INDEX=https://pypi.org/simple\nRUN pip install --extra-index-url ${EXTRA_INDEX} extra-package\n",
        '\nRUN curl -fsSL "${ONTOP_BASE}/extra.zip" -o /tmp/extra.zip\n',
    ],
)
def test_reachable_images_stage_references_and_build_arguments_are_accepted(addition: str) -> None:
    assert _problems(_VKG, addition) == []


@pytest.mark.parametrize(
    "addition",
    [
        '\nRUN curl "https://${HOST}/tool.tar.gz" -o /tmp/t\n',
        "\nRUN wget example.com/tool.tar.gz\n",
        "\nARG TOOL_URL=https://example.org/tool.tar.gz\nRUN curl $TOOL_URL -o /tmp/t\n",
        "\nRUN dnf install -y some-package\n",
    ],
)
def test_what_the_check_does_not_recognise_is_pinned_so_its_documentation_stays_true(addition: str) -> None:
    assert _problems(_ENRICHMENT, addition) == []
    # Each of them is named in the script's own description of its limits.
    for word in ("without a scheme", "built from a\nvariable", "operating-system package step"):
        assert word in (sources.__doc__ or "")


def test_the_command_passes_on_the_repository(capsys: pytest.CaptureFixture[str]) -> None:
    assert sources.main([]) == 0
    assert f"OK ({len(sources.IMAGE_DOCKERFILES)} Dockerfile(s))" in capsys.readouterr().out


def test_the_command_names_the_file_and_the_line_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = tmp_path / "Dockerfile"
    changed.write_text(_text(_ENRICHMENT) + "\nRUN curl -fsSL https://example.org/tool.tar.gz -o /tmp/t\n")

    assert sources.main([str(changed)]) == 1
    error = capsys.readouterr().err
    assert str(changed) in error
    assert "https://example.org/tool.tar.gz is fetched from a fixed address" in error
    assert "take the source as an ARG" in error


def test_a_missing_file_and_an_option_are_not_a_pass(tmp_path: Path) -> None:
    assert sources.main([str(tmp_path / "absent")]) == 1
    assert sources.main(["--check"]) == 2


def test_make_lint_runs_the_check() -> None:
    makefile = (_ROOT / "Makefile").read_text()
    assert "cn-dockerfile-sources:\n\t./scripts/cn_dockerfile_sources.py\n" in makefile
    lint = next(line for line in makefile.splitlines() if line.startswith("lint:"))
    assert "cn-dockerfile-sources" in lint.split()
