"""chaos-ci-runner CLI entry point.

Subcommands:

    chaos-ci-runner version
    chaos-ci-runner doctor
    chaos-ci-runner validate   --config chaos.yaml
    chaos-ci-runner run        --config chaos.yaml --report-dir reports/
    chaos-ci-runner regression --current reports/report.json \\
                               --baseline baseline/report.json \\
                               --max-drop 5

`run` is the full pipeline: cluster up -> apply target -> baseline probes
-> experiments (with parallel during-probes) -> recovery probes -> gate
-> resilience score -> report -> cluster down. Exit code is 0 on gate
pass, 1 on gate fail, 2 on infrastructure error.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated

import typer
import yaml
from rich.console import Console

from chaos_ci_runner import __version__
from chaos_ci_runner import discover as disc
from chaos_ci_runner.analysis import analyze, recommend
from chaos_ci_runner.catalog import CHAOS_MESH_KINDS
from chaos_ci_runner.cluster import Cluster, down, up
from chaos_ci_runner.config import (
    ChaosConfig,
    ExperimentSpec,
    load_config,
    namespace_mismatches,
    resolve_manifest,
)
from chaos_ci_runner.engines import ChaosMeshEngine, KubernetesEngine, LitmusEngine
from chaos_ci_runner.engines.base import (
    ChaosEngine,
    ExperimentResult,
    kubectl_apply,
    wait_for_deployment_ready,
)
from chaos_ci_runner.engines.chaos_mesh import chaos_mesh_manifest
from chaos_ci_runner.engines.litmus import LITMUS_NAMESPACE, litmus_engine_manifest
from chaos_ci_runner.gate import during_steady_state_lost, evaluate, steady_state_violation
from chaos_ci_runner.observability import PrometheusInstaller
from chaos_ci_runner.probes import (
    BackgroundProbe,
    BackgroundPrometheusProbe,
    ProbeWindow,
    run_window,
    wait_for_recovery,
    wait_until_answering,
)
from chaos_ci_runner.regression import compare_reports
from chaos_ci_runner.report import (
    RunReport,
    render_markdown,
    write_json,
    write_junit,
    write_markdown,
)
from chaos_ci_runner.score import compute as compute_score
from chaos_ci_runner.shell import CommandError, ToolMissingError
from chaos_ci_runner.shell import run as shell_run

app = typer.Typer(
    add_completion=False,
    help="CI-only chaos engineering with Chaos Mesh and LitmusChaos.",
)
console = Console(soft_wrap=True)


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.INFO)


@app.command()
def version() -> None:
    """Print the chaos-ci-runner version and exit."""
    typer.echo(__version__)


@app.command()
def validate(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to chaos.yaml")],
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Validate a chaos.yaml file and print the normalized view."""
    _setup_logging(verbose)
    try:
        cfg = load_config(config)
    except Exception as e:
        console.print(f"[red]invalid config:[/red] {e}")
        raise typer.Exit(code=2) from None
    manifest_path = resolve_manifest(config, cfg.target.manifest)
    if manifest_path.exists():
        try:
            objects = disc.load_manifests(manifest_path)
        except (ToolMissingError, CommandError) as e:
            console.print(f"[yellow]skipped the manifest namespace check:[/yellow] {e}")
            objects = []
        mismatches = namespace_mismatches(objects, cfg.target.namespace)
        if mismatches:
            for mismatch in mismatches:
                console.print(f"[red]invalid config:[/red] {mismatch}")
            raise typer.Exit(code=2)
    console.print(f"[green]ok:[/green] {config}")
    console.print_json(data=cfg.model_dump(mode="json"))


