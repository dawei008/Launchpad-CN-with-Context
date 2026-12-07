"""What ``pytest --markers`` prints for the two markers that select the property / model
suites and their soak variants (``pyproject.toml``)."""

from __future__ import annotations


def test_the_property_and_slow_markers_say_what_they_select(pytestconfig):
    lines = {line.split(":", 1)[0]: line for line in pytestconfig.getini("markers")}
    assert lines["property"] == (
        "property: property / model tests (tests/property) — Hypothesis-driven")
    assert lines["slow"] == "slow: soak variants (10x steps) — run only with LAUNCHPAD_SOAK=1"
