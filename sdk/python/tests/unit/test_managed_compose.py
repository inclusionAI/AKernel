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
    Sandbox,
    TimeoutException,
)
from akernel_sdk._addresses import Endpoint
from akernel_sdk._backends import adx
from akernel_sdk._backends.base import BackendConfig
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
            self.assertEqual(opts["storage_mb"], 2048)
            self.assertEqual(opts["storage_limit_mb"], 2048)
            self.assertEqual(
                opts["extra_config"], {"dind": True, "dockerStorageMB": 1024}
            )
            self.assertNotIn("fileBackedTmpfsMounts", opts["extra_config"])
            self.assertNotIn("managedRuntimeProfile", opts["extra_config"])
            sandbox = MagicMock()
            attached = ComposeProject.attach(sandbox, project.descriptor)
            expected = {
                "node_id": "node",
                "extra_config": {"dind": True, "dockerStorageMB": 1024},
                "mounts": [],
            }
            self.assertEqual(attached.sandbox_options(), expected)
            self.assertNotIn("storage_mb", attached.sandbox_options())
            self.assertNotIn("storage_limit_mb", attached.sandbox_options())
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

    def test_placement_v2_uses_disk_admission_without_legacy_profile_label(self):
        image = "registry.test/tools/compose@sha256:" + "a" * 64
        endpoint = "tcp://worker.test:9345"
        low = SimpleNamespace(
            id="node-low",
            status=0,
            capacity={"Disk": 4096.0},
            allocatable={"Disk": 2048.0},
            labels={
                "AKERNEL_COMPOSE_RUNTIME_build": [f"dind-build-v1 {image} 1024 3072"],
                "AKERNEL_BUILD_ENDPOINT_V1": [endpoint],
            },
        )
        ready = SimpleNamespace(
            id="node-ok",
            status=0,
            capacity={"Disk": 20000.0},
            allocatable={"Disk": 10000.0},
            labels={
                "AKERNEL_COMPOSE_RUNTIME_build": [f"dind-build-v1 {image} 1024 3072"],
                "AKERNEL_BUILD_ENDPOINT_V1": [endpoint],
            },
        )
        with (
            patch("akernel_sdk._ephemeral_images.Retention") as retention,
            patch("akernel_sdk._resources.resources", return_value=[low, ready]),
        ):
            retention.accepts_build_helper.return_value = True
            retention.return_value.request.return_value = {
                "profile": "build",
                "runtime_mode": "dind-build-v1",
                "placement_version": 2,
            }
            runtime = DockerRuntime.managed()
            opts = runtime.sandbox_options()
            self.assertEqual(opts["node_id"], "node-ok")
            self.assertEqual(opts["storage_mb"], 2048)
            self.assertEqual(opts["storage_limit_mb"], 2048)
            self.assertEqual(
                opts["extra_config"], {"dind": True, "dockerStorageMB": 1024}
            )
            self.assertNotIn("fileBackedTmpfsMounts", opts["extra_config"])
            self.assertNotIn("managedRuntimeProfile", opts["extra_config"])
        with (
            patch("akernel_sdk._ephemeral_images.Retention") as retention,
            patch("akernel_sdk._resources.resources", return_value=[low]),
        ):
            retention.accepts_build_helper.return_value = True
            retention.return_value.request.return_value = {
                "profile": "build",
                "runtime_mode": "dind-build-v1",
                "placement_version": 2,
            }
            with self.assertRaisesRegex(ValueError, "No ready node"):
                DockerRuntime.managed()
            retention.return_value.request.return_value = {
                "profile": "build",
                "placement_version": 2,
            }
            with self.assertRaisesRegex(ValueError, "requires runtime_mode"):
                DockerRuntime.managed()

    def test_explicit_profile_negotiates_only_on_fresh_compose_when_equivalent(self):
        image = "registry.test/tools/compose@sha256:" + "b" * 64
        node = SimpleNamespace(
            id="node-1",
            status=0,
            capacity={"Disk": 20000.0},
            allocatable={"Disk": 15000.0},
            labels={
                "AKERNEL_COMPOSE_RUNTIME_reader": [f"dind-images-v1 {image} 1024 3072"],
            },
        )
        env = {
            "AKERNEL_TOKEN": "fixture",
            "AKERNEL_SERVER_ADDRESS": "https://api.test",
            "AKERNEL_VERIFY_TLS": "true",
        }
        with (
            patch.dict("os.environ", env, clear=True),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
            patch("akernel_sdk._resources.resources", return_value=[node]),
            tempfile.TemporaryDirectory() as tmp,
        ):
            # Direct construction and sandbox_options stay offline.
            explicit = DockerRuntime(profile="reader")
            self.assertEqual(
                explicit.sandbox_options(),
                {"extra_config": {"managedRuntimeProfile": "reader"}},
            )
            post.assert_not_called()

            # Same profile name without equivalent_profile does not misroute.
            post.return_value = httpx.Response(
                200,
                json={
                    "profile": "reader",
                    "runtime_mode": "dind-images-v1",
                    "placement_version": 2,
                },
            )
            legacy_proj = ComposeProject.prepare(
                tmp, [], runtime=explicit, base={"services": {"app": {"image": "a:1"}}}
            )
            self.assertEqual(
                legacy_proj.sandbox_options()["extra_config"],
                {"managedRuntimeProfile": "reader"},
            )
            self.assertEqual(legacy_proj.descriptor["schema_version"], 1)
            headers = post.call_args.kwargs["headers"]
            self.assertEqual(headers["Akernel-Compose-Alias"], "reader")
            self.assertEqual(headers["Akernel-Ordinary-Placement"], "2")
            self.assertNotIn("Akernel-Compose-Build", headers)
            self.assertEqual(post.call_args.kwargs["json"], {})

            # 409 (compose_profile unset) or 404 (no public retention) stays legacy.
            for status in (404, 409):
                post.return_value = httpx.Response(status, json={"error": "absent"})
                proj = ComposeProject.prepare(
                    tmp,
                    [],
                    runtime=explicit,
                    base={"services": {"app": {"image": "a:1"}}},
                )
                self.assertEqual(
                    proj.sandbox_options()["extra_config"],
                    {"managedRuntimeProfile": "reader"},
                )

            # Authorized equivalent reader switches fresh Compose to ordinary DinD.
            post.return_value = httpx.Response(
                200,
                json={
                    "profile": "reader",
                    "equivalent_profile": "reader",
                    "runtime_mode": "dind-images-v1",
                    "placement_version": 2,
                },
            )
            ordinary = ComposeProject.prepare(
                tmp, [], runtime=explicit, base={"services": {"app": {"image": "a:1"}}}
            )
            opts = ordinary.sandbox_options()
            self.assertEqual(opts["image"], image)
            self.assertEqual(opts["node_id"], "node-1")
            self.assertEqual(opts["storage_mb"], 2048)
            self.assertEqual(opts["storage_limit_mb"], 2048)
            self.assertEqual(
                opts["extra_config"], {"dind": True, "dockerStorageMB": 1024}
            )
            self.assertNotIn("fileBackedTmpfsMounts", opts["extra_config"])
            self.assertNotIn("managedRuntimeProfile", opts["extra_config"])
            self.assertEqual(ordinary.descriptor["schema_version"], 2)

            # Attach / restore stays offline and preserves persisted schema.
            post.reset_mock()
            attached_v1 = ComposeProject.attach(MagicMock(), legacy_proj.descriptor)
            attached_v2 = ComposeProject.attach(MagicMock(), ordinary.descriptor)
            self.assertEqual(attached_v1.descriptor["schema_version"], 1)
            self.assertEqual(attached_v2.descriptor["schema_version"], 2)
            post.assert_not_called()

            # Legacy managed() choice does not re-negotiate during prepare().
            post.return_value = httpx.Response(200, json={"profile": "reader"})
            managed_legacy = DockerRuntime.managed()
            self.assertEqual(post.call_count, 1)
            ComposeProject.prepare(
                tmp,
                [],
                runtime=managed_legacy,
                base={"services": {"app": {"image": "a:1"}}},
            )
            self.assertEqual(post.call_count, 1)

            # Mismatched equivalent_profile or non-image mode fails closed.
            for bad in (
                {
                    "profile": "reader",
                    "equivalent_profile": "other",
                    "runtime_mode": "dind-images-v1",
                    "placement_version": 2,
                },
                {
                    "profile": "reader",
                    "equivalent_profile": "reader",
                    "runtime_mode": "dind-build-v1",
                    "placement_version": 2,
                },
            ):
                post.return_value = httpx.Response(200, json=bad)
                with self.assertRaisesRegex(ValueError, "equivalent Compose"):
                    ComposeProject.prepare(
                        tmp,
                        [],
                        runtime=explicit,
                        base={"services": {"app": {"image": "a:1"}}},
                    )

    def test_explicit_compose_stays_offline_without_server_address_and_checks_conflict(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "ctx"
            source.mkdir()
            token = root / "token"
            token.write_text("private-token")

            # Private retention + AKERNEL_VERIFY_TLS=true without AKERNEL_SERVER_ADDRESS
            # must safely fall back offline instead of raising RuntimeError.
            private_env = {
                "AKERNEL_IMAGE_RETENTION_URL": "http://127.0.0.1:8098",
                "AKERNEL_IMAGE_RETENTION_TOKEN_FILE": str(token),
                "AKERNEL_VERIFY_TLS": "true",
            }
            with (
                patch.dict("os.environ", private_env, clear=True),
                patch("akernel_sdk._ephemeral_images.httpx.post") as post,
            ):
                proj = ComposeProject.prepare(
                    source,
                    [],
                    runtime=DockerRuntime(profile="reader"),
                    output_dir=root / "out-offline",
                    base={"services": {"app": {"image": "a:1"}}},
                )
                post.assert_not_called()
                self.assertEqual(proj.descriptor["schema_version"], 1)
                self.assertEqual(
                    proj.sandbox_options()["extra_config"],
                    {"managedRuntimeProfile": "reader"},
                )

            # auto_images / prebuilt_images conflicts fail before any negotiation or IO.
            https_env = {
                "AKERNEL_TOKEN": "fixture",
                "AKERNEL_SERVER_ADDRESS": "https://api.test",
                "AKERNEL_VERIFY_TLS": "true",
            }
            with (
                patch.dict("os.environ", https_env, clear=True),
                patch("akernel_sdk._ephemeral_images.httpx.post") as post,
                patch("akernel_sdk._resources.resources") as res,
            ):
                for name, kwargs in (
                    ("auto", {"auto_images": True}),
                    ("prebuilt", {"prebuilt_images": {"app": "img:1"}}),
                ):
                    out = root / f"out-{name}"
                    with self.assertRaisesRegex(ValueError, "owns image discovery"):
                        ComposeProject.prepare(
                            source,
                            [],
                            runtime=DockerRuntime(profile="reader"),
                            output_dir=out,
                            base={"services": {"app": {"image": "a:1"}}},
                            **kwargs,
                        )
                    self.assertFalse(out.exists())
                post.assert_not_called()
                res.assert_not_called()

    def test_distinct_equivalent_reader_requires_its_own_node_label(self):
        image_default = "registry.test/tools/compose@sha256:" + "a" * 64
        image_alt = "registry.test/tools/compose@sha256:" + "c" * 64
        node = SimpleNamespace(
            id="node-1",
            status=0,
            capacity={"Disk": 20000.0},
            allocatable={"Disk": 15000.0},
            labels={
                "AKERNEL_COMPOSE_RUNTIME_reader": [
                    f"dind-images-v1 {image_default} 1024 3072"
                ],
            },
        )
        env = {
            "AKERNEL_TOKEN": "fixture",
            "AKERNEL_SERVER_ADDRESS": "https://api.test",
            "AKERNEL_VERIFY_TLS": "true",
        }
        reply = {
            "profile": "alt-reader",
            "equivalent_profile": "alt-reader",
            "runtime_mode": "dind-images-v1",
            "placement_version": 2,
        }
        with (
            patch.dict("os.environ", env, clear=True),
            patch(
                "akernel_sdk._ephemeral_images.httpx.post",
                return_value=httpx.Response(200, json=reply),
            ),
            patch("akernel_sdk._resources.resources", return_value=[node]),
            tempfile.TemporaryDirectory() as tmp,
        ):
            with self.assertRaisesRegex(ValueError, "No ready node"):
                ComposeProject.prepare(
                    tmp,
                    [],
                    runtime=DockerRuntime(profile="alt-reader"),
                    base={"services": {"app": {"image": "a:1"}}},
                )
            node.labels["AKERNEL_COMPOSE_RUNTIME_alt-reader"] = [
                f"dind-images-v1 {image_alt} 1536 4096"
            ]
            proj = ComposeProject.prepare(
                tmp,
                [],
                runtime=DockerRuntime(profile="alt-reader"),
                base={"services": {"app": {"image": "a:1"}}},
            )
            opts = proj.sandbox_options()
            self.assertEqual(opts["image"], image_alt)
            self.assertEqual(opts["storage_mb"], 2560)
            self.assertEqual(opts["storage_limit_mb"], 2560)
            self.assertEqual(
                opts["extra_config"], {"dind": True, "dockerStorageMB": 1536}
            )
            self.assertNotIn("fileBackedTmpfsMounts", opts["extra_config"])

    def test_ordinary_compose_storage_split_sums_to_total_in_adx_backend(self):
        image = "registry.test/tools/compose@sha256:" + "d" * 64
        node = SimpleNamespace(
            id="node-1",
            status=0,
            capacity={"Disk": 20000.0},
            allocatable={"Disk": 15000.0},
            labels={
                "AKERNEL_COMPOSE_RUNTIME_reader": [
                    f"dind-images-v1 {image} 1536 8192"
                ],
            },
        )
        config = BackendConfig(
            api_endpoint=Endpoint("api.example", 443, "https", True),
            gateway_endpoint=Endpoint("gateway.example", 8443, "https", True),
            token="secret",
        )
        backend = adx.AdxBackend(config)
        with (
            patch("akernel_sdk._ephemeral_images.Retention") as retention,
            patch("akernel_sdk._resources.resources", return_value=[node]),
            tempfile.TemporaryDirectory() as tmp,
        ):
            retention.accepts_build_helper.return_value = True
            retention.return_value.request.return_value = {
                "profile": "reader",
                "runtime_mode": "dind-images-v1",
                "placement_version": 2,
            }
            runtime = DockerRuntime.managed()
            project = ComposeProject.prepare(
                tmp,
                [],
                runtime=runtime,
                base={"services": {"api": {"image": image}}},
            )
            fresh_opts = project.sandbox_options()
            self.assertEqual(fresh_opts["storage_mb"], 6656)
            self.assertEqual(fresh_opts["storage_limit_mb"], 6656)
            self.assertEqual(
                fresh_opts["extra_config"], {"dind": True, "dockerStorageMB": 1536}
            )
            self.assertNotIn("fileBackedTmpfsMounts", fresh_opts["extra_config"])

            with (
                patch.object(Sandbox, "_backend", return_value=backend),
                patch.object(Sandbox, "_retention_for_image", return_value=None),
                patch.object(adx, "_OwnedSandbox") as owned,
            ):
                owned.return_value.newly_created = True
                owned.return_value.id = "sb-fresh"
                sandbox = Sandbox(**fresh_opts)
                kwargs = owned.call_args.kwargs
                self.assertEqual(kwargs["storage_mb"], 8192)
                self.assertEqual(kwargs["storage_limit_mb"], 8192)
                self.assertEqual(
                    kwargs["extra_config"], {"dind": True, "dockerStorageMB": 1536}
                )
                self.assertNotIn("fileBackedTmpfsMounts", kwargs["extra_config"])
                self.assertEqual(kwargs["node_id"], "node-1")
                self.assertEqual(kwargs["image"], image)
                self.assertEqual(kwargs["runtime"], "runsc")

            restore_opts = project.sandbox_options(restore=True)
            attached = ComposeProject.attach(sandbox, project.descriptor)
            self.assertEqual(attached.sandbox_options(), restore_opts)
            self.assertEqual(
                restore_opts,
                {
                    "node_id": "node-1",
                    "extra_config": {"dind": True, "dockerStorageMB": 1536},
                    "mounts": [],
                },
            )
            self.assertNotIn("storage_mb", restore_opts)
            self.assertNotIn("storage_limit_mb", restore_opts)

            with (
                patch.object(Sandbox, "_backend", return_value=backend),
                patch.object(Sandbox, "_retention_for_image", return_value=None),
                patch.object(backend, "snapshot_image", return_value=image),
                patch.object(adx, "_OwnedSandbox") as owned,
            ):
                owned.create.return_value.id = "sb-restored"
                Sandbox.from_snapshot("snap-1", **restore_opts)
                restore_kwargs = owned.create.call_args.kwargs
                self.assertEqual(restore_kwargs["node_id"], "node-1")
                self.assertEqual(
                    restore_kwargs["extra_config"],
                    {"dind": True, "dockerStorageMB": 1536},
                )
                self.assertNotIn(
                    "fileBackedTmpfsMounts", restore_kwargs["extra_config"]
                )
                self.assertNotIn("storage_mb", restore_kwargs)
                self.assertNotIn("storage_limit_mb", restore_kwargs)
