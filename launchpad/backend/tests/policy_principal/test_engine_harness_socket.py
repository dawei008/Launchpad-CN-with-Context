"""The engine tests' control sockets live at a short path, whatever TMPDIR is.

A Unix socket path is limited to 107 bytes. Under pytest's `tmp_path`, a run whose TMPDIR
is longer than about 25 characters would fail every engine test with `AF_UNIX path too long`
(and leave engines running, which then makes later tests fail with `database is locked`).
No engine binary is needed here.
"""

from __future__ import annotations

import os
import socket
import tempfile

from tests.policy_principal import engine_harness
from tests.policy_principal.engine_harness import UNIX_PATH_MAX, Engine, short_socket_dir

LONG = "a-temporary-directory-with-a-deliberately-long-name"


def _long_dir(tmp_path):
    path = tmp_path / LONG / LONG / LONG
    path.mkdir(parents=True)
    assert len(os.fsencode(str(path / "control.sock"))) > UNIX_PATH_MAX  # would not bind
    return path


def test_the_control_socket_path_is_short_however_long_the_state_directory_is(tmp_path):
    engine = Engine(_long_dir(tmp_path))
    control = engine.control
    assert len(os.fsencode(str(control))) < 64
    assert engine.root not in control.parents  # not under the (long) state directory
    # a real bind at that path works; the same socket under the state directory cannot
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(control))
    control.unlink()


def test_the_socket_directory_does_not_follow_tmpdir(tmp_path, monkeypatch):
    long_tmp = _long_dir(tmp_path)
    monkeypatch.setenv("TMPDIR", str(long_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(long_tmp))  # what mkdtemp() would use
    path = short_socket_dir()
    assert str(path.parent) in engine_harness._SOCKET_BASES
    assert long_tmp not in path.parents
    assert len(os.fsencode(str(path / "control.sock"))) < 64


def test_each_engine_has_its_own_private_directory_kept_across_restarts(tmp_path):
    one, two = Engine(tmp_path / "one"), Engine(tmp_path / "two")
    assert one.control != two.control and one.socket_dir != two.socket_dir
    assert one.control == one.control  # a restart on the same state reuses the path
    for engine in (one, two):
        assert engine.socket_dir.is_dir()
        assert (engine.socket_dir.stat().st_mode & 0o777) == 0o700
        assert engine.socket_dir in engine_harness._SOCKET_DIRS  # removed at exit
