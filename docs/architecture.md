# Architecture

`chaos-ci-runner` is a thin Python orchestrator over existing CNCF tools.
Everything heavy (the cluster, the chaos primitives, Helm releases) is
delegated. The code decides what to inject, when a fault counts as
injected, which samples belong to which fault, and what the result
means.

## Components

| Module | Responsibility |
|---|---|
| `config` | pydantic v2 schema for `chaos.yaml` (`extra: forbid`); expands catalog templates into Chaos Mesh specs at load time. |
| `discover` | Static resilience checks (CCR001-CCR009), dependency map from container env, starter `chaos.yaml`, manifest loading (file, directory, kustomization). |
| `catalog` | Fault templates: Chaos Mesh kind and spec, what each fault exercises, hardening steps. `docs/fault-catalog.md` is generated from it. |
| `cluster` | k3d cluster lifecycle (`up` / `down`). |
| `shell` | The only place that calls subprocess (kubectl, helm, k3d). |
| `engines.base` | `ChaosEngine` protocol, `ExperimentResult`, kubectl helpers. |
| `engines.chaos_mesh` | Lean Helm install, daemon patch for nft kernels, apply, injection check, removal with finalizer handling. |
| `engines.litmus` | Experimental: ChaosHub experiments as Kubernetes Jobs, no operator. |
| `probes` | HTTP and PromQL sampling with per-sample timestamps; baseline / during / recovery windows; the settle wait between faults. |
| `analysis` | Attributes during-window samples to experiments; availability, latency percentiles, burn rate, time to recover, assertions; recommendations for failed faults. |
| `score` | Weighted probe-success resilience score (`weighted-probe-success/v1`). |
| `gate` | Pass/fail from experiment status, per-experiment breaches, baseline and recovery windows, steady-state return, minimum score. |
| `steady_state` | Recovery window versus this run's baseline. |
| `regression` | Score drop versus a previous report, and what moved. Treats a score model change as a new baseline. |
| `report` | `report.json` (schema 2), `report.md`, `junit.xml`. |
| `observability` | Optional Prometheus + kube-state-metrics Helm install. |
| `cli` | typer commands: `discover`, `catalog`, `validate`, `plan`, `schema`, `doctor`, `run`, `regression`, `version`. |

## Run flow

```mermaid
flowchart TD
    A["load chaos.yaml<br/>(templates rendered)"] --> S["static scan of the manifests"]
    S --> C["k3d cluster create"]
    C --> P["in parallel: install Chaos Mesh,<br/>apply + roll out the target,<br/>install Prometheus (optional)"]
    P --> U["warm-up: sample until every probe answers<br/>(samples discarded)"]
    U --> B["baseline window"]
    B -->|baseline breaches an SLO| K["all experiments skipped"]
    B --> D["start during-window probes (threads)"]
    D --> E["apply fault i; wait for injection"]
    E --> H["hold duration_s; delete; wait for Chaos Mesh to undo it"]
    H --> W["settle: wait until every probe is healthy"]
    W -->|more experiments| E
    W --> R["stop during probes; recovery window"]
    K --> X
    R --> X["analyze per experiment; score; gate; recommendations"]
    X --> O["report.json, report.md, junit.xml<br/>(diagnostics on failure)"]
    O --> Z["cluster delete; exit 0 / 1 / 2"]
```

## Attribution

Each probe sample records the time its request started. Experiment `i`
owns the samples from its start until its settle time, which is the
moment every probe again ends in a healthy streak (3 good HTTP samples,
1 PromQL), or `gate.recovery_timeout_s` after the fault was removed.
The next experiment starts only after that point, so windows never
overlap. A short, deep outage is judged on its own samples instead of
being averaged with the healthy minutes around it.

## Chaos Mesh engine

**Install.** `helm upgrade --install` of chart 2.8.10 from
`https://charts.chaos-mesh.org`, images from `ghcr.io`, one controller
replica, no leader election, no dashboard, no profiling, and the DNS
server only when a DNSChaos experiment exists. The containerd socket is
k3s's. There is no `--wait`. After the install, the chaos-daemon
DaemonSet's command is wrapped (JSON patch, idempotent) to select the
nft backend of `iptables`, and to shim `ebtables-legacy` to
`ebtables-nft` when the legacy broute table is unavailable. Then the
controller and daemon rollouts are awaited once.

**Inject.** The experiment's resource is applied, then polled every
second. It counts as injected when `AllInjected` is true or every
container record reports `injectedCount > 0`. It succeeds once it has
held for `duration_s`, or Chaos Mesh stops or pauses it after
injection. It fails if it is paused or stopped before injecting, or is
not injected within 30 seconds; the daemon's latest error per target
is added to the message.

**Remove.** `kubectl delete --wait=false`, then wait up to 30 seconds
for the object to be gone. Chaos Mesh's finalizer keeps it until every
target is recovered. If that does not happen, the finalizer is
force-cleaned so the run can continue, and the experiment fails: the
fault may still be in place.

## Litmus engine

Experimental. No operator or portal: `run_experiment` renders a single
`batch/v1` Job running `litmuschaos/go-runner -name <experiment>` with
the env vars the operator would set, plus a namespace, service account,
and ClusterRole, and watches the Job to completion. The self-test does
not exercise it.

## Probes

- HTTP: GET with `timeout_ms`. Good when the status is 200-399. Latency
  percentiles use nearest rank (`round(q * (n - 1))`) over successful
  samples only; failures count against availability.
- PromQL: instant query, must return a scalar or exactly one series.
  Good when the value is within `min` / `max`.
- Before the baseline, a warm-up samples every probe until it ends in a
  healthy streak (bounded by `target.ready_timeout_s`) and discards
  those samples: rollout status does not cover the NodePort path or the
  metrics pipeline.
- Baseline and recovery windows stop at `duration_s`. During-window
  probes run on background threads for the whole experiment phase, and
  the gate scores a snapshot taken at stop, so a request still in
  flight cannot change the result.

## Why Python

The heavy lifting is shelling out to `k3d`, `kubectl`, and `helm`, so
the language matters little there. Python keeps the orchestrator short,
and the example service and its tests use the standard library only.
