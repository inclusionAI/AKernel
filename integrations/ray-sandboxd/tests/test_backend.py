# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import runpy
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import grpc
import pytest
from ray import cloudpickle
from ray.experimental.sandbox.backend.base import BaseSandboxBackend, SandboxStatus
from ray.experimental.sandbox.config import DOCKER_DEFAULT_CAPABILITIES, SandboxConfig
from ray.experimental.sandbox.exceptions import (
    SandboxFileTooLargeError,
    SandboxTimeoutError,
)
from ray.experimental.sandbox.http.host import SandboxHost
from ray.experimental.sandbox.runtime import SandboxRuntime

from akernel_ray_backend import backend as sd
from akernel_ray_backend import lifecycle as leases
from akernel_ray_backend import reaper
from akernel_ray_backend.generated import sandbox_api_pb2 as pb

PLUGIN = "akernel_ray_backend:SandboxdSandboxBackend"
OWNER = "b" * 32
ID = "sb-" + "a" * 22
NODE = "1" * 56
SPEC = {
    "image": "registry.test/python:3",
    "network": "none",
    "rootless": False,
    "cpu_limit": 1,
    "memory_limit_mb": 96,
    "env": {"X": "value"},
    "start_timeout_seconds": 10,
    "ttl_seconds": 60,
}


