import io
import json
import os
import shlex
import signal
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import runner
from adx_environment import ConnectionConfig
from adx_environment._transport import EnvironmentClient
from adx_environment.commands import CommandHandle as AdxCommandHandle
from akernel_sdk import (
    BackendOperationError,
    CommandExitException,
    CommandResult,
    SandboxNotFoundException,
    TimeoutException,
)
from akernel_sdk._backends.adx import _CommandsDriver, _convert_error
from akernel_sdk.commands import Commands
from httpx import (
    Client,
    MockTransport,
    ReadError,
    ReadTimeout,
    Request,
    Response,
    TransportError,
)

DIND_IMAGE = "registry.example/guest/dind@sha256:" + "1" * 64
IMAGE = "registry.example/workloads/test@sha256:" + "2" * 64
IMAGES = {"workload:ci": IMAGE}
COMMAND = ["docker", "run", "--rm", "workload:ci", "two words"]
SANDBOX_ID = "runner-test-sandbox"


class RunnerTest(unittest.TestCase):
    def setUp(self):
        patcher = ExitStack()
        self.addCleanup(patcher.close)
        patcher.enter_context(
            patch.dict(os.environ, {"AKERNEL_DIND_IMAGE": DIND_IMAGE})
        )
        self.prepare = patcher.enter_context(
            patch.object(runner, "prepare_docker_images")
        )
        self.runtime = patcher.enter_context(patch.object(runner, "DockerRuntime"))
        self.runtime.return_value.sandbox_options.return_value = {"mounts": ["mount"]}
        self.sandbox = patcher.enter_context(patch.object(runner, "Sandbox"))
        self.guest = self.sandbox.return_value
        self.guest.id = SANDBOX_ID
        self.handle = self.guest.commands.run.return_value
        self.stdout = patcher.enter_context(redirect_stdout(io.StringIO()))
        self.stderr = patcher.enter_context(redirect_stderr(io.StringIO()))

    def run_task(self, images: str | None = None) -> int:
        return runner.main(["--images", images or json.dumps(IMAGES), "--", *COMMAND])

    def test_preinstalled_bridge_and_fresh_sandbox(self):
        self.handle.wait.return_value = CommandResult("result\n", "", 0)
        self.assertEqual(self.run_task(), 0)
        self.assertEqual(self.stdout.getvalue(), "result\n")
        self.assertEqual(self.prepare.call_args.args, (IMAGES,))
        prepare_options = self.prepare.call_args.kwargs
        self.assertEqual(
            prepare_options["bridge_binary"],
            Path("/usr/local/bin/akernel-image-bridge"),
        )
        self.assertFalse(Path(prepare_options["output_dir"]).exists())
        self.runtime.assert_called_once_with(images=self.prepare.return_value)
        self.runtime.return_value.sandbox_options.assert_called_once_with(runtime="runsc")
        self.sandbox.assert_called_once_with(
            image=DIND_IMAGE, storage_mb=4096, mounts=["mount"]
        )
        self.runtime.return_value.start.assert_called_once_with(self.guest)
        self.guest.commands.run.assert_called_once_with(
            shlex.join(COMMAND), background=True
        )
        self.handle.wait.assert_called_once_with(timeout=60, check=True)
        self.guest.kill.assert_called_once_with()

    def test_strict_profile_selects_runtime_without_declaring_images(self):
        self.handle.wait.return_value = CommandResult("result", "", 0)
        with patch.dict(os.environ, {"AKERNEL_DIND_IMAGE": ""}):
            status = runner.main(["--managed-profile", "strict-tools", "--", *COMMAND])
        self.assertEqual(status, 0)
        self.prepare.assert_not_called()
        self.runtime.assert_called_once_with(profile="strict-tools", strict_images=True)
        self.sandbox.assert_called_once_with(mounts=["mount"])

    def test_duplicate_docker_name_is_rejected_before_preparation(self):
        other = "registry.example/workloads/test@sha256:" + "3" * 64
        duplicates = f'{{"workload:ci":"{IMAGE}","workload:ci":"{other}"}}'
        with self.assertRaises(SystemExit) as error:
            self.run_task(duplicates)
        self.assertEqual(error.exception.code, 2)
        self.assertIn("each Docker name must be unique", self.stderr.getvalue())
        self.prepare.assert_not_called()
        self.sandbox.assert_not_called()

    def test_workload_failure_survives_cleanup_failure(self):
        failure = CommandExitException("workload output\n", "workload error\n", 17)
        self.handle.wait.side_effect = failure
        self.guest.kill.side_effect = RuntimeError("delete failed")
        with self.assertLogs("runner", level="WARNING") as logs:
            self.assertEqual(self.run_task(), 17)
        self.guest.kill.assert_called_once_with()
        self.assertIn(SANDBOX_ID, logs.output[0])
        self.assertIn("delete failed", logs.output[0])
        self.assertEqual(self.stdout.getvalue(), failure.stdout)
        self.assertEqual(self.stderr.getvalue(), failure.stderr)

    def test_signal_termination_is_distinct_from_normal_exit_255(self):
        for exit_signal, exit_code, expected in (
            (signal.SIGKILL, -1, 137),
            (signal.SIGTERM, -1, 143),
            (None, 255, 255),
        ):
            with self.subTest(exit_signal=exit_signal, exit_code=exit_code):
                result = CommandResult("", "", exit_code, exit_signal=exit_signal)
                self.handle.wait.side_effect = CommandExitException(
                    result.stdout, result.stderr, exit_code, command_result=result
                )
                self.assertEqual(self.run_task(), expected)

    def assert_cleanup_error_after_success(self, cleanup_error: Exception):
        self.handle.wait.return_value = CommandResult("workload output\n", "", 0)
        self.guest.kill.side_effect = cleanup_error
        with self.assertLogs("runner", level="WARNING") as logs:
            self.assertEqual(self.run_task(), 1)
        self.guest.kill.assert_called_once_with()
        self.assertEqual(self.stdout.getvalue(), "workload output\n")
        self.assertIn(SANDBOX_ID, logs.output[0])
        self.assertIn(str(cleanup_error), logs.output[0])
        self.assertNotIn("Workload wait", self.stderr.getvalue())

    def test_cleanup_failure_after_success_returns_one(self):
        self.assert_cleanup_error_after_success(RuntimeError("delete failed"))

    def test_cleanup_transport_timeout_after_success_returns_one(self):
        cleanup_error = _convert_error(
            "terminate sandbox", ReadTimeout("delete reply timed out")
        )
        self.assertIsInstance(cleanup_error, TimeoutException)
        self.assert_cleanup_error_after_success(cleanup_error)

    def test_command_submission_timeout_is_not_a_wait_deadline(self):
        timeout = TimeoutException("command submission timed out")
        self.guest.commands.run.side_effect = timeout
        with self.assertRaises(TimeoutException) as error:
            self.run_task()
        self.assertIs(error.exception, timeout)
        self.handle.wait.assert_not_called()
        self.guest.kill.assert_called_once_with()

    def test_retries_after_three_adx_status_read_timeouts(self):
        self.assert_recovers_after_adx_read_failures(ReadTimeout)

    def test_retries_after_three_adx_status_read_errors(self):
        self.assert_recovers_after_adx_read_failures(ReadError)

    def assert_recovers_after_adx_read_failures(self, error_type: type[TransportError]):
        transport = MagicMock(_connection=object())
        attempts = []

        def invoke(_environment, action, arguments, **_options):
            attempts.append(action)
            self.assertEqual(arguments["command_id"], "runner-command")
            if action == "process.kill":
                return {"killed": True}
            if attempts.count("process.get") <= 3:
                raise error_type("status reply lost")
            return {
                "command_id": "runner-command",
                "status": "SUCCEEDED",
                "exit_code": 0,
                "pid": 42,
                "stdout": "completed workload\n",
            }

        transport.invoke.side_effect = invoke
        native = MagicMock()
        native.run.return_value = AdxCommandHandle(
            "runner-command", transport, SANDBOX_ID, pid=42
        )
        self.guest.commands = Commands(_CommandsDriver(native, SANDBOX_ID))
        clock = MagicMock()
        clock.monotonic.side_effect = [100, 102.01, 102.26]
        with (
            patch("adx_environment.commands._POLL_RETRY_DELAY", 0),
            patch.object(runner, "time", clock),
        ):
            self.assertEqual(self.run_task(), 0)
        self.assertEqual(attempts, ["process.get"] * 4)
        self.assertEqual(self.stdout.getvalue(), "completed workload\n")
        native.run.assert_called_once()
        self.guest.kill.assert_called_once_with()

    def test_retries_after_adx_frontend_wraps_a_status_read_error(self):
        attempts = []

        def reply(request: Request) -> Response:
            self.assertEqual(
                request.url.path,
                f"/api/environment/v1/environments/{SANDBOX_ID}/invoke",
            )
            payload = json.loads(request.content)
            self.assertEqual(payload["args"]["command_id"], "runner-command")
            attempts.append(payload["action"])
            if len(attempts) == 1:
                raise ReadError("status reply lost", request=request)
            return Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "command_id": "runner-command",
                        "status": "SUCCEEDED",
                        "exit_code": 0,
                        "pid": 42,
                        "stdout": "completed workload\n",
                    },
                },
            )

        with Client(transport=MockTransport(reply), trust_env=False) as http:
            with patch(
                "adx_environment._transport.acquire_shared_http_client",
                return_value=http,
            ):
                client = EnvironmentClient(
                    connection=ConnectionConfig(
                        server_address="transport.example",
                        token="test-only",
                        use_tls=False,
                    )
                )
            client.set_direct_enabled(False)
            native = MagicMock()
            native.run.return_value = AdxCommandHandle(
                "runner-command", client, SANDBOX_ID, pid=42
            )
            self.guest.commands = Commands(_CommandsDriver(native, SANDBOX_ID))
            clock = MagicMock()
            clock.monotonic.side_effect = [100, 101, 101.25]
            with patch.object(runner, "time", clock):
                self.assertEqual(self.run_task(), 0)

        self.assertEqual(attempts, ["process.get", "process.get"])
        self.assertEqual(self.stdout.getvalue(), "completed workload\n")
        native.run.assert_called_once()
        self.guest.kill.assert_called_once_with()

    def test_observation_failure_at_deadline_cancels_existing_command(self):
        self.handle.wait.side_effect = [
            TimeoutException("initial status read timed out"),
            TimeoutException("last status read timed out"),
            CommandResult("captured output\n", "", None),
        ]
        clock = MagicMock()
        clock.monotonic.side_effect = [100, 102, 102.25, 160]
        with patch.object(runner, "time", clock):
            self.assertEqual(self.run_task(), 124)
        self.guest.commands.run.assert_called_once()
        self.handle.kill.assert_called_once_with()
        self.assertEqual(
            self.handle.wait.call_args_list,
            [
                call(timeout=60, check=True),
                call(timeout=58, check=True),
                call(timeout=5),
            ],
        )
        self.assertEqual(self.stdout.getvalue(), "captured output\n")
        self.assertIn("last status read timed out", self.stderr.getvalue())

    def test_nonretryable_observation_failure_is_reported(self):
        failure = TimeoutException("status read rejected", retry="never")
        failure.__cause__ = ReadTimeout("status reply timed out")
        self.handle.wait.side_effect = failure
        with self.assertRaises(TimeoutException) as error:
            self.run_task()
        self.assertIs(error.exception, failure)
        self.handle.kill.assert_not_called()
        self.handle.wait.assert_called_once_with(timeout=60, check=True)
        self.guest.kill.assert_called_once_with()

    def test_reports_missing_sandbox_with_transport_error_in_cause_chain(self):
        native_error = RuntimeError("sandbox was removed")
        native_error.__cause__ = ReadError("earlier status reply lost")
        failure = SandboxNotFoundException(str(native_error))
        failure.__cause__ = native_error
        self.handle.wait.side_effect = failure

        with self.assertRaises(SandboxNotFoundException):
            self.run_task()

        self.handle.wait.assert_called_once_with(timeout=60, check=True)
        self.handle.kill.assert_not_called()
        self.guest.kill.assert_called_once_with()

    def test_timeout_preserves_partial_output_and_unwinds_sandbox(self):
        timeout = TimeoutException(
            "command timed out",
            code="WAIT_TIMEOUT",
            outcome="unknown",
            retry="none",
            command_result=CommandResult("", "", None),
        )
        self.handle.wait.side_effect = [
            timeout,
            CommandResult("partial output\n", "partial error\n", None),
        ]
        self.assertEqual(self.run_task(), 124)
        self.assertEqual(self.stdout.getvalue(), "partial output\n")
        self.assertIn("partial error\n", self.stderr.getvalue())
        self.assertIn("code=WAIT_TIMEOUT", self.stderr.getvalue())
        self.assertIn("outcome=unknown", self.stderr.getvalue())
        self.assertIn("retry=none", self.stderr.getvalue())
        self.guest.kill.assert_called_once_with()
        self.handle.kill.assert_called_once_with()
        self.assertEqual(
            self.handle.wait.call_args_list,
            [call(timeout=60, check=True), call(timeout=5)],
        )

    def test_failed_cancellation_still_reads_terminal_output(self):
        self.handle.wait.side_effect = [
            TimeoutException(
                "command timed out",
                code="WAIT_TIMEOUT",
                command_result=CommandResult("", "", None),
            ),
            CommandResult("terminal output\n", "terminal error\n", 137),
        ]
        self.handle.kill.side_effect = BackendOperationError(
            "cancel reply lost", outcome="unknown"
        )
        with self.assertLogs("runner", level="WARNING") as logs:
            self.assertEqual(self.run_task(), 124)
        self.assertIn("cancel reply lost", logs.output[0])
        self.assertEqual(self.stdout.getvalue(), "terminal output\n")
        self.assertIn("terminal error\n", self.stderr.getvalue())
        self.guest.kill.assert_called_once_with()
        self.handle.kill.assert_called_once_with()
        self.assertEqual(
            self.handle.wait.call_args_list,
            [call(timeout=60, check=True), call(timeout=5)],
        )

    def test_failed_followup_read_preserves_observed_output(self):
        self.handle.wait.side_effect = [
            TimeoutException(
                "command timed out",
                code="WAIT_TIMEOUT",
                command_result=CommandResult(
                    "observed output\n", "observed error\n", None
                ),
            ),
            BackendOperationError("output read disconnected"),
        ]
        self.handle.kill.side_effect = BackendOperationError(
            "cancel reply lost", outcome="unknown"
        )
        with self.assertLogs("runner", level="WARNING") as logs:
            self.assertEqual(self.run_task(), 124)
        self.assertIn("cancel reply lost", logs.output[0])
        self.assertIn("output read disconnected", logs.output[1])
        self.assertEqual(self.stdout.getvalue(), "observed output\n")
        self.assertIn("observed error\n", self.stderr.getvalue())
        self.guest.kill.assert_called_once_with()
        self.assertEqual(
            self.handle.wait.call_args_list,
            [call(timeout=60, check=True), call(timeout=5)],
        )
