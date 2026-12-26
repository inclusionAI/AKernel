# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Offline lifecycle checks. No Podman engine or Kubernetes credentials needed."""

import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import run as kit
else:
    import run as kit


class InputTest(unittest.TestCase):
    def test_image_requires_only_ray_and_plugin_wheels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ray = root / "ray-test.whl"
            plugin = root / "akernel_ray_backend-test.whl"
            with zipfile.ZipFile(ray, "w") as wheel:
                wheel.writestr("ray/_version.py", kit.RAY_COMMIT)
            plugin.touch()
            env = {
                "RAY_WHEEL": str(ray),
                "PLUGIN_WHEEL": str(plugin),
                "AKERNEL_IMAGE": "localhost/akernel:test",
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(kit.shutil, "which", return_value="/bin/tool"),
                patch.object(kit, "git", return_value="revision"),
                patch.object(kit, "run"),
                patch("builtins.print"),
            ):
                self.assertEqual(kit.inputs(), ("revision", [ray, plugin]))

    def test_sdk_wheel_is_streamed_only_to_the_head_for_tests(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=True),
            patch.object(kit, "kubectl") as kubectl,
        ):
            kit.driver("cluster", "serve")
            self.assertIsNone(kubectl.call_args.kwargs["data"])
            kubectl.reset_mock()
            with self.assertRaisesRegex(SystemExit, "SDK_WHEEL"):
                kit.driver("cluster", "test", kit.GUEST)
            kubectl.assert_not_called()

            wheel = Path(tmp) / "akernel_sdk-1-py3-none-any.whl"
            wheel.write_bytes(b"\x00\xff\r\n")
            os.environ["SDK_WHEEL"] = str(wheel)
            kit.driver("cluster", "test", kit.GUEST)
            kubectl.assert_called_once_with(
                "cluster",
                "exec",
                "-i",
                "ray-head",
                "--",
                "python",
                "/opt/smoke/driver.py",
                "test",
                kit.GUEST,
                data=wheel.read_bytes(),
            )


class ClusterTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for mock in (
            patch.multiple(
                kit,
                STATE=root,
                CONFIG=root / "kubeconfig",
                RECORD=root / "cluster.json",
                CONNECTION="test-root",
            ),
            patch.object(kit, "run", side_effect=self.run_tool),
            patch.object(kit, "build_image"),
            patch.object(kit, "create_pods"),
            patch("builtins.print"),
            patch.object(
                subprocess, "run", side_effect=AssertionError("external command")
            ),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.node = self.owner = self.interrupt = self.delete_error = None
        self.nodes = self.volumes = self.containers = ""
        self.deletes = 0

    def run_tool(self, *args, **kwargs):
        if args[:3] == ("kind", "create", "cluster"):
            state = json.loads(kit.RECORD.read_text())
            self.assertIsNone(state["node"])
            self.assertEqual(args[args.index("--config") + 1], "-")
            spec = json.loads(kwargs["data"])["nodes"][0]
            self.owner = spec["labels"][kit.OWNER_LABEL]
            self.assertEqual(state["owner"], self.owner)
            if self.interrupt == "before node":
                raise KeyboardInterrupt
            name = state["name"]
            self.nodes = name + "-control-plane"
            self.volumes = "test-volume"
            self.node = {
                "Name": self.nodes,
                "Id": "a" * 64,
                "Config": {
                    "Labels": {
                        "io.x-k8s.kind.cluster": name,
                        "io.x-k8s.kind.role": "control-plane",
                    }
                },
                "Mounts": [
                    {"Type": "volume", "Name": self.volumes, "Destination": "/var"}
                ],
            }
            if self.interrupt == "before export":
                raise KeyboardInterrupt
            kit.CONFIG.write_text("test config")
            if self.interrupt:
                raise KeyboardInterrupt
        elif args[:3] == ("kind", "get", "nodes"):
            return self.nodes
        elif args[:3] == ("podman", "volume", "ls"):
            return self.volumes
        elif args[:2] == ("podman", "ps"):
            return self.containers
        elif args[:2] == ("podman", "info"):
            return "false"
        elif args[:3] == ("podman", "container", "inspect"):
            return json.dumps([self.node])
        elif args[:2] == ("podman", "exec"):
            if args[2:] != (
                self.node["Id"],
                "grep",
                "-Fq",
                f"{kit.OWNER_LABEL}={self.owner}",
                "/kind/kubeadm.conf",
            ):
                raise subprocess.CalledProcessError(1, args)
        elif args[:3] == ("kind", "delete", "cluster"):
            self.deletes += 1
            config = Path(kwargs["env"]["KUBECONFIG"])
            self.assertEqual(config, args[args.index("--kubeconfig") + 1])
            self.assertNotEqual(config, kit.CONFIG)
            config.write_text("context removed")
            if self.delete_error != "before removal":
                self.node = None
                self.nodes = self.volumes = ""
            if self.delete_error:
                raise subprocess.CalledProcessError(1, args)
        elif args[:2] not in (
            ("podman", "save"),
            ("podman", "update"),
            ("kind", "load"),
        ):
            self.fail(args)

    def interrupted(self, phase):
        self.interrupt = phase
        with self.assertRaises(KeyboardInterrupt):
            kit.up()

    def test_creation_interruption(self):
        for phase, deletes in (
            ("before node", 0),
            ("before export", 1),
            ("after export", 2),
        ):
            with self.subTest(phase=phase):
                self.interrupted(phase)
                kit.existing("down")
                kit.existing("down")
                self.assertEqual(self.deletes, deletes)
                self.assertFalse(kit.RECORD.exists() or kit.CONFIG.exists())

    def test_ready_profile_and_retry_after_local_cleanup_interruption(self):
        kit.up()
        with patch.object(kit, "driver") as driver:
            kit.existing("test")
            driver.assert_called_once_with(
                self.node["Config"]["Labels"]["io.x-k8s.kind.cluster"],
                "test",
                kit.GUEST,
            )
        self.delete_error = "after removal"
        with self.assertRaises(subprocess.CalledProcessError):
            kit.existing("down")
        kit.CONFIG.unlink()
        kit.existing("down")
        self.assertFalse(kit.RECORD.exists())
        self.assertEqual(self.deletes, 1)

    def test_interrupted_creation_needs_independent_marker(self):
        self.interrupted("before export")
        self.owner = "other"
        with self.assertRaises(subprocess.CalledProcessError):
            kit.existing("down")
        self.assertTrue(kit.RECORD.exists())
        self.assertEqual(self.deletes, 0)

    def test_delete_failure_before_and_after_removal(self):
        for when, deletes in (("before removal", 2), ("after removal", 3)):
            with self.subTest(when=when):
                kit.up()
                self.delete_error = when
                with self.assertRaises(subprocess.CalledProcessError):
                    kit.existing("down")
                self.assertTrue(kit.RECORD.exists())
                self.assertEqual(kit.CONFIG.read_text(), "test config")
                self.delete_error = None
                kit.existing("down")
                self.assertEqual(self.deletes, deletes)
                self.assertFalse(kit.RECORD.exists() or kit.CONFIG.exists())

    def test_refuse_unverified_provider_or_node(self):
        kit.up()
        labels = self.node["Config"]["Labels"]
        for mismatch in (
            patch.object(kit, "CONNECTION", "elsewhere"),
            patch.object(
                kit, "run", side_effect=subprocess.CalledProcessError(125, "podman")
            ),
            patch.dict(self.node, Id="b" * 64),
            patch.dict(labels, {"io.x-k8s.kind.cluster": "elsewhere"}),
            patch.dict(labels, {"io.x-k8s.kind.role": "worker"}),
            patch.object(self, "nodes", self.nodes + "\nother-node"),
            patch.object(self, "volumes", "other-volume"),
        ):
            with (
                mismatch,
                self.assertRaises((SystemExit, subprocess.CalledProcessError)),
            ):
                kit.existing("down")
        kit.CONFIG.write_text("different config")
        with self.assertRaises(SystemExit):
            kit.existing("down")
        self.assertEqual(self.deletes, 0)
        self.assertTrue(kit.RECORD.exists())

    def test_empty_kind_inventory_is_insufficient(self):
        kit.up()
        self.nodes = ""
        with self.assertRaises(SystemExit):
            kit.existing("down")  # volume still exists
        self.volumes = ""
        self.containers = "b" * 64 + " " + self.node["Name"]
        with self.assertRaises(SystemExit):
            kit.existing("down")
        self.assertEqual(self.deletes, 0)
        self.assertTrue(kit.RECORD.exists())
