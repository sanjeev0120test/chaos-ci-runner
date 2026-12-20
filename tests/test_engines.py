"""Tests for engine helpers that don't require a real cluster."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from chaos_ci_runner.config import ExperimentSpec
from chaos_ci_runner.engines import chaos_mesh
from chaos_ci_runner.engines.chaos_mesh import (
    NFT_WRAPPER,
    any_injected,
    chaos_mesh_manifest,
    chaos_mesh_terminal_status,
    daemon_nft_patch,
    ever_injected,
    injection_errors,
)


def test_chaos_mesh_manifest_sets_duration_and_name() -> None:
    exp = ExperimentSpec(
        name="kill_one",
        engine="chaos-mesh",
        duration_s=12,
        spec={"action": "pod-kill", "mode": "one"},
    )
    doc = chaos_mesh_manifest(exp)
    assert doc["kind"] == "PodChaos"
    assert doc["metadata"]["name"] == "ccr-kill-one"
    assert doc["spec"]["duration"] == "12s"


def test_chaos_mesh_manifest_keeps_explicit_duration() -> None:
    exp = ExperimentSpec(
        name="kill",
        engine="chaos-mesh",
        duration_s=12,
        spec={"action": "pod-kill", "mode": "one", "duration": "5s"},
    )
    assert chaos_mesh_manifest(exp)["spec"]["duration"] == "5s"


def test_paused_before_injection_is_a_failure() -> None:
    status, message = chaos_mesh_terminal_status(
        phase="",
        conditions={"Paused": "True"},
        injected=False,
        held_s=0,
        duration_s=20,
        past_injection_deadline=False,
    )
    assert status == "failed"
    assert "paused before injection" in message


def _decide(**overrides):
    args = {
        "phase": "Run",
        "conditions": {},
        "injected": False,
        "held_s": 0.0,
        "duration_s": 8,
        "past_injection_deadline": False,
    }
    args.update(overrides)
    return chaos_mesh_terminal_status(**args)


def test_duration_elapsing_without_injection_is_a_failure() -> None:
    status, message = _decide(phase="Stop")
    assert status == "failed"
    assert "stopped before injecting" in message
    status, _ = _decide(conditions={"AllRecovered": "True"})
    assert status == "failed"


def test_injected_fault_succeeds_when_held_or_stopped() -> None:
    assert _decide(injected=True, held_s=3) is None
    assert _decide(injected=True, held_s=8) == ("succeeded", "")
    assert _decide(injected=True, phase="Stop") == ("succeeded", "")
    assert _decide(past_injection_deadline=True)[0] == "failed"


def test_ever_injected_needs_every_target() -> None:
    def obj(*counts):
        records = [{"id": str(i), "injectedCount": c} for i, c in enumerate(counts)]
        return {"status": {"experiment": {"containerRecords": records}}}

    assert ever_injected(obj(1, 2))
    assert not ever_injected(obj(1, 0))
    assert not ever_injected(obj())
    assert not ever_injected({})
    assert any_injected(obj(1, 0))
    assert not any_injected(obj(0, 0))


def test_daemon_patch_wraps_the_command_once() -> None:
    command = ["/usr/local/bin/chaos-daemon", "--runtime", "containerd"]
    ds = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {"name": "sidecar"},
                        {"name": "chaos-daemon", "command": command},
                    ]
                }
            }
        }
    }
    (op,) = daemon_nft_patch(ds)
    assert op["path"] == "/spec/template/spec/containers/1/command"
    assert op["value"] == ["/bin/sh", "-c", NFT_WRAPPER, *command]
    ds["spec"]["template"]["spec"]["containers"][1]["command"] = op["value"]
    assert daemon_nft_patch(ds) == []
    with pytest.raises(ValueError):
        daemon_nft_patch({"spec": {}})
    ds["spec"]["template"]["spec"]["containers"][1]["command"] = []
    with pytest.raises(ValueError, match="no command"):
        daemon_nft_patch(ds)


def test_injection_errors_report_the_latest_failure_per_target() -> None:
    obj = {
        "status": {
            "experiment": {
                "containerRecords": [
                    {
                        "id": "default/nginx-a",
                        "events": [
                            {"type": "Failed", "operation": "Apply", "message": "old"},
                            {"type": "Failed", "operation": "Apply", "message": "netem missing\n"},
                        ],
                    },
                    {"id": "default/nginx-b", "events": [{"type": "Succeeded"}]},
                ]
            }
        }
    }
    assert injection_errors(obj) == ["default/nginx-a: netem missing"]
    assert injection_errors({}) == []
    assert injection_errors({"status": None}) == []


@pytest.mark.parametrize(
    ("leftover", "expected"),
    [("", "succeeded"), ("chaos-mesh did not recover PodChaos/x", "failed")],
)
def test_a_fault_chaos_mesh_cannot_undo_fails_the_experiment(
    monkeypatch: pytest.MonkeyPatch, leftover: str, expected: str
) -> None:
    injected_and_stopped = {
        "status": {
            "conditions": [{"type": "AllInjected", "status": "True"}],
            "experiment": {
                "desiredPhase": "Stop",
                "containerRecords": [{"id": "shop/a", "injectedCount": 1}],
            },
        }
    }
    monkeypatch.setattr(chaos_mesh, "kubectl_apply", lambda *_a, **_k: None)
    monkeypatch.setattr(chaos_mesh, "kubectl_get_json", lambda *_a, **_k: injected_and_stopped)
    engine = chaos_mesh.ChaosMeshEngine()
    monkeypatch.setattr(engine, "_remove", lambda *_a, **_k: leftover)
    exp = ExperimentSpec(name="kill", template="pod-kill", selector={"app": "shop"}, duration_s=5)
    result = engine.run_experiment(SimpleNamespace(env={}), exp)
    assert result.status == expected
    assert result.injected_at is not None
    assert leftover in result.message
