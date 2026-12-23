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

import concurrent.futures
import json
import os
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from adx_environment._transport import EnvironmentHTTPError
from adx_environment.commands import Commands as NativeCommands

from akernel_sdk import Access, Rule
from akernel_sdk._addresses import Endpoint
from akernel_sdk._backends import adx
from akernel_sdk._backends.base import BackendConfig, SandboxSpec
from akernel_sdk._backends.errors import BackendOperationError, TimeoutException
from akernel_sdk.types import HttpReverseTunnel, Mount, NetworkPolicy, S3Config


def _spec(**overrides):
    values = {
        "image": None,
        "rootfs": None,
        "runtime": "runsc",
        "cpu": 1000,
        "memory": 4096,
        "cpu_limit": 0,
        "mem_limit": 0,
        "idle_timeout": 300,
        "schedule_timeout": 30,
        "env": MappingProxyType({}),
        "name": None,
        "command_cwd": None,
        "port_forwardings": (),
        "mounts": (),
        "reverse_tunnel": None,
        "detached": False,
        "failover": False,
        "inherit_entrypoint": False,
        "node_id": None,
        "xpu": None,
        "storage_mb": None,
        "storage_limit_mb": 0,
        "network_policy": None,
        "extra_config": MappingProxyType({}),
    }
    values.update(overrides)
    return SandboxSpec(**values)