class Unavailable(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE


@pytest.fixture
def store(monkeypatch):
    entries = {}

    def put(key, value, *, namespace, overwrite):
        assert not overwrite
        pair = namespace, key
        exists = pair in entries
        entries.setdefault(pair, value)
        return exists

    monkeypatch.setattr(leases.kv, "_internal_kv_put", put)
    monkeypatch.setattr(
        leases.kv,
        "_internal_kv_get",
        lambda key, namespace: entries.get((namespace, key)),
    )
    monkeypatch.setattr(
        leases.kv,
        "_internal_kv_del",
        lambda key, namespace: entries.pop((namespace, key), None),
    )
    monkeypatch.setattr(
        leases.kv,
        "_internal_kv_list",
        lambda prefix, namespace: [
            key.encode()
            for ns, key in entries
            if ns == namespace and key.startswith(prefix)
        ],
    )
    return entries


class MissingGuest(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.NOT_FOUND


@pytest.fixture
def node(monkeypatch, store, tmp_path):
    # Keep the real lookup and ownership checks. Only replace the gRPC boundary.
    fake = object.__new__(sd.NodeClient)
    fake.root = tmp_path
    fake.channel = Mock()
    fake.verify_limits = Mock()
    fake.stub = Mock(spec_set=["Start", "List", "Delete"])
    fake.inventory = {}

    def start(request, *, timeout):
        assert isinstance(request, pb.StartRequest)
        assert request.sandbox_id not in fake.inventory
        fake.inventory[request.sandbox_id] = pb.SandboxStatus(
            id=request.sandbox_id,
            runtime=request.runtime,
            labels=request.labels,
            state=pb.SANDBOX_STATE_RUNNING,
        )
        return pb.StartResponse(id=request.sandbox_id)

    def describe(request, *, timeout):
        assert isinstance(request, pb.ListSandboxesRequest) and timeout == 3
        if request.id not in fake.inventory:
            raise MissingGuest()
        return pb.ListSandboxesResponse(sandboxes=[fake.inventory[request.id]])

    def delete(request, *, timeout):
        assert isinstance(request, pb.DeleteRequest) and timeout == 5
        del fake.inventory[request.id]
        return pb.DeleteResponse()

    fake.stub.Start.side_effect = start
    fake.stub.List.side_effect = describe
    fake.stub.Delete.side_effect = delete
    monkeypatch.setattr(sd, "image_workdir", lambda root, instance: str(tmp_path))
    monkeypatch.setattr(sd, "NodeClient", lambda: fake)
    ctx = SimpleNamespace(get_actor_id=lambda: OWNER, get_node_id=lambda: NODE)
    monkeypatch.setattr(leases.ray, "get_runtime_context", lambda: ctx)
    return fake


CONFIG = SandboxConfig(
    image=SPEC["image"],
    network="none",
    rootless=False,
    cpu=1,
    memory="96Mi",
    env=SPEC["env"],
    timeout_seconds=10,
)
INSTANCE = sd.instance_id(ID, "test", OWNER)


def managed_backend():
    return sd.SandboxdSandboxBackend(lease=leases.Lease("test", ID, OWNER))


def test_start_reconciles_lost_ack_and_gates_readiness(node, monkeypatch):
    backend = managed_backend()
    node.stub.Start.side_effect = Unavailable()
    node.inventory[INSTANCE] = pb.SandboxStatus(
        id=INSTANCE,
        runtime="runsc",
        labels={sd.OWNER: OWNER},
        state=pb.SANDBOX_STATE_RUNNING,
    )
    probe = AsyncMock(return_value=b"ready\n")
    monkeypatch.setattr(sd.Guest, "call", probe)
    assert backend.create_sandbox(CONFIG) == INSTANCE
    (req,) = node.stub.Start.call_args.args
    assert isinstance(req, pb.StartRequest)
    node.stub.Start.assert_called_once_with(req, timeout=10)
    node.stub.List.assert_called_once_with(
        pb.ListSandboxesRequest(id=INSTANCE), timeout=3
    )
    assert req.runtime == "runsc" and req.sandbox_id == INSTANCE
    assert req.rootfs.type == pb.IMAGE and req.rootfs.image_url == SPEC["image"]
    assert req.rootfs.WhichOneof("source") == "image_url" and not req.rootfs.readonly
    assert dict(req.resources) == {"CPU": 1000, "Memory": 96}
    assert (
        req.network_policy.traffic.default_action
        == req.network_policy.dns.default_action
        == pb.NETWORK_POLICY_ACTION_DENY
    )
    assert dict(req.labels) == {sd.OWNER: OWNER, sd.ATTEMPT: backend._lease.attempt}
    assert dict(req.envs) == SPEC["env"]
    node.verify_limits.assert_called_once_with(INSTANCE, CONFIG)
    probe.assert_awaited_once()
    with pytest.raises(RuntimeError, match="already claimed"):
        managed_backend().create_sandbox(CONFIG)
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


def test_delete_races_start_then_original_node_recovers(node, monkeypatch):
    backend = managed_backend()
    received, respond = threading.Event(), threading.Event()
    start_guest = node.stub.Start.side_effect

    def delayed_start(request, *, timeout):
        received.set()
        assert respond.wait(5)
        start_guest(request, timeout=timeout)
        raise Unavailable()

    node.stub.Start.side_effect = delayed_start
    monkeypatch.setattr(
        sd.Guest, "call", AsyncMock(side_effect=RuntimeError("probe unavailable"))
    )

    async def run():
        start = asyncio.create_task(asyncio.to_thread(backend.create_sandbox, CONFIG))
        assert await asyncio.to_thread(received.wait, 5)
        lease = leases.Lease("test", ID, OWNER)
        lease.stop()
        assert not sd.reclaim(node, lease, INSTANCE, OWNER)
        assert lease.binding()["node"] == NODE
        respond.set()
        with pytest.raises(RuntimeError, match="probe unavailable"):
            await start
        assert sd.reclaim(node, lease, INSTANCE, OWNER)
        assert not node.inventory
        node.stub.Delete.assert_called_once_with(
            pb.DeleteRequest(id=INSTANCE), timeout=5
        )

    asyncio.run(run())


def test_missing_before_start_ack_is_not_cleanup_confirmation(node):
    lease = leases.Lease("test", ID, OWNER)

    def old_list_result(request, *, timeout):
        lease.mark_known()  # concurrent successful Start, after the List snapshot
        raise MissingGuest()

    node.stub.List.side_effect = old_list_result
    assert not sd.reclaim(node, lease, INSTANCE, OWNER)


def test_cancel_before_dispatch(node):
    backend = managed_backend()
    leases.Lease("test", ID, OWNER).stop()
    with pytest.raises(sd.SandboxError, match="cancelled"):
        backend.create_sandbox(CONFIG)
    node.stub.Start.assert_not_called()
    node.stub.Delete.assert_not_called()


def test_wrong_owner_never_deleted(node):
    node.inventory[INSTANCE] = pb.SandboxStatus(
        id=INSTANCE, runtime="runsc", labels={sd.OWNER: "foreign"}
    )
    with pytest.raises(sd.SandboxError, match="ownership"):
        sd.reclaim(node, Mock(), INSTANCE, OWNER)
    node.stub.List.assert_called_once_with(
        pb.ListSandboxesRequest(id=INSTANCE), timeout=3
    )
    node.stub.Delete.assert_not_called()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (pb.SANDBOX_STATE_EXITED, SandboxStatus.TERMINATED),
        (pb.SANDBOX_STATE_UNKNOWN, SandboxStatus.ERROR),
    ],
)
def test_guest_liveness_tracks_daemon_state(node, monkeypatch, state, expected):
    monkeypatch.setattr(sd.Guest, "call", AsyncMock(return_value=b"ready\n"))
    backend = managed_backend()
    instance = backend.create_sandbox(CONFIG)
    node.inventory[instance].state = state
    assert backend.get_status(instance) is expected
    backend.delete_sandbox(instance)
    assert not node.inventory


