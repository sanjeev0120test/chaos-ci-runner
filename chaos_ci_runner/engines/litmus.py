"""LitmusChaos engine adapter.

Installs the Litmus chaos operator (`litmus-core` chart) and the ChaosHub
Kubernetes experiments (`kubernetes-chaos` chart), the same pieces
ChaosCenter installs on an execution plane, without the portal. Each
experiment is one ChaosEngine; the operator starts a runner, the runner
starts the experiment Job, and the experiment writes a ChaosResult.

A fault counts as injected only after the experiment emits its
`ChaosInject` event, and succeeds only with a `Pass` verdict and every
target reverted.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from chaos_ci_runner.cluster import Cluster
from chaos_ci_runner.config import ExperimentSpec
from chaos_ci_runner.engines.base import (
    ExperimentResult,
    kubectl_apply,
    kubectl_get_json,
)
from chaos_ci_runner.shell import require, run

log = logging.getLogger("chaos_ci_runner")

LITMUS_NAMESPACE = "litmus"
LITMUS_VERSION = "3.33.0"
LITMUS_CHARTS = "https://github.com/litmuschaos/litmus-helm/releases/download"
OPERATOR_CHART = f"{LITMUS_CHARTS}/litmus-core-3.31.1/litmus-core-3.31.1.tgz"
EXPERIMENTS_CHART = f"{LITMUS_CHARTS}/kubernetes-chaos-3.33.0/kubernetes-chaos-3.33.0.tgz"
# Created by the kubernetes-chaos chart, bound to a ClusterRole that covers
# every experiment in it.
LITMUS_SA = "k8s-chaos-admin"
API_VERSION = "litmuschaos.io/v1alpha1"

# Images come straight from Docker Hub rather than the charts' analytics
# proxy, and are not re-pulled for every experiment.
OPERATOR_VALUES = {
    "operator.image.repository": "docker.io/litmuschaos/chaos-operator",
    "operator.image.tag": LITMUS_VERSION,
    "operator.image.pullPolicy": "IfNotPresent",
    "runner.image.repository": "docker.io/litmuschaos/chaos-runner",
    "runner.image.tag": LITMUS_VERSION,
    "policies.monitoring.disabled": "true",
}
EXPERIMENT_VALUES = {
    "image.litmusGO.repository": "docker.io/litmuschaos/go-runner",
    "image.litmusGO.tag": LITMUS_VERSION,
    "image.litmusGO.pullPolicy": "IfNotPresent",
    "image.litmusLIBImage.repository": "docker.io/litmuschaos/go-runner",
    "image.litmusLIBImage.tag": LITMUS_VERSION,
    "environment.runtime": "containerd",
    "environment.socketPath": "/run/k3s/containerd/containerd.sock",
}

POLL_INTERVAL_S = 2.0
# Runner and experiment pods start, and pull their images on first use,
# before the fault is injected.
STARTUP_BUDGET_S = 180
ABORT_TIMEOUT_S = 60
DONE_PHASES = {
    "Completed",
    "Error",
    "Stopped",
    "Completed_With_Error",
    "Completed_With_Probe_Failure",
}


def _split_label(label: str) -> tuple[str, str]:
    if "=" not in label:
        raise ValueError(f"app_label must be 'key=value', got: {label!r}")
    k, v = label.split("=", 1)
    return k.strip(), v.strip()


def litmus_helm_args(release: str, chart: str, values: dict[str, str]) -> list[str]:
    args = ["helm", "upgrade", "--install", release, chart, "--namespace", LITMUS_NAMESPACE]
    args.append("--create-namespace")
    for key, value in values.items():
        args.extend(["--set", f"{key}={value}"])
    return args


def prepull_pod() -> dict[str, Any]:
    """A pod that exits at once, so the experiment image is pulled during setup.

    Every experiment and helper pod runs go-runner; without this the first
    experiment waits for the pull before it can inject.
    """
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "ccr-prepull-go-runner", "namespace": LITMUS_NAMESPACE},
        "spec": {
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "pull",
                    "image": f"docker.io/litmuschaos/go-runner:{LITMUS_VERSION}",
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["/bin/bash", "-c", "true"],
                }
            ],
        },
    }


def litmus_engine_manifest(exp: ExperimentSpec, *, namespace: str) -> dict[str, Any]:
    """ChaosEngine a run applies for this experiment.

    `params` become the experiment's env; `APP_NAMESPACE` and `APP_KIND`
    move to `appinfo`. The operator's default health checks are off: the
    runner's own probes measure the application. Finished runner and
    experiment pods are kept so diagnostics of a failed run include their
    logs; the cluster is deleted afterwards.
    """
    if not exp.experiment:
        raise ValueError(f"experiment '{exp.name}': litmus engine requires `experiment`")
    if not exp.app_label:
        raise ValueError(
            f"experiment '{exp.name}': litmus engine requires `app_label` (e.g. 'app=nginx')"
        )
    _split_label(exp.app_label)
    params = dict(exp.params)
    app_namespace = params.pop("APP_NAMESPACE", namespace)
    app_kind = params.pop("APP_KIND", "deployment")
    env = {
        "TOTAL_CHAOS_DURATION": str(exp.duration_s),
        "CHAOS_INTERVAL": str(max(1, exp.duration_s // 2)),
        "FORCE": "false",
        **params,
    }
    return {
        "apiVersion": API_VERSION,
        "kind": "ChaosEngine",
        "metadata": {"name": exp.name, "namespace": LITMUS_NAMESPACE},
        "spec": {
            "engineState": "active",
            "appinfo": {"appns": app_namespace, "applabel": exp.app_label, "appkind": app_kind},
            "chaosServiceAccount": LITMUS_SA,
            "jobCleanUpPolicy": "retain",
            "defaultHealthCheck": False,
            "experiments": [
                {
                    "name": exp.experiment,
                    "spec": {
                        "components": {"env": [{"name": k, "value": v} for k, v in env.items()]}
                    },
                }
            ],
        },
    }


def litmus_outcome(result: dict[str, Any], *, injected: bool) -> tuple[str, str]:
    """(status, message) for a finished ChaosResult."""
    status = result.get("status") or {}
    experiment = status.get("experimentStatus") or {}
    phase = experiment.get("phase", "")
    verdict = experiment.get("verdict", "")
    targets = (status.get("history") or {}).get("targets") or []
    stuck = [str(t.get("name", "?")) for t in targets if t.get("chaosStatus") == "injected"]
    if stuck:
        return "failed", f"litmus did not revert the fault on {', '.join(stuck)}"
    if verdict != "Pass":
        error = experiment.get("errorOutput") or {}
        detail = error.get("reason") or experiment.get("failStep") or ""
        message = f"litmus verdict {verdict or 'missing'} (phase {phase or 'missing'})"
        return "failed", f"{message}: {detail}" if detail else message
    if not injected:
        return "failed", "litmus reported Pass without a ChaosInject event; nothing was injected"
    return "succeeded", ""


def first_inject_time(events: dict[str, Any]) -> float | None:
    """Earliest ChaosInject event time, in epoch seconds.

    Kubernetes stores these timestamps to the second, rounded down, so the
    result is at most a second before the fault.
    """
    times = []
    for event in events.get("items") or []:
        stamp = event.get("eventTime") or event.get("firstTimestamp") or event.get("lastTimestamp")
        if stamp:
            times.append(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp())
    return min(times) if times else None


class LitmusEngine:
    name = "litmus"

    def __init__(self, *, namespace: str = "default") -> None:
        self.namespace = namespace
        self._installed = False

    def install(self, cluster: Cluster) -> None:
        if self._installed:
            return
        require("helm")
        log.info("installing litmus %s operator and experiments via helm", LITMUS_VERSION)
        run(
            litmus_helm_args("litmus", OPERATOR_CHART, OPERATOR_VALUES),
            env=cluster.env,
            timeout=300,
        )
        run(
            litmus_helm_args("k8s", EXPERIMENTS_CHART, EXPERIMENT_VALUES),
            env=cluster.env,
            timeout=300,
        )
        kubectl_apply(cluster, prepull_pod())
        run(
            [
                "kubectl",
                "wait",
                "--for=condition=Available",
                "--all",
                "deployment",
                "-n",
                LITMUS_NAMESPACE,
                "--timeout=180s",
            ],
            env=cluster.env,
            timeout=210,
        )
        self._installed = True

    def run_experiment(self, cluster: Cluster, exp: ExperimentSpec) -> ExperimentResult:
        """Apply the ChaosEngine and follow it to a ChaosResult verdict.

        The returned result starts at the ChaosInject event: the runner and
        experiment pods take several seconds to start, and probe samples
        from that time say nothing about the fault.
        """
        manifest = litmus_engine_manifest(exp, namespace=self.namespace)
        engine_name = manifest["metadata"]["name"]
        result_name = f"{engine_name}-{exp.experiment}"
        run(
            [
                "kubectl",
                "delete",
                "chaosresult",
                result_name,
                "-n",
                LITMUS_NAMESPACE,
                "--ignore-not-found=true",
            ],
            env=cluster.env,
            check=False,
            timeout=30,
        )

        applied_at = time.time()
        log.info(
            "[litmus] applying ChaosEngine %s (%s) for %ss",
            engine_name,
            exp.experiment,
            exp.duration_s,
        )
        kubectl_apply(cluster, manifest)

        budget_s = STARTUP_BUDGET_S + exp.duration_s
        deadline = applied_at + budget_s
        injected_at: float | None = None
        finished_at: float | None = None
        result: dict[str, Any] = {}
        status, message = "timeout", f"litmus experiment did not finish within {budget_s}s"
        last_log_time = 0.0
        try:
            while time.time() < deadline:
                if injected_at is None:
                    injected_at = first_inject_time(self._inject_events(cluster, engine_name))
                    if injected_at is not None:
                        log.info("[litmus] %s injected", engine_name)
                result = kubectl_get_json(
                    cluster, "chaosresult", result_name, namespace=LITMUS_NAMESPACE
                )
                phase = ((result.get("status") or {}).get("experimentStatus") or {}).get(
                    "phase", ""
                )
                if time.time() - last_log_time > 10:
                    log.info("[litmus] %s result=%s", engine_name, phase or "<none>")
                    last_log_time = time.time()
                # The experiment writes its final ChaosResult after the last
                # injection is over and reverted; the rest is bookkeeping.
                if phase in DONE_PHASES:
                    finished_at = time.time()
                    if injected_at is None:
                        injected_at = first_inject_time(self._inject_events(cluster, engine_name))
                    status, message = litmus_outcome(result, injected=injected_at is not None)
                    break
                time.sleep(POLL_INTERVAL_S)
        finally:
            leftover = self._remove(cluster, engine_name, stop=status == "timeout")
        if leftover:
            message = f"{message}; {leftover}" if message else leftover
            if status == "succeeded":
                status = "failed"
        if status != "succeeded":
            log.warning("[litmus] %s: %s", engine_name, message)
        started = applied_at if injected_at is None else max(applied_at, injected_at)
        return ExperimentResult(
            name=exp.name,
            engine=self.name,
            started_at=started,
            finished_at=finished_at or time.time(),
            status=status,
            message=message,
            raw=result,
            injected_at=injected_at,
        )

    def _inject_events(self, cluster: Cluster, engine_name: str) -> dict[str, Any]:
        res = run(
            [
                "kubectl",
                "get",
                "events",
                "-n",
                LITMUS_NAMESPACE,
                "--field-selector",
                f"involvedObject.kind=ChaosEngine,involvedObject.name={engine_name},reason=ChaosInject",
                "-o",
                "json",
            ],
            env=cluster.env,
            check=False,
            timeout=15,
        )
        if res.returncode != 0:
            return {}
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError:
            return {}

    def _remove(self, cluster: Cluster, engine_name: str, *, stop: bool) -> str:
        """Delete the ChaosEngine; a run still in progress is stopped first.

        Stopping lets the experiment revert what it injected. Returns a
        warning when the engine is still there afterwards.
        """
        target = ["chaosengine", engine_name, "-n", LITMUS_NAMESPACE]
        if stop:
            run(
                [
                    "kubectl",
                    "patch",
                    *target,
                    "--type=merge",
                    "-p",
                    '{"spec":{"engineState":"stop"}}',
                ],
                env=cluster.env,
                check=False,
                timeout=30,
            )
        run(
            [
                "kubectl",
                "delete",
                *target,
                "--ignore-not-found=true",
                f"--timeout={ABORT_TIMEOUT_S}s",
            ],
            env=cluster.env,
            check=False,
            timeout=ABORT_TIMEOUT_S + 15,
        )
        if kubectl_get_json(cluster, "chaosengine", engine_name, namespace=LITMUS_NAMESPACE):
            return f"ChaosEngine {engine_name} was not removed within {ABORT_TIMEOUT_S}s"
        return ""

    def cleanup(self, cluster: Cluster) -> None:
        self._installed = False
