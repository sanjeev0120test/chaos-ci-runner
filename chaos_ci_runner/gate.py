"""SLO gate evaluation.

Given experiment results, probe windows, and the per-experiment impact
analysis, decide pass/fail and produce a structured `GateOutcome` that
the report module renders.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from chaos_ci_runner.analysis import ExperimentImpact
from chaos_ci_runner.config import GateSpec, HttpProbeSpec, PrometheusProbeSpec
from chaos_ci_runner.engines.base import ExperimentResult
from chaos_ci_runner.probes import ProbeWindow
from chaos_ci_runner.score import ResilienceScore
from chaos_ci_runner.steady_state import RecoveryCheck, assess_recovery


@dataclass
class ProbeBreach:
    probe: str
    window: str
    metric: str
    threshold: float
    actual: float

    def to_dict(self) -> dict:
        return {
            "probe": self.probe,
            "window": self.window,
            "metric": self.metric,
            "threshold": self.threshold,
            "actual": round(self.actual, 3),
        }


@dataclass
class GateOutcome:
    passed: bool
    pass_rate_pct: float
    experiments_total: int
    experiments_succeeded: int
    breaches: list[ProbeBreach] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    recovery: list[RecoveryCheck] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "pass_rate_pct": round(self.pass_rate_pct, 3),
            "experiments_total": self.experiments_total,
            "experiments_succeeded": self.experiments_succeeded,
            "breaches": [b.to_dict() for b in self.breaches],
            "reasons": self.reasons,
            "recovery": [c.to_dict() for c in self.recovery],
        }


def steady_state_violation(
    *,
    http_probe_specs: Sequence[HttpProbeSpec],
    prometheus_probe_specs: Sequence[PrometheusProbeSpec],
    windows: Sequence[ProbeWindow],
) -> str | None:
    """Why these windows are outside their SLOs, or None when they are inside."""
    breaches = window_breaches(
        windows=windows,
        http_probe_specs=http_probe_specs,
        prometheus_probe_specs=prometheus_probe_specs,
    )
    if not breaches:
        return None
    return "; ".join(
        f"{b.probe} {b.window} {b.metric} {b.actual:g} (SLO {b.threshold:g})" for b in breaches
    )


def during_steady_state_lost(
    *,
    http_probe_specs: Sequence[HttpProbeSpec],
    prometheus_probe_specs: Sequence[PrometheusProbeSpec],
    windows: Sequence[ProbeWindow],
) -> str | None:
    """Reason to stop injecting, once a during-window has samples and has breached.

    An empty during window is not a loss: the probe may not have sampled yet.
    """
    during = [w for w in windows if w.window == "during" and w.total > 0]
    if not during:
        return None
    return steady_state_violation(
        http_probe_specs=http_probe_specs,
        prometheus_probe_specs=prometheus_probe_specs,
        windows=during,
    )


def window_breaches(
    *,
    windows: Sequence[ProbeWindow],
    http_probe_specs: Sequence[HttpProbeSpec],
    prometheus_probe_specs: Sequence[PrometheusProbeSpec],
) -> list[ProbeBreach]:
    """SLO breaches of whole windows. A window with no samples is a breach."""
    http_specs = {p.name: p for p in http_probe_specs}
    prom_specs = {p.name: p for p in prometheus_probe_specs}
    breaches: list[ProbeBreach] = []
    for w in windows:
        if w.kind == "http":
            spec = http_specs.get(w.probe)
            if spec is None:
                continue
            if w.total == 0:
                breaches.append(ProbeBreach(w.probe, w.window, "samples", 1, 0))
                continue
            if w.success_rate_pct < spec.success_rate_pct:
                breaches.append(
                    ProbeBreach(
                        w.probe,
                        w.window,
                        "success_rate_pct",
                        spec.success_rate_pct,
                        w.success_rate_pct,
                    )
                )
            if w.latency_p99_ms > spec.latency_p99_ms:
                breaches.append(
                    ProbeBreach(
                        w.probe,
                        w.window,
                        "latency_p99_ms",
                        float(spec.latency_p99_ms),
                        w.latency_p99_ms,
                    )
                )
        elif w.kind == "prometheus":
            pspec = prom_specs.get(w.probe)
            if pspec is None:
                continue
            if w.total == 0:
                breaches.append(ProbeBreach(w.probe, w.window, "samples", 1, 0))
                continue
            if w.success_rate_pct < pspec.success_rate_pct:
                breaches.append(
                    ProbeBreach(
                        w.probe,
                        w.window,
                        "prom_success_rate_pct",
                        pspec.success_rate_pct,
                        w.success_rate_pct,
                    )
                )
    return breaches


def impact_breaches(
    impacts: Sequence[ExperimentImpact], *, recovery_timeout_s: float
) -> list[ProbeBreach]:
    """SLO breaches inside each experiment's own window.

    Judging each fault on its own samples stops a short, deep outage from
    being averaged away by the healthy minutes around it.
    """
    breaches: list[ProbeBreach] = []
    for impact in impacts:
        if impact.window_start is None:
            continue
        label = f"during:{impact.experiment}"
        for p in impact.probes:
            if p.samples == 0:
                breaches.append(ProbeBreach(p.probe, label, "samples", 1, 0))
                continue
            if not p.availability_met:
                metric = "success_rate_pct" if p.kind == "http" else "prom_success_rate_pct"
                breaches.append(
                    ProbeBreach(p.probe, label, metric, p.slo_availability_pct, p.availability_pct)
                )
            if (
                p.kind == "http"
                and p.latency_p99_ms is not None
                and p.slo_latency_p99_ms is not None
                and p.latency_p99_ms > p.slo_latency_p99_ms
            ):
                breaches.append(
                    ProbeBreach(
                        p.probe, label, "latency_p99_ms", p.slo_latency_p99_ms, p.latency_p99_ms
                    )
                )
            if not p.recovered:
                breaches.append(
                    ProbeBreach(
                        p.probe,
                        label,
                        "not_recovered_within_s",
                        float(recovery_timeout_s),
                        float(recovery_timeout_s),
                    )
                )
    return breaches


def evaluate(
    *,
    gate: GateSpec,
    experiments: Sequence[ExperimentResult],
    http_probe_specs: Sequence[HttpProbeSpec],
    prometheus_probe_specs: Sequence[PrometheusProbeSpec],
    windows: Sequence[ProbeWindow],
    impacts: Sequence[ExperimentImpact] | None = None,
    score: ResilienceScore | None = None,
) -> GateOutcome:
    """Evaluate the gate.

    1. Experiment success rate must meet `gate.min_pass_rate_pct`.
    2. If `gate.fail_on_probe_breach`, any SLO breach fails: baseline and
       recovery windows as a whole, and each experiment's own window when
       `impacts` is given (otherwise the whole during window). A window
       with no samples is a breach: the probe did not observe anything.
    3. If `gate.require_steady_state_return`, recovery must come back to
       this run's baseline.
    4. If `gate.min_resilience_score` is set, the score must reach it.
    """
    total = len(experiments)
    succeeded = sum(1 for e in experiments if e.succeeded)
    rate = 100.0 * succeeded / total if total else 0.0

    scored_windows = [w for w in windows if impacts is None or w.window != "during"]
    breaches = window_breaches(
        windows=scored_windows,
        http_probe_specs=http_probe_specs,
        prometheus_probe_specs=prometheus_probe_specs,
    )
    if impacts is not None:
        breaches.extend(impact_breaches(impacts, recovery_timeout_s=gate.recovery_timeout_s))

    recovery = assess_recovery(list(windows))
    if gate.require_steady_state_return:
        for check in recovery:
            if check.returned:
                continue
            breaches.append(
                ProbeBreach(
                    probe=check.probe,
                    window="recovery",
                    metric=f"recovery_{check.metric}",
                    threshold=check.baseline,
                    actual=check.recovery,
                )
            )

    reasons: list[str] = []
    passed = True
    if rate < gate.min_pass_rate_pct:
        passed = False
        reasons.append(
            f"only {rate:.1f}% of faults injected and removed cleanly "
            f"(required {gate.min_pass_rate_pct:.1f}%)"
        )
    if gate.fail_on_probe_breach and breaches:
        passed = False
        reasons.append(f"{len(breaches)} probe SLO breach(es)")
    missed = [c for c in recovery if not c.returned]
    if gate.require_steady_state_return and missed:
        passed = False
        for check in missed:
            reasons.append(
                f"steady state did not return: {check.probe} {check.metric} "
                f"{check.baseline:.1f} -> {check.recovery:.1f}"
            )
    if (
        gate.min_resilience_score is not None
        and score is not None
        and score.score < gate.min_resilience_score
    ):
        passed = False
        reasons.append(
            f"resilience score {score.score:.1f} below required {gate.min_resilience_score:g}"
        )

    return GateOutcome(
        passed=passed,
        pass_rate_pct=rate,
        experiments_total=total,
        experiments_succeeded=succeeded,
        breaches=breaches,
        reasons=reasons,
        recovery=recovery,
    )
