# Copyright (c) 2026 Ant Group Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Node-local sandboxd lifecycle adapter. Only a trusted Ray Worker may use it."""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Union
from uuid import uuid4

import grpc
from ray.experimental.sandbox.backend.base import (
    BaseSandboxBackend,
    SandboxStatus,
)
from ray.experimental.sandbox.config import (
    DOCKER_DEFAULT_CAPABILITIES,
    SandboxConfig,
    parse_memory_bytes,
)
from ray.experimental.sandbox.exceptions import (
    SandboxCreationError,
    SandboxError,
    SandboxNotFoundError,
)

from .generated import sandbox_api_pb2 as pb
from .generated.sandbox_api_pb2_grpc import SandboxServiceStub
from .guest import (
    PYTHON,
    Guest,
    run_guest,
    submit_guest_cleanup,
    wait_for_cleanup_retry,
)
from .image import (
    IMAGE_PROCESS_PATH,
    PassthroughImageManager,
    image_workdir,
)

if TYPE_CHECKING:
    from .lifecycle import Lease

OWNER = "ray-sandbox-owner"
ATTEMPT = "ray-start-attempt"
logger = logging.getLogger(__name__)


class _FailedStart(Exception):
    """The daemon confirmed this attempt failed before launching the runtime."""


def _trailers(exc):
    get = getattr(exc, "trailing_metadata", None)
    return (get() or ()) if get else ()


def instance_id(sandbox_id: str, namespace: str, owner: str) -> str:
    """A stale delete from an earlier generation cannot address a new guest."""
    if not re.fullmatch(r"sb-[0-9a-f]{22}", sandbox_id):
        raise ValueError("Invalid Ray sandbox ID")
    digest = hashlib.sha256(f"{namespace}\0{sandbox_id}\0{owner}".encode()).hexdigest()
    return "sbox-sb-" + digest[:32]


def _memory_mib(memory):
    size = parse_memory_bytes(memory) or 0
    mib, remainder = divmod(size, 1024**2)
    if mib <= 0 or remainder:
        raise SandboxCreationError(
            "sandboxd requires a positive memory limit in whole MiB"
        )
    return mib


def start_request(instance, owner, config):
    request = pb.StartRequest(
        sandbox_id=instance,
        runtime="runsc",
        rootfs=pb.RootfsConfig(type=pb.IMAGE, image_url=config.image),
        command=[PYTHON, "-I", "-S", "-c", "import signal; signal.pause()"],
        # The requested directory may not exist in the image. The readiness
        # probe creates it before the first command uses it as the guest cwd.
        cwd="/",
        inject_entrypoint="" if config.workdir else IMAGE_PROCESS_PATH,
        envs=config.env,
        resources={
            "CPU": float(Decimal(str(config.cpu)) * 1000),
            "Memory": _memory_mib(config.memory),
        },
        labels={OWNER: owner},
    )
    request.network_policy.traffic.default_action = pb.NETWORK_POLICY_ACTION_DENY
    request.network_policy.dns.default_action = pb.NETWORK_POLICY_ACTION_DENY
    return request


