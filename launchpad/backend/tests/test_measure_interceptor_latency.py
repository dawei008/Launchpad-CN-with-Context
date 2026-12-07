"""``scripts/measure_interceptor_latency.py`` — the repeatable local measurement of what the
interceptor's own code adds to a tool call (contract amendment 18). The numbers are the
machine's; what is checked here is that the script measures the real handler over a real
bundle, and that a call which does not come out as expected stops it."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "measure_interceptor_latency.py"


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("measure_interceptor_latency", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_it_times_the_real_handler_for_a_sealed_coa_call_and_another_targets_call(script):
    result = script.measure(calls=25, groups=5, cold=3)
    assert (result["coa_call_warm"]["n"], result["other_call_warm"]["n"],
            result["coa_call_first_in_container"]["n"]) == (25, 25, 3)
    # the sealed token is inside the principal token, which stays under the wire limit
    assert result["person_token_chars"] < result["principal_token_chars"] <= 4096
    for row in ("coa_call_warm", "other_call_warm", "coa_call_first_in_container"):
        assert 0 < result[row]["p50_ms"] <= result[row]["p99_ms"] <= result[row]["max_ms"]
    assert len(result["not_measured"]) == 4


def test_a_call_the_function_does_not_forward_stops_the_measurement(script, monkeypatch):
    """A measurement of refusals would look fast and mean nothing."""
    from app.services import coa_seal

    sealed_claim = coa_seal.sealed_claim

    def under_another_key(claims, **kwargs):  # the function holds a key this was not sealed with
        return sealed_claim(claims, **{**kwargs, "key": (kwargs["key"][0], bytes(32))})

    monkeypatch.setattr(coa_seal, "sealed_claim", under_another_key)
    with pytest.raises(SystemExit, match="was not forwarded"):
        script.measure(calls=2, groups=2, cold=1)


def test_the_command_prints_three_rows_and_says_what_it_cannot_measure(script, capsys):
    assert script.main(["--calls", "5", "--cold", "2", "--groups", "2"]) == 0
    out = capsys.readouterr().out
    assert out.count(" p50 ") == 3 and "not measured here: Lambda invocation" in out
