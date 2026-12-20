"""Resilience score, 0-100.

The model is the one LitmusChaos and Harness Chaos Engineering use:

    score = sum(weight_i * probe_success_pct_i) / sum(weight_i)

`weight_i` is the experiment's declared importance (0-10, default 10).
`probe_success_pct_i` is the share of that experiment's SLO assertions
that held while its fault was active (see `analysis.ExperimentImpact`).
A fault that was skipped or never injected contributes 0, so a run
cannot raise its score by not running an experiment.

There are no tuning constants. Every point lost traces back to a named
experiment, probe, and assertion in the report.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from chaos_ci_runner.analysis import ExperimentImpact

SCORE_MODEL = "weighted-probe-success/v1"


@dataclass
class ExperimentScore:
    name: str
    weight: int
    probe_success_pct: float
    verdict: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "weight": self.weight,
            "probe_success_pct": round(self.probe_success_pct, 3),
            "verdict": self.verdict,
        }


@dataclass
class ResilienceScore:
    score: float
    model: str = SCORE_MODEL
    experiments: list[ExperimentScore] = field(default_factory=list)

    def points_lost(self) -> list[tuple[str, float]]:
        """Score points each experiment cost, largest first."""
        total_weight = sum(e.weight for e in self.experiments)
        if total_weight == 0:
            return []
        lost = [
            (e.name, e.weight * (100.0 - e.probe_success_pct) / total_weight)
            for e in self.experiments
        ]
        return sorted((item for item in lost if item[1] > 0), key=lambda item: -item[1])

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "score": round(self.score, 2),
            "experiments": [e.to_dict() for e in self.experiments],
        }


def compute(impacts: Sequence[ExperimentImpact]) -> ResilienceScore:
    parts = [
        ExperimentScore(
            name=i.experiment,
            weight=i.weight,
            probe_success_pct=i.probe_success_pct,
            verdict=i.verdict,
        )
        for i in impacts
    ]
    total_weight = sum(p.weight for p in parts)
    score = (
        sum(p.weight * p.probe_success_pct for p in parts) / total_weight if total_weight else 0.0
    )
    return ResilienceScore(score=score, experiments=parts)