class NodeClient:
    def __init__(self):
        if sys.platform != "linux":
            raise SandboxError("sandboxd requires a Linux Worker")
        socket = os.environ.get("RAY_SANDBOXD_SOCKET", "/run/sandboxd/sandboxd.sock")
        if not Path(socket).is_absolute():
            raise SandboxError("sandboxd requires an absolute Unix socket path")
        socket = Path(socket).resolve(strict=True)
        mode = socket.stat().st_mode
        if not stat.S_ISSOCK(mode) or (
            mode & stat.S_IWOTH
            and all(p.stat().st_mode & stat.S_IXOTH for p in socket.parents)
        ):
            raise SandboxError("sandboxd requires a private Unix management socket")
        self.root = Path(os.environ.get("RAY_SANDBOXD_ROOT", "/var/lib/sandboxd/root"))
        if not self.root.is_absolute():
            raise SandboxError("sandboxd requires an absolute state root")
        self.channel = grpc.insecure_channel(
            "unix:" + str(socket), options=[("grpc.enable_retries", 0)]
        )
        self.stub = SandboxServiceStub(self.channel)

    def lookup(self, instance, owner, *, attempt=None):
        try:
            rows = self.stub.List(
                pb.ListSandboxesRequest(id=instance), timeout=3
            ).sandboxes
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                if attempt and (
                    "sandboxd-preparation-failed-attempt",
                    attempt,
                ) in _trailers(exc):
                    raise _FailedStart from exc
                return None
            raise
        if (
            len(rows) != 1
            or rows[0].id != instance
            or rows[0].runtime != "runsc"
            or rows[0].labels.get(OWNER) != owner
        ):
            raise SandboxError("Cannot establish sandboxd instance ownership")
        return rows[0]

    def verify_limits(
        self, instance, config, cgroups=Path("/sys/fs/cgroup"), proc=Path("/proc")
    ):
        # List does not populate SandboxStatus.resources in the pinned server.
        # The bundle records the allocated (possibly pooled) cgroup path.
        bundle = json.loads(
            (self.root / "containers" / instance / "config.json").read_bytes()
        )
        # sandboxd creates the OCI spec from the operator's node template.
        # The fixed HTTP profile must agree with Ray's default capabilities.
        process = bundle["process"]
        user = process["user"]
        if user["uid"] != 0 or user["gid"] != 0 or user.get("additionalGids"):
            raise SandboxError("Unexpected sandboxd guest credentials")
        caps = process["capabilities"]
        expected = set(DOCKER_DEFAULT_CAPABILITIES)
        for key in ("bounding", "effective", "permitted"):
            if set(caps[key]) != expected:
                raise SandboxError(f"Unexpected sandboxd {key} capabilities")
        if caps.get("inheritable") or caps.get("ambient"):
            raise SandboxError("Unexpected inherited sandboxd capabilities")
        path = Path(bundle["linux"].get("cgroupsPath", ""))
        if not path.is_absolute() or path == Path("/") or ".." in path.parts:
            raise SandboxError("Missing per-sandbox cgroup")
        state = json.loads(
            subprocess.check_output(
                [
                    os.environ.get("RAY_SANDBOXD_RUNSC", "/usr/local/bin/runsc"),
                    "--root",
                    str(self.root / "runsc"),
                    "state",
                    instance,
                ],
                timeout=5,
            )
        )
        if (
            state["id"] != instance
            or state["status"] != "running"
            or int(state["pid"]) <= 1
        ):
            raise SandboxError("Could not identify the running runsc sentry")
        membership = (proc / str(int(state["pid"])) / "cgroup").read_text().splitlines()
        if not any(
            line.startswith("0::") and Path(line[3:]).is_relative_to(path)
            for line in membership
        ):
            raise SandboxError("runsc sentry is outside the allocated cgroup")
        group = cgroups / path.relative_to("/")
        quota, period = (group / "cpu.max").read_text().split()
        memory = (group / "memory.max").read_text().strip()
        if (
            quota == "max"
            or int(quota) != Decimal(str(config.cpu)) * int(period)
            or memory != str(parse_memory_bytes(config.memory))
        ):
            raise SandboxError(
                "Worker cgroup v2 CPU or memory cap differs from requested limit"
            )


def reclaim(client, lease, instance, owner):
    """A missing entry is conclusive only once Start's outcome is known."""
    for _ in range(3):
        known_before_list = lease.known()
        try:
            current = client.lookup(instance, owner, attempt=lease.attempt)
        except _FailedStart:
            lease.mark_known()
            return True
        if current is None:
            return known_before_list
        lease.mark_known()
        try:
            client.stub.Delete(pb.DeleteRequest(id=instance), timeout=5)
        except grpc.RpcError as exc:
            if exc.code() not in (
                grpc.StatusCode.NOT_FOUND,
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED,
            ):
                raise
    return client.lookup(instance, owner) is None


class _LocalStartOutcome:
    """A direct SandboxRuntime owns its instances within the calling process."""

    def __init__(self):
        self._known = False
        self.attempt = uuid4().hex

    def known(self):
        return self._known

    def mark_known(self):
        self._known = True


@dataclass
class _Instance:
    guest: Guest
    owner: str
    outcome: Union[_LocalStartOutcome, "Lease"]
    ready: bool = False
    uses_image_workdir: bool = False
    delete_lock: threading.Lock = field(default_factory=threading.Lock)


