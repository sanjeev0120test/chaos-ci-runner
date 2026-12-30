"""Ephemeral k3d cluster lifecycle.

We delegate to the `k3d` and `kubectl` CLIs to keep the Python surface
tiny. The cluster is created in `up()` and torn down in `down()`; the
returned `Cluster` carries a kubeconfig path used by everything else.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chaos_ci_runner.shell import CommandError, require, run

log = logging.getLogger("chaos_ci_runner")

# Space-separated images already in the local Docker daemon. They are copied
# into every new cluster so its nodes do not pull them from a registry.
PRELOAD_ENV = "CHAOS_CI_PRELOAD_IMAGES"


@dataclass
class Cluster:
    name: str
    kubeconfig: Path

    @property
    def env(self) -> dict[str, str]:
        """Env vars to inject into kubectl/helm subprocess calls."""
        import os

        e = os.environ.copy()
        e["KUBECONFIG"] = str(self.kubeconfig)
        return e


def _new_name() -> str:
    return f"ccr-{uuid.uuid4().hex[:8]}"


def up(
    *,
    name: str | None = None,
    image: str = "rancher/k3s:v1.36.8-k3s1",
    wait_timeout_s: int = 180,
    api_port: int = 0,
    port_mappings: list[str] | None = None,
    agents: int = 0,
) -> Cluster:
    """Create a k3d cluster (one server, `agents` workers) and return a handle."""
    require("k3d")
    require("kubectl")

    cluster_name = name or _new_name()
    kubeconfig_path = Path(tempfile.mkdtemp(prefix="ccr-")) / "kubeconfig"

    args = [
        "k3d",
        "cluster",
        "create",
        cluster_name,
        "--image",
        image,
        "--wait",
        "--timeout",
        f"{wait_timeout_s}s",
        "--kubeconfig-update-default=false",
        "--kubeconfig-switch-context=false",
        "--k3s-arg",
        "--disable=traefik@server:0",
    ]
    if api_port:
        args.extend(["--api-port", str(api_port)])
    if agents:
        args.extend(["--agents", str(agents)])
    for mapping in port_mappings or []:
        args.extend(["--port", mapping])

    log.info("creating k3d cluster '%s' with %d agent(s)", cluster_name, agents)
    t0 = time.time()
    cluster = Cluster(name=cluster_name, kubeconfig=kubeconfig_path)
    try:
        run(args, timeout=wait_timeout_s + 60)
        run(
            [
                "k3d",
                "kubeconfig",
                "write",
                cluster_name,
                "--output",
                str(kubeconfig_path),
            ]
        )
        _wait_for_nodes(cluster, expected=1 + agents, timeout_s=wait_timeout_s)
        _preload_images(cluster_name)
    except Exception:
        log.exception("cluster '%s' failed to become ready; deleting it", cluster_name)
        down(cluster)
        raise
    log.info("cluster '%s' ready in %.1fs", cluster_name, time.time() - t0)
    return cluster


def _preload_images(cluster_name: str) -> None:
    """Import local images named in PRELOAD_ENV. Best-effort: nodes can still pull."""
    images = os.environ.get(PRELOAD_ENV, "").split()
    if not images:
        return
    log.info("preloading %s into '%s'", ", ".join(images), cluster_name)
    try:
        run(["k3d", "image", "import", *images, "--cluster", cluster_name], timeout=120)
    except CommandError as e:
        log.warning("image preload failed; nodes will pull instead: %s", e)


def down(cluster: Cluster) -> None:
    """Delete the k3d cluster. Best-effort; logs but does not raise."""
    log.info("deleting k3d cluster '%s'", cluster.name)
    try:
        run(["k3d", "cluster", "delete", cluster.name], check=False)
    except Exception:
        log.exception("failed to delete k3d cluster '%s'", cluster.name)
    finally:
        with suppress(OSError):
            cluster.kubeconfig.unlink(missing_ok=True)
        with suppress(OSError):
            cluster.kubeconfig.parent.rmdir()


def nodes_ready(listing: str, expected: int) -> bool:
    """`kubectl get nodes --no-headers` shows `expected` nodes, all Ready."""
    statuses = [line.split()[1] for line in listing.splitlines() if len(line.split()) > 1]
    return len(statuses) >= expected and all(s == "Ready" for s in statuses)


def _wait_for_nodes(cluster: Cluster, *, expected: int, timeout_s: int) -> None:
    deadline = time.time() + timeout_s
    last_err = ""
    while time.time() < deadline:
        result = run(
            ["kubectl", "get", "nodes", "--no-headers"],
            env=cluster.env,
            check=False,
            timeout=15,
        )
        if result.returncode == 0 and nodes_ready(result.stdout, expected):
            return
        last_err = result.stderr or result.stdout
        time.sleep(2)
    raise TimeoutError(f"{expected} node(s) did not become Ready within {timeout_s}s: {last_err}")
