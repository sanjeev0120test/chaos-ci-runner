"""Tests for report rendering."""

from __future__ import annotations

import json
import time
from pathlib import Path

from chaos_ci_runner.engines.base import ExperimentResult
from chaos_ci_runner.gate import GateOutcome, ProbeBreach
from chaos_ci_runner.probes import ProbeSample, ProbeWindow
from chaos_ci_runner.report import (
    RunReport,
    cap_markdown,
    md_cell,
    render_markdown,
    write_json,
    write_markdown,
)


def _report(passed: bool = True) -> RunReport:
    now = time.time()
    return RunReport(
        config_path="chaos.yaml",
        cluster_name="ccr-test",
        started_at=now,
        finished_at=now + 30,
        experiments=[
            ExperimentResult(
                name="kill",
                engine="chaos-mesh",
                started_at=now,
                finished_at=now + 10,
                status="succeeded",
            ),
        ],
        probe_windows=[
            ProbeWindow(
                probe="root",
                window="baseline",
                samples=[ProbeSample(ok=True, latency_ms=50, status=200)] * 5,
            ),
        ],
        gate=GateOutcome(
            passed=passed,
            pass_rate_pct=100.0 if passed else 50.0,
            experiments_total=1,
            experiments_succeeded=1 if passed else 0,
            breaches=[]
            if passed
            else [
                ProbeBreach(
                    probe="root",
                    window="during",
                    metric="success_rate_pct",
                    threshold=99.0,
                    actual=80.0,
                )
            ],
            reasons=[] if passed else ["mock breach"],
        ),
    )


def test_markdown_cell_escapes_a_pipe() -> None:
    assert md_cell("a|b") == "a\\|b"


def test_cap_markdown_keeps_a_short_report() -> None:
    assert cap_markdown("ok", limit=10) == "ok"
    clipped = cap_markdown("x" * 100, limit=40)
    assert clipped.endswith("_report truncated_\n")
    assert len(clipped.encode("utf-8")) <= 40


def test_render_markdown_includes_hypothesis_and_tier() -> None:
    rpt = _report(passed=True)
    rpt.hypothesis = "two pods stay Ready"
    rpt.tier = "critical"
    rpt.max_score_drop = 2
    md = render_markdown(rpt)
    assert "two pods stay Ready" in md
    assert "`critical`" in md


def test_render_markdown_pass_includes_pass_verdict() -> None:
    md = render_markdown(_report(passed=True))
    assert "PASS" in md
    assert "kill" in md
    assert "succeeded" in md


def test_render_markdown_fail_includes_breaches_section() -> None:
    md = render_markdown(_report(passed=False))
    assert "FAIL" in md
    assert "Probe breaches" in md
    assert "mock breach" in md


def test_markdown_shows_experiment_impact_and_points_lost() -> None:
    from chaos_ci_runner.analysis import ExperimentImpact, ProbeImpact
    from chaos_ci_runner.score import compute

    impact = ExperimentImpact(
        experiment="kill",
        status="succeeded",
        weight=10,
        window_start=0,
        window_end=12,
        probes=[
            ProbeImpact(
                probe="root",
                kind="http",
                samples=40,
                failures=4,
                availability_pct=90.0,
                slo_availability_pct=99.0,
                latency_p99_ms=80.0,
                slo_latency_p99_ms=500.0,
                burn_rate=10.0,
                time_to_recover_s=None,
                recovered=False,
            )
        ],
    )
    rpt = _report(passed=False)
    rpt.impacts = [impact]
    rpt.score = compute([impact])
    md = render_markdown(rpt)
    assert "### Experiment impact" in md
    assert "| `kill` | fail | 10 | 33.3% | `root` | 90.0 (99) | 80 (500) | 10.0x |" in md
    assert "**not recovered**" in md
    assert "`kill` -66.7" in md
    data = rpt.to_dict()
    assert data["analysis"][0]["probes"][0]["assertions"] == {
        "availability": False,
        "latency_p99": True,
        "recovered": False,
    }
    assert data["score"]["model"] == "weighted-probe-success/v1"


def test_write_json_and_markdown(tmp_path: Path) -> None:
    rpt = _report()
    j = write_json(rpt, tmp_path / "out" / "report.json")
    m = write_markdown(rpt, tmp_path / "out" / "report.md")
    assert j.is_file() and m.is_file()
    data = json.loads(j.read_text(encoding="utf-8"))
    assert data["gate"]["passed"] is True
    assert data["experiments"][0]["name"] == "kill"
