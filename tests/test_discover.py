"""Static resilience checks, dependency discovery, and the starter config."""

from __future__ import annotations

from pathlib import Path

import yaml
from typer.testing import CliRunner

from chaos_ci_runner.cli import app
from chaos_ci_runner.config import ChaosConfig
from chaos_ci_runner.discover import discover, load_manifests, starter_config

MANIFEST = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: api, namespace: shop}
spec:
  replicas: 1
  selector: {matchLabels: {app: api}}
  template:
    metadata: {labels: {app: api, tier: web}}
    spec:
      containers:
        - name: api
          image: example/api
          ports: [{name: http, containerPort: 8000}]
          env:
            - {name: INVENTORY_URL, value: "http://inventory:8080"}
            - {name: UNRELATED, value: "http://inventory-db:5432"}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: inventory, namespace: shop}
spec:
  replicas: 2
  selector: {matchLabels: {app: inventory}}
  template:
    metadata: {labels: {app: inventory}}
    spec:
      topologySpreadConstraints: [{maxSkew: 1, topologyKey: kubernetes.io/hostname}]
      containers:
        - name: inventory
          image: example/inventory:1.4.2
          ports: [{name: http, containerPort: 8080}]
          readinessProbe: {httpGet: {path: /readyz, port: http}}
          livenessProbe: {httpGet: {path: /healthz, port: http}}
          lifecycle: {preStop: {exec: {command: [sleep, "2"]}}}
          resources:
            requests: {cpu: 10m, memory: 32Mi}
            limits: {memory: 64Mi}
---
apiVersion: v1
kind: Service
metadata: {name: api, namespace: shop}
spec:
  type: NodePort
  selector: {app: api}
  ports: [{port: 80, targetPort: http, nodePort: 30081}]
---
apiVersion: v1
kind: Service
metadata: {name: inventory, namespace: shop}
spec:
  selector: {app: inventory}
  ports: [{port: 8080, targetPort: http}]
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata: {name: inventory, namespace: shop}
spec:
  minAvailable: 1
  selector: {matchLabels: {app: inventory}}
"""


def _result():
    return discover(list(yaml.safe_load_all(MANIFEST)), namespace="shop")


def test_findings_name_the_risky_workload_only() -> None:
    result = _result()
    by_workload: dict[str, set[str]] = {}
    for f in result.findings:
        by_workload.setdefault(f.workload, set()).add(f.id)
    assert by_workload["Deployment/api"] == {
        "CCR001",
        "CCR002",
        "CCR003",
        "CCR004",
        "CCR005",
        "CCR008",
        "CCR009",
    }
    assert "Deployment/inventory" not in by_workload
    assert result.findings[0].severity == "high"
    assert result.worst() == "high"


def test_hpa_min_replicas_counts_as_redundancy() -> None:
    objects = list(yaml.safe_load_all(MANIFEST))
    objects.append(
        {
            "kind": "HorizontalPodAutoscaler",
            "metadata": {"name": "api"},
            "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "api"}, "minReplicas": 3},
        }
    )
    ids = {f.id for f in discover(objects, namespace="shop").findings if "api" in f.workload}
    assert "CCR001" not in ids
    assert "CCR006" in ids  # now multi-replica without a PDB


def test_dependency_is_found_from_env_and_resolves_the_container_port() -> None:
    deps = _result().dependencies
    assert len(deps) == 1
    dep = deps[0]
    assert dep.caller == "Deployment/api"
    assert dep.service == "inventory"
    assert dep.port == 8080
    assert dep.target is not None and dep.target.name == "inventory"


def test_starter_config_targets_the_dependency_and_the_entry_service() -> None:
    starter = starter_config(_result(), manifest="k8s/app.yaml", namespace="shop")
    cfg = ChaosConfig.model_validate(starter)
    names = [e.name for e in cfg.experiments]
    assert names == [
        "api-pod-kill",
        "inventory-pod-kill",
        "inventory-slow-for-api",
        "inventory-outage",
        "api-cpu-stress",
    ]
    slow, outage = cfg.experiments[2], cfg.experiments[3]
    assert slow.kind == "NetworkChaos"
    assert slow.spec["selector"]["labelSelectors"] == {"app": "inventory"}
    assert slow.spec["target"]["selector"]["labelSelectors"] == {"app": "api"}
    assert outage.spec["action"] == "pod-failure"
    assert outage.spec["mode"] == "all"
    assert cfg.steady_state.http_probes[0].url == "http://localhost:30081/"
    assert cfg.cluster.port_mappings == ["30081:30081@server:0"]


def test_load_manifests_reads_a_directory(tmp_path: Path) -> None:
    docs = MANIFEST.split("\n---\n")
    (tmp_path / "a.yaml").write_text(docs[0], encoding="utf-8")
    (tmp_path / "b.yml").write_text("\n---\n".join(docs[1:]), encoding="utf-8")
    (tmp_path / "notes.txt").write_text("kind: Deployment", encoding="utf-8")
    assert len(load_manifests(tmp_path)) == 5


def test_cli_discover_writes_a_valid_config_and_gates_on_severity(tmp_path: Path) -> None:
    manifest = tmp_path / "k8s" / "app.yaml"
    manifest.parent.mkdir()
    manifest.write_text(MANIFEST, encoding="utf-8")
    out = tmp_path / "chaos.yaml"
    runner = CliRunner()
    args = ["discover", "-m", str(manifest), "-n", "shop", "-o", str(out)]
    result = runner.invoke(app, [*args, "--fail-on", "high"])
    assert result.exit_code == 1, result.output
    assert "CCR001" in result.output
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["target"]["manifest"] == "k8s/app.yaml"
    again = runner.invoke(app, args)
    assert again.exit_code == 2  # refuses to overwrite
    assert runner.invoke(app, [*args, "--force"]).exit_code == 0
