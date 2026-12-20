# Architecture

`chaos-ci-runner` is a thin Python orchestrator over existing CNCF tools.
Everything heavy (the cluster, the chaos primitives, Helm releases) is
delegated. The code decides what to inject, when a fault counts as
injected, which samples belong to which fault, and what the result
means.

## Components

| Module | Responsibility |
|---|---|
| `config` | pydantic v2 schema for `chaos.yaml` (`extra: forbid`); expands catalog templates into engine specs at load time. |
| `discover` | Static resilience checks (CCR001-CCR009), dependency map from container env, starter `chaos.yaml`, manifest loading (file, directory, kustomization). |
| `catalog` | Fault templates: Chaos Mesh kind and spec, what each fault exercises, hardening steps. `docs/fault-catalog.md` is generated from it. |
| `cluster` | k3d cluster lifecycle (`up` / `down`), with `cluster.agents` worker nodes; waits until every node is Ready. |
| `shell` | The only place that calls subprocess (kubectl, helm, k3d). |
| `engines.base` | `ChaosEngine` protocol, `ExperimentResult`, kubectl helpers. |
| `engines.chaos_mesh` | Lean Helm install, daemon patch for nft kernels, apply, injection check, removal with finalizer handling. |
| `engines.litmus` | Litmus operator install (Helm), one ChaosEngine per experiment, injection from `ChaosInject` events, verdict from the ChaosResult. |
| `engines.kubernetes` | Node drain with kubectl: node choice, cordon, Eviction-API drain, hold, uncordon. |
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
    E --> H["hold duration_s; remove; wait for the engine to undo it"]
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

**Install.** Two Helm releases in the `litmus` namespace: the
`litmus-core` 3.31.1 chart (chaos-operator, CRDs) and the
`kubernetes-chaos` 3.33.0 chart (ChaosExperiments plus the
`k8s-chaos-admin` service account), both from the litmus-helm release
assets. Images come from Docker Hub at 3.33.0, with containerd and
k3s's socket configured for helper-based experiments. A throwaway pod
pre-pulls `go-runner` (every experiment and helper pod uses it) while
the application deploys. All litmus Deployments are awaited once.

**Inject.** Each experiment is one ChaosEngine in `litmus` targeting
`appns` (the run namespace unless `APP_NAMESPACE` is set), `applabel`,
and `appkind` (`APP_KIND`, default `deployment`), with
`TOTAL_CHAOS_DURATION`, `CHAOS_INTERVAL` (half the duration),
`FORCE=false`, and the remaining `params` as env. A stale ChaosResult
of the same name is deleted first. Injection time is the first
`ChaosInject` event on the engine. The runner and experiment pods take
10-25 seconds to start, and samples from that time say nothing about
the fault, so the experiment's window starts at that event.

**Finish.** The experiment ends when its ChaosResult reaches a final
phase. Litmus writes it after the last injection is over and any
helper has reverted it; the operator's status update and engine
cleanup after that are not part of the window. Success needs verdict
`Pass`, a `ChaosInject` event, and no target still `injected`. On
timeout the engine is set to `engineState: stop` before deletion; an
engine that cannot be deleted fails the experiment.

## Kubernetes engine (node drain)

Picks the node to drain from where the target's pods run: worker nodes
before the control plane, then the node with most target pods. It
refuses when fewer than two schedulable nodes exist, because the
evicted pods would have nowhere to go. Then `kubectl cordon`,
`kubectl drain --ignore-daemonsets --delete-emptydir-data --force
--timeout=90s` (the Eviction API, so PodDisruptionBudgets are honored),
a hold for `duration_s`, and `kubectl uncordon` in a `finally`. A
drain that a PDB blocks still counts as injected (the node was
cordoned and drained as far as the PDB allowed), and the message says
so. A node still cordoned afterwards fails the experiment. The fault
ends at the uncordon; the engine then waits (up to 90 s, outside the
window) for every Deployment in the cluster to be Available again,
because the drain also moved whatever else ran on that node, chaos
controllers included.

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
