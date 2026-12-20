"""Per-experiment attribution, recovery time, and burn rate."""

from __future__ import annotations

from chaos_ci_runner.analysis import analyze, burn_rate, time_to_recover
from chaos_ci_runner.config import ExperimentSpec, HttpProbeSpec, PrometheusProbeSpec
from chaos_ci_runner.engines.base import ExperimentResult
from chaos_ci_runner.probes import ProbeSample, ProbeWindow


def _s(t: float, ok: bool = True, latency: float = 20.0) -> ProbeSample:
    return ProbeSample(ok=ok, latency_ms=latency, status=200 if ok else 503, t=t)


def _exp(name: str, start: float, end: float, settled: float, status: str = "succeeded"):
    return ExperimentResult(
        name=name,
        engine="chaos-mesh",
        started_at=start,
        finished_at=end,
        settled_at=settled,
        status=status,
    )


def _spec(name: str, weight: int = 10) -> ExperimentSpec:
    return ExperimentSpec(
        name=name, engine="chaos-mesh", weight=weight, spec={"action": "pod-kill", "mode": "one"}
    )


HTTP = HttpProbeSpec(name="api", url="http://x", success_rate_pct=95, latency_p99_ms=300)


def test_time_to_recover_spans_first_failure_to_healthy_streak() -> None:
    samples = [_s(0), _s(1, ok=False), _s(2, ok=False), _s(3), _s(4), _s(5)]
    ttr, recovered = time_to_recover(samples, streak=3)
    assert recovered is True
    assert ttr == 2.0


def test_time_to_recover_needs_a_full_streak() -> None:
    samples = [_s(0), _s(1, ok=False), _s(2), _s(3)]
    assert time_to_recover(samples, streak=3) == (None, False)


def test_time_to_recover_is_zero_without_failures_and_none_without_samples() -> None:
    assert time_to_recover([_s(0), _s(1)], streak=3) == (0.0, True)
    assert time_to_recover([], streak=3) == (None, False)


def test_burn_rate_is_a_multiple_of_the_error_budget() -> None:
    # 1% errors against a 0.1% budget burns it ten times faster than allowed.
    assert abs(burn_rate(99.0, 99.9) - 10.0) < 1e-6
    assert abs(burn_rate(98.0, 99.0) - 2.0) < 1e-9
    assert burn_rate(100.0, 99.0) == 0.0
    assert burn_rate(90.0, 100.0) is None


def test_samples_are_attributed_to_the_experiment_that_was_active() -> None:
    during = ProbeWindow(probe="api", window="during", kind="http")
    # Experiment `kill` owns t in [10, 20]; `delay` owns [21, 30].
    for t in range(10, 21):
        during.record_sample(_s(t, ok=t not in (12, 13)))
    for t in range(21, 31):
        during.record_sample(_s(t, latency=900.0))
    impacts = analyze(
        experiments=[_exp("kill", 10, 15, 20), _exp("delay", 21, 27, 30)],
        specs=[_spec("kill"), _spec("delay")],
        during=[during],
        http_probe_specs=[HTTP],
        prometheus_probe_specs=[],
    )
    kill, delay = impacts
    assert kill.probes[0].samples == 11
    assert kill.probes[0].failures == 2
    assert kill.probes[0].time_to_recover_s == 2.0
    assert kill.probes[0].availability_met is False  # 81.8% < 95%
    assert kill.probes[0].latency_met is True
    assert kill.verdict == "fail"
    assert delay.probes[0].failures == 0
    assert delay.probes[0].latency_met is False  # p99 900ms > 300ms
    assert delay.probes[0].recovered is True
    assert round(delay.probe_success_pct, 1) == 66.7


def test_skipped_experiment_has_no_window_and_scores_zero() -> None:
    impacts = analyze(
        experiments=[_exp("x", 5, 5, 5, status="skipped")],
        specs=[_spec("x")],
        during=[ProbeWindow(probe="api", window="during", kind="http")],
        http_probe_specs=[HTTP],
        prometheus_probe_specs=[],
    )
    assert impacts[0].window_start is None
    assert impacts[0].probes == []
    assert impacts[0].verdict == "skipped"
    assert impacts[0].probe_success_pct == 0.0


def test_empty_window_fails_every_assertion() -> None:
    impacts = analyze(
        experiments=[_exp("x", 100, 110, 111)],
        specs=[_spec("x")],
        during=[ProbeWindow(probe="api", window="during", kind="http")],
        http_probe_specs=[HTTP],
        prometheus_probe_specs=[],
    )
    probe = impacts[0].probes[0]
    assert probe.samples == 0
    assert probe.assertions() == [
        ("availability", False),
        ("latency_p99", False),
        ("recovered", False),
    ]


def test_prometheus_probe_has_no_latency_assertion() -> None:
    prom = PrometheusProbeSpec(name="ready", query="up", min=2, success_rate_pct=90)
    window = ProbeWindow(probe="ready", window="during", kind="prometheus")
    for t in range(0, 5):
        window.record_sample(_s(t))
    impacts = analyze(
        experiments=[_exp("x", 0, 4, 4)],
        specs=[_spec("x", weight=3)],
        during=[window],
        http_probe_specs=[],
        prometheus_probe_specs=[prom],
    )
    assert impacts[0].weight == 3
    assert [name for name, _ in impacts[0].probes[0].assertions()] == [
        "availability",
        "recovered",
    ]
    assert impacts[0].verdict == "pass"
