#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Opt-in SDK checks for a disposable worker with a local view of its storage.

Run against a single worker or set AKERNEL_TEST_NODE_ID. The test leaves its
unique subtree in place so the operator can check retention after teardown.
"""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import threading
import unittest
import uuid

ENABLED = os.environ.get("AKERNEL_TEST_HOSTPATH_ROOTS") == "1"


@unittest.skipUnless(ENABLED, "requires an explicitly configured disposable worker")
class HostPathRootsLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["AKERNEL_TEST_HOSTPATH_ROOT"])
        view = Path(os.environ["AKERNEL_TEST_HOSTPATH_VIEW"])
        if not root.is_absolute() or root == Path("/") or not view.is_absolute() or not view.is_dir():
            raise ValueError("provide an absolute worker storage root and an existing local view")
        case = "hostpath-" + uuid.uuid4().hex
        cls.source = root / case
        cls.view = view / case
        cls.spec = dict(runtime="runsc", image=os.environ.get("AKERNEL_TEST_IMAGE", "python:3.12-slim"),
                        cpu=1000, memory=1024)
        if os.environ.get("AKERNEL_TEST_NODE_ID"):
            cls.spec["node_id"] = os.environ["AKERNEL_TEST_NODE_ID"]
        print(f"Checking retained data at {cls.view}", flush=True)

    def sandbox(self, relative, create=True, read_only=False):
        from akernel_sdk import Mount, Sandbox

        args = {} if create is None else {"create_if_missing": create}
        mount = Mount(host_path=str(self.source / relative), target="/app/logs",
                      read_only=read_only, **args)
        return Sandbox(mounts=[mount], **self.spec)

    def run_command(self, relative, command, **options):
        with self.sandbox(relative, **options) as sb:
            result = sb.commands.run(command)
            self.assertEqual(result.exit_code, 0, result.stderr)
            return result.stdout

    def test_two_services_and_read_only_retry(self):
        for service in ("demo", "another"):
            path = f"{service}/run-001"
            self.assertFalse((self.view / service).exists())
            self.run_command(path, f"echo {service} > /app/logs/probe.txt")
            self.assertEqual((self.view / path / "probe.txt").read_text(), service + "\n")
        result = self.run_command("demo/run-001", "cat /app/logs/probe.txt && ! touch /app/logs/write",
                                  create=False, read_only=True)
        self.assertEqual(result, "demo\n")
        self.assertFalse((self.view / "demo/run-001/write").exists())

    def test_disabled_creation(self):
        from akernel_sdk import BackendOperationError

        for flag in (False, None):
            name = f"missing-{flag}"
            with self.subTest(flag=flag), self.assertRaises(BackendOperationError):
                with self.sandbox(name + "/leaf", create=flag):
                    self.fail("missing bind succeeded")
            self.assertFalse((self.view / name).exists())

    def test_concurrent_first_use_and_retry(self):
        path = "concurrent/run"
        barrier = threading.Barrier(4, timeout=30)

        def writer(number):
            barrier.wait()
            self.run_command(path, f"echo {number} > /app/logs/p{number}")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(writer, range(4)))

        def identity(directory):
            data = directory.stat()
            return data.st_ino, data.st_uid, data.st_gid, stat.S_IMODE(data.st_mode)

        leaf = self.view / path
        before = identity(leaf.parent), identity(leaf)
        self.run_command(path, "echo retry > /app/logs/retry")
        self.assertEqual((identity(leaf.parent), identity(leaf)), before)
        for number in range(4):
            self.assertEqual((leaf / f"p{number}").read_text(), f"{number}\n")

    def test_restore_reuses_external_data(self):
        from akernel_sdk import Sandbox

        path = "restore/run"
        sb = self.sandbox(path)
        sandbox_id = sb.sandbox_id
        try:
            result = sb.commands.run("echo before > /app/logs/probe && echo guest > /tmp/state")
            self.assertEqual(result.exit_code, 0, result.stderr)
            self.assertTrue(sb.pause(timeout=90))
            sb.close()
            with Sandbox.connect(sandbox_id, timeout=90, detached=True) as restored:
                result = restored.commands.run("cat /tmp/state /app/logs/probe && echo after >> /app/logs/probe")
                self.assertEqual(result.exit_code, 0, result.stderr)
                self.assertEqual(result.stdout, "guest\nbefore\n")
        finally:
            sb.close()
            Sandbox.kill(sandbox_id)
        self.assertEqual((self.view / path / "probe").read_text(), "before\nafter\n")


if __name__ == "__main__":
    unittest.main()
