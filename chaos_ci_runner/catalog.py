"""Fault catalog: named experiment templates.

A template turns three lines of chaos.yaml into what its engine runs: a
complete Chaos Mesh custom resource, or for `node-drain` a node drain made
with the Kubernetes API:

    - name: inventory-errors
      template: http-error
      selector: {app: inventory}
      args: {port: 8080, code: 503}

Each fault names the resilience property it exercises and the hardening
steps to take when the service does not hold its SLO under it. The
report uses those steps as recommendations for failed experiments.

Every template here runs in the self-test workflow: the Chaos Mesh ones in
the `catalog` scenario, `node-drain` in the `shop` scenarios.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

# Chaos Mesh 2.8 chaos kinds (chaos-mesh.org/v1alpha1).
CHAOS_MESH_KINDS = frozenset(
    {
        "AWSChaos",
        "AzureChaos",
        "BlockChaos",
        "DNSChaos",
        "GCPChaos",
        "HTTPChaos",
        "IOChaos",
        "JVMChaos",
        "KernelChaos",
        "NetworkChaos",
        "PhysicalMachineChaos",
        "PodChaos",
        "StressChaos",
        "TimeChaos",
    }
)

_MODES = ("one", "all", "fixed", "fixed-percent", "random-max-percent")


@dataclass(frozen=True)
class Arg:
    type: type
    default: Any = None
    required: bool = False
    help: str = ""


@dataclass(frozen=True)
class Fault:
    name: str
    kind: str
    summary: str
    exercises: str
    hardening: tuple[str, ...]
    args: dict[str, Arg]
    build: Callable[[dict[str, Any]], dict[str, Any]]
    # (kind, action) pairs this fault also describes when written as a raw spec.
    matches: tuple[tuple[str, str], ...] = field(default=())
    engine: Literal["chaos-mesh", "kubernetes"] = "chaos-mesh"


_MODE_ARGS = {
    "mode": Arg(str, "one", help=f"which matching pods to hit: {', '.join(_MODES)}"),
    "value": Arg(str, None, help="count or percent for fixed / *-percent modes"),
}
_ALL_MODE_ARGS = {**_MODE_ARGS, "mode": Arg(str, "all", help=_MODE_ARGS["mode"].help)}
_TO_ARG = Arg(dict, None, help="label selector; only packets to these pods are affected")


def _http_target(a: dict[str, Any]) -> dict[str, Any]:
    spec: dict[str, Any] = {"port": a["port"], "path": a["path"]}
    if a.get("method"):
        spec["method"] = a["method"]
    return spec


FAULTS: dict[str, Fault] = {}


def _register(fault: Fault) -> None:
    FAULTS[fault.name] = fault


_register(
    Fault(
        name="pod-kill",
        kind="PodChaos",
        summary="Delete pods abruptly, like a node crash or an OOM kill.",
        exercises="redundancy, readiness gating, restart time",
        hardening=(
            "Run at least 2 replicas behind the Service.",
            "Add a readinessProbe so traffic only reaches pods that can serve.",
            "Add a PodDisruptionBudget (minAvailable >= 1).",
            "Handle SIGTERM and add a short preStop sleep so endpoints drain first.",
            "Spread replicas with topologySpreadConstraints across nodes and zones.",
        ),
        args={
            **_MODE_ARGS,
            "grace_period_s": Arg(int, 0, help="0 is a crash; >0 is a graceful eviction"),
        },
        build=lambda a: {"action": "pod-kill", "gracePeriod": a["grace_period_s"]},
        matches=(("PodChaos", "pod-kill"),),
    )
)
_register(
    Fault(
        name="pod-failure",
        kind="PodChaos",
        summary="Make pods unavailable for the whole duration (containers replaced by pause).",
        exercises="redundancy during a sustained instance outage",
        hardening=(
            "Run at least 2 replicas and keep readiness probes fast.",
            "Retry idempotent calls against another replica.",
            "Alert on ready replicas below the PodDisruptionBudget.",
        ),
        args=dict(_MODE_ARGS),
        build=lambda a: {"action": "pod-failure"},
        matches=(("PodChaos", "pod-failure"),),
    )
)
_register(
    Fault(
        name="container-kill",
        kind="PodChaos",
        summary="Kill one container inside the pod; the kubelet restarts it.",
        exercises="process restart, startup time, sidecar independence",
        hardening=(
            "Keep startup fast and add a startupProbe for slow boots.",
            "Do not keep state only in container memory.",
            "Make sidecars and the main container tolerate each other restarting.",
        ),
        args={**_MODE_ARGS, "container": Arg(str, required=True, help="container name")},
        build=lambda a: {"action": "container-kill", "containerNames": [a["container"]]},
        matches=(("PodChaos", "container-kill"),),
    )
)
_register(
    Fault(
        name="network-delay",
        kind="NetworkChaos",
        summary="Add latency to packets the selected pods send (all, or only to `to`).",
        exercises="client timeouts, latency budgets, thread and connection pool sizing",
        hardening=(
            "Set explicit client timeouts below the caller's own latency budget.",
            "Bound concurrency per dependency (bulkhead) so slow calls cannot exhaust workers.",
            "Use a circuit breaker so persistent slowness fails fast.",
        ),
        args={
            **_ALL_MODE_ARGS,
            "latency": Arg(str, "200ms", help="added delay, e.g. 200ms"),
            "jitter": Arg(str, "0ms", help="random variation around latency"),
            "to": _TO_ARG,
        },
        build=lambda a: {
            "action": "delay",
            "delay": {"latency": a["latency"], "jitter": a["jitter"], "correlation": "0"},
        },
        matches=(("NetworkChaos", "delay"),),
    )
)
_register(
    Fault(
        name="network-loss",
        kind="NetworkChaos",
        summary="Drop a percentage of packets the selected pods send (all, or only to `to`).",
        exercises="retries, TCP retransmission tolerance, timeouts",
        hardening=(
            "Retry idempotent calls with exponential backoff and full jitter.",
            "Cap retries with a retry budget so loss does not turn into a retry storm.",
            "Keep connect timeouts short so a lost SYN is retried quickly.",
        ),
        args={
            **_ALL_MODE_ARGS,
            "loss_pct": Arg(int, 30, help="percent of packets dropped"),
            "to": _TO_ARG,
        },
        build=lambda a: {
            "action": "loss",
            "loss": {"loss": str(a["loss_pct"]), "correlation": "0"},
        },
        matches=(("NetworkChaos", "loss"),),
    )
)
_register(
    Fault(
        name="network-partition",
        kind="NetworkChaos",
        summary="Cut traffic between the selected pods and the pods in `to`.",
        exercises="dependency outage handling, fallbacks, readiness independence",
        hardening=(
            "Wrap the dependency in a circuit breaker with a fallback response.",
            "Serve cached or degraded data instead of failing the whole request.",
            "Do not make readiness depend on a downstream service.",
        ),
        args={
            **_ALL_MODE_ARGS,
            "to": Arg(dict, required=True, help="label selector of the pods to cut off"),
            "direction": Arg(str, "both", help="to, from, or both"),
        },
        build=lambda a: {"action": "partition", "direction": a["direction"]},
        matches=(("NetworkChaos", "partition"),),
    )
)
_register(
    Fault(
        name="http-error",
        kind="HTTPChaos",
        summary="Replace the status code of HTTP responses the selected pods return.",
        exercises="callers' error handling, retries, circuit breakers, fallbacks",
        hardening=(
            "Retry 5xx on idempotent requests with backoff, within a retry budget.",
            "Open a circuit breaker after repeated failures and serve a fallback.",
            "Return a degraded response instead of propagating the error to users.",
        ),
        args={
            **_ALL_MODE_ARGS,
            "port": Arg(int, required=True, help="container port that serves HTTP"),
            "path": Arg(str, "*", help="request path to match, e.g. /items/*"),
            "method": Arg(str, None, help="HTTP method to match"),
            "code": Arg(int, 503, help="status code to return"),
        },
        build=lambda a: {
            "target": "Response",
            **_http_target(a),
            "replace": {"code": a["code"]},
        },
        matches=(("HTTPChaos", "replace"),),
    )
)
_register(
    Fault(
        name="http-delay",
        kind="HTTPChaos",
        summary="Delay HTTP requests before the selected pods handle them.",
        exercises="callers' timeouts, latency budgets, circuit breakers",
        hardening=(
            "Give every outbound call a timeout shorter than the caller's budget.",
            "Fail fast with a circuit breaker and serve a fallback.",
            "Bound in-flight calls per dependency so slow calls cannot exhaust workers.",
        ),
        args={
            **_ALL_MODE_ARGS,
            "port": Arg(int, required=True, help="container port that serves HTTP"),
            "path": Arg(str, "*", help="request path to match"),
            "method": Arg(str, None, help="HTTP method to match"),
            "delay": Arg(str, "1s", help="added delay, e.g. 1s"),
        },
        build=lambda a: {"target": "Request", **_http_target(a), "delay": a["delay"]},
        matches=(("HTTPChaos", "delay"),),
    )
)
_register(
    Fault(
        name="http-abort",
        kind="HTTPChaos",
        summary="Abort HTTP connections to the selected pods without a response.",
        exercises="callers' handling of connection resets",
        hardening=(
            "Retry idempotent requests on connection reset.",
            "Do not treat a reset as success; surface it as a dependency failure.",
        ),
        args={
            **_ALL_MODE_ARGS,
            "port": Arg(int, required=True, help="container port that serves HTTP"),
            "path": Arg(str, "*", help="request path to match"),
            "method": Arg(str, None, help="HTTP method to match"),
        },
        build=lambda a: {"target": "Request", **_http_target(a), "abort": True},
        matches=(("HTTPChaos", "abort"),),
    )
)
_register(
    Fault(
        name="cpu-stress",
        kind="StressChaos",
        summary="Burn CPU inside the selected pods.",
        exercises="CPU headroom, throttling under limits, autoscaling",
        hardening=(
            "Size CPU requests from load tests and leave headroom for spikes.",
            "Scale out on CPU or request rate with a HorizontalPodAutoscaler.",
            "Watch CPU throttling; a tight CPU limit adds latency before it adds errors.",
        ),
        args={
            **_MODE_ARGS,
            "workers": Arg(int, 1, help="stress workers"),
            "load": Arg(int, 80, help="percent load per worker"),
        },
        build=lambda a: {"stressors": {"cpu": {"workers": a["workers"], "load": a["load"]}}},
        matches=(("StressChaos", "cpu"),),
    )
)
_register(
    Fault(
        name="memory-stress",
        kind="StressChaos",
        summary="Allocate memory inside the selected pods.",
        exercises="memory limits, OOM behavior, restart recovery",
        hardening=(
            "Set the memory limit above the measured working set plus headroom.",
            "Make an OOM kill a fast restart, not a long outage (replicas, fast startup).",
            "Bound caches and buffers by size, not by count.",
        ),
        args={
            **_MODE_ARGS,
            "workers": Arg(int, 1, help="stress workers"),
            "size": Arg(str, "128MB", help="memory per worker, e.g. 128MB"),
        },
        build=lambda a: {"stressors": {"memory": {"workers": a["workers"], "size": a["size"]}}},
        matches=(("StressChaos", "memory"),),
    )
)
_register(
    Fault(
        name="time-skew",
        kind="TimeChaos",
        summary="Shift the wall clock seen by the selected containers.",
        exercises="token expiry, certificate checks, cache TTLs, scheduling",
        hardening=(
            "Use a monotonic clock for timeouts and durations.",
            "Allow clock-skew leeway when validating tokens and certificates.",
        ),
        args={**_MODE_ARGS, "offset": Arg(str, "-10m", help="signed duration, e.g. -10m")},
        build=lambda a: {"timeOffset": a["offset"], "clockIds": ["CLOCK_REALTIME"]},
        matches=(("TimeChaos", "time"),),
    )
)
_register(
    Fault(
        name="node-drain",
        kind="NodeDrain",
        summary=(
            "Cordon and drain the node running the selected pods through the Eviction API, "
            "like node maintenance or autoscaler scale-down; uncordon after the duration."
        ),
        exercises="replicas across nodes, PodDisruptionBudgets, graceful shutdown, rescheduling",
        hardening=(
            "Run at least 2 replicas and spread them with topologySpreadConstraints on "
            "kubernetes.io/hostname.",
            "Add a PodDisruptionBudget so a drain never evicts the last ready replica.",
            "Handle SIGTERM and add a preStop sleep so endpoints update before the pod stops.",
            "Keep startup and readiness fast so replacements on other nodes serve quickly.",
        ),
        args={},
        build=lambda a: {},
        engine="kubernetes",
    )
)

# ChaosHub experiments that inject the same fault as a catalog template, so
# a failed Litmus experiment gets the same hardening advice.
LITMUS_EQUIVALENTS = {
    "pod-delete": "pod-kill",
    "container-kill": "container-kill",
    "pod-network-latency": "network-delay",
    "pod-network-loss": "network-loss",
    "pod-network-partition": "network-partition",
    "pod-http-status-code": "http-error",
    "pod-http-latency": "http-delay",
    "pod-http-reset-peer": "http-abort",
    "pod-cpu-hog": "cpu-stress",
    "pod-memory-hog": "memory-stress",
    "node-drain": "node-drain",
}


def _coerce(fault: str, name: str, arg: Arg, value: Any) -> Any:
    if arg.type is int:
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError(f"template {fault}: arg `{name}` must be an integer")
        try:
            return int(value)
        except ValueError:
            raise ValueError(f"template {fault}: arg `{name}` must be an integer") from None
    if arg.type is str:
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            raise ValueError(f"template {fault}: arg `{name}` must be a string")
        return str(value)
    if arg.type is dict:
        if not isinstance(value, dict) or not value:
            raise ValueError(f"template {fault}: arg `{name}` must be a non-empty mapping")
        return {str(k): str(v) for k, v in value.items()}
    return value


def resolve_args(fault: Fault, given: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(given) - set(fault.args))
    if unknown:
        raise ValueError(
            f"template {fault.name}: unknown arg(s) {', '.join(unknown)}; "
            f"accepted: {', '.join(sorted(fault.args))}"
        )
    out: dict[str, Any] = {}
    for name, arg in fault.args.items():
        if name in given and given[name] is not None:
            out[name] = _coerce(fault.name, name, arg, given[name])
        elif arg.required:
            raise ValueError(f"template {fault.name}: arg `{name}` is required")
        else:
            out[name] = arg.default
    mode = out.get("mode")
    if mode is not None and mode not in _MODES:
        raise ValueError(f"template {fault.name}: mode must be one of {', '.join(_MODES)}")
    if mode in ("fixed", "fixed-percent", "random-max-percent") and not out.get("value"):
        raise ValueError(f"template {fault.name}: mode {mode} needs `value`")
    return out


def render(
    template: str,
    *,
    selector: dict[str, str],
    namespace: str,
    args: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Return (kind, spec) for a template, in the shape its engine runs."""
    fault = FAULTS.get(template)
    if fault is None:
        raise ValueError(f"unknown template {template!r}; available: {', '.join(sorted(FAULTS))}")
    if not selector:
        raise ValueError(f"template {template}: `selector` (pod labels) is required")
    resolved = resolve_args(fault, args)
    if fault.engine != "chaos-mesh":
        target = {"selector": {"namespaces": [namespace], "labelSelectors": dict(selector)}}
        return fault.kind, {**target, **fault.build(resolved)}
    spec: dict[str, Any] = {
        "mode": resolved.get("mode", "one"),
        "selector": {"namespaces": [namespace], "labelSelectors": dict(selector)},
    }
    if resolved.get("value"):
        spec["value"] = resolved["value"]
    spec.update(fault.build(resolved))
    if resolved.get("to"):
        spec["target"] = {
            "mode": "all",
            "selector": {"namespaces": [namespace], "labelSelectors": resolved["to"]},
        }
        spec.setdefault("direction", "to")
    return fault.kind, spec


