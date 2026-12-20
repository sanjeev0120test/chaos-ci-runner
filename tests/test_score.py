"""Resilience score: weighted mean of per-experiment probe success."""

from __future__ import annotations

from chaos_ci_runner.analysis import ExperimentImpact, ProbeImpact
from chaos_ci_runner.score import SCORE_MODEL, compute


def _probe(*, availability: float = 100.0, recovered: bool = True) -> ProbeImpact:
    return ProbeImpact(
        probe="api",
        kind="http",
        samples=40,
        failures=round(40 * (100 - availability) / 100),
        availability_pct=availability,
        slo_availability_pct=99.0,
        latency_p99_ms=50.0,
        slo_latency_p99_ms=500.0,
        time_to_recover_s=0.0 if recovered else None,
        recovered=recovered,
    )


def _impact(name: str, *, status: str = "succeeded", weight: int = 10, probes=None):
    return ExperimentImpact(
        experiment=name,
        status=status,
        weight=weight,
        window_start=0.0,
        window_end=1.0,
        probes=[_probe()] if probes is None else probes,
    )


def test_every_assertion_held_scores_100() -> None:
    s = compute([_impact("a"), _impact("b")])
    assert s.score == 100.0
    assert s.model == SCORE_MODEL
    assert s.points_lost() == []


def test_failed_assertion_costs_its_share() -> None:
    # One of three assertions (availability) failed for `b`: 66.7% for b.
    s = compute([_impact("a"), _impact("b", probes=[_probe(availability=80.0)])])
    assert round(s.score, 2) == round((100 + 200 / 3) / 2, 2)
    assert s.points_lost()[0][0] == "b"


def test_weights_scale_each_experiment() -> None:
    critical = _impact("critical", weight=10, probes=[_probe(availability=50, recovered=False)])
    minor = _impact("minor", weight=1)
    s = compute([critical, minor])
    # critical: 1 of 3 assertions held (latency) -> 33.3%; minor 100%.
    expected = (10 * 100 / 3 + 1 * 100) / 11
    assert abs(s.score - expected) < 1e-9


def test_skipped_and_uninjected_experiments_score_zero() -> None:
    s = compute(
        [
            _impact("ran"),
            _impact("skipped", status="skipped", probes=[]),
            _impact("timeout", status="timeout"),
        ]
    )
    assert abs(s.score - 100 / 3) < 1e-9


def test_injected_fault_without_probes_scores_100() -> None:
    s = compute([_impact("blind", probes=[])])
    assert s.score == 100.0


def test_weight_zero_is_reported_but_not_scored() -> None:
    s = compute([_impact("scored"), _impact("info", weight=0, status="failed")])
    assert s.score == 100.0
    assert [e.name for e in s.experiments] == ["scored", "info"]