class AdxBackendTest(unittest.TestCase):
    def setUp(self):
        self.config = BackendConfig(
            api_endpoint=Endpoint("api.example", 443, "https", True),
            gateway_endpoint=Endpoint("gateway.example", 8443, "https", True),
            token="secret",
        )

    def test_temporary_deletion_requires_an_explicit_stop_response(self):
        session = adx._Session._cleanup_handle(
            MagicMock(id="default-ephemeral"),
            adx.AdxBackend(self.config)._connection,
            closed=True,
        )
        image = (
            f"registry.test/builds/{'c' * 32}/service-0@sha256:{'a' * 64}"
        )

        session.assignment_generation = 17
        for status, delta, confirmed in (
            (200, {}, True),
            (200, {"generation": True}, False),
            (200, {"generation": 18}, False),
            (200, {"resourcesHeld": True}, False),
            (200, {"state": "paused"}, False),
            (200, {"requestId": "other"}, False),
            (200, {"environmentId": "other"}, False),
            (200, None, False),
            (202, {}, False),
            (204, {}, False),
            (404, {}, False),
        ):

            def send(_client, request, _status=status, _delta=delta, **_kwargs):
                if request.method == "GET":
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "id": session.id,
                                "status": "paused",
                                "image": image,
                                "generation": 17,
                            }
                        ],
                        request=request,
                    )
                self.assertEqual(request.method, "POST")
                self.assertTrue(request.url.path.endswith("/default-ephemeral/stop"))
                self.assertEqual(json.loads(request.content), {"generation": 17})
                data = (
                    None
                    if _delta is None
                    else {
                        "environmentId": session.id,
                        "generation": 17,
                        "requestId": request.headers["X-Request-Id"],
                        "state": "deleted",
                        "resourcesHeld": False,
                        **_delta,
                    }
                )
                return httpx.Response(
                    _status, json={"code": _status, "data": data}, request=request
                )

            with (
                self.subTest(status=status, delta=delta),
                patch.object(httpx.Client, "send", autospec=True, side_effect=send),
            ):
                self.assertIs(session._confirm_sandbox_stop(image), confirmed)
                self.assertIs(session._confirm_sandbox_stop(None), confirmed)

    def test_managed_default_reserves_floor_through_native_request_encoding(self):
        key = "AKERNEL_RUNTIME_PROFILE_harbor-v1"
        requests = []

        def send(_client, request, **_kwargs):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"id": "node-a", "status": 0, "labels": {key: "8192"}},
                            {"id": "node-b", "status": 0, "labels": {key: "12288"}},
                        ]
                    },
                    request=request,
                )
            return httpx.Response(
                403, json={"message": "stop after encoding"}, request=request
            )

        with (
            patch.object(httpx.Client, "send", autospec=True, side_effect=send),
            self.assertRaises(BackendOperationError),
        ):
            adx.AdxBackend(self.config).create(
                _spec(
                    extra_config={"managedRuntimeProfile": "harbor-v1"},
                    node_id="node-a",
                )
            )
        self.assertEqual([r.method for r in requests], ["GET", "POST"])
        self.assertEqual(
            str(requests[0].url), "https://api.example/api/environment/v1/resources"
        )
        self.assertEqual(requests[0].headers["X-Auth"], "secret")
        body = json.loads(requests[1].content)
        self.assertEqual(body["storageMb"], 8192)
        self.assertEqual(
            body["scheduleAffinities"][0]["labelOps"],
            [
                {"type": 0, "labelKey": key, "labelValues": ["8192"]},
                {"type": 0, "labelKey": "NODE_ID", "labelValues": ["node-a"]},
            ],
        )

    def test_managed_undersized_budgets_or_missing_nodes_never_create(self):
        key = "AKERNEL_RUNTIME_PROFILE_harbor-v1"
        for overrides in (
            {"storage_mb": 4097},
            {"storage_limit_mb": 4096},
            {"node_id": "absent"},
        ):
            with self.subTest(overrides=overrides):
                requests = []

                def send(_client, request, _requests=requests, **_kwargs):
                    _requests.append(request)
                    return httpx.Response(
                        200,
                        json={
                            "items": [
                                {"id": "node-a", "status": 0, "labels": {key: "8192"}}
                            ]
                        },
                        request=request,
                    )

                with (
                    patch.object(httpx.Client, "send", autospec=True, side_effect=send),
                    self.assertRaises(ValueError),
                ):
                    adx.AdxBackend(self.config).create(
                        _spec(
                            extra_config={"managedRuntimeProfile": "harbor-v1"},
                            **overrides,
                        )
                    )
                self.assertEqual([r.method for r in requests], ["GET"])

    def test_managed_preflight_retains_authorization_errors(self):
        def deny(_client, request, **_kwargs):
            return httpx.Response(
                403,
                json={
                    "message": "denied",
                    "error": {
                        "code": "PERMISSION_DENIED",
                        "retry": "never",
                        "outcome": "not_started",
                        "requestId": "profile-test",
                    },
                },
                request=request,
            )

        with (
            patch.object(httpx.Client, "send", autospec=True, side_effect=deny),
            self.assertRaises(BackendOperationError) as raised,
        ):
            adx.AdxBackend(self.config).create(
                _spec(extra_config={"managedRuntimeProfile": "harbor-v1"})
            )
        self.assertEqual(raised.exception.code, "PERMISSION_DENIED")
        self.assertEqual(raised.exception.request_id, "profile-test")

    def test_concurrent_managed_creates_share_geometry_without_merging_specs(self):
        backend = adx.AdxBackend(self.config)
        barrier = threading.Barrier(16)
        calls = []
        key = "AKERNEL_RUNTIME_PROFILE_harbor-v1"

        def send(_client, request, **_kwargs):
            calls.append(request)
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "a", "status": 0, "labels": {key: "8192"}},
                        {"id": "b", "status": 0, "labels": {key: "12288"}},
                    ]
                },
                request=request,
            )

        def resolve(index):
            barrier.wait(timeout=5)
            return backend._managed_storage(
                _spec(
                    extra_config={"managedRuntimeProfile": "harbor-v1"},
                    node_id="a" if index % 2 == 0 else "b",
                )
            )[0].storage_mb

        with patch.object(httpx.Client, "send", autospec=True, side_effect=send):
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                result = list(pool.map(resolve, range(16)))
        self.assertEqual(result, [8192, 12288] * 8)
        self.assertEqual(len(calls), 1)

    def test_managed_probe_expires_and_does_not_serve_stale_authorization(self):
        backend = adx.AdxBackend(self.config)
        spec = _spec(extra_config={"managedRuntimeProfile": "harbor-v1"})
        key = "AKERNEL_RUNTIME_PROFILE_harbor-v1"
        clock = [0.0]
        replies = [8192, None, 16384]

        def send(_client, request, **_kwargs):
            floor = replies.pop(0)
            if floor is None:
                return httpx.Response(403, json={"message": "revoked"}, request=request)
            return httpx.Response(
                200,
                json={"items": [{"id": "a", "status": 0, "labels": {key: str(floor)}}]},
                request=request,
            )

        with (
            patch.object(httpx.Client, "send", autospec=True, side_effect=send),
            patch.object(adx.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            self.assertEqual(backend._managed_storage(spec)[0].storage_mb, 8192)
            clock[0] = 0.5
            self.assertEqual(backend._managed_storage(spec)[0].storage_mb, 8192)
            clock[0] = 1.0
            with self.assertRaises(BackendOperationError):
                backend._managed_storage(spec)
            self.assertEqual(backend._managed_storage(spec)[0].storage_mb, 16384)
        self.assertEqual(replies, [])

    def test_managed_probe_isolated_by_authenticated_backend(self):
        key = "AKERNEL_RUNTIME_PROFILE_harbor-v1"
        tokens = []

        def send(_client, request, **_kwargs):
            token = request.headers["X-Auth"]
            tokens.append(token)
            floor = 8192 if token == "secret" else 12288
            return httpx.Response(
                200,
                json={"items": [{"id": "a", "status": 0, "labels": {key: str(floor)}}]},
                request=request,
            )

        spec = _spec(extra_config={"managedRuntimeProfile": "harbor-v1"})
        with patch.object(httpx.Client, "send", autospec=True, side_effect=send):
            first = adx.AdxBackend(self.config)._managed_storage(spec)[0]
            second = adx.AdxBackend(
                replace(self.config, token="other")
            )._managed_storage(spec)[0]
        self.assertEqual((first.storage_mb, second.storage_mb), (8192, 12288))
        self.assertEqual(tokens, ["secret", "other"])

    def test_managed_probe_releases_followers_when_leader_is_interrupted(self):
        backend = adx.AdxBackend(self.config)
        entered = threading.Event()
        release = threading.Event()
        interruption = KeyboardInterrupt("cancel resource read")

        def send(_client, _request, **_kwargs):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            raise interruption

        with patch.object(httpx.Client, "send", autospec=True, side_effect=send):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                leader = pool.submit(backend._managed_resource_nodes)
                self.assertTrue(entered.wait(timeout=5))
                follower = pool.submit(backend._managed_resource_nodes)
                release.set()
                for result in [leader, follower]:
                    with self.assertRaises(KeyboardInterrupt):
                        result.result(timeout=5)
        self.assertIsNone(backend._managed_resource_pending)

    def test_managed_probe_drops_inherited_process_state_before_locking(self):
        backend = adx.AdxBackend(self.config)
        backend._managed_resource_pid = -1
        backend._managed_resource_lock.acquire()
        with patch.object(
            httpx.Client,
            "send",
            autospec=True,
            return_value=httpx.Response(
                200,
                json={"items": []},
                request=httpx.Request("GET", "https://api.example"),
            ),
        ):
            self.assertEqual(backend._managed_resource_nodes(), [])
        self.assertEqual(backend._managed_resource_pid, os.getpid())

    def _failed_create_calls(self, stage, ownership):
        calls = []

        def send(_client, request, **_kwargs):
            body = json.loads(request.content) if request.content else {}
            action = body.get("action")
            calls.append(action or request.method)
            if request.method == "DELETE":
                return httpx.Response(200, json={}, request=request)
            if action:
                if (stage == "cwd" and action == "file.make_dir") or stage == "route":
                    return httpx.Response(
                        403,
                        json={
                            "message": "initialization denied",
                            "error": {
                                "code": "PERMISSION_DENIED",
                                "retry": "never",
                                "outcome": "not_started",
                                "requestId": "test",
                            },
                        },
                        request=request,
                    )
                return httpx.Response(200, json={"processes": []}, request=request)
            payload = {"environmentId": "default-shared", "status": "running"}
            if ownership is not None:
                payload["newlyCreated"] = ownership
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="event: final\ndata: " + json.dumps(payload) + "\n\n",
                request=request,
            )

        tunnel = (
            HttpReverseTunnel(target="http://127.0.0.1:9000")
            if stage == "tunnel"
            else None
        )
        with (
            patch.object(httpx.Client, "send", autospec=True, side_effect=send),
            patch("adx_environment.tunnel_client.TunnelClient") as client,
        ):
            client.return_value.start.return_value = False
            with self.assertRaises(BackendOperationError):
                adx.AdxBackend(self.config).create(
                    _spec(
                        name="shared",
                        detached=True,
                        cpu=2000,
                        memory=4096,
                        command_cwd="/proc/akernel-review" if stage == "cwd" else None,
                        reverse_tunnel=tunnel,
                    )
                )
        return calls

    def test_failed_native_and_backend_initialization_respect_create_ownership(self):
        for stage in ("tunnel", "route", "cwd"):
            for ownership in (True, False, None, "true"):
                with self.subTest(stage=stage, ownership=ownership):
                    calls = self._failed_create_calls(stage, ownership)
                    self.assertEqual(
                        calls.count("DELETE"), int(ownership is True), calls
                    )

    def test_host_path_reaches_real_native_constructor_and_preserves_denial(self):
        mount = Mount(
            target="/apps/logs",
            host_path="/apps/logs",
            read_only=False,
            create_if_missing=True,
        )
        requests = []

        def deny(_client, request, **_kwargs):
            requests.append(request)
            return httpx.Response(
                403,
                json={
                    "code": 403,
                    "message": "host mount is not authorized",
                    "error": {
                        "code": "PERMISSION_DENIED",
                        "retry": "never",
                        "outcome": "not_started",
                        "requestId": "host-path-test",
                    },
                },
                request=request,
            )

        # Keep the pinned native constructor, Mount type check, request encoder
        # and HTTP error parser. Stop at HTTPX send: no cloud or filesystem call.
        with (
            patch.object(httpx.Client, "send", autospec=True, side_effect=deny),
            self.assertRaises(BackendOperationError) as raised,
        ):
            adx.AdxBackend(self.config).create(
                _spec(mounts=(mount,), node_id="node-logs")
            )
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "POST")
        self.assertTrue(requests[0].url.path.endswith("/environments"))
        body = json.loads(requests[0].content)
        self.assertEqual(body["mounts"], [mount.to_dict()])
        self.assertEqual(
            body["scheduleAffinities"][0]["labelOps"],
            [{"type": 0, "labelKey": "NODE_ID", "labelValues": ["node-logs"]}],
        )
        self.assertEqual(raised.exception.code, "PERMISSION_DENIED")
        self.assertEqual(raised.exception.retry, "never")
        self.assertEqual(raised.exception.outcome, "not_started")
        self.assertEqual(raised.exception.status_code, 403)
        self.assertIsInstance(raised.exception.__cause__, EnvironmentHTTPError)

    def test_create_converts_mixed_mount_sources_without_changing_permissions(self):
        native = MagicMock()
        native.newly_created = True
        native.id = "default-mounts"
        mounts = (
            Mount(target="/logs", host_path="/apps/logs", read_only=False),
            Mount(target="/inputs", host_path="/apps/inputs"),
            Mount(target="/tools", image_url="tools:v1"),
            Mount(
                target="/weights",
                type="erofs",
                s3_config=S3Config("https://s3.example", "data", "weights.img"),
            ),
        )
        with patch.object(adx, "_OwnedSandbox", return_value=native) as create:
            adx.AdxBackend(self.config).create(_spec(mounts=mounts))
        converted = create.call_args.kwargs["mounts"]
        for source, actual in zip(mounts, converted, strict=True):
            with self.subTest(target=source.target):
                self.assertIsInstance(actual, adx.adx_environment.Mount)
                self.assertEqual(actual.to_dict(), source.to_dict())

    def test_create_preserves_public_error_context_and_cause(self):
        error = EnvironmentHTTPError(
            504,
            {},
            "CPU cannot fit",
            code="DEADLINE_EXCEEDED",
            retry="never",
            outcome="not_started",
            request_id="create-test",
            operation_id="op-test",
            environment_id="default-test",
        )
        error.scheduling_failure = {"rejections": {"insufficient_cpu": 3}}
        with (
            patch.object(adx, "_OwnedSandbox", side_effect=error),
            self.assertRaises(BackendOperationError) as raised,
        ):
            adx.AdxBackend(self.config).create(_spec())
        public = raised.exception
        self.assertIs(public.__cause__, error)
        for field in (
            "code",
            "retry",
            "outcome",
            "request_id",
            "operation_id",
            "environment_id",
            "status_code",
            "scheduling_failure",
        ):
            self.assertEqual(getattr(public, field), getattr(error, field), field)

    def test_unknown_create_retains_same_operation_guidance(self):
        error = adx.adx_environment.EnvironmentError(
            "response lost",
            code="OUTCOME_UNKNOWN",
            retry="same_operation",
            outcome="unknown",
            request_id="create-unknown",
            environment_id="default-unknown",
        )
        with (
            patch.object(adx, "_OwnedSandbox", side_effect=error),
            self.assertRaises(BackendOperationError) as raised,
        ):
            adx.AdxBackend(self.config).create(_spec())
        self.assertEqual(raised.exception.retry, "same_operation")
        self.assertEqual(raised.exception.outcome, "unknown")
        self.assertIsNone(raised.exception.status_code)
        self.assertIsNone(raised.exception.scheduling_failure)

    def test_create_retains_first_native_failure_and_final_retry_guidance(self):
        first = EnvironmentHTTPError(
            503,
            {},
            "initial service failure",
            code="SERVICE_UNAVAILABLE",
            retry="same_operation",
            outcome="unknown",
            request_id="create-first",
        )
        final = EnvironmentHTTPError(
            504,
            {},
            "deadline expired during ownership lookup",
            code="DEADLINE_EXCEEDED",
            retry="same_operation",
            outcome="unknown",
            request_id="create-final",
            environment_id="default-pending",
        )
        final.first_error = first
        with (
            patch.object(adx, "_OwnedSandbox", side_effect=final),
            self.assertRaises(BackendOperationError) as raised,
        ):
            adx.AdxBackend(self.config).create(_spec())
        public = raised.exception
        self.assertIs(public.first_error, first)
        self.assertIs(public.__cause__, final)
        self.assertEqual(public.code, "DEADLINE_EXCEEDED")
        self.assertEqual(public.request_id, "create-final")
        self.assertEqual(public.environment_id, "default-pending")
        self.assertEqual(public.retry, "same_operation")
        self.assertEqual(public.outcome, "unknown")
        self.assertIs(adx._convert_error("cleanup", public).first_error, first)

    def test_unstructured_error_does_not_invent_execution_outcome(self):
        error = adx._convert_error("create sandbox", RuntimeError("local failure"))
        self.assertIsNone(error.code)
        self.assertIsNone(error.retry)
        self.assertIsNone(error.outcome)
        self.assertIsNone(error.request_id)
        self.assertIsNone(error.environment_id)
        self.assertIsNone(error.first_error)
        self.assertEqual(
            str(BackendOperationError("existing caller")), "existing caller"
        )

    def test_constructor_cwd_is_created_and_used_by_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory).resolve() / "workspace" / "nested"
            override = Path(directory).resolve() / "override"
            override.mkdir()
            missing = Path(directory).resolve() / "missing"
            native = MagicMock()
            native.newly_created = True
            native.id = "default-cwd"
            native.files.make_dir.side_effect = lambda path: Path(path).mkdir(
                parents=True, exist_ok=True
            )

            def invoke(_sandbox_id, _action, args, **_kwargs):
                try:
                    result = subprocess.run(
                        args["cmd"],
                        shell=True,
                        cwd=args["cwd"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    return {
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                        "exit_code": result.returncode,
                    }
                except FileNotFoundError as error:
                    return {"stdout": "", "stderr": str(error), "exit_code": -1}

            client = MagicMock()
            client.invoke.side_effect = invoke
            native.commands = NativeCommands(client, native.id, default_cwd=str(cwd))
            native.commands.list = MagicMock(return_value=[])
            with patch.object(adx, "_OwnedSandbox", return_value=native):
                session = adx.AdxBackend(self.config).create(
                    _spec(command_cwd=str(cwd))
                )
                for command_cwd, expected in ((None, cwd), (str(override), override)):
                    result = session.commands.run(
                        "pwd", envs=None, cwd=command_cwd, timeout=10
                    )
                    self.assertEqual(result.exit_code, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(expected))
                result = session.commands.run(
                    "pwd", envs=None, cwd=str(missing), timeout=10
                )
                self.assertEqual(result.exit_code, -1)
                self.assertIn("No such file or directory", result.stderr)
                self.assertFalse(missing.exists())
                session.close()
            native.files.make_dir.assert_called_once_with(str(cwd))

    def test_existing_constructor_cwd_is_accepted(self):
        native = MagicMock()
        native.newly_created = True
        native.files.make_dir.return_value = False
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            adx.AdxBackend(self.config).create(_spec(command_cwd="/workspace"))
        native.files.make_dir.assert_called_once_with("/workspace")
        native.close.assert_not_called()

    def test_omitted_constructor_cwd_does_not_create_a_directory(self):
        native = MagicMock()
        native.newly_created = True
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            adx.AdxBackend(self.config).create(_spec())
        native.files.make_dir.assert_not_called()

    def test_constructor_cwd_failure_rolls_back_detached_sandbox(self):
        native = MagicMock()
        native.newly_created = True
        native.id = "default-cwd"
        error = PermissionError("cannot create working directory")
        native.files.make_dir.side_effect = error
        with (
            patch.object(adx, "_OwnedSandbox", return_value=native),
            patch.object(adx.adx_environment.Environment, "delete") as delete,
            self.assertRaisesRegex(BackendOperationError, "cannot create") as raised,
        ):
            adx.AdxBackend(self.config).create(
                _spec(command_cwd="/workspace", detached=True)
            )
        self.assertIs(raised.exception.__cause__, error)
        native.close.assert_called_once_with()
        delete.assert_called_once_with(native.id, connection=unittest.mock.ANY)

    def test_constructor_cwd_failure_survives_rollback_failure(self):
        native = MagicMock()
        native.newly_created = True
        native.id = "default-cwd"
        error = FileExistsError("working directory is a file")
        native.files.make_dir.side_effect = error
        with (
            patch.object(adx, "_OwnedSandbox", return_value=native),
            patch.object(adx.adx_environment.Environment, "delete") as delete,
            self.assertLogs(adx.logger, level="WARNING"),
            self.assertRaisesRegex(BackendOperationError, "is a file") as raised,
        ):
            delete.side_effect = RuntimeError("delete unavailable")
            adx.AdxBackend(self.config).create(_spec(command_cwd="/workspace"))
        self.assertIs(raised.exception.__cause__, error)
        native.close.assert_called_once_with()
        delete.assert_called_once_with(native.id, connection=unittest.mock.ANY)

    def test_detached_pty_uses_the_backend_connection(self):
        backend = adx.AdxBackend(self.config)
        with patch.object(adx.adx_environment, "Pty") as pty_type:
            driver = backend.pty_for("default-worker")
        self.assertIs(driver, pty_type.return_value)
        pty_type.assert_called_once()
        args, kwargs = pty_type.call_args
        self.assertEqual(args, ("default-worker",))
        connection = kwargs["connection"]
        self.assertEqual(connection.server_address, "api.example:443")
        self.assertTrue(connection.use_tls)
        self.assertIsNone(connection.gateway_address)

    def test_foreground_command_timeout_is_an_operation_error(self):
        native = MagicMock()
        native.newly_created = True
        native.run.return_value = SimpleNamespace(
            stdout="", stderr="Command timed out after 1 seconds", exit_code=-1
        )
        driver = adx._CommandsDriver(native)

        with self.assertRaisesRegex(BackendOperationError, "timed out"):
            driver.run("sleep 3", envs=None, cwd=None, timeout=1)

        ordinary_failure = SimpleNamespace(
            stdout="", stderr="application failed", exit_code=7
        )
        native.run.return_value = ordinary_failure
        self.assertEqual(
            driver.run("exit 7", envs=None, cwd=None, timeout=1).exit_code,
            7,
        )

        native.run.return_value = SimpleNamespace(
            stdout="",
            stderr="Command timed out after 1 seconds",
            exit_code=None,
            status=adx.adx_environment.CommandStatus.TIMED_OUT,
            error_code=None,
            error_message=None,
        )
        with self.assertRaisesRegex(BackendOperationError, "timed out"):
            driver.run("sleep 3", envs=None, cwd=None, timeout=1)

    def test_wait_preserves_running_result_and_error_metadata(self):
        native = MagicMock()
        native.newly_created = True
        handle = native.run.return_value
        handle.pid = 12
        driver = adx._CommandsDriver(native)
        driver.start("sleep 3", envs=None, cwd=None, stdin=False)
        handle.wait.return_value = SimpleNamespace(
            stdout="partial",
            stderr="",
            exit_code=None,
            status=adx.adx_environment.CommandStatus.RUNNING,
            error_code="WAIT_TIMEOUT",
            error_message="process remains running",
        )
        result = driver.wait(12, timeout=0.1)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.stdout, "partial")
        self.assertEqual(result.status, "RUNNING")
        self.assertEqual(result.error_code, "WAIT_TIMEOUT")
        self.assertEqual(result.error_message, "process remains running")
        handle.wait.return_value = SimpleNamespace(
            stdout="finished", stderr="", exit_code=0
        )
        self.assertEqual(driver.wait(12, timeout=10).exit_code, 0)

    def test_foreground_timeout_retains_partial_output_without_using_it_as_reason(self):
        native = MagicMock()
        native.run.return_value = SimpleNamespace(
            stdout="partial stdout",
            stderr="ordinary build progress, no diagnostic",
            exit_code=None,
            status=adx.adx_environment.CommandStatus.TIMED_OUT,
            error_code="COMMAND_TIMEOUT",
            error_message=None,
        )
        driver = adx._CommandsDriver(native)
        with self.assertRaisesRegex(
            TimeoutException, "timed out after 600 seconds"
        ) as caught:
            driver.run("native build", envs=None, cwd=None, timeout=600)
        error = caught.exception
        self.assertEqual(error.code, "COMMAND_TIMEOUT")
        self.assertIsNone(error.retry)
        self.assertIsNone(error.outcome)
        self.assertNotIn("ordinary build progress", str(error))
        self.assertIsNotNone(error.command_result)
        self.assertEqual(error.command_result.stdout, "partial stdout")
        self.assertEqual(
            error.command_result.stderr, "ordinary build progress, no diagnostic"
        )
        self.assertIsNone(error.command_result.exit_code)

    def test_foreground_wait_timeout_is_not_reported_as_a_terminal_exit(self):
        native = MagicMock()
        native.run.return_value = SimpleNamespace(
            stdout="partial",
            stderr="progress",
            exit_code=None,
            status=adx.adx_environment.CommandStatus.RUNNING,
            error_code="WAIT_TIMEOUT",
            error_message="observation expired",
        )
        driver = adx._CommandsDriver(native)
        with self.assertRaises(TimeoutException) as caught:
            driver.run("native build", envs=None, cwd=None, timeout=600)
        self.assertEqual(caught.exception.code, "WAIT_TIMEOUT")
        self.assertIsNone(caught.exception.outcome)
        self.assertIsNotNone(caught.exception.command_result)
        self.assertEqual(caught.exception.command_result.status, "RUNNING")

    def test_reload_waits_for_new_data_route_without_repeating_reload(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            session = backend.create(_spec())
        native.commands.list.reset_mock()
        native.commands.list.side_effect = [
            EnvironmentHTTPError(409, {}, "stale route"),
            [],
        ]
        native.reload.return_value = True
        self.assertTrue(session.reload())
        native.reload.assert_called_once_with()
        self.assertEqual(native.commands.list.call_count, 2)

    def test_reload_route_conflict_wait_is_bounded(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            session = backend.create(_spec())
        native.commands.list.reset_mock()
        native.commands.list.side_effect = EnvironmentHTTPError(409, {}, "stale route")
        native.reload.return_value = True
        with patch.object(adx.time, "monotonic", side_effect=[0, 10]):
            self.assertFalse(session.reload())
        native.reload.assert_called_once_with()
        native.commands.list.assert_called_once_with()

    def test_reload_does_not_retry_terminal_route_errors(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            session = backend.create(_spec())
        native.commands.list.reset_mock()
        native.commands.list.side_effect = EnvironmentHTTPError(403, {}, "forbidden")
        native.reload.return_value = True
        self.assertFalse(session.reload())
        native.reload.assert_called_once_with()
        native.commands.list.assert_called_once_with()

    def test_create_waits_for_transient_route_503(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        exhausted = adx.adx_environment.EnvironmentError(
            "direct invoke outcome unknown"
        )
        exhausted.__cause__ = EnvironmentHTTPError(
            503, {}, "route absent from synchronized cache"
        )
        native.commands.list.side_effect = [
            exhausted,
            [],
        ]
        with (
            patch.object(adx, "_OwnedSandbox", return_value=native) as create,
            patch.object(adx.time, "sleep") as sleep,
            patch.object(adx.adx_environment.Environment, "delete"),
        ):
            session = backend.create(_spec())
        self.assertEqual(session.id, "default-worker")
        create.assert_called_once()
        self.assertEqual(native.commands.list.call_count, 2)
        sleep.assert_called_once()
        native.close.assert_not_called()

    def test_create_route_retries_back_off_and_cap_at_one_second(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        native.commands.list.side_effect = [
            EnvironmentHTTPError(503, {}, "route pending") for _ in range(6)
        ] + [[]]
        with (
            patch.object(adx, "_OwnedSandbox", return_value=native) as create,
            patch.object(adx.time, "sleep") as sleep,
        ):
            session = backend.create(_spec())

        self.assertEqual(session.id, "default-worker")
        create.assert_called_once()
        self.assertEqual(native.commands.list.call_count, 7)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [0.1, 0.2, 0.4, 0.8, 1.0, 1.0],
        )

    def test_create_route_backoff_stops_at_existing_deadline(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        native.commands.list.side_effect = EnvironmentHTTPError(
            503, {}, "route pending"
        )
        clock = [0.0]
        sleeps = []

        def advance(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        with (
            patch.object(adx, "_OwnedSandbox", return_value=native) as create,
            patch.object(adx.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(adx.time, "sleep", side_effect=advance),
            patch.object(adx.adx_environment.Environment, "delete"),
        ):
            with self.assertRaises(BackendOperationError):
                backend.create(_spec())

        create.assert_called_once()
        self.assertAlmostEqual(sum(sleeps), 10.0)
        self.assertLessEqual(max(sleeps), 1.0)
        native.close.assert_called_once()

    def test_create_does_not_retry_terminal_route_error(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock(id="default-worker")
        native.commands.list.side_effect = EnvironmentHTTPError(403, {}, "forbidden")
        with (
            patch.object(adx, "_OwnedSandbox", return_value=native),
            patch.object(adx.time, "sleep") as sleep,
            patch.object(adx.adx_environment.Environment, "delete"),
        ):
            with self.assertRaises(BackendOperationError):
                backend.create(_spec())
        sleep.assert_not_called()
        native.commands.list.assert_called_once()
        native.close.assert_called_once()

    def test_connection_is_explicit_and_does_not_mutate_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            backend = adx.AdxBackend(self.config)

        connection = backend._connection
        self.assertEqual(connection.server_address, "api.example:443")
        self.assertEqual(connection.gateway_address, "gateway.example:8443")
        self.assertEqual(connection.token, "secret")
        self.assertTrue(connection.use_tls)
        self.assertTrue(connection.gateway_use_tls)
        self.assertNotIn("ADX_SERVER_ADDRESS", os.environ)
        self.assertNotIn("ADX_TOKEN", os.environ)

    def test_inline_access_requires_a_capable_client_and_maps_http_rules(self):
        backend = adx.AdxBackend(self.config)
        spec = _spec(
            access=Access(
                rules=[
                    Rule.http(
                        "api.test", port=8080, method="POST",
                        set_request_headers={"X-Probe": "replaced"},
                    ),
                    Rule.http("docs.test", path_exact="/guide"),
                ]
            )
        )
        with (
            patch.object(adx.adx_environment, "Access", None, create=True),
            patch.object(adx, "_OwnedSandbox") as create,
        ):
            with self.assertRaisesRegex(adx.UnsupportedBackendFeatureError, "rc23"):
                backend.create(spec)
            create.assert_not_called()
        with (
            patch.object(adx.adx_environment, "Access", create=True) as access,
            patch.object(adx.adx_environment, "Rule", create=True) as rule,
            patch.object(adx, "_OwnedSandbox") as create,
        ):
            backend.create(spec)
            self.assertIs(create.call_args.kwargs["access"], access.return_value)
            self.assertEqual(len(access.call_args.kwargs["rules"]), 2)
            rule.http.assert_any_call(
                "api.test", port=8080, method="POST", path_exact=None,
                set_request_headers={"X-Probe": "replaced"},
            )
            rule.http.assert_any_call(
                "docs.test", port=80, method=None, path_exact="/guide",
                set_request_headers={},
            )

    def test_dind_reserves_docker_storage_once_on_create(self):
        backend = adx.AdxBackend(self.config)
        extra = {"dind": True, "dockerStorageMB": 49152, "enableKVM": False}
        for root, limit, request, hard in (
            (8192, 0, 57344, 57344),
            (4096, 8192, 53248, 57344),
            (None, 8192, 57344, 57344),
        ):
            spec = _spec(storage_mb=root, storage_limit_mb=limit, extra_config=extra)
            with (
                self.subTest(root=root, limit=limit),
                patch.object(adx, "_OwnedSandbox") as sandbox,
            ):
                sandbox.return_value.newly_created = True
                backend.create(spec)
                kwargs = sandbox.call_args.kwargs
                self.assertEqual(kwargs["storage_mb"], request)
                self.assertEqual(kwargs["storage_limit_mb"], hard)
                self.assertEqual(kwargs["extra_config"], extra)
                self.assertEqual(spec.storage_mb, root)
                self.assertEqual(spec.storage_limit_mb, limit)

    def test_dind_requires_runsc_before_creation(self):
        backend = adx.AdxBackend(self.config)
        spec = _spec(
            runtime="kata",
            storage_mb=8192,
            extra_config={"dind": True, "dockerStorageMB": 1024},
        )
        with patch.object(adx, "_OwnedSandbox") as sandbox:
            with self.assertRaisesRegex(ValueError, "runsc"):
                backend.create(spec)
            sandbox.assert_not_called()

    def test_dind_rejects_invalid_disk_sizes_before_creation(self):
        backend = adx.AdxBackend(self.config)
        extra = {"dind": True, "dockerStorageMB": 1024}
        cases = [
            _spec(extra_config=extra),
            _spec(storage_mb=8192, extra_config={"dind": True}),
            _spec(storage_mb=8192, extra_config={"dockerStorageMB": 1024}),
            *(
                _spec(storage_mb=8192, extra_config={**extra, "dockerStorageMB": size})
                for size in (0, -1, True, 1.5, "1024", 1 << 33)
            ),
        ]
        with patch.object(adx, "_OwnedSandbox") as sandbox:
            for spec in cases:
                with self.subTest(spec=spec), self.assertRaises(ValueError):
                    backend.create(spec)
            sandbox.assert_not_called()

    def test_create_maps_the_complete_akernel_spec(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock()
        native.newly_created = True
        native.id = "default-worker"
        native.commands = MagicMock()
        native.files = MagicMock()
        rootfs = S3Config("https://s3.example", "rootfs", "rootfs.img")
        mount = Mount(target="/tools", image_url="tools:v1")
        tunnel = HttpReverseTunnel("https://service.example")
        network = NetworkPolicy.deny_dns("github.com")

        with patch.object(adx, "_OwnedSandbox", return_value=native) as sandbox:
            session = backend.create(
                _spec(
                    rootfs=rootfs,
                    runtime="firecracker",
                    cpu=2000,
                    memory=8192,
                    cpu_limit=2500,
                    mem_limit=9216,
                    idle_timeout=600,
                    schedule_timeout=45,
                    env=MappingProxyType({"USER_VALUE": "preserved"}),
                    name="worker",
                    command_cwd="/workspace",
                    port_forwardings=(8080,),
                    mounts=(mount,),
                    reverse_tunnel=tunnel,
                    detached=True,
                    failover=True,
                    node_id="node-1",
                    xpu="gpu:A100:1",
                    storage_mb=10240,
                    storage_limit_mb=12288,
                    network_policy=network,
                    extra_config=MappingProxyType({"featureFlag": True}),
                )
            )

        kwargs = sandbox.call_args.kwargs
        self.assertNotIn("access", kwargs)
        self.assertIsInstance(kwargs["rootfs"], adx.adx_environment.S3Config)
        self.assertEqual(kwargs["runtime"], "firecracker")
        self.assertEqual(kwargs["cpu"], 2000)
        self.assertEqual(kwargs["memory"], 8192)
        self.assertEqual(kwargs["cpu_limit"], 2500)
        self.assertEqual(kwargs["mem_limit"], 9216)
        self.assertEqual(kwargs["idle_timeout"], 600)
        self.assertEqual(kwargs["schedule_timeout"], 45)
        self.assertEqual(kwargs["create_timeout"], 105)
        self.assertEqual(kwargs["env"], {"USER_VALUE": "preserved"})
        self.assertEqual(kwargs["name"], "worker")
        self.assertEqual(kwargs["cwd"], "/workspace")
        self.assertEqual(kwargs["port_forwardings"], [8080])
        self.assertEqual(kwargs["upstream"], "https://service.example")
        self.assertEqual(kwargs["proxy_port"], tunnel.listen_port)
        self.assertEqual(kwargs["node_id"], "node-1")
        self.assertEqual(kwargs["xpu"], "gpu:A100:1")
        self.assertEqual(kwargs["storage_mb"], 10240)
        self.assertEqual(kwargs["storage_limit_mb"], 12288)
        self.assertEqual(kwargs["extra_config"], {"featureFlag": True})
        self.assertTrue(kwargs["failover"])
        self.assertEqual(kwargs["data_plane_security"].tunnel_mode, "tls")
        self.assertEqual(kwargs["data_plane_security"].port_forward_mode, "tls")
        self.assertIs(kwargs["connection"], backend._connection)
        self.assertIsInstance(kwargs["mounts"][0], adx.adx_environment.Mount)
        self.assertIsInstance(kwargs["network"], adx.adx_environment.NetworkPolicy)
        self.assertEqual(session.id, "default-worker")
        native.commands.list.assert_called_once_with()

    def test_session_pty_uses_the_authenticated_tls_entrypoint(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock()
        native.newly_created = True
        native.id = "default-worker"
        native.commands = MagicMock()
        native.files = MagicMock()

        with (
            patch.object(adx, "_OwnedSandbox", return_value=native),
            patch.object(adx.adx_environment, "Pty") as pty,
        ):
            session = backend.create(_spec())

        connection = pty.call_args.kwargs["connection"]
        self.assertEqual(pty.call_args.args, ("default-worker",))
        self.assertEqual(connection.server_address, "api.example:443")
        self.assertIsNone(connection.gateway_address)
        self.assertTrue(connection.use_tls)
        self.assertIs(session.pty, pty.return_value)

    def test_session_uses_stable_id_delete_with_the_same_connection(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock()
        native.newly_created = True
        native.id = "default-worker"
        native.commands = MagicMock()
        native.files = MagicMock()
        with (
            patch.object(adx, "_OwnedSandbox", return_value=native),
            patch.object(adx.adx_environment.Environment, "delete") as delete,
        ):
            session = backend.create(_spec())
            session.terminate()

        native.close.assert_called_once_with()
        delete.assert_called_once_with(
            "default-worker",
            connection=backend._connection,
        )

    def test_get_info_keeps_akernel_resource_extensions(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock()
        native.newly_created = True
        native.id = "default-worker"
        native.commands = MagicMock()
        native.files = MagicMock()
        native.get_info.return_value = SimpleNamespace(
            id="default-worker",
            state="running",
            cpu=2000,
            memory=8192,
            image="worker:v1",
        )
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            session = backend.create(_spec(xpu="gpu:A100:1", storage_mb=10240))

        info = session.get_info()
        self.assertEqual(info.xpu, "gpu:A100:1")
        self.assertEqual(info.storage_mb, 10240)

    def test_get_info_normalizes_an_empty_backend_image(self):
        backend = adx.AdxBackend(self.config)
        native = MagicMock()
        native.newly_created = True
        native.id = "default-worker"
        native.commands = MagicMock()
        native.files = MagicMock()
        native.get_info.return_value = SimpleNamespace(
            id="default-worker",
            state="running",
            cpu=1000,
            memory=4096,
            image="",
        )
        with patch.object(adx, "_OwnedSandbox", return_value=native):
            session = backend.create(_spec())

        self.assertIsNone(session.get_info().image)

    def test_delete_named_uses_default_namespace_and_explicit_connection(self):
        backend = adx.AdxBackend(self.config)
        with patch.object(adx.adx_environment.Environment, "delete") as delete:
            backend.delete_named("worker")

        delete.assert_called_once_with(
            "default-worker",
            connection=backend._connection,
        )


if __name__ == "__main__":
    unittest.main()
