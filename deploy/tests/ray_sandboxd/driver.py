# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Build-time admission and the dedicated Head pod's Serve/test entrypoints."""

import json
import os
import secrets
import sys
import time
from importlib.metadata import version
from pathlib import Path

import httpx
import ray
from akernel_ray_backend import SandboxdSandboxBackend
from akernel_ray_backend.http import build_app
from ray import serve
from ray.experimental.sandbox import SandboxRuntime
from ray.experimental.sandbox.config import DOCKER_DEFAULT_CAPABILITIES

TOKEN = Path("/tmp/sandboxd-test-token")
ORIGIN = "http://127.0.0.1:8000"


def verify():
    import akernel_ray_backend

    expected = Path("ray_commit").read_text().strip()
    if ray.__commit__ != expected:
        raise RuntimeError(f"Expected Ray {expected}, got {ray.__commit__}")
    for module in ray, ray._raylet, akernel_ray_backend:
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(Path(sys.prefix).resolve()):
            raise RuntimeError(
                f"Unexpected module outside the wheel environment: {path}"
            )
        print(path)
    runtime = SandboxRuntime(backend="akernel_ray_backend:SandboxdSandboxBackend")
    assert type(runtime.backend) is SandboxdSandboxBackend
    # Give sandboxd the capabilities that the stock HTTP API requests by default.
    spec = Path("/etc/sandboxd/oci.json")
    data = json.loads(spec.read_text())
    data["process"]["user"] = {"uid": 0, "gid": 0}
    data["process"]["capabilities"] = {
        key: DOCKER_DEFAULT_CAPABILITIES
        for key in ("bounding", "effective", "permitted")
    }
    spec.write_text(json.dumps(data))


def serve_api():
    os.umask(0o077)
    TOKEN.write_text(secrets.token_hex(32))
    os.environ["RAY_SANDBOX_API_TOKEN"] = TOKEN.read_text()
    ray.init(address=f"{os.environ['POD_IP']}:6379")
    for _ in range(90):
        nodes = [node for node in ray.nodes() if node["Alive"]]
        workers = [node for node in nodes if node["Resources"].get("sandboxd_runsc")]
        if len(workers) == 1 and len(nodes) == 2:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Expected a dedicated Head and one sandboxd Worker")

    @ray.remote(num_cpus=0, resources={"sandboxd_runsc": 0.001})
    def probe():
        from akernel_ray_backend.backend import NodeClient

        assert type(SandboxRuntime().backend) is SandboxdSandboxBackend
        client = NodeClient()
        client.channel.close()
        return ray.get_runtime_context().get_node_id(), ray.__commit__

    node_id, commit = ray.get(probe.remote(), timeout=45)
    assert node_id == workers[0]["NodeID"] and commit == ray.__commit__
    print(f"Worker {node_id}, Ray {commit}, plugin {version('akernel-ray-backend')}")
    serve.start(
        proxy_location="HeadOnly", http_options={"host": "127.0.0.1", "port": 8000}
    )
    settings = {
        "namespace": os.environ["AKERNEL_RAY_NAMESPACE"],
        "allowed_network_modes": ["none"],
        "allow_rootful": True,
    }
    serve.run(build_app(settings), name="sandboxd-test")
    with httpx.Client(base_url=ORIGIN, trust_env=False, timeout=10) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/sandboxes").status_code == 401
    print("Serve ready. Health 200, unauthenticated list 401.")


def test():
    token = TOKEN.read_text()
    os.environ.update(
        AKERNEL_BACKEND="ray",
        AKERNEL_SERVER_ADDRESS=ORIGIN,
        AKERNEL_TOKEN=token,
        RAY_SANDBOX_API_URL=ORIGIN,
        RAY_SANDBOX_API_TOKEN=token,
        RAY_ADDRESS="auto",
        SANDBOXD_TEST_IMAGE=sys.argv[2],
    )
    os.execv(sys.executable, [sys.executable, "-m", "live"])


if __name__ == "__main__":
    {"verify": verify, "serve": serve_api, "test": test}[sys.argv[1]]()
