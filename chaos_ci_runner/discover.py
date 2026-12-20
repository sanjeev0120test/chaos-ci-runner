"""Experiment discovery and static resilience checks.

`discover` reads the same Kubernetes manifests `run` applies and answers
two questions before any cluster exists:

1. What in these manifests will fail under a fault? Each finding names
   the workload, why it matters, how to fix it, and the catalog fault
   that would expose it in a run.
2. Which experiments are worth running? Every Deployment and StatefulSet
   gets a pod-kill. Every service another workload calls (found from
   `http://<service>` references in container env) gets a delay on the
   traffic it sends back to each caller, and an outage of all its pods.
   The entry service reachable on a NodePort gets cpu-stress and a
   steady-state probe.

The checks follow the production-readiness rules that kube-score and
Polaris popularized, restricted to the ones a chaos run can prove.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from chaos_ci_runner.shell import run as shell_run

Severity = Literal["high", "medium", "low"]
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}
_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
_KUSTOMIZATION = ("kustomization.yaml", "kustomization.yml", "Kustomization")


def is_kustomization(path: Path) -> bool:
    return path.is_dir() and any((path / name).is_file() for name in _KUSTOMIZATION)


def load_manifests(path: Path) -> list[dict[str, Any]]:
    """Kubernetes objects from a file, a directory of YAML files, or a kustomization.

    A kustomization is rendered with `kubectl kustomize`, the same renderer
    `kubectl apply -k` uses.
    """
    if is_kustomization(path):
        text = shell_run(["kubectl", "kustomize", str(path)], timeout=60).stdout
    elif path.is_dir():
        files = sorted(p for p in path.iterdir() if p.suffix in (".yaml", ".yml"))
        text = "\n---\n".join(p.read_text(encoding="utf-8") for p in files)
    else:
        text = path.read_text(encoding="utf-8")
    objects: list[dict[str, Any]] = []
    for doc in yaml.safe_load_all(text):
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == "List":
            objects.extend(i for i in doc.get("items") or [] if isinstance(i, dict))
        else:
            objects.append(doc)
    return objects


@dataclass
class Workload:
    kind: str
    name: str
    namespace: str
    replicas: int | None
    selector: dict[str, str]
    pod_labels: dict[str, str]
    pod_spec: dict[str, Any]

    @property
    def ref(self) -> str:
        return f"{self.kind}/{self.name}"

    @property
    def containers(self) -> list[dict[str, Any]]:
        return [c for c in self.pod_spec.get("containers") or [] if isinstance(c, dict)]


@dataclass
class Service:
    name: str
    namespace: str
    type: str
    selector: dict[str, str]
    ports: list[dict[str, Any]]


@dataclass
class Finding:
    id: str
    severity: Severity
    workload: str
    message: str
    fix: str
    exposed_by: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "severity": self.severity,
            "workload": self.workload,
            "message": self.message,
            "fix": self.fix,
            "exposed_by": self.exposed_by,
        }


@dataclass
class Dependency:
    caller: str
    service: str
    port: int | None
    target: Workload | None


@dataclass
class Discovery:
    workloads: list[Workload] = field(default_factory=list)
    services: list[Service] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    dependencies: list[Dependency] = field(default_factory=list)

    def worst(self) -> Severity | None:
        if not self.findings:
            return None
        return max(self.findings, key=lambda f: SEVERITY_RANK[f.severity]).severity

    def to_dict(self) -> dict[str, Any]:
        return {
            "workloads": [w.ref for w in self.workloads],
            "services": [s.name for s in self.services],
            "dependencies": [
                {
                    "caller": d.caller,
                    "service": d.service,
                    "port": d.port,
                    "target": d.target.ref if d.target else None,
                }
                for d in self.dependencies
            ],
            "findings": [f.to_dict() for f in self.findings],
        }


def _labels(value: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in (value or {}).items()} if isinstance(value, dict) else {}


def _selects(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return bool(selector) and all(labels.get(k) == v for k, v in selector.items())


def selected_workloads(selector: dict[str, Any], workloads: Iterable[Workload]) -> list[Workload]:
    """Workloads whose pods a Chaos Mesh selector (namespaces + labelSelectors) picks."""
    namespaces = selector.get("namespaces") or []
    labels = _labels(selector.get("labelSelectors"))
    return [
        w
        for w in workloads
        if (not namespaces or w.namespace in namespaces) and _selects(labels, w.pod_labels)
    ]


def _parse(
    objects: Iterable[dict[str, Any]], default_namespace: str
) -> tuple[list[Workload], list[Service], list[dict[str, Any]], dict[str, int]]:
    workloads: list[Workload] = []
    services: list[Service] = []
    pdbs: list[dict[str, Any]] = []
    hpa_min: dict[str, int] = {}
    for obj in objects:
        kind = obj.get("kind")
        meta = obj.get("metadata") or {}
        spec = obj.get("spec") or {}
        namespace = meta.get("namespace") or default_namespace
        if kind in _WORKLOAD_KINDS:
            template = spec.get("template") or {}
            replicas = None if kind == "DaemonSet" else int(spec.get("replicas", 1))
            workloads.append(
                Workload(
                    kind=kind,
                    name=str(meta.get("name", "")),
                    namespace=namespace,
                    replicas=replicas,
                    selector=_labels((spec.get("selector") or {}).get("matchLabels")),
                    pod_labels=_labels((template.get("metadata") or {}).get("labels")),
                    pod_spec=template.get("spec") or {},
                )
            )
        elif kind == "Service":
            services.append(
                Service(
                    name=str(meta.get("name", "")),
                    namespace=namespace,
                    type=str(spec.get("type") or "ClusterIP"),
                    selector=_labels(spec.get("selector")),
                    ports=[p for p in spec.get("ports") or [] if isinstance(p, dict)],
                )
            )
        elif kind == "PodDisruptionBudget":
            pdbs.append(obj)
        elif kind == "HorizontalPodAutoscaler":
            ref = spec.get("scaleTargetRef") or {}
            hpa_min[f"{ref.get('kind')}/{ref.get('name')}"] = int(spec.get("minReplicas", 1))
    return workloads, services, pdbs, hpa_min


def _service_for(workload: Workload, services: list[Service]) -> Service | None:
    return next((s for s in services if _selects(s.selector, workload.pod_labels)), None)


def _target_port(port: dict[str, Any], workload: Workload | None) -> int | None:
    target = port.get("targetPort", port.get("port"))
    if isinstance(target, int):
        return target
    if isinstance(target, str) and target.isdigit():
        return int(target)
    if isinstance(target, str) and workload is not None:
        for container in workload.containers:
            for cport in container.get("ports") or []:
                if cport.get("name") == target:
                    return int(cport.get("containerPort"))
    return None


def _env_values(workload: Workload) -> list[str]:
    values = []
    for container in workload.containers:
        for env in container.get("env") or []:
            if isinstance(env, dict) and isinstance(env.get("value"), str):
                values.append(env["value"])
    return values


def _check(
    workload: Workload,
    services: list[Service],
    pdbs: list[dict[str, Any]],
    hpa_min: dict[str, int],
) -> list[Finding]:
    found: list[Finding] = []
    ref = workload.ref
    served = _service_for(workload, services) is not None
    replicas = workload.replicas
    if replicas is not None:
        replicas = max(replicas, hpa_min.get(ref, 0))

    if replicas is not None and replicas < 2:
        found.append(
            Finding(
                "CCR001",
                "high",
                ref,
                f"runs {replicas} replica; losing the pod is a full outage",
                "Run at least 2 replicas (or set HPA minReplicas >= 2).",
                "pod-kill",
            )
        )
    for c in workload.containers:
        name = c.get("name", "?")
        if served and not c.get("readinessProbe"):
            found.append(
                Finding(
                    "CCR002",
                    "high",
                    ref,
                    f"container {name} has no readinessProbe; traffic reaches pods that "
                    "cannot serve yet",
                    "Add a readinessProbe on the serving port.",
                    "pod-kill",
                )
            )
        if not c.get("livenessProbe"):
            found.append(
                Finding(
                    "CCR003",
                    "low",
                    ref,
                    f"container {name} has no livenessProbe; a hung process is never restarted",
                    "Add a livenessProbe that checks the process only, never its dependencies.",
                    "",
                )
            )
        resources = c.get("resources") or {}
        requests = resources.get("requests") or {}
        if not requests.get("cpu") or not requests.get("memory"):
            found.append(
                Finding(
                    "CCR004",
                    "medium",
                    ref,
                    f"container {name} has no cpu/memory requests; the scheduler cannot "
                    "guarantee it capacity",
                    "Set cpu and memory requests from measured usage.",
                    "cpu-stress",
                )
            )
        if not (resources.get("limits") or {}).get("memory"):
            found.append(
                Finding(
                    "CCR005",
                    "medium",
                    ref,
                    f"container {name} has no memory limit; a leak can starve the node",
                    "Set a memory limit above the working set plus headroom.",
                    "memory-stress",
                )
            )
        image = str(c.get("image") or "")
        last = image.rsplit("/", 1)[-1]
        if "@" not in image and (":" not in last or last.endswith(":latest")):
            found.append(
                Finding(
                    "CCR008",
                    "medium",
                    ref,
                    f"container {name} image {image!r} is not pinned; a restart can pull "
                    "different code",
                    "Pin an immutable tag or a digest.",
                    "",
                )
            )
        lifecycle = c.get("lifecycle") or {}
        if served and not lifecycle.get("preStop"):
            found.append(
                Finding(
                    "CCR009",
                    "low",
                    ref,
                    f"container {name} has no preStop hook; requests can reach it after "
                    "SIGTERM while endpoints update",
                    "Add a short preStop sleep and drain in-flight requests on SIGTERM.",
                    "pod-kill",
                )
            )

    if replicas is not None and replicas >= 2:
        has_pdb = any(
            _selects(
                _labels(((p.get("spec") or {}).get("selector") or {}).get("matchLabels")),
                workload.pod_labels,
            )
            for p in pdbs
        )
        if not has_pdb:
            found.append(
                Finding(
                    "CCR006",
                    "medium",
                    ref,
                    "no PodDisruptionBudget; a node drain can evict every replica at once",
                    "Add a PodDisruptionBudget with minAvailable: 1 (or maxUnavailable: 1).",
                    "node-drain",
                )
            )
        spec = workload.pod_spec
        spread = spec.get("topologySpreadConstraints") or (spec.get("affinity") or {}).get(
            "podAntiAffinity"
        )
        if not spread:
            found.append(
                Finding(
                    "CCR007",
                    "low",
                    ref,
                    "replicas are not spread; they can all land on one node or zone",
                    "Add topologySpreadConstraints across kubernetes.io/hostname and zones.",
                    "node-drain",
                )
            )
    return found


def _dependencies(workloads: list[Workload], services: list[Service]) -> list[Dependency]:
    deps: list[Dependency] = []
    for caller in workloads:
        own = _service_for(caller, services)
        values = _env_values(caller)
        for svc in services:
            if own is not None and svc.name == own.name:
                continue
            pattern = re.compile(
                rf"(?:^|//){re.escape(svc.name)}(?:\.{re.escape(svc.namespace)}"
                rf"(?:\.svc(?:\.cluster\.local)?)?)?(?::(\d+))?(?:/|$)"
            )
            match = next((m for v in values if (m := pattern.search(v))), None)
            if match is None:
                continue
            target = next((w for w in workloads if _selects(svc.selector, w.pod_labels)), None)
            port_entry = svc.ports[0] if svc.ports else {}
            if match.group(1):
                port_entry = next(
                    (p for p in svc.ports if str(p.get("port")) == match.group(1)), port_entry
                )
            deps.append(
                Dependency(
                    caller=caller.ref,
                    service=svc.name,
                    port=_target_port(port_entry, target) if port_entry else None,
                    target=target,
                )
            )
    return deps


def discover(objects: Iterable[dict[str, Any]], *, namespace: str = "default") -> Discovery:
    workloads, services, pdbs, hpa_min = _parse(objects, namespace)
    findings: list[Finding] = []
    for workload in workloads:
        findings.extend(_check(workload, services, pdbs, hpa_min))
    findings.sort(key=lambda f: (-SEVERITY_RANK[f.severity], f.id, f.workload))
    return Discovery(
        workloads=workloads,
        services=services,
        findings=findings,
        dependencies=_dependencies(workloads, services),
    )


def _dns_label(text: str) -> str:
    label = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return label[:63].rstrip("-") or "x"


def _readiness_path(workload: Workload | None) -> str:
    if workload is None:
        return "/"
    for c in workload.containers:
        http_get = (c.get("readinessProbe") or {}).get("httpGet") or {}
        if http_get.get("path"):
            return str(http_get["path"])
    return "/"


def starter_config(result: Discovery, *, manifest: str, namespace: str) -> dict[str, Any]:
    """A chaos.yaml that exercises what discovery found. Review it before trusting it."""
    probes: list[dict[str, Any]] = []
    port_mappings: list[str] = []
    entry: Workload | None = None
    for svc in result.services:
        if svc.type != "NodePort":
            continue
        for port in svc.ports:
            node_port = port.get("nodePort")
            if not node_port:
                continue
            backing = next(
                (w for w in result.workloads if _selects(svc.selector, w.pod_labels)), None
            )
            entry = entry or backing
            port_mappings.append(f"{node_port}:{node_port}@server:0")
            probes.append(
                {
                    "name": _dns_label(f"{svc.name}-http"),
                    "url": f"http://localhost:{node_port}{_readiness_path(backing)}",
                    "success_rate_pct": 99,
                    "latency_p99_ms": 500,
                    "duration_s": 10,
                    "interval_ms": 250,
                }
            )

    experiments: list[dict[str, Any]] = []
    for w in result.workloads:
        if w.kind == "DaemonSet" or not w.selector:
            continue
        experiments.append(
            {
                "name": _dns_label(f"{w.name}-pod-kill"),
                "template": "pod-kill",
                "selector": dict(w.selector),
                "duration_s": 15,
            }
        )
    by_ref = {w.ref: w for w in result.workloads}
    down: set[str] = set()
    for dep in result.dependencies:
        caller = by_ref.get(dep.caller)
        if dep.target is None or not dep.target.selector or caller is None:
            continue
        if caller.selector:
            experiments.append(
                {
                    "name": _dns_label(f"{dep.service}-slow-for-{caller.name}"),
                    "template": "network-delay",
                    "selector": dict(dep.target.selector),
                    "args": {"latency": "1s", "to": dict(caller.selector)},
                    "duration_s": 15,
                }
            )
        if dep.service not in down:
            down.add(dep.service)
            experiments.append(
                {
                    "name": _dns_label(f"{dep.service}-outage"),
                    "template": "pod-failure",
                    "selector": dict(dep.target.selector),
                    "args": {"mode": "all"},
                    "duration_s": 15,
                }
            )
    if entry is not None and entry.selector:
        experiments.append(
            {
                "name": _dns_label(f"{entry.name}-cpu-stress"),
                "template": "cpu-stress",
                "selector": dict(entry.selector),
                "args": {"workers": 1, "load": 80},
                "duration_s": 15,
                "weight": 5,
            }
        )

    config: dict[str, Any] = {}
    if port_mappings:
        config["cluster"] = {"port_mappings": port_mappings}
    config["target"] = {"manifest": manifest, "namespace": namespace, "ready_timeout_s": 120}
    config["steady_state"] = {
        "hypothesis": "Users keep getting successful, fast responses while single "
        "pods die and dependencies fail or slow down.",
        "http_probes": probes,
    }
    config["experiments"] = experiments
    config["gate"] = {"tier": "standard", "recovery_timeout_s": 30}
    return config


STARTER_HEADER = """\
# Generated by `chaos-ci-runner discover`. Review before trusting the gate:
#   - Point each probe URL at a real user-facing endpoint, not only a health check.
#   - Set success_rate_pct / latency_p99_ms from your SLOs.
#   - Without an http_probe, experiments only prove the fault was injected.
"""
