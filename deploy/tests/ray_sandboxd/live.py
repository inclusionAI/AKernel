# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

"""Acceptance test for a dedicated, idle Ray cluster with one sandboxd worker."""

import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import grpc
import httpx
import ray
from akernel_ray_backend import SandboxdSandboxBackend
from akernel_ray_backend.backend import OWNER, NodeClient, instance_id
from akernel_ray_backend.generated import sandbox_api_pb2 as pb
from akernel_ray_backend.lifecycle import Lease
from ray._private.state import available_resources_per_node
from ray.experimental import internal_kv as kv
from ray.experimental.sandbox import SandboxRuntime
from ray.experimental.sandbox.config import SandboxConfig
from ray.experimental.sandbox.exceptions import SandboxTimeoutError
from ray.experimental.sandbox.http.host import SandboxHost
from ray.experimental.sandbox.http.resolver import _sandbox_name_for_token
from ray.util.scheduling_strategies import NodeAffinitySchedulingStrategy

NAMESPACE = os.environ.get("AKERNEL_RAY_NAMESPACE", "ray_sandbox_api")
IMAGE = os.environ.get("SANDBOXD_TEST_IMAGE", "mirror.gcr.io/library/python:3.12-slim")
SIGNALS = "akernel.test.barrier"
SANDBOXES = "/api/v1/sandboxes"
CPU = 0.5
MEMORY = 128 * 1024**2
RESOURCES = {
    "cpu_request": CPU,
    "cpu_limit": 1,
    "memory_request_mb": 128,
    "memory_limit_mb": 256,
}


def eventually(check, description, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError(f"Timed out waiting for {description}")


class BarrierBackend(SandboxdSandboxBackend):
    """Hold only the fault actor after real guest readiness, before publication."""

    def create_sandbox(self, config):
        instance = super().create_sandbox(config)
        name = ray.get_runtime_context().get_actor_name()
        kv._internal_kv_put(name, instance.encode(), namespace=SIGNALS)
        # The driver kills this process. Bound the wait if the driver dies.
        threading.Event().wait(180)
        return instance


class DeadlineBackend(SandboxdSandboxBackend):
    """Block a real OCI manifest pull and discard the daemon's Start trailers."""

    def create_sandbox(self, config):
        blocked, release = threading.Event(), threading.Event()

        class Registry(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # The registry client probes HTTPS before HTTP on loopback.

            def do_GET(self):
                if self.path == "/v2/":
                    self.send_response(200)
                    self.end_headers()
                elif self.path == "/v2/blocked/manifests/test":
                    blocked.set()
                    release.wait(15)
                else:
                    self.send_error(404)

        class LostDeadline(grpc.RpcError):
            def __init__(self, code):
                self._code = code

            def code(self):
                return self._code

            def trailing_metadata(self):
                return ()

        start = self.client.stub.Start

        def drop_reply(request, *, timeout):
            assert self._lease.binding()["instance"] == request.sandbox_id
            deadline = time.monotonic() + timeout
            try:
                start(request, timeout=timeout)
            except grpc.RpcError as exc:
                assert blocked.is_set(), "sandboxd did not request the manifest"
                # The server can reset the stream as its deadline expires,
                # just before the client's own deadline timer fires.
                assert exc.code() in (
                    grpc.StatusCode.DEADLINE_EXCEEDED,
                    grpc.StatusCode.CANCELLED,
                ), exc
                assert time.monotonic() >= deadline - 0.05, "Start ended early"
                raise LostDeadline(exc.code()) from None
            raise AssertionError("Start succeeded with a blocked manifest")

        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Registry) as server,
            patch.object(self.client.stub, "Start", side_effect=drop_reply) as calls,
        ):
            image = f"127.0.0.1:{server.server_port}/blocked:test"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                return super().create_sandbox(replace(config, image=image))
            finally:
                release.set()
                server.shutdown()
                thread.join()
                calls.assert_called_once()


