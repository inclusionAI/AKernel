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

"""Native failure evidence survives the public SDK adapters."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from adx_environment import EnvironmentFailure, EnvironmentInfo
from adx_environment._transport import EnvironmentHTTPError
from adx_environment.commands import ResourceExhausted
from adx_environment.filesystem import Filesystem as NativeFilesystem

from akernel_sdk import BackendOperationError, RateLimitException, Sandbox
from akernel_sdk._addresses import Endpoint
from akernel_sdk._backends import adx
from akernel_sdk._backends.base import BackendConfig
from akernel_sdk.commands import Commands
from akernel_sdk.filesystem import Filesystem
from tests.unit.test_adx_backend import _spec


class FailureDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.backend = adx.AdxBackend(
            BackendConfig(
                api_endpoint=Endpoint("api.example", 443, "https", True),
                gateway_endpoint=Endpoint("api.example", 443, "https", True),
                token="test-token",
            )
        )

    def test_file_capacity_errors_preserve_details_and_terminal_guidance(self):
        for code, errno in (
            ("FILESYSTEM_NO_SPACE", 28),
            ("FILESYSTEM_QUOTA_EXCEEDED", 122),
        ):
            for operation in ("write", "mkdir"):
                with self.subTest(code=code, operation=operation):
                    details = {
                        "scope": "filesystem",
                        "operation": operation,
                        "errno": errno,
                    }
                    if errno == 28:
                        details.update(available_bytes=0, available_inodes=17)
                    payload = {
                        "error_code": code,
                        "error": "file operation rejected",
                        "retry": "never",
                        "outcome": "terminal",
                        "filesystem": details,
                    }

                    def reject(_http, request, payload=payload, **_kwargs):
                        return httpx.Response(507, json=payload, request=request)

                    client = adx.EnvironmentClient(connection=self.backend._connection)
                    self.addCleanup(client.close)
                    files = Filesystem(
                        adx._FilesystemDriver(NativeFilesystem(client, "env-test"))
                    )
                    with (
                        patch.object(
                            httpx.Client, "send", autospec=True, side_effect=reject
                        ) as send,
                        self.assertRaises(BackendOperationError) as caught,
                    ):
                        if operation == "write":
                            files.write("/data", b"payload")
                        else:
                            files.make_dir("/data")
                    error = caught.exception
                    self.assertEqual(send.call_count, 1)
                    self.assertEqual(error.filesystem, details)
                    self.assertEqual((error.code, error.status_code), (code, 507))
                    self.assertEqual(
                        (error.retry, error.outcome), ("never", "terminal")
                    )
                    self.assertEqual(error.environment_id, "env-test")
                    self.assertTrue(error.request_id)
                    self.assertIsInstance(error.__cause__, EnvironmentHTTPError)
                    wrapped = adx._convert_error("restore files", error)
                    self.assertEqual(wrapped.filesystem, details)
                    self.assertEqual(wrapped.request_id, error.request_id)

    def test_unstructured_errors_leave_new_context_absent(self):
        error = adx._convert_error("write file", OSError("no response"))
        self.assertIsNone(error.stage)
        self.assertIsNone(error.filesystem)
        self.assertIsNone(error.code)
        self.assertIsNone(error.outcome)

    def test_command_registry_rejection_keeps_identifiers_and_retry_guidance(self):
        response = EnvironmentHTTPError(
            429,
            {
                "error_code": "RESOURCE_EXHAUSTED",
                "retry": "after_backoff",
                "outcome": "not_started",
            },
            "registry full",
            operation_id="start-op",
        )
        native = ResourceExhausted(
            "registry full",
            response=response,
            request_id="start-request",
            environment_id="env-test",
            command_id="command-test",
        )
        commands = MagicMock()
        commands.run.side_effect = native
        with self.assertRaises(RateLimitException) as caught:
            Commands(adx._CommandsDriver(commands)).run("true")
        error = caught.exception
        self.assertIs(error.__cause__, native)
        for key in (
            "code",
            "status_code",
            "retry",
            "outcome",
            "request_id",
            "operation_id",
            "environment_id",
            "command_id",
        ):
            self.assertEqual(getattr(error, key), getattr(native, key), key)
        commands.run.assert_called_once()

    def test_instance_info_preserves_native_and_directory_failure(self):
        failure = {
            "reason": "RuntimeStopped",
            "exit_code": 9,
            "message": "runtime stopped",
        }
        values = (
            EnvironmentInfo(
                "env-test",
                "failed",
                1000,
                1024,
                None,
                failure=EnvironmentFailure(**failure),
            ),
            adx._directory_info(
                {"id": "env-test", "status": "failed", "failure": failure}
            ),
        )
        for value in values:
            with self.subTest(info_type=type(value).__name__):
                native = SimpleNamespace(
                    id="env-test", get_info=lambda value=value: value
                )
                session = adx._Session._cleanup_handle(
                    native,
                    self.backend._connection,
                    closed=False,
                    spec=_spec(),
                )
                sandbox = Sandbox.__new__(Sandbox)
                sandbox._session = session
                sandbox._closed = False
                sandbox._xpu = None
                sandbox._storage_mb = None
                info = sandbox.get_info()
                self.assertIsInstance(info.failure, dict)
                for key, expected in failure.items():
                    self.assertEqual(info.failure[key], expected)
                self.assertIsNone(info.failure.get("probe_failure"))

    def test_missing_failure_is_not_inferred_from_state_or_exit_code(self):
        info = adx._directory_info(
            {"id": "env-test", "status": "failed", "exit_code": 137}
        )
        self.assertIsNone(info.failure)
        native = adx.adx_environment.EnvironmentError(
            "runtime stopped",
            code="ENVIRONMENT_FAILED",
            retry="never",
            outcome="terminal",
            failure={"reason": "RuntimeStopped", "exit_code": 137},
        )
        public = adx._convert_error("invoke", native)
        self.assertEqual(public.failure, native.failure)
        self.assertEqual(public.code, "ENVIRONMENT_FAILED")
