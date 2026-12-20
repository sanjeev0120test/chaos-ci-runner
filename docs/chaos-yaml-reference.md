# `chaos.yaml` reference

Authoritative schema is [`chaos_ci_runner/config.py`](../chaos_ci_runner/config.py)
(pydantic v2 with `extra: forbid` everywhere - typos are surfaced
immediately).

```yaml
cluster:           # optional
  image: rancher/k3s:v1.36.8-k3s1
  wait_timeout_s: 180
  agents: 0                # worker nodes; node-drain needs >= 1
  port_mappings: ["30080:30080@server:0"]

observability:     # optional (v2)
  prometheus: false        # set true to install prometheus + kube-state-metrics
  prometheus_node_port: 30090

target:            # required
  manifest: ./k8s/app.yaml
  namespace: default
  ready_timeout_s: 60

steady_state:      # optional
  http_probes:
    - name: api-health
      url: http://localhost:30080/healthz
      success_rate_pct: 99
      latency_p99_ms: 200
      duration_s: 15
      interval_ms: 200
      timeout_ms: 2000

  prometheus_probes:        # v2
    - name: pods-ready
      query: 'sum(kube_pod_status_ready{namespace="default", condition="true"})'
      min: 2
      success_rate_pct: 90
      duration_s: 20
      interval_ms: 2000

experiments:       # required, at least one
  - name: inventory-slow          # a catalog template (docs/fault-catalog.md)
    template: network-delay
    selector: { app: inventory }  # pod labels in target.namespace
    args: { latency: 2s, to: { app: api } }
    duration_s: 15
    weight: 10                    # 0-10, importance in the resilience score

  - name: pod-kill                # or a raw Chaos Mesh spec
    engine: chaos-mesh
    duration_s: 30
    kind: PodChaos       # default; override for NetworkChaos / StressChaos / etc.
    spec: { ... }        # raw Chaos Mesh CRD spec body

  - name: drain                   # node drain (kubernetes engine, template only)
    template: node-drain
    selector: { app: my-app }
    duration_s: 10

  - name: my-app-pod-delete
    engine: litmus
    duration_s: 10
    experiment: pod-delete            # ChaosHub experiment name
    app_label: app=my-app             # required for litmus
    params:                           # passed as env vars to the experiment
      CHAOS_INTERVAL: "5"
      APP_KIND: deployment            # moved into the ChaosEngine's appinfo

gate:
  tier: standard
  min_pass_rate_pct: 100
  fail_on_probe_breach: true
  recovery_timeout_s: 30
  min_resilience_score: 90
```

## Fields

### `cluster`

| field | default | meaning |
|---|---|---|
| `image` | `rancher/k3s:v1.36.8-k3s1` | k3s node image |
| `wait_timeout_s` | `180` | how long to wait for every node to be Ready |
| `agents` | `0` | k3d worker nodes (0-3), next to the server node. `node-drain` needs at least 1, so drained pods have a node to move to |
| `port_mappings` | `[]` | `k3d cluster create --port` values, checked at load. Example: `30080:30080@server:0`. Required if probes hit `localhost:<NodePort>`. |

### `target`

| field | required | meaning |
|---|---|---|
| `manifest` | yes | a manifest file, a directory of YAML files, or a kustomization directory (applied with `kubectl apply -k`). Relative paths are resolved next to this file, then from the working directory |
| `namespace` | no, default `default` | DNS-1123 label. Rollout status runs in this namespace. A namespaced manifest object whose `metadata.namespace` differs is a validate error |
| `ready_timeout_s` | no, default `60` | timeout for `kubectl rollout status` on each Deployment, StatefulSet, and DaemonSet, and then for every probe to start answering before the baseline |

### `steady_state`

| field | default | meaning |
|---|---|---|
| `hypothesis` | empty | steady-state hypothesis, copied into the report |

### `steady_state.http_probes`

| field | meaning |
|---|---|
| `name` | DNS-1123 label, unique across HTTP and Prometheus probes |
| `url` | URL to GET. Userinfo and query strings are redacted in logs |
| `success_rate_pct` | min acceptable percentage of HTTP 2xx/3xx |
| `latency_p99_ms` | max acceptable p99 latency in milliseconds |
| `duration_s` | how long the baseline / recovery windows run |
| `interval_ms` | gap between samples |
| `timeout_ms` | per-request timeout |

### `steady_state.prometheus_probes` (v2)

Requires `observability.prometheus: true`.

