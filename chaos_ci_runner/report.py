"""Render structured runs into JSON and a Markdown PR comment.

The Markdown is tuned for posting on a GitHub PR or as a step summary.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from chaos_ci_runner import __version__
from chaos_ci_runner.analysis import ExperimentImpact, Recommendation
from chaos_ci_runner.discover import Discovery
from chaos_ci_runner.engines.base import ExperimentResult
from chaos_ci_runner.gate import GateOutcome
from chaos_ci_runner.probes import ProbeWindow
from chaos_ci_runner.score import ResilienceScore

REPORT_SCHEMA = 2


@dataclass
class RunReport:
    config_path: str
    cluster_name: str
    started_at: float
    finished_at: float
    experiments: list[ExperimentResult]
    probe_windows: list[ProbeWindow]
    gate: GateOutcome
    score: ResilienceScore | None = None
    commit_sha: str | None = None
    hypothesis: str = ""
    tier: str = "standard"
    max_score_drop: float = 5.0
    impacts: list[ExperimentImpact] = field(default_factory=list)
    recommendations: list[Recommendation] = field(default_factory=list)
    static: Discovery | None = None

    @property
    def duration_s(self) -> float:
        return max(0.0, self.finished_at - self.started_at)

    def to_dict(self) -> dict:
        return {
            "schema": REPORT_SCHEMA,
            "version": __version__,
            "config": self.config_path,
            "cluster": self.cluster_name,
            "commit_sha": self.commit_sha,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": round(self.duration_s, 2),
            "experiments": [
                {
                    "name": e.name,
                    "engine": e.engine,
                    "status": e.status,
                    "duration_s": round(e.duration_s, 2),
                    "message": e.message,
                    "started_at": e.started_at,
                    "injected_at": e.injected_at,
                    "finished_at": e.finished_at,
                    "settled_at": e.settled_at,
                    "recovered": e.recovered,
                }
                for e in self.experiments
            ],
            "probes": [w.to_dict() for w in self.probe_windows],
            "analysis": [i.to_dict() for i in self.impacts],
            "recommendations": [r.to_dict() for r in self.recommendations],
            "static": self.static.to_dict() if self.static else None,
            "gate": self.gate.to_dict(),
            "score": self.score.to_dict() if self.score else None,
            "hypothesis": self.hypothesis,
            "policy": {
                "tier": self.tier,
                "max_score_drop": self.max_score_drop,
            },
        }


def write_json(report: RunReport, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    return p


def write_markdown(report: RunReport, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_markdown(report), encoding="utf-8")
    return p


def md_cell(value: object) -> str:
    """Keep a table cell on one line when a name contains a pipe or newline."""
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def cap_markdown(text: str, limit: int = 65536) -> str:
    """Keep a GitHub step summary and pull-request comment inside a size budget."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    note = "\n\n_report truncated_\n"
    budget = max(0, limit - len(note.encode("utf-8")))
    clipped = raw[:budget].decode("utf-8", errors="ignore")
    return clipped + note


def _fmt_burn(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}x"


def _fmt_ttr(seconds: float | None, recovered: bool) -> str:
    if not recovered or seconds is None:
        return "**not recovered**"
    return f"{seconds:.1f}s"


