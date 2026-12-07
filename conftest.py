"""The ten-minute limit of pytest.ini, for a Python that has no pytest-timeout.

The test directories without a configuration of their own (tools/, platform/, integration/,
Launchpad's scripts and samples) are run by whatever `python3` is at hand, and the gate asks
that Python for pytest and PyYAML only. Without pytest-timeout the `timeout` setting would be
an unknown option, a warning and nothing more. So this file stands in for it: the same
setting, the same `@pytest.mark.timeout(seconds)`, the same end — the stacks of every thread
on stderr and the process gone with exit status 1. Ending the process is the point: a test
that is merely reported as failed leaves its background threads running.

Where pytest-timeout is installed it does the work and this file does nothing.

It also keeps these tests off the operator's own list of frozen environments
(platform/guard): they read the empty example in its place, so a result never depends on
what the person running them has in their home directory.
"""
import faulthandler
import os
import threading
from pathlib import Path

import pytest

os.environ["LPCOA_FROZEN_ENVIRONMENTS"] = str(Path(__file__).resolve().parent / "platform" / "guard" / "frozen-environments.example.json")

PLUGIN = "timeout"      # the name pytest-timeout registers under


def pytest_addoption(parser, pluginmanager):
    if pluginmanager.hasplugin(PLUGIN):
        return
    parser.addini("timeout", "seconds one test may run before its process is ended (0: no limit)", default="0")
    parser.addini("timeout_method", "read for pytest-timeout's sake; here the process always ends", default="thread")


def pytest_configure(config):
    if config.pluginmanager.hasplugin(PLUGIN):
        return
    config.addinivalue_line("markers", "timeout(seconds): this test's own time limit, in place of the `timeout` setting")
    # Taken now, while output capture is not redirecting it: the real stderr.
    limit = _TimeLimit(float(config.getini("timeout") or 0), os.dup(2))
    config.pluginmanager.register(limit, "lpcoa-time-limit")


class _TimeLimit:
    def __init__(self, default, stderr):
        self.default = default
        self.stderr = stderr

    def seconds(self, item):
        marker = item.get_closest_marker("timeout")
        if marker is None:
            return self.default
        return float(marker.args[0] if marker.args else marker.kwargs.get("timeout", self.default))

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item):
        seconds = self.seconds(item)
        if seconds <= 0:
            yield
            return
        timer = threading.Timer(seconds, self.end, (item.nodeid, seconds))
        timer.daemon = True
        timer.start()
        try:
            yield
        finally:
            timer.cancel()

    def end(self, nodeid, seconds):
        try:
            os.write(self.stderr, (f"\n\n{nodeid} ran longer than its {seconds:g} s limit: "
                                   "ending this pytest process. The stack of every thread:\n").encode())
            faulthandler.dump_traceback(self.stderr, all_threads=True)
        finally:
            os._exit(1)
