"""Chaos Mesh engine adapter.

Installs Chaos Mesh once per cluster via Helm, then applies one CRD per
experiment (PodChaos, NetworkChaos, StressChaos, ...). The CRD's `kind`
defaults to PodChaos when the spec doesn't declare one.
"""

from __future__ import annotations

import json
import logging
import time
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

CHAOS_MESH_NAMESPACE = "chaos-mesh"
CHAOS_MESH_RELEASE = "chaos-mesh"
CHAOS_MESH_REPO = "https://charts.chaos-mesh.org"
CHAOS_MESH_VERSION = "2.8.10"
CHAOS_MESH_API_GROUP = "chaos-mesh.org/v1alpha1"
DAEMON = "chaos-daemon"

# The chart defaults suit a long-lived shared cluster: three controller
# replicas, a dashboard, a DNS server, pprof, and a pause image on the
# retired gcr.io/google-containers registry. One ephemeral CI cluster
# needs none of that.
HELM_VALUES = {
    "images.registry": "ghcr.io",
    "controllerManager.replicaCount": "1",
    "controllerManager.leaderElection.enabled": "false",
    "controllerManager.podChaos.podFailure.pauseImage": "registry.k8s.io/pause:3.10",
    "dashboard.create": "false",
    "enableProfiling": "false",
    "chaosDaemon.runtime": "containerd",
    "chaosDaemon.socketPath": "/run/k3s/containerd/containerd.sock",
}

# The chaos-daemon image selects iptables-legacy, which needs the ip_tables
# kernel module, and HTTPChaos's proxy calls ebtables-legacy for the broute
# table. Recent kernels can lack both (GitHub's ubuntu-latest on 7.0 does),
# and the daemon cannot modprobe from inside a k3d node. Then every
# NetworkChaos and HTTPChaos fails to inject. nf_tables is on every kernel
# k3s supports, so iptables moves to it, and ebtables-legacy is pointed at
# ebtables-nft when the legacy broute table is missing but the nft one works.
NFT_WRAPPER = " && ".join(
    [
        "update-alternatives --set iptables /usr/sbin/iptables-nft >/dev/null",
        "update-alternatives --set ip6tables /usr/sbin/ip6tables-nft >/dev/null",
        "{ ebtables-legacy -t broute -L >/dev/null 2>&1"
        " || ! ebtables-nft -t broute -L >/dev/null 2>&1"
        " || { rm -f /usr/sbin/ebtables-legacy"
        " && printf '#!/bin/sh\\nexec /usr/sbin/ebtables-nft \"$@\"\\n' > /usr/sbin/ebtables-legacy"
        " && chmod +x /usr/sbin/ebtables-legacy; }; }",
        'exec "$0" "$@"',
    ]
)

DEFAULT_KIND = "PodChaos"
# Status poll. Injection is detected within this long, and the hold
# timer starts from that detection.
POLL_INTERVAL_S = 1.0
INJECTION_TIMEOUT_S = 30
RECOVERY_TIMEOUT_S = 30
FORCE_CLEAN_ANNOTATION = "chaos-mesh.chaos-mesh.org/cleanFinalizer=forced"


def injection_errors(obj: dict[str, Any]) -> list[str]:
    """Latest failure Chaos Mesh recorded for each selected target."""
    records = _records(obj)
    errors = []
    for rec in records:
        failed = [e for e in rec.get("events") or [] if e.get("type") == "Failed"]
        if failed:
            errors.append(f"{rec.get('id', '?')}: {failed[-1].get('message', '').strip()}")
    return errors


def any_injected(obj: dict[str, Any]) -> bool:
    """At least one target was injected, so there is a fault to undo."""
    return any((r.get("injectedCount") or 0) > 0 for r in _records(obj))


def ever_injected(obj: dict[str, Any]) -> bool:
    """Every selected target was injected at least once.

    AllInjected can be missed between polls when a fault is applied and
    recovered quickly; the per-target counters are not.
    """
    records = _records(obj)
    return bool(records) and all((r.get("injectedCount") or 0) > 0 for r in records)


def _records(obj: dict[str, Any]) -> list[dict[str, Any]]:
    return ((obj.get("status") or {}).get("experiment") or {}).get("containerRecords") or []


def chaos_mesh_helm_args(*, version: str, chart_repo: str, dns_server: bool = False) -> list[str]:
    """Helm install that fetches one chart index, not every cached repo.

    No --wait: the daemon is patched right after install, and `install`
    waits for the patched rollout itself.
    """
    values = {**HELM_VALUES, "dnsServer.create": str(dns_server).lower()}
    args = [
        "helm",
        "upgrade",
        "--install",
        CHAOS_MESH_RELEASE,
        "chaos-mesh",
        "--repo",
        chart_repo,
        "--namespace",
        CHAOS_MESH_NAMESPACE,
        "--create-namespace",
        "--version",
        version,
    ]
    for key, value in values.items():
        args.extend(["--set", f"{key}={value}"])
    return args


