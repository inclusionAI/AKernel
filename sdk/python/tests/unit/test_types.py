# Copyright (c) 2026 Ant Group Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import subprocess
import sys
import unittest
from pathlib import Path

import akernel_sdk
from akernel_sdk import (
    DockerContextEntry,
    HttpReverseTunnel,
    Mount,
    S3Config,
)


class PublicTypesTest(unittest.TestCase):
    def test_lightweight_imports_do_not_load_yuanrong(self):
        package_root = Path(__file__).resolve().parents[2]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(package_root)
        code = """
import os
import sys
from typing import get_type_hints

os.environ.pop('YR_HTTP_CONNECTION_NUM', None)
import akernel_sdk
import akernel_sdk.cli
from akernel_sdk import InsufficientResourcesError, SchedulingError
assert issubclass(InsufficientResourcesError, SchedulingError)
assert 'akernel_sdk._backends.adx' not in sys.modules
assert 'yr' not in sys.modules
assert 'yr_sandbox' not in sys.modules
assert 'YR_HTTP_CONNECTION_NUM' not in os.environ
assert 'akernel_sdk._dockerfile' not in sys.modules
from akernel_sdk import DockerfileLaunch, Sandbox
assert 'akernel_sdk._dockerfile_launch' in sys.modules
assert 'akernel_sdk._dockercontext' in sys.modules
assert 'akernel_sdk._dockerfile' not in sys.modules
assert 'dockerfile_parse' not in sys.modules
assert 'yr' not in sys.modules
assert 'yr_sandbox' not in sys.modules
assert 'akernel_sdk._backends.openyuanrong_sandbox' not in sys.modules
assert get_type_hints(Sandbox.__init__)['dockerfile'] == DockerfileLaunch | None
from akernel_sdk._dockerfile import DockerfileLaunch as CompatDockerfileLaunch
assert CompatDockerfileLaunch is DockerfileLaunch
from akernel_sdk._dockerfile_runner import apply_dockerfile
assert get_type_hints(apply_dockerfile)['sb'] is Sandbox
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_exports_are_minimal(self):
        self.assertEqual(
            set(akernel_sdk.__all__),
            {
                "Sandbox",
                "BuiltImage",
                "build_image",
                "release_image",
                "Client",
                "SandboxQuery",
                "SandboxState",
                "SandboxPaginator",
                "S3Config",
                "Mount",
                "Access",
                "Rule",
                "NetworkPolicy",
                "NetworkRule",
                "PortRange",
                "TrafficPolicy",
                "DNSPolicy",
                "DNSRule",
                "HttpReverseTunnel",
                "CommandResult",
                "CommandInfo",
                "CommandHandle",
                "EntryInfo",
                "SandboxInfo",
                "SnapshotInfo",
                "SnapshotPaginator",
                "NodeInfo",
                "Pty",
                "PtySession",
                "PtyError",
                "resources",
                "get_backend",
                "InvalidBackendError",
                "BackendNotInstalledError",
                "UnsupportedBackendFeatureError",
                "BackendOperationError",
                "SchedulingError",
                "InsufficientResourcesError",
                "AuthenticationException",
                "PermissionDeniedException",
                "NotFoundException",
                "SandboxNotFoundException",
                "TimeoutException",
                "RateLimitException",
                "ResourceAPIError",
                "StorageExhaustedError",
                "SandboxOOMError",
                "ServiceBusyException",
                "CommandExitException",
                "ForkCleanupError",
                "DockerContext",
                "DockerfileLaunch",
                "DockerContextEntry",
                "LocalDockerContext",
                "parse_dockerfile",
                "check_direct_launch",
                "apply_dockerfile",
                "ParsedDockerfile",
                "DockerfileApplyResult",
                "DockerfileCheckResult",
                "DockerfileBuildError",
                "DockerfileParseError",
                "BuildInstruction",
                "ComposeProject",
                "ComposeOperationError",
                "ServiceHandle",
                "ServiceProcessHandle",
                "DockerRuntime",
                "ImageMountPlan",
                "prepare_compose_images",
                "prepare_docker_images",
                "DockerImagePreparationError",
            },
        )
        for removed in (
            "SimpleSandbox",
            "PersistentBashSandbox",
            "PersistentBashInstance",
            "create_persistent",
            "PortForwarding",
            "Shells",
            "Shell",
        ):
            self.assertFalse(hasattr(akernel_sdk, removed), removed)

    def test_docker_context_entry_is_public_and_immutable(self):
        entry = DockerContextEntry("empty", "directory", 0o755)
        self.assertEqual(entry.path, "empty")
        with self.assertRaisesRegex(AttributeError, "cannot assign"):
            entry.mode = 0o700  # type: ignore[misc]

    def test_s3_config_serialization(self):
        config = S3Config(
            endpoint="https://s3.example.com",
            bucket="rootfs",
            object="ubuntu/rootfs.img",
            access_key="access",
            secret_key="secret",
        )
        self.assertEqual(
            config.to_dict(),
            {
                "endpoint": "https://s3.example.com",
                "bucket": "rootfs",
                "object": "ubuntu/rootfs.img",
                "accessKey": "access",
                "secretKey": "secret",
            },
        )
        self.assertNotIn("secret", repr(config))

    def test_s3_config_requires_location(self):
        with self.assertRaisesRegex(ValueError, "bucket"):
            S3Config(endpoint="https://s3.example.com", bucket="", object="rootfs")

    def test_mount_accepts_one_source(self):
        image_mount = Mount(target="/opt/tools", image_url="ubuntu:24.04")
        self.assertEqual(image_mount.to_dict()["image_url"], "ubuntu:24.04")

        s3 = S3Config("https://s3.example.com", "data", "weights.img")
        s3_mount = Mount(target="/weights", s3_config=s3, type="erofs")
        self.assertEqual(s3_mount.to_dict()["s3_config"], s3.to_dict())

        with self.assertRaisesRegex(ValueError, "exactly one"):
            Mount(target="/data")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            Mount(target="/data", image_url="image", s3_config=s3)

    def test_mount_requires_absolute_target(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            Mount(target="relative", image_url="ubuntu:24.04")

    def test_host_path_mount_defaults_to_read_only(self):
        # This path belongs to a remote node; it need not exist on the client.
        mount = Mount(target="/logs", host_path="/node-only/apps/logs")
        self.assertEqual(
            mount.to_dict(),
            {
                "type": "bind",
                "target": "/logs",
                "host_path": "/node-only/apps/logs",
                "options": ["ro"],
                "create_if_missing": False,
            },
        )

    def test_host_path_mount_requires_explicit_writable_mode(self):
        mount = Mount(target="/apps/logs", host_path="/apps/logs", read_only=False)
        self.assertEqual(mount.to_dict()["options"], ["rw"])
        self.assertFalse(mount.to_dict()["create_if_missing"])

    def test_create_if_missing_is_a_host_path_boolean(self):
        mount = Mount("/logs", host_path="/node/logs", create_if_missing=True)
        self.assertEqual(mount.to_dict()["options"], ["ro"])
        self.assertIs(mount.to_dict()["create_if_missing"], True)
        for source in (
            {"image_url": "tools:v1"},
            {"s3_config": S3Config("https://s3.example", "data", "weights.img")},
        ):
            with self.subTest(source=source):
                self.assertNotIn(
                    "create_if_missing", Mount("/data", **source).to_dict()
                )
                with self.assertRaisesRegex(ValueError, "host_path"):
                    Mount("/data", **source, create_if_missing=True)
        for invalid in (0, 1, None, "false"):
            with (
                self.subTest(value=invalid),
                self.assertRaisesRegex(TypeError, "boolean"),
            ):
                Mount("/logs", host_path="/node/logs", create_if_missing=invalid)

    def test_host_path_cannot_be_combined_with_other_mount_sources(self):
        s3 = S3Config("https://s3.example.com", "data", "weights.img")
        for extra in (
            {"image_url": "tools:v1"},
            {"s3_config": s3},
            {"image_url": "tools:v1", "s3_config": s3},
        ):
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(ValueError, "exactly one"),
            ):
                Mount(target="/logs", host_path="/apps/logs", **extra)

    def test_host_path_rejects_relative_traversal_and_control_paths(self):
        for source in (
            "",
            "apps/logs",
            "~/logs",
            "/apps/../logs",
            "/apps/./logs",
            "/apps/\0logs",
            "/apps/\nlogs",
            "/apps/\x85logs",
            123,
        ):
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, "host_path"),
            ):
                Mount(target="/logs", host_path=source)

    def test_host_path_supports_only_bind_mounts(self):
        with self.assertRaisesRegex(ValueError, "bind"):
            Mount(target="/logs", host_path="/apps/logs", type="erofs")

    def test_mount_read_only_must_be_boolean(self):
        for read_only in (0, 1, None, "false"):
            with (
                self.subTest(read_only=read_only),
                self.assertRaisesRegex(TypeError, "read_only"),
            ):
                Mount(target="/logs", host_path="/apps/logs", read_only=read_only)

    def test_image_and_s3_mounts_remain_read_only(self):
        s3 = S3Config("https://s3.example.com", "data", "weights.img")
        for source in ({"image_url": "tools:v1"}, {"s3_config": s3}):
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, "read.only"),
            ):
                Mount(target="/tools", read_only=False, **source)
        self.assertEqual(
            Mount("/tools", "tools:v1", None, "bind").to_dict(),
            {
                "type": "bind",
                "target": "/tools",
                "options": ["ro"],
                "image_url": "tools:v1",
            },
        )

    def test_http_reverse_tunnel_supports_http_and_https(self):
        self.assertEqual(
            HttpReverseTunnel("http://127.0.0.1:8000").url,
            "http://127.0.0.1:8766",
        )
        self.assertEqual(
            HttpReverseTunnel(
                "https://example.com",
                reverse_port=9000,
                listen_port=9001,
            ).url,
            "http://127.0.0.1:9001",
        )
        self.assertEqual(HttpReverseTunnel("localhost:8000").target, "localhost:8000")

    def test_http_reverse_tunnel_validation(self):
        with self.assertRaisesRegex(ValueError, "scheme"):
            HttpReverseTunnel("ftp://example.com")
        with self.assertRaisesRegex(ValueError, "invalid port"):
            HttpReverseTunnel("http://example.com:invalid")
        with self.assertRaisesRegex(ValueError, "different"):
            HttpReverseTunnel("example.com", reverse_port=9000, listen_port=9000)
        with self.assertRaisesRegex(ValueError, "between"):
            HttpReverseTunnel("example.com", reverse_port=0)
        with self.assertRaisesRegex(ValueError, "greater than 0"):
            HttpReverseTunnel("example.com", connect_timeout=0)


if __name__ == "__main__":
    unittest.main()
