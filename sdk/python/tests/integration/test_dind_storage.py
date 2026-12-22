"""Run against a DinD-enabled node with a Docker guest and a BusyBox image."""

import os
import shlex
import unittest
from concurrent.futures import ThreadPoolExecutor

from akernel_sdk import DockerRuntime, Sandbox


@unittest.skipUnless(
    os.getenv("AKERNEL_RUN_DIND_TESTS") == "1", "enable native DinD tests"
)
class DinDStorageTest(unittest.TestCase):
    def command(self, sandbox, script):
        result = sandbox.commands.run(
            shlex.join(["sh", "-ec", script]), timeout=120, check=True
        )
        return result.stdout.strip()

    def test_shared_quota_and_parallel_restore(self):
        runtime = DockerRuntime()
        options = runtime.sandbox_options()
        self.assertEqual(options, {"extra_config": {"dind": True}})
        source = Sandbox.create(
            image=os.environ["AKERNEL_TEST_DIND_IMAGE"],
            runtime="runsc",
            storage_mb=512,
            storage_limit_mb=512,
            **options,
        )
        self.addCleanup(source.kill)
        runtime.start(source)
        inner = shlex.quote(os.environ["AKERNEL_TEST_NATIVE_IMAGE"])
        self.command(
            source,
            f"""
            docker run -d --name live --entrypoint /bin/busybox {inner} sleep 600
            docker exec live /bin/busybox dd if=/dev/zero of=/pad bs=1048576 count=300
            dd if=/dev/zero of=/pad bs=1048576 count=80
            """,
        )
        # The container can exceed half the budget. Both mounts report the
        # same remaining capacity, including writes from the other tree.
        check = """
            test "$(docker info --format '{{.Driver}}')" = akernel
            test "$(docker exec live /bin/busybox stat -c%s /pad)" = 314572800
            test "$(stat -c%s /pad)" = 83886080
            stat -f -c '%b %a %S' / /var/lib/akernel-image-snapshots
        """

        def verify(sandbox):
            root, upper = self.command(sandbox, check).splitlines()
            self.assertEqual(root, upper)
            blocks, free, size = map(int, root.split())
            self.assertEqual(blocks * size, 512 << 20)
            self.assertLessEqual(free * size, 132 << 20)

        verify(source)
        snapshot = source.create_snapshot()
        self.addCleanup(Sandbox.delete_snapshot, snapshot)

        def restore():
            sandbox = Sandbox.from_snapshot(snapshot, **options)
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
