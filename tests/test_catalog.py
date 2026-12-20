"""Fault catalog rendering and chaos.yaml template expansion."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from chaos_ci_runner.catalog import (
    CHAOS_MESH_KINDS,
    FAULTS,
    LITMUS_EQUIVALENTS,
    catalog_markdown,
    fault_for,
    render,
)
from chaos_ci_runner.config import load_config

REQUIRED = {
    "container-kill": {"container": "app"},
    "network-partition": {"to": {"app": "db"}},
    "http-error": {"port": 8080},
    "http-delay": {"port": 8080},
    "http-abort": {"port": 8080},
}


def test_litmus_equivalents_name_catalog_faults() -> None:
    assert set(LITMUS_EQUIVALENTS.values()) <= set(FAULTS)


@pytest.mark.parametrize(
    "template", sorted(n for n, f in FAULTS.items() if f.engine == "chaos-mesh")
)
def test_every_chaos_mesh_template_renders_a_valid_spec(template: str) -> None:
    kind, spec = render(
        template,
        selector={"app": "api"},
        namespace="shop",
        args=REQUIRED.get(template, {}),
    )
    assert kind in CHAOS_MESH_KINDS
    assert spec["selector"] == {"namespaces": ["shop"], "labelSelectors": {"app": "api"}}
    assert spec["mode"] in ("one", "all")
    assert FAULTS[template].hardening
    assert fault_for(kind, spec) is FAULTS[template]


def test_http_error_replaces_the_status_code() -> None:
    kind, spec = render(
        "http-error",
        selector={"app": "inventory"},
        namespace="shop",
        args={"port": "8080", "path": "/items/*", "code": 500},
    )
    assert kind == "HTTPChaos"
    assert spec["target"] == "Response"
    assert spec["port"] == 8080
    assert spec["path"] == "/items/*"
    assert spec["replace"] == {"code": 500}
    assert "method" not in spec


def test_partition_targets_the_other_side() -> None:
    _, spec = render(
        "network-partition",
        selector={"app": "api"},
        namespace="shop",
        args={"to": {"app": "inventory"}},
    )
    assert spec["action"] == "partition"
    assert spec["direction"] == "both"
    assert spec["target"]["selector"]["labelSelectors"] == {"app": "inventory"}


def test_delay_can_be_limited_to_traffic_towards_one_service() -> None:
    _, everywhere = render("network-delay", selector={"app": "db"}, namespace="shop", args={})
    assert "target" not in everywhere
    _, towards_api = render(
        "network-delay",
        selector={"app": "inventory"},
        namespace="shop",
        args={"latency": "2s", "to": {"app": "api"}},
    )
    assert towards_api["delay"]["latency"] == "2s"
    assert towards_api["direction"] == "to"
    assert towards_api["target"] == {
        "mode": "all",
        "selector": {"namespaces": ["shop"], "labelSelectors": {"app": "api"}},
    }


@pytest.mark.parametrize(
    ("template", "args", "message"),
    [
        ("http-error", {}, "arg `port` is required"),
        ("pod-kill", {"latency": "1s"}, "unknown arg"),
        ("pod-kill", {"mode": "most"}, "mode must be one of"),
        ("pod-kill", {"mode": "fixed"}, "needs `value`"),
        ("http-error", {"port": "eighty"}, "must be an integer"),
        ("network-partition", {"to": {}}, "non-empty mapping"),
        ("nope", {}, "unknown template"),
    ],
)
def test_bad_template_args_fail_with_a_precise_message(
    template: str, args: dict, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        render(template, selector={"app": "api"}, namespace="ns", args=args)


def test_template_needs_a_selector() -> None:
    with pytest.raises(ValueError, match="selector"):
        render("pod-kill", selector={}, namespace="ns", args={})


def _config(tmp_path: Path, experiment: dict) -> Path:
    path = tmp_path / "chaos.yaml"
    path.write_text(
        yaml.safe_dump(
            {"target": {"manifest": "m.yaml", "namespace": "shop"}, "experiments": [experiment]}
        ),
        encoding="utf-8",
    )
    return path


def test_config_expands_a_template(tmp_path: Path) -> None:
    cfg = load_config(
        _config(
            tmp_path,
            {"name": "kill-api", "template": "pod-kill", "selector": {"app": "api"}},
        )
    )
    exp = cfg.experiments[0]
    assert exp.engine == "chaos-mesh"
    assert exp.kind == "PodChaos"
    assert exp.spec["action"] == "pod-kill"
    assert exp.spec["selector"]["namespaces"] == ["shop"]


def test_normalized_config_with_rendered_spec_still_loads(tmp_path: Path) -> None:
    first = load_config(
        _config(tmp_path, {"name": "kill-api", "template": "pod-kill", "selector": {"app": "a"}})
    )
    dumped = first.experiments[0].model_dump(mode="json")
    again = load_config(_config(tmp_path, dumped))
    assert again.experiments[0].spec == first.experiments[0].spec


@pytest.mark.parametrize(
    ("experiment", "message"),
    [
        (
            {
                "name": "x",
                "template": "pod-kill",
                "selector": {"app": "a"},
                "spec": {"action": "pod-failure", "mode": "one"},
            },
            "not both",
        ),
        ({"name": "x", "selector": {"app": "a"}, "spec": {"action": "pod-kill"}}, "need a"),
        ({"name": "x", "kind": "PodChoas", "spec": {"action": "pod-kill"}}, "not a Chaos Mesh"),
        ({"name": "x", "template": "http-error", "selector": {"app": "a"}}, "port"),
        (
            {"name": "x", "engine": "litmus", "template": "pod-kill", "selector": {"a": "b"}},
            "chaos-mesh engine",
        ),
    ],
)
def test_config_rejects_bad_template_use(tmp_path: Path, experiment: dict, message: str) -> None:
    with pytest.raises((ValueError, ValidationError), match=message):
        load_config(_config(tmp_path, experiment))


def test_raw_specs_map_to_catalog_entries() -> None:
    assert fault_for("PodChaos", {"action": "pod-kill"}) is FAULTS["pod-kill"]
    assert fault_for("NetworkChaos", {"action": "delay"}) is FAULTS["network-delay"]
    assert fault_for("HTTPChaos", {"abort": True}) is FAULTS["http-abort"]
    assert fault_for("StressChaos", {"stressors": {"memory": {}}}) is FAULTS["memory-stress"]
    assert fault_for("IOChaos", {"action": "latency"}) is None


def test_fault_catalog_doc_matches_the_code() -> None:
    doc = Path(__file__).resolve().parents[1] / "docs" / "fault-catalog.md"
    assert doc.read_text(encoding="utf-8") == catalog_markdown(), (
        "docs/fault-catalog.md is stale; regenerate with "
        "`chaos-ci-runner catalog --format markdown > docs/fault-catalog.md`"
    )
