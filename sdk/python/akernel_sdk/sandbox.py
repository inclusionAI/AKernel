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

"""Public Sandbox API for AKernel."""

from __future__ import annotations

import builtins
import logging
import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType

from ._addresses import Endpoint, gateway_endpoint_from_env
from ._backends.base import (
    Backend,
    BackendConfig,
    BackendSession,
    SandboxConnectSpec,
    SandboxSpec,
    SnapshotRestoreSpec,
)
from ._backends.errors import BackendOperationError, retain_failure_context
from ._backends.registry import load_backend
from ._dockerfile_launch import DockerfileLaunch
from ._dualmethod import DualMethod
from ._ephemeral_images import (
    Retention,
    assignment_fence,
    bind_dind_cache,
    deliver_receipt,
    finish_image_hold,
)
from ._fork import ForkCleanupError, retain_fork_failure
from ._sandbox_resources import (
    normalize_xpu,
    validate_storage_limit_mb,
    validate_storage_mb,
)
from ._sandboxes import SandboxPaginator, SandboxQuery
from ._sandboxes import sandbox_id as _sandbox_id
from ._snapshots import SnapshotPaginator, optional_name
from ._snapshots import snapshot_id as _snapshot_id
from ._timeouts import resolve_create_timeout, validate_init_timeout
from .commands import CommandHandle, Commands
from .filesystem import Filesystem
from .pty import Pty
from .types import (
    Access,
    HttpReverseTunnel,
    Mount,
    NetworkPolicy,
    S3Config,
    SandboxInfo,
    SnapshotInfo,
)

logger = logging.getLogger(__name__)


def _cancel_image_hold(retention: Retention, hold: str, failure: BaseException) -> None:
    if getattr(failure, "outcome", None) != "not_started":
        return
    try:
        retention.request("cancel", hold=hold)
    except Exception as cleanup:
        retain_failure_context(failure, None, cleanup)
        logger.warning("Could not cancel image retention hold", exc_info=True)


def _bind_image_hold(retention: Retention, hold: str, session: BackendSession) -> None:
    retention.request(
        "bind", hold=hold, environment_id=session.id, **assignment_fence(session)
    )


def _validate_port(name: str, port: int) -> None:
    if isinstance(port, bool) or not isinstance(port, int):
        raise TypeError(f"{name} must be an integer")
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be between 1 and 65535")


def _normalize_ports(port_forwardings: Sequence[int] | None) -> list[int]:
    if port_forwardings is None:
        return []
    if isinstance(port_forwardings, (str, bytes)):
        raise TypeError("port_forwardings must be a sequence of integers")
    ports = list(port_forwardings)
    for port in ports:
        _validate_port("forwarded port", port)
    if len(set(ports)) != len(ports):
        raise ValueError("port_forwardings must not contain duplicate ports")
    return ports


def _normalize_mounts(
    mounts: Sequence[Mount] | None, for_image: Callable[[str | None], Retention | None]
) -> list[Mount]:
    if mounts is None:
        return []
    if isinstance(mounts, (str, bytes)):
        raise TypeError("mounts must be a sequence of Mount objects")
    result = list(mounts)
    if not all(isinstance(mount, Mount) for mount in result):
        raise TypeError("mounts must contain only Mount objects")
    for mount in result:
        if mount.image_url and for_image(mount.image_url) is not None:
            raise ValueError(
                f"OCI mount {mount.target!r} requires a durable image. "
                "Temporary build images are supported as sandbox roots."
            )
    return result


def _normalize_labels(
    labels: Mapping[str, str] | None,
) -> Mapping[str, str] | None:
    # Reject invalid creation inputs before acquiring temporary image holds.
    if labels is None:
        return None
    if not isinstance(labels, Mapping):
        raise TypeError("labels must be a mapping")
    if len(labels) > 256:
        raise ValueError("labels must contain at most 256 entries")
    for key, value in labels.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError("labels must map strings to strings")
        if not key.strip() or ":" in key or "=" in key:
            raise ValueError("labels require nonempty keys without ':' or '='")
    return MappingProxyType(dict(labels))


def _normalize_extra_config(
    extra_config: Mapping[str, object] | None,
) -> Mapping[str, object]:
    """Validate and defensively copy runtime-owned JSON configuration."""

    if extra_config is None:
        return MappingProxyType({})
    if not isinstance(extra_config, Mapping):
        raise TypeError("extra_config must be a mapping")
    if "managedRuntimeProfile" in extra_config:
        raise ValueError(
            "managedRuntimeProfile was removed; use a runsc image, storage_mb "
            'and extra_config={"dind": True, "dockerStorageMB": N} on create. '
            "Restore native checkpoints with the original DinD configuration."
        )

    active_containers: set[int] = set()

    def normalize(value: object, path: str) -> object:
        if value is None or isinstance(value, (bool, int, str)):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"{path} must contain only finite numbers")
            return value
        if isinstance(value, Mapping):
            marker = id(value)
            if marker in active_containers:
                raise ValueError("extra_config must not contain circular references")
            active_containers.add(marker)
            try:
                result: dict[str, object] = {}
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise TypeError(f"{path} keys must be strings")
                    result[key] = normalize(item, f"{path}.{key}")
                return result
            finally:
                active_containers.remove(marker)
        if isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            marker = id(value)
            if marker in active_containers:
                raise ValueError("extra_config must not contain circular references")
            active_containers.add(marker)
            try:
                return [
                    normalize(item, f"{path}[{index}]")
                    for index, item in enumerate(value)
                ]
            finally:
                active_containers.remove(marker)
        raise TypeError(f"{path} contains a non-JSON-compatible value")

    normalized = normalize(extra_config, "extra_config")
    assert isinstance(normalized, dict)
    return MappingProxyType(normalized)


def _validate_integer(
    name: str,
    value: int,
    *,
    minimum: int,
) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be greater than or equal to {minimum}")


