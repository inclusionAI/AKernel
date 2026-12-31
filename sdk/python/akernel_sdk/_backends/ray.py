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

"""SDK adapter for AKernel's sandboxd-backed Ray Serve deployment."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from itertools import count
from pathlib import PurePosixPath
from typing import Any, NoReturn
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx

from .._timeouts import resolve_create_timeout
from ..types import CommandResult, EntryInfo, SandboxInfo
from .base import Backend, BackendConfig, Capability, SandboxSpec
from .errors import (
    AuthenticationException,
    BackendOperationError,
    NotFoundException,
    PermissionDeniedException,
    SandboxNotFoundException,
    TimeoutException,
    UnsupportedBackendFeatureError,
    UnsupportedCreationOption,
    retain_failure_context,
)

_PROFILE = "/api/v1/akernel/sandboxd"
_ROOT = "/api/v1/sandboxes"
_MAX_LABELS = 16
_MAX_LABEL_LENGTH = 256
# Both describe and terminate may wait for Ray's 60-second scheduling grace.
_ACTOR_TIMEOUT_SECONDS = 70
# Apply backpressure before starting more work when cleanup is stalled.
_MAX_PENDING_TERMINATIONS = 64
# Ray stops a timed-out process before publishing its final command result.
_COMMAND_GRACE_SECONDS = 10
# Only a fresh 202 create conveys ownership. A 200 can be an existing sandbox.
_SUCCESS = {"POST": 202, "GET": 200, "PUT": 204, "DELETE": 200}


def _unsupported(*args: object, **kwargs: object) -> NoReturn:
    raise UnsupportedBackendFeatureError("Unsupported Ray Sandbox operation")


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise BackendOperationError("Invalid Ray Sandbox identifier")
    return value


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError as error:
        raise BackendOperationError("Invalid Ray Sandbox response") from error
    if not isinstance(value, dict):
        raise BackendOperationError("Invalid Ray Sandbox response")
    return value


def _validation_detail(detail: object) -> str:
    if isinstance(detail, str):
        return detail
    if not isinstance(detail, list):
        return ""
    # FastAPI's input field can contain the entire request, including secrets.
    messages = []
    for entry in detail[:3]:
        if not isinstance(entry, dict) or not isinstance(entry.get("msg"), str):
            continue
        loc = entry.get("loc")
        path = ""
        if isinstance(loc, list) and all(isinstance(p, (str, int)) for p in loc):
            path = ".".join(map(str, loc))
        message = entry["msg"]
        messages.append(f"{path}: {message}" if path else message)
    return " | ".join(messages)


def _remaining(deadline: float, *, outcome: str = "unknown") -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutException("Ray Sandbox deadline exceeded", outcome=outcome)
    return left


def _ambiguous_submission(status: int | None) -> bool:
    return status is None or status == 408 or not 400 <= status < 500


def _creation_request(spec: SandboxSpec) -> dict[str, Any]:
    if spec.rootfs is not None:
        raise UnsupportedCreationOption("Ray does not support rootfs")
    if not spec.image or not spec.image.strip():
        raise UnsupportedCreationOption("Ray requires an explicit OCI image")
    if spec.runtime != "runsc":
        raise UnsupportedCreationOption("Ray supports only runsc")
    if spec.idle_timeout != 0:
        raise UnsupportedCreationOption(
            "Ray has no idle timeout. Set idle_timeout=0 to disable idle reclamation"
        )
    cpu_limit = spec.cpu_limit or spec.cpu
    if cpu_limit < 10:
        raise UnsupportedCreationOption("Ray CPU limit must be at least 10 millicores")
    for option in (
        "name",
        "port_forwardings",
        "mounts",
        "reverse_tunnel",
        "detached",
        "failover",
        "inherit_entrypoint",
        "node_id",
        "xpu",
        "storage_mb",
        "storage_limit_mb",
        "access",
        "network_policy",
        "extra_config",
    ):
        if getattr(spec, option):
            raise UnsupportedCreationOption(f"Ray does not support {option}")
    body: dict[str, Any] = {
        "client_token": uuid4().hex,
        "image": spec.image,
        "env": dict(spec.env),
        "workdir": spec.command_cwd,
        "rootless": False,
        "network": "none",
        "start_timeout_seconds": spec.init_timeout,
        "resources": {
            "cpu_request": spec.cpu / 1000,
            "cpu_limit": cpu_limit / 1000,
            "memory_request_mb": spec.memory,
            "memory_limit_mb": spec.mem_limit or spec.memory,
        },
    }
    if spec.labels is not None:
        if len(spec.labels) > _MAX_LABELS:
            raise UnsupportedCreationOption(f"Ray accepts at most {_MAX_LABELS} labels")
        for key, value in spec.labels.items():
            if not 1 <= len(key) <= _MAX_LABEL_LENGTH:
                raise UnsupportedCreationOption(
                    f"Ray label keys must be 1-{_MAX_LABEL_LENGTH} characters"
                )
            if len(value) > _MAX_LABEL_LENGTH:
                raise UnsupportedCreationOption(
                    f"Ray label values must be at most {_MAX_LABEL_LENGTH} characters"
                )
        body["labels"] = dict(spec.labels)
    return body


@dataclass
class _Termination:
    # Concurrent observers can finish waiting after the entry is removed.
    confirmed: bool = False


class _Backend:
    name = "ray"
    namespace = "ray"
    capabilities: frozenset[Capability] = frozenset()
    connect = from_snapshot = list_sandboxes = delete_named = pty_for = _unsupported
    get_snapshot = snapshot_image = list_snapshots = delete_snapshot = _unsupported

    def __init__(self, config: BackendConfig) -> None:
        self._config = config
        self._clients = {os.getpid(): self._new_client()}
        # Instance, by-ID and rollback deletions share the same Ray endpoint.
        self._terminating: dict[str, _Termination] = {}
        self._sessions: WeakValueDictionary[str, _Session] = WeakValueDictionary()
        self._next_probe = count()

    def _new_client(self) -> httpx.Client:
        config = self._config
        return httpx.Client(
            base_url=config.api_endpoint.base_url(),
            headers={"Authorization": f"Bearer {config.token}"},
            verify=config.verify_tls,
            timeout=30,
        )

    def _require_sandboxd(self, timeout: float) -> None:
        # A stock Ray API can start a guest without sandboxd. Check this
        # origin before submitting any credentials or a sandbox request.
        client = self.client
        request = client.build_request("GET", _PROFILE, timeout=timeout)
        del request.headers["Authorization"]
        try:
            response = client.send(request)
        except httpx.TimeoutException as error:
            raise TimeoutException(
                "Ray sandboxd service check timed out", outcome="not_started"
            ) from error
        except httpx.HTTPError as error:
            raise BackendOperationError(
                "Could not verify the Ray sandboxd service", outcome="not_started"
            ) from error
        if response.status_code != 200 or _json(response) != {
            "backend": "sandboxd",
            "version": 1,
        }:
            raise UnsupportedBackendFeatureError(
                "AKERNEL_BACKEND=ray requires the AKernel sandboxd Serve application"
            )

    @property
    def client(self) -> httpx.Client:
        # A fork can leave the parent's pool locked. Never use or close it here.
        pid = os.getpid()
        clients = self._clients
        if pid not in clients:
            fresh = self._new_client()
            client = clients.setdefault(pid, fresh)
            if client is not fresh:
                fresh.close()
            self._clients = {pid: client}
        return clients[pid]

    def close(self) -> None:
        client = self._clients.get(os.getpid())
        if client is not None:
            client.close()

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.TimeoutException as error:
            raise TimeoutException(
                "Ray Sandbox request timed out", outcome="unknown"
            ) from error
        except httpx.HTTPError as error:
            raise BackendOperationError(
                "Ray Sandbox request failed", outcome="unknown"
            ) from error
        if response.status_code == _SUCCESS[method]:
            return response
        status = response.status_code
        try:
            payload = _json(response)
        except BackendOperationError:
            payload = {}
        envelope = payload.get("error")
        envelope = envelope if isinstance(envelope, dict) else {}
        code = envelope.get("code")
        message = envelope.get("message") or f"Ray Sandbox HTTP {status}"
        if not envelope and (detail := _validation_detail(payload.get("detail"))):
            message = f"{message}: {detail}"[:500]
        error_type = {
            401: AuthenticationException,
            403: PermissionDeniedException,
            404: SandboxNotFoundException
            if code == "sandbox_not_found"
            else NotFoundException,
        }.get(status, BackendOperationError)
        raise error_type(message, status_code=status, code=code)

    def wait(
        self,
        sandbox_id: str,
        deadline: float,
        exec_id: str | None = None,
        *,
        schedule_deadline: float | None = None,
    ) -> dict[str, Any]:
        path = f"{_ROOT}/{sandbox_id}"
        pending: tuple[str, ...] = ("pending", "pulling", "starting")
        key, expected = "sandbox_id", sandbox_id
        if exec_id is not None:
            path += f"/execs/{exec_id}"
            pending = ("running",)
            key, expected = "exec_id", exec_id
        while True:
            # A long poll on an already placed actor can wait for image pull.
            # Observe placement first, then use the remaining creation budget.
            polling_deadline = (
                schedule_deadline if schedule_deadline is not None else deadline
            )
            left = _remaining(polling_deadline)
            wait = 0 if schedule_deadline is not None else min(left, 20)
            response = self.request(
                "GET", path, params={"wait_seconds": wait}, timeout=left
            )
            info = _json(response)
            if info.get(key) != expected:
                raise BackendOperationError("Ray returned an unexpected ID")
            remaining = _remaining(polling_deadline)
            status = info.get("status")
            if status not in pending:
                return info
            # Ray supplies an empty image for an unscheduled actor. A placed
            # host can still report pending while it checks resources.
            if (
                schedule_deadline is not None
                and status == "pending"
                and not info.get("image")
            ):
                time.sleep(min(remaining, 0.1))
            else:
                schedule_deadline = None

    def create(self, spec: SandboxSpec) -> _Session:
        body = _creation_request(spec)
        timeout = resolve_create_timeout(
            spec.schedule_timeout, spec.init_timeout, spec.create_timeout
        )
        start = time.monotonic()
        self._require_sandboxd(spec.schedule_timeout)
        # Even successful creates retire earlier queued rollbacks.
        pending = tuple(self._terminating)
        if pending:
            self._probe_termination(pending[next(self._next_probe) % len(pending)])
            if len(self._terminating) >= _MAX_PENDING_TERMINATIONS:
                raise BackendOperationError(
                    "Too many unconfirmed Ray deletions", outcome="not_started"
                )
        submit_timeout = _remaining(
            start + spec.schedule_timeout, outcome="not_started"
        )
        try:
            response = self.request("POST", _ROOT, json=body, timeout=submit_timeout)
            sandbox_id = _identifier(_json(response).get("sandbox_id"))
        except BackendOperationError as error:
            # A lost or malformed acknowledgement conveys no deletion rights.
            error.operation_id = body["client_token"]
            if _ambiguous_submission(error.status_code):
                error.outcome = "unknown"
            raise
        try:
            info = self.wait(
                sandbox_id,
                start + timeout,
                schedule_deadline=start + spec.schedule_timeout,
            )
            if info.get("status") != "running":
                raise BackendOperationError(
                    info.get("error") or "Ray sandbox failed to start"
                )
            session = _Session(self, sandbox_id, spec)
            self._sessions[sandbox_id] = session
            return session
        except BaseException as error:
            retain_failure_context(error, sandbox_id)
            try:
                stop = self._request_termination(
                    sandbox_id, timeout=_ACTOR_TIMEOUT_SECONDS
                )
                if not stop.confirmed:
                    self._probe_termination(sandbox_id)
            except BaseException as cleanup:
                retain_failure_context(error, sandbox_id, cleanup)
            raise

    def _probe_termination(self, sandbox_id: str) -> None:
        # A failed constructor leaves no handle to poll a queued rollback.
        try:
            self._describe(sandbox_id, timeout=0.25)
        except BackendOperationError:
            # Only an authoritative result in _describe releases the claim.
            pass

    def _confirm_termination(self, sandbox_id: str, stop: _Termination | None) -> None:
        if stop is not None:
            stop.confirmed = True
        if self._terminating.get(sandbox_id) is not stop:
            return
        # A by-ID deletion or a status lookup may finish before context exit.
        # Mark only the old handle. Ray can subsequently reuse this ID.
        session = self._sessions.pop(sandbox_id, None)
        if session is not None:
            session._terminated = True
        self._terminating.pop(sandbox_id, None)

    def _describe(self, sandbox_id: str, timeout: float) -> dict[str, Any]:
        path = f"{_ROOT}/{_identifier(sandbox_id)}"
        stop = self._terminating.get(sandbox_id)
        try:
            info = _json(self.request("GET", path, timeout=timeout))
        except SandboxNotFoundException:
            self._confirm_termination(sandbox_id, stop)
            raise
        if info.get("sandbox_id") != sandbox_id or not isinstance(
            info.get("status"), str
        ):
            raise BackendOperationError("Invalid Ray sandbox status")
        if info["status"] == "terminated":
            self._confirm_termination(sandbox_id, stop)
        return info

    def get_sandbox(self, sandbox_id: str) -> SandboxInfo:
        self._require_sandboxd(_ACTOR_TIMEOUT_SECONDS)
        info = self._describe(sandbox_id, _ACTOR_TIMEOUT_SECONDS)
        state = info["status"]
        state = {"pulling": "starting", "error": "failed", "terminated": "stopped"}.get(
            state, state
        )
        message = info.get("error")
        failure = {"message": message} if isinstance(message, str) and message else None
        return SandboxInfo(
            sandbox_id, state, None, None, info.get("image"), failure=failure
        )

    def delete_sandbox(self, sandbox_id: str) -> bool:
        self._require_sandboxd(_ACTOR_TIMEOUT_SECONDS)
        session = self._sessions.get(sandbox_id)
        # Ray's idempotent DELETE also reports terminated for unknown IDs.
        pending = self._terminating.get(sandbox_id)
        if pending is not None:
            deadline = time.monotonic() + _ACTOR_TIMEOUT_SECONDS
            return self._wait_termination(sandbox_id, pending, deadline)
        try:
            info = self._describe(sandbox_id, _ACTOR_TIMEOUT_SECONDS)
            if info["status"] == "terminated":
                return True
        except SandboxNotFoundException:
            return False
        except TimeoutException:
            # The caller explicitly requested deletion. A queued host may
            # outlive the preflight even though Ray can queue its termination.
            pass
        except BackendOperationError as error:
            # Ray can terminate an actor even when it cannot describe it.
            if (error.status_code, error.code) not in (
                (409, "unschedulable"),
                (503, "sandbox_unavailable"),
            ):
                raise
        deadline = time.monotonic() + _ACTOR_TIMEOUT_SECONDS
        stop = self._request_termination(
            sandbox_id, timeout=_remaining(deadline), session=session
        )
        self._wait_termination(sandbox_id, stop, deadline)
        return True

    def _request_termination(
        self, sandbox_id: str, *, timeout: float, session: _Session | None = None
    ) -> _Termination:
        # A second DELETE can kill the host while runtime.delete is in progress.
        # Claim the ID before dispatch so concurrent callers also only poll.
        claim = _Termination()
        stop = self._terminating.setdefault(sandbox_id, claim)
        if stop is not claim:
            return stop
        if session is not None and session._terminated:
            # Another caller completed the deletion during our preflight.
            stop.confirmed = True
            self._terminating.pop(sandbox_id, None)
            return stop
        try:
            response = self.request("DELETE", f"{_ROOT}/{sandbox_id}", timeout=timeout)
            info = _json(response)
            if info.get("sandbox_id") != sandbox_id or info.get("status") not in (
                "terminating",
                "terminated",
            ):
                raise BackendOperationError(
                    "Unexpected Ray deletion response", environment_id=sandbox_id
                )
        except BackendOperationError as error:
            error.environment_id = sandbox_id
            if _ambiguous_submission(error.status_code):
                error.outcome = "unknown"
            elif self._terminating.get(sandbox_id) is stop:
                self._terminating.pop(sandbox_id, None)
            raise
        if info["status"] == "terminated":
            self._confirm_termination(sandbox_id, stop)
        return stop

    def _wait_termination(
        self, sandbox_id: str, stop: _Termination, deadline: float
    ) -> bool:
        # A by-ID retry still reports False if the first lookup finds no actor.
        found = False
        while not stop.confirmed:
            try:
                info = self._describe(sandbox_id, _remaining(deadline))
            except SandboxNotFoundException:
                return found
            except BackendOperationError as error:
                error.environment_id = sandbox_id
                error.outcome = "unknown"
                raise
            found = True
            if info["status"] == "terminated":
                break
            time.sleep(min(0.25, _remaining(deadline)))
        return True


class _Pty:
    create = _unsupported


class _Session:
    pty = _Pty()
    fork_snapshot_id = entrypoint_exit_info = None
    pause = create_snapshot = fork = reload = wait_entrypoint = _unsupported
    update_network_policy = _unsupported

    def __init__(self, backend: _Backend, sandbox_id: str, spec: SandboxSpec) -> None:
        self.backend = backend
        self.id = sandbox_id
        self.cpu, self.memory = spec.cpu, spec.memory
        self.closed = False
        self._terminated = False
        self.commands = _Commands(self)
        self.files = _Files(self)

    def get_info(self) -> SandboxInfo:
        info = self.backend.get_sandbox(self.id)
        return replace(info, cpu=self.cpu, memory=self.memory)

    def is_running(self) -> bool:
        try:
            return self.get_info().state == "running"
        except SandboxNotFoundException:
            return False

    def close(self) -> None:
        self.closed = True

    def terminate(self, *, require_confirmation: bool = False) -> None:
        # Ray reports logical termination, without physical cleanup evidence.
        if require_confirmation:
            raise UnsupportedBackendFeatureError("Ray cannot confirm physical teardown")
        if self._terminated:
            return
        deadline = time.monotonic() + _ACTOR_TIMEOUT_SECONDS
        stop = self.backend._request_termination(
            self.id, timeout=_remaining(deadline), session=self
        )
        self.backend._wait_termination(self.id, stop, deadline)

    def rollback_creation(self) -> bool:
        self.terminate()
        return False


class _Driver:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def request(self, method: str, resource: str, **kwargs: Any) -> httpx.Response:
        if self.session.closed:
            raise RuntimeError("sandbox is closed")
        path = f"{_ROOT}/{self.session.id}/{resource}"
        return self.session.backend.request(method, path, **kwargs)


class _Commands(_Driver):
    start = wait = kill = send_stdin = list = connect = command_id = _unsupported

    def run(
        self, cmd: str, *, envs: Mapping[str, str] | None, cwd: str | None, timeout: int
    ) -> CommandResult:
        if timeout <= 0:
            raise ValueError("Ray command timeout must be positive")
        body = {
            "command": cmd,
            "shell": "/bin/sh",
            "env": dict(envs or {}),
            "cwd": cwd,
            "timeout_seconds": timeout,
        }
        exec_id = None
        try:
            started = self.request("POST", "execs", json=body)
            exec_id = _identifier(_json(started).get("exec_id"))
            deadline = time.monotonic() + timeout + _COMMAND_GRACE_SECONDS
            info = self.session.backend.wait(self.session.id, deadline, exec_id)
        except BackendOperationError as error:
            error.command_id = exec_id
            error.environment_id = self.session.id
            # Ray may have started the command even if its acknowledgement was lost.
            if exec_id is not None or _ambiguous_submission(error.status_code):
                error.outcome = "unknown"
            raise
        result = CommandResult(
            stdout=info.get("stdout") or "",
            stderr=info.get("stderr") or "",
            exit_code=info.get("exit_code"),
            status=info.get("status"),
            stdout_truncated=info.get("stdout_truncated"),
            stderr_truncated=info.get("stderr_truncated"),
        )
        if result.status == "timeout":
            raise TimeoutException(
                "Ray command timed out",
                environment_id=self.session.id,
                command_id=exec_id,
                command_result=result,
            )
        if result.status != "completed" or type(result.exit_code) is not int:
            raise BackendOperationError(
                info.get("error") or "Ray command failed", command_id=exec_id
            )
        return result


class _Files(_Driver):
    list = exists = remove = rename = make_dir = get_info = stream_file = _unsupported
    copy_from_local = copy_to_local = _unsupported

    def read(self, path: str, *, binary: bool) -> str | bytes:
        data = self.request("GET", "files", params={"path": path}).content
        return data if binary else data.decode()

    def write(self, path: str, data: str | bytes) -> EntryInfo:
        body = data.encode() if isinstance(data, str) else data
        self.request("PUT", "files", params={"path": path}, content=body)
        # Ray returns 204 without remote mode or modification time.
        return EntryInfo(PurePosixPath(path).name, path, "file", len(body), "", 0.0)


def create_backend(config: BackendConfig) -> Backend:
    return _Backend(config)