def daemon_nft_patch(daemonset: dict[str, Any]) -> list[dict[str, Any]]:
    """JSON patch that starts chaos-daemon with the nf_tables iptables backend."""
    containers = daemonset.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    for i, container in enumerate(containers):
        if container.get("name") != DAEMON:
            continue
        command = container.get("command") or []
        if command[:3] == ["/bin/sh", "-c", NFT_WRAPPER]:
            return []
        if not command:
            raise ValueError(f"{DAEMON} has no command to wrap")
        return [
            {
                "op": "replace",
                "path": f"/spec/template/spec/containers/{i}/command",
                "value": ["/bin/sh", "-c", NFT_WRAPPER, *command],
            }
        ]
    raise ValueError(f"no {DAEMON} container in the daemonset")


def chaos_mesh_manifest(exp: ExperimentSpec) -> dict[str, Any]:
    """Chaos Mesh custom resource a run would apply for this experiment."""
    kind = exp.kind or DEFAULT_KIND
    manifest_name = f"ccr-{exp.name.replace('_', '-')}"
    manifest: dict[str, Any] = {
        "apiVersion": CHAOS_MESH_API_GROUP,
        "kind": kind,
        "metadata": {
            "name": manifest_name,
            "namespace": CHAOS_MESH_NAMESPACE,
        },
        "spec": dict(exp.spec or {}),
    }
    if "duration" not in manifest["spec"]:
        manifest["spec"]["duration"] = f"{exp.duration_s}s"
    return manifest


def chaos_mesh_terminal_status(
    *,
    phase: str,
    conditions: dict[str, str],
    injected: bool,
    held_s: float,
    duration_s: int,
    past_injection_deadline: bool,
) -> tuple[str, str] | None:
    """Return (status, message) when the watch should stop, else None.

    Only an injected fault can succeed. Chaos Mesh moves to Stop when the
    duration elapses whether or not injection ever worked, and reports
    Paused when the controller rejects the experiment, so neither proves
    the fault happened.
    """
    stopped = phase == "Stop" or conditions.get("AllRecovered") == "True"
    paused = conditions.get("Paused") == "True"
    if injected:
        if stopped or paused or held_s >= duration_s:
            return "succeeded", ""
        return None
    if paused or stopped or past_injection_deadline:
        reason = (
            "paused before injection"
            if paused
            else "stopped before injecting"
            if stopped
            else f"did not inject within {INJECTION_TIMEOUT_S}s"
        )
        return "failed", f"chaos-mesh {reason}; phase={phase!r} conditions={conditions}"
    return None