def _fmt_ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def _impact_lines(impacts: list[ExperimentImpact]) -> list[str]:
    lines = [
        "",
        "### Experiment impact",
        "",
        "Each fault is judged on the samples taken from its start until the service "
        "was healthy again.",
        "",
        "| experiment | verdict | weight | probe success | probe | availability % (SLO) "
        "| p99 ms (SLO) | burn rate | time to recover |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for impact in impacts:
        head = (
            f"| `{md_cell(impact.experiment)}` | {impact.verdict} | {impact.weight} | "
            f"{impact.probe_success_pct:.1f}% "
        )
        if not impact.probes:
            lines.append(head + "| - | - | - | - | - |")
            continue
        for probe in impact.probes:
            if probe.kind == "http":
                latency = f"{_fmt_ms(probe.latency_p99_ms)} ({_fmt_ms(probe.slo_latency_p99_ms)})"
            else:
                latency = "-"
            lines.append(
                head + f"| `{md_cell(probe.probe)}` | {probe.availability_pct:.1f} "
                f"({probe.slo_availability_pct:g}) | {latency} | {_fmt_burn(probe.burn_rate)} | "
                f"{_fmt_ttr(probe.time_to_recover_s, probe.recovered)} |"
            )
    return lines


def _recommendation_lines(recs: list[Recommendation]) -> list[str]:
    lines = ["", "### What to harden"]
    for rec in recs:
        head = f"**`{md_cell(rec.experiment)}`**"
        if rec.fault:
            exercises = f": {rec.exercises}" if rec.exercises else ""
            head += f" (`{md_cell(rec.fault)}`{exercises})"
        lines.extend(["", head, ""])
        if rec.broke:
            lines.append(f"- broke: {'; '.join(rec.broke)}")
        for f in rec.findings:
            lines.append(f"- likely cause, {f.id} on `{md_cell(f.workload)}`: {f.message}")
        for action in rec.actions:
            lines.append(f"- [ ] {action}")
    return lines


def render_junit(report: RunReport) -> str:
    """JUnit XML: one test case per experiment and one for the gate.

    CI systems (GitHub test reporters, GitLab, Jenkins, Azure DevOps) show
    these next to unit tests, so a resilience failure reads like a test
    failure with the broken SLO as the message.
    """
    results = {e.name: e for e in report.experiments}
    suite = ET.Element(
        "testsuite",
        name=f"chaos-ci-runner {report.config_path}",
        timestamp=datetime.fromtimestamp(report.started_at, UTC).isoformat(timespec="seconds"),
        time=f"{report.duration_s:.3f}",
    )
    recs = {r.experiment: r for r in report.recommendations}
    failures = skipped = 0
    for impact in report.impacts:
        result = results.get(impact.experiment)
        case = ET.SubElement(
            suite,
            "testcase",
            classname="chaos.experiment",
            name=impact.experiment,
            time=f"{result.duration_s if result else 0.0:.3f}",
        )
        if impact.verdict == "skipped":
            skipped += 1
            ET.SubElement(case, "skipped", message=result.message if result else "")
        elif impact.verdict == "fail":
            failures += 1
            if not impact.executed:
                message = f"fault not injected: {result.message if result else impact.status}"
                detail = message
            else:
                broke = [line for p in impact.probes for line in p.failed()]
                message = "; ".join(broke)
                rec = recs.get(impact.experiment)
                detail = "\n".join(broke + (["", "harden:", *rec.actions] if rec else []))
            node = ET.SubElement(case, "failure", message=message, type="resilience")
            node.text = detail
    gate = ET.SubElement(suite, "testcase", classname="chaos.gate", name="gate")
    if not report.gate.passed:
        failures += 1
        node = ET.SubElement(
            gate, "failure", message="; ".join(report.gate.reasons) or "gate failed", type="gate"
        )
        node.text = "\n".join(report.gate.reasons)
    suite.set("tests", str(len(report.impacts) + 1))
    suite.set("failures", str(failures))
    suite.set("skipped", str(skipped))
    suite.set("errors", "0")
    root = ET.Element("testsuites")
    root.append(suite)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


def write_junit(report: RunReport, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_junit(report), encoding="utf-8")
    return p


def render_markdown(report: RunReport) -> str:
    g = report.gate
    verdict = "PASS" if g.passed else "FAIL"
    lines: list[str] = []
    score_suffix = f" (resilience score {report.score.score:.1f}/100)" if report.score else ""
    lines.append(f"## chaos-ci-runner: {verdict}{score_suffix}")
    lines.append("")
    lines.append(f"- tier: `{report.tier}` (max score drop {report.max_score_drop:g})")
    if report.hypothesis.strip():
        lines.append(f"- hypothesis: {report.hypothesis.strip()}")
    lines.append(
        f"- experiments: **{g.experiments_succeeded}/{g.experiments_total}** injected "
        f"({g.pass_rate_pct:.1f}% pass rate)"
    )
    lines.append(f"- probe breaches: **{len(g.breaches)}**")
    lines.append(f"- run duration: {report.duration_s:.1f}s")
    if report.score is not None:
        lost = report.score.points_lost()
        if lost:
            detail = ", ".join(f"`{md_cell(name)}` -{pts:.1f}" for name, pts in lost)
            lines.append(f"- score points lost: {detail}")
        lines.append(f"- score model: `{report.score.model}`")
    if g.reasons:
        lines.append("")
        lines.append("**Reasons:**")
        for r in g.reasons:
            lines.append(f"- {r}")

    if report.impacts:
        lines.extend(_impact_lines(report.impacts))

    if report.recommendations:
        lines.extend(_recommendation_lines(report.recommendations))

    if report.static and report.static.findings:
        lines.append("")
        lines.append("### Static resilience findings")
        lines.append("")
        lines.append("| id | severity | workload | finding | exposed by |")
        lines.append("|---|---|---|---|---|")
        for f in report.static.findings:
            lines.append(
                f"| {f.id} | {f.severity} | `{md_cell(f.workload)}` | {md_cell(f.message)} | "
                f"{md_cell(f.exposed_by or '-')} |"
            )

    if g.recovery:
        lines.append("")
        lines.append("### Steady state returned")
        lines.append("")
        lines.append("| probe | metric | baseline | recovery | |")
        lines.append("|---|---|---|---|---|")
        for check in g.recovery:
            mark = "returned" if check.returned else "still off"
            lines.append(
                f"| `{md_cell(check.probe)}` | {md_cell(check.metric)} | {check.baseline:.1f} | "
                f"{check.recovery:.1f} | {mark} |"
            )

    if report.experiments:
        lines.append("")
        lines.append("### Experiments")
        lines.append("")
        lines.append("| name | engine | status | duration | note |")
        lines.append("|---|---|---|---|---|")
        for e in report.experiments:
            lines.append(
                f"| `{md_cell(e.name)}` | {md_cell(e.engine)} | {md_cell(e.status)} | "
                f"{e.duration_s:.1f}s | {md_cell(e.message[:160])} |"
            )

    http_windows = [w for w in report.probe_windows if w.kind == "http"]
    prom_windows = [w for w in report.probe_windows if w.kind == "prometheus"]

    if http_windows:
        lines.append("")
        lines.append("### HTTP probes")
        lines.append("")
        lines.append("| probe | window | success% | p50 (ms) | p95 (ms) | p99 (ms) | samples |")
        lines.append("|---|---|---|---|---|---|---|")
        for w in http_windows:
            lines.append(
                f"| `{md_cell(w.probe)}` | {w.window} | {w.success_rate_pct:.1f} | "
                f"{w.latency_p50_ms:.1f} | {w.latency_p95_ms:.1f} | {w.latency_p99_ms:.1f} | "
                f"{w.total} |"
            )

    if prom_windows:
        lines.append("")
        lines.append("### Prometheus probes")
        lines.append("")
        lines.append("| probe | window | success% | min | avg | max | samples |")
        lines.append("|---|---|---|---|---|---|---|")
        for w in prom_windows:
            lines.append(
                f"| `{md_cell(w.probe)}` | {w.window} | {w.success_rate_pct:.1f} | "
                f"{w.value_min:g} | {w.value_avg:g} | {w.value_max:g} | {w.total} |"
            )

    if g.breaches:
        lines.append("")
        lines.append("### Probe breaches")
        lines.append("")
        lines.append("| probe | window | metric | threshold | actual |")
        lines.append("|---|---|---|---|---|")
        for b in g.breaches:
            lines.append(
                f"| `{md_cell(b.probe)}` | {md_cell(b.window)} | {md_cell(b.metric)} | "
                f"{b.threshold:g} | {b.actual:g} |"
            )

    lines.append("")
    lines.append(f"_chaos-ci-runner v{__version__}_")
    return cap_markdown("\n".join(lines) + "\n")
