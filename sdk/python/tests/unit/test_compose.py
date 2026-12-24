"""Compose phases, immutable inputs, failure diagnostics and restore attachment."""

import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from akernel_sdk import (
    ComposeOperationError,
    ComposeProject,
    DockerRuntime,
    HttpReverseTunnel,
)
from akernel_sdk._backends.errors import BackendOperationError
from akernel_sdk.types import CommandResult


class ComposeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.context = self.root / "source"
        self.context.mkdir()
        (self.context / "Dockerfile").write_text("FROM scratch\n")
        self.file = self.context / "docker-compose.yaml"
        self.file.write_text(
            "services:\n  api:\n    build: .\n  load:\n    image: alpine:3.20\n"
        )
        self.sandbox = MagicMock(id="source")
        self.sandbox.commands.run.return_value = CommandResult(
            stdout="api\nload\n", stderr="", exit_code=0
        )

    def prepare(self, **kwargs):
        return ComposeProject.prepare(
            self.context, [self.file], output_dir=self.root / "prepared", **kwargs
        )

    def attached(self):
        project = self.prepare()
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        self.sandbox.reset_mock()
        return ComposeProject.attach(self.sandbox, project.descriptor)

    def test_service_background_command_needs_no_guest_monitor(self):
        project = self.attached()
        handle = MagicMock(pid=37, command_id="original-command")
        self.sandbox.commands.run.return_value = handle
        result = project.service("api").start_command(
            "exec native-worker 'quoted arg'",
            cwd="/app",
            user="worker",
            envs={"VALUE": "a b"},
            shell="/bin/bash",
        )
        self.assertIs(result, handle)
        self.sandbox.commands.run.assert_called_once()
        call = self.sandbox.commands.run.call_args
        self.assertTrue(call.kwargs["background"])
        self.assertIn("exec -T -w /app -u worker", call.args[0])
        self.assertIn("api /bin/bash -c", call.args[0])
        self.assertNotIn("python", call.args[0])
        self.sandbox.files.write.assert_not_called()

    def test_service_background_submission_does_not_retry_unknown_outcome(self):
        project = self.attached()
        failure = BackendOperationError(
            "lost reply", outcome="unknown", request_id="accepted"
        )
        self.sandbox.commands.run.side_effect = failure
        with self.assertRaises(BackendOperationError) as raised:
            project.service("api").start_command("worker")
        self.assertIs(raised.exception, failure)
        self.sandbox.commands.run.assert_called_once()

    def test_frozen_inputs_drive_both_discovery_and_remote_upload(self):
        binary = self.root / "bridge"
        binary.write_bytes(b"fixture")
        images = MagicMock()
        images.mounts.return_value = []
        with patch(
            "akernel_sdk._compose.prepare_compose_images", return_value=images
        ) as discover:
            project = self.prepare(
                auto_images=True, runtime=DockerRuntime(bridge_binary=binary)
            )
        frozen = discover.call_args.args[0]
        self.assertEqual((frozen / "Dockerfile").read_text(), "FROM scratch\n")
        (self.context / "Dockerfile").write_text("FROM changed\n")
        self.file.write_text("services: {different: {image: wrong}}")
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        uploaded = Path(self.sandbox.files.copy_from_local.call_args.args[0])
        self.assertEqual((uploaded / "Dockerfile").read_text(), "FROM scratch\n")
        staged = "".join(c.args[1] for c in self.sandbox.files.write.call_args_list)
        self.assertIn("load:", staged)
        self.assertNotIn("different:", staged)
        self.assertNotIn("harbor", project.command(["ps"]))

    def test_unknown_build_outcome_is_not_replayed(self):
        project = self.prepare()
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        self.sandbox.commands.run.reset_mock()
        failure = BackendOperationError(
            "lost reply", outcome="unknown", request_id="same-request"
        )
        self.sandbox.commands.run.side_effect = failure
        with self.assertRaises(BackendOperationError) as raised:
            project.build()
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.sandbox.commands.run.call_count, 1)

    def test_build_and_up_are_separate_policy_boundaries(self):
        project = self.prepare(buildkit=False)
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        self.sandbox.commands.run.reset_mock()
        project.build(no_cache=True)
        commands = [c.args[0] for c in self.sandbox.commands.run.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertTrue(commands[0].startswith("DOCKER_BUILDKIT=0 "))
        self.assertIn("build --no-cache", commands[0])
        self.assertNotIn(" up ", commands[0])
        project.up()
        self.assertIn("up -d --wait", self.sandbox.commands.run.call_args.args[0])

    def test_automatic_images_verify_pinned_inputs_and_never_pull_them_again(self):
        binary = self.root / "bridge"
        binary.write_bytes(b"fixture")
        images = MagicMock()
        images.mounts.return_value = []
        original = (
            "services:\n  api:\n    build: .\n  load:\n    image: "
            "registry.example/load:release@sha256:" + "a" * 64 + "\n"
        )
        self.file.write_text(original)
        with patch("akernel_sdk._compose.prepare_compose_images", return_value=images):
            project = self.prepare(
                auto_images=True, runtime=DockerRuntime(bridge_binary=binary)
            )
        attached = ComposeProject.attach(self.sandbox, project.descriptor)
        attached.pull()
        self.assertIn("start.py --verify", self.sandbox.commands.run.call_args.args[0])
        self.sandbox.commands.run.reset_mock()
        attached.build(no_cache=True)
        attached.up()
        commands = [c.args[0] for c in self.sandbox.commands.run.call_args_list]
        self.assertIn("build --no-cache", commands[0])
        self.assertIn("start.py --verify", commands[1])
        self.assertIn("--pull never", commands[2])
        self.assertNotIn("--no-build", commands[2])
        self.assertFalse(any(" pull " in c for c in commands))
        self.assertEqual(self.file.read_text(), original)
        self.assertEqual((self.root / "prepared/source-0.yaml").read_text(), original)

    def test_automatic_image_verification_failure_is_not_hidden_or_retried(self):
        project = self.prepare()
        descriptor = project.descriptor
        descriptor["automatic_images"] = True
        attached = ComposeProject.attach(self.sandbox, descriptor)
        self.sandbox.commands.run.return_value = CommandResult(
            stdout="", stderr="missing ROFS snapshot", exit_code=1
        )
        for phase in ("pull", "up"):
            with self.subTest(phase=phase):
                self.sandbox.commands.run.reset_mock()
                with self.assertRaises(ComposeOperationError) as raised:
                    getattr(attached, phase)()
                self.assertEqual(raised.exception.phase, phase)
                self.assertEqual(raised.exception.stderr, "missing ROFS snapshot")
                self.assertEqual(self.sandbox.commands.run.call_count, 1)

    def test_unmanaged_pull_keeps_native_compose_behavior(self):
        project = self.attached()
        project.pull()
        self.assertTrue(
            self.sandbox.commands.run.call_args.args[0].endswith(
                "pull --ignore-buildable"
            )
        )

    def test_missing_exit_status_is_an_unknown_operation_outcome(self):
        failure = ComposeOperationError(
            "build", CommandResult(stdout="partial", stderr="", exit_code=None)
        )
        self.assertEqual(failure.outcome, "unknown")

    def test_zero_timeout_image_verification_waits_without_foreground_timeout(self):
        project = self.prepare()
        descriptor = project.descriptor
        descriptor["automatic_images"] = True
        project = ComposeProject.attach(self.sandbox, descriptor)
        handle = self.sandbox.commands.run.return_value = MagicMock(
            command_id="verify-id"
        )
        handle.wait.side_effect = [
            CommandResult(stdout="", stderr="", exit_code=None),
            CommandResult(stdout="verified", stderr="", exit_code=0),
        ]
        project.pull(timeout=0)
        self.assertIs(self.sandbox.commands.run.call_args.kwargs["background"], True)
        handle.kill.assert_not_called()

    def test_failed_cancel_keeps_original_timeout_and_command_identity(self):
        from threading import Event

        from akernel_sdk import TimeoutException

        project = self.attached()
        handle = self.sandbox.commands.run.return_value = MagicMock(
            command_id="owned-command"
        )
        cleanup = RuntimeError("kill response lost")
        handle.kill.side_effect = cleanup
        cancellation = Event()
        cancellation.set()
        with self.assertRaises(TimeoutException) as raised:
            project.run(["ps"], timeout=0, cancellation=cancellation)
        self.assertEqual(raised.exception.command_id, "owned-command")
        self.assertEqual(raised.exception.cleanup_errors, (cleanup,))

    def test_failed_up_retains_output_and_collects_logs_without_restarting(self):
        project = self.prepare()
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        self.sandbox.commands.run.reset_mock()
        self.sandbox.commands.run.side_effect = [
            CommandResult(
                stdout="service partial", stderr="health failed", exit_code=7
            ),
            CommandResult(stdout="diagnostic", stderr="", exit_code=0),
        ]
        with self.assertRaises(ComposeOperationError) as raised:
            project.up()
        self.assertEqual(raised.exception.phase, "up")
        self.assertEqual(raised.exception.exit_code, 7)
        self.assertEqual(raised.exception.stderr, "health failed")
        self.assertEqual(self.sandbox.commands.run.call_count, 2)
        self.assertEqual(
            (self.root / "prepared/services.log").read_text(), "diagnostic"
        )

    def test_attach_rebinds_without_injecting_native_dind_options(self):
        project = self.prepare()
        self.assertNotIn("extra_config", project.sandbox_options())
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        other = MagicMock(id="restored")
        attached = ComposeProject.attach(other, project.descriptor)
        other.commands.run.assert_not_called()
        other.files.copy_from_local.assert_not_called()
        self.assertEqual(attached.sandbox_options(), project.sandbox_options())
        with self.assertRaises(RuntimeError):
            attached.start_runtime(other)
        attached.service("load").exec("echo restored", user="user", envs={"A": "x y"})
        self.assertIn("exec -T -u user -e", other.commands.run.call_args.args[0])
        self.assertIn("load /bin/sh -c", other.commands.run.call_args.args[0])

    def test_host_network_rejects_explicit_networks_in_compose_model(self):
        project = self.prepare(network="host")
        self.sandbox.commands.run.return_value = CommandResult(
            stdout='{"services":{"api":{"networks":{"private":null}}}}',
            stderr="",
            exit_code=0,
        )
        with (
            patch.object(DockerRuntime, "start"),
            self.assertRaisesRegex(ValueError, "explicit networks"),
        ):
            project.start_runtime(self.sandbox)
        self.assertFalse(
            any(
                c.args[0].endswith("host.json")
                for c in self.sandbox.files.write.call_args_list
            )
        )

    def test_service_identity_rejects_scaled_service(self):
        attached = self.attached()
        self.sandbox.commands.run.return_value = CommandResult(
            stdout="one\ntwo\n", stderr="", exit_code=0
        )
        with self.assertRaisesRegex(BackendOperationError, "exactly one"):
            attached.service("api").identity()

    def test_native_compose_defers_merge_tags_and_service_discovery_to_guest(self):
        (self.context / "extra.yaml").write_text("services: {extra: {image: local}}")
        self.file.write_text(
            "include: [extra.yaml]\nservices:\n"
            "  main: {image: local, ports: !reset []}\n"
            "  disabled: {image: local, profiles: [manual]}\n"
        )
        project = self.prepare(network="bridge")
        with self.assertRaisesRegex(RuntimeError, "start_runtime"):
            project.service("main")
        self.sandbox.commands.run.return_value = CommandResult(
            stdout="extra\nmain\n", stderr="", exit_code=0
        )
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        self.assertIn("config --services", self.sandbox.commands.run.call_args.args[0])
        self.assertCountEqual(project.descriptor["services"], ["main", "extra"])
        restored = MagicMock()
        attached = ComposeProject.attach(restored, project.descriptor)
        for name in ("main", "extra"):
            self.assertEqual(attached.service(name).name, name)
        with self.assertRaisesRegex(ValueError, "Unknown Compose service"):
            attached.service("disabled")
        restored.commands.run.assert_not_called()

    def test_restored_project_never_creates_replacement_tunnel(self):
        descriptor = {
            "schema_version": 1,
            "project_name": "test",
            "services": ["main"],
            "directory": "/project",
            "files": [],
        }
        sandbox = MagicMock()
        project = ComposeProject.attach(sandbox, descriptor)
        with (
            patch(
                "akernel_sdk._compose.ServiceHandle.identity",
                return_value={"container_id": "same", "started_at": "same"},
            ),
            self.assertRaises(RuntimeError),
        ):
            project.service("main").expose_tunnel(
                HttpReverseTunnel("http://127.0.0.1:12345")
            )
        sandbox.commands.run.assert_not_called()

    def test_registered_images_keep_their_up_policy(self):
        images = MagicMock()
        images.mounts.return_value = []
        project = self.prepare(runtime=DockerRuntime(images=images))
        other = ComposeProject.attach(self.sandbox, project.descriptor)
        other.build()
        self.sandbox.commands.run.assert_not_called()
        for options in ({"build": True}, {"pull": "missing"}):
            with self.assertRaises(ValueError):
                other.up(**options)
        self.sandbox.commands.run.assert_not_called()
        other.up()
        self.assertTrue(
            self.sandbox.commands.run.call_args.args[0].endswith(
                "up -d --wait --wait-timeout 600 --no-build --pull never"
            )
        )

    def test_host_network_overlay_uses_official_compose_model(self):
        project = self.prepare(network="host")
        model = {"services": {"included": {"hostname": "custom.example", "build": {}}}}
        run = self.sandbox.commands.run

        def response(command, **kwargs):
            output = json.dumps(model) if "--format json" in command else "included\n"
            return CommandResult(stdout=output, stderr="", exit_code=0)

        run.side_effect = response
        with patch.object(DockerRuntime, "start"):
            project.start_runtime(self.sandbox)
        hosts = json.loads(self.sandbox.files.write.call_args.args[1])["services"]
        self.assertEqual(hosts["included"]["build"], {"network": "host"})
        self.assertEqual(hosts["included"]["hostname"], "custom.example")
        self.assertIn("custom.example:127.0.0.1", hosts["included"]["extra_hosts"])
        command = run.call_args.args[0]
        self.assertIn("host.json config --services", command)
        self.assertEqual(project.descriptor["services"], ["included"])

    def test_up_image_policies_are_explicit(self):
        self.file.write_text("services: {api: {build: ., pull_policy: always}}")
        project = self.attached()
        for options, suffix in (
            ({}, ""),
            ({"build": False, "pull": "never"}, " --no-build --pull never"),
            ({"build": True}, " --build"),
            ({"pull": "always"}, " --pull always"),
            ({"pull": "missing"}, " --pull missing"),
        ):
            with self.subTest(options=options):
                project.up(wait_timeout=7, timeout=9, **options)
                call = self.sandbox.commands.run.call_args
                self.assertEqual(
                    call.args[0],
                    project.command(["up", "-d", "--wait", "--wait-timeout", "7"])
                    + suffix,
                )
                self.assertEqual(call.kwargs["timeout"], 9)
        self.sandbox.commands.run.reset_mock()
        for invalid in ({"pull": "sometimes"}, {"build": 1}, {"build": "false"}):
            with self.assertRaises(ValueError):
                project.up(**invalid)
        self.sandbox.commands.run.assert_not_called()

    def test_checkpoint_example_requires_confirmed_source_deletion(self):
        path = (
            Path(__file__).resolve().parents[2] / "examples" / "compose_checkpoint.py"
        )
        args = [
            "example",
            ".",
            "--file",
            "a",
            "--image",
            "guest",
            "--service",
            "main",
            "--command",
            "worker",
        ]
        for failed in (False, True):
            with (
                self.subTest(failed=failed),
                patch.object(sys, "argv", args),
                patch("akernel_sdk.Sandbox") as sandbox,
                patch("akernel_sdk.ComposeProject"),
                patch("builtins.print"),
            ):
                source = sandbox.create.return_value.__enter__.return_value
                snapshot = source.create_snapshot.return_value
                if failed:
                    source.kill.side_effect = RuntimeError("unconfirmed")
                    with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                        runpy.run_path(str(path), run_name="__main__")
                    sandbox.from_snapshot.assert_not_called()
                else:

                    def restore(*args, source=source, **kwargs):
                        source.kill.assert_called_once_with(
                            delete_remote=True, require_confirmation=True
                        )
                        return MagicMock()

                    sandbox.from_snapshot.side_effect = restore
                    runpy.run_path(str(path), run_name="__main__")
                    sandbox.from_snapshot.assert_called_once()
                sandbox.delete_snapshot.assert_called_once_with(snapshot)

    def test_partial_runtime_start_is_not_replayed(self):
        project = self.prepare()
        with patch.object(
            DockerRuntime, "start", side_effect=BackendOperationError("partial")
        ) as start:
            with self.assertRaises(BackendOperationError):
                project.start_runtime(self.sandbox)
            with self.assertRaises(RuntimeError):
                project.start_runtime(self.sandbox)
        start.assert_called_once()

    def test_partial_context_upload_or_unpack_cleans_up_staging_directory(self):
        for stage in ("upload", "unpack"):
            with self.subTest(stage=stage), patch.object(DockerRuntime, "start"):
                sandbox = MagicMock(id="source")
                project = ComposeProject.prepare(
                    self.context, [self.file], output_dir=self.root / stage
                )
                failure = BackendOperationError(stage, outcome="unknown")
                cleanup = BackendOperationError("remove failed")
                if stage == "upload":
                    sandbox.files.copy_from_local.side_effect = failure
                else:
                    sandbox.commands.run.side_effect = [MagicMock(), failure]
                sandbox.files.remove.side_effect = cleanup
                with self.assertRaises(BackendOperationError) as raised:
                    project.start_runtime(sandbox)
                self.assertIs(raised.exception, failure)
                self.assertEqual(failure.cleanup_errors, (cleanup,))
                payload = Path(sandbox.files.copy_from_local.call_args.args[1])
                self.assertEqual(
                    payload.parent.parent, Path(project.descriptor["directory"])
                )
                sandbox.files.remove.assert_called_once_with(str(payload.parent))

    def test_copy_cleanup_failure_does_not_replace_transfer_failure(self):
        attached = self.attached()
        failure = BackendOperationError("copy unavailable", request_id="transfer")
        cleanup = BackendOperationError("cleanup unavailable", request_id="cleanup")
        self.sandbox.files.copy_from_local.side_effect = failure
        self.sandbox.files.remove.side_effect = cleanup
        with self.assertRaises(BackendOperationError) as raised:
            attached.service("api").upload("local", "/target")
        self.assertIs(raised.exception, failure)
        self.assertEqual(failure.cleanup_errors, (cleanup,))

    def test_zero_timeout_waits_without_deadline_and_cancellation_keeps_identity(self):
        from threading import Event

        from akernel_sdk import TimeoutException

        attached = self.attached()
        handle = self.sandbox.commands.run.return_value = MagicMock(
            command_id="stable-command"
        )
        handle.wait.side_effect = [
            CommandResult(stdout="", stderr="", exit_code=None),
            CommandResult(stdout="finished", stderr="", exit_code=0),
        ]
        self.assertEqual(attached.run(["ps"], timeout=0).stdout, "finished")
        self.assertTrue(self.sandbox.commands.run.call_args.kwargs["background"])
        cancellation = Event()
        cancellation.set()
        with self.assertRaises(TimeoutException) as raised:
            attached.run(["ps"], timeout=0, cancellation=cancellation)
        self.assertEqual(raised.exception.command_id, "stable-command")
        handle.kill.assert_called_once()
