"""LitmusChaos engine: ChaosEngine rendering and ChaosResult interpretation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from chaos_ci_runner.config import ExperimentSpec
from chaos_ci_runner.engines import litmus
from chaos_ci_runner.engines.litmus import (
    LITMUS_SA,
    first_inject_time,
    litmus_engine_manifest,
    litmus_helm_args,
    litmus_outcome,
)


def _exp(**overrides: Any) -> ExperimentSpec:
    fields: dict[str, Any] = {
        "name": "inventory-pod-delete",
        "engine": "litmus",
        "experiment": "pod-delete",
        "app_label": "app=inventory",
        "duration_s": 10,
    }
    return ExperimentSpec(**{**fields, **overrides})


def _env(manifest: dict[str, Any]) -> dict[str, str]:
    components = manifest["spec"]["experiments"][0]["spec"]["components"]
    return {e["name"]: e["value"] for e in components["env"]}


def test_engine_targets_the_app_in_the_run_namespace() -> None:
    doc = litmus_engine_manifest(_exp(), namespace="shop")
    assert doc["kind"] == "ChaosEngine"
    assert doc["metadata"] == {"name": "inventory-pod-delete", "namespace": "litmus"}
    spec = doc["spec"]
    assert spec["appinfo"] == {
        "appns": "shop",
        "applabel": "app=inventory",
        "appkind": "deployment",
    }
    assert spec["chaosServiceAccount"] == LITMUS_SA
    assert spec["engineState"] == "active"
    assert spec["defaultHealthCheck"] is False
    assert spec["experiments"][0]["name"] == "pod-delete"
    assert _env(doc) == {"TOTAL_CHAOS_DURATION": "10", "CHAOS_INTERVAL": "5", "FORCE": "false"}


def test_params_become_env_and_app_fields_move_to_appinfo() -> None:
    exp = _exp(params={"APP_NAMESPACE": "other", "APP_KIND": "statefulset", "FORCE": "true"})
    doc = litmus_engine_manifest(exp, namespace="shop")
    assert doc["spec"]["appinfo"]["appns"] == "other"
    assert doc["spec"]["appinfo"]["appkind"] == "statefulset"
    env = _env(doc)
    assert env["FORCE"] == "true"
    assert "APP_NAMESPACE" not in env and "APP_KIND" not in env


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"experiment": None}, "requires `experiment`"),
        ({"app_label": None}, "app_label"),
        ({"app_label": "inventory"}, "key=value"),
    ],
)
def test_engine_manifest_rejects_incomplete_experiments(overrides: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        litmus_engine_manifest(_exp(**overrides), namespace="shop")


def test_helm_args_install_into_the_litmus_namespace() -> None:
    args = litmus_helm_args("litmus", "chart.tgz", {"a.b": "1"})
    assert args[:5] == ["helm", "upgrade", "--install", "litmus", "chart.tgz"]
    assert args[5:7] == ["--namespace", "litmus"]
    assert "--create-namespace" in args
    assert args[-2:] == ["--set", "a.b=1"]


def _result(phase: str, verdict: str, targets: list[dict] | None = None, **extra: Any) -> dict:
    status: dict[str, Any] = {"experimentStatus": {"phase": phase, "verdict": verdict, **extra}}
    if targets is not None:
        status["history"] = {"targets": targets}
    return {"status": status}


def test_pass_with_an_injection_succeeds() -> None:
    result = _result("Completed", "Pass", [{"name": "inv-1", "chaosStatus": "targeted"}])
    assert litmus_outcome(result, injected=True) == ("succeeded", "")


def test_pass_without_an_injection_is_not_a_success() -> None:
    status, message = litmus_outcome(_result("Completed", "Pass"), injected=False)
    assert status == "failed"
    assert "ChaosInject" in message


def test_error_verdict_reports_the_reason() -> None:
    result = _result("Error", "Error", errorOutput={"reason": "no target pod found"})
    status, message = litmus_outcome(result, injected=False)
    assert status == "failed"
    assert "verdict Error" in message
    assert "no target pod found" in message


def test_a_target_left_injected_fails_even_with_pass() -> None:
    targets = [
        {"name": "inv-1", "chaosStatus": "reverted"},
        {"name": "inv-2", "chaosStatus": "injected"},
    ]
    status, message = litmus_outcome(_result("Completed", "Pass", targets), injected=True)
    assert status == "failed"
    assert "inv-2" in message and "inv-1" not in message


def test_inject_time_is_the_earliest_event() -> None:
    events = {
        "items": [
            {"firstTimestamp": "2026-12-20T11:31:25Z"},
            {"eventTime": "2026-12-20T11:31:21.500000Z"},
            {"lastTimestamp": "2026-12-20T11:31:30Z"},
        ]
    }
    assert first_inject_time(events) == pytest.approx(1797766281.5)
    assert first_inject_time({"items": []}) is None


def test_run_starts_at_the_inject_event_and_succeeds_on_pass(monkeypatch) -> None:
    applied: list[dict] = []
    monkeypatch.setattr(litmus, "kubectl_apply", lambda _c, doc: applied.append(doc))
    monkeypatch.setattr(
        litmus, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    done = _result("Completed", "Pass", [{"name": "inv-1", "chaosStatus": "targeted"}])
    objects = {"chaosresult": done, "chaosengine": {"status": {"engineStatus": "completed"}}}
    monkeypatch.setattr(
        litmus, "kubectl_get_json", lambda _c, kind, *_a, **_k: objects.get(kind, {})
    )
    engine = litmus.LitmusEngine(namespace="shop")
    inject_at = 2_000_000_000.0
    monkeypatch.setattr(
        engine, "_inject_events", lambda *_a: {"items": [{"eventTime": "2033-05-18T03:33:20Z"}]}
    )
    monkeypatch.setattr(engine, "_remove", lambda *_a, **_k: "")
    monkeypatch.setattr(litmus.time, "time", lambda: inject_at - 5)
    result = engine.run_experiment(SimpleNamespace(env={}), _exp())
    assert applied and applied[0]["kind"] == "ChaosEngine"
    assert result.status == "succeeded"
    assert result.injected_at == pytest.approx(inject_at)
    assert result.started_at == pytest.approx(inject_at)


def test_the_fault_ends_at_the_final_result_not_after_cleanup(monkeypatch) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr(litmus, "kubectl_apply", lambda *_a, **_k: None)
    monkeypatch.setattr(
        litmus, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    done = _result("Completed", "Pass", [{"name": "inv-1", "chaosStatus": "targeted"}])
    monkeypatch.setattr(litmus, "kubectl_get_json", lambda *_a, **_k: done)
    engine = litmus.LitmusEngine(namespace="shop")
    monkeypatch.setattr(
        engine, "_inject_events", lambda *_a: {"items": [{"eventTime": "1970-01-01T00:16:40Z"}]}
    )

    def slow_remove(*_a: Any, **_k: Any) -> str:
        clock["now"] += 20
        return ""

    monkeypatch.setattr(engine, "_remove", slow_remove)
    monkeypatch.setattr(litmus.time, "time", lambda: clock["now"])
    result = engine.run_experiment(SimpleNamespace(env={}), _exp())
    assert result.status == "succeeded"
    assert result.finished_at == pytest.approx(1_000.0)


def test_prepull_pod_uses_the_experiment_image() -> None:
    pod = litmus.prepull_pod()
    assert pod["metadata"]["namespace"] == "litmus"
    container = pod["spec"]["containers"][0]
    assert container["image"] == f"docker.io/litmuschaos/go-runner:{litmus.LITMUS_VERSION}"
    assert container["imagePullPolicy"] == "IfNotPresent"
    assert pod["spec"]["restartPolicy"] == "Never"


def test_an_engine_that_cannot_be_removed_fails_the_experiment(monkeypatch) -> None:
    monkeypatch.setattr(litmus, "kubectl_apply", lambda *_a, **_k: None)
    monkeypatch.setattr(
        litmus, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    done = _result("Completed", "Pass", [{"name": "inv-1", "chaosStatus": "targeted"}])
    objects = {"chaosresult": done, "chaosengine": {"status": {"engineStatus": "completed"}}}
    monkeypatch.setattr(
        litmus, "kubectl_get_json", lambda _c, kind, *_a, **_k: objects.get(kind, {})
    )
    engine = litmus.LitmusEngine(namespace="shop")
    monkeypatch.setattr(
        engine, "_inject_events", lambda *_a: {"items": [{"eventTime": "2026-12-20T11:31:21Z"}]}
    )
    monkeypatch.setattr(engine, "_remove", lambda *_a, **_k: "ChaosEngine x was not removed")
    result = engine.run_experiment(SimpleNamespace(env={}), _exp())
    assert result.status == "failed"
    assert "not removed" in result.message
