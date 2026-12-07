"""Test files named in any order find the fixtures of their directory (`tests/collection_order.py`).

A file of `tests/` named between two files of one subdirectory would leave the second of
them without that subdirectory's conftest fixtures (`fixture 'provider' not found` for
every test of the file), so the suite regroups the arguments before collecting.
"""

import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from tests import collection_order

BACKEND = Path(__file__).resolve().parents[1]
VIA_HEAVY_RUN = BACKEND.parents[1] / "tools" / "check" / "via-heavy-run.sh"

# two directories whose conftest carries fixtures, a file of `tests/` between their files
APART = [
    "tests/coa_delegation/test_refusal_words.py",
    "tests/api_access/test_client_sample.py",
    "tests/test_config.py",
    "tests/coa_delegation/test_data_pages.py",
    "tests/test_capabilities.py",
    "tests/api_access/test_pairing.py",
    "tests/coa_delegation/test_refresh_grant.py",
]


def _setup_plan(arguments: list[str]) -> subprocess.CompletedProcess:
    """A second pytest over `arguments` that resolves every test's fixtures and runs none."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    command = [str(VIA_HEAVY_RUN), "--now", sys.executable, "-m", "pytest", "-q",
               "-p", "no:cacheprovider", "-p", "no:xdist", "--setup-plan", *arguments]
    return subprocess.run(command, cwd=BACKEND, env=environment, capture_output=True, text=True,
                          timeout=300, check=False)


@pytest.mark.parametrize("seed", [None, 1, 2])
def test_files_of_one_directory_named_apart_find_its_fixtures(seed):
    arguments = list(APART)
    if seed is not None:
        random.Random(seed).shuffle(arguments)
    for argument in arguments:
        assert (BACKEND / argument).is_file(), argument
    done = _setup_plan(arguments)
    lost = [line for line in done.stdout.splitlines() if "not found" in line]
    assert lost == [] and done.returncode == 0, (arguments, lost[:3], done.stdout[-600:])


def _unbroken(arguments: list[str], base: Path) -> bool:
    """Whether the arguments under every directory are one unbroken run."""
    paths = [Path(os.path.normpath(base / a.split("::", 1)[0])) for a in arguments]
    for directory in {parent for path in paths for parent in path.parents}:
        inside = [directory in path.parents for path in paths]
        first, last = inside.index(True), len(inside) - 1 - inside[::-1].index(True)
        if not all(inside[first:last + 1]):
            return False
    return True


def test_every_directory_is_one_unbroken_run_whatever_the_order():
    base = Path("/repo/backend")
    files = [
        "tests/test_a.py", "tests/test_b.py::test_one", "tests/test_b.py::TestIt::test_two",
        "tests/coa/test_c.py", "tests/coa/test_d.py::test_x[a::b]", "tests/coa/deep/test_e.py",
        "tests/coa/deep/test_f.py", "tests/policy/test_g.py", "tests/policy/test_h.py",
        "/repo/backend/tests/policy/test_i.py", "tests/coa", "../scripts/tests/test_j.py",
    ]
    for seed in range(200):
        given = list(files)
        random.Random(seed).shuffle(given)
        out = collection_order.grouped(given, base)
        assert sorted(out) == sorted(given)
        assert _unbroken(out, base), (given, out)
        # nothing moves but to join its directory: what is already unbroken stays as given
        assert collection_order.grouped(out, base) == out


@pytest.mark.parametrize("given", [
    ["tests/test_b.py", "tests/test_a.py"],
    ["tests"],
    ["tests/test_b.py::test_2", "tests/test_b.py::test_1"],
    ["tests/policy/test_z.py", "tests/coa/test_a.py", "tests/test_m.py"],
    [],
])
def test_an_order_that_keeps_directories_together_is_left_as_given(given):
    assert collection_order.grouped(given, Path("/repo/backend")) == given


def test_an_argument_joins_the_earlier_ones_of_its_directory():
    assert collection_order.grouped(
        ["tests/coa/test_a.py", "tests/test_config.py", "tests/coa/test_b.py",
         "tests/policy/test_p.py", "tests/test_zz.py", "tests/coa/deep/test_c.py"],
        Path("/repo/backend"),
    ) == ["tests/coa/test_a.py", "tests/coa/test_b.py", "tests/coa/deep/test_c.py",
          "tests/test_config.py", "tests/policy/test_p.py", "tests/test_zz.py"]
