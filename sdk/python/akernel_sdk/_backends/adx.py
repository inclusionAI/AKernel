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

"""Adapter for the API Server/Execd ``adx-environment`` backend."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import closing
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from functools import partial
from typing import Any, cast

import adx_environment
import httpx
from adx_environment._transport import (
    EnvironmentClient,
    EnvironmentHTTPError,
    EnvironmentNotFound,
)
from adx_environment._transport import PermissionDenied as NativePermissionDenied
from adx_environment.commands import (
    CommandConflict,
    CommandExpired,
    CommandSubmissionError,
)
from adx_environment.commands import CommandNotFound as NativeCommandNotFound
from adx_environment.commands import ResourceExhausted as NativeResourceExhausted
from adx_environment.tunnel_client import TunnelClient

from .._ephemeral_images import Retention, canonical_reference, finish_image_hold
from .._fork import ForkCleanupError, retain_fork_failure
from .._resource_api import RESOURCE_PATH, parse_resource_nodes
from .._sandbox_resources import validate_storage_limit_mb, validate_storage_mb
from .._sandboxes import SandboxQuery
from .._timeouts import resolve_create_timeout
from ..types import (
    Access,
    CommandInfo,
    CommandResult,
    DNSPolicy,
    DNSRule,
    EntryInfo,
    Mount,
    NetworkPolicy,
    NetworkRule,
    NodeInfo,
    PortRange,
    SandboxInfo,
    SnapshotInfo,
    TrafficPolicy,
)
from ._scheduling import explain_scheduling_failure
from .base import (
    Backend,
    BackendConfig,
    BackendSession,
    Capability,
    CommandReference,
    ForkOutcome,
    SandboxConnectSpec,
    SandboxSpec,
    SnapshotRestoreSpec,
)
from .errors import (
    AuthenticationException,
    BackendOperationError,
    InsufficientResourcesError,
    NotFoundException,
    PermissionDeniedException,
    RateLimitException,
    SandboxNotFoundException,
    SandboxOOMError,
    SchedulingError,
    ServiceBusyException,
    StorageExhaustedError,
    TimeoutException,
    UnsupportedBackendFeatureError,
    UnsupportedCreationOption,
    retain_failure_context,
)

_NAMESPACE = "default"
_DEFAULT_LISTEN_PORT = 8766
_MANAGED_PROFILE_LABEL = "AKERNEL_RUNTIME_PROFILE_"
logger = logging.getLogger(__name__)


def _failure_record(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return None


def _directory_info(row: Mapping[str, Any]) -> SandboxInfo:
    identity = row.get("id")
    state = row.get("status")
    if not isinstance(identity, str) or not identity or not isinstance(state, str):
        raise BackendOperationError("invalid sandbox directory entry")
    return SandboxInfo(
        id=identity,
        state=state,
        cpu=row.get("required_cpu"),
        memory=row.get("required_mem"),
        image=row.get("image") or None,
        failure=_failure_record(row.get("failure")),
    )


def _bind_tunnel(
    sandbox: Any,
    tunnel: Any,
    connection: Any,
    *,
    previous_http_timeout: httpx.Timeout | None = None,
) -> None:
    if tunnel is None:
        return
    gateway = connection.gateway_address or connection.server_address
    tls = connection.gateway_use_tls
    scheme = "wss" if tls else "ws"
    safe_id = sandbox._client._safe_id(sandbox.id)
    client = TunnelClient(
        tunnel.target,
        token=connection.resolved_token() if tls else None,
        environment_id=sandbox.id,
        http_timeout_seconds=(
            tunnel.http_timeout_seconds if previous_http_timeout is None else None
        ),
    )
    if previous_http_timeout is not None:
        # The native constructor accepts integer seconds. Reuse the resolved
        # HTTPX budgets so rollback also keeps fractional process defaults.
        client._http_timeout = previous_http_timeout
    sandbox._tunnel_client = client
    sandbox._upstream = tunnel.target
    sandbox._tunnel_url = f"http://127.0.0.1:{tunnel.listen_port}"
    try:
        if not client.start(
            f"{scheme}://{gateway}/tunnel/{safe_id}", timeout=tunnel.connect_timeout
        ):
            raise BackendOperationError(
                "reverse tunnel did not become ready", environment_id=sandbox.id
            )
    except BaseException as failure:
        try:
            client.stop()
        except Exception as cleanup:
            retain_failure_context(failure, sandbox.id, cleanup)
        else:
            sandbox._tunnel_client = None
        raise


def _unbind_tunnel(sandbox: Any) -> httpx.Timeout | None:
    client = getattr(sandbox, "_tunnel_client", None)
    if client is None:
        return None
    client.stop()
    sandbox._tunnel_client = None
    return client._http_timeout


def _log_creation_budgets(
    operation: str, spec: SandboxSpec | SnapshotRestoreSpec, timeout: int
) -> None:
    logger.debug(
        "sandbox lifecycle budgets operation=%s schedule_timeout=%s "
        "init_timeout=%s create_timeout=%s idle_timeout=%s policy_source=request",
        operation,
        spec.schedule_timeout,
        spec.init_timeout,
        timeout,
        spec.idle_timeout,
    )


@dataclass(frozen=True)
class _NativeHostPathMount(adx_environment.Mount):
    """Adapt node HostPath sources through the pinned native Mount serializer.

    The pinned native SDK checks isinstance(Mount) before calling to_dict, but
    its stock value type only represents Image/S3. Keep that constructor and
    transport intact without replacing native classes or mutating global state.
    """

    host_path: str = ""
    read_only: bool = True
    create_if_missing: bool = False

    def __post_init__(self) -> None:
        self._public_mount()

    def _public_mount(self) -> Mount:
        if self.image_url is not None or self.s3_config is not None:
            raise ValueError("HostPath adapter requires only a host_path source")
        return Mount(
            target=self.target,
            type=self.type,
            host_path=self.host_path,
            read_only=self.read_only,
            create_if_missing=self.create_if_missing,
        )

    def to_dict(self) -> dict[str, Any]:
        return self._public_mount().to_dict()


def _native_mount(mount: Mount) -> Any:
    if mount.host_path is not None:
        return _NativeHostPathMount(
            target=mount.target,
            host_path=mount.host_path,
            read_only=mount.read_only,
            create_if_missing=mount.create_if_missing,
        )
    return adx_environment.Mount(
        target=mount.target,
        image_url=mount.image_url,
        s3_config=(
            adx_environment.S3Config(
                endpoint=mount.s3_config.endpoint,
                bucket=mount.s3_config.bucket,
                object=mount.s3_config.object,
                access_key=mount.s3_config.access_key,
                secret_key=mount.s3_config.secret_key,
            )
            if mount.s3_config is not None
            else None
        ),
        type=mount.type,
    )


def _control_pty_connection(connection: Any) -> Any:
    """PTY direct routing uses the control TLS entrypoint, not the data port."""

    return adx_environment.ConnectionConfig(
        server_address=connection.server_address,
        token=connection.token,
        use_tls=connection.use_tls,
        verify_tls=connection.verify_tls,
        token_provider=connection.token_provider,
    )


def _native_port_range(value: PortRange | int | None) -> Any:
    if value is None:
        return None
    assert isinstance(value, PortRange)
    return adx_environment.PortRange(first=value.first, last=value.last)


def _native_network_rule(rule: NetworkRule) -> Any:
    return adx_environment.NetworkRule(
        action=rule.action,
        direction=rule.direction,
        protocol=rule.protocol,
        cidr=rule.cidr,
        domain=rule.domain,
        port_range=_native_port_range(rule.port_range),
        environment_port_range=_native_port_range(rule.sandbox_port_range),
        priority=rule.priority,
    )


def _native_traffic_policy(policy: TrafficPolicy | None) -> Any:
    if policy is None:
        return None
    return adx_environment.TrafficPolicy(
        ingress_default_action=policy.ingress_default_action,
        egress_default_action=policy.egress_default_action,
        rules=tuple(_native_network_rule(rule) for rule in policy.rules),
        mode=policy.mode,
    )


def _native_dns_rule(rule: DNSRule) -> Any:
    return adx_environment.DNSRule(pattern=rule.pattern, action=rule.action)


def _native_dns_policy(policy: DNSPolicy | None) -> Any:
    if policy is None:
        return None
    return adx_environment.DNSPolicy(
        default_action=policy.default_action,
        rules=tuple(_native_dns_rule(rule) for rule in policy.rules),
    )


def _native_access(access: Access) -> Any:
    native_access = getattr(adx_environment, "Access", None)
    native_rule = getattr(adx_environment, "Rule", None)
    if native_access is None or native_rule is None:
        raise UnsupportedBackendFeatureError(
            "access requires adx-environment 0.1.0rc23 with inline access support"
        )
    return native_access(
        rules=[
            native_rule.http(
                rule.host,
                port=rule.port,
                method=rule.method,
                path_exact=rule.path_exact,
                set_request_headers=dict(rule.set_request_headers),
            )
            for rule in access.rules
        ]
    )


def _native_network_policy(policy: NetworkPolicy) -> Any:
    return adx_environment.NetworkPolicy(
        block_network=policy.block_network,
        dns_blacklist=policy.dns_blacklist,
        traffic=_native_traffic_policy(policy.traffic),
        dns=_native_dns_policy(policy.dns),
    )


def _convert_error(
    operation: str,
    error: Exception,
    *,
    stream_path: str | None = None,
    upload: bool = False,
    environment_id: str | None = None,
) -> BackendOperationError:
    # ADX wraps some HTTP responses in filesystem and command exceptions.
    # Only unwrap those responses. An earlier transport attempt cannot supply
    # the outcome of a later operation.
    wire = error if isinstance(error, EnvironmentHTTPError) else None
    if (
        wire is None
        and isinstance(error.__cause__, EnvironmentHTTPError)
        and (
            type(error) is RuntimeError
            or isinstance(
                error,
                (
                    OSError,
                    NativeCommandNotFound,
                    CommandConflict,
                    NativeResourceExhausted,
                ),
            )
        )
    ):
        wire = error.__cause__
    payload = wire.payload if wire is not None else {}
    detail = payload["error"] if isinstance(payload.get("error"), dict) else {}

    def context(name: str) -> Any:
        value = getattr(error, name, None)
        return getattr(wire, name, None) if value is None else value

    request_id = context("request_id")
    status = context("status_code")
    code = context("code") or detail.get("code") or payload.get("error_code")
    code = code if isinstance(code, str) else None
    retry, outcome = context("retry"), context("outcome")
    filesystem = (
        context("filesystem") or detail.get("filesystem") or payload.get("filesystem")
    )
    filesystem = filesystem if isinstance(filesystem, dict) else None
    if isinstance(payload.get("error_code"), str):
        if retry is None and payload.get("retry") in (
            "after_backoff",
            "never",
            "same_operation",
        ):
            retry = payload["retry"]
        if outcome is None and payload.get("outcome") in (
            "terminal",
            "not_started",
            "unknown",
        ):
            outcome = payload["outcome"]
    stage = context("stage") or detail.get("stage")
    error_type: type[BackendOperationError] = {
        401: AuthenticationException,
        403: PermissionDeniedException,
        404: NotFoundException,
        429: RateLimitException,
        503: ServiceBusyException,
    }.get(status if isinstance(status, int) else 0, BackendOperationError)
    if isinstance(error, EnvironmentNotFound):
        error_type = SandboxNotFoundException
    elif isinstance(error, NativePermissionDenied):
        error_type = PermissionDeniedException
    elif isinstance(error, NativeCommandNotFound):
        error_type = NotFoundException
        code = code or (
            "COMMAND_EXPIRED"
            if isinstance(error, CommandExpired)
            else "COMMAND_NOT_FOUND"
        )
    elif code == "ENVIRONMENT_OOM":
        error_type = SandboxOOMError
    elif code in {"FILESYSTEM_NO_SPACE", "FILESYSTEM_QUOTA_EXCEEDED"}:
        error_type = StorageExhaustedError
    elif code == "RESOURCE_EXHAUSTED" or (
        isinstance(error, NativeResourceExhausted) and wire is None
    ):
        error_type = RateLimitException
        code = code or "RESOURCE_EXHAUSTED"
    elif isinstance(error, CommandSubmissionError) and error.may_have_started:
        code, outcome = "OUTCOME_UNKNOWN", "unknown"
    elif (
        upload
        and code is None
        and (
            isinstance(error, httpx.TransportError)
            or isinstance(error.__cause__, httpx.TransportError)
        )
    ):
        code, outcome = "OUTCOME_UNKNOWN", "unknown"
        transport = (
            error if isinstance(error, httpx.TransportError) else error.__cause__
        )
        if not request_id and isinstance(transport, httpx.TransportError):
            try:
                request_id = transport.request.headers.get("X-ADX-Request-ID")
            except RuntimeError:
                pass  # HTTPX may have failed before attaching a request.
    elif (
        wire is not None and isinstance(error, FileNotFoundError)
    ) or code == "FILE_NOT_FOUND":
        error_type = NotFoundException
        code = code or "FILE_NOT_FOUND"
    elif (
        wire is not None and isinstance(error, PermissionError)
    ) or code == "PERMISSION_DENIED":
        error_type = PermissionDeniedException
        code = code or "PERMISSION_DENIED"
    elif code == "DEADLINE_EXCEEDED" and status in (408, 504):
        error_type = TimeoutException
    elif isinstance(
        error,
        (
            AuthenticationException,
            PermissionDeniedException,
            NotFoundException,
            TimeoutException,
            RateLimitException,
            ServiceBusyException,
            SchedulingError,
        ),
    ):
        error_type = type(error)
    elif code in {"COMMAND_NOT_FOUND", "COMMAND_EXPIRED"}:
        error_type = NotFoundException
    elif stream_path is not None and (
        code is None
        and status == 400
        and isinstance(error, EnvironmentHTTPError)
        and error.payload.get("error") == f"path not found: {stream_path}"
    ):
        error_type = NotFoundException
    elif stream_path is not None and code == "DOWNLOAD_TIMEOUT":
        error_type = TimeoutException
    elif isinstance(error, (TimeoutError, httpx.TimeoutException)):
        error_type = TimeoutException
    scheduling_failure = getattr(error, "scheduling_failure", None)
    if (
        isinstance(scheduling_failure, dict)
        and getattr(error, "code", None) == "DEADLINE_EXCEEDED"
        and getattr(error, "retry", None) == "never"
        and getattr(error, "outcome", None) == "not_started"
        and status in (None, 504)
    ):
        explanation = explain_scheduling_failure(scheduling_failure)
        error_type = (
            InsufficientResourcesError
            if explanation.resource_shortages
            else SchedulingError
        )
    message = f"{operation} failed: {error}"
    if issubclass(error_type, SchedulingError):
        explanation = explain_scheduling_failure(scheduling_failure)
        message = f"{operation} failed: {explanation.message}"
        if explanation.suggestions:
            message += " Suggestions: " + " ".join(explanation.suggestions)
    return error_type(
        message,
        code=code,
        retry=retry,
        outcome=outcome,
        request_id=request_id,
        operation_id=context("operation_id"),
        environment_id=context("environment_id") or environment_id,
        status_code=status,
        stage=stage if isinstance(stage, str) else None,
        filesystem=filesystem,
        scheduling_failure=context("scheduling_failure"),
        failure=context("failure"),
        probe_failure=context("probe_failure"),
        request_forwarded=context("request_forwarded"),
        cleanup_errors=getattr(error, "cleanup_errors", ()) or (),
        command_id=getattr(error, "command_id", None),
        first_error=getattr(error, "first_error", None),
        command_result=getattr(error, "command_result", None),
    )


def _route_read_retryable(error: Exception) -> bool:
    cause: BaseException | None = error
    for _ in range(4):
        if cause is None:
            break
        if isinstance(cause, adx_environment.EnvironmentError) and getattr(
            cause, "status_code", None
        ) in (409, 503):
            return getattr(cause, "retry", None) != "never"
        cause = cause.__cause__
    return False


def _command_result(value: Any) -> CommandResult:
    status = getattr(value, "status", None)
    return CommandResult(
        stdout=str(value.stdout),
        stderr=str(value.stderr),
        exit_code=int(value.exit_code) if value.exit_code is not None else None,
        status=getattr(status, "value", status),
        error_code=getattr(value, "error_code", None),
        error_message=getattr(value, "error_message", None),
        exit_signal=getattr(value, "exit_signal", None),
        stdout_truncated=getattr(value, "stdout_truncated", None),
        stderr_truncated=getattr(value, "stderr_truncated", None),
        output_complete=getattr(value, "output_complete", None),
        truncated=getattr(value, "truncated", None),
        stdout_end_reason=getattr(value, "stdout_end_reason", None),
        stderr_end_reason=getattr(value, "stderr_end_reason", None),
    )


def _command_timeout_message(value: Any, timeout: int) -> str | None:
    status = getattr(value, "status", None)
    error_code = getattr(value, "error_code", None)
    stderr = str(getattr(value, "stderr", ""))
    if not (
        status == adx_environment.CommandStatus.TIMED_OUT
        or error_code in ("COMMAND_TIMEOUT", "WAIT_TIMEOUT")
        or (
            getattr(value, "exit_code", None) == -1
            and stderr.startswith("Command timed out after ")
        )
    ):
        return None
    message = str(getattr(value, "error_message", None) or "").strip()
    label = (
        f"Command wait timed out after {timeout} seconds"
        if error_code == "WAIT_TIMEOUT"
        else f"Command timed out after {timeout} seconds"
    )
    return label + (": " + message if message else "")


def _command_info(value: Any) -> CommandInfo:
    status = getattr(value, "status", None)
    return CommandInfo(
        pid=int(value.pid),
        command=str(value.command),
        running=bool(value.running),
        command_id=value.id if isinstance(getattr(value, "id", None), str) else None,
        exit_code=getattr(value, "exit_code", None),
        exit_signal=getattr(value, "exit_signal", None),
        status=getattr(status, "value", status),
    )


def _entry_info(value: Any) -> EntryInfo:
    return EntryInfo(
        name=str(value.name),
        path=str(value.path),
        type=str(value.type),
        size=int(value.size),
        permissions=str(value.permissions),
        modified_time=float(value.modified_time),
    )


class _CommandsDriver:
    def __init__(self, commands: Any, environment_id: str | None = None) -> None:
        self._error = partial(_convert_error, environment_id=environment_id)
        self._commands = commands
        self._handles: dict[int, Any] = {}
        self._command_handles: dict[str, Any] = {}

    def _remember(self, handle: Any, pid: int) -> CommandReference:
        identity = getattr(handle, "id", None)
        identity = identity if isinstance(identity, str) else None
        self._handles[pid] = handle
        if identity is not None:
            self._command_handles[identity] = handle
        return CommandReference(pid, identity)

    def _handle(self, command: str | int) -> Any:
        handle = (
            self._command_handles.get(command)
            if isinstance(command, str)
            else self._handles.get(command)
        )
        if handle is None:
            raise NotFoundException(f"no connected command for {command!r}")
        return handle

    def command_id(self, pid: int) -> str | None:
        value = getattr(self._handles.get(pid), "id", None)
        return value if isinstance(value, str) else None

    def connect(self, command: str | int) -> CommandReference:
        try:
            identity = command
            if isinstance(command, int):
                records = [row for row in self._commands.list() if row.pid == command]
                if len(records) != 1:
                    raise NotFoundException(
                        f"no unique tracked command for pid {command}"
                    )
                identity = records[0].id
            handle = self._commands.get(identity)
            pid = handle.pid
            if pid is None or pid <= 0:
                raise BackendOperationError("connected command has no assigned PID")
            return self._remember(handle, int(pid))
        except Exception as error:
            raise self._error("connect command", error) from error

    def run(
        self,
        cmd: str,
        *,
        envs: Mapping[str, str] | None,
        cwd: str | None,
        timeout: int,
    ) -> CommandResult:
        try:
            value = self._commands.run(
                cmd,
                envs=dict(envs) if envs is not None else None,
                cwd=cwd,
                timeout=timeout,
            )
            if timeout_message := _command_timeout_message(value, timeout):
                raise TimeoutException(
                    timeout_message,
                    code=getattr(value, "error_code", None) or "COMMAND_TIMEOUT",
                    retry=getattr(value, "retry", None),
                    outcome=getattr(value, "outcome", None),
                    command_result=_command_result(value),
                )
            result = _command_result(value)
        except Exception as error:
            raise self._error("command execution", error) from error
        return result

    def start(
        self,
        cmd: str,
        *,
        envs: Mapping[str, str] | None,
        cwd: str | None,
        stdin: bool,
    ) -> CommandReference:
        try:
            handle = self._commands.run(
                cmd,
                background=True,
                envs=dict(envs) if envs is not None else None,
                cwd=cwd,
                stdin=stdin,
            )
            # A successful submission may precede PID assignment. Resolve the
            # stable command ID with reads, never submit the command twice.
            pid = handle.pid
            deadline = time.monotonic() + 10
            while pid is None:
                values = self._commands.list()
                row = next((v for v in values if v.id == handle.id), None)
                pid = row.pid if row is not None else None
                if pid is None:
                    if time.monotonic() >= deadline:
                        raise BackendOperationError(
                            "submitted command has no PID; it was not resubmitted",
                            outcome="unknown",
                            operation_id=str(handle.id),
                        )
                    time.sleep(0.1)
            pid = int(pid)
        except Exception as error:
            raise self._error("background command start", error) from error
        return self._remember(handle, pid)

    def wait(self, command: str | int, timeout: int | None) -> CommandResult:
        handle = self._handle(command)
        try:
            return _command_result(handle.wait(timeout))
        except Exception as error:
            raise self._error(f"wait for command {command!r}", error) from error

    def kill(self, command: str | int) -> bool:
        try:
            if isinstance(command, str):
                return bool(self._handle(command).kill())
            return bool(self._commands.kill(command))
        except Exception as error:
            raise self._error(f"kill command {command!r}", error) from error

    def send_stdin(self, command: str | int, data: str, eof: bool) -> None:
        try:
            if isinstance(command, str):
                self._handle(command).send_stdin(data, eof)
            else:
                self._commands.send_stdin(command, data, eof)
        except Exception as error:
            raise self._error(f"send stdin to command {command!r}", error) from error

    def list(self) -> list[CommandInfo]:
        try:
            return [
                _command_info(value)
                for value in self._commands.list()
                if value.pid is not None
            ]
        except Exception as error:
            raise self._error("list processes", error) from error


class _FileStream:
    """Normalize errors when bytes are consumed, preserving native close."""

    def __init__(
        self, stream: Any, path: str, environment_id: str | None = None
    ) -> None:
        self._error = partial(_convert_error, environment_id=environment_id)
        self._stream = stream
        self._path = path
        self._operation = f"stream {path}"

    def __iter__(self) -> _FileStream:
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._stream)
        except StopIteration:
            raise
        except Exception as error:
            raise self._error(self._operation, error, stream_path=self._path) from error

    @property
    def closed(self) -> bool:
        return bool(self._stream.closed)

    @property
    def completed(self) -> bool:
        return bool(self._stream.completed)

    def close(self) -> None:
        try:
            self._stream.close()
        except Exception as error:
            raise self._error(self._operation, error, stream_path=self._path) from error

    def __enter__(self) -> _FileStream:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.close()


class _FilesystemDriver:
    def __init__(self, files: Any, environment_id: str | None = None) -> None:
        self._environment_id = environment_id
        self._error = partial(_convert_error, environment_id=environment_id)
        self._files = files

    def read(self, path: str, *, binary: bool) -> str | bytes:
        try:
            return self._files.read(path, format="bytes" if binary else "text")
        except Exception as error:
            raise self._error(f"read {path}", error) from error

    def stream_file(
        self, path: str, *, chunk_size: int, timeout: float | None
    ) -> _FileStream:
        try:
            stream = self._files.stream_file(
                path, chunk_size=chunk_size, timeout=timeout
            )
            return _FileStream(stream, path, self._environment_id)
        except Exception as error:
            raise self._error(f"stream {path}", error, stream_path=path) from error

    def write(self, path: str, data: str | bytes) -> EntryInfo:
        try:
            return _entry_info(self._files.write(path, data))
        except Exception as error:
            raise self._error(f"write {path}", error, upload=True) from error

    def list(self, path: str, depth: int) -> list[EntryInfo]:
        try:
            return [_entry_info(value) for value in self._files.list(path, depth)]
        except Exception as error:
            raise self._error(f"list {path}", error) from error

    def exists(self, path: str) -> bool:
        try:
            return bool(self._files.exists(path))
        except Exception as error:
            raise self._error(f"check {path}", error) from error

    def remove(self, path: str) -> None:
        try:
            self._files.remove(path)
        except Exception as error:
            raise self._error(f"remove {path}", error) from error

    def rename(self, old_path: str, new_path: str) -> EntryInfo:
        try:
            return _entry_info(self._files.rename(old_path, new_path))
        except Exception as error:
            raise self._error(f"rename {old_path}", error) from error

    def make_dir(self, path: str) -> bool:
        try:
            return bool(self._files.make_dir(path))
        except Exception as error:
            raise self._error(f"create directory {path}", error) from error

    def get_info(self, path: str) -> EntryInfo:
        try:
            return _entry_info(self._files.get_info(path))
        except Exception as error:
            raise self._error(f"get info for {path}", error) from error

    def copy_from_local(self, local_path: str, remote_path: str) -> None:
        try:
            self._files.copy_from_local(local_path, remote_path)
        except FileNotFoundError:
            raise
        except Exception as error:
            raise self._error(
                f"copy {local_path} to {remote_path}", error, upload=True
            ) from error

    def copy_to_local(self, remote_path: str, local_path: str) -> None:
        try:
            self._files.copy_to_local(remote_path, local_path)
        except Exception as error:
            raise self._error(f"copy {remote_path} to {local_path}", error) from error


class _ForkSnapshotLease:
    """Keep a busy fork snapshot until all locally owned children are deleted.

    Only an authoritative SNAPSHOT_IN_USE/not_started response selects this
    path. close() never releases a live remote child's reference. No background
    timers or garbage-collection callbacks perform remote deletion.
    """

    def __init__(self, snapshot_id: str, children: set[str], connection: Any) -> None:
        self.snapshot_id = snapshot_id
        self._children = children
        self._connection = connection
        self._deleted = False
        self._lock = threading.Lock()

    def release(self, identity: str) -> None:
        with self._lock:
            self._children.discard(identity)
            if self._children or self._deleted:
                return
            try:
                AdxBackend._delete_snapshot(self.snapshot_id, self._connection)
            except Exception as error:
                raise ForkCleanupError(self.snapshot_id, [], error) from error
            self._deleted = True


def _generation(value: object) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


def _same_assignment_or_lifetime(
    record: dict, generation: int | None, creation_generation: int | None
) -> bool:
    current = _generation(record.get("generation"))
    first = _generation(record.get("creation_generation"))
    if current is None or generation is None or current < generation:
        return False
    if (
        first is not None
        and creation_generation is not None
        and first != creation_generation
    ):
        return False
    return current == generation or (
        first is not None and first == (creation_generation or generation)
    )


def _matches_stop_refusal(
    response: httpx.Response,
    error: EnvironmentHTTPError,
    identity: str,
    request_id: str,
) -> bool:
    # The native decoder fills missing IDs from the request for diagnostics.
    # Only identifiers echoed by the server can authorize retiring this stop.
    detail = error.payload.get("error")
    if not isinstance(detail, dict):
        return False
    echoes = response.headers.get_list("X-Request-Id")
    if "requestId" in detail:
        echoes.append(detail["requestId"])
    return (
        bool(echoes)
        and all(echo == request_id for echo in echoes)
        and detail.get("operationId", request_id) == request_id
        and detail.get("environmentId", identity) == identity
    )


def _confirmed_delete(
    client: EnvironmentClient,
    identity: str,
    record: dict,
    request_id: str,
    *,
    replay: bool,
) -> bool:
    """Only a receipt from the exact worker assignment proves physical teardown."""
    generation = _generation(record.get("generation"))
    if generation is None:
        return False
    try:
        response = client._http.post(
            f"{client._base}/environments/{identity}/stop",
            headers={"X-Request-Id": request_id},
            json={"generation": generation},
            timeout=60,
        )
    except (httpx.TransportError, TimeoutError) as failure:
        # The assignment and idempotency key are already saved by the caller.
        pending = _convert_error("send conditional stop", failure)
        pending.outcome = "unknown"
        pending.retry = "same_operation"
        pending.request_id = request_id
        pending.environment_id = identity
        raise pending from failure
    if response.status_code in (202, 204):
        return False
    if response.status_code != 200:
        error = client._http_error(response, request_id=request_id)
        if (
            not replay
            and error.outcome == "not_started"
            and _matches_stop_refusal(response, error, identity, request_id)
        ):
            raise error
        if response.status_code in (404, 405) and error.outcome is None:
            return False
        # Without a definitive first refusal or a teardown receipt, the same
        # stop remains pending, regardless of this dispatch's retry directive.
        error.outcome = "unknown"
        error.retry = "same_operation"
        error.request_forwarded = None
        raise error
    try:
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("code") != 200:
            return False
        raw = envelope.get("data")
        data = (
            json.loads(base64.b64decode(raw, validate=True))
            if isinstance(raw, str)
            else raw
        )
    except (ValueError, UnicodeError):
        return False
    return (
        isinstance(data, dict)
        and data.get("environmentId") == identity
        and _generation(data.get("generation")) == generation
        and data.get("requestId") == request_id
        and data.get("state") == "deleted"
        and data.get("resourcesHeld") is False
    )


@dataclass
class _StrictStop:
    """One handle's conditional stop, retained across uncertain worker replies."""

    request_id: str = field(default_factory=lambda: f"delete-{uuid.uuid4().hex}")
    generation: int | None = None

    def send(
        self, client: EnvironmentClient, identity: str, record: dict | None = None
    ) -> bool:
        first = self.generation is None
        if first:
            if record is None or record.get("status") not in {
                "running",
                "paused",
                "failed",
            }:
                return False
            self.generation = _generation(record.get("generation"))
            if self.generation is None:
                return False
        try:
            return _confirmed_delete(
                client,
                identity,
                {"generation": self.generation},
                self.request_id,
                replay=not first,
            )
        except EnvironmentHTTPError as error:
            if error.outcome == "not_started":
                # The first dispatch never started. Revalidate the lifetime
                # and give the next operation its own request ID.
                self.generation = None
                self.request_id = f"delete-{uuid.uuid4().hex}"
            raise


