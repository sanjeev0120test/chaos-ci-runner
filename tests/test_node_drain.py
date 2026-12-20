"""node-drain: template, config rules, node choice, and the drain sequence."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from chaos_ci_runner.cluster import nodes_ready
from chaos_ci_runner.config import ExperimentSpec, load_config
from chaos_ci_runner.engines import kubernetes
from chaos_ci_runner.engines.kubernetes import drain_args, pick_drain_node


def _node(name: str, *, control_plane: bool = False, ready: bool = True, cordoned: bool = False):
    labels = {"node-role.kubernetes.io/control-plane": "true"} if control_plane else {}
    return {
        "metadata": {"name": name, "labels": labels},
        "spec": {"unschedulable": True} if cordoned else {},
        "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]},
    }


def _pod(node: str, phase: str = "Running") -> dict[str, Any]:
    return {"spec": {"nodeName": node}, "status": {"phase": phase}}


SERVER = _node("server-0", control_plane=True)
AGENT = _node("agent-0")


def test_prefers_a_worker_node_running_the_target() -> None:
    pods = [_pod("server-0"), _pod("server-0"), _pod("agent-0")]
    assert pick_drain_node([SERVER, AGENT], pods) == ("agent-0", "")


def test_drains_the_control_plane_when_only_it_runs_the_target() -> None:
    assert pick_drain_node([SERVER, AGENT], [_pod("server-0")]) == ("server-0", "")


def test_among_workers_picks_the_one_with_most_target_pods() -> None:
    agent1 = _node("agent-1")
    pods = [_pod("agent-0"), _pod("agent-1"), _pod("agent-1")]
    assert pick_drain_node([SERVER, AGENT, agent1], pods)[0] == "agent-1"


@pytest.mark.parametrize(
    ("nodes", "pods", "reason"),
    [
        ([SERVER], [_pod("server-0")], "two schedulable nodes"),
        ([SERVER, _node("agent-0", cordoned=True)], [_pod("server-0")], "two schedulable"),
        ([SERVER, _node("agent-0", ready=False)], [_pod("server-0")], "two schedulable"),
        ([SERVER, AGENT], [_pod("agent-0", phase="Pending")], "no running target pod"),
        ([SERVER, AGENT], [], "no running target pod"),
    ],
)
def test_refuses_when_a_drain_cannot_be_survived_or_hits_nothing(nodes, pods, reason) -> None:
    node, why = pick_drain_node(nodes, pods)
    assert node == ""
    assert reason in why


def test_drain_uses_the_eviction_api_and_skips_daemonsets() -> None:
    args = drain_args("agent-0", timeout_s=90)
    assert args[:3] == ["kubectl", "drain", "agent-0"]
    assert "--ignore-daemonsets" in args
    assert "--disable-eviction" not in args
    assert "--timeout=90s" in args


def _drain_exp() -> ExperimentSpec:
    exp = ExperimentSpec(name="drain", template="node-drain", selector={"app": "inventory"})
    exp.expand_template("shop")
    exp.duration_s = 1
    return exp


def _fake_kubectl(calls: list[list[str]], *, uncordon_rc: int = 0, drain_rc: int = 0):
    def run(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        if args[1] == "get":
            items = [SERVER, AGENT] if args[2] == "nodes" else [_pod("agent-0")]
            return SimpleNamespace(returncode=0, stdout=json.dumps({"items": items}))
        rc = {"uncordon": uncordon_rc, "drain": drain_rc}.get(args[1], 0)
        return SimpleNamespace(
            returncode=rc, stdout="", stderr="error: cannot evict pod" if rc else ""
        )

    return run


def test_cordons_drains_holds_and_uncordons(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(kubernetes, "run", _fake_kubectl(calls))
    monkeypatch.setattr(kubernetes.time, "sleep", lambda _s: None)
    result = kubernetes.KubernetesEngine(namespace="shop").run_experiment(
        SimpleNamespace(env={}), _drain_exp()
    )
    verbs = [c[1] for c in calls if c[1] != "get"]
    assert verbs == ["cordon", "drain", "uncordon", "wait"]
    assert all(c[2] == "agent-0" for c in calls if c[1] in ("cordon", "drain", "uncordon"))
    assert "--all-namespaces" in calls[-1]
    assert ["kubectl", "get", "pods", "-n", "shop", "-l", "app=inventory", "-o", "json"] in calls
    assert result.status == "succeeded"
    assert result.injected_at is not None
    assert result.raw == {"node": "agent-0"}


def test_a_drain_blocked_by_a_disruption_budget_still_counts_as_injected(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(kubernetes, "run", _fake_kubectl(calls, drain_rc=1))
    monkeypatch.setattr(kubernetes.time, "sleep", lambda _s: None)
    result = kubernetes.KubernetesEngine(namespace="shop").run_experiment(
        SimpleNamespace(env={}), _drain_exp()
    )
    assert result.status == "succeeded"
    assert "drain incomplete" in result.message
    verbs = [c[1] for c in calls]
    assert verbs.index("uncordon") > verbs.index("drain")


def test_a_node_left_cordoned_fails_the_experiment(monkeypatch) -> None:
    monkeypatch.setattr(kubernetes, "run", _fake_kubectl([], uncordon_rc=1))
    monkeypatch.setattr(kubernetes.time, "sleep", lambda _s: None)
    result = kubernetes.KubernetesEngine(namespace="shop").run_experiment(
        SimpleNamespace(env={}), _drain_exp()
    )
    assert result.status == "failed"
    assert "left cordoned" in result.message


def test_template_runs_on_the_kubernetes_engine() -> None:
    exp = _drain_exp()
    assert exp.engine == "kubernetes"
    assert exp.kind == "NodeDrain"
    assert exp.spec == {
        "selector": {"namespaces": ["shop"], "labelSelectors": {"app": "inventory"}}
    }


def _config(tmp_path: Path, agents: int, **exp: Any) -> Path:
    doc = {
        "cluster": {"agents": agents},
        "target": {"manifest": "m.yaml"},
        "experiments": [
            {"name": "drain", "template": "node-drain", "selector": {"app": "a"}, **exp}
        ],
    }
    path = tmp_path / "chaos.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def test_config_requires_a_second_node(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cluster.agents"):
        load_config(_config(tmp_path, 0))
    assert load_config(_config(tmp_path, 1)).experiments[0].engine == "kubernetes"


def test_config_rejects_another_engine_for_the_template(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="runs on the kubernetes engine"):
        load_config(_config(tmp_path, 1, engine="chaos-mesh"))


def test_kubernetes_engine_needs_a_template(tmp_path: Path) -> None:
    doc = {
        "target": {"manifest": "m.yaml"},
        "experiments": [{"name": "x", "engine": "kubernetes", "kind": "NodeDrain", "spec": {}}],
    }
    path = tmp_path / "chaos.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="templates only"):
        load_config(path)


@pytest.mark.parametrize(
    ("listing", "expected", "ready"),
    [
        ("server-0   Ready    control-plane   10s   v1.36.8+k3s1\n", 1, True),
        (
            "server-0   Ready    control-plane   10s   v1\nagent-0   NotReady   <none>   2s   v1\n",
            2,
            False,
        ),
        ("server-0   Ready    control-plane   10s   v1\n", 2, False),
        (
            "server-0   Ready    control-plane   10s   v1\nagent-0   Ready   <none>   2s   v1\n",
            2,
            True,
        ),
    ],
)
def test_waits_for_every_node(listing: str, expected: int, ready: bool) -> None:
    assert nodes_ready(listing, expected) is ready