@app.command()
def plan(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to chaos.yaml")],
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Print the experiment manifests a run would apply. Does not touch a cluster."""
    _setup_logging(verbose)
    try:
        cfg = load_config(config)
    except Exception as e:
        console.print(f"[red]invalid config:[/red] {e}")
        raise typer.Exit(code=2) from None
    manifest_path = resolve_manifest(config, cfg.target.manifest)
    if not manifest_path.exists():
        console.print(f"[red]target manifest not found:[/red] {manifest_path}")
        raise typer.Exit(code=2)
    docs: list[dict] = []
    for exp in cfg.experiments:
        if exp.engine == "chaos-mesh":
            docs.append(chaos_mesh_manifest(exp))
        elif exp.engine == "litmus":
            docs.append(litmus_engine_manifest(exp, namespace=cfg.target.namespace))
        else:
            docs.append(
                {"engine": exp.engine, "name": exp.name, "kind": exp.kind, "spec": exp.spec}
            )
    console.print(f"[green]plan:[/green] {len(docs)} experiment(s), target {manifest_path}")
    typer.echo(yaml.safe_dump_all(docs, sort_keys=False))


@app.command()
def schema() -> None:
    """Print the JSON Schema for chaos.yaml."""
    typer.echo(json.dumps(ChaosConfig.model_json_schema(), indent=2))


@app.command()
def discover(
    manifest: Annotated[
        Path,
        typer.Option("--manifest", "-m", help="Manifest file, directory, or kustomization"),
    ],
    namespace: Annotated[
        str, typer.Option("--namespace", "-n", help="Namespace for objects without one")
    ] = "default",
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Write a starter chaos.yaml here")
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite --out")] = False,
    fmt: Annotated[str, typer.Option("--format", "-f", help="text or json")] = "text",
    fail_on: Annotated[
        str,
        typer.Option("--fail-on", help="Exit 1 at this finding severity: none, low, medium, high"),
    ] = "none",
) -> None:
    """Find resilience risks in manifests and propose experiments for them."""
    if fail_on not in ("none", *disc.SEVERITY_RANK):
        console.print(f"[red]unknown --fail-on:[/red] {fail_on}")
        raise typer.Exit(code=2)
    if not manifest.exists():
        console.print(f"[red]manifest not found:[/red] {manifest}")
        raise typer.Exit(code=2)
    try:
        objects = disc.load_manifests(manifest)
    except (ToolMissingError, CommandError, OSError, yaml.YAMLError) as e:
        console.print(f"[red]cannot read manifests:[/red] {e}")
        raise typer.Exit(code=2) from None
    result = disc.discover(objects, namespace=namespace)

    if fmt == "json":
        typer.echo(json.dumps(result.to_dict(), indent=2))
    else:
        console.print(
            f"[bold]discover:[/bold] {len(result.workloads)} workload(s), "
            f"{len(result.services)} service(s), {len(result.dependencies)} dependency edge(s)"
        )
        for dep in result.dependencies:
            target = dep.target.ref if dep.target else "?"
            console.print(f"  {dep.caller} -> service/{dep.service} ({target}, port {dep.port})")
        colors = {"high": "red", "medium": "yellow", "low": "cyan"}
        for f in result.findings:
            c = colors[f.severity]
            exposed = f" [dim](exposed by {f.exposed_by})[/dim]" if f.exposed_by else ""
            console.print(f"  [{c}]{f.severity:6}[/{c}] {f.id} {f.workload}: {f.message}{exposed}")
            console.print(f"         fix: {f.fix}")
        if not result.findings:
            console.print("  [green]no findings[/green]")

    if out is not None:
        if out.exists() and not force:
            console.print(f"[red]{out} exists; pass --force to overwrite[/red]")
            raise typer.Exit(code=2)
        rel = Path(os.path.relpath(manifest.resolve(), out.resolve().parent)).as_posix()
        starter = disc.starter_config(result, manifest=rel, namespace=namespace)
        if not starter["experiments"]:
            console.print("[red]no Deployment or StatefulSet found; nothing to experiment on[/red]")
            raise typer.Exit(code=2)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            disc.STARTER_HEADER + yaml.safe_dump(starter, sort_keys=False),
            encoding="utf-8",
        )
        load_config(out)
        console.print(
            f"[green]wrote {out}[/green] with {len(starter['experiments'])} experiment(s)"
        )

    worst = result.worst()
    if (
        fail_on != "none"
        and worst is not None
        and disc.SEVERITY_RANK[worst] >= disc.SEVERITY_RANK[fail_on]
    ):
        raise typer.Exit(code=1)


@app.command()
def catalog(
    fmt: Annotated[str, typer.Option("--format", "-f", help="text, markdown, or json")] = "text",
) -> None:
    """List the fault templates usable as `template:` in chaos.yaml."""
    from chaos_ci_runner.catalog import catalog_json, catalog_markdown, catalog_text

    if fmt == "json":
        typer.echo(json.dumps(catalog_json(), indent=2))
    elif fmt == "markdown":
        typer.echo(catalog_markdown(), nl=False)
    elif fmt == "text":
        typer.echo(catalog_text())
    else:
        console.print(f"[red]unknown format:[/red] {fmt}")
        raise typer.Exit(code=2)


@app.command()
def doctor(
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Check that the runner has every tool it needs to spin up a cluster.

    Useful as a CI preflight step or when integrating chaos-ci-runner into
    a new pipeline. Exits 0 only when all required tools are present.
    """
    _setup_logging(verbose)
    required = [
        ("docker", "docker", ["docker", "version", "--format", "{{.Client.Version}}"]),
        ("docker-daemon", "docker", ["docker", "info", "--format", "{{.ServerVersion}}"]),
        ("kubectl", "kubectl", ["kubectl", "version", "--client=true", "-o", "json"]),
        ("helm", "helm", ["helm", "version", "--short"]),
        ("k3d", "k3d", ["k3d", "version"]),
    ]
    import shutil

    rows: list[tuple[str, str, str]] = []
    missing = 0
    for label, tool, args in required:
        if shutil.which(tool) is None:
            rows.append((label, "missing", "not on PATH"))
            missing += 1
            continue
        try:
            res = shell_run(args, check=False, timeout=10)
            ok = res.returncode == 0
            line = (res.stdout or res.stderr).strip().splitlines()[:1]
            rows.append((label, "ok" if ok else "fail", line[0] if line else ""))
            if not ok:
                missing += 1
        except CommandError as e:
            # Timeouts raise CommandError even with check=False. Treat them as
            # unhealthy tools so doctor exits 2 instead of crashing with 1.
            rows.append((label, "fail", str(e)[:60]))
            missing += 1
        except (ToolMissingError, FileNotFoundError, OSError) as e:
            rows.append((label, "missing", str(e)[:60]))
            missing += 1

    width = max(len(r[0]) for r in rows)
    for tool, status, detail in rows:
        color = {"ok": "green", "fail": "red", "missing": "red"}[status]
        console.print(f"  [{color}]{status:7}[/{color}]  {tool:<{width}}  {detail}")
    if missing:
        console.print(f"[red]doctor: {missing} tool(s) missing or unhealthy.[/red]")
        raise typer.Exit(code=2)
    console.print("[green]doctor: all required tools present.[/green]")


@app.command()
def run(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to chaos.yaml")],
    report_dir: Annotated[
        Path, typer.Option("--report-dir", "-o", help="Directory to write report.{json,md}")
    ] = Path("reports"),
    keep_cluster: Annotated[
        bool, typer.Option("--keep-cluster", help="Don't tear down the k3d cluster on exit")
    ] = False,
    cluster_name: Annotated[
        str | None, typer.Option("--cluster-name", help="Override k3d cluster name")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Run the full chaos pipeline against the cluster declared in chaos.yaml."""
    _setup_logging(verbose)
    log = logging.getLogger("chaos_ci_runner")

    try:
        cfg = load_config(config)
    except Exception as e:
        console.print(f"[red]invalid config:[/red] {e}")
        raise typer.Exit(code=2) from None

    started_at = time.time()
    cluster: Cluster | None = None
    static = _static_scan(config, cfg)
    try:
        port_mappings = list(cfg.cluster.port_mappings)
        prom_installer: PrometheusInstaller | None = None
        if cfg.observability.prometheus:
            prom_installer = PrometheusInstaller(node_port=cfg.observability.prometheus_node_port)
            if prom_installer.required_port_mapping not in port_mappings:
                port_mappings.append(prom_installer.required_port_mapping)

        cluster = up(
            name=cluster_name,
            image=cfg.cluster.image,
            wait_timeout_s=cfg.cluster.wait_timeout_s,
            port_mappings=port_mappings,
            agents=cfg.cluster.agents,
        )
        engines = _build_engines(cfg)
        _prepare(cluster, cfg, config, engines, prom_installer)

        prom_url = prom_installer.base_url if prom_installer is not None else ""
        http_specs = cfg.steady_state.http_probes
        prom_specs = cfg.steady_state.prometheus_probes

        waited, answering = wait_until_answering(
            http_specs, prom_specs, prom_url=prom_url, timeout_s=cfg.target.ready_timeout_s
        )
        if answering:
            log.info("probes answering after %.1fs", waited)
        else:
            log.warning("probes still unhealthy after %.1fs; measuring baseline anyway", waited)

        log.info("running baseline probes")
        probe_windows: list[ProbeWindow] = run_window(
            http_specs, prom_specs, prom_url=prom_url, window="baseline"
        )
        precondition = ""
        if cfg.gate.require_baseline_steady_state:
            precondition = (
                steady_state_violation(
                    http_probe_specs=http_specs,
                    prometheus_probe_specs=prom_specs,
                    windows=probe_windows,
                )
                or ""
            )
        if precondition:
            reason = f"steady state not established before chaos: {precondition}"
            log.warning("not injecting faults; %s", reason)
            results = [_skipped(exp, reason) for exp in cfg.experiments]
        else:
            during, results = _run_experiments(cluster, cfg, engines, prom_url)
            probe_windows.extend(during)
            log.info("running recovery probes")
            probe_windows.extend(
                run_window(http_specs, prom_specs, prom_url=prom_url, window="recovery")
            )

        impacts = analyze(
            experiments=results,
            specs=cfg.experiments,
            during=probe_windows,
            http_probe_specs=http_specs,
            prometheus_probe_specs=prom_specs,
        )
        score = compute_score(impacts)
        outcome = evaluate(
            gate=cfg.gate,
            experiments=results,
            http_probe_specs=http_specs,
            prometheus_probe_specs=prom_specs,
            windows=probe_windows,
            impacts=impacts,
            score=score,
        )
        report = RunReport(
            config_path=str(config),
            cluster_name=cluster.name,
            started_at=started_at,
            finished_at=time.time(),
            experiments=results,
            probe_windows=probe_windows,
            gate=outcome,
            score=score,
            commit_sha=os.environ.get("GITHUB_SHA"),
            hypothesis=cfg.steady_state.hypothesis,
            tier=cfg.gate.tier,
            max_score_drop=float(cfg.gate.max_score_drop or 0),
            impacts=impacts,
            recommendations=recommend(impacts, cfg.experiments, static),
            static=static,
        )
        json_path = write_json(report, report_dir / "report.json")
        md_path = write_markdown(report, report_dir / "report.md")
        write_junit(report, report_dir / "junit.xml")
        log.info("wrote %s, %s and junit.xml (score=%.1f)", json_path, md_path, score.score)

        _emit_step_summary(report)
        _print_summary(report)

        if not outcome.passed:
            _dump_diagnostics(cluster, report_dir / "diagnostics")

        raise typer.Exit(code=0 if outcome.passed else 1)

    except typer.Exit:
        raise
    except (ToolMissingError, CommandError) as e:
        if cluster is not None:
            _dump_diagnostics(cluster, report_dir / "diagnostics")
        console.print(f"[red]infrastructure error:[/red] {e}")
        raise typer.Exit(code=2) from None
    except Exception as e:
        if cluster is not None:
            _dump_diagnostics(cluster, report_dir / "diagnostics")
        log.exception("unexpected error during run")
        console.print(f"[red]unexpected error:[/red] {e}")
        raise typer.Exit(code=2) from None
    finally:
        if cluster and not keep_cluster:
            down(cluster)


def _skipped(exp: ExperimentSpec, reason: str) -> ExperimentResult:
    now = time.time()
    return ExperimentResult(
        name=exp.name,
        engine=exp.engine,
        started_at=now,
        finished_at=now,
        status="skipped",
        message=reason,
    )


def _run_experiments(
    cluster: Cluster,
    cfg: ChaosConfig,
    engines: dict[str, ChaosEngine],
    prom_url: str,
) -> tuple[list[ProbeWindow], list[ExperimentResult]]:
    """Run experiments in order while the during-window probes sample.

    After each fault is removed, wait for every probe to be healthy again
    (bounded by `gate.recovery_timeout_s`) before the next one starts.
    """
    log = logging.getLogger("chaos_ci_runner")
    http_specs = cfg.steady_state.http_probes
    prom_specs = cfg.steady_state.prometheus_probes
    live: list[BackgroundProbe | BackgroundPrometheusProbe] = [
        BackgroundProbe(spec, window="during") for spec in http_specs
    ]
    live += [
        BackgroundPrometheusProbe(pspec, base_url=prom_url, window="during") for pspec in prom_specs
    ]
    for probe in live:
        probe.start()

    results: list[ExperimentResult] = []
    halt_reason = ""
    try:
        for exp in cfg.experiments:
            if cfg.gate.halt_when_steady_state_lost and not halt_reason:
                halt_reason = (
                    during_steady_state_lost(
                        http_probe_specs=http_specs,
                        prometheus_probe_specs=prom_specs,
                        windows=[p.peek() for p in live],
                    )
                    or ""
                )
                if halt_reason:
                    log.warning("halting remaining experiments: %s", halt_reason)
            if halt_reason:
                results.append(_skipped(exp, halt_reason))
                continue
            log.info("running experiment '%s' via %s", exp.name, exp.engine)
            result = engines[exp.engine].run_experiment(cluster, exp)
            result.settled_at, result.recovered = wait_for_recovery(
                live,
                since=result.finished_at,
                timeout_s=cfg.gate.recovery_timeout_s,
            )
            log.info(
                "experiment '%s' %s; %s %.1fs after the fault was removed",
                exp.name,
                result.status,
                "recovered" if result.recovered else "still unhealthy",
                result.settled_at - result.finished_at,
            )
            results.append(result)
    finally:
        windows = [probe.stop() for probe in live]
    return windows, results


def _static_scan(config_path: Path, cfg: ChaosConfig) -> disc.Discovery | None:
    """Static resilience findings for the target, to explain failed experiments."""
    try:
        objects = disc.load_manifests(resolve_manifest(config_path, cfg.target.manifest))
    except (ToolMissingError, CommandError, OSError, yaml.YAMLError) as e:
        logging.getLogger("chaos_ci_runner").warning("static scan skipped: %s", e)
        return None
    return disc.discover(objects, namespace=cfg.target.namespace)


def _prepare(
    cluster: Cluster,
    cfg: ChaosConfig,
    config_path: Path,
    engines: dict[str, ChaosEngine],
    prom_installer: PrometheusInstaller | None,
) -> None:
    """Install the engines and Prometheus and roll out the target concurrently.

    They do not depend on each other, and each is mostly waiting on image
    pulls and rollouts.
    """

    def install_engines() -> None:
        for eng in engines.values():
            eng.install(cluster)

    def deploy_target() -> None:
        _apply_target(cluster, cfg, config_path)
        wait_for_deployment_ready(
            cluster, namespace=cfg.target.namespace, timeout_s=cfg.target.ready_timeout_s
        )

    tasks = [install_engines, deploy_target]
    if prom_installer is not None:
        tasks.append(lambda: prom_installer.install(cluster))
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(task) for task in tasks]
    for future in futures:
        future.result()
    logging.getLogger("chaos_ci_runner").info("cluster prepared in %.1fs", time.time() - t0)


def _build_engines(cfg: ChaosConfig) -> dict[str, ChaosEngine]:
    needed = {exp.engine for exp in cfg.experiments}
    engines: dict[str, ChaosEngine] = {}
    if "chaos-mesh" in needed:
        dns = any(exp.kind == "DNSChaos" for exp in cfg.experiments)
        engines["chaos-mesh"] = ChaosMeshEngine(dns_server=dns)
    if "litmus" in needed:
        engines["litmus"] = LitmusEngine(namespace=cfg.target.namespace)
    if "kubernetes" in needed:
        engines["kubernetes"] = KubernetesEngine(namespace=cfg.target.namespace)
    return engines


def _apply_target(cluster: Cluster, cfg: ChaosConfig, config_path: Path) -> None:
    manifest_path = resolve_manifest(config_path, cfg.target.manifest)
    if disc.is_kustomization(manifest_path):
        shell_run(["kubectl", "apply", "-k", str(manifest_path)], env=cluster.env, timeout=120)
    elif manifest_path.is_dir():
        shell_run(["kubectl", "apply", "-f", str(manifest_path)], env=cluster.env, timeout=120)
    elif manifest_path.is_file():
        kubectl_apply(cluster, manifest_path.read_text(encoding="utf-8"))
    else:
        raise FileNotFoundError(f"target manifest not found: {manifest_path}")


def _dump_diagnostics(cluster: Cluster, out_dir: Path) -> None:
    """On gate failure, write cluster state to disk so CI artifacts include it."""
    out_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("chaos_ci_runner")
    targets: list[tuple[str, list[str]]] = [
        ("get-all-namespaces.txt", ["kubectl", "get", "ns"]),
        ("get-pods-all.txt", ["kubectl", "get", "pods", "-A", "-o", "wide"]),
        ("describe-pods-chaos-mesh.txt", ["kubectl", "describe", "pods", "-n", "chaos-mesh"]),
        ("describe-pods-litmus.txt", ["kubectl", "describe", "pods", "-n", LITMUS_NAMESPACE]),
        (
            "logs-chaos-controller.txt",
            [
                "kubectl",
                "logs",
                "-n",
                "chaos-mesh",
                "-l",
                "app.kubernetes.io/component=chaos-controller-manager",
                "--tail=200",
                "--all-containers=true",
            ],
        ),
        (
            "logs-chaos-daemon.txt",
            [
                "kubectl",
                "logs",
                "-n",
                "chaos-mesh",
                "-l",
                "app.kubernetes.io/component=chaos-daemon",
                "--tail=200",
                "--all-containers=true",
            ],
        ),
        (
            "get-chaos.txt",
            [
                "kubectl",
                "get",
                ",".join(sorted(k.lower() for k in CHAOS_MESH_KINDS)),
                "-A",
                "-o",
                "yaml",
            ],
        ),
        ("events.txt", ["kubectl", "get", "events", "-A", "--sort-by=.lastTimestamp"]),
        (
            "get-litmus.txt",
            ["kubectl", "get", "chaosengines,chaosresults", "-n", LITMUS_NAMESPACE, "-o", "yaml"],
        ),
        (
            "logs-litmus-experiments.txt",
            [
                "kubectl",
                "logs",
                "-n",
                LITMUS_NAMESPACE,
                "-l",
                "job-name",
                "--prefix",
                "--tail=200",
                "--all-containers=true",
            ],
        ),
    ]
    for filename, args in targets:
        try:
            res = shell_run(args, env=cluster.env, check=False, timeout=30)
            (out_dir / filename).write_text(
                f"$ {' '.join(args)}\n--- stdout ---\n{res.stdout}\n--- stderr ---\n{res.stderr}\n",
                encoding="utf-8",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("diagnostic dump failed for %s: %s", filename, e)


def _emit_step_summary(report: RunReport) -> None:
    """If running in GitHub Actions, append the markdown report to the step summary."""
    import os

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(render_markdown(report))
    except OSError:
        pass


def _print_summary(report: RunReport) -> None:
    g = report.gate
    color = "green" if g.passed else "red"
    verdict = "PASS" if g.passed else "FAIL"
    console.print(f"[{color}]chaos-ci-runner: {verdict}[/{color}]")
    score = f"{report.score.score:.1f}" if report.score else "n/a"
    console.print(
        f"  faults injected and removed: {g.experiments_succeeded}/{g.experiments_total}  "
        f"probe breaches: {len(g.breaches)}  "
        f"resilience score: {score}  duration: {report.duration_s:.1f}s"
    )
    for impact in report.impacts:
        console.print(
            f"  - {impact.experiment}: {impact.verdict} "
            f"({impact.assertions_passed}/{impact.assertions_total} assertions, "
            f"{impact.probe_success_pct:.1f}%)"
        )
    if g.reasons:
        for r in g.reasons:
            console.print(f"  - {r}")
    if not sys.stdout.isatty():
        console.print(json.dumps(report.to_dict(), separators=(",", ":")))


@app.command()
def regression(
    current: Annotated[Path, typer.Option("--current", help="Current run's report.json")] = Path(
        "reports/report.json"
    ),
    baseline: Annotated[
        Path, typer.Option("--baseline", help="Previous run's report.json to diff against")
    ] = Path("baseline/report.json"),
    max_drop: Annotated[
        float | None,
        typer.Option(
            "--max-drop",
            help="Max acceptable score drop (points). Overrides the value in --config.",
        ),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="chaos.yaml whose gate.max_score_drop / tier sets the tolerance.",
        ),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Compare current run's resilience score to a baseline; flag regressions."""
    _setup_logging(verbose)
    if max_drop is None and config is not None:
        try:
            max_drop = load_config(config).gate.max_score_drop
        except Exception as e:
            console.print(f"[red]invalid config:[/red] {e}")
            raise typer.Exit(code=2) from None
    if max_drop is None:
        max_drop = 5.0
    if not current.is_file():
        console.print(f"[red]current report not found: {current}[/red]")
        raise typer.Exit(code=2)
    if not baseline.is_file():
        console.print(f"[yellow]baseline missing ({baseline}); accepting as first run.[/yellow]")
        raise typer.Exit(code=0)

    cur_data = json.loads(current.read_text(encoding="utf-8"))
    base_data = json.loads(baseline.read_text(encoding="utf-8"))
    diff = compare_reports(cur_data, base_data, max_drop=max_drop)
    if diff.status == "missing_current":
        console.print(
            "[red]current report does not contain a score; was --report-dir generated by v3+?[/red]"
        )
        raise typer.Exit(code=diff.exit_code)
    if diff.status == "baseline_unscored":
        console.print(
            f"[yellow]baseline {baseline} has no score (pre-v3 report); "
            f"accepting current score {diff.current:.1f}.[/yellow]"
        )
        raise typer.Exit(code=diff.exit_code)
    if diff.status == "model_changed":
        console.print(
            f"[yellow]baseline score model `{diff.baseline_model}` differs from "
            f"`{diff.current_model}`; scores are not comparable. Accepting current score "
            f"{diff.current:.1f} as the new baseline.[/yellow]"
        )
        for change in diff.changes:
            console.print(f"  - {change}")
        raise typer.Exit(code=diff.exit_code)

    cur_sha = cur_data.get("commit_sha") or "current"
    base_sha = base_data.get("commit_sha") or "baseline"
    cur_label = cur_sha[:7] if cur_sha != "current" else cur_sha
    base_label = base_sha[:7] if base_sha != "baseline" else base_sha
    msg = (
        f"score {cur_label}={diff.current:.1f}  vs  {base_label}={diff.baseline:.1f}  "
        f"drop={diff.drop:+.1f}"
    )
    for change in diff.changes:
        console.print(f"  - {change}")
    if diff.status == "regression":
        console.print(f"[red]REGRESSION:[/red] {msg} (max-drop {max_drop:+.1f})")
        raise typer.Exit(code=diff.exit_code)
    console.print(f"[green]ok:[/green] {msg}")


if __name__ == "__main__":
    app()