@dataclass(frozen=True)
class _ImageStopReceipt:
    retention: Retention
    holds: tuple[str, ...]
    identity: str
    generation: int

    def finish(self) -> bool:
        for hold in self.holds:
            finish_image_hold(self.retention, hold, self.identity, self.generation)
        return True


@dataclass
class _ManagedStop:
    retention: Retention
    identity: str
    image: str
    generation: int | None
    request_id: str = field(default_factory=lambda: f"delete-{uuid.uuid4().hex}")
    owner: dict[str, object] | None = None
    holds: tuple[str, ...] | None = None
    reservation_attempted: bool = False
    dispatched: bool = False
    resolved: bool = False
    cancel_reason: BackendOperationError | None = None

    def stop(self, client: EnvironmentClient) -> _ImageStopReceipt | bool:
        if self.cancel_reason is not None:
            self.cancel()
            raise self.cancel_reason
        if self.holds is None:
            retry = self.reservation_attempted
            self.reservation_attempted = True
            try:
                reservation = self.retention.request(
                    "stop-holds",
                    environment_id=self.identity,
                    reference=self.image,
                    stop_request=self.request_id,
                    **(self.owner or {"expected_generation": self.generation}),
                )
            except BackendOperationError as error:
                # An explicit admission rejection has not sent a worker stop.
                if error.status_code in {400, 401, 403, 404, 409}:
                    if retry:
                        # An earlier admission response may have been lost.
                        self.cancel_after(error)
                    else:
                        self.resolved = True
                raise
            if self.owner is not None and reservation.get("stopped") is True:
                return True
            reserved = _generation(reservation.get("generation"))
            if reserved is None or (self.owner is None and reserved != self.generation):
                mismatch = BackendOperationError(
                    "Sandbox assignment changed before deletion"
                )
                self.cancel_after(mismatch)
                raise mismatch
            holds = reservation.get("holds")
            if (
                not isinstance(holds, list)
                or not holds
                or not all(isinstance(hold, str) and hold for hold in holds)
                or (self.owner is not None and self.owner["hold"] not in holds)
            ):
                invalid = BackendOperationError("Invalid sandbox stop reservation")
                self.cancel_after(invalid)
                raise invalid
            self.generation = reserved
            self.holds = tuple(holds)

        assert self.generation is not None
        previously_dispatched = self.dispatched
        self.dispatched = True
        try:
            confirmed = _confirmed_delete(
                client,
                self.identity,
                {"generation": self.generation},
                self.request_id,
                replay=previously_dispatched,
            )
        except EnvironmentHTTPError as failure:
            if failure.outcome == "not_started":
                self.cancel_after(failure)
            raise
        if not confirmed:
            raise BackendOperationError(
                "Sandbox stop was not confirmed",
                outcome="unknown",
                retry="same_operation",
                request_id=self.request_id,
                environment_id=self.identity,
            )
        return _ImageStopReceipt(
            self.retention, self.holds, self.identity, self.generation
        )

    def cancel_after(self, failure: Exception) -> None:
        # Persist the transition before the ledger write. A retry may only
        # release this reservation and must still report the failed stop.
        self.cancel_reason = _convert_error("stop sandbox", failure)
        try:
            self.cancel()
        except Exception as cleanup:
            retain_failure_context(failure, self.identity, cleanup)

    def cancel(self) -> None:
        self.retention.request(
            "cancel-stop", environment_id=self.identity, stop_request=self.request_id
        )
        self.resolved = True


