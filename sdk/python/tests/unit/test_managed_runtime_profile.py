import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import httpx

from akernel_sdk import (
    BuiltImage,
    DockerRuntime,
    ServiceBusyException,
    TimeoutException,
    build_image,
    release_image,
)
from akernel_sdk._backends.errors import BackendOperationError
from akernel_sdk._ephemeral_images import Retention
from akernel_sdk._managed_build import upload_context
from akernel_sdk.types import CommandResult


class ManagedProfileContract(unittest.TestCase):
    def test_release_requires_a_digest_and_identifies_missing_receipts(self):
        from akernel_sdk import NotFoundException

        ref = "registry.test/repo@sha256:" + "a" * 64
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
            with self.assertRaisesRegex(ValueError, "immutable"):
                release_image("registry.test/repo:latest")
            post.assert_not_called()
            post.return_value = httpx.Response(202, json={"expires_at": 42})
            release_image(BuiltImage(ref, {}))
            self.assertTrue(post.call_args.args[0].endswith("/images/release"))
            self.assertEqual(post.call_args.kwargs["json"], {"reference": ref})
            post.return_value = httpx.Response(404, json={"code": "IMAGE_NOT_FOUND"})
            with self.assertRaises(NotFoundException) as caught:
                release_image(ref)
            self.assertEqual(caught.exception.status_code, 404)
            post.return_value = httpx.Response(307, json={})
            with self.assertRaises(BackendOperationError):
                release_image(ref)

    def test_public_scope_resolves_arbitrary_qualified_images(self):
        image = "registry.test/team/export@sha256:" + "e" * 64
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
            self.assertIsNone(Retention.for_image(None))
            self.assertIsNone(Retention.for_image("busybox:latest"))
            post.assert_not_called()
            post.return_value = httpx.Response(200, json={"managed": False})
            self.assertIsNone(Retention.for_image(image))
            post.return_value = httpx.Response(200, json={"managed": True})
            self.assertIsInstance(Retention.for_image("https://" + image), Retention)
            self.assertEqual(post.call_args.kwargs["json"], {"reference": image})
            post.return_value = httpx.Response(404, text="no route")
            self.assertIsNone(Retention.for_image(image))
            for response in (
                httpx.Response(200, json={"managed": 1}),
                httpx.Response(401, json={"error": "credential rejected"}),
                httpx.Response(503, json={"error": "policy unavailable"}),
                httpx.Response(307, text="unexpected redirect"),
            ):
                with self.subTest(status=response.status_code):
                    post.return_value = response
                    with self.assertRaises(BackendOperationError):
                        Retention.for_image(image)

    def test_explicit_retention_endpoint_requires_a_scope_response(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            token = Path(directory) / "token"
            token.write_text("fixture")
            post.return_value = httpx.Response(404, text="missing")
            with (
                patch.dict(
                    "os.environ",
                    {
                        "AKERNEL_IMAGE_RETENTION_URL": "http://127.0.0.1:9880",
                        "AKERNEL_IMAGE_RETENTION_TOKEN_FILE": str(token),
                    },
                    clear=True,
                ),
                self.assertRaisesRegex(BackendOperationError, "lifecycle route"),
            ):
                Retention.for_image("registry.test/team/export:latest")

    def test_explicit_temporary_writer_is_rejected_before_scheduling(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {
                    "AKERNEL_TOKEN": "fixture",
                    "AKERNEL_SERVER_ADDRESS": "http://localhost",
                },
                clear=True,
            ),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
            patch("akernel_sdk.sandbox.Sandbox") as factory,
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            post.return_value = httpx.Response(200, json={"managed": True})
            with self.assertRaisesRegex(ValueError, "temporary writer"):
                build_image(root, profile="team-writer")
            factory.assert_not_called()
            self.assertEqual(post.call_args.kwargs["json"], {"profile": "team-writer"})

    def test_default_endpoint_uses_only_the_tenant_credential_and_stays_on_origin(self):
        with (
            patch.dict(
                "os.environ",
                {
                    "AKERNEL_SERVER_ADDRESS": "http://127.0.0.1:9881",
                    "AKERNEL_TOKEN": "tenant",
                },
                clear=True,
            ),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            post.return_value = httpx.Response(200, json={"profile": "durable"})
            runtime = DockerRuntime.managed()
            self.assertEqual(runtime.profile, "durable")
            self.assertEqual(
                post.call_args.args,
                ("http://127.0.0.1:9881/api/akernel/v1/images/compose-runtime",),
            )
            self.assertEqual(
                post.call_args.kwargs["headers"], {"Authorization": "Bearer tenant"}
            )
            self.assertFalse(post.call_args.kwargs["follow_redirects"])
            post.return_value = httpx.Response(404, text="unknown route")
            with self.assertRaisesRegex(BackendOperationError, "lifecycle route"):
                Retention().request("begin")

    def test_command_timeout_preserves_partial_build_log_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            sandbox = MagicMock(id="owned-helper")
            failure = TimeoutException(
                "execution deadline",
                code="COMMAND_TIMEOUT",
                command_result=CommandResult("stdout", "stderr", None),
            )
            sandbox.commands.run.side_effect = failure
            with (
                patch("akernel_sdk.sandbox.Sandbox", return_value=sandbox),
                patch("akernel_sdk._managed_build.upload_context"),
                self.assertRaises(TimeoutException) as caught,
            ):
                build_image(root, profile="harbor-v1", log_path=root / "build.log")
            self.assertIs(caught.exception, failure)
            self.assertEqual((root / "build.log").read_text(), "stdoutstderr")
            sandbox.kill.assert_called_once()

    def test_partial_log_write_failure_cannot_replace_command_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            sandbox = MagicMock(id="owned-helper")
            failure = TimeoutException(
                "execution deadline", command_result=CommandResult("partial", "", None)
            )
            sandbox.commands.run.side_effect = failure
            with (
                patch("akernel_sdk.sandbox.Sandbox", return_value=sandbox),
                patch("akernel_sdk._managed_build.upload_context"),
                patch.object(Path, "write_text", side_effect=OSError("disk full")),
                self.assertRaises(TimeoutException) as caught,
            ):
                build_image(root, profile="harbor-v1", log_path=root / "build.log")
            self.assertIs(caught.exception, failure)
            if hasattr(failure, "add_note"):
                self.assertTrue(
                    any("partial build log" in note for note in failure.__notes__)
                )
            sandbox.kill.assert_called_once()

    def test_invalid_preparation_requests_fail_before_creating_a_sandbox(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            for options in (
                {"cpu_request": 0},
                {"cpu_request": True},
                {"memory_request": -1},
                {"memory_request": False},
                {"memory_request": 1.5},
            ):
                with (
                    self.subTest(options=options),
                    patch("akernel_sdk.sandbox.Sandbox") as factory,
                    patch("akernel_sdk._managed_build.Retention") as retention,
                ):
                    with self.assertRaisesRegex(
                        ValueError, "request must be a positive integer"
                    ):
                        build_image(root, **options)
                    factory.assert_not_called()
                    retention.assert_not_called()

    def test_preparation_requests_are_bounded_by_execution_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            for cpu_request, memory_request, expected in (
                (None, None, (1000, 2048)),
                (10, 64, (10, 64)),
                (2000, 64, (1000, 64)),
                (10, 4096, (10, 2048)),
                (2000, 4096, (1000, 2048)),
            ):
                sandbox = MagicMock()
                sandbox.commands.run.side_effect = RuntimeError("stop after admission")
                with self.subTest(
                    cpu_request=cpu_request, memory_request=memory_request
                ):
                    with (
                        patch(
                            "akernel_sdk.sandbox.Sandbox", return_value=sandbox
                        ) as factory,
                        self.assertRaisesRegex(RuntimeError, "stop after admission"),
                    ):
                        build_image(
                            root,
                            profile="harbor-v1",
                            cpu_request=cpu_request,
                            memory_request=memory_request,
                        )
                    options = factory.call_args.kwargs
                    self.assertEqual((options["cpu"], options["memory"]), expected)
                    self.assertEqual(
                        (options["cpu_limit"], options["mem_limit"]), (1000, 2048)
                    )
                    sandbox.kill.assert_called_once()

    def test_only_capability_name_is_submitted(self):
        options = DockerRuntime(profile="harbor-v1").sandbox_options()
        self.assertEqual(
            options, {"extra_config": {"managedRuntimeProfile": "harbor-v1"}}
        )
        self.assertNotIn("mounts", options)
        for value in ["../node", "http://node", ""]:
            with self.assertRaises(ValueError):
                DockerRuntime(profile=value)

    def test_context_archive_preserves_links_modes_and_empty_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "empty").mkdir()
            (root / "file").write_text("data")
            (root / "file").chmod(0o640)
            (root / "link").symlink_to("file")
            sandbox = MagicMock()

            def inspect(source, _target):
                with tarfile.open(source) as archive:
                    self.assertTrue(archive.getmember("./link").issym())
                    self.assertEqual(archive.getmember("./file").mode, 0o640)
                    self.assertTrue(archive.getmember("./empty").isdir())

            sandbox.files.copy_from_local.side_effect = inspect
            upload_context(sandbox, root, "/work/context")

    def test_image_build_needs_no_client_registry_or_node_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            sandbox = MagicMock()
            sandbox.id = "owned-builder"
            handle = {
                "reference": "private.test/task@sha256:" + "a" * 64,
                "image_process": {
                    "Env": ["MODE=native"],
                    "WorkingDir": "/app",
                    "User": "1000",
                    "Cmd": ["/bin/bash"],
                },
            }

            def execute(command, **_kwargs):
                return CommandResult(
                    stdout=json.dumps(handle)
                    if command == "cat /work/artifact.json"
                    else "",
                    stderr="",
                    exit_code=0,
                )

            sandbox.commands.run.side_effect = execute
            with (
                patch("akernel_sdk.sandbox.Sandbox", return_value=sandbox) as factory,
                patch("akernel_sdk._managed_build.Retention") as retention,
            ):
                with self.assertRaisesRegex(ValueError, "Omit profile"):
                    build_image(root, profile="team-build", ttl_seconds=60)
                factory.assert_not_called()
                retention.durable_image.assert_not_called()
                retention.durable_image.return_value = None
                result = build_image(root, profile="team-build")
                retention.assert_not_called()
                retention.durable_image.assert_called_once_with("team-build")
            self.assertIsNone(result.expires_at)
            self.assertEqual(
                factory.call_args.kwargs["extra_config"],
                {"managedRuntimeProfile": "team-build"},
            )
            self.assertNotIn("mounts", factory.call_args.kwargs)
            self.assertNotIn("image", factory.call_args.kwargs)
            self.assertEqual(result.envs, {"MODE": "native"})
            self.assertEqual(result.cwd, "/app")
            self.assertTrue(result.has_startup_command)
            sandbox.kill.assert_called_once()

    def test_ephemeral_build_registers_plan_before_push_and_returns_expiry(self):
        repository = "registry.test/builds/" + "c" * 32 + "/service-0"
        tag = "build-" + "e" * 32
        reference = repository + "@sha256:" + "a" * 64
        builder = MagicMock()
        retention = MagicMock()
        retention.request.side_effect = [
            {"id": "e" * 32, "tag": tag, "profile": "managed-build-b"},
            {},
            {"expires_at": 1750, "pressure_evictable": True},
        ]
        files = iter([{"tag": repository + ":" + tag}, {"reference": reference}])

        def execute(command, **_kwargs):
            if "image-build" in command and "--plan-only" not in command:
                self.assertEqual(retention.request.call_args.args, ("plan",))
            body = ""
            if command == "cat /work/artifact.json":
                body = json.dumps(next(files))
            return CommandResult(body, "", 0)

        builder.commands.run.side_effect = execute
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk.sandbox.Sandbox", return_value=builder) as factory,
            patch("akernel_sdk._managed_build.Retention", return_value=retention),
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            result = build_image(
                root,
                ttl_seconds=750,
                cpu_request=2000,
                memory_request=4096,
            )
        self.assertEqual(result.expires_at, 1750)
        self.assertTrue(result.pressure_evictable)
        self.assertEqual(
            (factory.call_args.kwargs["cpu"], factory.call_args.kwargs["memory"]),
            (1000, 2048),
        )
        self.assertEqual(
            factory.call_args.kwargs["extra_config"],
            {"managedRuntimeProfile": "managed-build-b"},
        )
        self.assertEqual(
            retention.request.call_args_list,
            [
                call("begin", ttl_seconds=750),
                call("plan", publication="e" * 32, tag=repository + ":" + tag),
                call("commit", publication="e" * 32, reference=reference),
            ],
        )
        builder.kill.assert_called_once()

    def test_negotiated_receipt_preserves_defaults_and_never_replays_a_solve(self):
        for server, helper, lost in [
            (True, True, False),
            (True, False, False),
            (False, True, False),
            (True, True, True),
        ]:
            with self.subTest(server=server, helper=helper, lost=lost):
                self._check_build_receipt(server, helper, lost)

    def _check_build_receipt(self, server, helper, lost):
        repository = "registry.test/builds/" + "c" * 32 + "/service-0"
        tag = "build-" + "e" * 32
        reference = repository + "@sha256:" + "a" * 64
        defaults = {
            "Env": ["MODE=new"],
            "User": "1001",
            "WorkingDir": "/app",
            "Cmd": ["run"],
        }
        builder = MagicMock()
        retention = MagicMock()
        new = server and helper
        plan = {"tag": repository + ":" + tag, "reference_only": helper}
        artifact = {"reference": reference}
        receipt = {"expires_at": 1750}
        if new:
            receipt["image_process"] = defaults
        else:
            artifact["image_process"] = defaults
        files = iter([plan, artifact])
        solves = []

        def execute(command, **kwargs):
            if "image-build" in command and "--plan-only" not in command:
                self.assertEqual(retention.request.call_args.args, ("plan",))
                solves.append(command)
            body = (
                json.dumps(next(files))
                if command == "cat /work/artifact.json"
                else ""
            )
            return CommandResult(body, "", 0)

        builder.commands.run.side_effect = execute
        retention.request.side_effect = [
            {
                "profile": "writer",
                "id": "e" * 32,
                "tag": tag,
                "commit_image_process": server,
            },
            {},
            RuntimeError("lost commit reply") if lost else receipt,
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk.sandbox.Sandbox", return_value=builder),
            patch(
                "akernel_sdk._managed_build.Retention", return_value=retention
            ),
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            if lost:
                with self.assertRaisesRegex(RuntimeError, "lost commit reply"):
                    build_image(root)
            else:
                built = build_image(root)
                self.assertEqual(
                    built,
                    BuiltImage(
                        reference, {"MODE": "new"}, "/app", "1001", True, 1750
                    ),
                )
        self.assertEqual(len(solves), 1)
        self.assertEqual("--reference-only" in solves[0], new)
        self.assertEqual(retention.request.call_args.args, ("commit",))
        self.assertEqual(
            retention.request.call_args.kwargs.get("include_image_process"),
            True if new else None,
        )
        builder.kill.assert_called_once()

    def test_build_helper_header_preserves_old_begin_payload(self):
        with (
            patch.dict(
                "os.environ",
                {
                    "AKERNEL_TOKEN": "fixture",
                    "AKERNEL_SERVER_ADDRESS": "https://test",
                },
                clear=True,
            ),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            for verify in ("0", "1"):
                with patch.dict("os.environ", {"AKERNEL_VERIFY_TLS": verify}):
                    post.return_value = httpx.Response(
                        200, json={"id": "pub", "build_helper": {"version": 1}}
                    )
                    Retention().request("begin", ttl_seconds=60)
                    headers = post.call_args.kwargs["headers"]
                    self.assertEqual("Akernel-Build-Helper" in headers, verify == "1")
                    self.assertEqual(
                        "Akernel-Ordinary-Placement" in headers, verify == "1"
                    )
                    if verify == "1":
                        self.assertEqual(headers["Akernel-Ordinary-Placement"], "2")
                    self.assertEqual(post.call_args.kwargs["json"], {"ttl_seconds": 60})

    def test_accepts_build_helper_handles_missing_address_without_masking_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "retention-token"
            token.write_text("private-token")
            base_env = {
                "AKERNEL_IMAGE_RETENTION_URL": "http://127.0.0.1:8098",
                "AKERNEL_IMAGE_RETENTION_TOKEN_FILE": str(token),
                "AKERNEL_VERIFY_TLS": "true",
            }
            with (
                patch.dict("os.environ", base_env, clear=True),
                patch("akernel_sdk._ephemeral_images.httpx.post") as post,
            ):
                self.assertFalse(Retention.accepts_build_helper())
                post.return_value = httpx.Response(200, json={"id": "pub"})
                Retention().request("begin", ttl_seconds=60)
                headers = post.call_args.kwargs["headers"]
                self.assertNotIn("Akernel-Build-Helper", headers)
                self.assertNotIn("Akernel-Ordinary-Placement", headers)
            with patch.dict(
                "os.environ",
                {**base_env, "AKERNEL_SERVER_ADDRESS": "   "},
                clear=True,
            ):
                self.assertFalse(Retention.accepts_build_helper())
            with (
                patch.dict(
                    "os.environ",
                    {**base_env, "AKERNEL_VERIFY_TLS": "invalid"},
                    clear=True,
                ),
                self.assertRaises(ValueError),
            ):
                Retention.accepts_build_helper()
            with (
                patch.dict(
                    "os.environ",
                    {**base_env, "AKERNEL_SERVER_ADDRESS": "https://$UNEXPANDED"},
                    clear=True,
                ),
                self.assertRaises(RuntimeError),
            ):
                Retention.accepts_build_helper()

    def test_explicit_image_negotiation_checks_alias_tls_and_legacy_response(self):
        offer = {
            "id": "b" * 32, "tag": "build-" + "b" * 32, "profile": "writer",
            "commit_image_process": True, "build_helper": {},
        }
        with (
            patch.dict("os.environ", {
                "AKERNEL_TOKEN": "unit",
                "AKERNEL_SERVER_ADDRESS": "https://api.test",
            }, clear=True),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
            patch.object(Retention, "accepts_build_helper", return_value=True) as tls,
        ):
            post.return_value = httpx.Response(200, json={"managed": False})
            self.assertIsNone(Retention.durable_image("writer"))
            self.assertEqual(post.call_args.kwargs["json"], {"profile": "writer"})
            self.assertIn("Akernel-Durable-Image", post.call_args.kwargs["headers"])
            self.assertEqual(
                post.call_args.kwargs["headers"].get("Akernel-Ordinary-Placement"), "2"
            )
            post.return_value = httpx.Response(
                200, json={"managed": False, "durable_image": offer}
            )
            self.assertEqual(Retention.durable_image("writer")[1], offer)
            with self.assertRaises(ValueError):
                Retention.durable_image("other")
            tls.return_value = False
            with self.assertRaises(ValueError):
                Retention.durable_image("writer")
            self.assertNotIn("Akernel-Durable-Image", post.call_args.kwargs["headers"])

    def test_durable_outcome_does_not_fallback_or_open_a_temporary_reservation(self):
        for fault in (None, "open", "close", "repository", "receipt", "process"):
            with self.subTest(fault=fault):
                self._durable_outcome(fault)

    def _durable_outcome(self, fault):
        identity = "b" * 32
        tag = "build-" + identity
        repository = f"registry.test/writer/{identity}/service-0"
        reference = repository + "@sha256:" + "3" * 64
        endpoint = "tcp://worker.test:1234"
        helper = SimpleNamespace(image="tool", node_id="node", storage_mb=2048,
                                 repository=repository, endpoint=endpoint)
        offer = {"id": identity, "tag": tag, "profile": "writer",
                 "build_helper": {}, "commit_image_process": True}
        client = MagicMock()
        client.request.side_effect = [
            TimeoutError() if fault == "open" else {
                "endpoint": endpoint,
                "repository": repository.replace("/writer/", "/other/")
                if fault == "repository" else repository,
            },
            TimeoutError() if fault == "close" else {
                "reference": "" if fault == "receipt" else reference,
                "image_process": {"Cmd": "bad" if fault == "process" else ["ls"]},
            },
        ]
        sandbox = MagicMock(id="instance")
        outputs = iter([{"tag": repository + ":" + tag, "reference_only": True},
                        {"reference": reference, "image_process": {"User": "guest"}}])
        solves = []

        def execute(command, **kwargs):
            if "image-build" in command and "--plan-only" not in command:
                self.assertIn("--single-attempt", command)
                self.assertIn("--reference-only", command)
                solves.append(command)
            data = (
                json.dumps(next(outputs))
                if command == "cat /work/artifact.json" else ""
            )
            return CommandResult(data, "", 0)

        sandbox.commands.run.side_effect = execute
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk._managed_build.Retention.durable_image",
                  return_value=(client, offer)),
            patch("akernel_sdk._managed_build._BuildHelper.from_publication",
                  return_value=helper),
            patch("akernel_sdk.sandbox.Sandbox", return_value=sandbox) as factory,
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch")
            if fault:
                with self.assertRaises((ValueError, TimeoutError)):
                    build_image(root, profile="writer")
            else:
                self.assertEqual(build_image(root, profile="writer"),
                                 BuiltImage(reference, {}, has_startup_command=True))
        factory.assert_called_once()
        sandbox.kill.assert_called_once()
        self.assertNotIn("extra_config", factory.call_args.kwargs)
        self.assertEqual(len(solves), int(fault not in ("open", "repository")))
        calls = client.request.call_args_list
        self.assertEqual([c.args for c in calls], [("compose-runtime",)] * 2)
        phases = [c.kwargs["phase"] for c in calls]
        self.assertEqual(phases, ["open-build", "close-build"])
        self.assertEqual("reference" in calls[1].kwargs, bool(solves))

    def test_ordinary_build_helper_v2_admits_without_legacy_profile_label(self):
        identity = "a" * 32
        image = "registry.test/tools/builder@sha256:" + "d" * 64
        endpoint = "tcp://worker.test:1234"
        repository = f"registry.test/builds/{identity}/service-0"
        tag = f"build-{identity}"
        base_pub = {
            "id": identity,
            "profile": "writer",
            "tag": tag,
            "commit_image_process": True,
            "build_helper": {
                "version": 2,
                "image": image,
                "node_id": "assigned-node",
                "storage_mb": 3072,
                "endpoint": endpoint,
                "repository": repository,
            },
        }
        from akernel_sdk._managed_build import _BuildHelper

        cases = [
            (
                "ok",
                f"{image} 3072",
                {"Disk": 20000.0},
                {"Disk": 10000.0},
                True,
            ),
            (
                "legacy_tool_without_budget",
                image,
                {"Disk": 20000.0},
                {"Disk": 10000.0},
                False,
            ),
            (
                "budget_mismatch",
                f"{image} 2048",
                {"Disk": 20000.0},
                {"Disk": 10000.0},
                False,
            ),
            (
                "low_allocatable_disk",
                f"{image} 3072",
                {"Disk": 20000.0},
                {"Disk": 2048.0},
                False,
            ),
            (
                "low_capacity_disk",
                f"{image} 3072",
                {"Disk": 2048.0},
                {"Disk": 20000.0},
                False,
            ),
            (
                "missing_disk",
                f"{image} 3072",
                {},
                {},
                False,
            ),
            (
                "bool_disk",
                f"{image} 3072",
                {"Disk": True},
                {"Disk": True},
                False,
            ),
            (
                "nan_disk",
                f"{image} 3072",
                {"Disk": float("nan")},
                {"Disk": 20000.0},
                False,
            ),
        ]
        for name, tool_label, cap, alloc, expected in cases:
            with self.subTest(case=name):
                node = SimpleNamespace(
                    id="assigned-node",
                    status=0,
                    capacity=cap,
                    allocatable=alloc,
                    labels={
                        "AKERNEL_BUILD_HELPER_IMAGE_V1": [tool_label],
                        "AKERNEL_BUILD_ENDPOINT_V1": [endpoint],
                    },
                )
                with patch("akernel_sdk._resources.resources", return_value=[node]):
                    if expected:
                        spec = _BuildHelper.from_publication(base_pub)
                        self.assertEqual(
                            (spec.image, spec.storage_mb, spec.node_id),
                            (image, 3072, "assigned-node"),
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "No ready build helper"
                        ):
                            _BuildHelper.from_publication(base_pub)

    def test_ordinary_build_helper(self):
        for failure in (
            None,
            "label",
            "floor",
            "version",
            "endpoint",
            "offer",
            "plan",
            "commit",
        ):
            with self.subTest(failure=failure):
                self._exercise_ordinary_helper(failure)

    def _exercise_ordinary_helper(self, failure):
        identity = "a" * 32
        image = "registry.test/tools/builder@sha256:" + "d" * 64
        endpoint = "tcp://worker.test:1234"
        repository = f"registry.test/builds/{identity}/service-0"
        tag = f"build-{identity}"
        output = repository + "@sha256:" + "2" * 64
        reservation = {
            "id": identity,
            "profile": "writer",
            "tag": tag,
            "commit_image_process": True,
            "build_helper": {
                "version": 3 if failure == "version" else 1,
                "image": image,
                "node_id": "assigned-node",
                "storage_mb": 2048,
                "endpoint": endpoint,
                "repository": repository,
            },
        }
        node = SimpleNamespace(
            id="assigned-node",
            status=0,
            labels={
                "AKERNEL_BUILD_HELPER_IMAGE_V1": [] if failure == "label" else [image],
                "AKERNEL_BUILD_ENDPOINT_V1": []
                if failure == "endpoint"
                else [endpoint],
                "AKERNEL_RUNTIME_PROFILE_writer": [
                    "4096" if failure == "floor" else "2048"
                ],
            },
        )
        retention = MagicMock()
        retention.accepts_build_helper.return_value = failure != "offer"
        retention.request.side_effect = [
            reservation,
            {},
            ConnectionError("lost reply")
            if failure == "commit"
            else {
                "expires_at": 100,
                "image_process": {"User": "1001"},
            },
        ]
        helper = MagicMock()
        artifacts = iter(
            [
                {"tag": repository + ":" + tag, "reference_only": failure != "plan"},
                {"reference": output},
            ]
        )
        solves = []

        def execute(command, **_kwargs):
            if "image-build" in command:
                self.assertIn("--profile /work/build-session.json", command)
                if "--plan-only" not in command:
                    self.assertEqual(retention.request.call_args.args, ("plan",))
                    self.assertIn("--reference-only", command)
                    solves.append(command)
            body = (
                json.dumps(next(artifacts))
                if command == "cat /work/artifact.json"
                else ""
            )
            return CommandResult(body, "", 0)

        helper.commands.run.side_effect = execute
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk._resources.resources", return_value=[node]),
            patch("akernel_sdk._managed_build.Retention", return_value=retention),
            patch("akernel_sdk.sandbox.Sandbox", return_value=helper) as factory,
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch")
            if failure:
                with self.assertRaises(
                    ConnectionError if failure == "commit" else ValueError
                ):
                    build_image(root)
            else:
                self.assertEqual(
                    build_image(root), BuiltImage(output, {}, None, "1001", False, 100)
                )

        if failure in {"label", "floor", "version", "endpoint", "offer"}:
            factory.assert_not_called()
        else:
            options = factory.call_args.kwargs
            self.assertEqual(options["name"], tag)
            self.assertEqual(options["image"], image)
            self.assertEqual(options["node_id"], node.id)
            self.assertEqual(options["storage_mb"], options["storage_limit_mb"])
            self.assertNotIn("extra_config", options)
            helper.kill.assert_called_once()
        self.assertEqual(len(solves), int(failure in {None, "commit"}))
        if not solves:
            retention.request.assert_called_with("cancel-build", publication=identity)

    def test_capacity_rejection_precedes_preparation_sandbox(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            token = root / "token"
            token.write_text("fixture-token")
            response = httpx.Response(
                503,
                json={
                    "error": "Registry is busy",
                    "code": "REGISTRY_CAPACITY_UNAVAILABLE",
                },
            )
            with (
                patch.dict(
                    "os.environ",
                    {
                        "AKERNEL_IMAGE_RETENTION_URL": "http://127.0.0.1:8098",
                        "AKERNEL_IMAGE_RETENTION_TOKEN_FILE": str(token),
                    },
                ),
                patch(
                    "akernel_sdk._ephemeral_images.httpx.post", return_value=response
                ),
                patch("akernel_sdk.sandbox.Sandbox") as builder,
                self.assertRaises(ServiceBusyException) as caught,
            ):
                build_image(root)
        self.assertEqual(caught.exception.outcome, "not_started")
        self.assertEqual(caught.exception.code, "REGISTRY_CAPACITY_UNAVAILABLE")
        builder.assert_not_called()

    def test_preparation_failure_releases_reservation_and_preserves_error(self):
        publication = "e" * 32
        retention = MagicMock()
        retention.request.side_effect = [
            {
                "id": publication,
                "profile": "managed-build-a",
                "prepare_until": 1500,
            },
            {},
        ]
        failed = TimeoutException("preparation timed out")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk._managed_build.Retention", return_value=retention),
            patch("akernel_sdk.sandbox.Sandbox", side_effect=failed),
            self.assertRaises(TimeoutException) as caught,
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            build_image(root)
        self.assertIs(caught.exception, failed)
        self.assertEqual(
            retention.request.call_args_list,
            [
                call("begin", ttl_seconds=None),
                call("cancel-build", publication=publication),
            ],
        )

    def test_failed_reservation_cleanup_without_capacity_controller(self):
        retention = MagicMock()
        cleanup = ConnectionError("ledger unavailable")
        retention.request.side_effect = [
            {"id": "reservation", "profile": "writer"},
            cleanup,
        ]
        failed = TimeoutException("builder did not start")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk._managed_build.Retention", return_value=retention),
            patch("akernel_sdk.sandbox.Sandbox", side_effect=failed),
            self.assertRaises(TimeoutException) as caught,
        ):
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            build_image(root)
        self.assertIs(caught.exception, failed)
        retention.request.assert_called_with("cancel-build", publication="reservation")
        self.assertEqual(failed.cleanup_errors, (cleanup,))

    def test_effective_empty_and_nonempty_image_startup(self):
        for process, expected in [
            ({}, False),
            ({"Entrypoint": [], "Cmd": None}, False),
            ({"Entrypoint": None, "Cmd": []}, False),
            ({"Entrypoint": ["/server"], "Cmd": []}, True),
            ({"Entrypoint": [], "Cmd": ["/bin/bash"]}, True),
        ]:
            with (
                self.subTest(process=process),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                (root / "Dockerfile").write_text("FROM scratch\nENTRYPOINT []\n")
                sandbox = MagicMock()
                handle = {
                    "reference": "private.test/task@sha256:" + "a" * 64,
                    "image_process": process,
                }

                def execute(command, _handle=handle, **_kwargs):
                    return CommandResult(
                        stdout=json.dumps(_handle)
                        if command == "cat /work/artifact.json"
                        else "",
                        stderr="",
                        exit_code=0,
                    )

                sandbox.commands.run.side_effect = execute
                with patch("akernel_sdk.sandbox.Sandbox", return_value=sandbox):
                    result = build_image(root, profile="harbor-v1")
                self.assertIs(result.has_startup_command, expected)
                sandbox.kill.assert_called_once()

    def test_failed_build_retains_primary_error_and_cleanup_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dockerfile").write_text("FROM scratch\n")
            sandbox = MagicMock()
            sandbox.id = "owned-builder"
            primary = RuntimeError("upstream build failed")

            def execute(command, **_kwargs):
                if "image-build" in command:
                    raise primary
                return CommandResult(stdout="", stderr="", exit_code=0)

            sandbox.commands.run.side_effect = execute
            sandbox.kill.side_effect = RuntimeError("cleanup unavailable")
            with (
                patch("akernel_sdk.sandbox.Sandbox", return_value=sandbox),
                self.assertRaises(RuntimeError) as error,
            ):
                build_image(root, profile="harbor-v1")
            self.assertIs(error.exception, primary)
            self.assertTrue(getattr(error.exception, "cleanup_errors", ()))


if __name__ == "__main__":
    unittest.main()
