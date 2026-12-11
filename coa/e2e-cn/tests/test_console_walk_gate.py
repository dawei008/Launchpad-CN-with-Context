"""The gate's step that walks the browser-driven items on the local console (tests/console_local/gate.sh).

What can be held without Docker: when Docker or nginx is missing the step says so and exits 77 (the gate records
a step that did not run, not a pass); the ports it checks and locks are the ones the harness binds at each shift;
and every name it gives the harness is one the harness takes from outside. The walk itself runs in the gate.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

LOCAL = Path(__file__).resolve().parent / "console_local"
GATE = LOCAL / "gate.sh"
HARNESS = Path(__file__).resolve().parents[3] / "launchpad" / "tests" / "e2e" / "oidc-local" / "env.sh"
NOT_RUN = 77


def _stub(directory: Path, name: str, script: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _gate(tmp_path: Path, path: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": path, "HOME": os.environ.get("HOME", "/"), "TMPDIR": str(tmp_path)}
    bash = shutil.which("bash")
    assert bash
    return subprocess.run([bash, str(GATE)], env=env, capture_output=True, text=True, timeout=60, check=False)


def _bare(tmp_path: Path) -> Path:
    """A PATH directory with only what the script needs before it looks for Docker."""
    bare = tmp_path / "bare"
    bare.mkdir()
    for tool in ("dirname",):
        found = shutil.which(tool)
        assert found
        (bare / tool).symlink_to(found)
    return bare


def test_without_a_docker_daemon_the_walk_says_so_and_does_not_run(tmp_path):
    _stub(tmp_path, "docker", "exit 1")
    done = _gate(tmp_path, f"{tmp_path}:/usr/bin:/bin")
    assert done.returncode == NOT_RUN, done.stderr
    assert "not run: the Docker daemon does not answer" in done.stderr


def test_without_docker_installed_the_walk_says_so(tmp_path):
    done = _gate(tmp_path, str(_bare(tmp_path)))
    assert done.returncode == NOT_RUN and "not run: docker is not installed" in done.stderr


def test_without_nginx_the_walk_says_so(tmp_path):
    _stub(tmp_path, "docker", "exit 0")
    done = _gate(tmp_path, f"{tmp_path}:/usr/bin:/bin")  # nginx is under sbin
    assert done.returncode == NOT_RUN and "not run: nginx is not installed" in done.stderr


def test_the_ports_checked_at_a_shift_are_the_ones_the_harness_binds():
    harness = HARNESS.read_text(encoding="utf-8")
    bound = sorted(int(base) for base in re.findall(r"^[A-Z_]+_PORT=\$\(\((\d+) \+ PORT_SHIFT\)\)", harness, re.M))
    gate = GATE.read_text(encoding="utf-8")
    [line] = [line for line in gate.splitlines() if line.strip().startswith("echo $((")]
    checked = sorted(int(base) for base in re.findall(r"\$\(\((\d+) \+ s\)\)", line))
    assert bound and checked == bound
    # the ten shifts the harness accepts, and no other
    assert re.search(r"0\|10\|20\|30\|40\|50\|60\|70\|80\|90\)", harness)
    assert "for s in 0 10 20 30 40 50 60 70 80 90; do" in gate


def test_every_name_the_walk_gives_is_taken_from_outside():
    """A run's containers, image and state carry its own suffix only if neither script fixes them."""
    gate = GATE.read_text(encoding="utf-8")
    given = re.findall(r"(OIDC_E2E_[A-Z_]+)=", gate)
    names = ("STATE", "PORT_SHIFT", "PG_NAME", "KC_NAME", "KC_IMAGE")
    assert set(given) == {f"OIDC_E2E_{name}" for name in names}
    texts = HARNESS.read_text(encoding="utf-8") + (LOCAL / "env.sh").read_text(encoding="utf-8")
    for name in given:
        assert re.search(rf"\$\{{{name}:-", texts), name
        assert not re.search(rf"^\s*(export )?{name}=[^$\"]", texts, re.M), f"{name} is fixed somewhere"
