"""Steady-state probes.

A probe is a small repeated measurement of the target's health. Probes
run in three windows:

    * baseline   - before chaos starts
    * during     - while experiments run, in background threads
    * recovery   - after chaos stops, to verify steady state returns

A warm-up before the baseline waits until every probe answers; its
samples are discarded.

Every sample carries the wall-clock time its request started, so the
analysis module can attribute each sample to the experiment that was
active when it was taken.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

import requests

from chaos_ci_runner.config import HttpProbeSpec, PrometheusProbeSpec

log = logging.getLogger("chaos_ci_runner")

WindowName = Literal["warmup", "baseline", "during", "recovery"]
ProbeKind = Literal["http", "prometheus"]

# Consecutive good samples that count as "healthy again". Three HTTP
# samples rule out a single lucky request; one PromQL sample is already
# an aggregate over a scrape interval.
HTTP_RECOVERY_STREAK = 3
PROM_RECOVERY_STREAK = 1


def recovery_streak(kind: str) -> int:
    return HTTP_RECOVERY_STREAK if kind == "http" else PROM_RECOVERY_STREAK


@dataclass
class ProbeSample:
    ok: bool
    latency_ms: float
    status: int
    error: str = ""
    t: float = 0.0


def percentile(values: Sequence[float], q: float) -> float:
    """Index `round(q * (n - 1))` of the sorted values; 0 when empty."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, int(round(q * (len(ordered) - 1))))]


def healthy_tail(samples: Sequence[ProbeSample], streak: int) -> bool:
    """True when the last `streak` samples all succeeded."""
    return len(samples) >= streak and all(s.ok for s in samples[-streak:])


@dataclass
class ProbeWindow:
    probe: str
    window: WindowName
    kind: ProbeKind = "http"
    samples: list[ProbeSample] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    @property
    def total(self) -> int:
        with self._lock:
            return len(self.samples)

    @property
    def successes(self) -> int:
        with self._lock:
            return sum(1 for s in self.samples if s.ok)

    @property
    def success_rate_pct(self) -> float:
        total = self.total
        return 100.0 * self.successes / total if total else 0.0

    def record_sample(self, sample: ProbeSample) -> None:
        with self._lock:
            self.samples.append(sample)

    def record_value(self, value: float) -> None:
        with self._lock:
            self.values.append(value)

    def snapshot(self) -> ProbeWindow:
        """Copy the window so a late in-flight request cannot change the score."""
        with self._lock:
            return ProbeWindow(
                probe=self.probe,
                window=self.window,
                kind=self.kind,
                samples=list(self.samples),
                values=list(self.values),
            )

    def latency_percentile_ms(self, q: float) -> float:
        # Timeouts and error responses are availability misses. Counting
        # their wall time as latency makes one failed request look like
        # the service got slower.
        with self._lock:
            ok_ms = [s.latency_ms for s in self.samples if s.ok]
        return percentile(ok_ms, q)

    @property
    def latency_p50_ms(self) -> float:
        return self.latency_percentile_ms(0.50)

    @property
    def latency_p95_ms(self) -> float:
        return self.latency_percentile_ms(0.95)

    @property
    def latency_p99_ms(self) -> float:
        return self.latency_percentile_ms(0.99)

    @property
    def value_min(self) -> float:
        with self._lock:
            return min(self.values) if self.values else 0.0

    @property
    def value_max(self) -> float:
        with self._lock:
            return max(self.values) if self.values else 0.0

    @property
    def value_avg(self) -> float:
        with self._lock:
            return sum(self.values) / len(self.values) if self.values else 0.0

    def to_dict(self) -> dict:
        d: dict = {
            "probe": self.probe,
            "window": self.window,
            "kind": self.kind,
            "total": self.total,
            "successes": self.successes,
            "success_rate_pct": round(self.success_rate_pct, 3),
        }
        if self.kind == "http":
            d["latency_p50_ms"] = round(self.latency_p50_ms, 3)
            d["latency_p95_ms"] = round(self.latency_p95_ms, 3)
            d["latency_p99_ms"] = round(self.latency_p99_ms, 3)
        if self.kind == "prometheus":
            d["value_min"] = round(self.value_min, 6)
            d["value_max"] = round(self.value_max, 6)
            d["value_avg"] = round(self.value_avg, 6)
        return d


