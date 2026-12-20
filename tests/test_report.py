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


FRAGILE = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: api, namespace: shop}
spec:
  replicas: 1
  selector: {matchLabels: {app: api}}
  template:
    metadata: {labels: {app: api}}
    spec:
      containers: [{name: api, image: "python:3.13-alpine"}]
---
apiVersion: v1
kind: Service
metadata: {name: api, namespace: shop}
spec: {selector: {app: api}, ports: [{port: 80}]}
"""


def _failed_run() -> RunReport:
    import yaml

    from chaos_ci_runner.analysis import ExperimentImpact, ProbeImpact, recommend
    from chaos_ci_runner.config import ExperimentSpec
    from chaos_ci_runner.discover import discover

    specs = [
        ExperimentSpec(name="api-pod-evict", template="pod-kill", selector={"app": "api"}),
        ExperimentSpec(name="cpu", template="cpu-stress", selector={"app": "api"}),
        ExperimentSpec(name="never", template="pod-kill", selector={"app": "api"}),
    ]
    for spec in specs:
        spec.expand_template("shop")
    broken = ProbeImpact(
        probe="checkout",
        kind="http",
        samples=40,
        failures=15,
        availability_pct=62.5,
        slo_availability_pct=99.0,
        latency_p99_ms=40.0,
        slo_latency_p99_ms=500.0,
        recovered=True,
        time_to_recover_s=3.0,
    )
    fine = ProbeImpact(
        probe="checkout",
        kind="http",
        samples=40,
        failures=0,
        availability_pct=100.0,
        slo_availability_pct=99.0,
        latency_p99_ms=40.0,
        slo_latency_p99_ms=500.0,
        recovered=True,
        time_to_recover_s=0.0,
    )
    impacts = [
        ExperimentImpact("api-pod-evict", "succeeded", 10, 0, 10, [broken]),
        ExperimentImpact("cpu", "succeeded", 10, 10, 20, [fine]),
        ExperimentImpact("never", "failed", 10, 20, 30, []),
    ]
    rpt = _report(passed=False)
    rpt.experiments.append(
        ExperimentResult(
            "never", "chaos-mesh", 0, 30, "failed", "chaos-mesh stopped before injecting"
        )
    )
    rpt.impacts = impacts
    rpt.static = discover(list(yaml.safe_load_all(FRAGILE)), namespace="shop")
    rpt.recommendations = recommend(impacts, specs, rpt.static)
    return rpt


def test_recommendations_name_what_broke_the_likely_cause_and_the_fix() -> None:
    rpt = _failed_run()
    (rec,) = rpt.recommendations
    assert rec.experiment == "api-pod-evict"
    assert rec.fault == "pod-kill"
    assert rec.broke == ["checkout availability 62.5% (SLO 99%)"]
    assert {f.id for f in rec.findings} == {"CCR001", "CCR002", "CCR009"}
    assert any("2 replicas" in a for a in rec.actions)
    md = render_markdown(rpt)
    assert "### What to harden" in md
    assert "- likely cause, CCR001 on `Deployment/api`" in md
    assert "### Static resilience findings" in md
    assert rpt.to_dict()["recommendations"][0]["findings"][0]["workload"] == "Deployment/api"


TWO_REPLICAS = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: inventory, namespace: shop}
spec:
  replicas: 2
  selector: {matchLabels: {app: inventory}}
  template:
    metadata: {labels: {app: inventory}}
    spec:
      containers:
        - name: inventory
          image: "python:3.13-alpine"
          readinessProbe: {httpGet: {path: /readyz, port: 8080}}
---
apiVersion: v1
kind: Service
metadata: {name: inventory, namespace: shop}
spec: {selector: {app: inventory}, ports: [{port: 8080}]}
"""


def test_node_drain_and_litmus_failures_get_advice_and_causes() -> None:
    import yaml

    from chaos_ci_runner.analysis import ExperimentImpact, ProbeImpact, recommend
    from chaos_ci_runner.config import ExperimentSpec
    from chaos_ci_runner.discover import discover

    drain = ExperimentSpec(name="drain", template="node-drain", selector={"app": "inventory"})
    drain.expand_template("shop")
    delete = ExperimentSpec(
        name="delete", engine="litmus", experiment="pod-delete", app_label="app=inventory"
    )
    broken = ProbeImpact(
        probe="checkout",
        kind="http",
        samples=40,
        failures=10,
        availability_pct=75.0,
        slo_availability_pct=99.0,
        latency_p99_ms=40.0,
        slo_latency_p99_ms=500.0,
        recovered=True,
        time_to_recover_s=3.0,
    )
    impacts = [
        ExperimentImpact("drain", "succeeded", 10, 0, 10, [broken]),
        ExperimentImpact("delete", "succeeded", 10, 10, 20, [broken]),
    ]
    static = discover(list(yaml.safe_load_all(TWO_REPLICAS)), namespace="shop")
    by_name = {r.experiment: r for r in recommend(impacts, [drain, delete], static)}
    assert by_name["drain"].fault == "node-drain"
    assert {f.id for f in by_name["drain"].findings} == {"CCR006", "CCR007", "CCR009"}
    assert any("PodDisruptionBudget" in a for a in by_name["drain"].actions)
    assert by_name["delete"].fault == "pod-kill"
    assert {f.id for f in by_name["delete"].findings} == {"CCR009"}


def test_junit_has_a_case_per_experiment_and_the_gate(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    from chaos_ci_runner.report import write_junit

    path = write_junit(_failed_run(), tmp_path / "junit.xml")
    suite = ET.parse(path).getroot().find("testsuite")
    assert suite is not None
    assert (suite.get("tests"), suite.get("failures"), suite.get("skipped")) == ("4", "3", "0")
    cases = {c.get("name"): c for c in suite.findall("testcase")}
    assert set(cases) == {"api-pod-evict", "cpu", "never", "gate"}
    evict = cases["api-pod-evict"].find("failure")
    assert evict is not None
    assert evict.get("message") == "checkout availability 62.5% (SLO 99%)"
    assert "Run at least 2 replicas" in (evict.text or "")
    assert cases["cpu"].find("failure") is None
    never = cases["never"].find("failure")
    assert never is not None
    assert never.get("message") == "fault not injected: chaos-mesh stopped before injecting"
    assert cases["gate"].find("failure").get("message") == "mock breach"