@ray.remote(num_cpus=0, max_retries=0)
def lost_start_reply(image):
    """Discard one successful daemon reply at the client boundary."""

    class LostReply(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.UNAVAILABLE

    runtime = SandboxRuntime()
    client = runtime.backend.client
    start = client.stub.Start

    def drop_reply(request, *, timeout):
        response = start(request, timeout=timeout)
        assert response.code == 0 and response.id == request.sandbox_id
        raise LostReply()

    try:
        with patch.object(client.stub, "Start", side_effect=drop_reply) as calls:
            instance = runtime.create(
                image, cpu=0.5, memory="128Mi", timeout_seconds=120, rootless=False
            )
        try:
            calls.assert_called_once()
            try:
                runtime.exec(
                    instance,
                    ["/usr/local/bin/python3", "-c", "import time; time.sleep(15)"],
                    timeout=0.2,
                )
            except SandboxTimeoutError:
                pass
            else:
                raise AssertionError("Guest command ignored its timeout")
            assert runtime.exec(instance, ["/bin/sh", "-c", "echo ok"]).stdout == "ok\n"
        finally:
            runtime.delete(instance)
    finally:
        client.channel.close()


@ray.remote(num_cpus=0)
def inspect_worker(verify=None):
    client = NodeClient()
    try:
        rows = client.stub.List(pb.ListSandboxesRequest(), timeout=5).sandboxes
        if verify:
            # Compare with independent, fixed expected limits, not the values
            # in the backend's translated request.
            config = SandboxConfig(image=IMAGE, cpu=1, memory="256Mi", rootless=False)
            client.verify_limits(verify, config)
        return {row.id: row.labels.get(OWNER) for row in rows}
    finally:
        client.channel.close()


@ray.remote(num_cpus=0)
def versions():
    assert find_spec("akernel_sdk") is None, "Worker should only need the Ray plugin"
    runtime = SandboxRuntime()
    assert type(runtime.backend) is SandboxdSandboxBackend
    runsc = os.environ.get("RAY_SANDBOXD_RUNSC", "/usr/local/bin/runsc")
    return {
        "ray": ray.__commit__,
        "plugin": version("akernel-ray-backend"),
        "sandboxd": subprocess.check_output(
            ["sandboxd", "--version"], text=True
        ).strip(),
        "runsc": subprocess.check_output([runsc, "--version"], text=True).strip(),
    }


class Worker:
    def __init__(self):
        (self.node,) = [
            n["NodeID"]
            for n in ray.nodes()
            if n["Alive"] and n["Resources"].get("sandboxd_runsc")
        ]
        self.pin = NodeAffinitySchedulingStrategy(node_id=self.node, soft=False)
        info = ray.get(
            versions.options(scheduling_strategy=self.pin).remote(), timeout=60
        )
        assert info["ray"] == ray.__commit__
        print("Worker", self.node, info, flush=True)
        assert not self.inventory(), "Run on an empty dedicated sandboxd worker"
        self.baseline = self.available()

    def inventory(self, verify=None):
        task = inspect_worker.options(scheduling_strategy=self.pin)
        return ray.get(task.remote(verify), timeout=20)

    def available(self):
        resources = available_resources_per_node()[self.node]
        return resources.get("CPU", 0), resources.get("memory", 0)

    def expect_reservations(self, count):
        expected = self.baseline[0] - count * CPU, self.baseline[1] - count * MEMORY
        eventually(
            lambda: self.available() == expected, f"available CPU/memory {expected}"
        )
        print("Worker available CPU and memory", expected, flush=True)

    def verify_guest(self, sandbox_id):
        binding = Lease(NAMESPACE, sandbox_id).binding()
        owner = ray.get_actor(sandbox_id, namespace=NAMESPACE)._actor_id.hex()
        instance = instance_id(sandbox_id, NAMESPACE, owner)
        assert binding["node"] == self.node and binding["owner"] == owner, binding
        assert binding["instance"] == instance, binding
        assert self.inventory(verify=instance)[instance] == owner
        print("Verified guest", sandbox_id, binding, flush=True)
        return instance, owner


def host_died(sandbox_id):
    try:
        ray.get_actor(sandbox_id, namespace=NAMESPACE)
    except ValueError:
        return True
    return False


def probe_host(worker, sandbox_id, backend, timeout):
    return (
        ray.remote(SandboxHost)
        .options(
            name=sandbox_id,
            namespace=NAMESPACE,
            lifetime="detached",
            num_cpus=CPU,
            memory=MEMORY,
            scheduling_strategy=worker.pin,
            runtime_env={"env_vars": {"RAY_SANDBOX_BACKEND": f"live:{backend}"}},
        )
        .remote(
            sandbox_id=sandbox_id,
            spec={
                "image": IMAGE,
                "network": "none",
                "rootless": False,
                "cpu_limit": 1,
                "memory_limit_mb": 256,
                "ttl_seconds": 300,
                "start_timeout_seconds": timeout,
            },
            settings={},
        )
    )


def deadline_probe(worker):
    sandbox_id = _sandbox_name_for_token(uuid4().hex)
    host = probe_host(worker, sandbox_id, "DeadlineBackend", 3)
    try:
        ray.get(host.boot.remote(), timeout=60)
        state = ray.get(host.describe.remote(), timeout=10)
        assert state["status"] == "error", state
        # The daemon may finish preparation rollback after the initial probes.
        # In either case the claim must clear without killing this actor.
        assert any(
            f"({code})" in state["error"] for code in ("DEADLINE_EXCEEDED", "CANCELLED")
        ), state
        # Require reconciliation while the failed actor is still alive.
        eventually(
            lambda: Lease(NAMESPACE, sandbox_id).binding() is None,
            "failed Start placement release",
        )
        assert not worker.inventory()
        worker.expect_reservations(1)
    finally:
        ray.kill(host, no_restart=True)
    worker.expect_reservations(0)
    print("PASS blocked OCI pull, lost Start error and placement release")


def delete_and_verify(worker, client, sandbox_id, remaining):
    deletion = client.delete(f"{SANDBOXES}/{sandbox_id}").raise_for_status().json()
    assert deletion["sandbox_id"] == sandbox_id, deletion
    assert deletion["status"] in {"terminating", "terminated"}, deletion
    verify_cleanup(worker, sandbox_id, remaining)


def verify_cleanup(worker, sandbox_id, remaining):
    # Even a "terminated" response doesn't establish physical cleanup.
    eventually(lambda: host_died(sandbox_id), f"{sandbox_id} actor termination")
    eventually(lambda: worker.inventory() == remaining, f"{sandbox_id} guest cleanup")
    eventually(
        lambda: Lease(NAMESPACE, sandbox_id).binding() is None,
        f"{sandbox_id} placement release",
    )
    worker.expect_reservations(len(remaining))


def fault_probe(worker, client, control):
    token = uuid4().hex
    sandbox_id = _sandbox_name_for_token(token)
    url = f"{SANDBOXES}/{sandbox_id}"
    request = {
        "client_token": token,
        "image": IMAGE,
        "rootless": False,
        "ttl_seconds": 300,
        "start_timeout_seconds": 120,
        "resources": RESOURCES,
    }
    host = probe_host(worker, sandbox_id, "BarrierBackend", 120)
    killed = False
    try:
        boot = host.boot.remote()

        def blocked():
            if ray.wait([boot], timeout=0)[0]:
                ray.get(boot)
                raise AssertionError(ray.get(host.describe.remote(), timeout=10))
            return kv._internal_kv_get(sandbox_id, namespace=SIGNALS)

        signal = eventually(blocked, "guest ready before create returns", timeout=150)
        instance, owner = worker.verify_guest(sandbox_id)
        assert signal.decode() == instance
        worker.expect_reservations(2)
        replay = client.post(SANDBOXES, json=request)
        assert replay.status_code == 200, replay.text
        assert replay.json()["status"] == "starting", replay.text
        assert worker.inventory() == {**control, instance: owner}

        ray.kill(host, no_restart=True)
        killed = True
        eventually(lambda: host_died(sandbox_id), "original actor death")
        retry = client.post(SANDBOXES, json=request)
        assert retry.status_code == 202, retry.text
        assert retry.json()["sandbox_id"] == sandbox_id

        def reconciled():
            state = client.get(url).raise_for_status().json()
            rows = worker.inventory()
            assert control.items() <= rows.items() and len(rows) <= 2, rows
            if state["status"] in {"pending", "pulling", "starting"}:
                return False
            if state["status"] == "running":
                assert instance not in rows
                new_instance, new_owner = worker.verify_guest(sandbox_id)
                assert new_instance != instance and new_owner != owner
                return True
            assert state["status"] == "error", state
            assert "already claimed" in state["error"], state
            return rows == control and Lease(NAMESPACE, sandbox_id).binding() is None

        # No DELETE until the original instance has disappeared independently.
        eventually(reconciled, "old guest reclaimed without a second live copy", 150)
        print("Reclaimed original guest", instance, flush=True)
    finally:
        if not killed:
            ray.kill(host, no_restart=True)
        kv._internal_kv_del(sandbox_id, namespace=SIGNALS)
        delete_and_verify(worker, client, sandbox_id, control)


def wait_for_result(client, url, pending, timeout):
    def poll():
        info = client.get(url, params={"wait_seconds": 10}).raise_for_status().json()
        return info if info["status"] not in pending else None

    return eventually(poll, url, timeout)


def run_command(client, url, command, **env):
    response = client.post(
        f"{url}/execs",
        json={
            "command": command,
            "shell": "/bin/sh",
            "env": env,
            "timeout_seconds": 30,
        },
    )
    assert response.status_code == 202, response.text
    exec_id = response.json()["exec_id"]
    result = wait_for_result(client, f"{url}/execs/{exec_id}", {"running"}, 45)
    assert result["exec_id"] == exec_id and result["status"] == "completed", result
    return result["stdout"], result["stderr"], result["exit_code"]


def http_probe(worker, client):
    workdir = "/tmp/ray-work"
    response = client.post(
        SANDBOXES,
        json={
            "image": IMAGE,
            "workdir": workdir,
            "rootless": False,
            "env": {"APPEND": "after", "CHECK": "alive"},
            "resources": RESOURCES,
            "start_timeout_seconds": 300,  # A cold start downloads all OCI layers.
            "ttl_seconds": 900,
        },
    )
    assert response.status_code == 202, response.text
    sandbox_id = response.json()["sandbox_id"]
    url = f"{SANDBOXES}/{sandbox_id}"
    try:
        state = wait_for_result(client, url, {"pending", "pulling", "starting"}, 420)
        assert state["sandbox_id"] == sandbox_id and state["status"] == "running", state
        instance, owner = worker.verify_guest(sandbox_id)
        worker.expect_reservations(1)
        content = b"\x00\xffbefore\n"
        path = {"path": f"{workdir}/payload"}
        upload = client.put(f"{url}/files", params=path, content=content)
        assert upload.status_code == 204, upload.text
        result = run_command(
            client,
            url,
            'printf %s "$APPEND" >> payload && pwd && printf %s "$CHECK" >&2 && exit 7',
            CHECK="checked",
        )
        assert result == (f"{workdir}\n", "checked", 7), result
        download = client.get(f"{url}/files", params=path).raise_for_status()
        assert download.content == content + b"after"
        fault_probe(worker, client, {instance: owner})
        result = run_command(client, url, 'printf %s "$CHECK"')
        assert result == ("alive", "", 0), result
    finally:
        delete_and_verify(worker, client, sandbox_id, {})


def sdk_probe(worker, wheel):
    import akernel_sdk

    assert Path(akernel_sdk.__file__).is_relative_to(wheel)
    assert akernel_sdk.get_backend() == "ray"
    cwd = "/tmp/sdk-work"
    with akernel_sdk.Sandbox(
        image=IMAGE,
        cpu=500,
        cpu_limit=1000,
        memory=128,
        mem_limit=256,
        idle_timeout=0,
        init_timeout=300,
        env={"APPEND": "after"},
        cwd=cwd,
    ) as sandbox:
        worker.verify_guest(sandbox.id)
        worker.expect_reservations(1)
        info = sandbox.get_info()
        assert (info.id, info.state, info.cpu, info.memory) == (
            sandbox.id,
            "running",
            500,
            128,
        ), info
        path = f"{cwd}/payload"
        content = b"\x00\xffbefore\n"
        sandbox.files.write(path, content)
        result = sandbox.commands.run(
            'printf %s "$APPEND" >> payload && pwd && printf %s "$CHECK" >&2 && exit 7',
            envs={"CHECK": "checked"},
        )
        assert (result.stdout, result.stderr, result.exit_code) == (
            f"{cwd}\n",
            "checked",
            7,
        ), result
        assert sandbox.files.read(path, format="bytes") == content + b"after"
        sandbox.kill()
    verify_cleanup(worker, sandbox.id, {})
    print("PASS AKernel SDK, Ray SandboxHost, sandboxd guest and resource release")


def main():
    # Load the pure Python SDK only in this Head process, after Ray starts.
    with tempfile.NamedTemporaryFile(suffix=".whl") as wheel:
        wheel.write(sys.stdin.buffer.read())
        wheel.flush()
        ray.init(address="auto")
        worker = Worker()
        with patch.object(sys, "path", [wheel.name, *sys.path]):
            sdk_probe(worker, wheel.name)
    with httpx.Client(
        base_url=os.environ["RAY_SANDBOX_API_URL"],
        headers={"Authorization": "Bearer " + os.environ["RAY_SANDBOX_API_TOKEN"]},
        trust_env=False,
        timeout=75,
    ) as client:
        http_probe(worker, client)
    print("PASS Ray Sandbox HTTP round trip, host death, cleanup and resource release")
    ray.get(
        lost_start_reply.options(scheduling_strategy=worker.pin).remote(IMAGE),
        timeout=150,
    )
    eventually(lambda: not worker.inventory(), "lost-reply guest cleanup")
    print("PASS direct runtime, dropped Start reply and command timeout")
    worker.expect_reservations(0)
    deadline_probe(worker)


if __name__ == "__main__":
    main()
