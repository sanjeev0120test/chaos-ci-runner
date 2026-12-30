# chaos-ci-runner

`chaos-ci-runner` tests how a Kubernetes application behaves when things
break, on every pull request. It deploys the application into a
throwaway k3d cluster inside the CI job, injects real faults with
[Chaos Mesh](https://chaos-mesh.org) (pods dying, dependencies slowing
down or disappearing, packet loss, CPU and memory pressure, clock skew),
Kubernetes itself (node drain), or [LitmusChaos](https://litmuschaos.io)
experiments, measures what users would have seen, and fails the build when the
application does not hold its SLOs. Each failure comes with what to
change.

It covers the whole chaos engineering loop in one command and one config
file:

```text
discover  ->  plan  ->  inject + observe  ->  analyze  ->  score  ->  gate  ->  harden  ->  regress
```

There is no shared cluster, no operator to pre-install, and no
scoreboard service. Results are a JSON report, a Markdown summary (PR
comment and job summary), and JUnit XML.

## Does it tell a resilient service from a fragile one?

The repository ships a two-service shop (`api` calls `inventory`) in two
builds of the same code. The hardened build uses timeouts, a retry with
backoff, a circuit breaker, a fallback, readiness that ignores
dependencies, and graceful shutdown. The fragile build turns those off
and runs one replica of each service. Both get the same five faults on a
two-node cluster and the same SLO: checkout answers 200 within 500 ms
p99 for 99% of requests. These numbers come from CI
([run 50625684008](https://github.com/sanjeev0120test/chaos-ci-runner/actions/runs/50625684008)):

| Fault (8 s each) | Hardened: availability, p99 | Fragile: availability, p99, time to recover |
|---|---|---|
| Kill an inventory pod | 100%, 6 ms | 85.7%, 6 ms, 3.0 s |
| Evict an api pod (graceful) | 100%, 13 ms | 97.1%, 4 ms, 2.2 s |
| Inventory 2 s slower (to api only) | 100%, 346 ms | 29.4%, 1009 ms, 7.5 s |
| All inventory pods down | 100%, 341 ms | 16.7%, 1009 ms, 8.1 s |
| Drain the node running inventory | 100%, 7 ms | 95.2%, 7 ms, 3.4 s |
| **Resilience score / gate** | **100 / pass** | **53.3 / fail** |

The fragile report names each broken assertion, the manifest findings
that explain it (one replica, no preStop hook), and the fixes. CI
requires the fragile run to fail with every fault injected. Otherwise a
red result could just mean the tooling broke. The fragile numbers vary
between runs because they depend on how a restart lines up with the
probe's samples. With four faults, scores from 41.7 to 58.3 were
observed; with five, 53.3 on both runs so far. Every run failed every
experiment. The hardened build has scored 100 on every run.

## Contents

- [What it gives each role](#what-it-gives-each-role)
- [Quick start](#quick-start)
- [The lifecycle, step by step](#the-lifecycle-step-by-step)
- [How results are measured](#how-results-are-measured)
- [Resilience score: definition and rationale](#resilience-score-definition-and-rationale)
- [Gate and regression](#gate-and-regression)
- [Fault catalog](#fault-catalog)
- [Writing chaos.yaml](#writing-chaosyaml)
- [Examples](#examples)
- [Reports](#reports)
- [CI: this repository and yours](#ci-this-repository-and-yours)
- [Running Chaos Mesh on GitHub-hosted runners](#running-chaos-mesh-on-github-hosted-runners)
- [Limitations](#limitations)
- [Command line](#command-line)
- [Repository map and local development](#repository-map-and-local-development)

## What it gives each role

**Application SRE and service owners** (the main audience):

- Tests the code that only runs when something is wrong: client
  timeouts, retries and backoff, circuit breakers, fallbacks, graceful
  shutdown, readiness semantics. Those paths rarely run in unit tests,
  and they are where incidents start.
- Reports each fault in SLO terms: availability against the target, p50,
  p95, and p99 latency, error-budget burn rate, and time to recover.
  Each value covers only the samples taken while that fault was active.
- A failed experiment tells you what broke ("checkout availability
  62.9%, SLO 99%"), the likely cause in your manifests ("runs 1
  replica"), and a checklist of fixes.
- Catches resilience regressions in review. Removing a timeout, making
  readiness call a dependency, or dropping to one replica is exactly
  the diff between the hardened and fragile shop, and the gate catches
  it.

**Infra SRE:**

- Validates platform-level guarantees with infrastructure faults: pod
  loss, container restarts, node drain, network delay, loss, and
  partition, CPU and memory pressure, and clock skew. Each tests
  replicas, PDBs, probes, resource requests and limits, and topology
  spread. Node drain runs on a real multi-node k3d cluster
  (`cluster.agents`) through the Eviction API, so PDBs are enforced
  the way `kubectl drain` enforces them in production.
- `discover` flags the same risks statically, before a cluster exists
  (nine checks, with the fault that would expose each one).
- Ships a Chaos Mesh install that works on current GitHub-hosted runner
  kernels, and documents what had to change
  ([below](#running-chaos-mesh-on-github-hosted-runners)).
- On failure, uploads a diagnostics bundle: events, chaos objects, and
  controller and daemon logs.

**Platform engineering architect:**

- A paved road: one reusable workflow and one `chaos.yaml` per service.
  Fault templates hide the Chaos Mesh CRD details, the schema is strict
  (unknown keys fail), and `chaos-ci-runner schema` gives editors JSON
  Schema validation.
- One scoring model for every team. It is versioned in each report, so
  changing the model never shows up as a fake regression.
- A stable contract for any CI system or dashboard: exit codes 0, 1, and
  2, `report.json` (schema 2), and JUnit XML.
- Per-service criticality tiers set the allowed score drop. Engines are
  adapters (Chaos Mesh, the LitmusChaos operator, and plain Kubernetes
  for node drain), all scored by the same model, and nothing touches a
  shared or production cluster.
- Predictable cost: one scenario takes 1.5 to 2.6 minutes on a standard
  GitHub-hosted runner, and scenarios run in parallel.

**The team:**

- Resilience bugs show up in a pull request, not in an incident review.
- One number with a written definition and a trend. Every lost point
  traces to a named fault and assertion.
- A shared vocabulary: each catalog fault names the resilience property
  it exercises and the fixes when it fails.

## Quick start

1. **Discover.** Point `discover` at your manifests (a file, a
   directory, or a kustomization):

   ```bash
   pip install git+https://github.com/sanjeev0120test/chaos-ci-runner
   chaos-ci-runner discover -m k8s/ -n my-namespace -o chaos.yaml
   ```

   It prints static resilience findings and writes a starter
   `chaos.yaml`. The starter has a pod-kill per workload, a delay and an
   outage for every service-to-service dependency it finds in container
   env vars, CPU stress on the entry service, and an HTTP probe per
   NodePort.

2. **Make the probes mean something.** Point each probe at a real
   user-facing endpoint and set `success_rate_pct` and `latency_p99_ms`
   from your SLOs. Without a probe, an experiment only proves the fault
   was injected.

3. **Check it without a cluster:**

   ```bash
   chaos-ci-runner validate --config chaos.yaml   # schema, names, namespaces
   chaos-ci-runner plan     --config chaos.yaml   # the exact Chaos Mesh objects
   ```

4. **Add the workflow** (`.github/workflows/chaos.yml`). Pin the
   reusable workflow to a release tag or a full commit SHA. `@main`
   remains valid for existing callers.

   ```yaml
   name: chaos
   on: [pull_request]
   jobs:
     chaos:
       # Prefer a release tag or 40-character commit SHA over @main.
       uses: sanjeev0120test/chaos-ci-runner/.github/workflows/chaos-reusable.yml@<release-tag-or-sha>
       with:
         config: ./chaos.yaml
         chaos_ci_runner_ref: <same-release-tag-or-sha>
   ```

5. **Read the PR comment.** It shows the verdict, the score, the impact
   of each fault, what to harden, and the steady-state comparison.
   Failures open with the reasons.

Start with one or two experiments, make them pass, then add more. A red
run then points at the change.

## The lifecycle, step by step

```mermaid
flowchart LR
    A["discover<br/>static checks +<br/>starter config"] --> B["validate / plan<br/>no cluster"]
    B --> C["prepare<br/>k3d + Chaos Mesh +<br/>app, in parallel"]
    C --> D["baseline<br/>steady state<br/>must hold"]
    D --> E["inject one fault<br/>probes sample<br/>throughout"]
    E --> F["remove, wait until<br/>healthy (settle)"]
    F -->|next fault| E
    F --> G["recovery window"]
    G --> H["analyze per fault<br/>score, gate"]
    H --> I["report: what broke,<br/>why, what to fix<br/>JSON, MD, JUnit"]
    I --> J["regression vs<br/>last green run"]
```

1. **Discover** (`chaos-ci-runner discover`) reads the manifests `run`
   will apply and reports these checks:

   | ID | Severity | Finding | Fault that exposes it |
   |---|---|---|---|
   | CCR001 | high | fewer than 2 replicas (HPA `minReplicas` counts) | pod-kill |
   | CCR002 | high | served container without a readinessProbe | pod-kill |
   | CCR003 | low | no livenessProbe | — |
   | CCR004 | medium | no CPU or memory requests | cpu-stress |
   | CCR005 | medium | no memory limit | memory-stress |
   | CCR006 | medium | 2+ replicas but no PodDisruptionBudget | node-drain |
   | CCR007 | low | replicas not spread across nodes or zones | node-drain |
   | CCR008 | medium | image not pinned (no tag, `latest`, no digest) | — |
   | CCR009 | low | served container without a preStop hook | pod-kill |

   These follow the production-readiness rules that kube-score and
   Polaris popularized, limited to the ones a chaos run can prove.
   `--fail-on high` turns findings into a CI gate. It also maps
   dependencies from `http://<service>[:port]` references in container
   env and writes the starter config.
2. **Validate and plan.** `validate` loads the schema and checks that
   manifest namespaces agree with `target.namespace`. `plan` prints the
   rendered Chaos Mesh objects, Litmus ChaosEngines, and drain plans.
3. **Prepare.** `run` creates a k3d cluster. Installing Chaos Mesh,
   deploying the application, and (optionally) installing Prometheus
   run in parallel, then `run` waits for every Deployment, StatefulSet,
   and DaemonSet to roll out. On CI, cluster creation takes 19 to 23
   seconds and this step 14 to 17 more.
4. **Baseline.** First, each probe samples until it answers (three good
   HTTP samples in a row), for up to `target.ready_timeout_s`. Those
   samples are discarded, because a finished rollout does not yet mean
   the NodePort path answers. Then every probe samples for
   `duration_s`. If the baseline already breaches an SLO, no fault is
   injected, every experiment is
   recorded as skipped, and the gate fails. Testing resilience from an
   unhealthy start proves nothing. This is the steady-state hypothesis
   check from the
   [Principles of Chaos Engineering](https://principlesofchaos.org),
   run before the method as in Chaos Toolkit.
5. **Inject, one fault at a time.** Probes sample continuously on
   background threads. For each experiment, `run` applies the Chaos
   Mesh object and confirms injection from its status records (every
   target must report `injectedCount > 0`). It holds for `duration_s`,
   deletes the object, and waits for Chaos Mesh to undo the fault.
   Litmus experiments start at the operator's first `ChaosInject` event
   and end at the final ChaosResult; a node drain cordons, drains, holds,
   and uncordons. Then
   it waits until every probe is healthy again (three consecutive good
   HTTP samples), up to `gate.recovery_timeout_s`, before the next
   fault starts.
6. **Recovery window.** After the last fault, probes run once more, and
   the result is compared with this run's own baseline.
7. **Analyze, score, gate** ([below](#how-results-are-measured)).
8. **Harden.** For every fault the service did not withstand, the
   report lists what broke, the static findings on the targeted
   workloads that explain it, and the catalog's hardening steps.
9. **Regress.** The score is compared with the last green run's report
   on the default branch.

The cluster is deleted at the end, including after errors, unless you
pass `--keep-cluster`.

To avoid registry rate limits, set `CHAOS_CI_PRELOAD_IMAGES` to a
space-separated list of images already in the local Docker daemon. They
are copied into the new cluster before any workload starts.

## How results are measured

Every probe sample records when its request started. An experiment owns
the samples from its start until it settled, meaning every probe was
healthy again after the fault was removed. Faults run one after
another, so windows never overlap and one fault's tail is never blamed
on the next fault.

For each experiment and probe:

| Measure | Definition |
|---|---|
| Availability | good samples / all samples in the experiment's window. HTTP is good when the status is 200–399 within `timeout_ms`. PromQL is good when the value is within `min` / `max`. |
| Latency p50, p95, p99 | nearest rank, `sorted[round(q * (n - 1))]`, over **successful** HTTP samples. Failures count against availability, not latency. |
| Error-budget burn rate | `(100 - availability) / (100 - SLO)`: how many times faster than allowed the error budget burned. 1.0 means exactly at budget. ([Google SRE Workbook, "Alerting on SLOs"](https://sre.google/workbook/alerting-on-slos/)) |
| Time to recover | from the first failed sample to the first sample of the healthy streak that closed the window. 0 if nothing failed. |

A fault window in CI holds tens of samples (8 s at 5 per second is
about 40), so its "p99" is close to the slowest request. That makes the
latency assertion stricter than a production p99, never looser. For a
statistically meaningful p99, probe faster or hold the fault longer
(100 or more samples).

Each experiment then has binary **assertions** per probe:

- availability met the SLO;
- p99 met the SLO (HTTP probes with `latency_p99_ms`);
- the probe recovered after the fault was removed, within
  `gate.recovery_timeout_s`.

An experiment **passes** when it was injected and every assertion held.

## Resilience score: definition and rationale

```text
score = sum(weight_i * probe_success_pct_i) / sum(weight_i)

probe_success_pct_i = 100 * assertions that held / assertions checked   (experiment i)
                    = 0    if the fault was skipped, never injected, or could not be removed
```

`weight` is each experiment's importance, 0 to 10 (default 10). The
model is recorded in every report as `weighted-probe-success/v1`.

Why this model:

- **It is the industry definition.** LitmusChaos computes its resilience
  score as the weighted average of each fault's probe success
  percentage, with weights 0–10. Harness Chaos Engineering uses the
  same model. Anyone who knows those tools can read the number.
- **No tuning constants.** Every lost point traces to a named
  experiment, probe, and assertion. The report lists "score points
  lost" per experiment, so 100 means every assertion held under every
  fault.
- **No credit without proof.** A fault that did not inject, or that
  Chaos Mesh could not undo, scores 0. A run cannot raise its score by
  not running an experiment.

What it replaced, and why: the previous score was
`60 * experiment_pass_rate + 25 * probe_success_rate + 15 * (1 - min(1, breaches/5))`.
It had three problems:

- The weights were arbitrary.
- 60 of the 100 points measured whether the Chaos Mesh object finished,
  which is a tooling signal, not a resilience one. On current runner
  kernels, network faults "finished" without ever injecting and earned
  full marks.
- Averaging probe success over the baseline, during, and recovery
  windows let a long healthy baseline hide a short total outage.

Reports carry `score.model`. `regression` treats a model change as a
new baseline, not a regression.

The score is not the gate. The gate checks absolute SLOs; the score
summarizes them and feeds the regression check.

## Gate and regression

`run` exits 1 (gate failed) when any of these hold:

1. An experiment did not succeed (`gate.min_pass_rate_pct`, default
   100). Not injected, not removable, or skipped all count as failures.
2. `gate.fail_on_probe_breach` (default true) and any assertion failed
   in any experiment's window, or the baseline or recovery window
   breached its SLO, or a window has no samples.
3. `gate.require_steady_state_return` (default true) and the recovery
   window did not come back to this run's baseline. That means success
   rate more than 10 points lower, or median HTTP latency at least
   100 ms and 50% slower. The comparison uses the median because a
   window of a few dozen samples has a p99 equal to its slowest
   request. The recovery window's p99 is still held to the SLO by
   rule 2.
4. `gate.min_resilience_score` is set and the score is below it.

`regression` compares the score with the last green report. The allowed
drop comes from `gate.max_score_drop`, or else from `gate.tier`:

| Tier | Max score drop |
|---|---:|
| `critical` | 2 |
| `standard` | 5 |
| `best-effort` | 15 |

It also prints what moved: experiments added, removed, or changed
status, probe windows that lost 5 or more success points, and p99 that
rose by at least 50 ms and 20%. A missing baseline is not a failure
(first run).

## Fault catalog

Use a template instead of a raw CRD spec:

```yaml
experiments:
  - name: inventory-slow
    template: network-delay
    selector: { app: inventory }          # pods in target.namespace
    args: { latency: 2s, to: { app: api } }
    duration_s: 15
    weight: 10                            # 0-10, importance in the score
```

| Template | Engine / kind | Exercises |
|---|---|---|
| `pod-kill` | PodChaos | redundancy, readiness gating, restart time (`grace_period_s` > 0 is a graceful eviction) |
| `pod-failure` | PodChaos | redundancy during a sustained instance outage (`mode: all` is a full dependency outage) |
| `container-kill` | PodChaos | process restart, startup time, sidecar independence |
| `network-delay` | NetworkChaos | client timeouts, latency budgets, pool sizing (`to` limits it to traffic toward one service) |
| `network-loss` | NetworkChaos | retries, retransmission tolerance, timeouts |
| `network-partition` | NetworkChaos | dependency outage handling, fallbacks, readiness independence |
| `http-error` | HTTPChaos | callers' error handling, retries, circuit breakers, fallbacks |
| `http-delay` | HTTPChaos | callers' timeouts, latency budgets, circuit breakers |
| `http-abort` | HTTPChaos | callers' handling of connection resets |
| `cpu-stress` | StressChaos | CPU headroom, throttling, autoscaling |
| `memory-stress` | StressChaos | memory limits, OOM behavior, restart recovery |
| `time-skew` | TimeChaos | token expiry, certificate checks, cache TTLs |
| `node-drain` | kubernetes / NodeDrain | PodDisruptionBudgets, spread across nodes, graceful shutdown, rescheduling (needs `cluster.agents` >= 1) |

Every Chaos Mesh template is injected and removed on real Chaos Mesh by
the `catalog` CI scenario; in the run above, all 12 injected within
0.2–1.3 seconds. `node-drain` runs in the `shop` and `shop-fragile`
scenarios on a two-node cluster. It picks a node that runs the target's
pods (workers before the control plane), cordons it, drains it with
`kubectl drain` (Eviction API, so PDBs hold), keeps it cordoned for
`duration_s`, and uncordons it. A node left cordoned fails the
experiment. Arguments, defaults, and the hardening steps per fault are in
[docs/fault-catalog.md](docs/fault-catalog.md), which is generated from
the code (`chaos-ci-runner catalog --format markdown`). Raw Chaos Mesh
specs (`kind:` + `spec:`) still work for anything the catalog does not
cover, and the report maps them to catalog entries where it can.

## Writing chaos.yaml

The shop's config, abbreviated
([full file](examples/shop/chaos.yaml)):

```yaml
cluster:
  agents: 1                                   # a second node, for node-drain
  port_mappings: ["30081:30081@server:0"]     # NodePort -> runner localhost

target:
  manifest: ./k8s                             # file, directory, or kustomization
  namespace: shop

steady_state:
  hypothesis: Checkout keeps answering 200 within 500 ms while ...
  http_probes:
    - name: checkout
      url: http://localhost:30081/checkout?sku=sku-1
      success_rate_pct: 99
      latency_p99_ms: 500
      timeout_ms: 2000

experiments:
  - name: inventory-pod-crash
    template: pod-kill
    selector: { app: inventory }
    duration_s: 8
  - name: inventory-outage
    template: pod-failure
    selector: { app: inventory }
    args: { mode: all }
    duration_s: 8
  - name: inventory-node-drain
    template: node-drain
    selector: { app: inventory }
    duration_s: 8

gate:
  tier: standard
  recovery_timeout_s: 20
  min_resilience_score: 90
```

Prometheus probes (PromQL with `min`/`max` bounds) are available with
`observability.prometheus: true`. Every field is described in
[docs/chaos-yaml-reference.md](docs/chaos-yaml-reference.md).

**LitmusChaos experiments.** Set `engine: litmus` to run a ChaosHub
experiment through the official Litmus operator (litmus-core 3.31.1
with the 3.33.0 `kubernetes-chaos` experiments, installed by `run`).
Each experiment becomes one ChaosEngine; `params` become the
experiment's environment variables
([full file](examples/shop/chaos.litmus.yaml)):

```yaml
experiments:
  - name: inventory-container-kill
    engine: litmus
    experiment: container-kill        # any pod-level ChaosHub experiment
    app_label: app=inventory          # in target.namespace
    duration_s: 10                    # TOTAL_CHAOS_DURATION
    params: { CHAOS_INTERVAL: "5" }   # optional env overrides
```

The experiment counts as injected only when the operator emits a
`ChaosInject` event, and it succeeds only on verdict `Pass` with no
target left injected. The same SLO assertions and score apply as for
Chaos Mesh.

## Examples

| Directory | What it shows |
|---|---|
| [`examples/shop`](examples/shop) | Application-level chaos. [`k8s/shop.py`](examples/shop/k8s/shop.py) (standard library only) implements per-attempt timeouts (150 ms), one retry with full-jitter backoff, a circuit breaker (opens after 5 consecutive failed calls, tries again after 2 s), a last-good-answer fallback marked `degraded`, dependency-independent readiness, and a drain on SIGTERM. [`fragile/`](examples/shop/fragile) is a kustomize overlay that turns them off. `tests/test_shop_example.py` runs the real service code against a fake inventory. |
| [`examples/nginx`](examples/nginx) | Infrastructure faults (pod kill, network delay) against a stateless web server. |
| [`examples/catalog`](examples/catalog) | Every Chaos Mesh template once against the shop. An injection check, not a resilience verdict. |
| [`examples/shop/chaos.litmus.yaml`](examples/shop/chaos.litmus.yaml) | The hardened shop under LitmusChaos pod-delete and container-kill, run by the Litmus operator. |

Run the shop yourself (Linux with Docker, kubectl, Helm, and k3d):

```bash
chaos-ci-runner run --config examples/shop/chaos.yaml         # exit 0
chaos-ci-runner run --config examples/shop/chaos.fragile.yaml # exit 1
```

## Reports

`run` writes these to `--report-dir` (default `reports/`):

| File | Contents |
|---|---|
| `report.json` | Schema 2: experiments with `injected_at` / `settled_at`, probe windows, per-experiment `analysis`, `recommendations`, `static` findings, `gate`, `score` (with model and per-experiment parts), and `policy`. |
| `report.md` | Verdict and reasons, score and points lost per experiment, an experiment impact table, "What to harden", static findings, and the steady-state comparison. Posted as the PR comment and the job summary. |
| `junit.xml` | One test case per experiment plus one for the gate. Failures carry the broken assertions and the fixes, so CI test tabs show them. |
| `diagnostics/` | On a gate failure or infrastructure error: pods, events, chaos objects, and controller and daemon logs. |

## CI: this repository and yours

**Reusable workflow** for your repository:
[`chaos-reusable.yml`](.github/workflows/chaos-reusable.yml).
Pin that workflow to a release tag or a full commit SHA. `@main` still
works for existing callers.

| Input | Default | Meaning |
|---|---|---|
| `config` | required | relative path to `chaos.yaml` in the caller repository (`[A-Za-z0-9._/-]+`, no `..`, no leading `/`) |
| `chaos_ci_runner_ref` | `main` | `main`, a `vX.Y.Z` tag, or a 40-character commit SHA of this package |
| `report_dir` | `reports` | relative directory for reports (same path rules as `config`) |
| `runner_os` | `ubuntu-latest` | `ubuntu-latest`, `ubuntu-24.04`, or `ubuntu-22.04` |
| `comment_on_pr` | `true` | upsert one PR comment with the report |

It runs `doctor`, then `run`. It downloads the last green
`chaos-report` artifact from the default branch, runs `regression`,
uploads `reports/` as `chaos-report`, and upserts the PR comment. It
needs `contents: read`, `actions: read`, and `pull-requests: write`. The
job timeout is 20 minutes. Other CI systems can run the same commands;
the contract is the exit code plus the report files.

**This repository** has two workflows:

| Workflow | Runs on | What | Measured |
|---|---|---|---|
| [`ci`](.github/workflows/ci.yml) (required) | every PR and push | ruff, unit tests, CLI smoke (`catalog`, `validate` of every example, `discover --fail-on low` on the shop) | ~25 s job, ~45 s wall |
| [`self-test`](.github/workflows/self-test.yml) | runner, example, or workflow changes; every push to `main` | five parallel end-to-end jobs on real k3d with Chaos Mesh or Litmus | ~3 min wall |

The self-test scenarios:

| Scenario | Expectation | Job time |
|---|---|---|
| `nginx` | gate passes | 83 s |
| `shop` | gate passes, score 100 (two nodes, five faults including a drain) | 154 s |
| `shop-fragile` | gate **must fail**, with every fault injected | 150 s |
| `catalog` | all 12 Chaos Mesh templates inject and are removed | 130 s |
| `litmus` | hardened shop under Litmus pod-delete and container-kill; gate passes, score 100 | 137 s |

Every scenario fails if any experiment never injected its fault. The
passing scenarios also run `regression` against the last green run on
`main`.

What keeps it fast:

- Chaos Mesh, the application, and Prometheus install in parallel.
- Chaos Mesh 2.8.10 is installed lean: one controller, no leader
  election, no dashboard, no profiling, no DNS server unless a DNSChaos
  experiment needs it, and no `helm --wait` (readiness is checked once,
  at the end).
- Tool binaries are cached per version.
- The Litmus experiment image is pulled while the application deploys,
  and a Litmus experiment ends at its final ChaosResult, not after the
  operator's cleanup.
- Faults give up after 30 seconds without injection, instead of waiting
  out the whole budget.
- Scenarios run as a parallel matrix.
- `ci` installs with uv and cancels superseded runs.

Pinned tools: k3s `v1.36.8-k3s1`, kubectl `v1.36.8`, Helm `v3.22.2`,
k3d `v5.9.0`, and Chaos Mesh `2.8.10`. They live in
[`setup-cluster-tools`](.github/actions/setup-cluster-tools/action.yml),
the [`Dockerfile`](Dockerfile), and the config default.

## Running Chaos Mesh on GitHub-hosted runners

Current `ubuntu-latest` runners use 7.x kernels (`7.0.0-*-azure` and
`-aws`). Out of the box, Chaos Mesh network and HTTP faults fail there.
This project handles three problems:

1. **No legacy `ip_tables` module.** The chaos daemon uses
   `iptables-legacy`, so every NetworkChaos failed with "unable to set
   ip tables chains". After the Helm install, the daemon's command is
   wrapped to switch the `iptables` alternatives to the nft backend.
   The patch is a JSON patch on the DaemonSet and is idempotent.
2. **Modules cannot be loaded from inside k3d.** The k3d node container
   has no `/lib/modules`, so the daemon cannot `modprobe`. The
   `setup-cluster-tools` action loads `sch_netem`, the ipset and TPROXY
   matches, and `ebtables` / `ebtable_broute` / `ebt_redirect` on the
   runner host. If any are missing it installs
   `linux-modules-extra-$(uname -r)`, and it warns about modules that
   are still unavailable.
3. **False success.** Chaos Mesh sets the phase to `Stop` when the
   duration elapses, even if nothing was injected. The engine counts an
   experiment as succeeded only after every target reports an
   injection. It appends the daemon's own error (for example
   `netem missing`) to the failure message, and fails an experiment
   whose fault Chaos Mesh could not undo.

## Limitations

- **HTTPChaos measures the proxy as well as your code.** The `http-*`
  templates put chaos-tproxy in front of the container port, and
  kubelet probes go through it. On GitHub-hosted runners the proxy
  handled only part of the new connections; the rest timed out,
  kubelet probes included. The target was restarted mid-fault, the
  proxy exited with it, and the port stayed redirected to nothing. The templates do inject (the `catalog` scenario checks
  that), but the shop uses `network-delay` with `to` and `pod-failure`
  for its dependency faults because those measure the caller cleanly.
- **A CI cluster is not production.** One or two k3s nodes on one
  machine, small workloads, synthetic probe traffic (5 requests per
  second in the examples). This finds missing resilience patterns and
  regressions early. It does not replace load tests or game days on
  real infrastructure, and it must not be pointed at a production
  cluster.
- **Zone loss and kernel faults are out of scope.** k3d nodes are
  containers on one host, so there is no real zone and no separate
  kernel. Node drain is covered; zone spread is still only checked
  statically (CCR007).
- **Litmus network faults are not scoped to one dependency.** Without a
  service mesh, Litmus's `DESTINATION_HOSTS` does not resolve to pod
  IPs, so `pod-network-latency` and friends hit all of the target's
  traffic, kubelet probes included. Use the Chaos Mesh templates with
  `to` for dependency faults. Litmus windows are also longer than
  `duration_s`: Litmus repeats the fault every `CHAOS_INTERVAL` and
  checks that the targets recovered before it writes the result. In CI,
  a 10 s experiment had a 22–25 s window from the first injection to
  recovery, against 8–10 s for an 8 s Chaos Mesh fault, so the same
  number of failed requests weighs less.
- **The score summarizes the probes you write.** A run with weak probes
  scores high. `discover`'s starter config says so in its header.

## Command line

| Command | Cluster? | What it does |
|---|---|---|
| `discover -m PATH [-n NS] [-o chaos.yaml] [--fail-on high]` | no | Static findings, dependency map, starter config. `--format json` for tooling. |
| `catalog [--format text\|json\|markdown]` | no | The fault templates and their arguments. |
| `validate --config chaos.yaml` | no | Schema, names, and namespace agreement with the manifests. |
| `plan --config chaos.yaml` | no | The Chaos Mesh objects, Litmus ChaosEngines, and drain plans `run` would apply. |
| `schema` | no | JSON Schema for `chaos.yaml`. |
| `doctor` | no | Checks Docker (the daemon must answer), kubectl, Helm, and k3d. |
| `run --config chaos.yaml [-o reports] [--keep-cluster] [-v]` | yes | The full pipeline. |
| `regression --current R.json --baseline B.json [--config chaos.yaml \| --max-drop N]` | no | Score drop against a baseline, plus what moved. |
| `version` | no | Prints the package version. |

Exit codes for `run`, `regression`, and `discover --fail-on`:

| Code | Meaning |
|---:|---|
| 0 | passed (or no baseline yet for `regression`) |
| 1 | gate failed, score dropped too far, or findings at or above `--fail-on` |
| 2 | invalid config, missing tool, or an infrastructure error |

## Repository map and local development

```text
chaos_ci_runner/
  cli.py              commands and the run sequence
  config.py           chaos.yaml schema (pydantic v2, extra: forbid)
  discover.py         static checks, dependency map, starter config
  catalog.py          fault templates -> engine specs, hardening steps
  cluster.py          k3d up / down, multi-node readiness
  engines/chaos_mesh.py   install, inject, verify, remove (+ runner fixes)
  engines/litmus.py   Litmus operator install, ChaosEngine, verdicts
  engines/kubernetes.py   node drain: cordon, Eviction-API drain, uncordon
  probes.py           HTTP and PromQL sampling, settle wait
  analysis.py         per-experiment SLIs, assertions, recommendations
  score.py            weighted probe-success score
  gate.py             pass/fail
  steady_state.py     recovery versus this run's baseline
  regression.py       score diff and what moved
  report.py           report.json, report.md, junit.xml
  observability.py    optional Prometheus install
examples/             shop (hardened + fragile), nginx, catalog
docs/                 architecture, chaos.yaml reference, fault catalog, roadmap
tests/                unit tests, including the shop's resilience patterns
```

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
ruff check chaos_ci_runner tests examples && ruff format --check chaos_ci_runner tests examples
pytest -q
chaos-ci-runner validate --config examples/shop/chaos.yaml
chaos-ci-runner plan --config examples/shop/chaos.yaml
```

Python 3.11+. `run` needs Linux with Docker, kubectl, Helm, and k3d.
Everything else runs anywhere. The `Dockerfile` pins the same CLIs and
expects the host Docker socket, because k3d creates the cluster on the
host daemon.

Further reading: [architecture](docs/architecture.md),
[chaos.yaml reference](docs/chaos-yaml-reference.md),
[fault catalog](docs/fault-catalog.md), [roadmap](docs/roadmap.md)