def _arg_doc(name: str, arg: Arg) -> str:
    if arg.required:
        return f"`{name}` (required)"
    if arg.default is None:
        return f"`{name}`"
    return f"`{name}`={arg.default}"


def catalog_json() -> list[dict[str, Any]]:
    return [
        {
            "template": f.name,
            "engine": f.engine,
            "kind": f.kind,
            "summary": f.summary,
            "exercises": f.exercises,
            "hardening": list(f.hardening),
            "args": {
                name: {
                    "type": arg.type.__name__,
                    "default": arg.default,
                    "required": arg.required,
                    "help": arg.help,
                }
                for name, arg in f.args.items()
            },
        }
        for f in FAULTS.values()
    ]


def catalog_markdown() -> str:
    """The fault catalog as Markdown; docs/fault-catalog.md is this output."""
    lines = [
        "# Fault catalog",
        "",
        "<!-- Generated by `chaos-ci-runner catalog --format markdown`. Do not edit. -->",
        "",
        "Use any entry as `template:` in `chaos.yaml`. `selector` picks pods by label in",
        "`target.namespace`; `args` tune the fault. Every template runs in the self-test",
        "workflow, which fails unless each one injects and is removed again: the Chaos",
        "Mesh templates in the `catalog` scenario, `node-drain` in the `shop` scenarios.",
        "`node-drain` needs a second node (`cluster.agents: 1`).",
        "",
        "```yaml",
        "experiments:",
        "  - name: inventory-slow",
        "    template: network-delay",
        "    selector: {app: inventory}",
        "    args: {latency: 2s, to: {app: api}}",
        "    duration_s: 15",
        "```",
        "",
        "The `http-*` templates put a proxy (chaos-tproxy) in front of the container",
        "port, so the kubelet's probes go through it too. On GitHub-hosted runners that",
        "proxy dropped part of the connections, probes failed, and a container restart",
        "during the fault left the port pointing at a proxy that had exited. Give the",
        "target probes with headroom, or use `network-delay` / `network-partition` with",
        "`to` when you need the caller-side effect without that coupling.",
        "",
        "| template | engine / kind | simulates | exercises | args |",
        "|---|---|---|---|---|",
    ]
    for f in FAULTS.values():
        args = ", ".join(_arg_doc(n, a) for n, a in f.args.items()) or "none"
        lines.append(f"| `{f.name}` | {f.engine} {f.kind} | {f.summary} | {f.exercises} | {args} |")
    lines += ["", "## Hardening when a fault breaks the SLO", ""]
    for f in FAULTS.values():
        lines.append(f"### `{f.name}`")
        lines.append("")
        lines.extend(f"- {step}" for step in f.hardening)
        lines.append("")
    return "\n".join(lines)


def catalog_text() -> str:
    width = max(len(name) for name in FAULTS)
    rows = []
    for f in FAULTS.values():
        args = ", ".join(_arg_doc(n, a).replace("`", "") for n, a in f.args.items()) or "none"
        rows.append(f"{f.name:<{width}}  {f.kind:<12}  {f.summary}\n{'':<{width}}  args: {args}")
    return "\n".join(rows)


def fault_for(kind: str, spec: dict[str, Any] | None, template: str | None = None) -> Fault | None:
    """The catalog entry that describes an experiment, templated or raw."""
    if template:
        return FAULTS.get(template)
    spec = spec or {}
    if kind == "StressChaos":
        stressors = spec.get("stressors") or {}
        action = "cpu" if "cpu" in stressors else "memory" if "memory" in stressors else ""
    elif kind == "HTTPChaos":
        action = next((a for a in ("abort", "delay", "replace") if spec.get(a)), "")
    elif kind == "TimeChaos":
        action = "time"
    else:
        action = str(spec.get("action") or ("pod-kill" if kind == "PodChaos" else ""))
    for fault in FAULTS.values():
        if (kind, action) in fault.matches:
            return fault
    return None