class _ByIdDeletes:
    """Pending calls and undelivered stop receipts for one backend in one process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: dict[str, Future[bool]] = {}
        self.attempts: dict[str, _ManagedStop] = {}
        self.receipts: dict[str, _ImageStopReceipt] = {}


def _run_managed_stop(
    client: EnvironmentClient,
    attempt: _ManagedStop,
    attempts: dict[str, _ManagedStop],
) -> bool | _ImageStopReceipt:
    attempts[attempt.identity] = attempt
    try:
        return attempt.stop(client)
    finally:
        if attempt.resolved:
            del attempts[attempt.identity]


def _delete_by_id(
    connection: Any,
    identity: str,
    *,
    strict_stop: _StrictStop | None = None,
    config: BackendConfig | None = None,
    attached_generation: int | None = None,
    creation_generation: int | None = None,
    attempts: dict[str, _ManagedStop],
) -> bool | _ImageStopReceipt:
    client = EnvironmentClient(connection=connection)
    try:
        if identity in attempts:
            return _run_managed_stop(client, attempts[identity], attempts)
        try:
            record = client.environment_info(identity)
        except adx_environment.EnvironmentError as error:
            if isinstance(error, EnvironmentNotFound) or (
                getattr(error, "status_code", None) == 404
            ):
                return False
            raise
        if attached_generation is not None and not _same_assignment_or_lifetime(
            record, attached_generation, creation_generation
        ):
            raise BackendOperationError("Sandbox assignment changed since attach")
        raw_image = record.get("image")
        image = canonical_reference(raw_image) if isinstance(raw_image, str) else ""
        retention = Retention.for_image(image, config)
        if retention is None:
            if strict_stop is not None:
                if attached_generation is None:
                    return False
                return strict_stop.send(client, identity, record)
            client.delete(identity)
            return True
        generation = _generation(record.get("generation"))
        if generation is None:
            raise BackendOperationError("Missing sandbox assignment generation")
        attempt = _ManagedStop(retention, identity, image, generation)
        # Save the idempotency key before either remote write can time out.
        return _run_managed_stop(client, attempt, attempts)
    finally:
        client.close()


class _Session:
    def __init__(
        self,
        sandbox: Any,
        spec: SandboxSpec | SnapshotRestoreSpec | SandboxConnectSpec,
        connection: Any,
    ) -> None:
        self.id = str(sandbox.id)
        self.commands = _CommandsDriver(sandbox.commands, self.id)
        self.files = _FilesystemDriver(sandbox.files, self.id)
        self.pty = adx_environment.Pty(
            self.id, connection=_control_pty_connection(connection)
        )
        self._sandbox = sandbox
        self._spec = spec
        self._connection = connection
        self._terminated = False
        self._termination_confirmed: bool | None = None
        self.assignment_generation = _generation(
            getattr(sandbox, "_assignment_generation", None)
        )
        self.creation_generation = _generation(
            getattr(sandbox, "_creation_generation", None)
        )
        self._stop_attempts: dict[str, _ManagedStop] = {}
        self._stop_receipt: _ImageStopReceipt | None = None
        self._retention_config: BackendConfig | None = None
        self.finished_image_hold: str | None = None
        self.stop_generation: int | None = None
        self._strict_stop: _StrictStop | None = None
        self._closed = False
        self._network_policy = spec.network_policy
        # A successful named create can return an existing environment without
        # applying this request's policy. Missing ownership is unconfirmed too.
        self._network_policy_known = (
            not isinstance(spec, SandboxConnectSpec)
            and getattr(sandbox, "newly_created", False) is True
        )
        self._initialization_policy_known = self._network_policy_known
        self._fork_snapshot: _ForkSnapshotLease | None = None

    @classmethod
    def _cleanup_handle(
        cls, sandbox: Any, connection: Any, *, closed: bool,
        spec: SandboxSpec | SnapshotRestoreSpec | None = None,
    ) -> _Session:
        """Retain a killable session when driver initialization never completed.

        Only close/terminate and the identity are usable; do not rebind drivers
        or open a tunnel while handling an initialization failure.
        """
        result = cls.__new__(cls)
        result.id = str(sandbox.id)
        result._sandbox = sandbox
        result._connection = connection
        if spec is not None:
            result._spec = spec
        result.assignment_generation = _generation(
            getattr(sandbox, "_assignment_generation", None)
        )
        result.creation_generation = _generation(
            getattr(sandbox, "_creation_generation", None)
        )
        result._stop_attempts = {}
        result._stop_receipt = None
        result._retention_config = None
        result.finished_image_hold = None
        result.stop_generation = None
        result._strict_stop = None
        result._closed = closed
        result._terminated = False
        result._termination_confirmed = None
        result._fork_snapshot = None
        return result

    @property
    def fork_snapshot_id(self) -> str | None:
        return None if self._fork_snapshot is None else self._fork_snapshot.snapshot_id

    def is_running(self) -> bool:
        if self._terminated or self._closed:
            return False
        return bool(self._sandbox.is_running())

    def get_info(self) -> SandboxInfo:
        try:
            value = self._sandbox.get_info()
        except Exception as error:
            raise _convert_error("get sandbox info", error) from error
        raw_image = getattr(value, "image", None)
        image = str(raw_image).strip() if raw_image is not None else ""
        return SandboxInfo(
            id=str(value.id),
            state=str(value.state),
            cpu=value.cpu,
            memory=value.memory,
            image=image or None,
            failure=_failure_record(getattr(value, "failure", None)),
            xpu=self._spec.xpu,
            storage_mb=self._spec.storage_mb,
        )

    def pause(self, timeout: int) -> bool:
        if self._closed or self._terminated:
            raise RuntimeError("cannot pause a closed sandbox")
        if self.get_info().state == "paused":
            return False
        # Stop retries before pausing: a reconnecting tunnel can demand-resume
        # the environment immediately after the pause commits.
        previous_http_timeout = None
        try:
            previous_http_timeout = _unbind_tunnel(self._sandbox)
            self._sandbox.pause(
                timeout_seconds=timeout,
                retention=adx_environment.RetentionPolicy.forever(),
            )
        except BaseException as error:
            try:
                if (
                    getattr(self._sandbox, "_tunnel_client", None) is None
                    and self.get_info().state == "running"
                ):
                    _bind_tunnel(
                        self._sandbox,
                        self._spec.reverse_tunnel,
                        self._connection,
                        previous_http_timeout=previous_http_timeout,
                    )
            except Exception as cleanup:
                retain_failure_context(error, self.id, cleanup)
            if isinstance(error, Exception):
                raise _convert_error("pause sandbox", error) from error
            raise
        return True

    def create_snapshot(self, name: str | None, timeout: int) -> SnapshotInfo:
        try:
            value = self._sandbox.create_snapshot(name=name, timeout_seconds=timeout)
            return SnapshotInfo(str(value.snapshot_id), tuple(value.names))
        except Exception as error:
            raise _convert_error("create snapshot", error) from error

    def fork(
        self,
        count: int,
        idle_timeout: int | None,
        snapshot_timeout: int,
        restore_timeout: int | None,
        *,
        init_timeout: int | None = None,
    ) -> ForkOutcome:
        if self._terminated or self._closed:
            raise BackendOperationError("fork failed: sandbox is closed")
        if not self._network_policy_known:
            raise BackendOperationError(
                "fork requires a confirmed source network policy; reapply it first",
                code="NETWORK_POLICY_UNCONFIRMED",
                outcome="not_started",
                environment_id=self.id,
            )
        child_init_timeout = (
            self._spec.init_timeout if init_timeout is None else init_timeout
        )
        timeout = resolve_create_timeout(
            self._spec.schedule_timeout,
            child_init_timeout,
            restore_timeout,
            name="restore_timeout",
        )
        # The pinned ADX API has snapshot/create/delete primitives, not a batch
        # fork route. Capture once and keep the snapshot until all creates settle.
        snapshot = self.create_snapshot(None, snapshot_timeout)
        results: list[BackendSession | Exception] = []
        cleanup_error: Exception | None = None
        try:
            spec = SnapshotRestoreSpec(
                snapshot_id=snapshot.snapshot_id,
                idle_timeout=(
                    self._spec.idle_timeout if idle_timeout is None else idle_timeout
                ),
                schedule_timeout=self._spec.schedule_timeout,
                timeout=timeout,
                init_timeout=child_init_timeout,
                name=None,
                command_cwd=self._spec.command_cwd,
                port_forwardings=self._spec.port_forwardings,
                mounts=self._spec.mounts,
                extra_config=self._spec.extra_config,
                reverse_tunnel=self._spec.reverse_tunnel,
                detached=False,
                failover=self._spec.failover,
                node_id=None,
                # ADX restores resources but not execution network policy.
                # Send the last acknowledged policy atomically with creation.
                network_policy=self._network_policy,
            )
            for _ in range(count):
                try:
                    results.append(AdxBackend._restore_snapshot(spec, self._connection))
                except Exception as error:
                    results.append(error)
            try:
                AdxBackend._delete_snapshot(snapshot.snapshot_id, self._connection)
            except Exception as error:
                children = [
                    child for child in results if not isinstance(child, Exception)
                ]
                if (
                    children
                    and isinstance(error, BackendOperationError)
                    and error.code == "SNAPSHOT_IN_USE"
                    and error.outcome == "not_started"
                ):
                    lease = _ForkSnapshotLease(
                        snapshot.snapshot_id,
                        {child.id for child in children},
                        self._connection,
                    )
                    for child in children:
                        cast(_Session, child)._fork_snapshot = lease
                else:
                    cleanup_error = error
                    logger.warning(
                        "fork snapshot %s needs explicit cleanup",
                        snapshot.snapshot_id,
                        exc_info=True,
                    )
        except BaseException as failure:
            # This scope includes the final delete: interruption there must not
            # strand all successfully created children without returning IDs.
            self._cleanup_interrupted_fork(failure, snapshot.snapshot_id, results)
            raise
        return ForkOutcome(snapshot.snapshot_id, results, cleanup_error)

    def _cleanup_interrupted_fork(
        self,
        failure: BaseException,
        snapshot_id: str,
        results: list[BackendSession | Exception],
    ) -> None:
        children = [child for child in results if not isinstance(child, Exception)]
        # A readiness/binding failure may have created a child before returning
        # its session to the loop. Its rollback was already attempted: retain it
        # without automatically retrying deletion during another cancellation.
        unreturned: list[BackendSession] = list(
            getattr(failure, "_fork_pending_sessions", ())
        )
        pending: list[BackendSession] = list(unreturned)
        errors: list[BaseException] = []
        for child in children:
            try:
                if child.rollback_creation() is not True:
                    pending.append(child)
            except BaseException as error:
                pending.append(child)
                errors.append(error)
                logger.warning(
                    "failed to clean interrupted fork child %s",
                    child.id,
                    exc_info=True,
                )
        try:
            AdxBackend._delete_snapshot(snapshot_id, self._connection)
        except BaseException as error:
            errors.append(error)
        retain_fork_failure(
            failure,
            snapshot_id=snapshot_id,
            created_environment_ids=tuple(
                child.id for child in (*children, *unreturned)
            ),
            pending_environment_ids=tuple(child.id for child in pending),
            cleanup_errors=tuple(errors),
            creation_errors=tuple(r for r in results if isinstance(r, Exception)),
        )
        # The public facade converts these neutral sessions to cleanup handles
        # without querying or binding new transports, then removes this field.
        context: Any = failure
        context._fork_pending_sessions = tuple(pending)

    def reload(self) -> bool:
        if self._terminated or self._closed:
            return False
        reload_sandbox = getattr(self._sandbox, "reload", None)
        if not callable(reload_sandbox):
            raise UnsupportedBackendFeatureError(
                "The installed adx backend does not support "
                "sandbox reload. Upgrade it to a version with failover support."
            )
        try:
            logger.debug(
                "reload sandbox environment_id=%s init_timeout=%s "
                "policy_source=%s transport_timeout=300+communication_margin",
                self.id,
                self._spec.init_timeout if self._initialization_policy_known else None,
                "confirmed_creation" if self._initialization_policy_known else "server",
            )
            if not reload_sandbox():
                logger.warning(
                    "sandbox reload not confirmed environment_id=%s; "
                    "inspect environment failure and server lifecycle diagnostics",
                    self.id,
                )
                return False
            # The lifecycle commit can precede Edge applying the new route.
            # Probe read-only data traffic; never repeat the rollback itself.
            deadline = time.monotonic() + 10
            while True:
                try:
                    self._sandbox.commands.list()
                    return True
                except adx_environment.EnvironmentError as error:
                    if (
                        getattr(error, "status_code", None) != 409
                        or getattr(error, "retry", None) == "never"
                        or time.monotonic() >= deadline
                    ):
                        raise
                    time.sleep(0.1)
        except Exception:
            return False

    def wait_entrypoint(self) -> int:
        if not self._spec.inherit_entrypoint:
            raise RuntimeError("inherit_entrypoint was not enabled for this sandbox")
        wait = getattr(self._sandbox, "wait_entrypoint", None)
        if not callable(wait):
            raise UnsupportedBackendFeatureError(
                "The installed adx backend does not support "
                "waiting for an inherited image entrypoint. Upgrade it to "
                "0.10.2rc1 or newer."
            )
        try:
            return int(wait())
        except Exception as error:
            raise _convert_error(
                "wait for inherited image entrypoint", error
            ) from error

    @property
    def entrypoint_exit_info(self) -> Mapping[str, object] | None:
        if not self._spec.inherit_entrypoint:
            return None
        value = getattr(self._sandbox, "entrypoint_exit_info", None)
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise BackendOperationError(
                "inherited image entrypoint returned invalid exit information"
            )
        return dict(value)

    def update_network_policy(self, policy: NetworkPolicy | None) -> None:
        if self._terminated or self._closed:
            raise BackendOperationError(
                "update network policy failed: sandbox is closed"
            )
        update = getattr(self._sandbox, "update_network_policy", None)
        if not callable(update):
            raise UnsupportedBackendFeatureError(
                "The installed adx backend does not support "
                "dynamic network policy updates. Upgrade the backend package."
            )
        native_policy = None if policy is None else _native_network_policy(policy)
        try:
            update(native_policy)
        except BaseException as error:
            # A failed response/reconnect can follow a committed replacement.
            # Require an explicit successful reapply before deriving children.
            self._network_policy_known = False
            if isinstance(error, Exception):
                raise _convert_error("update network policy", error) from error
            retain_failure_context(error, self.id)
            raise
        self._network_policy = policy
        self._network_policy_known = True

    @property
    def reused_existing(self) -> bool:
        return getattr(self._sandbox, "newly_created", None) is False

    def rollback_creation(self) -> bool:
        """Acknowledge remote deletion separately from local-only closure."""
        if self._terminated or getattr(self._sandbox, "newly_created", False) is True:
            return self.terminate() is not False
        self.close()
        return False

    def _owner_fence(self) -> dict[str, int]:
        generation = getattr(self, "assignment_generation", None)
        if generation is None:
            return {}
        first = getattr(self, "creation_generation", None)
        fence = {"owner_generation": generation}
        if first is not None:
            fence["creation_generation"] = first
        return fence

    def _confirm_sandbox_stop(self, image: str | None) -> bool:
        client = EnvironmentClient(connection=self._connection)
        try:
            if (
                self._strict_stop is not None
                and self._strict_stop.generation is not None
            ):
                return self._strict_stop.send(client, self.id)
            spec = getattr(self, "_spec", None)
            hold = getattr(spec, "image_hold_id", None)
            retention = getattr(spec, "image_retention", None) if hold else None
            if retention is not None:
                assert image is not None
                attempt = self._stop_attempts.get(self.id)
                if attempt is None:
                    attempt = _ManagedStop(
                        retention,
                        self.id,
                        canonical_reference(image),
                        None,
                        owner={"hold": hold, **self._owner_fence()},
                    )
                result = _run_managed_stop(client, attempt, self._stop_attempts)
                if isinstance(result, _ImageStopReceipt):
                    self.stop_generation = result.generation
                    self._stop_receipt = result
                self._stop_attempts.pop(self.id, None)
                self._deliver_stop_receipt()
                self.finished_image_hold = hold
                return True
            try:
                record = client.environment_info(self.id)
            except EnvironmentNotFound:
                return False
            observed = record.get("image")
            if image is not None and (
                not isinstance(observed, str)
                or canonical_reference(observed) != canonical_reference(image)
            ):
                raise BackendOperationError("Sandbox identity changed before deletion")
            if not _same_assignment_or_lifetime(
                record,
                getattr(self, "assignment_generation", None),
                getattr(self, "creation_generation", None),
            ):
                return False
            if self._strict_stop is None:
                self._strict_stop = _StrictStop()
            return self._strict_stop.send(client, self.id, record)
        finally:
            client.close()

    def _deliver_stop_receipt(self) -> None:
        if self._stop_receipt is not None:
            self._termination_confirmed = self._stop_receipt.finish()
            self._stop_receipt = None

    def terminate(self, *, require_confirmation: bool = False) -> bool | None:
        if self._terminated:
            if getattr(self, "_stop_receipt", None) is not None:
                self._deliver_stop_receipt()
            if self._fork_snapshot is not None:
                self._fork_snapshot.release(self.id)
            return self._termination_confirmed
        # Release the native handle before deleting the remote sandbox. This
        # lets transports such as reverse tunnels close while their routes are
        # still available. The stable-ID delete still uses a fresh native
        # client, so a failed deletion remains retryable after local cleanup.
        close_error: Exception | None = None
        try:
            self.close()
        except Exception as error:
            close_error = error
        try:
            spec = getattr(self, "_spec", None)
            image = (
                spec.retained_image
                if isinstance(spec, (SandboxSpec, SnapshotRestoreSpec))
                else None
            )
            if require_confirmation and self._strict_stop is None:
                self._strict_stop = _StrictStop()
            if self._stop_receipt is not None:
                self._deliver_stop_receipt()
                self.finished_image_hold = getattr(spec, "image_hold_id", None)
            elif (
                self._strict_stop is not None
                and self._strict_stop.generation is not None
            ):
                self._termination_confirmed = self._confirm_sandbox_stop(image)
            elif isinstance(spec, SandboxConnectSpec):
                result = _delete_by_id(
                    self._connection,
                    self.id,
                    strict_stop=self._strict_stop,
                    config=self._retention_config,
                    attempts=self._stop_attempts,
                    attached_generation=self.assignment_generation,
                    creation_generation=self.creation_generation,
                )
                if isinstance(result, _ImageStopReceipt):
                    # Preserve proof even if both ledger delivery attempts fail.
                    self._stop_receipt = result
                    self._stop_attempts.pop(self.id, None)
                else:
                    self._termination_confirmed = (
                        result if self._strict_stop is not None else None
                    )
                if self._stop_receipt is not None:
                    self._deliver_stop_receipt()
            elif image is not None or self._strict_stop is not None:
                self._termination_confirmed = self._confirm_sandbox_stop(image)
            else:
                adx_environment.Environment.delete(self.id, connection=self._connection)
            if self._strict_stop is not None:
                if not self._termination_confirmed:
                    if self._strict_stop.generation is not None:
                        raise BackendOperationError(
                            "Sandbox stop is unconfirmed",
                            outcome="unknown",
                            retry="same_operation",
                            request_id=self._strict_stop.request_id,
                            environment_id=self.id,
                        )
                    raise BackendOperationError("Sandbox stop is unconfirmed")
                if self._strict_stop.generation is not None:
                    self.stop_generation = self._strict_stop.generation
            if self._termination_confirmed is False:
                if close_error is not None:
                    raise close_error
                return False
        except Exception as error:
            failure = _convert_error("terminate sandbox", error)
            retain_failure_context(failure, self.id, close_error)
            if close_error is not None:
                logger.warning(
                    "Local cleanup also failed for sandbox %s: %s",
                    self.id,
                    close_error,
                )
            raise failure from error
        self._terminated = True
        if self._fork_snapshot is not None:
            self._fork_snapshot.release(self.id)
        if close_error is not None:
            raise close_error
        return self._termination_confirmed

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._sandbox.close()
        except Exception as error:
            raise _convert_error("close sandbox resources", error) from error
        finally:
            self._closed = True


class _ConstructionClient:
    """Guard the released native SDK's constructor rollback on a reused ID."""

    def __init__(self, client: Any, newly_created: bool) -> None:
        self.client = client
        self.newly_created = newly_created
        self.deleted = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def delete(self, environment_id: str) -> None:
        if self.newly_created:
            self.client.delete(environment_id)
            self.deleted = True


