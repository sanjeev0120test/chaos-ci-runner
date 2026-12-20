"""Attribute during-window samples to experiments and measure each fault.

Every sample carries the time its request started. Experiment `i` owns
the samples taken from its start until it settled: the moment every probe
was healthy again after the fault was removed, or the moment the recovery
wait gave up. Experiments run one after another and the next one starts
only after the previous one settled, so the windows never overlap and
one fault's tail is never blamed on the next.

For each experiment and probe this computes the SLIs an SRE reads off a
dashboard:

* availability: good samples / all samples, against the probe's SLO
* latency p50 / p95 / p99 over successful requests (HTTP only)
* error-budget burn rate: (100 - availability) / (100 - SLO target),
  the multiple of the allowed error rate that was consumed
  (Google SRE Workbook, "Alerting on SLOs")
* time to recover: from the first failed sample to the first sample of
  the healthy streak that closed the window

Each experiment then has a list of binary assertions (availability met,
latency met, recovered). The share that passed is the experiment's probe
success percentage, the input to the resilience score.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from chaos_ci_runner.catalog import FAULTS, LITMUS_EQUIVALENTS, Fault, fault_for
from chaos_ci_runner.config import ExperimentSpec, HttpProbeSpec, PrometheusProbeSpec
from chaos_ci_runner.discover import Discovery, Finding, selected_workloads
from chaos_ci_runner.engines.base import ExperimentResult
from chaos_ci_runner.probes import ProbeSample, ProbeWindow, percentile, recovery_streak


def time_to_recover(samples: Sequence[ProbeSample], streak: int) -> tuple[float | None, bool]:
    """Seconds from the first failure to the start of the final healthy streak.

    Returns (0.0, True) when nothing failed, and (None, False) when the
    samples do not end in `streak` consecutive successes or there are no
    samples at all.
    """
    if not samples:
        return None, False
    first_fail = next((s for s in samples if not s.ok), None)
    if first_fail is None:
        return 0.0, True
    tail = 0
    for sample in reversed(samples):
        if not sample.ok:
            break
        tail += 1
    if tail < streak:
        return None, False
    restored = samples[len(samples) - tail]
    return max(0.0, restored.t - first_fail.t), True


def burn_rate(availability_pct: float, slo_pct: float) -> float | None:
    """Multiple of the error budget consumed; None when the SLO allows no errors."""
    budget = 100.0 - slo_pct
    if budget <= 0:
        return None
    return max(0.0, 100.0 - availability_pct) / budget


@dataclass
class ProbeImpact:
    probe: str
    kind: str
    samples: int
    failures: int
    availability_pct: float
    slo_availability_pct: float
    latency_p50_ms: float | None = None
    latency_p95_ms: float | None = None
    latency_p99_ms: float | None = None
    slo_latency_p99_ms: float | None = None
    burn_rate: float | None = None
    time_to_recover_s: float | None = None
    recovered: bool = False

    @property
    def availability_met(self) -> bool:
        return self.samples > 0 and self.availability_pct >= self.slo_availability_pct

    @property
    def latency_met(self) -> bool | None:
        """None for probes without a latency SLO. No successful sample is not a pass."""
        if self.kind != "http" or self.slo_latency_p99_ms is None:
            return None
        if self.samples - self.failures <= 0 or self.latency_p99_ms is None:
            return False
        return self.latency_p99_ms <= self.slo_latency_p99_ms

    def assertions(self) -> list[tuple[str, bool]]:
        checks = [("availability", self.availability_met)]
        latency = self.latency_met
        if latency is not None:
            checks.append(("latency_p99", latency))
        checks.append(("recovered", self.recovered))
        return checks

    def failed(self) -> list[str]:
        """One line per assertion that did not hold, with the measured value."""
        out = []
        if not self.availability_met:
            out.append(
                f"{self.probe} availability {self.availability_pct:.1f}% "
                f"(SLO {self.slo_availability_pct:g}%)"
            )
        if self.latency_met is False:
            p99 = (
                "no successful request"
                if self.latency_p99_ms is None
                else (f"{self.latency_p99_ms:.0f} ms")
            )
            out.append(f"{self.probe} p99 {p99} (SLO {self.slo_latency_p99_ms:g} ms)")
        if not self.recovered:
            out.append(f"{self.probe} did not recover after the fault was removed")
        return out

    def to_dict(self) -> dict:
        d: dict = {
            "probe": self.probe,
            "kind": self.kind,
            "samples": self.samples,
            "failures": self.failures,
            "availability_pct": round(self.availability_pct, 3),
            "slo_availability_pct": self.slo_availability_pct,
            "burn_rate": None if self.burn_rate is None else round(self.burn_rate, 3),
            "time_to_recover_s": (
                None if self.time_to_recover_s is None else round(self.time_to_recover_s, 3)
            ),
            "recovered": self.recovered,
            "assertions": {name: ok for name, ok in self.assertions()},
        }
        if self.kind == "http":
            d["latency_p50_ms"] = _round(self.latency_p50_ms)
            d["latency_p95_ms"] = _round(self.latency_p95_ms)
            d["latency_p99_ms"] = _round(self.latency_p99_ms)
            d["slo_latency_p99_ms"] = self.slo_latency_p99_ms
        return d


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


@dataclass
class ExperimentImpact:
    experiment: str
    status: str
    weight: int
    window_start: float | None = None
    window_end: float | None = None
    probes: list[ProbeImpact] = field(default_factory=list)

    @property
    def executed(self) -> bool:
        return self.status == "succeeded"

    @property
    def assertions_total(self) -> int:
        return sum(len(p.assertions()) for p in self.probes)

    @property
    def assertions_passed(self) -> int:
        return sum(1 for p in self.probes for _name, ok in p.assertions() if ok)

    @property
    def probe_success_pct(self) -> float:
        """LitmusChaos probe success percentage for this experiment.

        A fault that was not injected proves nothing, so it scores 0. An
        injected fault with no probes scores 100, as in Litmus.
        """
        if not self.executed:
            return 0.0
        total = self.assertions_total
        if total == 0:
            return 100.0
        return 100.0 * self.assertions_passed / total

    @property
    def verdict(self) -> str:
        if self.status == "skipped":
            return "skipped"
        if self.executed and self.assertions_passed == self.assertions_total:
            return "pass"
        return "fail"

    @property
    def worst_burn_rate(self) -> float | None:
        rates = [p.burn_rate for p in self.probes if p.burn_rate is not None]
        return max(rates) if rates else None

    @property
    def longest_recovery_s(self) -> float | None:
        if any(not p.recovered for p in self.probes):
            return None
        times = [p.time_to_recover_s for p in self.probes if p.time_to_recover_s is not None]
        return max(times) if times else 0.0

    def to_dict(self) -> dict:
        return {
            "experiment": self.experiment,
            "status": self.status,
            "verdict": self.verdict,
            "weight": self.weight,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window_s": (
                None
                if self.window_start is None or self.window_end is None
                else round(self.window_end - self.window_start, 3)
            ),
            "assertions_passed": self.assertions_passed,
            "assertions_total": self.assertions_total,
            "probe_success_pct": round(self.probe_success_pct, 3),
            "probes": [p.to_dict() for p in self.probes],
        }


def _http_impact(spec: HttpProbeSpec, samples: list[ProbeSample]) -> ProbeImpact:
    total = len(samples)
    failures = sum(1 for s in samples if not s.ok)
    availability = 100.0 * (total - failures) / total if total else 0.0
    ok_ms = [s.latency_ms for s in samples if s.ok]
    ttr, recovered = time_to_recover(samples, recovery_streak("http"))
    return ProbeImpact(
        probe=spec.name,
        kind="http",
        samples=total,
        failures=failures,
        availability_pct=availability,
        slo_availability_pct=spec.success_rate_pct,
        latency_p50_ms=percentile(ok_ms, 0.50) if ok_ms else None,
        latency_p95_ms=percentile(ok_ms, 0.95) if ok_ms else None,
        latency_p99_ms=percentile(ok_ms, 0.99) if ok_ms else None,
        slo_latency_p99_ms=float(spec.latency_p99_ms),
        burn_rate=burn_rate(availability, spec.success_rate_pct) if total else None,
        time_to_recover_s=ttr,
        recovered=recovered,
    )


def _prom_impact(spec: PrometheusProbeSpec, samples: list[ProbeSample]) -> ProbeImpact:
    total = len(samples)
    failures = sum(1 for s in samples if not s.ok)
    availability = 100.0 * (total - failures) / total if total else 0.0
    ttr, recovered = time_to_recover(samples, recovery_streak("prometheus"))
    return ProbeImpact(
        probe=spec.name,
        kind="prometheus",
        samples=total,
        failures=failures,
        availability_pct=availability,
        slo_availability_pct=spec.success_rate_pct,
        burn_rate=burn_rate(availability, spec.success_rate_pct) if total else None,
        time_to_recover_s=ttr,
        recovered=recovered,
    )


def analyze(
    *,
    experiments: Sequence[ExperimentResult],
    specs: Sequence[ExperimentSpec],
    during: Sequence[ProbeWindow],
    http_probe_specs: Sequence[HttpProbeSpec],
    prometheus_probe_specs: Sequence[PrometheusProbeSpec],
) -> list[ExperimentImpact]:
    """One ExperimentImpact per experiment result, in run order."""
    weights = {s.name: s.weight for s in specs}
    http_specs = {p.name: p for p in http_probe_specs}
    prom_specs = {p.name: p for p in prometheus_probe_specs}
    during_windows = [w for w in during if w.window == "during"]
    impacts: list[ExperimentImpact] = []
    for exp in experiments:
        impact = ExperimentImpact(
            experiment=exp.name,
            status=exp.status,
            weight=weights.get(exp.name, 10),
        )
        impacts.append(impact)
        if exp.status == "skipped":
            continue
        start, end = exp.impact_window
        impact.window_start, impact.window_end = start, end
        for window in during_windows:
            samples = [s for s in window.samples if start <= s.t <= end]
            if window.kind == "http" and window.probe in http_specs:
                impact.probes.append(_http_impact(http_specs[window.probe], samples))
            elif window.kind == "prometheus" and window.probe in prom_specs:
                impact.probes.append(_prom_impact(prom_specs[window.probe], samples))
    return impacts


@dataclass
class Recommendation:
    """What to harden after a fault the service did not withstand."""

    experiment: str
    fault: str
    exercises: str
    broke: list[str]
    actions: list[str]
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "experiment": self.experiment,
            "fault": self.fault,
            "exercises": self.exercises,
            "broke": self.broke,
            "actions": self.actions,
            "findings": [f.to_dict() for f in self.findings],
        }


_POD_LOSS = {"pod-kill", "pod-failure", "container-kill"}
# A drain loses pods too, and also tests disruption budgets and spread.
_EXPOSED_BY = {name: _POD_LOSS for name in _POD_LOSS} | {"node-drain": _POD_LOSS | {"node-drain"}}


def _fault_and_selector(spec: ExperimentSpec) -> tuple[Fault | None, dict[str, Any]]:
    """The catalog fault an experiment is, and its Chaos Mesh-shaped pod selector."""
    if spec.engine == "litmus":
        fault = FAULTS.get(LITMUS_EQUIVALENTS.get(spec.experiment or "", ""))
        key, _, value = (spec.app_label or "").partition("=")
        return fault, {"labelSelectors": {key.strip(): value.strip()}} if value else {}
    fault = fault_for(spec.kind or "PodChaos", spec.spec, spec.template)
    return fault, (spec.spec or {}).get("selector") or {}


def recommend(
    impacts: Sequence[ExperimentImpact],
    specs: Sequence[ExperimentSpec],
    discovery: Discovery | None = None,
) -> list[Recommendation]:
    """Hardening steps for each injected fault whose assertions failed.

    Steps come from the fault catalog. When the target manifests were
    scanned, static findings on the workloads the fault hit that the same
    kind of fault exposes are attached: they are the likely cause.
    Experiments that never injected are left out; that is a tooling
    problem, not a resilience one, and the experiments table says why.
    """
    by_name = {s.name: s for s in specs}
    out: list[Recommendation] = []
    for impact in impacts:
        if not impact.executed or impact.verdict != "fail":
            continue
        spec = by_name.get(impact.experiment)
        fault, selector = _fault_and_selector(spec) if spec is not None else (None, {})
        label = fault.name if fault else (spec.kind or spec.experiment or "") if spec else ""
        rec = Recommendation(
            experiment=impact.experiment,
            fault=label,
            exercises=fault.exercises if fault else "",
            broke=[line for p in impact.probes for line in p.failed()],
            actions=list(fault.hardening) if fault else [],
        )
        if fault and discovery and selector:
            hit = {w.ref for w in selected_workloads(selector, discovery.workloads)}
            exposed = _EXPOSED_BY.get(fault.name, {fault.name})
            rec.findings = [
                f for f in discovery.findings if f.workload in hit and f.exposed_by in exposed
            ]
        out.append(rec)
    return out