class SandboxdSandboxBackend(BaseSandboxBackend):
    """Create runsc guests through the worker's private sandboxd daemon.

    A direct runtime owns its guests locally. A managed HTTP Host records a
    lease before Start so an independent reaper can finish interrupted work.
    """

    def __init__(self, *, lease=None):
        from .lifecycle import current_lease

        super().__init__(PassthroughImageManager())
        self._lease = lease if lease is not None else current_lease()
        self._instances = {}

    @cached_property
    def client(self):
        return NodeClient()

    def check_resources(self, cpu=0.0, memory=0):
        if not math.isfinite(cpu) or cpu <= 0:
            raise SandboxCreationError("sandboxd requires a positive CPU limit")
        _memory_mib(memory)

    def create_sandbox(self, config: SandboxConfig) -> str:
        self.check_resources(config.cpu, config.memory)
        if (
            config.network != "none"
            or config.dns is not None
            or config.cidr_allowlist is not None
        ):
            raise SandboxCreationError("sandboxd requires network=none")
        if (
            config.capabilities not in (None, DOCKER_DEFAULT_CAPABILITIES)
            or not config.rootless
        ):
            raise SandboxCreationError(
                "sandboxd uses node-managed capabilities and credentials"
            )
        if (
            config.gpu_ids
            or config.mounts
            or parse_memory_bytes(config.disk)
            or config.oom_score_adj is not None
            or config._oci_spec_transform_fn
            or config._ignore_cgroups
        ):
            raise SandboxCreationError(
                "sandboxd does not support GPUs, mounts, disk limits, OOM adjustment or OCI/cgroup overrides"
            )
        if not math.isfinite(config.timeout_seconds) or config.timeout_seconds <= 0:
            raise SandboxCreationError("sandboxd requires a positive start timeout")

        client = self.client
        if self._lease is None:
            instance = "sbox-sb-" + uuid4().hex
            owner = uuid4().hex
        else:
            import ray

            ctx = ray.get_runtime_context()
            owner = ctx.get_actor_id()
            if not owner:
                raise SandboxCreationError(
                    "Managed sandboxd creation requires a host actor"
                )
            instance = instance_id(self._lease.id, self._lease.ray_namespace, owner)
        request = start_request(instance, owner, config)
        box = _Instance(
            Guest(instance, client.root, config),
            owner,
            self._lease or _LocalStartOutcome(),
            uses_image_workdir=bool(request.inject_entrypoint),
        )
        if self._lease is not None:
            # Only the winner may dispatch or roll back this ID.
            self._lease.claim(ctx.get_node_id(), owner)
        request.labels[ATTEMPT] = box.outcome.attempt
        self._instances[instance] = box
        try:
            self._start(box, request, config)
        except Exception as error:
            try:
                self.delete_sandbox(instance)
            except Exception as cleanup_error:
                logger.warning(
                    "Original-node cleanup pending for %s", instance, exc_info=True
                )
                if self._lease is None:
                    submit_guest_cleanup(self._retry_cleanup(instance))
                # Retain the ID for a later delete on this same runtime.
                failure = SandboxCreationError(
                    f"Start failed for {instance}: {error}. Cleanup pending: {cleanup_error}"
                )
                failure.sandbox_id = instance
                raise failure from error
            raise
        return instance

    async def _retry_cleanup(self, instance):
        # A lost Start reply can race the first List. A direct runtime has no
        # Serve sweeper, so retry locally while keeping explicit delete usable.
        for delay in (1, 2, 4, 8, 16, 30):
            await wait_for_cleanup_retry(delay)
            if instance not in self._instances:
                return
            try:
                await asyncio.to_thread(self.delete_sandbox, instance)
                return
            except Exception:
                logger.debug("Retrying sandboxd cleanup of %s", instance, exc_info=True)
        logger.warning("Unconfirmed sandboxd cleanup for %s", instance)

    def _start(self, box, request, config):
        instance = request.sandbox_id
        deadline = time.monotonic() + config.timeout_seconds
        if self._lease and self._lease.stopped():
            box.outcome.mark_known()
            raise SandboxError("Sandbox creation cancelled")
        start_error = None
        try:
            result = self.client.stub.Start(request, timeout=config.timeout_seconds)
        except grpc.RpcError as exc:
            code = exc.code()
            # An application error can follow launch and a failed rollback.
            # Retain its details, but require independent evidence in reclaim().
            reported_failure = code == grpc.StatusCode.DEADLINE_EXCEEDED and (
                "sandboxd-start-failure",
                "true",
            ) in _trailers(exc)
            if reported_failure or code in (
                grpc.StatusCode.INVALID_ARGUMENT,
                grpc.StatusCode.FAILED_PRECONDITION,
                grpc.StatusCode.UNAUTHENTICATED,
                grpc.StatusCode.PERMISSION_DENIED,
                grpc.StatusCode.NOT_FOUND,
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                grpc.StatusCode.UNIMPLEMENTED,
            ):
                raise SandboxCreationError(exc.details()) from exc
            # An ambiguous Start may already have committed on the node.
            # Inspect by ID below. Never retry Start.
            if code not in (
                grpc.StatusCode.DEADLINE_EXCEEDED,
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.UNKNOWN,
                grpc.StatusCode.CANCELLED,
            ):
                raise
            start_error = exc
        else:
            if result.code:
                raise SandboxCreationError(
                    f"sandboxd rejected Start ({result.code}): {result.message}"
                )
            if result.id != instance:
                raise SandboxError("Unexpected sandboxd Start response")
            box.outcome.mark_known()

        for attempt in range(5):
            try:
                status = self.client.lookup(
                    instance, box.owner, attempt=box.outcome.attempt
                )
            except _FailedStart:
                box.outcome.mark_known()
                reason = start_error.code().name if start_error else "no instance"
                raise SandboxCreationError(
                    f"sandboxd Start failed ({reason}) for {instance}"
                ) from start_error
            except grpc.RpcError as exc:
                if attempt == 4 or exc.code() not in (
                    grpc.StatusCode.UNAVAILABLE,
                    grpc.StatusCode.DEADLINE_EXCEEDED,
                ):
                    raise
                status = None
            if status is not None:
                box.outcome.mark_known()
                break
            time.sleep(0.2)
        else:
            reason = f" ({start_error.code().name})" if start_error else ""
            raise SandboxError(
                f"sandboxd Start outcome unknown{reason}; cleanup pending"
            ) from start_error
        if status.state != pb.SANDBOX_STATE_RUNNING:
            raise SandboxError("sandboxd instance exited during start")
        self.client.verify_limits(instance, config)
        if box.uses_image_workdir:
            # The daemon defaults its init process to /. Resolve the command
            # cwd from the metadata of the exact image it mounted.
            cwd = image_workdir(self.client.root, instance)
            box.guest.config = replace(config, workdir=cwd)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("sandboxd start deadline expired")
        probe = run_guest(
            box.guest.call(
                "import os, sys\n"
                "os.makedirs(sys.argv[1], exist_ok=True)\n"
                "os.chdir(sys.argv[1])\n"
                "print('ready')",
                args=[box.guest.config.workdir],
                timeout=remaining,
                limit=16,
            )
        )
        if self._lease and self._lease.stopped():
            raise SandboxError("Sandbox creation cancelled")
        if probe != b"ready\n":
            raise SandboxError("Guest readiness probe failed")
        box.ready = True

    def _ready_instance(self, sandbox_id):
        box = self._instances.get(sandbox_id)
        if box is None or not box.ready:
            raise SandboxNotFoundError(f"No ready sandboxd guest {sandbox_id}")
        return box

    def _guest(self, sandbox_id):
        return self._ready_instance(sandbox_id).guest

    def get_config(self, sandbox_id):
        return self._guest(sandbox_id).config

    def get_status(self, sandbox_id):
        box = self._instances.get(sandbox_id)
        if box is None:
            return SandboxStatus.TERMINATED
        row = self.client.lookup(sandbox_id, box.owner)
        if row is None or row.state == pb.SANDBOX_STATE_EXITED:
            return SandboxStatus.TERMINATED
        if row.state != pb.SANDBOX_STATE_RUNNING:
            return SandboxStatus.ERROR
        return SandboxStatus.RUNNING if box.ready else SandboxStatus.PENDING

    def get_termination_reason(self, sandbox_id):
        if sandbox_id not in self._instances:
            return None
        if self.get_status(sandbox_id) in (
            SandboxStatus.TERMINATED,
            SandboxStatus.ERROR,
        ):
            return "sandboxd no longer reports a running guest"
        return None

    def exec_command(
        self,
        sandbox_id,
        command,
        timeout=None,
        cwd=None,
        env=None,
        shell=None,
        user=None,
        combine_output=False,
        max_output_bytes=None,
    ):
        return run_guest(
            self._guest(sandbox_id).exec_command(
                command,
                timeout,
                cwd,
                env,
                shell,
                user,
                combine_output,
                max_output_bytes,
            )
        )

    def write_file(self, sandbox_id, path, content, append=False):
        self._guest(sandbox_id).write_file(path, content, append)

    def read_file(self, sandbox_id, path, max_bytes=None):
        return self._guest(sandbox_id).read_file(path, max_bytes)

    def delete_sandbox(self, sandbox_id):
        box = self._instances.get(sandbox_id)
        if box is None:
            return
        with box.delete_lock:
            if self._instances.get(sandbox_id) is not box:
                return
            box.ready = False
            if self._lease:
                self._lease.stop()
            if not reclaim(self.client, box.outcome, sandbox_id, box.owner):
                raise SandboxError(
                    "Start outcome unknown; original-node cleanup pending"
                )
            if self._lease:
                self._lease.finish()
            self._instances.pop(sandbox_id, None)

    def checkpoint_sandbox(self, sandbox_id, *args, **kwargs):
        raise NotImplementedError("sandboxd checkpoints are unsupported")

    def restore_sandbox(self, checkpoint_path, *args, **kwargs):
        raise NotImplementedError("sandboxd restores are unsupported")

    def delete_checkpoint(self, checkpoint_path):
        raise NotImplementedError("sandboxd checkpoints are unsupported")

    def pause_sandbox(self, sandbox_id, timeout_seconds=None):
        raise NotImplementedError("sandboxd pause is unsupported")

    def resume_sandbox(self, sandbox_id, timeout_seconds=None):
        raise NotImplementedError("sandboxd resume is unsupported")