class _OwnedSandbox(adx_environment.Environment):
    """Native handle whose lifecycle is owned by the AKernel session."""

    _client: Any

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._newly_created = False
        self._managed_spec: SandboxSpec | SnapshotRestoreSpec | None = kwargs.pop(
            "_managed_spec", None
        )
        try:
            super().__init__(*args, **kwargs)
        except BaseException as error:
            # Released native SDK catches Exception only, and can lose a known ID
            # when tunnel bootstrap fails. Retain ownership until construction
            # returns, including Ctrl+C before a _Session exists.
            identity = getattr(self, "_sid", "")
            if identity:
                retain_failure_context(error, identity)
            client = getattr(self, "_client", None)
            if client is not None:
                try:
                    if not getattr(self, "_closed", False):
                        self.close()
                except BaseException as cleanup_error:
                    if identity:
                        retain_failure_context(error, identity, cleanup_error)
                try:
                    client.close()
                except BaseException as cleanup_error:
                    if identity:
                        retain_failure_context(error, identity, cleanup_error)
            if identity and self._managed_spec is not None:
                _rollback_created(
                    error, self, kwargs.get("connection"), None, self._managed_spec
                )
                raise
            deleted = isinstance(client, _ConstructionClient) and client.deleted
            if identity and self._newly_created and not deleted:
                try:
                    # A fresh client makes rollback retryable even if native
                    # construction already closed its transport after failure.
                    adx_environment.Environment.delete(
                        identity, connection=kwargs.get("connection")
                    )
                    deleted = True
                except BaseException as cleanup_error:
                    retain_failure_context(error, identity, cleanup_error)
                    logger.warning(
                        "failed to roll back constructing sandbox %s",
                        identity,
                        exc_info=True,
                    )
            if identity and not deleted:
                _retain_pending_creation(
                    error,
                    self,
                    kwargs.get("connection"),
                    None,
                    closed=getattr(self, "_closed", False) is True,
                )
            raise
        finally:
            # Guard constructor rollback on reused or unconfirmed identities.
            if isinstance(getattr(self, "_client", None), _ConstructionClient):
                self._client = self._client.client

    def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        result = super()._create(body)
        self._assignment_generation = _generation(result.get("generation"))
        self._creation_generation = _generation(result.get("creationGeneration"))
        self._newly_created = result.get("newlyCreated") is True
        # Managed rollback must reserve and stop the published assignment.
        self._client = _ConstructionClient(
            self._client, self._newly_created and self._managed_spec is None
        )
        return result

    @property
    def newly_created(self) -> bool:
        return self._newly_created

    def get_info(self) -> SandboxInfo:
        return _directory_info(self._client.environment_info(self.id))

    def __del__(self) -> None:
        # GC can run while HTTPX holds a non-reentrant pool lock. Network
        # deletion and transport closure belong to explicit session cleanup.
        pass