class Sandbox:
    """A remote AKernel sandbox.

    The public API is backend-neutral. The selected backend and cluster
    determine which sandbox runtime identifiers are available.
    """

    _bound_backend: Backend | None = None
    _bound_config: BackendConfig | None = None
    _bound_gateway: Endpoint | None = None

    @classmethod
    def _retention_for_image(cls, image: str | None) -> Retention | None:
        if cls._bound_config is None:
            return Retention.for_image(image)
        return Retention.for_image(image, cls._bound_config)

    @classmethod
    def _backend(cls) -> Backend:
        return cls._bound_backend if cls._bound_backend is not None else load_backend()

    def __init__(
        self,
        image: str | None = None,
        rootfs: S3Config | None = None,
        runtime: str = "runsc",
        cpu: int = 1000,
        memory: int = 4096,
        cpu_limit: int = 0,
        mem_limit: int = 0,
        idle_timeout: int = 300,
        schedule_timeout: int = 30,
        env: Mapping[str, str] | None = None,
        name: str | None = None,
        cwd: str | None = None,
        port_forwardings: Sequence[int] | None = None,
        mounts: Sequence[Mount] | None = None,
        reverse_tunnel: HttpReverseTunnel | None = None,
        detached: bool = False,
        node_id: str | None = None,
        *,
        labels: Mapping[str, str] | None = None,
        failover: bool = False,
        inherit_entrypoint: bool = False,
        xpu: str | None = None,
        storage_mb: int | None = None,
        storage_limit_mb: int = 0,
        network_policy: NetworkPolicy | None = None,
        access: Access | None = None,
        dockerfile: DockerfileLaunch | None = None,
        extra_config: Mapping[str, object] | None = None,
        create_timeout: int | None = None,
        init_timeout: int = 30,
    ) -> None:
        """Create and wait for a sandbox to become ready.

        Args:
            image: OCI image used as the sandbox root filesystem.
            rootfs: S3-compatible EROFS root filesystem configuration.
            runtime: Sandbox runtime identifier. Defaults to ``runsc``;
                availability is determined by the backend and cluster.
            cpu: Requested CPU in millicores.
            memory: Requested memory in MiB.
            cpu_limit: CPU limit in millicores, or zero to follow ``cpu``.
            mem_limit: Memory limit in MiB, or zero to follow ``memory``.
            idle_timeout: Seconds before an idle sandbox is reclaimed.
            schedule_timeout: Positive scheduling timeout in seconds.
            create_timeout: Optional total logical creation budget; minimum
                schedule_timeout + init_timeout + 30 seconds. Omission derives
                that minimum. Not a running lifetime or cleanup deadline.
            init_timeout: Native execution initialization budget, in integer
                seconds (1..86400, default 30). Retained by the server for
                reload/failover. Independent of client transport deadlines;
                see the SDK guide for lifecycle-specific stage coverage.
            env: Environment variables applied to the sandbox process.
            name: Optional stable name for a detached sandbox.
            cwd: Default working directory for subsequent ``commands.run()``
                calls that omit ``cwd``. The directory and any missing parents
                are created before the sandbox is returned. This does not
                override the inherited image entrypoint's working directory,
                which uses the image's OCI WORKDIR when
                ``inherit_entrypoint=True``.
            port_forwardings: Sandbox TCP ports exposed through the gateway.
            mounts: Additional read-only OCI/S3 mounts or explicit node HostPath
                bind mounts for trusted management callers. HostPath writes
                require ``Mount(..., read_only=False)``.
            reverse_tunnel: SDK-side HTTP service exposed inside the sandbox.
            detached: Keep the sandbox alive when this client closes.
            node_id: Require placement on a specific AKernel node.
            labels: String labels for the new ADX Environment.
            failover: Restore the same logical sandbox from its latest
                checkpoint after failure. A shared checkpoint can move to
                another eligible node; `node_id` still requires the specified
                node. Use :meth:`reload` to request rollback explicitly.
            inherit_entrypoint: Start the OCI image's effective ENTRYPOINT and
                CMD as the sandbox workload. Valid only with ``image``.
            xpu: Experimental whole-device accelerator request in
                ``type:model:count`` format. Currently only exact-model NVIDIA
                GPU requests are supported. The backend validates runtime
                compatibility.
            storage_mb: Experimental storage scheduling quota in MiB, reserved
                when placing the sandbox. When omitted, a positive
                ``storage_limit_mb`` is reserved, or the cluster default is
                used if no positive limit is given.
            storage_limit_mb: Actual hard limit on writable root filesystem
                capacity in MiB. Zero follows ``storage_mb`` or the cluster
                default. A positive limit must be at least ``storage_mb`` when
                that scheduling quota is specified. The backend validates
                runtime compatibility.
            network_policy: Optional creation-time network policy. Omitting it
                leaves sandbox networking unrestricted.
            access: Optional creation-time selective HTTP rules. Requires an
                ADX SDK and node with inline access support. Only non-secret
                header values are supported. Omit to skip selective delivery.
            dockerfile: Supported Dockerfile direct-launch configuration.
                Dockerfile direct launch remains available as a supported
                capability. Its documented strict subset evolves incrementally
                with production experience; unsupported inputs fail closed. The
                specific API surface may evolve, with documentation and migration
                guidance for material changes. ``FROM`` supplies only the root
                filesystem; its OCI ENV, USER, WORKDIR, CMD and ENTRYPOINT
                configuration is not inherited. The sandbox applies only state
                explicitly declared in this Dockerfile, then executes build-time
                instructions in-sandbox. Mutually exclusive with ``image`` and
                ``rootfs``.
            extra_config: Optional JSON-compatible configuration owned by the
                selected runtime. With ``dind`` enabled, specify a positive
                ``dockerStorageMB`` and an explicit root storage request or limit.
                The SDK adds Docker capacity to both values for ADX.

        Raises:
            TypeError: An argument has an invalid type.
            ValueError: Arguments are invalid or mutually incompatible.
            RuntimeError: The backend cannot create or initialize the sandbox.
        """

        create_timeout = resolve_create_timeout(
            schedule_timeout, init_timeout, create_timeout
        )
        if image is not None and (not isinstance(image, str) or not image.strip()):
            raise ValueError("image must be a non-empty string")
        if rootfs is not None and not isinstance(rootfs, S3Config):
            raise TypeError("rootfs must be an S3Config")
        if dockerfile is not None:
            if not isinstance(dockerfile, DockerfileLaunch):
                raise TypeError("dockerfile must be a DockerfileLaunch")
        if sum(value is not None for value in (image, rootfs, dockerfile)) > 1:
            raise ValueError(
                "image, rootfs and dockerfile are mutually exclusive: at most one "
                "may be given"
            )
        if not isinstance(runtime, str):
            raise TypeError("runtime must be a string")
        runtime = runtime.strip()
        if not runtime:
            raise ValueError("runtime must be a non-empty string")
        normalized_xpu = normalize_xpu(xpu)
        validate_storage_mb(storage_mb)
        validate_storage_limit_mb(storage_limit_mb, storage_mb)
        if access is not None and not isinstance(access, Access):
            raise TypeError("access must be an Access or None")
        if network_policy is not None and not isinstance(network_policy, NetworkPolicy):
            raise TypeError("network_policy must be a NetworkPolicy or None")
        _validate_integer("cpu", cpu, minimum=1)
        _validate_integer("memory", memory, minimum=1)
        _validate_integer("cpu_limit", cpu_limit, minimum=0)
        _validate_integer("mem_limit", mem_limit, minimum=0)
        _validate_integer("idle_timeout", idle_timeout, minimum=0)
        _validate_integer("schedule_timeout", schedule_timeout, minimum=1)
        if cpu_limit and cpu_limit < cpu:
            raise ValueError("cpu_limit must be 0 or greater than or equal to cpu")
        if mem_limit and mem_limit < memory:
            raise ValueError("mem_limit must be 0 or greater than or equal to memory")
        if env is not None:
            if not isinstance(env, Mapping) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in env.items()
            ):
                raise TypeError("env must map strings to strings")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ValueError("name must be a non-empty string")
        if cwd is not None:
            if not isinstance(cwd, str):
                raise TypeError("cwd must be a string")
            if not cwd.startswith("/"):
                raise ValueError("cwd must be an absolute POSIX path")
        if not isinstance(detached, bool):
            raise TypeError("detached must be a boolean")
        if not isinstance(failover, bool):
            raise TypeError("failover must be a boolean")
        if not isinstance(inherit_entrypoint, bool):
            raise TypeError("inherit_entrypoint must be a boolean")
        if inherit_entrypoint and image is None:
            raise ValueError("inherit_entrypoint requires an image")
        if node_id is not None:
            if not isinstance(node_id, str):
                raise TypeError("node_id must be a string")
            if not node_id.strip():
                raise ValueError("node_id must be a non-empty string")
        if reverse_tunnel is not None and not isinstance(
            reverse_tunnel, HttpReverseTunnel
        ):
            raise TypeError("reverse_tunnel must be an HttpReverseTunnel")

        normalized_extra_config = _normalize_extra_config(extra_config)
        ports = _normalize_ports(port_forwardings)
        mount_list = _normalize_mounts(mounts, self._retention_for_image)
        normalized_labels = _normalize_labels(labels)
        if reverse_tunnel is not None:
            conflicts = set(ports).intersection(
                {reverse_tunnel.reverse_port, reverse_tunnel.listen_port}
            )
            if conflicts:
                rendered = ", ".join(str(port) for port in sorted(conflicts))
                raise ValueError(
                    f"reverse tunnel ports conflict with port_forwardings: {rendered}"
                )

        parsed_dockerfile = None
        if dockerfile is not None:
            from ._dockerfile import parse_dockerfile

            parsed_dockerfile = parse_dockerfile(dockerfile.context, strict=True)
            image = parsed_dockerfile.base_image
            if not isinstance(image, str) or not image.strip():
                raise ValueError("Dockerfile base image must be a non-empty string")

        retention = self._retention_for_image(image)
        if retention is not None:
            if detached or failover:
                raise ValueError(
                    "Temporary images require an owned sandbox without failover"
                )
            if name is None:
                name = f"environment-{uuid.uuid4()}"

        self._session: BackendSession | None = None
        self._startup_command: CommandHandle | None = None
        self._pty: Pty | None = None
        self._closed = False
        self._terminated = detached
        self._remote_deleted = False
        self._image_hold: tuple[Retention, str] | None = None
        self._dind_hold: tuple[Retention, str] | None = None
        self._termination_confirmed = False
        self._detached = detached
        self._reverse_tunnel = reverse_tunnel
        self._forwarded_ports = set(ports)
        self._image = image
        self._cpu: int | None = cpu
        self._memory: int | None = memory
        self._xpu = normalized_xpu
        self._storage_mb = storage_mb
        self._inherit_entrypoint = inherit_entrypoint
        self._id = ""

        backend = self._backend()
        hold = None
        if retention is not None:
            hold = retention.request("acquire", reference=image, name=name)["id"]
            self._image_hold = (retention, hold)
        spec = SandboxSpec(
            image_hold_id=hold,
            image_retention=retention,
            image=image,
            retained_image=image if retention is not None else None,
            rootfs=rootfs,
            runtime=runtime,
            cpu=cpu,
            memory=memory,
            cpu_limit=cpu_limit,
            mem_limit=mem_limit,
            idle_timeout=idle_timeout,
            schedule_timeout=schedule_timeout,
            env=MappingProxyType(dict(env or {})),
            name=name,
            command_cwd=cwd,
            port_forwardings=tuple(ports),
            mounts=tuple(mount_list),
            reverse_tunnel=reverse_tunnel,
            detached=detached,
            failover=failover,
            inherit_entrypoint=inherit_entrypoint,
            node_id=node_id,
            xpu=normalized_xpu,
            storage_mb=storage_mb,
            storage_limit_mb=storage_limit_mb,
            access=access,
            network_policy=(
                None
                if network_policy is None or network_policy.is_empty
                else network_policy
            ),
            labels=normalized_labels,
            extra_config=normalized_extra_config,
            create_timeout=create_timeout,
            init_timeout=init_timeout,
        )
        try:
            self._session = backend.create(spec)
        except BaseException as failure:
            if retention is not None and hold is not None:
                _cancel_image_hold(retention, hold, failure)
            raise
        try:
            self._id = self._session.id
            if retention is not None and hold is not None:
                _bind_image_hold(retention, hold, self._session)
            self._files = Filesystem(self._session.files)
            self._commands = Commands(self._session.commands)
            self._pty = Pty(self._id, driver=self._session.pty)
            if dockerfile is not None and parsed_dockerfile is not None:
                from ._dockerfile_runner import apply_dockerfile

                apply_result = apply_dockerfile(
                    self,
                    parsed_dockerfile,
                    dockerfile.context,
                    auto_start_cmd=dockerfile.auto_start_cmd,
                    run_timeout=dockerfile.run_timeout,
                )
                self._startup_command = apply_result.startup_command
        except BaseException as failure:
            retain_failure_context(failure, self._session.id)
            self._closed = True
            try:
                self._rollback_creation(self._session)
            except Exception as error:
                retain_failure_context(failure, self._session.id, error)
                logger.warning(
                    "failed to roll back a partially initialized sandbox",
                    exc_info=True,
                )
            try:
                self._session.close()
            except Exception as error:
                retain_failure_context(failure, self._session.id, error)
                logger.warning(
                    "failed to close a partially initialized sandbox session",
                    exc_info=True,
                )
            raise

    def create_snapshot(
        self, name: str | None = None, *, timeout: int = 300
    ) -> SnapshotInfo:
        """Save a reusable memory/filesystem snapshot and keep this sandbox running.

        Runtime support is required. External services, client-side Python state
        and open client transports are not captured. The snapshot outlives its
        source; explicitly delete it when no longer needed. An ambiguous failure
        is propagated with request/outcome context, never automatically retried.
        ``timeout`` is in seconds (1..3600).
        """
        name = optional_name(name)
        _validate_integer("timeout", timeout, minimum=1)
        if timeout > 3600:
            raise ValueError("timeout must be between 1 and 3600")
        if self._closed or self._session is None:
            raise RuntimeError("cannot snapshot a closed sandbox")
        reference = self._image
        retention = (
            self._image_hold[0]
            if self._image_hold
            else self._retention_for_image(reference)
        )
        if retention is not None:
            retention.request(
                "protect-snapshots", environment_id=self.id, reference=reference
            )
        return self._session.create_snapshot(name, timeout)

    def fork(
        self,
        count: int = 1,
        *,
        idle_timeout: int | None = None,
        snapshot_timeout: int = 300,
        restore_timeout: int | None = None,
        init_timeout: int | None = None,
    ) -> list[Sandbox | Exception]:
        """Capture once and derive ``count`` independent running sandboxes.

        Like E2B, return one ordered Sandbox or Exception per requested child;
        partial failures keep successful siblings. Capture failures raise.
        The source keeps its identity and lifetime. Children inherit resources
        and this client's acknowledged policy, cwd, ports, mounts and tunnel.
        Inline access rules are not inherited. Use an explicit snapshot
        restore with ``access`` when a child needs selective HTTP delivery.
        They are owned handles, including when the source is detached.
        Named reuse, connect, or an API lacking creation ownership confirmation
        requires an explicit successful update_network_policy() before fork.

        ``count`` is 1..20. All timeouts use seconds: ``snapshot_timeout`` bounds
        capture (1..3600), ``restore_timeout`` is each child's logical create
        budget (minimum/default schedule_timeout + init_timeout + 30), and
        ``idle_timeout`` overrides the source idle timeout for children.
        ``init_timeout`` overrides child initialization only; omission inherits
        this handle's creation configuration. A connected handle uses 30 seconds
        by default; it cannot query the original server policy. Named reuse also
        retains this handle's requested configuration, without changing the
        existing environment's server policy.
        Invalid create budgets fail before capture. Transport margins, tunnel
        setup and cleanup add elapsed time; this is not an overall wall-clock
        deadline or an E2B-style absolute lifetime.

        The ADX adapter currently composes snapshot/create/delete requests,
        creating children sequentially. A temporary snapshot still in use is
        retained until the last owned child is deleted; fork_snapshot_id exposes
        its identity for explicit cleanup after by-ID deletion or client restart.
        Other deletion failures preserve results and ID in ForkCleanupError.
        An interruption retains its type/object and snapshot_id, unresolved
        pending_environment_ids, cleanup-only pending_sandboxes and cleanup_errors
        for reconciliation; final snapshot deletion is in this cleanup scope.
        Automatic rollback deletes only ownership-confirmed new children. Local
        closure alone leaves a pending cleanup handle for an explicit kill().
        creation_errors retains all backend creation and prior binding errors,
        including children not yet visited by public binding.
        Unknown create outcomes retain structured operation context and are not
        blindly replayed. External services and writable host mounts are shared
        external state; Python handles/streams are not cloned. Quiesce tools
        before forking and reconnect streams if capture interrupts them.
        """
        _validate_integer("count", count, minimum=1)
        if count > 20:
            raise ValueError("count must be between 1 and 20")
        _validate_integer("snapshot_timeout", snapshot_timeout, minimum=1)
        if snapshot_timeout > 3600:
            raise ValueError("snapshot_timeout must be between 1 and 3600")
        if idle_timeout is not None:
            _validate_integer("idle_timeout", idle_timeout, minimum=0)
        if restore_timeout is not None:
            _validate_integer("restore_timeout", restore_timeout, minimum=1)
        if init_timeout is not None:
            validate_init_timeout(init_timeout)
        if self._closed or self._session is None:
            raise RuntimeError("cannot fork a closed sandbox")
        if self._image_hold or self._retention_for_image(self._image) is not None:
            raise ValueError("Fork requires a long-lived image")
        try:
            outcome = self._session.fork(
                count, idle_timeout, snapshot_timeout, restore_timeout,
                init_timeout=init_timeout,
            )
        except BaseException as failure:
            pending = getattr(failure, "_fork_pending_sessions", None)
            snapshot_id = getattr(failure, "snapshot_id", None)
            if pending is not None and isinstance(snapshot_id, str):
                handles = tuple(
                    type(self)._session_handle(
                        child, reverse_tunnel=self._reverse_tunnel,
                        ports=sorted(self._forwarded_ports), detached=False,
                    )
                    for child in pending
                )
                retain_fork_failure(
                    failure, snapshot_id=snapshot_id,
                    pending_sandboxes=handles,
                )
                delattr(failure, "_fork_pending_sessions")
            raise
        results: list[Sandbox | Exception] = []
        cleanup_failures: list[tuple[Sandbox, BaseException]] = []
        cleanup_attempted: set[str] = set()
        retained_sandboxes: list[Sandbox] = []
        try:
            for child in outcome.results:
                if isinstance(child, Exception):
                    results.append(child)
                    continue
                try:
                    results.append(
                        type(self)._from_session(
                            child,
                            reverse_tunnel=self._reverse_tunnel,
                            ports=sorted(self._forwarded_ports),
                            detached=False,
                            cleanup_failures=cleanup_failures,
                            cleanup_attempted=cleanup_attempted,
                            retained_sandboxes=retained_sandboxes,
                        )
                    )
                except Exception as error:
                    results.append(error)
        except BaseException as failure:
            pending = [*retained_sandboxes, *(h for h, _ in cleanup_failures)]
            errors: list[BaseException] = [error for _, error in cleanup_failures]
            if outcome.cleanup_error is not None:
                errors.append(outcome.cleanup_error)
            children = [c for c in outcome.results if not isinstance(c, Exception)]
            for child in children:
                if child.id in cleanup_attempted:
                    continue
                try:
                    deleted = child.rollback_creation()
                except BaseException as error:
                    deleted = False
                    errors.append(error)
                if deleted is not True:
                    pending.append(type(self)._session_handle(
                        child, reverse_tunnel=self._reverse_tunnel,
                        ports=sorted(self._forwarded_ports), detached=False,
                    ))
            try:
                type(self)._backend().delete_snapshot(
                    outcome.snapshot_id, retry_stale_refs=False
                )
            except BaseException as error:
                errors.append(error)
            retain_fork_failure(
                failure, snapshot_id=outcome.snapshot_id,
                created_environment_ids=tuple(child.id for child in children),
                pending_environment_ids=tuple(child.id for child in pending),
                pending_sandboxes=tuple(pending), cleanup_errors=tuple(errors),
                # Backend creation finished before public binding began. Keep
                # even errors beyond the interrupted binding, plus earlier
                # facade errors; retain_fork_failure deduplicates by identity.
                creation_errors=tuple(
                    r for r in (*outcome.results, *results) if isinstance(r, Exception)
                ),
            )
            raise
        if outcome.cleanup_error is not None or cleanup_failures or retained_sandboxes:
            cleanup_error: BaseException
            if outcome.cleanup_error is not None:
                cleanup_error = outcome.cleanup_error
            elif cleanup_failures:
                cleanup_error = cleanup_failures[0][1]
            else:
                cleanup_error = BackendOperationError(
                    "remote cleanup unconfirmed: ownership permits local closure only",
                    code="CLEANUP_UNCONFIRMED", outcome="not_started",
                    environment_id=retained_sandboxes[0].id,
                )
            raise ForkCleanupError(
                outcome.snapshot_id,
                results,
                cleanup_error,
                pending_sandboxes=(
                    *retained_sandboxes, *(child for child, _ in cleanup_failures)
                ),
                child_cleanup_errors=tuple(error for _, error in cleanup_failures),
            ) from cleanup_error
        return results

    @classmethod
    def get_snapshot(cls, snapshot_id: str | SnapshotInfo) -> SnapshotInfo:
        """Query catalog metadata by opaque ID, including pending deletion.

        A returned descriptor does not guarantee that new restores are allowed.
        The backend checks snapshot readiness when restoring.
        """
        return cls._backend().get_snapshot(_snapshot_id(snapshot_id))

    @classmethod
    def list_snapshots(
        cls,
        *,
        name: str | None = None,
        limit: int | None = None,
        next_token: str | None = None,
    ) -> SnapshotPaginator:
        """List the accessible catalog, optionally filtered by name.

        Like E2B, ``limit`` is the page size and pages are requested using
        ``next_items()``. Unlike E2B's instance listing, this class method does
        not filter by source sandbox, even when accessed through an instance.
        """
        name = optional_name(name)
        if limit is not None:
            _validate_integer("limit", limit, minimum=1)
        if next_token is not None and not isinstance(next_token, str):
            raise TypeError("next_token must be a string or None")
        backend = cls._backend()
        return SnapshotPaginator(
            lambda token: backend.list_snapshots(name, token, limit), next_token
        )

    @classmethod
    def delete_snapshot(cls, snapshot_id: str | SnapshotInfo) -> None:
        """Delete a reusable snapshot; an already absent snapshot is a no-op.

        The SDK briefly retries deletion when ADX reports stale references to
        deleted sandboxes. Release active environments or templates before
        retrying a SNAPSHOT_IN_USE error.
        Accepted deletion prevents new restores and never kills existing
        sandboxes. Collection is asynchronous and metadata can remain queryable.
        Unlike E2B's boolean return, this API returns None: the backend does not
        distinguish new deletion from an already requested/absent snapshot.
        """
        cls._backend().delete_snapshot(_snapshot_id(snapshot_id))

    @classmethod
    def list(
        cls,
        query: SandboxQuery | None = None,
        limit: int = 20,
        next_token: str | None = None,
    ) -> SandboxPaginator:
        """List visible running/paused instances with lazy E2B-style pages.

        Query other states explicitly. Limits are 1..1000 items per page.
        A failed page keeps its continuation token for an explicit retry.
        """
        if query is not None and not isinstance(query, SandboxQuery):
            raise TypeError("query must be a SandboxQuery")
        _validate_integer("limit", limit, minimum=1)
        if limit > 1000:
            raise ValueError("limit must be at most 1000")
        if next_token is not None and not isinstance(next_token, str):
            raise TypeError("next_token must be a string or None")
        backend = cls._backend()
        selected = query if query is not None else SandboxQuery()
        return SandboxPaginator(
            lambda token: backend.list_sandboxes(selected, token, limit), next_token
        )

    @classmethod
    def connect(
        cls,
        sandbox_id: str,
        *,
        timeout: int = 60,
        cwd: str | None = None,
        port_forwardings: Sequence[int] | None = None,
        reverse_tunnel: HttpReverseTunnel | None = None,
        detached: bool = False,
    ) -> Sandbox:
        """Attach to an existing sandbox, resuming paused state with the same ID.

        Does not create a new remote environment or replay initialization. Supply
        this client's tunnel target and published port declarations again.
        Existing runtime listener ports must match the tunnel configuration.
        Connection/bootstrap failure only closes local clients, never the target.
        A successful handle follows ordinary owned/context cleanup by default;
        use close() or detached=True to leave the remote instance alive.
        Timeout is a connection budget, not the remote instance's lifetime.
        If a directory lookup returns HTTP 503 after resume succeeds, the
        exception sets outcome to "unknown" and retains the lookup error details.
        """
        identity = _sandbox_id(sandbox_id)
        _validate_integer("timeout", timeout, minimum=1)
        if not isinstance(detached, bool):
            raise TypeError("detached must be a boolean")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.startswith("/")):
            raise ValueError("cwd must be an absolute POSIX path")
        if reverse_tunnel is not None and not isinstance(
            reverse_tunnel, HttpReverseTunnel
        ):
            raise TypeError("reverse_tunnel must be an HttpReverseTunnel")
        ports = _normalize_ports(port_forwardings)
        if reverse_tunnel is not None and set(ports).intersection(
            {reverse_tunnel.listen_port, reverse_tunnel.reverse_port}
        ):
            raise ValueError("reverse tunnel ports conflict with port_forwardings")
        spec = SandboxConnectSpec(
            identity, timeout, cwd, tuple(ports), reverse_tunnel, detached
        )
        return cls._from_session(
            cls._backend().connect(spec),
            reverse_tunnel=reverse_tunnel,
            ports=ports,
            detached=detached,
            rollback_created=False,
        )

    @classmethod
    def create(
        cls,
        snapshot_id: str | SnapshotInfo | None = None,
        *,
        idle_timeout: int = 300,
        schedule_timeout: int = 30,
        timeout: int | None = None,
        init_timeout: int = 30,
        name: str | None = None,
        cwd: str | None = None,
        port_forwardings: Sequence[int] | None = None,
        mounts: Sequence[Mount] | None = None,
        extra_config: Mapping[str, object] | None = None,
        reverse_tunnel: HttpReverseTunnel | None = None,
        detached: bool = False,
        failover: bool = False,
        node_id: str | None = None,
        labels: Mapping[str, str] | None = None,
        network_policy: NetworkPolicy | None = None,
        access: Access | None = None,
        image: str | None = None,
        rootfs: S3Config | None = None,
        dockerfile: DockerfileLaunch | None = None,
        cpu: int | None = None,
        memory: int | None = None,
        runtime: str | None = None,
        envs: Mapping[str, str] | None = None,
        storage_mb: int | None = None,
        storage_limit_mb: int = 0,
        inherit_entrypoint: bool = False,
    ) -> Sandbox:
        """Create from an image/default runtime, or restore an opaque snapshot ID.

        ``labels`` applies to the new Environment in both creation modes.
        Without snapshot_id, fresh image/rootfs/Dockerfile options are accepted.
        Supply ``access`` explicitly in either mode for selective HTTP rules.
        With snapshot_id, this delegates to the compatible from_snapshot().
        timeout retains its existing logical creation-budget meaning; it does
        not set a maximum running lifetime.
        init_timeout is the initialization budget in seconds (1..86400, default
        30). An omitted timeout is schedule_timeout + init_timeout + 30;
        a smaller explicit timeout fails before allocation.
        Template aliases and foreign platform snapshot IDs are not resolved.
        """
        if snapshot_id is None:
            return cls(
                image=image,
                rootfs=rootfs,
                dockerfile=dockerfile,
                cpu=1000 if cpu is None else cpu,
                memory=4096 if memory is None else memory,
                runtime="runsc" if runtime is None else runtime,
                env=envs,
                idle_timeout=idle_timeout,
                schedule_timeout=schedule_timeout,
                create_timeout=timeout,
                init_timeout=init_timeout,
                name=name,
                cwd=cwd,
                port_forwardings=port_forwardings,
                mounts=mounts,
                extra_config=extra_config,
                reverse_tunnel=reverse_tunnel,
                detached=detached,
                failover=failover,
                node_id=node_id,
                labels=labels,
                access=access,
                network_policy=network_policy,
                storage_mb=storage_mb,
                storage_limit_mb=storage_limit_mb,
                inherit_entrypoint=inherit_entrypoint,
            )
        if (
            any(
                v is not None
                for v in (
                    image,
                    rootfs,
                    dockerfile,
                    cpu,
                    memory,
                    runtime,
                    envs,
                    storage_mb,
                )
            )
            or storage_limit_mb
            or inherit_entrypoint
        ):
            raise ValueError(
                "snapshot restore cannot override fresh image/resources/setup"
            )
        return cls.from_snapshot(
            snapshot_id,
            idle_timeout=idle_timeout,
            schedule_timeout=schedule_timeout,
            timeout=timeout,
            init_timeout=init_timeout,
            name=name,
            cwd=cwd,
            port_forwardings=port_forwardings,
            mounts=mounts,
            extra_config=extra_config,
            reverse_tunnel=reverse_tunnel,
            detached=detached,
            failover=failover,
            node_id=node_id,
            labels=labels,
            network_policy=network_policy,
            access=access,
        )

    @classmethod
    def from_snapshot(
        cls,
        snapshot_id: str | SnapshotInfo,
        *,
        idle_timeout: int = 300,
        schedule_timeout: int = 30,
        timeout: int | None = None,
        init_timeout: int = 30,
        name: str | None = None,
        cwd: str | None = None,
        port_forwardings: Sequence[int] | None = None,
        mounts: Sequence[Mount] | None = None,
        extra_config: Mapping[str, object] | None = None,
        reverse_tunnel: HttpReverseTunnel | None = None,
        detached: bool = False,
        failover: bool = False,
        node_id: str | None = None,
        labels: Mapping[str, str] | None = None,
        network_policy: NetworkPolicy | None = None,
        access: Access | None = None,
    ) -> Sandbox:
        """Restore a ready snapshot into a new sandbox with a new ID.

        Retained compatibility entry point for ``Sandbox.create(snapshot_id)``;
        both methods have the same options and lifecycle contract.

        Inherits captured runtime, resource geometry and process state; does not
        rerun Dockerfile setup or the image entrypoint. The source is unaffected.
        Rebind client-side tunnels, ports and mounts explicitly as needed.
        ``labels`` sets Environment labels on the new sandbox.
        Supply ``access`` explicitly for selective HTTP rules. A snapshot
        does not retain the source environment's rules or request headers.
        ``extra_config`` is defensively copied JSON runtime configuration.
        Restore the same managed-mount geometry used by the captured runtime;
        the backend owns compatibility checks and does not rerun fresh setup.
        ``cwd`` sets a command default without creating directories. Supply
        ``network_policy`` explicitly to restore restrictions: the pinned ADX
        backend uses its default if omitted or empty. ``timeout`` is the logical
        create budget, at least schedule_timeout + init_timeout + 30 seconds
        (also the default). ``init_timeout`` is integer seconds (1..86400,
        default 30) and becomes the new environment's reload/failover policy;
        it is not inherited from snapshot metadata.
        Shorter budgets raise ValueError before creation; transport, tunnel and
        cleanup overhead can add elapsed time.
        The SDK never starts a second logical restore to hide a failed one;
        the transport may retry the same operation using a stable request ID.
        Client handles from the source must not be reused against the new sandbox.
        """
        identity = _snapshot_id(snapshot_id)
        name = optional_name(name)
        _validate_integer("idle_timeout", idle_timeout, minimum=0)
        _validate_integer("schedule_timeout", schedule_timeout, minimum=1)
        timeout = resolve_create_timeout(
            schedule_timeout, init_timeout, timeout, name="timeout"
        )
        for key, value in (("detached", detached), ("failover", failover)):
            if not isinstance(value, bool):
                raise TypeError(f"{key} must be a boolean")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.startswith("/")):
            raise ValueError("cwd must be an absolute POSIX path")
        if node_id is not None and (
            not isinstance(node_id, str) or not node_id.strip()
        ):
            raise ValueError("node_id must be a non-empty string")
        if access is not None and not isinstance(access, Access):
            raise TypeError("access must be an Access or None")
        if network_policy is not None and not isinstance(network_policy, NetworkPolicy):
            raise TypeError("network_policy must be a NetworkPolicy or None")
        if reverse_tunnel is not None and not isinstance(
            reverse_tunnel, HttpReverseTunnel
        ):
            raise TypeError("reverse_tunnel must be an HttpReverseTunnel")
        normalized_extra_config = _normalize_extra_config(extra_config)
        ports = _normalize_ports(port_forwardings)
        mount_list = _normalize_mounts(mounts, cls._retention_for_image)
        if reverse_tunnel is not None and set(ports).intersection(
            {reverse_tunnel.listen_port, reverse_tunnel.reverse_port}
        ):
            raise ValueError("reverse tunnel ports conflict with port_forwardings")
        normalized_labels = _normalize_labels(labels)
        backend = cls._backend()
        image_hold = None
        retained_image = None
        image = backend.snapshot_image(identity)
        retention = cls._retention_for_image(image)
        if image is not None and retention is not None:
            if detached or failover:
                raise ValueError(
                    "Temporary images require an owned sandbox without failover"
                )
            name = name or f"environment-{uuid.uuid4()}"
            hold = retention.request(
                "acquire", reference=image, name=name, snapshot_id=identity
            )["id"]
            image_hold = (retention, hold)
            retained_image = image
        spec = SnapshotRestoreSpec(
            snapshot_id=identity,
            idle_timeout=idle_timeout,
            schedule_timeout=schedule_timeout,
            timeout=timeout,
            init_timeout=init_timeout,
            name=name,
            command_cwd=cwd,
            port_forwardings=tuple(ports),
            mounts=tuple(mount_list),
            labels=normalized_labels,
            extra_config=normalized_extra_config,
            reverse_tunnel=reverse_tunnel,
            detached=detached,
            failover=failover,
            node_id=node_id,
            network_policy=network_policy,
            access=access,
            retained_image=retained_image,
            image_retention=retention,
            image_hold_id=image_hold[1] if image_hold is not None else None,
        )
        try:
            session = backend.from_snapshot(spec)
        except BaseException as failure:
            if image_hold is not None:
                _cancel_image_hold(*image_hold, failure)
            raise
        return cls._from_session(
            session,
            reverse_tunnel=reverse_tunnel,
            ports=ports,
            detached=detached,
            image_hold=image_hold,
            retained_image=retained_image,
        )

    @classmethod
    def _session_handle(
        cls,
        session: BackendSession,
        *,
        reverse_tunnel: HttpReverseTunnel | None,
        ports: Sequence[int],
        detached: bool,
    ) -> Sandbox:
        """Build a killable local handle without remote queries or new tunnels."""
        # Bypass fresh creation: __init__ would repeat fresh-boot side effects.
        result = cls.__new__(cls)
        result._session = session
        result._startup_command = None
        result._pty = None
        result._closed = False
        result._terminated = detached
        result._remote_deleted = False
        result._image_hold = None
        result._dind_hold = None
        result._termination_confirmed = False
        result._detached = detached
        result._reverse_tunnel = reverse_tunnel
        result._forwarded_ports = set(ports)
        result._inherit_entrypoint = False
        result._id = result._session.id
        result._image = None
        result._cpu = result._memory = None
        result._xpu = result._storage_mb = None
        return result

    @classmethod
    def _from_session(
        cls,
        session: BackendSession,
        *,
        reverse_tunnel: HttpReverseTunnel | None,
        ports: Sequence[int],
        detached: bool,
        cleanup_failures: builtins.list[tuple[Sandbox, BaseException]] | None = None,
        cleanup_attempted: set[str] | None = None,
        retained_sandboxes: builtins.list[Sandbox] | None = None,
        rollback_created: bool = True,
        image_hold: tuple[Retention, str] | None = None,
        retained_image: str | None = None,
    ) -> Sandbox:
        result = cls._session_handle(
            session, reverse_tunnel=reverse_tunnel, ports=ports, detached=detached
        )
        result._image_hold = image_hold
        try:
            if image_hold is not None:
                retention, hold = image_hold
                _bind_image_hold(retention, hold, session)
            info = session.get_info()
            result._image, result._cpu, result._memory = (
                retained_image or info.image,
                info.cpu,
                info.memory,
            )
            result._xpu, result._storage_mb = info.xpu, info.storage_mb
            result._files = Filesystem(session.files)
            result._commands = Commands(session.commands)
            result._pty = Pty(result._id, driver=session.pty)
            # A reconnect may be the first successful attach after a lost restore reply.
            bind_dind_cache(result, restored=True)
        except BaseException as failure:
            retain_failure_context(failure, session.id)
            if cleanup_attempted is not None:
                cleanup_attempted.add(session.id)
            try:
                if rollback_created:
                    deleted = result._rollback_creation(session)
                    if deleted is not True and retained_sandboxes is not None:
                        retained_sandboxes.append(result)
                else:
                    session.close()
            except BaseException as error:
                retain_failure_context(failure, session.id, error)
                if cleanup_failures is not None:
                    cleanup_failures.append((result, error))
                logger.warning(
                    "failed to clean up restored sandbox %s", result.id, exc_info=True
                )
            raise
        return result

    @property
    def files(self) -> Filesystem:
        """Filesystem operations for this sandbox."""

        return self._files

    @property
    def commands(self) -> Commands:
        """Command execution and process management for this sandbox."""

        return self._commands

    @property
    def startup_command(self) -> CommandHandle | None:
        """Background CMD/ENTRYPOINT handle for a Dockerfile launch, if dispatched.

        The handle is available only when ``DockerfileLaunch.auto_start_cmd``
        is true and the Dockerfile declares a startup command. It is None for
        normal image/rootfs launches, disabled startup dispatch, or Dockerfiles
        without CMD or ENTRYPOINT. Sandbox construction does not guarantee that
        the process remains running or healthy after dispatch.

        For ``image=..., inherit_entrypoint=True``, this property remains None;
        use :meth:`wait_entrypoint` and :attr:`entrypoint_exit_info` instead.
        """

        return self._startup_command

    @property
    def pty(self) -> Pty:
        """Factory for interactive pseudo-terminal sessions."""

        assert self._pty is not None
        return self._pty

    @property
    def id(self) -> str:
        """Logical sandbox ID, matching the value displayed by ``ak list``."""

        return self._id

    @property
    def sandbox_id(self) -> str:
        """E2B-style identity alias; ``id`` remains supported."""
        return self.id

    @property
    def fork_snapshot_id(self) -> str | None:
        """Retained fork snapshot ID, if the backend requires live-child references.

        Owned child kill() releases it after the last child's confirmed deletion.
        close() leaves it retained. Save this ID for explicit reconciliation if
        deleting children by ID, from another client, or after a client restart.
        """
        return None if self._session is None else self._session.fork_snapshot_id

    def pause(self, *, timeout: int = 300) -> bool:
        """Pause memory/filesystem execution in place; return False if paused.

        Resume with Sandbox.connect(sandbox_id); reusable snapshot creation is
        a separate operation. Errors/unknown outcomes are not reported as False.
        """
        _validate_integer("timeout", timeout, minimum=1)
        if timeout > 3600:
            raise ValueError("pause timeout must be at most 3600 seconds")
        if self._closed or self._session is None:
            raise RuntimeError("cannot pause a closed sandbox")
        return self._session.pause(timeout)

    def beta_pause(self, *, timeout: int = 300) -> bool:
        """Compatibility alias for pause(), matching E2B's older name."""
        return self.pause(timeout=timeout)

    @property
    def reverse_tunnel(self) -> HttpReverseTunnel | None:
        """Configured reverse tunnel, or ``None`` when it is disabled."""

        return self._reverse_tunnel

    def reload(self) -> bool:
        """Roll this sandbox back to its latest local anonymous checkpoint.

        The logical sandbox identity and existing command, filesystem, and PTY
        facades remain valid. ``False`` means that the rollback was not
        completed, including when no usable checkpoint exists, the sandbox has
        already been closed, or the backend reports an operational failure.
        The server reuses its persisted init_timeout policy, including after
        connect or named reuse. This call cannot override it. The pinned native
        transport separately waits 300 seconds plus communication margin per
        attempt; False does not prove that a timed-out server operation stopped.
        """

        if self._closed or self._session is None:
            return False
        return self._session.reload()

    def wait_entrypoint(self) -> int:
        """Wait for the inherited OCI image process and return its exit code.

        Requires ``image=..., inherit_entrypoint=True``. For Dockerfile direct
        launches, use :attr:`startup_command` and its ``wait()`` method instead.
        This waits for process exit, not application readiness. An exit after
        successful sandbox creation does not by itself terminate the sandbox.
        """

        if not self._inherit_entrypoint:
            raise RuntimeError("inherit_entrypoint was not enabled for this sandbox")
        if self._closed or self._session is None:
            raise RuntimeError("sandbox is closed")
        return self._session.wait_entrypoint()

    @property
    def entrypoint_exit_info(self) -> Mapping[str, object] | None:
        """Structured exit details cached after :meth:`wait_entrypoint`.

        None before exit details have been collected or when entrypoint
        inheritance is disabled, including Dockerfile direct launches.
        """

        if not self._inherit_entrypoint or self._session is None:
            return None
        return self._session.entrypoint_exit_info

    def update_network_policy(self, policy: NetworkPolicy | None) -> None:
        """Atomically replace the complete network policy of this sandbox.

        Passing None or an empty NetworkPolicy clears the existing policy and
        restores unrestricted networking. The desired policy is retained
        across sandboxd restarts, explicit reloads, and same-node failover.

        Args:
            policy: The replacement policy, or None to clear it.

        Raises:
            TypeError: If policy is not a NetworkPolicy or None.
            RuntimeError: If the sandbox is already closed.
            UnsupportedBackendFeatureError: If the selected backend cannot
                update policies dynamically.
        """

        if policy is not None and not isinstance(policy, NetworkPolicy):
            raise TypeError("policy must be a NetworkPolicy or None")
        if self._closed or self._session is None:
            raise RuntimeError("sandbox is closed")
        normalized = None if policy is None or policy.is_empty else policy
        self._session.update_network_policy(normalized)

    def get_port_url(self, port: int, *, internal: bool = False) -> str:
        """Return the gateway URL for a declared sandbox port.

        Args:
            port: Port included in ``port_forwardings`` at sandbox creation.
            internal: Kept for caller compatibility. ADX uses the configured
                gateway address for both internal and public access.

        Raises:
            ValueError: The port is invalid or was not declared.
        """

        _validate_port("port", port)
        if port not in self._forwarded_ports:
            raise ValueError(
                f"port {port} is not in port_forwardings: "
                f"{sorted(self._forwarded_ports)}"
            )

        gateway = self._bound_gateway or gateway_endpoint_from_env()
        return f"{gateway.base_url()}/{self.id}/{port}"

    def is_running(self) -> bool:
        """Return whether the sandbox currently responds to a health check."""

        if self._closed or self._session is None:
            return False
        return self._session.is_running()

    def _get_info(self) -> SandboxInfo:
        """Return sandbox state and resources.

        After confirmed termination of an owned sandbox, return local stopped
        state without using a closed transport. Failed deletion and detached
        client closure do not establish remote termination.
        """

        if self._session is None or (
            self._closed
            and (self._remote_deleted or (self._terminated and not self._detached))
        ):
            return SandboxInfo(
                id=self.id,
                state="stopped",
                cpu=self._cpu,
                memory=self._memory,
                image=self._image,
                xpu=self._xpu,
                storage_mb=self._storage_mb,
            )
        info = self._session.get_info()
        return SandboxInfo(
            id=info.id,
            state=info.state,
            cpu=info.cpu,
            memory=info.memory,
            image=info.image,
            failure=info.failure,
            xpu=info.xpu if info.xpu is not None else self._xpu,
            storage_mb=(
                info.storage_mb if info.storage_mb is not None else self._storage_mb
            ),
        )

    @classmethod
    def get_by_id(cls, sandbox_id: str) -> SandboxInfo:
        """Read authoritative instance state without attaching or resuming it."""
        identity = _sandbox_id(sandbox_id)
        return cls._backend().get_sandbox(identity)

    get_info: DualMethod[Callable[[], SandboxInfo], Callable[[str], SandboxInfo]] = (
        DualMethod(_get_info, "get_by_id")
    )

    def close(self) -> None:
        """Close local PTY/tunnel/HTTP clients without deleting the sandbox.

        Idempotent. An owned handle can still call kill() after close() to
        explicitly delete its remote instance. Garbage collection does neither.
        """
        if self._closed:
            return
        errors: list[Exception] = []
        if self._pty is not None:
            try:
                self._pty._close()
            except Exception as error:
                errors.append(error)
        if self._session is not None:
            try:
                self._session.close()
            except Exception as error:
                errors.append(error)
        self._closed = True
        if errors:
            raise errors[0]

    def _rollback_creation(self, session: BackendSession) -> bool:
        deleted = session.rollback_creation() is True
        if self._image_hold is not None:
            if deleted:
                self._termination_confirmed = True
                self._finish_image_hold()
            elif getattr(session, "reused_existing", None) is True:
                # A named reuse started no additional consumer. The ledger
                # cancels only an unbound reservation, even after a lost bind.
                retention, hold = self._image_hold
                retention.request("cancel", hold=hold)
        return deleted

    def _finish_image_hold(self) -> None:
        if not self._termination_confirmed:
            return
        if self._dind_hold is not None:
            retention, session = self._dind_hold
            generation = getattr(self._session, "stop_generation", None)
            if type(generation) is not int:
                raise BackendOperationError(
                    "Missing DinD stop generation", environment_id=self._id
                )
            try:
                deliver_receipt(
                    retention,
                    "dind-stop",
                    session=session,
                    environment_id=self._id,
                    generation=generation,
                    creation_generation=assignment_fence(self._session).get(
                        "creation_generation"
                    ),
                )
            except Exception as error:
                retain_failure_context(error, self._id)
                raise
            self._dind_hold = None
        if self._image_hold is None:
            return
        retention, hold = self._image_hold
        if getattr(self._session, "finished_image_hold", None) == hold:
            self._image_hold = None
            return
        try:
            finish_image_hold(
                retention,
                hold,
                self._id,
                getattr(self._session, "stop_generation", None),
            )
        except Exception as error:
            retain_failure_context(error, self._id)
            raise
        self._image_hold = None

    def _kill(
        self, *, delete_remote: bool | None = None, require_confirmation: bool = False
    ) -> None:
        """Release client resources and terminate a non-detached sandbox.

        Call explicitly or use a context manager; garbage collection does not
        clean up sandboxes. Failures propagate after local cleanup is attempted.
        If remote deletion fails, another explicit kill() can retry even though
        the local handle is closed. Detached sandboxes only close local clients.
        Use require_confirmation=True to require proof of physical teardown
        before starting another consumer, including for durable images.
        """

        if delete_remote is not None and not isinstance(delete_remote, bool):
            raise TypeError("delete_remote must be a boolean or None")
        remote = not self._detached if delete_remote is None else delete_remote
        if not isinstance(require_confirmation, bool):
            raise TypeError("require_confirmation must be a boolean")
        if require_confirmation and not remote:
            raise ValueError("Stop confirmation requires remote deletion")
        if remote and self._dind_hold is not None:
            require_confirmation = True
        if self._closed and (not remote or self._remote_deleted):
            if require_confirmation and not self._termination_confirmed:
                raise BackendOperationError(
                    "Sandbox stop is unconfirmed", environment_id=self.id
                )
            self._finish_image_hold()
            return

        local_errors: list[Exception] = []
        terminate_error: Exception | None = None

        if self._session is not None:
            if remote and not self._remote_deleted:
                try:
                    if require_confirmation:
                        stopped = self._session.terminate(require_confirmation=True)
                    else:
                        stopped = self._session.terminate()
                    if (require_confirmation and stopped is not True) or (
                        stopped is False and self._image_hold is not None
                    ):
                        raise BackendOperationError(
                            "Sandbox stop is unconfirmed", environment_id=self._id
                        )
                    self._termination_confirmed = stopped is True
                except Exception as error:
                    terminate_error = error
                else:
                    self._terminated = True
                    self._remote_deleted = True

        if not self._closed:
            if self._pty is not None:
                try:
                    self._pty._close()
                except Exception as error:
                    local_errors.append(error)

            if self._session is not None:
                try:
                    self._session.close()
                except Exception as error:
                    local_errors.append(error)
            self._closed = True

        if terminate_error is None and self._termination_confirmed:
            try:
                self._finish_image_hold()
            except Exception as error:
                terminate_error = error
        if terminate_error is not None:
            for cleanup_error in local_errors:
                logger.warning(
                    "local sandbox cleanup also failed after termination error: %s",
                    cleanup_error,
                )
            raise terminate_error
        if local_errors:
            for cleanup_error in local_errors[1:]:
                logger.warning(
                    "additional sandbox cleanup failure: %s",
                    cleanup_error,
                )
            raise local_errors[0]

    @classmethod
    def kill_by_id(cls, sandbox_id: str) -> bool:
        """Delete a remote instance by ID. False means it was already absent.

        After a confirmed stop, retry ledger failures in the issuing process
        using the same client (or default SDK backend). A forked child looks
        up the current assignment when deleting by ID.
        """
        identity = _sandbox_id(sandbox_id)
        return cls._backend().delete_sandbox(identity)

    kill: DualMethod[Callable[..., None], Callable[[str], bool]] = DualMethod(
        _kill, "kill_by_id"
    )

    @classmethod
    def delete(cls, name: str | None = None, *, sandbox_id: str | None = None) -> None:
        """Terminate a named detached sandbox.

        Backend failures propagate so callers can retry unconfirmed deletion.

        Args:
            name: Name supplied when the detached sandbox was created.
        """

        if sandbox_id is not None:
            if name is not None:
                raise ValueError("choose name or sandbox_id, not both")
            cls.kill_by_id(sandbox_id)
            return
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        cls._backend().delete_named(name)

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(
        self,
        _exc_type: object,
        exc_value: BaseException | None,
        _traceback: object,
    ) -> None:
        try:
            self.kill()
        except Exception:
            if exc_value is None:
                raise
            logger.warning(
                "Failed to clean up sandbox %s while leaving an exceptional block",
                self._id,
                exc_info=True,
            )
