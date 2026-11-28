"""A dead endpoint must never be scored as a model result (the first live probe run lost 25 cases to this)."""

from __future__ import annotations

from typing import Any

from evals.llmrec import CallLog, CapReached

from evals import probes


def _log(outcome: str) -> CallLog:
    raw = "" if outcome != "ok" else "{}"
    return CallLog(0, "parse_capture", "none", 100, [], raw, outcome, None, None, seconds=0.0)


class _Llm:
    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = outcomes
        self.i = 0

    def take_calls(self) -> list[CallLog]:
        out = self.outcomes[self.i]
        self.i += 1
        return [_log(out)]


def _case(passes: bool = True) -> probes.Case:
    return probes.Case("X1", "time", "text", lambda _r: (passes, "" if passes else "nope"))


def _run_one(case: probes.Case, llm: Any) -> tuple[Any, str]:
    return object(), "{}"


def test_transport_error_is_an_error_not_a_fail() -> None:
    outcomes, stop = probes.run_cases([_case()], 1, _Llm(["http_error"]), run_case=_run_one)
    assert stop is None
    assert [(o.passed, o.error) for o in outcomes] == [(False, True)]


def test_timeout_counts_as_transport_error() -> None:
    outcomes, _ = probes.run_cases([_case()], 1, _Llm(["timeout"]), run_case=_run_one)
    assert outcomes[0].error is True


def test_stops_after_two_consecutive_transport_errors() -> None:
    llm = _Llm(["http_error"] * 10)
    outcomes, stop = probes.run_cases([_case(), _case(), _case()], 3, llm, run_case=_run_one)
    assert stop == "unreachable"
    assert len(outcomes) == 2


def test_a_good_call_resets_the_error_streak() -> None:
    llm = _Llm(["http_error", "ok", "http_error", "ok"])
    outcomes, stop = probes.run_cases([_case()], 4, llm, run_case=_run_one)
    assert stop is None
    assert [o.error for o in outcomes] == [True, False, True, False]


def test_a_model_failure_is_still_a_fail() -> None:
    outcomes, _ = probes.run_cases([_case(passes=False)], 1, _Llm(["ok"]), run_case=_run_one)
    assert [(o.passed, o.error) for o in outcomes] == [(False, False)]


def test_cap_reached_is_reported() -> None:
    def boom(case: probes.Case, llm: Any) -> tuple[Any, str]:
        raise CapReached("cap")

    outcomes, stop = probes.run_cases([_case()], 1, _Llm([]), run_case=boom)
    assert stop == "capped" and outcomes == []


def test_summary_counts_errors_separately(tmp_path: Any) -> None:
    outcomes, _ = probes.run_cases([_case()], 2, _Llm(["http_error", "ok"]), run_case=_run_one)
    summary = probes._write(tmp_path, outcomes, [], "live")
    assert summary["per_group"]["time"] == {"runs": 2, "passed": 1, "errors": 1}