def _rollback_created(
    failure: BaseException,
    sandbox: Any,
    connection: Any,
    session: _Session | None,
    spec: SandboxSpec | SnapshotRestoreSpec | None = None,
) -> None:
    """Rollback a known create without replacing its original failure."""
    identity = str(sandbox.id)
    retain_failure_context(failure, identity)
    deleted = False
    closed = False
    if session is None and spec is not None and spec.image_hold_id is not None:
        session = _Session._cleanup_handle(sandbox, connection, closed=False, spec=spec)
    if session is not None:
        try:
            deleted = session.rollback_creation() is True
        except BaseException as cleanup_error:
            retain_failure_context(failure, identity, cleanup_error)
            logger.warning("failed to clean up sandbox %s", identity, exc_info=True)
    else:
        try:
            sandbox.close()
            closed = True
        except BaseException as cleanup_error:
            retain_failure_context(failure, identity, cleanup_error)
            logger.warning("failed to clean up sandbox %s", identity, exc_info=True)
        if getattr(sandbox, "newly_created", False) is True:
            try:
                adx_environment.Environment.delete(identity, connection=connection)
                deleted = True
            except BaseException as cleanup_error:
                retain_failure_context(failure, identity, cleanup_error)
                logger.warning("failed to clean up sandbox %s", identity, exc_info=True)
    if (
        spec is not None
        and spec.image_hold_id is not None
        and spec.image_retention is not None
        and not deleted
        and getattr(sandbox, "newly_created", None) is False
    ):
        try:
            # Named reuse cannot have launched an additional consumer.
            spec.image_retention.request("cancel", hold=spec.image_hold_id)
        except Exception as cleanup_error:
            retain_failure_context(failure, identity, cleanup_error)
    if not deleted or (
        isinstance(getattr(session, "_stop_receipt", None), _ImageStopReceipt)
    ):
        _retain_pending_creation(failure, sandbox, connection, session, closed=closed)


