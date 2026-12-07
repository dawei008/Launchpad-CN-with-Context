"""The stand-ins a background job polls keep nothing per call.

The stub environment of the run tests (``test_runs_flow.stub_environment``) gives the worker
a no-op ``sleep`` on the real clock, so a readiness wait that never becomes ready asks the
logs stand-in in a tight loop until its deadline. A ``FakeLogs`` that kept the arguments of
every ``filter_log_events`` call would add about 4 GB per such job to its pytest worker, and
a worker that ran several of them would be killed at the memory cap.
"""

from tests.evaluation.fakes import FakeLogs


def _sizes(stand_in: object) -> dict[str, int]:
    return {name: len(value) for name, value in vars(stand_in).items()
            if hasattr(value, "__len__")}


def test_the_logs_stand_in_keeps_nothing_of_a_filter_call() -> None:
    logs = FakeLogs({})
    before = _sizes(logs)
    for _ in range(1000):
        answer = logs.filter_log_events(logGroupName="g", filterPattern='"s"', limit=10_000)
        assert answer == {"events": []}
    assert _sizes(logs) == before
