"""Diff a run's resilience score against a previous report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Status = Literal["ok", "regression", "missing_current", "baseline_unscored", "model_changed"]

# Reports written before the score carried a model name used this formula.
LEGACY_SCORE_MODEL = "composite-60-25-15"


@dataclass
class ScoreDiff:
    status: Status
    current: float | None
    baseline: float | None
    drop: float | None
    max_drop: float
    changes: list[str]
    current_model: str = ""
    baseline_model: str = ""

    @property
    def exit_code(self) -> int:
        if self.status == "regression":
            return 1
        if self.status == "missing_current":
            return 2
        return 0


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def explain_changes(current: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Name the experiments and probes that moved between two reports.

    The score is still the gate. These lines are what a reviewer reads
    instead of diffing two JSON artifacts by hand.
    """
    lines: list[str] = []
    current_experiments = {item.get("name"): item for item in current.get("experiments") or []}
    baseline_experiments = {item.get("name"): item for item in baseline.get("experiments") or []}
    for name in sorted(set(current_experiments) | set(baseline_experiments), key=lambda n: str(n)):
        cur = current_experiments.get(name)
        base = baseline_experiments.get(name)
        if cur is None and base is not None:
            lines.append(f"experiment `{name}` removed (was {base.get('status')})")
        elif base is None and cur is not None:
            lines.append(f"experiment `{name}` added ({cur.get('status')})")
        elif cur is not None and base is not None and cur.get("status") != base.get("status"):
            lines.append(f"experiment `{name}` {base.get('status')} -> {cur.get('status')}")

    def _probes(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for probe in report.get("probes") or []:
            found[(str(probe.get("probe")), str(probe.get("window")))] = probe
        return found

    current_probes = _probes(current)
    baseline_probes = _probes(baseline)
    for key in sorted(set(current_probes) | set(baseline_probes)):
        cur = current_probes.get(key)
        base = baseline_probes.get(key)
        label = f"{key[0]}:{key[1]}"
        if cur is None or base is None:
            continue
        cur_rate = _as_float(cur.get("success_rate_pct"))
        base_rate = _as_float(base.get("success_rate_pct"))
        if cur_rate is not None and base_rate is not None and base_rate - cur_rate >= 5:
            lines.append(f"probe `{label}` success {base_rate:.1f}% -> {cur_rate:.1f}%")
        cur_p99 = _as_float(cur.get("latency_p99_ms"))
        base_p99 = _as_float(base.get("latency_p99_ms"))
        if (
            cur_p99 is not None
            and base_p99 is not None
            and cur_p99 - base_p99 >= 50
            and (base_p99 <= 0 or cur_p99 >= base_p99 * 1.2)
        ):
            lines.append(f"probe `{label}` p99 {base_p99:.0f}ms -> {cur_p99:.0f}ms")

    def _scored(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
        block = report.get("score") or {}
        return {str(e.get("name")): e for e in block.get("experiments") or []}

    current_scored = _scored(current)
    baseline_scored = _scored(baseline)
    for name in sorted(set(current_scored) & set(baseline_scored)):
        cur_pct = _as_float(current_scored[name].get("probe_success_pct"))
        base_pct = _as_float(baseline_scored[name].get("probe_success_pct"))
        if cur_pct is not None and base_pct is not None and abs(cur_pct - base_pct) >= 0.5:
            lines.append(f"experiment `{name}` probe success {base_pct:.1f}% -> {cur_pct:.1f}%")

    def _recovery(report: dict[str, Any]) -> dict[tuple[str, str], float | None]:
        found: dict[tuple[str, str], float | None] = {}
        for impact in report.get("analysis") or []:
            for probe in impact.get("probes") or []:
                key = (str(impact.get("experiment")), str(probe.get("probe")))
                found[key] = _as_float(probe.get("time_to_recover_s"))
        return found

    current_ttr = _recovery(current)
    baseline_ttr = _recovery(baseline)
    for key in sorted(set(current_ttr) & set(baseline_ttr)):
        cur_ttr, base_ttr = current_ttr[key], baseline_ttr[key]
        label = f"`{key[0]}` probe `{key[1]}`"
        if cur_ttr is None and base_ttr is not None:
            lines.append(f"experiment {label} no longer recovers (was {base_ttr:.1f}s)")
        elif (
            cur_ttr is not None
            and base_ttr is not None
            and cur_ttr - base_ttr >= 2
            and cur_ttr >= base_ttr * 1.5
        ):
            lines.append(f"experiment {label} time to recover {base_ttr:.1f}s -> {cur_ttr:.1f}s")
    return lines


def compare_reports(
    current: dict[str, Any],
    baseline: dict[str, Any],
    *,
    max_drop: float,
) -> ScoreDiff:
    """Return how far `current` fell below `baseline`.

    A missing current score is an error. A baseline from before scores
    existed is accepted so the first scored run is not a false regression.
    Scores from different models are not comparable, so a model change is
    accepted the same way.
    """
    cur_block = current.get("score") or {}
    base_block = baseline.get("score") or {}
    cur_score = _as_float(cur_block.get("score"))
    base_score = _as_float(base_block.get("score"))
    cur_model = str(cur_block.get("model") or LEGACY_SCORE_MODEL)
    base_model = str(base_block.get("model") or LEGACY_SCORE_MODEL)
    changes = explain_changes(current, baseline)

    def diff(status: Status, drop: float | None = None) -> ScoreDiff:
        return ScoreDiff(
            status=status,
            current=cur_score,
            baseline=base_score,
            drop=drop,
            max_drop=max_drop,
            changes=changes,
            current_model=cur_model,
            baseline_model=base_model,
        )

    if cur_score is None:
        return diff("missing_current")
    if base_score is None:
        return diff("baseline_unscored")
    if cur_model != base_model:
        return diff("model_changed")
    drop = base_score - cur_score
    return diff("regression" if drop > max_drop else "ok", drop)
