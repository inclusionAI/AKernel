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

"""Public resource diagnostics retain backend evidence across API boundaries."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from adx_environment import ConnectionConfig, EnvironmentError
from adx_environment._transport import EnvironmentClient, EnvironmentHTTPError
from adx_environment.commands import ResourceExhausted
from adx_environment.filesystem import Filesystem as NativeFilesystem

import akernel_sdk as sdk
from akernel_sdk._addresses import Endpoint
from akernel_sdk._backends import adx
from akernel_sdk._backends.base import BackendConfig
from akernel_sdk.commands import Commands
from akernel_sdk.filesystem import Filesystem


class RuntimeDiagnosticsTest(unittest.TestCase):
    def test_terminal_oom_and_directory_report_same_failure(self):
        failure = {"reason": "OomKilled", "exit_code": 137, "message": "kernel OOM"}
        info = adx._directory_info({"id": "sb", "status": "failed", "failure": failure})
        native = EnvironmentError(
            "failed", code="ENVIRONMENT_OOM", outcome="terminal", failure=failure
        )
        error = adx._convert_error("command", native)
        self.assertIsInstance(error, sdk.SandboxOOMError)
        self.assertEqual(info.failure, error.failure)
        ordinary = adx._convert_error(
            "command", EnvironmentError("OOM? 137", code="OUTCOME_UNKNOWN")
        )
        self.assertNotIsInstance(ordinary, sdk.SandboxOOMError)

    def test_checked_result_preserves_signal_and_original_observation(self):
        value = SimpleNamespace(
            stdout="",
            stderr="killed",
            exit_code=-1,
            exit_signal=9,
            status="FAILED",
            error_code="PROCESS_FAILED",
            error_message="status",
        )
        result = adx._command_result(value)
        driver = Mock()
        driver.run.return_value = result
        with self.assertRaises(sdk.CommandExitException) as caught:
            Commands(driver).run("work", check=True)
        self.assertIs(caught.exception.command_result, result)
        self.assertEqual(result.exit_signal, 9)
        self.assertEqual(result.error_code, "PROCESS_FAILED")
        self.assertEqual(caught.exception.code, "COMMAND_EXITED")

    def test_command_capacity_retains_wire_evidence(self):
        body = {"error_code": "RESOURCE_EXHAUSTED", "error": "command registry is full"}
        wire = EnvironmentHTTPError(429, body, "full", request_id="request")
        native = ResourceExhausted("full", environment_id="sb", command_id="cmd")
        native.__cause__ = wire
        error = adx._convert_error("start command", native)
        self.assertIsInstance(error, sdk.RateLimitException)
        self.assertEqual(
            (error.code, error.status_code, error.command_id, error.request_id),
            ("RESOURCE_EXHAUSTED", 429, "cmd", "request"),
        )

    def test_filesystem_space_and_quota_carry_different_evidence(self):
        for code, number in (
            ("FILESYSTEM_NO_SPACE", 28),
            ("FILESYSTEM_QUOTA_EXCEEDED", 122),
        ):
            with self.subTest(code=code):
                details = {"errno": number, "operation": "write", "scope": "filesystem"}
                wire = EnvironmentHTTPError(
                    507, {"error_code": code, "filesystem": details}, "full"
                )
                error = adx._convert_error("write", wire)
                self.assertIsInstance(error, sdk.StorageExhaustedError)
                self.assertEqual((error.code, error.filesystem), (code, details))

    def test_status_list_and_connect_retain_authoritative_records(self):
        endpoint = Endpoint("api.example", 443, "https", True)
        backend = adx.AdxBackend(BackendConfig(endpoint, endpoint, "test"))
        for reason, code in (
            ("OomKilled", "ENVIRONMENT_OOM"),
            ("Exited", "ENVIRONMENT_FAILED"),
            ("RuntimeStopped", "ENVIRONMENT_FAILED"),
        ):
            failure = {
                "reason": reason,
                "exit_code": 137,
                "message": "terminated",
                "probe_failure": {"kind": "readiness", "message": "probe failed"},
            }
            row = {"id": "sb", "status": "failed", "failure": failure}

            def directory(_client, request, row=row, **_kwargs):
                return httpx.Response(200, request=request, json=[row])

            with (
                self.subTest(reason=reason),
                patch.object(sdk.Sandbox, "_backend", return_value=backend),
                patch.object(httpx.Client, "send", directory),
            ):
                self.assertEqual(sdk.Sandbox.get_info("sb").failure, failure)
                query = sdk.SandboxQuery(state=["failed"])
                self.assertEqual(
                    sdk.Sandbox.list(query=query).next_items()[0].failure, failure
                )
                with self.assertRaises(sdk.BackendOperationError) as caught:
                    sdk.Sandbox.connect("sb")
                e = caught.exception
                self.assertEqual(
                    (e.code, e.failure, e.environment_id, e.outcome),
                    (code, failure, "sb", "not_started"),
                )
                self.assertEqual(
                    isinstance(e, sdk.SandboxOOMError), reason == "OomKilled"
                )

    def test_transport_loss_and_local_errors_do_not_invent_remote_evidence(self):
        failures = Mock()
        request = httpx.Request(
            "POST", "http://host/upload", headers={"X-ADX-Request-ID": "req"}
        )
        failures.write.side_effect = httpx.ReadError(
            "connection reset", request=request
        )
        with self.assertRaises(sdk.BackendOperationError) as caught:
            adx._FilesystemDriver(failures, "sb").write("/remote", b"data")
        self.assertEqual(
            (caught.exception.environment_id, caught.exception.request_id),
            ("sb", "req"),
        )
        self.assertEqual(
            (
                caught.exception.code,
                caught.exception.outcome,
                caught.exception.filesystem,
            ),
            ("OUTCOME_UNKNOWN", "unknown", None),
        )
        self.assertNotIsInstance(
            adx._convert_error("connect", FileNotFoundError("ca.pem")),
            sdk.NotFoundException,
        )
        invalid = EnvironmentHTTPError(
            500, {"error_code": [], "filesystem": "invalid"}, "error"
        )
        error = adx._convert_error("write", invalid)
        self.assertIsNone(error.code)
        self.assertIsNone(error.filesystem)

    def test_resource_view_exposes_service_context_and_legacy_body(self):
        body = (
            '{"error":{"code":"UNAVAILABLE","retry":"after_backoff","requestId":"r"}}'
        )
        error = sdk.ResourceAPIError("unavailable", status=503, body=body)
        self.assertIsInstance(error, sdk.BackendOperationError)
        self.assertEqual(
            (error.status_code, error.code, error.retry, error.request_id),
            (503, "UNAVAILABLE", "after_backoff", "r"),
        )
        self.assertEqual((error.status, error.body, error.outcome), (503, body, None))

    def test_resumable_file_copy_uses_acknowledged_bytes_and_honors_quota(self):
        for quota in [True, False]:
            with self.subTest(quota=quota), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "file"
                source.write_bytes(b"abcDEF12")
                uploaded = bytearray()
                offsets = []

                def server(req, quota=quota, uploaded=uploaded, offsets=offsets):
                    if req.url.path.endswith("/status"):
                        return httpx.Response(200, json={"offset": len(uploaded)})
                    if req.url.path.endswith("/commit"):
                        return httpx.Response(200, json={"committed": True})
                    offset = int(req.url.params["offset"])
                    self.assertEqual(offset, len(uploaded))
                    offsets.append(offset)
                    if quota:
                        return httpx.Response(
                            507,
                            json={
                                "error": "quota",
                                "error_code": "FILESYSTEM_QUOTA_EXCEEDED",
                                "filesystem": {"errno": 122},
                                "retry": "never",
                                "outcome": "terminal",
                            },
                        )
                    if len(offsets) == 1:
                        uploaded.extend(req.content[:2])
                        raise httpx.ReadError("lost response", request=req)
                    uploaded.extend(req.content)
                    return httpx.Response(200, json={"offset": len(uploaded)})

                with (
                    httpx.Client(transport=httpx.MockTransport(server)) as http,
                    patch(
                        "adx_environment._transport.acquire_shared_http_client",
                        return_value=http,
                    ),
                ):
                    client = EnvironmentClient(
                        connection=ConnectionConfig(
                            server_address="host:8889", use_tls=False, token="test"
                        )
                    )
                    self.addCleanup(client.close)
                    client._resume_chunk_size = 3
                    client._resume_min_size = 1
                    files = Filesystem(
                        adx._FilesystemDriver(NativeFilesystem(client, "sb"), "sb")
                    )
                    if quota:
                        with self.assertRaises(sdk.StorageExhaustedError) as caught:
                            files.copy_from_local(str(source), "/dest")
                        self.assertEqual(
                            caught.exception.code, "FILESYSTEM_QUOTA_EXCEEDED"
                        )
                        self.assertEqual(offsets, [0])
                    else:
                        files.copy_from_local(str(source), "/dest")
                        self.assertEqual(bytes(uploaded), source.read_bytes())
                        self.assertEqual(offsets, [0, 2, 5])

    def _connect_failure(
        self, lookup_response: httpx.Response, *, resume_first: bool = False
    ) -> sdk.BackendOperationError:
        endpoint = Endpoint("api.example", 443, "https", True)
        backend = adx.AdxBackend(BackendConfig(endpoint, endpoint, "test"))
        directory = "/api/instances?instance_id=sb"
        steps = [("GET", directory, lookup_response)]
        if resume_first:
            steps[:0] = [
                (
                    "GET",
                    directory,
                    httpx.Response(200, json=[{"id": "sb", "status": "paused"}]),
                ),
                (
                    "POST",
                    "/api/environment/v1/environments/sb/resume",
                    httpx.Response(
                        200, json={"code": 200, "data": {"status": "running"}}
                    ),
                ),
            ]
        remaining = iter(steps)
        lookup_attempts = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal lookup_attempts
            # Transient directory reads now retry within their original budget.
            # Keep returning the same server failure after the initial sequence.
            method, path, reply = next(
                remaining, ("GET", directory, lookup_response)
            )
            self.assertEqual(
                (request.method, request.url.raw_path.decode()), (method, path)
            )
            if method == "GET":
                lookup_attempts += 1
            return reply

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            patch(
                "adx_environment._transport.acquire_shared_http_client",
                return_value=http,
            ),
            patch.object(sdk.Sandbox, "_backend", return_value=backend),
            patch.object(adx.time, "sleep"),
            self.assertRaises(sdk.BackendOperationError) as caught,
        ):
            sdk.Sandbox.connect("sb", timeout=4)
        self.assertIsNone(next(remaining, None))
        if lookup_response.status_code == 503:
            self.assertGreater(lookup_attempts, 1)
        return caught.exception

    @staticmethod
    def _unavailable_directory_response() -> httpx.Response:
        return httpx.Response(
            503,
            json={
                "error": {
                    "code": "UNAVAILABLE",
                    "message": "instance lookup temporarily unavailable",
                    "requestId": "lookup",
                    "environmentId": "sb",
                    "retry": "after_backoff",
                    "outcome": "not_started",
                }
            },
        )

    def test_connect_directory_503_before_resume_keeps_not_started(self):
        error = self._connect_failure(self._unavailable_directory_response())
        self.assertIsInstance(error, sdk.ServiceBusyException)
        self.assertEqual(
            (error.status_code, error.code, error.outcome),
            (503, "UNAVAILABLE", "not_started"),
        )

    def test_connect_directory_503_after_resume_reports_unknown(self):
        response = self._unavailable_directory_response()
        error = self._connect_failure(response, resume_first=True)
        self.assertIsInstance(error, sdk.ServiceBusyException)
        self.assertEqual(
            (
                error.status_code,
                error.code,
                error.request_id,
                error.environment_id,
                error.retry,
            ),
            (503, "UNAVAILABLE", "lookup", "sb", "after_backoff"),
        )
        cause = error.__cause__
        self.assertIsInstance(cause, EnvironmentHTTPError)
        self.assertEqual(cause.payload, response.json())
        self.assertEqual(error.outcome, "unknown")

    def test_connect_confirmed_failure_after_resume_stays_terminal(self):
        failure = {
            "reason": "RuntimeStopped",
            "exit_code": 137,
            "message": "runtime stopped",
        }
        response = httpx.Response(
            200, json=[{"id": "sb", "status": "failed", "failure": failure}]
        )
        error = self._connect_failure(response, resume_first=True)
        self.assertEqual(
            (error.code, error.outcome, error.failure),
            ("ENVIRONMENT_FAILED", "terminal", failure),
        )

    def test_connect_distinguishes_failed_state_after_its_own_resume(self):
        endpoint = Endpoint("api.example", 443, "https", True)
        backend = adx.AdxBackend(BackendConfig(endpoint, endpoint, "test"))
        for resume_first in (False, True):
            rows = ([{"status": "paused"}] if resume_first else []) + [
                {"status": "failed"}
            ]
            with (
                self.subTest(resume_first=resume_first),
                patch.object(sdk.Sandbox, "_backend", return_value=backend),
                patch.object(EnvironmentClient, "environment_info", side_effect=rows),
                patch.object(EnvironmentClient, "resume") as resume,
                patch.object(adx.time, "sleep"),
                self.assertRaises(sdk.BackendOperationError) as caught,
            ):
                sdk.Sandbox.connect("sb")
            self.assertEqual(resume.called, resume_first)
            self.assertEqual(caught.exception.code, "ENVIRONMENT_FAILED")
            self.assertIsNone(caught.exception.failure)
            self.assertEqual(
                caught.exception.outcome, "terminal" if resume_first else "not_started"
            )

    def test_connect_timeout_after_resume_preserves_uncertainty(self):
        endpoint = Endpoint("api.example", 443, "https", True)
        backend = adx.AdxBackend(BackendConfig(endpoint, endpoint, "test"))
        with (
            patch.object(sdk.Sandbox, "_backend", return_value=backend),
            patch.object(
                EnvironmentClient, "environment_info", return_value={"status": "paused"}
            ),
            patch.object(EnvironmentClient, "resume"),
            patch.object(adx.time, "monotonic", side_effect=[0.0, 0.1, 2.0]),
            self.assertRaises(sdk.TimeoutException) as caught,
        ):
            sdk.Sandbox.connect("sb", timeout=1)
        self.assertEqual(
            (caught.exception.code, caught.exception.outcome),
            ("CONNECT_TIMEOUT", "unknown"),
        )