class ChaosMeshEngine:
    name = "chaos-mesh"

    def __init__(
        self,
        *,
        version: str = CHAOS_MESH_VERSION,
        chart_repo: str = CHAOS_MESH_REPO,
        dns_server: bool = False,
    ) -> None:
        self.version = version
        self.chart_repo = chart_repo
        self.dns_server = dns_server
        self._installed = False

    def install(self, cluster: Cluster) -> None:
        if self._installed:
            return
        require("helm")
        log.info("installing chaos-mesh %s via helm", self.version)
        run(
            chaos_mesh_helm_args(
                version=self.version, chart_repo=self.chart_repo, dns_server=self.dns_server
            ),
            env=cluster.env,
            timeout=300,
        )
        daemonset = kubectl_get_json(cluster, "daemonset", DAEMON, namespace=CHAOS_MESH_NAMESPACE)
        patch = daemon_nft_patch(daemonset)
        if patch:
            run(
                [
                    "kubectl",
                    "patch",
                    "daemonset",
                    DAEMON,
                    "-n",
                    CHAOS_MESH_NAMESPACE,
                    "--type=json",
                    "-p",
                    json.dumps(patch),
                ],
                env=cluster.env,
                timeout=30,
            )
        log.info("waiting for chaos-mesh controller and daemon to be ready")
        run(
            [
                "kubectl",
                "wait",
                "--for=condition=Available",
                "--all",
                "deployment",
                "-n",
                CHAOS_MESH_NAMESPACE,
                "--timeout=180s",
            ],
            env=cluster.env,
            timeout=210,
        )
        run(
            [
                "kubectl",
                "rollout",
                "status",
                f"daemonset/{DAEMON}",
                "-n",
                CHAOS_MESH_NAMESPACE,
                "--timeout=180s",
            ],
            env=cluster.env,
            timeout=210,
        )
        self._installed = True

    def run_experiment(self, cluster: Cluster, exp: ExperimentSpec) -> ExperimentResult:
        manifest = chaos_mesh_manifest(exp)
        kind = str(manifest["kind"])
        manifest_name = str(manifest["metadata"]["name"])

        started = time.time()
        log.info("[chaos-mesh] applying %s/%s for %ss", kind, manifest_name, exp.duration_s)
        kubectl_apply(cluster, manifest)

        # Two budgets: a short one for "did the controller pick this up?"
        # and a longer one for "did chaos run for the requested duration?"
        budget_s = exp.duration_s + 90
        injection_deadline = started + INJECTION_TIMEOUT_S
        status = "unknown"
        message = ""
        last_obj: dict[str, Any] = {}
        phase = ""
        cond_map: dict[str, str] = {}
        injected_at: float | None = None
        deadline = started + budget_s
        last_log_time = 0.0
        try:
            while time.time() < deadline:
                last_obj = kubectl_get_json(
                    cluster, kind, manifest_name, namespace=CHAOS_MESH_NAMESPACE
                )
                st = last_obj.get("status", {}) if last_obj else {}
                phase = st.get("experiment", {}).get("desiredPhase", "") or st.get("phase", "")
                cond_map = {c.get("type"): c.get("status") for c in st.get("conditions", [])}

                if injected_at is None and (
                    cond_map.get("AllInjected") == "True" or ever_injected(last_obj)
                ):
                    injected_at = time.time()
                    log.info(
                        "[chaos-mesh] %s/%s injected; will hold for %ss",
                        kind,
                        manifest_name,
                        exp.duration_s,
                    )

                if time.time() - last_log_time > 10:
                    log.info(
                        "[chaos-mesh] %s/%s phase=%s conditions=%s",
                        kind,
                        manifest_name,
                        phase or "<empty>",
                        cond_map or {},
                    )
                    last_log_time = time.time()

                held_s = 0.0 if injected_at is None else time.time() - injected_at
                decision = chaos_mesh_terminal_status(
                    phase=phase,
                    conditions=cond_map,
                    injected=injected_at is not None,
                    held_s=held_s,
                    duration_s=exp.duration_s,
                    past_injection_deadline=injected_at is None
                    and time.time() > injection_deadline,
                )
                if decision is not None:
                    status, message = decision
                    if status == "failed":
                        errors = injection_errors(last_obj)
                        if errors:
                            message += "; " + "; ".join(errors[:3])
                        log.warning("[chaos-mesh] %s", message)
                    break
                time.sleep(POLL_INTERVAL_S)
            else:
                status = "timeout"
                message = (
                    f"experiment did not finish within {budget_s}s; "
                    f"last phase={phase!r} conditions={cond_map}"
                )
                log.warning("[chaos-mesh] %s", message)
        finally:
            applied = injected_at is not None or any_injected(last_obj)
            leftover = self._remove(cluster, kind, manifest_name, applied=applied)
        if leftover:
            log.warning("[chaos-mesh] %s", leftover)
            message = f"{message}; {leftover}" if message else leftover
            if status == "succeeded":
                status = "failed"
        return ExperimentResult(
            name=exp.name,
            engine=self.name,
            started_at=started,
            finished_at=time.time(),
            status=status,
            message=message,
            raw=last_obj,
            injected_at=injected_at,
        )

    def _remove(self, cluster: Cluster, kind: str, name: str, *, applied: bool) -> str:
        """Delete the experiment and wait for Chaos Mesh to undo the fault.

        The finalizer holds the object until every target is recovered. If
        that does not happen in time the finalizer is force-cleaned so the
        run and teardown are not blocked, and the returned warning says the
        fault may still be in place. A fault that was never applied gets a
        short wait: there is nothing to undo.
        """
        target = [f"{kind}/{name}", "-n", CHAOS_MESH_NAMESPACE]
        run(
            ["kubectl", "delete", *target, "--ignore-not-found=true", "--wait=false"],
            env=cluster.env,
            check=False,
            timeout=30,
        )
        if self._gone(cluster, target, RECOVERY_TIMEOUT_S if applied else 5):
            return ""
        if not applied:
            run(
                ["kubectl", "annotate", *target, FORCE_CLEAN_ANNOTATION, "--overwrite"],
                env=cluster.env,
                check=False,
                timeout=30,
            )
            self._gone(cluster, target, 15)
            return ""
        run(
            ["kubectl", "annotate", *target, FORCE_CLEAN_ANNOTATION, "--overwrite"],
            env=cluster.env,
            check=False,
            timeout=30,
        )
        self._gone(cluster, target, 15)
        return (
            f"chaos-mesh did not recover {kind}/{name} within {RECOVERY_TIMEOUT_S}s; "
            "finalizer force-cleaned, the fault may still be in place"
        )

    def _gone(self, cluster: Cluster, target: list[str], timeout_s: int) -> bool:
        res = run(
            ["kubectl", "wait", "--for=delete", *target, f"--timeout={timeout_s}s"],
            env=cluster.env,
            check=False,
            timeout=timeout_s + 15,
        )
        return res.returncode == 0 or "not found" in res.stderr.lower()

    def cleanup(self, cluster: Cluster) -> None:
        # Cluster is ephemeral; nothing to do beyond what `down()` already removes.
        self._installed = False