def test_limit_verification_requires_live_quota_and_bytes(tmp_path, monkeypatch):
    client = object.__new__(sd.NodeClient)
    client.root = tmp_path
    bundle = tmp_path / "containers" / "sbox-unit"
    bundle.mkdir(parents=True)
    (bundle / "config.json").write_text(
        json.dumps(
            {
                "linux": {"cgroupsPath": "/pool/slot"},
                "process": {
                    "user": {"uid": 0, "gid": 0},
                    "capabilities": {
                        key: DOCKER_DEFAULT_CAPABILITIES
                        for key in ("bounding", "effective", "permitted")
                    },
                },
            }
        )
    )
    group = tmp_path / "pool/slot"
    group.mkdir(parents=True)
    (group / "cpu.max").write_text("100000 100000")
    (group / "memory.max").write_text(str(96 * 1024**2))
    sentry = tmp_path / "proc/42"
    sentry.mkdir(parents=True)
    (sentry / "cgroup").write_text("0::/pool/slot")
    monkeypatch.setattr(
        sd.subprocess,
        "check_output",
        Mock(return_value=b'{"id":"sbox-unit","status":"running","pid":42}'),
    )
    client.verify_limits("sbox-unit", CONFIG, tmp_path, sentry.parent)
    (sentry / "cgroup").write_text("0::/pool/other")
    with pytest.raises(sd.SandboxError, match="outside"):
        client.verify_limits("sbox-unit", CONFIG, tmp_path, sentry.parent)
    (sentry / "cgroup").write_text("0::/pool/slot")
    for name, wrong in [("cpu.max", "max 100000"), ("memory.max", "96000000")]:
        path = group / name
        original = path.read_text()
        path.write_text(wrong)
        with pytest.raises(sd.SandboxError, match="cap differs"):
            client.verify_limits("sbox-unit", CONFIG, tmp_path, sentry.parent)
        path.write_text(original)
    spec = json.loads((bundle / "config.json").read_text())
    spec["process"]["capabilities"]["effective"].append("CAP_SYS_ADMIN")
    (bundle / "config.json").write_text(json.dumps(spec))
    with pytest.raises(sd.SandboxError, match="capabilities"):
        client.verify_limits("sbox-unit", CONFIG, tmp_path, sentry.parent)


