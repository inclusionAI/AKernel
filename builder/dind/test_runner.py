import io
import json
import os
import shlex
import signal
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

import runner
from akernel_sdk import (
    BackendOperationError,
    CommandExitException,
    CommandResult,
    TimeoutException,
)
from akernel_sdk.sandbox import Sandbox

DIND_IMAGE = "registry.example/guest/dind@sha256:" + "1" * 64
IMAGE = "registry.example/workloads/test@sha256:" + "2" * 64
IMAGES = {"workload:ci": IMAGE}
COMMAND = ["docker", "run", "--rm", "workload:ci", "two words"]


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
        self.owner = self.sandbox.return_value
        self.guest = self.owner.__enter__.return_value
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
        self.owner.__exit__.assert_called_once_with(None, None, None)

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
        self.owner.kill.side_effect = RuntimeError("delete failed")
        self.owner.__exit__.side_effect = Sandbox.__exit__.__get__(self.owner)
        with self.assertLogs("akernel_sdk.sandbox", level="WARNING") as logs:
            self.assertEqual(self.run_task(), 17)
        self.assertIn("delete failed", "\n".join(logs.output))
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

    def test_cleanup_failure_after_success_preserves_output_and_raises(self):
        self.handle.wait.return_value = CommandResult("workload output\n", "", 0)
        self.owner.kill.side_effect = RuntimeError("delete failed")
        self.owner.__exit__.side_effect = Sandbox.__exit__.__get__(self.owner)
        with self.assertRaisesRegex(RuntimeError, "delete failed"):
            self.run_task()
        self.assertEqual(self.stdout.getvalue(), "workload output\n")

    def test_timeout_preserves_partial_output_and_unwinds_sandbox(self):
        timeout = TimeoutException(
            "command timed out",
            code="RUN_TIMEOUT",
            outcome="unknown",
            retry="none",
            command_result=CommandResult("", "", None),
        )
        self.handle.wait.side_effect = [
            timeout,
            CommandResult("partial output\n", "partial error\n", None),
        ]
        with self.assertRaises(SystemExit) as error:
            self.run_task()
        self.assertEqual(error.exception.code, 124)
        self.assertEqual(self.stdout.getvalue(), "partial output\n")
        self.assertIn("partial error\n", self.stderr.getvalue())
        self.assertIn("code=RUN_TIMEOUT", self.stderr.getvalue())
        self.assertIn("outcome=unknown", self.stderr.getvalue())
        self.assertIn("retry=none", self.stderr.getvalue())
        self.assertIs(self.owner.__exit__.call_args.args[1], timeout)
        self.handle.kill.assert_called_once_with()
        self.assertEqual(
            self.handle.wait.call_args_list,
            [call(timeout=60, check=True), call(timeout=5)],
        )

    def test_failed_timeout_cancellation_preserves_observed_output(self):
        timeout = TimeoutException(
            "command timed out",
            command_result=CommandResult("observed output\n", "observed error\n", None),
        )
        self.handle.wait.side_effect = timeout
        self.handle.kill.side_effect = BackendOperationError("worker disconnected")
        with self.assertLogs("runner", level="WARNING") as logs:
            with self.assertRaises(SystemExit) as error:
                self.run_task()
        self.assertEqual(error.exception.code, 124)
        self.assertIn("worker disconnected", "\n".join(logs.output))
        self.assertEqual(self.stdout.getvalue(), "observed output\n")
        self.assertIn("observed error\n", self.stderr.getvalue())
        self.assertIs(self.owner.__exit__.call_args.args[1], timeout)
        self.handle.wait.assert_called_once_with(timeout=60, check=True)