def _retain_pending_creation(
    failure: BaseException,
    sandbox: Any,
    connection: Any,
    session: BackendSession | None,
    *,
    closed: bool,
) -> None:
    """Keep a known bootstrap resource without inferring ownership from errors."""
    context: Any = failure
    pending = tuple(getattr(failure, "_fork_pending_sessions", ()))
    if all(child.id != str(sandbox.id) for child in pending):
        handle = (
            session
            if session is not None
            else _Session._cleanup_handle(sandbox, connection, closed=closed)
        )
        context._fork_pending_sessions = (*pending, handle)


class AdxBackend:
    """Backend implemented by ``adx-environment``."""

    name = "adx"
    namespace = _NAMESPACE
    capabilities = frozenset(
        {
            Capability.S3_ROOTFS,
            Capability.NODE_PLACEMENT,
        }
    )

    def __init__(self, config: BackendConfig) -> None:
        self._connection = adx_environment.ConnectionConfig(
            server_address=config.api_endpoint.authority(),
            token=config.token,
            use_tls=config.api_endpoint.use_tls,
            gateway_address=config.gateway_endpoint.authority(),
            gateway_use_tls=config.gateway_endpoint.use_tls,
            verify_tls=config.verify_tls,
        )
        self._retention_config = None if config.environment_retention else config
        self._deletes_by_pid = {os.getpid(): _ByIdDeletes()}
        self._reset_managed_resource_probe()

    def _reset_managed_resource_probe(self) -> None:
        self._managed_resource_lock = threading.Lock()
        self._managed_resource_cache: tuple[float, list[NodeInfo]] | None = None
        self._managed_resource_pending: Future[list[NodeInfo]] | None = None
        self._managed_resource_pid = os.getpid()

    def _managed_resource_nodes(self) -> list[NodeInfo]:
        # This advisory geometry view is scoped to one authenticated backend.
        # Do not send one identical TCP/TLS resource query per concurrent create.
        # Scheduling and node authorization remain authoritative on every create.
        if self._managed_resource_pid != os.getpid():
            self._reset_managed_resource_probe()
        with self._managed_resource_lock:
            cached = self._managed_resource_cache
            if cached is not None and time.monotonic() < cached[0]:
                return cached[1]
            pending = self._managed_resource_pending
            leader = pending is None
            if pending is None:
                pending = Future()
                self._managed_resource_pending = pending
        if not leader:
            return pending.result()
        try:
            client = EnvironmentClient(connection=self._connection)
            try:
                response = client._http.get(client._origin + RESOURCE_PATH, timeout=15)
                if response.status_code >= 400:
                    raise client._http_error(response)
                nodes = parse_resource_nodes(response.json())
            finally:
                client.close()
            with self._managed_resource_lock:
                self._managed_resource_cache = (time.monotonic() + 1.0, nodes)
            pending.set_result(nodes)
            return nodes
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self._managed_resource_lock:
                if self._managed_resource_pending is pending:
                    self._managed_resource_pending = None

    def pty_for(self, instance_id: str) -> Any:
        """Attach a PTY to an existing sandbox with the backend connection."""

        return adx_environment.Pty(
            instance_id, connection=_control_pty_connection(self._connection)
        )

    def get_sandbox(self, sandbox_id: str) -> SandboxInfo:
        client = EnvironmentClient(connection=self._connection)
        try:
            return _directory_info(client.environment_info(sandbox_id))
        except Exception as error:
            raise _convert_error("get sandbox info", error) from error
        finally:
            client.close()

    def _local_deletes(self) -> _ByIdDeletes:
        pid = os.getpid()
        states = self._deletes_by_pid
        state = states.get(pid)
        if state is None:
            # The child cannot wait on parent locks or futures. Its first callers
            # must share one state even if multiple threads arrive after the fork.
            state = states.setdefault(pid, _ByIdDeletes())
            self._deletes_by_pid = {pid: state}
        return state

    def delete_sandbox(self, sandbox_id: str) -> bool:
        state = self._local_deletes()
        with state.lock:
            pending = state.pending.get(sandbox_id)
            if pending is None:
                pending = state.pending[sandbox_id] = Future()
                leader = True
            else:
                leader = False
        if not leader:
            return pending.result()
        try:
            receipt = state.receipts.get(sandbox_id)
            if receipt is None:
                result = _delete_by_id(
                    self._connection, sandbox_id, config=self._retention_config,
                    attempts=state.attempts,
                )
                if isinstance(result, bool):
                    pending.set_result(result)
                    return result
                # Save confirmed evidence before the first fallible ledger write.
                receipt = state.receipts[sandbox_id] = result
                state.attempts.pop(sandbox_id, None)
            receipt.finish()
            del state.receipts[sandbox_id]
            pending.set_result(True)
            return True
        except Exception as error:
            failure = _convert_error("delete sandbox", error)
            pending.set_exception(failure)
            raise failure from error
        except BaseException as interrupted:
            pending.set_exception(interrupted)
            raise
        finally:
            with state.lock:
                del state.pending[sandbox_id]

    def list_sandboxes(
        self, query: SandboxQuery, next_token: str | None, limit: int
    ) -> tuple[list[SandboxInfo], str | None]:
        client = EnvironmentClient(connection=self._connection)
        items: list[SandboxInfo] = []
        token = next_token
        seen: set[str] = set()
        try:
            while len(items) < limit:
                params: dict[str, Any] = {"pageSize": limit - len(items)}
                if token is not None:
                    params["pageToken"] = token
                response = client._http.get(
                    f"{client._origin}/api/instances", params=params, timeout=60
                )
                if response.status_code >= 400:
                    raise client._http_error(response)
                data = response.json()
                rows: Any
                if isinstance(data, list):
                    rows, following = data, None
                    if len(rows) > params["pageSize"]:
                        raise UnsupportedBackendFeatureError(
                            "this directory version does not support bounded pagination"
                        )
                elif isinstance(data, dict):
                    rows = data.get("items")
                    following = data.get("nextPageToken") or None
                else:
                    raise BackendOperationError("invalid sandbox directory response")
                if not isinstance(rows, list) or (
                    following is not None and not isinstance(following, str)
                ):
                    raise BackendOperationError("invalid sandbox directory page")
                if len(rows) > params["pageSize"]:
                    raise BackendOperationError(
                        "directory exceeded requested page size"
                    )
                for row in rows:
                    if not isinstance(row, dict):
                        raise BackendOperationError("invalid sandbox directory entry")
                    info = _directory_info(row)
                    if info.state in (query.state or ()):
                        items.append(info)
                if following is None:
                    return items, None
                if following == token or following in seen:
                    raise BackendOperationError(
                        "non-advancing sandbox directory cursor"
                    )
                seen.add(following)
                token = following
            return items, token
        except UnsupportedBackendFeatureError:
            raise
        except Exception as error:
            raise _convert_error("list sandboxes", error) from error
        finally:
            client.close()

    def connect(self, spec: SandboxConnectSpec) -> BackendSession:
        tunnel = spec.reverse_tunnel
        if tunnel is not None and tunnel.reverse_port != tunnel.listen_port - 1:
            raise UnsupportedCreationOption(
                "Backend 'adx' requires reverse_port to equal listen_port - 1."
            )
        client = EnvironmentClient(connection=self._connection)
        deadline = time.monotonic() + spec.timeout
        resumed = False
        try:
            while True:
                info = client.environment_info(
                    spec.environment_id, timeout=max(0.1, deadline - time.monotonic())
                )
                state = info.get("status")
                if state == "running":
                    break
                if state == "paused" and not resumed:
                    client.resume(spec.environment_id)
                    resumed = True
                elif state == "failed":
                    failure = _failure_record(info.get("failure"))
                    details = failure or {}
                    oom = details.get("reason") == "OomKilled"
                    error_type = SandboxOOMError if oom else BackendOperationError
                    reason = details.get("message") or details.get("reason")
                    message = "cannot connect to sandbox in state failed"
                    raise error_type(
                        f"{message}: {reason}" if reason else message,
                        code="ENVIRONMENT_OOM" if oom else "ENVIRONMENT_FAILED",
                        failure=failure,
                        environment_id=spec.environment_id,
                        retry="never",
                        outcome="terminal" if resumed else "not_started",
                    )
                elif state not in {"pausing", "resuming", "paused"}:
                    raise BackendOperationError(
                        f"cannot connect to sandbox in state {state}",
                        environment_id=spec.environment_id,
                        outcome="unknown" if resumed else "not_started",
                    )
                if time.monotonic() >= deadline:
                    raise TimeoutException(
                        "sandbox connect timed out",
                        code="CONNECT_TIMEOUT",
                        environment_id=spec.environment_id,
                        outcome="unknown" if resumed else "not_started",
                    )
                time.sleep(0.1)
        except Exception as error:
            attachment_error = _convert_error("connect sandbox", error)
            if resumed and attachment_error.status_code == 503:
                # A failed directory lookup after resume leaves attachment uncertain.
                attachment_error.outcome = "unknown"
            raise attachment_error from error
        finally:
            client.close()
        sandbox = None
        try:
            sandbox = _OwnedSandbox.from_id(
                spec.environment_id, connection=self._connection
            )
            sandbox._cwd = spec.command_cwd
            sandbox.commands._default_cwd = spec.command_cwd
            sandbox._forwarded_ports = set(spec.port_forwardings)
            session = _Session(sandbox, spec, self._connection)
            session.assignment_generation = _generation(info.get("generation"))
            session.creation_generation = _generation(info.get("creation_generation"))
            session._retention_config = self._retention_config
            while True:
                try:
                    session.commands.list()
                    break
                except BackendOperationError as error:
                    if not _route_read_retryable(error) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            _bind_tunnel(sandbox, tunnel, self._connection)
            return session
        except BaseException as error:
            retain_failure_context(error, spec.environment_id)
            if sandbox is not None:
                try:
                    sandbox.close()
                except Exception as cleanup:
                    retain_failure_context(error, spec.environment_id, cleanup)
            if isinstance(error, Exception):
                raise _convert_error("connect sandbox", error) from error
            raise

    def _validate(self, spec: SandboxSpec) -> None:
        tunnel = spec.reverse_tunnel
        if tunnel is not None and tunnel.reverse_port != tunnel.listen_port - 1:
            raise UnsupportedCreationOption(
                "Backend 'adx' requires reverse_port to equal listen_port - 1."
            )

    @staticmethod
    def _dind_storage(spec: SandboxSpec) -> tuple[int | None, int]:
        """ADX schedules the sum. sandboxd deducts Docker from the hard limit."""
        extra = spec.extra_config
        if extra.get("dind") is not True:
            if "dockerStorageMB" in extra:
                raise ValueError("dockerStorageMB requires dind=true")
            return spec.storage_mb, spec.storage_limit_mb

        if spec.runtime != "runsc":
            raise ValueError("DinD requires the runsc runtime")
        docker = extra.get("dockerStorageMB")
        if isinstance(docker, bool) or not isinstance(docker, int) or docker <= 0:
            raise ValueError("DinD requires a positive integer dockerStorageMB")
        root = spec.storage_mb or spec.storage_limit_mb
        if not root:
            raise ValueError("DinD requires storage_mb or storage_limit_mb for rootfs")
        request = root + docker
        limit = (spec.storage_limit_mb or root) + docker
        validate_storage_mb(request)
        validate_storage_limit_mb(limit, request)
        return request, limit

    def _managed_storage(
        self, spec: SandboxSpec
    ) -> tuple[SandboxSpec, list[dict[str, Any]] | None]:
        profile = spec.extra_config.get("managedRuntimeProfile")
        if profile is None:
            return spec, None
        if (
            not isinstance(profile, str)
            or re.fullmatch(r"[a-z][a-z0-9-]{0,62}", profile) is None
        ):
            raise ValueError("Invalid managed runtime profile")
        key = _MANAGED_PROFILE_LABEL + profile
        try:
            nodes = self._managed_resource_nodes()
        except Exception as error:
            raise _convert_error("resolve managed runtime resources", error) from error
        floors: set[int] = set()
        for node in nodes:
            if node.status != 0 or (spec.node_id and node.id != spec.node_id):
                continue
            for value in node.labels.get(key, []):
                if (
                    len(value) <= 14
                    and value.isdecimal()
                    and 0 < int(value) <= (1 << 44) - 1
                ):
                    floors.add(int(value))
        if not floors:
            raise ValueError("No ready worker advertises the requested managed runtime")
        eligible = sorted(
            floor
            for floor in floors
            if (spec.storage_mb is None or spec.storage_mb >= floor)
            and (spec.storage_limit_mb == 0 or spec.storage_limit_mb >= floor)
        )
        if not eligible:
            raise ValueError(
                f"The managed runtime requires at least {min(floors)} MiB "
                "reserved and total writable storage (upper plus root)"
            )
        # Reserve the platform floor before scheduling; constrain placement to
        # workers with compatible geometry. Ordinary image sandboxes are unchanged.
        budget = spec.storage_mb if spec.storage_mb is not None else eligible[0]
        spec = replace(spec, storage_mb=budget)
        return spec, [
            {
                "kind": 0,
                "affinity": 2,
                "labelOps": [
                    {
                        "type": 0,
                        "labelKey": key,
                        "labelValues": [str(v) for v in eligible if v <= budget],
                    }
                ],
            }
        ]

    def create(self, spec: SandboxSpec) -> BackendSession:
        self._validate(spec)
        create_timeout = resolve_create_timeout(
            spec.schedule_timeout, spec.init_timeout, spec.create_timeout
        )
        _log_creation_budgets("create", spec, create_timeout)
        create_started = time.monotonic()
        access = _native_access(spec.access) if spec.access is not None else None
        spec, affinities = self._managed_storage(spec)
        storage_mb, storage_limit_mb = self._dind_storage(spec)
        rootfs = None
        if spec.rootfs is not None:
            rootfs = adx_environment.S3Config(
                endpoint=spec.rootfs.endpoint,
                bucket=spec.rootfs.bucket,
                object=spec.rootfs.object,
                access_key=spec.rootfs.access_key,
                secret_key=spec.rootfs.secret_key,
            )
        network = None
        if spec.network_policy is not None:
            network = _native_network_policy(spec.network_policy)
        mounts = [_native_mount(mount) for mount in spec.mounts]
        create_args = dict(
            image=spec.image,
            rootfs=rootfs,
            runtime=spec.runtime,
            cpu=spec.cpu,
            memory=spec.memory,
            cpu_limit=spec.cpu_limit,
            mem_limit=spec.mem_limit,
            idle_timeout=spec.idle_timeout,
            schedule_timeout=spec.schedule_timeout,
            init_timeout=spec.init_timeout,
            env=dict(spec.env),
            name=spec.name,
            cwd=spec.command_cwd,
            port_forwardings=list(spec.port_forwardings),
            mounts=mounts,
            upstream=(
                spec.reverse_tunnel.target if spec.reverse_tunnel is not None else None
            ),
            tunnel_connect_timeout=(
                spec.reverse_tunnel.connect_timeout
                if spec.reverse_tunnel is not None
                else None
            ),
            proxy_port=(
                spec.reverse_tunnel.listen_port
                if spec.reverse_tunnel is not None
                else _DEFAULT_LISTEN_PORT
            ),
            detached=spec.detached,
            node_id=spec.node_id,
            labels=dict(spec.labels) if spec.labels is not None else None,
            xpu=spec.xpu,
            storage_mb=storage_mb,
            storage_limit_mb=storage_limit_mb,
            network=network,
            extra_config=dict(spec.extra_config),
            create_timeout=create_timeout,
            failover=spec.failover,
            inherit_entrypoint=spec.inherit_entrypoint,
            data_plane_security=adx_environment.DataPlaneSecurityPolicy(
                tunnel_mode="tls",
                port_forward_mode="tls",
            ),
            connection=self._connection,
        )
        if (
            spec.reverse_tunnel is not None
            and spec.reverse_tunnel.http_timeout_seconds is not None
        ):
            create_args["tunnel_http_timeout_seconds"] = (
                spec.reverse_tunnel.http_timeout_seconds
            )
        if access is not None:
            create_args["access"] = access
        if affinities is not None:
            create_args["schedule_affinities"] = affinities
        if spec.image_hold_id is not None:
            create_args["_managed_spec"] = spec
        try:
            sandbox = _OwnedSandbox(**create_args)
        except UnsupportedBackendFeatureError:
            raise
        except Exception as error:
            raise _convert_error("create sandbox", error) from error
        session = None
        try:
            session = _Session(sandbox, spec, self._connection)
            # Creation is authoritative before Edge necessarily applies the
            # next route-stream delta. A read-only direct operation closes
            # that gap so the first caller operation does not observe 503.
            deadline = min(create_started + create_timeout, time.monotonic() + 10)
            retry_delay = 0.1
            while True:
                try:
                    session.commands.list()
                    break
                except BackendOperationError as error:
                    if not _route_read_retryable(error) or time.monotonic() >= deadline:
                        raise
                    time.sleep(min(retry_delay, max(0, deadline - time.monotonic())))
                    retry_delay = min(retry_delay * 2, 1.0)
        except BaseException as error:
            _rollback_created(error, sandbox, self._connection, session, spec)
            raise
        if spec.command_cwd is not None:
            try:
                # The public constructor creates its working directory; the
                # native SDK only uses cwd as a command default.
                sandbox.files.make_dir(spec.command_cwd)
            except BaseException as error:
                _rollback_created(error, sandbox, self._connection, session, spec)
                if isinstance(error, Exception):
                    raise _convert_error(
                        f"initialize sandbox cwd {spec.command_cwd!r}", error
                    ) from error
                raise
        return session

    def from_snapshot(self, spec: SnapshotRestoreSpec) -> BackendSession:
        return self._restore_snapshot(spec, self._connection)

    @staticmethod
    def _restore_snapshot(spec: SnapshotRestoreSpec, connection: Any) -> BackendSession:
        resolve_create_timeout(
            spec.schedule_timeout, spec.init_timeout, spec.timeout, name="timeout"
        )
        _log_creation_budgets("restore", spec, spec.timeout)
        tunnel = spec.reverse_tunnel
        if tunnel is not None and tunnel.reverse_port != tunnel.listen_port - 1:
            raise UnsupportedCreationOption(
                "Backend 'adx' requires reverse_port to equal listen_port - 1."
            )
        access = _native_access(spec.access) if spec.access is not None else None
        started = time.monotonic()
        try:
            # The native constructor uses the timeout confirmed from the snapshot;
            # the tunnel descriptor's fresh-create value must not override it.
            sandbox = _OwnedSandbox.create(
                spec.snapshot_id,
                **({"access": access} if access is not None else {}),
                **({"_managed_spec": spec} if spec.image_hold_id is not None else {}),
                idle_timeout=spec.idle_timeout,
                schedule_timeout=spec.schedule_timeout,
                init_timeout=spec.init_timeout,
                create_timeout=spec.timeout,
                name=spec.name,
                cwd=spec.command_cwd,
                port_forwardings=list(spec.port_forwardings),
                mounts=[_native_mount(mount) for mount in spec.mounts],
                extra_config=dict(spec.extra_config),
                upstream=tunnel.target if tunnel else None,
                proxy_port=tunnel.listen_port if tunnel else _DEFAULT_LISTEN_PORT,
                tunnel_connect_timeout=tunnel.connect_timeout if tunnel else None,
                detached=spec.detached,
                failover=spec.failover,
                node_id=spec.node_id,
                labels=dict(spec.labels) if spec.labels is not None else None,
                network=(
                    _native_network_policy(spec.network_policy)
                    if spec.network_policy is not None
                    else None
                ),
                data_plane_security=adx_environment.DataPlaneSecurityPolicy(
                    tunnel_mode="tls",
                    port_forward_mode="tls",
                ),
                connection=connection,
            )
        except UnsupportedBackendFeatureError:
            raise
        except Exception as error:
            raise _convert_error("restore snapshot", error) from error
        session = None
        try:
            session = _Session(sandbox, spec, connection)
            deadline = min(started + spec.timeout, time.monotonic() + 10)
            while True:
                try:
                    session.commands.list()
                    break
                except BackendOperationError as error:
                    if not _route_read_retryable(error) or time.monotonic() >= deadline:
                        raise
                    time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        except BaseException as error:
            _rollback_created(error, sandbox, connection, session, spec)
            raise
        return session

    def get_snapshot(self, snapshot_id: str) -> SnapshotInfo:
        try:
            value = adx_environment.Environment.get_snapshot(
                snapshot_id,
                connection=self._connection,
            )
            return SnapshotInfo(str(value.snapshot_id), tuple(value.names))
        except Exception as error:
            raise _convert_error("get snapshot", error) from error

    def snapshot_image(self, snapshot_id: str) -> str | None:
        client = EnvironmentClient(connection=self._connection)
        try:
            snapshot = client.get_snapshot(snapshot_id)
            image = snapshot.get("image")
            if snapshot.get("snapshotId") != snapshot_id or not isinstance(image, str):
                raise BackendOperationError(
                    "Snapshot response is missing its image identity"
                )
            return image or None
        except BackendOperationError:
            raise
        except Exception as error:
            raise _convert_error("get snapshot image", error) from error
        finally:
            client.close()

    def list_snapshots(
        self,
        name: str | None,
        next_token: str | None,
        limit: int | None,
    ) -> tuple[list[SnapshotInfo], str | None]:
        try:
            values, token = adx_environment.Environment.list_snapshots(
                name=name,
                page_token=next_token,
                page_size=limit,
                connection=self._connection,
            )
            return [
                SnapshotInfo(str(v.snapshot_id), tuple(v.names)) for v in values
            ], token or None
        except Exception as error:
            raise _convert_error("list snapshots", error) from error

    def delete_snapshot(
        self, snapshot_id: str, *, retry_stale_refs: bool = True
    ) -> None:
        # A rejected DELETE is final for its request ID. Only issue a fresh
        # request when the directory confirms the reported holders are gone.
        delays = iter((1, 3, 5))
        while True:
            try:
                self._delete_snapshot(snapshot_id, self._connection)
                return
            except BackendOperationError as error:
                delay = next(delays, None)
                if (
                    not retry_stale_refs
                    or delay is None
                    or not self._snapshot_holders_gone(error)
                ):
                    raise
            time.sleep(delay)

    def _snapshot_holders_gone(self, error: BackendOperationError) -> bool:
        wire = error.__cause__
        if (
            error.status_code != 409
            or error.code != "SNAPSHOT_IN_USE"
            or error.outcome != "not_started"
            or not isinstance(wire, EnvironmentHTTPError)
        ):
            return False
        detail = wire.payload.get("error")
        ids = detail.get("sandbox_ids") if isinstance(detail, dict) else None
        if not isinstance(ids, list) or not ids:
            return False

        # Bound the whole directory check, even for a large restore batch.
        deadline = time.monotonic() + 2
        try:
            with closing(EnvironmentClient(connection=self._connection)) as client:
                for identity in ids:
                    remaining = deadline - time.monotonic()
                    if not isinstance(identity, str) or not identity or remaining <= 0:
                        return False
                    try:
                        client.environment_info(identity, timeout=remaining)
                    except EnvironmentNotFound:
                        continue
                    return False
        except Exception:
            # An inconclusive read must not replace the original conflict.
            return False
        return True

    @staticmethod
    def _delete_snapshot(snapshot_id: str, connection: Any) -> None:
        try:
            adx_environment.Environment.delete_snapshot(
                snapshot_id,
                connection=connection,
            )
        except Exception as error:
            if getattr(error, "status_code", None) == 404:
                return
            raise _convert_error("delete snapshot", error) from error

    def delete_named(self, name: str) -> None:
        sandbox_id = f"{self.namespace}-{name}"
        try:
            adx_environment.Environment.delete(
                sandbox_id,
                connection=self._connection,
            )
        except Exception as error:
            raise _convert_error(f"delete sandbox {name!r}", error) from error

    def close(self) -> None:
        """The backend has no process-level client to close."""


def create_backend(config: BackendConfig) -> Backend:
    """Construct the ``adx-environment`` backend for the lazy registry."""

    return AdxBackend(config)