@pytest.fixture
def guest_stdio(tmp_path, monkeypatch):
    # Validate the runsc boundary, then run the guest helper with the test interpreter.
    real_spawn = asyncio.create_subprocess_exec

    async def spawn(*args, **streams):
        assert args[:4] == (
            "/usr/local/bin/runsc",
            "--root",
            str(tmp_path / "runsc"),
            "exec",
        )
        assert args[4].startswith("sbox-") and args[5] == sd.PYTHON
        return await real_spawn(sys.executable, *args[6:], **streams)

    monkeypatch.delenv("RAY_SANDBOXD_RUNSC", raising=False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)


@pytest.mark.parametrize("use_env", [False, True])
def test_public_runtime_round_trip(tmp_path, guest_stdio, node, monkeypatch, use_env):
    # Only sandboxd RPCs and the runsc boundary are replaced. Both entry
    # points go through the real runtime, image manager and backend registry.
    monkeypatch.setenv("RAY_SANDBOX_BACKEND", PLUGIN if use_env else "gvisor")
    runtime = SandboxRuntime() if use_env else SandboxRuntime(backend=PLUGIN)
    assert isinstance(runtime.backend, BaseSandboxBackend)
    assert isinstance(runtime.backend, sd.SandboxdSandboxBackend)
    assert runtime.pull_image(SPEC["image"]) == SPEC["image"]
    sid = runtime.create(
        SPEC["image"], cpu=0.5, memory="96Mi", shell="/bin/sh", rootless=False
    )
    sid2 = runtime.create(SPEC["image"], cpu=1, memory="96Mi", rootless=False)
    assert sid != sid2 and runtime.get_status(sid) is SandboxStatus.RUNNING
    assert runtime.backend.get_config(sid).cpu == 0.5
    path = str(tmp_path / "guest path")
    runtime.write_file(sid, path, b"\x00\xff")
    runtime.write_file(sid, path, "test", append=True)
    assert runtime.read_file(sid, path) == b"\x00\xfftest"
    with pytest.raises(SandboxFileTooLargeError):
        runtime.backend.read_file(sid, "/dev/zero", max_bytes=3)
    result = runtime.exec(
        sid, 'printf "$MESSAGE"; printf x >&2; exit 7', env={"MESSAGE": "guest"}
    )
    assert (result.stdout, result.stderr, result.exit_code) == ("guest", "x", 7)
    result = runtime.exec(
        sid, "printf a; printf b >&2; printf c", combine_output=True, max_output_bytes=1
    )
    assert result.output == b"ab" and result.stdout == result.stderr == ""
    with pytest.raises(SandboxTimeoutError):
        runtime.exec(sid, "sleep 10", timeout=0.05)
    for operation in (runtime.pause, runtime.resume):
        with pytest.raises(NotImplementedError):
            operation(sid)
    runtime.delete(sid)
    runtime.delete(sid)
    assert runtime.get_status(sid) is SandboxStatus.TERMINATED
    assert runtime.get_status(sid2) is SandboxStatus.RUNNING
    runtime.delete(sid2)
    assert not node.inventory


@pytest.mark.parametrize(
    "overrides",
    [
        {"cpu": 0},
        {"memory": 0},
        {"memory": "96000001"},
        {"network": "public"},
        {"capabilities": []},
        {"rootless": True},
        {"disk": "10Mi"},
        {"mounts": {"/data": "/data"}},
        {"gpu_ids": ["0"]},
        {"_ignore_cgroups": True},
        {"oom_score_adj": 5},
    ],
)
def test_direct_runtime_rejects_unsupported_limits_and_policy(node, overrides):
    runtime = SandboxRuntime(backend=PLUGIN)
    with pytest.raises(sd.SandboxCreationError):
        runtime.create(
            SPEC["image"],
            **{"cpu": 1, "memory": "96Mi", "rootless": False, **overrides},
        )
    node.stub.Start.assert_not_called()
    node.stub.Delete.assert_not_called()