def redact_url(url: str) -> str:
    """Drop userinfo and query strings so probe logs cannot keep credentials."""
    parts = urlsplit(url)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.split("@", 1)[1]
    query = "***" if parts.query else ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def pause_until_next(
    end: float,
    interval_s: float,
    *,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait for the next sample, and never past `end`.

    Returns True when the window is already over.
    """
    remaining = end - now()
    if remaining <= 0:
        return True
    sleep(min(interval_s, remaining))
    return False


def http_sample(url: str, *, timeout_s: float) -> ProbeSample:
    """One GET. Status in [200, 400) is a success; anything else is a miss."""
    t0 = time.time()
    try:
        resp = requests.get(url, timeout=timeout_s)
    except requests.RequestException as e:
        return ProbeSample(
            ok=False, latency_ms=(time.time() - t0) * 1000.0, status=0, error=str(e), t=t0
        )
    return ProbeSample(
        ok=200 <= resp.status_code < 400,
        latency_ms=(time.time() - t0) * 1000.0,
        status=resp.status_code,
        t=t0,
    )


def _evaluate_prom_value(value: float, spec: PrometheusProbeSpec) -> bool:
    if math.isnan(value):
        return False
    if spec.max is not None and value > spec.max:
        return False
    return not (spec.min is not None and value < spec.min)


def _query_prometheus(base_url: str, query: str, *, timeout_s: float) -> float | None:
    """Run an instant query against Prometheus and return the first scalar/value.

    Returns None on transport error or empty result.
    """
    try:
        resp = requests.get(
            f"{base_url}/api/v1/query",
            params={"query": query},
            timeout=timeout_s,
        )
    except requests.RequestException as e:
        log.debug("prometheus query failed: %s", e)
        return None
    if resp.status_code != 200:
        log.debug("prometheus non-200: %s %s", resp.status_code, resp.text[:200])
        return None
    data = resp.json().get("data", {})
    rtype = data.get("resultType")
    result = data.get("result", [])
    if rtype == "scalar" and isinstance(result, list) and len(result) == 2:
        try:
            return float(result[1])
        except (TypeError, ValueError):
            return None
    if rtype == "vector":
        if len(result) != 1:
            log.debug(
                "prometheus query returned %s series; expected exactly one",
                len(result),
            )
            return None
        try:
            return float(result[0]["value"][1])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    return None


def prometheus_sample(
    base_url: str, spec: PrometheusProbeSpec, *, timeout_s: float
) -> tuple[ProbeSample, float | None]:
    t0 = time.time()
    value = _query_prometheus(base_url, spec.query, timeout_s=timeout_s)
    if value is None:
        return ProbeSample(ok=False, latency_ms=0, status=0, error="no-value", t=t0), None
    return ProbeSample(ok=_evaluate_prom_value(value, spec), latency_ms=0, status=200, t=t0), value


def run_http_probe(spec: HttpProbeSpec, *, window: WindowName) -> ProbeWindow:
    """Run a single HTTP probe synchronously for `spec.duration_s`."""
    out = ProbeWindow(probe=spec.name, window=window, kind="http")
    end = time.time() + spec.duration_s
    interval = spec.interval_ms / 1000.0
    timeout = spec.timeout_ms / 1000.0
    log.info(
        "[probe:%s] window=%s url=%s duration=%ss",
        spec.name,
        window,
        redact_url(spec.url),
        spec.duration_s,
    )
    while time.time() < end:
        out.record_sample(http_sample(spec.url, timeout_s=timeout))
        if pause_until_next(end, interval):
            break
    return out


def run_prometheus_probe(
    spec: PrometheusProbeSpec,
    *,
    base_url: str,
    window: WindowName,
) -> ProbeWindow:
    """Run a single PromQL probe synchronously for `spec.duration_s`."""
    out = ProbeWindow(probe=spec.name, window=window, kind="prometheus")
    end = time.time() + spec.duration_s
    interval = spec.interval_ms / 1000.0
    timeout = spec.timeout_ms / 1000.0
    log.info(
        "[promprobe:%s] window=%s query=%r duration=%ss",
        spec.name,
        window,
        spec.query,
        spec.duration_s,
    )
    while time.time() < end:
        sample, value = prometheus_sample(base_url, spec, timeout_s=timeout)
        if value is not None:
            out.record_value(value)
        out.record_sample(sample)
        if pause_until_next(end, interval):
            break
    return out


def run_window(
    http_specs: Sequence[HttpProbeSpec],
    prom_specs: Sequence[PrometheusProbeSpec],
    *,
    prom_url: str,
    window: WindowName,
) -> list[ProbeWindow]:
    """Run every probe for one window concurrently.

    Concurrent windows measure the same period for every probe, and the
    window costs the longest probe duration instead of the sum.
    """
    count = len(http_specs) + len(prom_specs)
    if count == 0:
        return []
    with ThreadPoolExecutor(max_workers=count, thread_name_prefix=f"probe-{window}") as pool:
        futures = [pool.submit(run_http_probe, s, window=window) for s in http_specs]
        futures += [
            pool.submit(run_prometheus_probe, s, base_url=prom_url, window=window)
            for s in prom_specs
        ]
        return [f.result() for f in futures]


class LiveProbe(Protocol):
    kind: ProbeKind

    def peek(self) -> ProbeWindow: ...


class BackgroundProbe:
    """Run an HTTP probe in a thread; collect a ProbeWindow at the end.

    Used for the `during` window so the probe runs in parallel with
    experiments rather than serially after them.
    """

    kind: ProbeKind = "http"

    def __init__(self, spec: HttpProbeSpec, *, window: WindowName = "during") -> None:
        self.spec = spec
        self.window = window
        self._stop = threading.Event()
        self._result = ProbeWindow(probe=spec.name, window=window, kind="http")
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"probe-{spec.name}")

    def start(self) -> None:
        self._thread.start()

    def peek(self) -> ProbeWindow:
        return self._result.snapshot()

    def stop(self) -> ProbeWindow:
        self._stop.set()
        self._thread.join(timeout=self.spec.timeout_ms / 1000.0 + 5)
        return self._result.snapshot()

    def _run(self) -> None:
        interval = self.spec.interval_ms / 1000.0
        timeout = self.spec.timeout_ms / 1000.0
        while not self._stop.is_set():
            self._result.record_sample(http_sample(self.spec.url, timeout_s=timeout))
            if self._stop.wait(interval):
                return


class BackgroundPrometheusProbe:
    """Run a PromQL probe in a thread for the `during` window."""

    kind: ProbeKind = "prometheus"

    def __init__(
        self,
        spec: PrometheusProbeSpec,
        *,
        base_url: str,
        window: WindowName = "during",
    ) -> None:
        self.spec = spec
        self.base_url = base_url
        self.window = window
        self._stop = threading.Event()
        self._result = ProbeWindow(probe=spec.name, window=window, kind="prometheus")
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"promprobe-{spec.name}"
        )

    def start(self) -> None:
        self._thread.start()

    def peek(self) -> ProbeWindow:
        return self._result.snapshot()

    def stop(self) -> ProbeWindow:
        self._stop.set()
        self._thread.join(timeout=self.spec.timeout_ms / 1000.0 + 5)
        return self._result.snapshot()

    def _run(self) -> None:
        interval = self.spec.interval_ms / 1000.0
        timeout = self.spec.timeout_ms / 1000.0
        while not self._stop.is_set():
            sample, value = prometheus_sample(self.base_url, self.spec, timeout_s=timeout)
            if value is not None:
                self._result.record_value(value)
            self._result.record_sample(sample)
            if self._stop.wait(interval):
                return


def wait_for_recovery(
    probes: Sequence[LiveProbe],
    *,
    since: float,
    timeout_s: float,
    poll_s: float = 0.25,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[float, bool]:
    """Block until every live probe is healthy again after `since`.

    Healthy means the probe's latest samples taken at or after `since`
    end in a streak of successes (see `recovery_streak`). Returns the time
    the wait ended and whether every probe recovered before `timeout_s`.
    The next experiment starts only after this, so one fault's tail is
    never blamed on the next fault.
    """
    if not probes:
        return now(), True
    deadline = now() + timeout_s
    while True:
        recovered = True
        for probe in probes:
            window = probe.peek()
            after = [s for s in window.samples if s.t >= since]
            if not healthy_tail(after, recovery_streak(probe.kind)):
                recovered = False
                break
        current = now()
        if recovered or current >= deadline:
            return current, recovered
        sleep(min(poll_s, max(0.0, deadline - current)))


def wait_until_answering(
    http_specs: Sequence[HttpProbeSpec],
    prom_specs: Sequence[PrometheusProbeSpec],
    *,
    prom_url: str,
    timeout_s: float,
) -> tuple[float, bool]:
    """Sample every probe until each one is healthy, then discard the samples.

    A finished rollout means the pods are Ready, not that the NodePort path
    or the metrics pipeline answers yet. Measuring the baseline in that gap
    fails the steady-state precondition on startup noise. Returns the
    seconds waited and whether every probe became healthy in time.
    """
    live: list[BackgroundProbe | BackgroundPrometheusProbe] = [
        BackgroundProbe(spec, window="warmup") for spec in http_specs
    ]
    live += [
        BackgroundPrometheusProbe(spec, base_url=prom_url, window="warmup") for spec in prom_specs
    ]
    started = time.time()
    for probe in live:
        probe.start()
    try:
        ended, healthy = wait_for_recovery(live, since=started, timeout_s=timeout_s)
    finally:
        for probe in live:
            probe.stop()
    return ended - started, healthy
