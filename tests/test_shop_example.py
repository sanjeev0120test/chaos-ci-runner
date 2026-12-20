"""The shop example behaves as its chaos experiments assume.

Runs the real examples/shop/k8s/shop.py as processes on localhost against
a fake inventory whose status and delay a test can change: the hardened
api must keep answering 200 quickly (degraded, from its last good answer)
and the fragile api must not.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SHOP = Path(__file__).resolve().parents[1] / "examples" / "shop" / "k8s" / "shop.py"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str, timeout_s: float = 5.0) -> tuple[int, dict | str, float]:
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310
            body, code = resp.read().decode(), resp.status
    except urllib.error.HTTPError as e:
        body, code = e.read().decode(), e.code
    elapsed = time.monotonic() - t0
    try:
        return code, json.loads(body), elapsed
    except ValueError:
        return code, body, elapsed


@contextmanager
def _shop(role: str, *, inventory_url: str = "", **env: str) -> Iterator[str]:
    port = _free_port()
    proc_env = {**os.environ, "ROLE": role, "PORT": str(port), "INVENTORY_URL": inventory_url}
    proc_env.update(env)
    proc = subprocess.Popen([sys.executable, str(SHOP)], env=proc_env)  # noqa: S603
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                _get(f"{base}/healthz", timeout_s=0.5)
                break
            except OSError:
                if time.monotonic() > deadline or proc.poll() is not None:
                    raise
                time.sleep(0.05)
        yield base
    finally:
        proc.kill()
        proc.wait(timeout=10)


@contextmanager
def _fake_inventory() -> Iterator[tuple[str, dict]]:
    state = {"status": 200, "delay_s": 0.0}

    class Inventory(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            time.sleep(state["delay_s"])
            payload = b'{"sku": "sku-1", "stock": 7}'
            self.send_response(state["status"])
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Inventory)
    server.daemon_threads = True
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()


def _checkout(api: str) -> tuple[int, dict, float]:
    code, body, elapsed = _get(f"{api}/checkout?sku=sku-1")
    assert isinstance(body, dict), body
    return code, body, elapsed


def test_real_inventory_and_api_answer_checkout() -> None:
    with _shop("inventory") as inventory, _shop("api", inventory_url=inventory) as api:
        code, body, _ = _checkout(api)
    assert code == 200
    assert body["degraded"] is False
    assert isinstance(body["stock"], int)


def test_hardened_api_serves_last_good_answer_and_cycles_the_breaker() -> None:
    with (
        _fake_inventory() as (url, inventory),
        _shop("api", inventory_url=url, BREAKER_RESET_S="0.3") as api,
    ):
        assert _checkout(api)[:2] == (200, {"sku": "sku-1", "stock": 7, "degraded": False})

        inventory["status"] = 503
        code, body, elapsed = _checkout(api)
        assert (code, body["stock"], body["degraded"]) == (200, 7, True)
        assert elapsed < 0.5
        for _ in range(5):
            _checkout(api)
        metrics = _get(f"{api}/metrics")[1]
        assert "shop_circuit_open 1.0" in metrics
        assert 'shop_dependency_calls_total{outcome="short_circuit"}' in metrics

        inventory["status"] = 200
        time.sleep(0.35)
        assert _checkout(api)[1]["degraded"] is False
        assert "shop_circuit_open 0.0" in _get(f"{api}/metrics")[1]


def test_hardened_api_times_out_a_stalled_dependency() -> None:
    with _fake_inventory() as (url, inventory), _shop("api", inventory_url=url) as api:
        _checkout(api)
        inventory["delay_s"] = 2.0
        code, body, elapsed = _checkout(api)
    assert (code, body["stock"], body["degraded"]) == (200, 7, True)
    assert elapsed < 0.8


def test_fragile_api_fails_with_its_dependency() -> None:
    with (
        _fake_inventory() as (url, inventory),
        _shop("api", inventory_url=url, RESILIENCE="off") as api,
    ):
        assert _checkout(api)[0] == 200
        assert _get(f"{api}/readyz")[0] == 200

        inventory["delay_s"] = 1.0
        code, _, elapsed = _checkout(api)
        assert code == 200
        assert elapsed >= 1.0

        inventory["delay_s"] = 0.0
        inventory["status"] = 503
        code, body, _ = _checkout(api)
        assert code == 502
        assert "inventory" in body["error"]
        assert _get(f"{api}/readyz")[0] == 503


def test_hardened_readiness_ignores_inventory() -> None:
    with _fake_inventory() as (url, inventory), _shop("api", inventory_url=url) as api:
        inventory["status"] = 503
        assert _get(f"{api}/readyz")[0] == 200