| field | meaning |
|---|---|
| `name` | DNS-1123 label, unique across HTTP and Prometheus probes |
| `query` | PromQL instant query; must return a scalar or exactly one series |
| `min` | optional lower bound for the value (sample fails if value < min) |
| `max` | optional upper bound for the value (sample fails if value > max) |
| `success_rate_pct` | min percentage of samples that must satisfy the bounds |
| `duration_s` | window duration |
| `interval_ms` | gap between PromQL queries |
| `timeout_ms` | per-query timeout |

At least one of `min` / `max` must be set.

### `experiments[]`

Common fields:

| field | meaning |
|---|---|
| `name` | unique DNS-1123 label. Duplicates are rejected because they would overwrite one Kubernetes object |
| `engine` | `chaos-mesh` (default), `litmus`, or `kubernetes`. With `template`, the engine comes from the template (`node-drain` is `kubernetes`); setting a different one is an error |
| `duration_s` | how long the fault is held after it is injected |
| `weight` | 0-10, default 10. The experiment's importance in the resilience score; 0 reports it without scoring it |

Templated experiments (Chaos Mesh and `node-drain`) and raw Chaos Mesh
specs use these fields; use either a template or a raw spec, not both:

| field | meaning |
|---|---|
| `template` | a fault from [the catalog](fault-catalog.md), e.g. `pod-kill`, `network-delay`, `pod-failure` |
| `selector` | with `template`: pod labels, matched in `target.namespace` (required) |
| `args` | with `template`: the template's arguments; unknown ones are rejected with the accepted list |
| `spec` | raw `spec` body of the Chaos Mesh CRD |
| `kind` | with `spec`: which Chaos Mesh kind (default `PodChaos`). Validated against the Chaos Mesh 2.8 kinds |

Litmus experiments:

| engine | required | meaning |
|---|---|---|
| `litmus` | `experiment` | ChaosHub experiment name |
| `litmus` | `app_label` | target selector, e.g. `app=nginx` |
| `litmus` | `params` (optional) | env vars for the experiment, on top of `TOTAL_CHAOS_DURATION` (= `duration_s`), `CHAOS_INTERVAL` (half of it), and `FORCE=false`. `APP_NAMESPACE` and `APP_KIND` are moved into the ChaosEngine's `appinfo` instead (defaults: `target.namespace`, `deployment`) |

The run installs the Litmus operator itself. The experiment is
injected when the operator emits a `ChaosInject` event, and succeeds on
verdict `Pass` with no target left injected. Pod-level experiments
(`pod-delete`, `container-kill`, `pod-cpu-hog`, ...) work as is.
Network experiments hit all of the target's traffic: without a service
mesh, `DESTINATION_HOSTS` cannot be narrowed to one service.

### `gate`

| field | default | meaning |
|---|---|---|
| `min_pass_rate_pct` | `100.0` | minimum share of experiments that succeeded. Success means the fault was injected, held, and removed; skipped, never injected, and not removable are failures |
| `fail_on_probe_breach` | `true` | fail on any SLO breach: an assertion that failed in an experiment's own window (availability, p99, recovered), a baseline or recovery window outside its SLO, or a window with no samples |
| `require_steady_state_return` | `true` | fail when recovery is more than 10 success points below this run's baseline, or the HTTP median is at least 100ms and 50% slower (the median, because a short window's p99 is one request; the recovery p99 is still held to its SLO) |
| `require_baseline_steady_state` | `true` | do not inject anything when the baseline already breaches an SLO; every experiment is recorded as skipped and the gate fails |
| `recovery_timeout_s` | `30` | after each fault is removed, wait up to this long for every probe to be healthy again (3 good HTTP samples, 1 PromQL) before the next fault. A probe that does not recover fails that experiment's `recovered` assertion |
| `halt_when_steady_state_lost` | `false` | skip later experiments once a during-window probe has breached its SLO |
| `min_resilience_score` | unset | fail when the resilience score is below this value (0-100) |
| `tier` | `standard` | `critical` (2 point drop), `standard` (5), or `best-effort` (15) |
| `max_score_drop` | from `tier` | points the score may fall versus the last green run |

## Tips

- Run `chaos-ci-runner discover -m <manifests> -o chaos.yaml` for a
  starter file, then edit the probes to hit real user-facing endpoints.
- Start with one experiment and a single probe. Make it pass and fail
  deliberately before adding more.
- Use `chaos-ci-runner validate --config chaos.yaml` to catch typos
  without spinning up a cluster.
- For Chaos Mesh, copy the `spec` directly from the
  [official examples](https://chaos-mesh.org/docs/) - the schema is
  pass-through.
- For Litmus, env-var names match the
  [ChaosHub experiment docs](https://hub.litmuschaos.io/).
