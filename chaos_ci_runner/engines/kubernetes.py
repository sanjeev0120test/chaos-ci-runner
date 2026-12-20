"""Faults made with the Kubernetes API itself, no chaos operator.

`NodeDrain` cordons the node that runs the target's pods, drains it through
the Eviction API the way node maintenance, cluster-autoscaler scale-down,
and spot-instance handlers do, holds it cordoned for the duration, then
uncordons it. Evictions honor PodDisruptionBudgets, so the experiment
tests replicas, PDBs, topology spread, and graceful shutdown together.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from chaos_ci_runner.cluster import Cluster
from chaos_ci_runner.config import ExperimentSpec
from chaos_ci_runner.engines.base import ExperimentResult
from chaos_ci_runner.shell import run

log = logging.getLogger("chaos_ci_runner")

CONTROL_PLANE_LABEL = "node-role.kubernetes.io/control-plane"
# Evictions wait for graceful termination; past this the drain gives up
# and the node stays cordoned for the rest of the hold.
DRAIN_TIMEOUT_S = 90


def _ready(node: dict[str, Any]) -> bool:
    conditions = (node.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def _schedulable(node: dict[str, Any]) -> bool:
    return _ready(node) and not (node.get("spec") or {}).get("unschedulable", False)


def pick_drain_node(nodes: list[dict[str, Any]], pods: list[dict[str, Any]]) -> tuple[str, str]:
    """(node to drain, reason it cannot be chosen).

    The node must run at least one target pod, and another schedulable node
    must remain for the evicted pods. Worker nodes are preferred over the
    control plane, then the node with the most target pods.
    """
    schedulable = {n["metadata"]["name"]: n for n in nodes if _schedulable(n)}
    if len(schedulable) < 2:
        return "", (
            f"node-drain needs two schedulable nodes, found {len(schedulable)}; "
            "set cluster.agents to 1 or more"
        )
    counts: dict[str, int] = {}
    for pod in pods:
        node = str((pod.get("spec") or {}).get("nodeName") or "")
        if node in schedulable and (pod.get("status") or {}).get("phase") == "Running":
            counts[node] = counts.get(node, 0) + 1
    if not counts:
        return "", "no running target pod on a schedulable node"

    def rank(name: str) -> tuple[bool, int, str]:
        labels = schedulable[name]["metadata"].get("labels") or {}
        return (CONTROL_PLANE_LABEL in labels, -counts[name], name)

    return min(counts, key=rank), ""


def drain_args(node: str, *, timeout_s: int) -> list[str]:
    return [
        "kubectl",
        "drain",
        node,
        "--ignore-daemonsets",
        "--delete-emptydir-data",
        "--force",
        f"--timeout={timeout_s}s",
    ]


class KubernetesEngine:
    name = "kubernetes"

    def __init__(self, *, namespace: str = "default") -> None:
        self.namespace = namespace

    def install(self, cluster: Cluster) -> None:
        return None

    def run_experiment(self, cluster: Cluster, exp: ExperimentSpec) -> ExperimentResult:
        if exp.kind != "NodeDrain":
            raise ValueError(f"experiment '{exp.name}': kubernetes engine cannot run {exp.kind}")
        started = time.time()
        selector = ",".join(f"{k}={v}" for k, v in _labels(exp).items())
        nodes = self._items(cluster, ["nodes"])
        pods = self._items(cluster, ["pods", "-n", self.namespace, "-l", selector])
        node, reason = pick_drain_node(nodes, pods)
        if not node:
            log.warning("[kubernetes] %s: %s", exp.name, reason)
            return self._result(exp, started, "failed", reason, {})

        log.info("[kubernetes] draining node %s (runs %s) for %ss", node, selector, exp.duration_s)
        cordon = run(["kubectl", "cordon", node], env=cluster.env, check=False, timeout=30)
        if cordon.returncode != 0:
            message = f"could not cordon {node}: {cordon.stderr.strip()}"
            return self._result(exp, started, "failed", message, {"node": node})
        injected_at = time.time()
        status, message = "succeeded", ""
        try:
            drain = run(
                drain_args(node, timeout_s=DRAIN_TIMEOUT_S),
                env=cluster.env,
                check=False,
                timeout=DRAIN_TIMEOUT_S + 30,
            )
            drained_s = time.time() - injected_at
            if drain.returncode == 0:
                log.info("[kubernetes] %s drained in %.1fs", node, drained_s)
            else:
                tail = (drain.stderr or drain.stdout).strip().splitlines()[-1:]
                message = f"drain incomplete after {drained_s:.0f}s: {' '.join(tail)}"
                log.warning("[kubernetes] %s", message)
            remaining = injected_at + exp.duration_s - time.time()
            if remaining > 0:
                time.sleep(remaining)
        finally:
            uncordon = run(["kubectl", "uncordon", node], env=cluster.env, check=False, timeout=30)
            if uncordon.returncode != 0:
                status = "failed"
                left = f"{node} left cordoned: {uncordon.stderr.strip()}"
                message = f"{message}; {left}" if message else left
        result = self._result(exp, started, status, message, {"node": node}, injected_at)
        # The drain also evicted whatever else ran on the node, chaos
        # controllers included; the next fault needs them back.
        settle = run(
            [
                "kubectl",
                "wait",
                "--for=condition=Available",
                "deployment",
                "--all",
                "--all-namespaces",
                f"--timeout={DRAIN_TIMEOUT_S}s",
            ],
            env=cluster.env,
            check=False,
            timeout=DRAIN_TIMEOUT_S + 30,
        )
        if settle.returncode != 0:
            log.warning(
                "[kubernetes] deployments not all available after the drain: %s",
                (settle.stderr or settle.stdout).strip(),
            )
        return result

    def _items(self, cluster: Cluster, what: list[str]) -> list[dict[str, Any]]:
        res = run(["kubectl", "get", *what, "-o", "json"], env=cluster.env, timeout=30)
        return json.loads(res.stdout).get("items") or []

    def _result(
        self,
        exp: ExperimentSpec,
        started: float,
        status: str,
        message: str,
        raw: dict[str, Any],
        injected_at: float | None = None,
    ) -> ExperimentResult:
        return ExperimentResult(
            name=exp.name,
            engine=self.name,
            started_at=started,
            finished_at=time.time(),
            status=status,
            message=message,
            raw=raw,
            injected_at=injected_at,
        )

    def cleanup(self, cluster: Cluster) -> None:
        return None


def _labels(exp: ExperimentSpec) -> dict[str, str]:
    spec = exp.spec or {}
    return dict((spec.get("selector") or {}).get("labelSelectors") or {})