def test_unconfirmed_local_start_can_be_deleted_by_id(node, monkeypatch):
    runtime = SandboxRuntime(backend=PLUGIN)
    node.stub.Start.side_effect = Unavailable()
    monkeypatch.setattr(sd.time, "sleep", lambda _: None)
    with pytest.raises(sd.SandboxCreationError, match="Cleanup pending") as raised:
        runtime.create(SPEC["image"], cpu=1, memory="96Mi", rootless=False)
    sid = raised.value.sandbox_id
    (request,) = node.stub.Start.call_args.args
    assert sid == request.sandbox_id
    node.stub.Delete.assert_not_called()
    node.inventory[sid] = pb.SandboxStatus(
        id=sid, runtime="runsc", labels=request.labels
    )
    runtime.delete(sid)
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_called_once_with(pb.DeleteRequest(id=sid), timeout=5)
    assert not node.inventory


def test_rejected_start_preserves_reason_but_does_not_prove_cleanup(node):
    node.stub.Start.side_effect = None
    node.stub.Start.return_value = pb.StartResponse(code=-1, message="image rejected")
    backend = managed_backend()
    with pytest.raises(sd.SandboxCreationError, match="image rejected") as exc:
        backend.create_sandbox(CONFIG)
    assert exc.value.sandbox_id == INSTANCE
    assert not leases.Lease("test", ID, OWNER).known()
    assert INSTANCE in backend._instances
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


@pytest.mark.parametrize(
    "response", [pb.StartResponse(), pb.StartResponse(id="other", code=1)]
)
def test_malformed_start_response_does_not_confirm_absence(node, response):
    node.stub.Start.side_effect = None
    node.stub.Start.return_value = response
    backend = managed_backend()
    with pytest.raises(sd.SandboxCreationError, match="Cleanup pending"):
        backend.create_sandbox(CONFIG)
    assert not leases.Lease("test", ID, OWNER).known()
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


