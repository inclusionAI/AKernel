"""Managed projects use runtime operations; restore never repeats startup."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx

from akernel_sdk import (
    ComposeProject,
    DockerRuntime,
    HttpReverseTunnel,
    TimeoutException,
)
from akernel_sdk.types import CommandResult


class ManagedCompose(unittest.TestCase):
    def test_image_only_selection_and_captured_restore_options(self):
        image = "registry.test/tools/compose@sha256:" + "a" * 64
        profile = "reader"
        label = "AKERNEL_COMPOSE_RUNTIME_reader"
        node = SimpleNamespace(id="node", status=0, labels={
            label: [f"dind-images-v1 {image} 1024 3072"],
            "AKERNEL_RUNTIME_PROFILE_reader": ["3072"],
        })
        with (
            patch("akernel_sdk._ephemeral_images.Retention") as retention,
            patch("akernel_sdk._resources.resources", return_value=[node]),
            tempfile.TemporaryDirectory() as tmp,
            patch("akernel_sdk._compose._services", side_effect=AssertionError),
        ):
            retention.return_value.request.return_value = {
                "profile": profile, "runtime_mode": "dind-images-v1",
            }
            runtime = DockerRuntime.managed()
            project = ComposeProject.prepare(tmp, [], runtime=runtime, base={
                "services": {"api": {"image": image}},
            })
            opts = project.sandbox_options()
            self.assertEqual((opts["image"], opts["node_id"]), (image, "node"))
            self.assertEqual(opts["storage_mb"], opts["storage_limit_mb"])
            self.assertNotIn("managedRuntimeProfile", opts["extra_config"])
            sandbox = MagicMock()
            attached = ComposeProject.attach(sandbox, project.descriptor)
            expected = {"node_id": "node", "extra_config": opts["extra_config"],
                        "mounts": []}
            self.assertEqual(attached.sandbox_options(), expected)
            self.assertEqual(runtime.sandbox_options(restore=True),
                             {k: v for k, v in expected.items() if k != "mounts"})
            self.assertEqual(project.sandbox_options(restore=True), expected)
            with self.assertRaisesRegex(RuntimeError, "fresh-only"):
                attached.start_runtime(sandbox)
            sandbox.commands.run.assert_not_called()
            for value in ("unrecognized", f"dind-images-v1 {image} 3072 1024"):
                node.labels[label] = [value]
                with self.assertRaises(ValueError):
                    DockerRuntime.managed()
            del node.labels[label]
            with self.assertRaisesRegex(ValueError, "No ready node"):
                DockerRuntime.managed()
            with self.assertRaises(ValueError):
                bad_descriptor = dict(project.descriptor, runtime_mode="v3")
                ComposeProject.attach(sandbox, bad_descriptor)

    def test_ordinary_publication_closes_on_an_unknown_result_without_replay(self):
        image = "registry.test/tool@sha256:" + "a" * 64
        endpoint = "tcp://worker.test:9345"
        node = SimpleNamespace(id="node", status=0, labels={
            "AKERNEL_COMPOSE_RUNTIME_writer": [f"dind-build-v1 {image} 1024 3072"],
            "AKERNEL_RUNTIME_PROFILE_writer": ["3072"],
            "AKERNEL_BUILD_ENDPOINT_V1": [endpoint],
        })
        for fault in ("open", "location", "unexpected_fields", "command", "success"):
            with (
                self.subTest(fault=fault),
                patch("akernel_sdk._ephemeral_images.Retention") as chooser,
                patch("akernel_sdk._resources.resources", return_value=[node]),
                patch("akernel_sdk._compose.Retention") as issuer,
                patch.object(ComposeProject, "_run_managed_build") as run,
                tempfile.TemporaryDirectory() as tmp,
            ):
                chooser.return_value.request.return_value = {
                    "profile": "writer", "runtime_mode": "dind-build-v1",
                }
                runtime = DockerRuntime.managed()
                project = ComposeProject.prepare(tmp, [], runtime=runtime, base={
                    "services": {"db": {"build": "."}},
                })
                sandbox = MagicMock(id="instance")
                project._sandbox = sandbox
                project._descriptor["services"] = ["db"]

                def session(action, fault=fault, **body):
                    self.assertEqual(action, "compose-runtime")
                    self.assertEqual(body["environment_id"], "instance")
                    if body["phase"] == "close-build":
                        return {}
                    self.assertEqual(body["services"], ["db"])
                    if fault == "open":
                        raise TimeoutError("lost grant")
                    scope = body["publication"]
                    repository = f"registry.test/durable/{scope}/service-0"
                    receipt = {
                        "endpoint": endpoint if fault != "location" else "tcp://other:42",
                        "repository": repository,
                    }
                    if fault == "unexpected_fields":
                        receipt["credential"] = "forbidden"
                    return receipt

                request = issuer.return_value.request
                request.side_effect = session
                if fault == "command":
                    run.side_effect = TimeoutError("lost command reply")
                if fault == "success":
                    project.build()
                else:
                    with self.assertRaises((ValueError, TimeoutError)):
                        project.build()
                self.assertEqual(run.call_count, int(fault in ("command", "success")))
                self.assertEqual([c.kwargs["phase"] for c in request.call_args_list],
                                 ["open-build", "close-build"])
                calls = request.call_args_list
                self.assertEqual(calls[0].kwargs["publication"],
                                 calls[1].kwargs["publication"])
                self.assertNotIn(endpoint, json.dumps(project.descriptor))
                attached = ComposeProject.attach(sandbox, project.descriptor)
                for handle in (project, attached):
                    with self.assertRaisesRegex(RuntimeError, "fresh-only"):
                        handle.build()
                self.assertEqual(request.call_count, 2)

    def test_managed_build_does_not_publish_to_a_temporary_writer(self):
        sandbox = MagicMock()
        project = ComposeProject.attach(
            sandbox,
            {
                "schema_version": 1,
                "project_name": "test",
                "services": ["main"],
                "directory": "/project",
                "files": [],
                "managed_runtime_profile": "team-writer",
            },
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "AKERNEL_TOKEN": "fixture",
                    "AKERNEL_SERVER_ADDRESS": "http://localhost",
                },
                clear=True,
            ),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            post.return_value = httpx.Response(200, json={"managed": True})
            with self.assertRaisesRegex(ValueError, "temporary writer"):
                project.build()
            self.assertEqual(post.call_args.kwargs["json"], {"profile": "team-writer"})
        sandbox.commands.run.assert_not_called()

    def test_managed_build_timeout_preserves_output_without_replaying_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "context"
            source.mkdir()
            definition = source / "docker-compose.yaml"
            definition.write_text("services: {main: {build: .}}")
            project = ComposeProject.prepare(
                source,
                [definition],
                runtime=DockerRuntime(profile="harbor-v1"),
                output_dir=root / "output",
            )
            sandbox = MagicMock()
            sandbox.commands.run.return_value = CommandResult('["main"]', "", 0)
            with (
                patch.object(DockerRuntime, "start"),
                patch("akernel_sdk._managed_build.upload_context"),
            ):
                project.start_runtime(sandbox)
            failure = TimeoutException(
                "execution deadline",
                code="COMMAND_TIMEOUT",
                command_result=CommandResult("partial output", "partial error", None),
            )
            sandbox.commands.run.reset_mock()
            sandbox.commands.run.side_effect = failure
            with self.assertRaises(TimeoutException) as caught:
                project.build()
            self.assertIs(caught.exception, failure)
            self.assertEqual(
                (root / "output/build.log").read_text(), "partial outputpartial error"
            )
            sandbox.commands.run.assert_called_once()

    def test_managed_project_delegates_build_and_register_and_restores_handles(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = Path(temporary) / "context"
            context.mkdir()
            definition = context / "docker-compose.yaml"
            definition.write_text(
                "services: {main: {build: .}, api: {image: ubuntu:24.04}}\n"
            )
            project = ComposeProject.prepare(
                context,
                [definition],
                network="bridge",
                runtime=DockerRuntime(profile="harbor-v1"),
            )
            self.assertEqual(
                project.sandbox_options()["extra_config"],
                {"managedRuntimeProfile": "harbor-v1"},
            )
            self.assertEqual(project.sandbox_options()["mounts"], [])
            sandbox = MagicMock()
            sandbox.commands.run.return_value = CommandResult(
                stdout='["main", "api"]', stderr="", exit_code=0
            )
            with (
                patch.object(DockerRuntime, "start"),
                patch("akernel_sdk._managed_build.upload_context") as upload,
            ):
                project.start_runtime(sandbox)
            upload.assert_called_once()
            project.build()
            command = sandbox.commands.run.call_args.args[0]
            self.assertIn("/usr/lib/akernel/compose.py build", command)
            self.assertNotIn("--no-cache", command)
            attached = project.descriptor
            attached["files"].append("/harbor/environment.build/runtime-images.yaml")
            sandbox.commands.run.return_value = CommandResult(
                stdout=json.dumps(attached), stderr="", exit_code=0
            )
            project.pull()
            restored = MagicMock()
            captured = ComposeProject.attach(restored, project.descriptor)
            with self.assertRaises(RuntimeError):
                captured.start_runtime(restored)
            captured.reconnect_network()
            restored.commands.run.assert_not_called()

    def test_managed_prepare_preserves_native_merge_tags_without_yaml_parsing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "project"
            source.mkdir()
            base = source / "base.yaml"
            override = source / "override.yaml"
            base.write_text('services: {main: {image: alpine:3, ports: ["8080:80"]}}')
            override.write_text(
                "services: {main: {ports: !reset [], environment: !override {A: B}}}"
            )
            with patch(
                "akernel_sdk._compose._services",
                side_effect=AssertionError("client parser used"),
            ):
                project = ComposeProject.prepare(
                    source,
                    [base, override],
                    runtime=DockerRuntime(profile="harbor-v1"),
                    output_dir=root / "out",
                )
            self.assertEqual(project.descriptor["services"], [])
            self.assertEqual(
                (root / "out/source-1.yaml").read_text(), override.read_text()
            )
            with self.assertRaisesRegex(RuntimeError, "start_runtime"):
                project.service("main")
            sandbox = MagicMock()
            sandbox.commands.run.return_value = CommandResult(
                stdout='["main"]', stderr="", exit_code=0
            )
            with (
                patch.object(DockerRuntime, "start"),
                patch("akernel_sdk._managed_build.upload_context"),
            ):
                project.start_runtime(sandbox)
            self.assertEqual(project.descriptor["services"], ["main"])
            self.assertIn("compose.py describe", sandbox.commands.run.call_args.args[0])
            self.assertEqual(project.service("main").name, "main")

    def test_restored_project_never_creates_replacement_tunnel(self):
        descriptor = {
            "schema_version": 1,
            "project_name": "test",
            "services": ["main"],
            "directory": "/project",
            "files": [],
            "managed_runtime_profile": "harbor-v1",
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
