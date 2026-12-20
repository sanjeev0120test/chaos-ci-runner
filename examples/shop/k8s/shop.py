"""Two-service demo shop for application-level chaos experiments.

ROLE=inventory serves stock levels at /items/<sku>.
ROLE=api serves /checkout?sku=<sku> and calls inventory for every request.

RESILIENCE=on (the default) turns on the patterns the experiments check:

- a per-attempt timeout and one retry with full-jitter backoff,
- a circuit breaker that stops calling a failing dependency,
- a fallback to the last good answer, marked "degraded",
- readiness that does not depend on the downstream service,
- a graceful drain on SIGTERM.

RESILIENCE=off runs the same code without them: one call, no timeout
beyond the socket default, readiness that pings inventory, and an
immediate exit on SIGTERM.

Standard library only, so the manifests can mount this file into a
stock Python image.
"""

from __future__ import annotations

import json
import os
import random
import signal
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ROLE = os.environ.get("ROLE", "api")
RESILIENT = os.environ.get("RESILIENCE", "on") == "on"
PORT = int(os.environ.get("PORT", "8080"))
INVENTORY_URL = os.environ.get("INVENTORY_URL", "http://inventory:8080").rstrip("/")
ATTEMPT_TIMEOUT_S = float(os.environ.get("ATTEMPT_TIMEOUT_S", "0.15"))
RETRIES = int(os.environ.get("RETRIES", "1"))
BACKOFF_S = float(os.environ.get("BACKOFF_S", "0.025"))
BREAKER_THRESHOLD = int(os.environ.get("BREAKER_THRESHOLD", "5"))
BREAKER_RESET_S = float(os.environ.get("BREAKER_RESET_S", "2"))
DRAIN_S = float(os.environ.get("DRAIN_S", "1"))
UNSAFE_TIMEOUT_S = 30.0


class Metrics:
    """Prometheus text-format counters."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, tuple[tuple[str, str], ...]], int] = {}

    def inc(self, name: str, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1

    def render(self, gauges: dict[str, float]) -> str:
        with self._lock:
            items = sorted(self._counts.items())
        lines = []
        for (name, labels), value in items:
            label_text = ",".join(f'{k}="{v}"' for k, v in labels)
            lines.append(f"{name}{{{label_text}}} {value}")
        lines.extend(f"{name} {value}" for name, value in sorted(gauges.items()))
        return "\n".join(lines) + "\n"


class CircuitBreaker:
    """Opens after `threshold` consecutive failed calls.

    While open, calls are refused without touching the dependency. After
    `reset_s` one trial call is let through; success closes the breaker,
    failure keeps it open for another `reset_s`.
    """

    def __init__(self, threshold: int, reset_s: float, clock=time.monotonic) -> None:
        self.threshold = threshold
        self.reset_s = reset_s
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return self.opened_at is not None

    def allow(self) -> bool:
        with self._lock:
            if self.opened_at is None:
                return True
            if self.clock() - self.opened_at >= self.reset_s:
                self.opened_at = self.clock()
                return True
            return False

    def record(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self.failures = 0
                self.opened_at = None
                return
            self.failures += 1
            if self.failures >= self.threshold:
                self.opened_at = self.clock()


class DependencyError(Exception):
    pass


metrics = Metrics()
breaker = CircuitBreaker(BREAKER_THRESHOLD, BREAKER_RESET_S)
last_good: dict[str, dict] = {}
draining = threading.Event()


def _get_json(url: str, timeout_s: float) -> dict:
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 - fixed scheme
        return json.load(resp)


def fetch_stock(sku: str) -> dict:
    url = f"{INVENTORY_URL}/items/{sku}"
    if not RESILIENT:
        return _get_json(url, UNSAFE_TIMEOUT_S)
    if not breaker.allow():
        metrics.inc("shop_dependency_calls_total", outcome="short_circuit")
        raise DependencyError("circuit open")
    error: Exception | None = None
    for attempt in range(RETRIES + 1):
        if attempt:
            time.sleep(random.uniform(0, BACKOFF_S * 2**attempt))  # noqa: S311 - jitter
        try:
            data = _get_json(url, ATTEMPT_TIMEOUT_S)
        except (OSError, ValueError) as e:
            metrics.inc("shop_dependency_calls_total", outcome="error")
            error = e
            continue
        metrics.inc("shop_dependency_calls_total", outcome="ok")
        breaker.record(True)
        return data
    breaker.record(False)
    raise DependencyError(str(error))


def checkout(sku: str) -> tuple[int, dict]:
    try:
        stock = fetch_stock(sku)
    except (DependencyError, OSError, ValueError) as e:
        if not RESILIENT:
            return 502, {"error": f"inventory: {e}"}
        metrics.inc("shop_fallback_total")
        cached = last_good.get(sku)
        return 200, {"sku": sku, "stock": cached and cached["stock"], "degraded": True}
    last_good[sku] = stock
    return 200, {"sku": sku, "stock": stock["stock"], "degraded": False}


def ready() -> bool:
    if draining.is_set():
        return False
    if ROLE == "api" and not RESILIENT:
        try:
            _get_json(f"{INVENTORY_URL}/healthz", 1.0)
        except (OSError, ValueError):
            return False
    return True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _send(self, code: int, body: dict | str) -> None:
        text = body if isinstance(body, str) else json.dumps(body)
        payload = text.encode()
        self.send_response(code)
        ctype = "text/plain; version=0.0.4" if isinstance(body, str) else "application/json"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        if draining.is_set():
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        url = urlsplit(self.path)
        path = url.path
        if path == "/healthz":
            self._send(200, {"status": "ok"})
        elif path == "/readyz":
            ok = ready()
            self._send(200 if ok else 503, {"ready": ok})
        elif path == "/metrics":
            gauges = {
                "shop_circuit_open": float(breaker.is_open),
                "shop_draining": float(draining.is_set()),
            }
            self._send(200, metrics.render(gauges))
        elif ROLE == "inventory" and path.startswith("/items/"):
            sku = path.removeprefix("/items/")
            self._count(200)
            self._send(200, {"sku": sku, "stock": sum(sku.encode()) % 100})
        elif ROLE == "api" and path == "/checkout":
            sku = parse_qs(url.query).get("sku", ["sku-1"])[0]
            code, body = checkout(sku)
            self._count(code)
            self._send(code, body)
        else:
            self._send(404, {"error": "not found"})

    def _count(self, code: int) -> None:
        metrics.inc("shop_requests_total", role=ROLE, code=str(code))


def main() -> None:
    server = ThreadingHTTPServer(("", PORT), Handler)
    server.daemon_threads = True

    def drain_then_stop() -> None:
        time.sleep(DRAIN_S)
        server.shutdown()

    def on_sigterm(signum: int, frame: object) -> None:
        if not RESILIENT:
            os._exit(0)
        draining.set()
        threading.Thread(target=drain_then_stop, daemon=True).start()

    signal.signal(signal.SIGTERM, on_sigterm)
    print(f"shop role={ROLE} resilience={'on' if RESILIENT else 'off'} port={PORT}", flush=True)
    server.serve_forever()
    sys.exit(0)


if __name__ == "__main__":
    main()
