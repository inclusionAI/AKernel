"""Opt-in named OCI/Nydus images on one dedicated linux/amd64 runsc worker.

The test registry must be reachable from the SDK, worker and sandbox. See the
named Docker images section of the SDK README for the fixture contract.
"""

import os
import shlex
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path

from akernel_sdk import (
    DockerImagePreparationError,
    DockerRuntime,
    Sandbox,
    prepare_docker_images,
)


@unittest.skipUnless(
    os.getenv("AKERNEL_RUN_DOCKER_IMAGE_TESTS") == "1",
    "enable named Docker image tests",
)
class DockerImagesIntegrationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name)
        self.bridge = Path(os.environ["AKERNEL_TEST_IMAGE_BRIDGE_BINARY"])
        self.outer = os.environ["AKERNEL_TEST_DIND_IMAGE"]
        self.alias = os.environ["AKERNEL_TEST_DOCKER_ALIAS"]
        self.native = os.environ["AKERNEL_TEST_NATIVE_IMAGE"]
        self.marker = os.environ["AKERNEL_TEST_IMAGE_MARKER"]

    def plan(self, ref):
        return prepare_docker_images(
            {self.alias: ref}, output_dir=self.output, bridge_binary=self.bridge
        )

    def sandbox(self, runtime, *, node_id=None):
        return Sandbox(
            image=self.outer,
            cpu=1000,
            memory=2048,
            storage_mb=4096,
            idle_timeout=900,
            schedule_timeout=180,
            **runtime.sandbox_options(node_id=node_id),
        )

    def docker(self, sandbox, *args, success=True):
        result = sandbox.commands.run(
            shlex.join(["docker", *args]), timeout=90, check=success
        )
        if not success:
            self.assertIsNotNone(result.exit_code)
            self.assertNotEqual(result.exit_code, 0, result.stdout)
        return (result.stdout + result.stderr).strip()

    def check_alias(self, sandbox, ref):
        self.assertEqual(
            self.docker(
                sandbox,
                "image",
                "inspect",
                "--format",
                "{{.Descriptor.Digest}}",
                self.alias,
            ),
            ref.split("@")[1],
        )
        self.assertEqual(
            self.docker(sandbox, "run", "--rm", "--pull=never", self.alias), self.marker
        )

    def exercise_prepared_image(self, ref, *, node_id=None):
        runtime = DockerRuntime(images=self.plan(ref), bridge_binary=self.bridge)
        with ExitStack() as second_owner:
            started = time.monotonic()
            with self.sandbox(runtime, node_id=node_id) as first:
                runtime.start(first)
                print(
                    f"{ref} first sandbox {first.id} verified "
                    f"in {time.monotonic() - started:.3f}s",
                    flush=True,
                )
                self.check_alias(first, ref)
                self.docker(first, "tag", self.alias, "private-copy:only-here")
                self.docker(
                    first,
                    "run",
                    "--name",
                    "writer",
                    "--entrypoint",
                    "/bin/sh",
                    self.alias,
                    "-c",
                    "echo private > /private && test -s /private",
                )
                self.assertIn("/private", self.docker(first, "diff", "writer"))
                started = time.monotonic()
                second = second_owner.enter_context(
                    self.sandbox(runtime, node_id=node_id)
                )
                runtime.start(second)
                print(
                    f"{ref} second sandbox {second.id} verified "
                    f"in {time.monotonic() - started:.3f}s",
                    flush=True,
                )
                self.check_alias(second, ref)
                self.docker(
                    second, "image", "inspect", "private-copy:only-here", success=False
                )
                self.docker(second, "container", "inspect", "writer", success=False)
                self.docker(
                    second,
                    "run",
                    "--rm",
                    "--pull=never",
                    "--entrypoint",
                    "/bin/sh",
                    self.alias,
                    "-c",
                    "test ! -e /private",
                )
            self.check_alias(second, ref)
            missing = self.docker(second, "pull", self.alias, success=False).lower()
            self.assertRegex(missing, "manifest unknown|manifest_unknown|not found")
            self.check_alias(second, ref)
            self.docker(
                second, "run", "--rm", "--pull=never", self.native, success=False
            )
            self.docker(second, "pull", self.native)
            self.assertEqual(
                self.docker(second, "run", "--rm", "--pull=never", self.native),
                self.marker,
            )

    def test_ordinary_oci_image(self):
        self.exercise_prepared_image(os.environ["AKERNEL_TEST_PREBUILT_OCI"])

    def test_prebuilt_nydus_image(self):
        self.exercise_prepared_image(os.environ["AKERNEL_TEST_PREBUILT_NYDUS"])

    @unittest.skipUnless(
        os.getenv("AKERNEL_TEST_PREBUILT_NYDUS_V6"),
        "requires a native RAFS v6 fixture and an upgraded worker",
    )
    def test_prebuilt_rafs_v6_image(self):
        self.exercise_prepared_image(
            os.environ["AKERNEL_TEST_PREBUILT_NYDUS_V6"],
            node_id=os.getenv("AKERNEL_TEST_RAFS_V6_NODE_ID") or None,
        )

    def test_mixed_batch_and_short_name(self):
        refs = {
            self.alias: os.environ["AKERNEL_TEST_PREBUILT_OCI"],
            "local-marker": os.environ["AKERNEL_TEST_PREBUILT_NYDUS"],
        }
        plan = prepare_docker_images(
            refs, output_dir=self.output, bridge_binary=self.bridge
        )
        runtime = DockerRuntime(images=plan, bridge_binary=self.bridge)
        with self.sandbox(runtime) as sandbox:
            runtime.start(sandbox)
            self.check_alias(sandbox, refs[self.alias])
            self.assertEqual(
                self.docker(
                    sandbox,
                    "image",
                    "inspect",
                    "--format",
                    "{{.Descriptor.Digest}}",
                    "local-marker",
                ),
                refs["local-marker"].split("@")[1],
            )
            self.assertEqual(
                self.docker(sandbox, "run", "--rm", "--pull=never", "local-marker"),
                self.marker,
            )

    def test_failed_registration(self):
        ref = os.environ["AKERNEL_TEST_PREBUILT_OCI"]
        plan = prepare_docker_images(
            {
                self.alias: ref,
                "healthy:latest": os.environ["AKERNEL_TEST_PREBUILT_NYDUS"],
            },
            output_dir=self.output,
            bridge_binary=self.bridge,
        )
        # Simulate corrupted metadata in transit, after client-side validation.
        config = next(
            i["config"]["digest"] for i in plan.images if i["reference"] == ref
        )
        (plan.directory / (config.replace(":", "-") + ".json")).write_text("{}")
        runtime = DockerRuntime(images=plan, bridge_binary=self.bridge)
        with self.sandbox(runtime) as sandbox:
            with self.assertRaises(DockerImagePreparationError) as failure:
                runtime.start(sandbox)
            self.assertEqual(failure.exception.stage, "registration")
            self.assertEqual(failure.exception.images, (self.alias,))
            self.assertIn(ref, str(failure.exception))
            with self.assertRaises(DockerImagePreparationError) as repeated:
                runtime.start(sandbox)
            self.assertEqual(repeated.exception.stage, "startup")

    def test_baseline_without_preparation(self):
        with Sandbox.create(
            image=self.outer,
            cpu=1000,
            memory=2048,
            storage_mb=4096,
            idle_timeout=900,
            schedule_timeout=180,
            extra_config={"dind": True, "dockerStorageMB": 1024},
        ) as sandbox:
            DockerRuntime().start(sandbox)
            self.docker(sandbox, "pull", self.native)
            self.assertEqual(
                self.docker(sandbox, "run", "--rm", "--pull=never", self.native),
                self.marker,
            )
