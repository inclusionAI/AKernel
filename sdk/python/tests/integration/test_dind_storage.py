"""Run against a DinD-enabled node with a Docker guest and a BusyBox image."""

import json
import os
import shlex
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from akernel_sdk import ComposeProject, DockerRuntime, Sandbox


@unittest.skipUnless(
    os.getenv("AKERNEL_RUN_DIND_TESTS") == "1", "enable native DinD tests"
)
class DinDStorageTest(unittest.TestCase):
    def command(self, sandbox, script):
        result = sandbox.commands.run(
            shlex.join(["sh", "-ec", script]), timeout=120, check=True
        )
        return result.stdout.strip()

    def test_native_compose_keeps_the_running_service_on_restore(self):
        extra = {"dind": True, "dockerStorageMB": 512}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            context = root / "project"
            context.mkdir()
            service_config = {
                "image": os.environ["AKERNEL_TEST_NATIVE_IMAGE"],
                "entrypoint": ["/bin/busybox", "sleep", "600"],
            }
            (context / "included.json").write_text(
                json.dumps({"services": {"extra": service_config}})
            )
            project = ComposeProject.prepare(
                context,
                base={
                    "include": ["included.json"],
                    "services": {
                        "main": service_config,
                        "disabled": {**service_config, "profiles": ["manual"]},
                    },
                },
                output_dir=root / "prepared",
            )
            source = Sandbox.create(
                image=os.environ["AKERNEL_TEST_DIND_IMAGE"],
                runtime="runsc",
                storage_mb=256,
                extra_config=extra,
            )
            self.addCleanup(source.kill)
            project.start_runtime(source)
            project.pull()
            project.up()
            identity = project.service("extra").identity()
            descriptor = project.descriptor
            self.assertCountEqual(descriptor["services"], ["main", "extra"])
            snapshot = source.create_snapshot()
            self.addCleanup(Sandbox.delete_snapshot, snapshot)
            source.kill(delete_remote=True, require_confirmation=True)
            restored = Sandbox.from_snapshot(snapshot, extra_config=extra)
            self.addCleanup(restored.kill)
            attached = ComposeProject.attach(restored, descriptor)
            self.assertEqual(attached.service("main").name, "main")
            with self.assertRaisesRegex(ValueError, "Unknown Compose service"):
                attached.service("disabled")
            service = attached.service("extra")
            self.assertEqual(service.identity(), identity)
            self.assertEqual(service.exec("echo restored").stdout.strip(), "restored")

    def test_independent_quotas_and_parallel_restore(self):
        extra = {"dind": True, "dockerStorageMB": 384, "enableKVM": False}
        source = Sandbox.create(
            image=os.environ["AKERNEL_TEST_DIND_IMAGE"],
            runtime="runsc",
            storage_mb=128,
            extra_config=extra,
        )
        self.addCleanup(source.kill)
        DockerRuntime().start(source)
        inner = shlex.quote(os.environ["AKERNEL_TEST_NATIVE_IMAGE"])
        self.command(
            source,
            f"""
            docker run -d --name live --entrypoint /bin/busybox {inner} sleep 600
            docker exec live /bin/busybox dd if=/dev/zero of=/pad bs=1048576 count=300
            dd if=/dev/zero of=/pad bs=1048576 count=80
            """,
        )
        check = """
            test "$(docker info --format '{{.Driver}}')" = akernel
            test "$(docker exec live /bin/busybox stat -c%s /pad)" = 314572800
            test "$(stat -c%s /pad)" = 83886080
            stat -f -c '%b %a %S' / /var/lib/akernel-image-snapshots
        """

        def verify(sandbox):
            root, upper = self.command(sandbox, check).splitlines()
            for row, capacity, written in ((root, 128, 80), (upper, 384, 300)):
                blocks, free, size = map(int, row.split())
                self.assertEqual(blocks * size, capacity << 20)
                self.assertLessEqual(free * size, (capacity - written) << 20)

        verify(source)
        snapshot = source.create_snapshot()
        self.addCleanup(Sandbox.delete_snapshot, snapshot)

        def restore():
            sandbox = Sandbox.from_snapshot(snapshot, extra_config=extra)
            self.addCleanup(sandbox.kill)
            verify(sandbox)
            return sandbox

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(restore) for _ in range(2)]
            instances = [source, *(future.result() for future in futures)]
        # Write every copy before reading any back, including the live source.
        for i, sandbox in enumerate(instances):
            self.command(
                sandbox,
                f"echo {i} >/owner; "
                f"docker exec live /bin/busybox sh -c 'echo {i} >/owner'",
            )
        for i, sandbox in enumerate(instances):
            self.assertEqual(
                self.command(
                    sandbox, "cat /owner; docker exec live /bin/busybox cat /owner"
                ),
                f"{i}\n{i}",
            )