@pytest.mark.parametrize("reported", [True, False])
def test_start_deadline_is_not_proof_of_rollback(node, monkeypatch, reported):
    class Deadline(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.DEADLINE_EXCEEDED

        def details(self):
            return "runtime start timed out"

        def trailing_metadata(self):
            return (("sandboxd-start-failure", "true"),) if reported else ()

    monkeypatch.setattr(sd.time, "sleep", lambda _: None)
    node.stub.Start.side_effect = Deadline()
    backend = managed_backend()
    reason = "runtime start timed out" if reported else "Cleanup pending"
    with pytest.raises(sd.SandboxCreationError, match=reason):
        backend.create_sandbox(CONFIG)
    assert not leases.Lease("test", ID, OWNER).known()
    assert INSTANCE in backend._instances
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


class FailedAttempt(MissingGuest):
    def __init__(self, attempt):
        self.attempt = attempt

    def trailing_metadata(self):
        return (("sandboxd-preparation-failed-attempt", self.attempt),)


def test_unpublished_runtime_with_failed_rollback_keeps_claim(node, monkeypatch):
    class PublishError(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.FAILED_PRECONDITION

        def details(self):
            return "failed to persist sandbox metadata"

    backend = managed_backend()
    node.stub.Start.side_effect = PublishError()

    class LegacyFailure(MissingGuest):
        def trailing_metadata(self):
            return (("sandboxd-failed-start-attempt", backend._lease.attempt),)

    # The old Worker attested to any handler error, including failure after
    # launch. An unpublished guest can be alive despite List returning absent.
    node.stub.List.side_effect = LegacyFailure()
    with pytest.raises(sd.SandboxCreationError, match="persist.*Cleanup pending"):
        backend.create_sandbox(CONFIG)
    lease = leases.Lease("test", ID)
    original = lease.binding()
    monkeypatch.setattr(reaper, "NodeClient", lambda: node)
    dispatch = Mock()
    dispatch.options.return_value.remote = AsyncMock(
        side_effect=reaper.cleanup_on_worker
    )
    monkeypatch.setattr(reaper, "_cleanup", dispatch)
    asyncio.run(reaper.reap(lease))
    assert lease.binding() == original and not lease.known()
    with pytest.raises(RuntimeError, match="already claimed"):
        managed_backend().create_sandbox(CONFIG)
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


class LostDeadline(grpc.RpcError):
    def __init__(self, code=grpc.StatusCode.DEADLINE_EXCEEDED):
        self._code = code

    def code(self):
        return self._code


@pytest.mark.parametrize(
    "code", [grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.CANCELLED]
)
def test_lost_failure_reply_releases_only_the_confirmed_attempt(node, store, code):
    backend = managed_backend()
    node.stub.Start.side_effect = LostDeadline(code)

    def failed(request, *, timeout):
        assert request.id == INSTANCE
        assert (
            backend._lease.attempt
            == node.stub.Start.call_args.args[0].labels[sd.ATTEMPT]
        )
        raise FailedAttempt(backend._lease.attempt)

    node.stub.List.side_effect = failed
    with pytest.raises(
        sd.SandboxCreationError, match=f"Start failed .*{code.name}"
    ) as exc:
        backend.create_sandbox(CONFIG)
    assert "pending" not in str(exc.value)
    assert isinstance(exc.value.__cause__, LostDeadline)
    assert not backend._instances
    asyncio.run(reaper.reap(leases.Lease("test", ID)))
    assert not store
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


def test_reaper_accepts_delayed_failure_after_timeout(node, store, monkeypatch):
    # The host times out and exits while the original Start is still rolling back.
    backend = managed_backend()
    node.stub.Start.side_effect = LostDeadline()
    monkeypatch.setattr(sd.time, "sleep", lambda _: None)
    with pytest.raises(sd.SandboxCreationError, match="DEADLINE_EXCEEDED.*pending"):
        backend.create_sandbox(CONFIG)
    lease = leases.Lease("test", ID)
    original = lease.binding()
    assert original["attempt"] == node.stub.Start.call_args.args[0].labels[sd.ATTEMPT]
    monkeypatch.setattr(reaper, "NodeClient", lambda: node)
    dispatch = Mock()
    dispatch.options.return_value.remote = AsyncMock(
        side_effect=reaper.cleanup_on_worker
    )
    monkeypatch.setattr(reaper, "_cleanup", dispatch)
    # Neither a missing receipt nor a receipt for another request is evidence.
    for missing in (MissingGuest(), FailedAttempt("0" * 32)):
        node.stub.List.side_effect = missing
        asyncio.run(reaper.reap(lease))
        assert lease.binding() == original
        assert not lease.known()
    node.stub.List.side_effect = FailedAttempt(original["attempt"])
    asyncio.run(reaper.reap(lease))
    assert not store
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_not_called()


def test_late_start_is_reclaimed_without_another_call(node, monkeypatch):
    runtime = SandboxRuntime(PLUGIN)
    monkeypatch.setattr(sd.time, "sleep", lambda _: None)
    gone = threading.Event()
    delete_guest = node.stub.Delete.side_effect

    def delete(request, *, timeout):
        response = delete_guest(request, timeout=timeout)
        gone.set()
        return response

    node.stub.Start.side_effect = Unavailable()
    node.stub.Delete.side_effect = delete
    with pytest.raises(sd.SandboxCreationError, match="Cleanup pending") as exc:
        runtime.create(SPEC["image"], cpu=1, memory="96Mi", rootless=False)
    sid = exc.value.sandbox_id
    (request,) = node.stub.Start.call_args.args
    node.inventory[sid] = pb.SandboxStatus(
        id=sid, runtime="runsc", labels=request.labels
    )
    assert gone.wait(5)
    node.stub.Start.assert_called_once()
    node.stub.Delete.assert_called_once_with(pb.DeleteRequest(id=sid), timeout=5)


def test_sync_runtime_in_running_loop(node, guest_stdio, tmp_path):
    async def run():
        runtime = SandboxRuntime(PLUGIN)
        sid = runtime.create(SPEC["image"], cpu=1, memory="96Mi", rootless=False)
        assert (
            node.stub.Start.call_args.args[0].inject_entrypoint == sd.IMAGE_PROCESS_PATH
        )
        assert runtime.exec(sid, ["pwd"]).stdout.strip() == str(tmp_path)
        path = str(tmp_path / "inside-loop")
        runtime.write_file(sid, path, b"ok")
        assert runtime.read_file(sid, path) == b"ok"
        runtime.delete(sid)

    asyncio.run(run())


def test_official_http_host_uses_plugin_and_managed_identity(
    monkeypatch, node, guest_stdio, tmp_path
):
    monkeypatch.setenv("RAY_SANDBOX_BACKEND", PLUGIN)
    monkeypatch.setenv("AKERNEL_RAY_NAMESPACE", "service")
    context = leases.ray.get_runtime_context()
    context.get_actor_name = lambda: ID
    context.namespace = "different-job-namespace"
    monkeypatch.setattr(leases.ray, "is_initialized", lambda: True)
    handle = Mock()
    handle._actor_id.hex.return_value = OWNER
    resolve = Mock(return_value=handle)
    monkeypatch.setattr(leases.ray, "get_actor", resolve)
    instance = sd.instance_id(ID, "service", OWNER)
    lease = leases.Lease("service", ID, OWNER)
    start_guest = node.stub.Start.side_effect

    def start(request, *, timeout):
        assert lease.binding() == {
            "node": NODE,
            "owner": OWNER,
            "instance": instance,
            "attempt": request.labels[sd.ATTEMPT],
        }
        assert request.sandbox_id == instance and request.cwd == "/"
        assert request.inject_entrypoint == sd.IMAGE_PROCESS_PATH
        return start_guest(request, timeout=timeout)

    node.stub.Start.side_effect = start

    async def run():
        workdir = tmp_path / "new guest cwd"
        host = SandboxHost(ID, dict(SPEC, workdir=str(workdir)), {})
        await host.boot()
        info = await host.describe()
        assert info["status"] == "running", info
        resolve.assert_called_once_with(ID, namespace="service")
        assert type(host._runtime.backend) is sd.SandboxdSandboxBackend
        assert host._runtime.exec(instance, ["pwd"]).stdout.strip() == str(workdir)
        assert (
            node.verify_limits.call_args.args[1].capabilities
            == DOCKER_DEFAULT_CAPABILITIES
        )
        await host.boot()
        node.stub.Start.assert_called_once()
        await host.terminate()
        assert not node.inventory and lease.stopped()
        await reaper.reap(lease)
        assert lease.binding() is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "state", [None, "ALIVE", "RESTARTING", "PENDING_CREATION", "DEAD"]
)
def test_sweep_preserves_unconfirmed_or_restartable_owner(store, monkeypatch, state):
    owner = leases.ray.ActorID.from_random()
    lease = leases.Lease("test", ID)
    lease.claim(NODE, owner.hex())
    records = {}
    if state:
        records[owner] = reaper.ActorTableData(
            state=getattr(reaper.ActorTableData, state),
            max_restarts=int(state == "DEAD"),
        )
    gcs = Mock(async_get_all_actor_info=AsyncMock(return_value=records))
    monkeypatch.setattr(leases.kv, "internal_kv_get_gcs_client", lambda: gcs)
    dispatch = Mock()
    monkeypatch.setattr(reaper, "_cleanup", dispatch)
    asyncio.run(reaper.reap(lease))
    assert not lease.stopped() and lease.binding()["owner"] == owner.hex()
    dispatch.options.assert_not_called()


def test_reaper_retries_original_node_and_protects_new_generation(
    node, store, monkeypatch
):
    lease = leases.Lease("test", ID)
    lease.claim(NODE, OWNER)
    (pending,) = leases.Lease.active("test")
    assert pending.id == ID
    owner = leases.ray.ActorID.from_hex(OWNER)
    record = reaper.ActorTableData(state=reaper.ActorTableData.DEAD, max_restarts=0)
    gcs = Mock(async_get_all_actor_info=AsyncMock(return_value={owner: record}))
    monkeypatch.setattr(leases.kv, "internal_kv_get_gcs_client", lambda: gcs)
    dispatch = Mock()
    monkeypatch.setattr(reaper, "_cleanup", dispatch)
    monkeypatch.setattr(reaper, "NodeClient", lambda: node)
    remote = AsyncMock(side_effect=ConnectionError("offline"))
    dispatch.options.return_value.remote = remote
    with pytest.raises(ConnectionError):
        asyncio.run(reaper.reap(pending))
    strategy = dispatch.options.call_args.kwargs["scheduling_strategy"]
    assert strategy.node_id == NODE and not strategy.soft
    assert lease.stopped()
    original = lease.binding()
    after = leases.Lease("test", ID)
    with pytest.raises(RuntimeError, match="already claimed"):
        after.claim(NODE, "c" * 32)

    remote.side_effect = reaper.cleanup_on_worker
    asyncio.run(reaper.reap(pending))
    assert lease.binding() == original  # a late Start can still appear
    node.inventory[INSTANCE] = pb.SandboxStatus(
        id=INSTANCE, runtime="runsc", labels={sd.OWNER: OWNER}
    )
    asyncio.run(reaper.reap(pending))
    assert not store
    node.stub.Delete.assert_called_once_with(pb.DeleteRequest(id=INSTANCE), timeout=5)
    after.claim(NODE, "c" * 32)
    assert after.binding()["instance"] != INSTANCE
    assert sd.instance_id(ID, "other", OWNER) != INSTANCE
    assert not reaper.cleanup_on_worker("test", ID, original)
    lease.finish()
    lease.release_if_clean()
    assert after.binding()["owner"] == "c" * 32 and not after.stopped()
    node.stub.Start.assert_not_called()
    node.stub.Delete.assert_called_once()


def test_unselected_backend_is_stock_gvisor(monkeypatch):
    from ray.experimental.sandbox.backend.gvisor import GVisorSandboxBackend
    from ray.experimental.sandbox.backend.registry import resolve_backend_factory

    monkeypatch.delenv("RAY_SANDBOX_BACKEND", raising=False)
    assert resolve_backend_factory() is GVisorSandboxBackend


def test_reaper_cli_serializes_actor_by_reference(monkeypatch):
    # Defining the actor in __main__ captures non-picklable GCS descriptors.
    remote = Mock()
    monkeypatch.setattr(reaper.ray, "init", Mock())
    monkeypatch.setattr(
        reaper.ray, "get_runtime_context", lambda: Mock(get_node_id=lambda: NODE)
    )
    monkeypatch.setattr(reaper.ray, "remote", remote)
    monkeypatch.setattr(reaper.ray, "get", Mock())
    runpy.run_module("akernel_ray_backend", run_name="__main__")
    (actor,) = remote.call_args.args
    assert cloudpickle.loads(cloudpickle.dumps(actor)) is reaper.Reaper
    options = remote.return_value.options.call_args.kwargs
    assert options["num_cpus"] == 0
    assert options["namespace"] == leases.namespace()
    strategy = options["scheduling_strategy"]
    assert strategy.node_id == NODE and not strategy.soft


@pytest.mark.parametrize("replaced", [False, True])
def test_late_host_flags_do_not_survive_reaping(store, replaced):
    host = leases.Lease("test", ID)
    host.claim(NODE, OWNER)
    host.stop()
    cleanup = leases.Lease("test", ID, OWNER)
    cleanup.finish()
    assert cleanup.release_if_clean()
    assert not store

    if replaced:
        replacement = leases.Lease("test", ID)
        replacement.claim(NODE, "c" * 32)
        replacement.mark_known()
    before = store.copy()
    host.mark_known()
    host.stop()
    host.finish()
    assert store == before


def test_failed_flag_ownership_check_preserves_claim(store, monkeypatch):
    host = leases.Lease("test", ID)
    host.claim(NODE, OWNER)
    original = host.binding()
    monkeypatch.setattr(host, "binding", Mock(side_effect=ConnectionError("offline")))
    with pytest.raises(ConnectionError, match="offline"):
        host.stop()
    assert leases.Lease("test", ID).binding() == original
    assert host.stopped()
