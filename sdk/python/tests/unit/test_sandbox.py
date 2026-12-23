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

import inspect
import os
import unittest
from unittest.mock import MagicMock, patch

from akernel_sdk import (
    Access,
    DNSPolicy,
    DNSRule,
    DockerfileLaunch,
    HttpReverseTunnel,
    Mount,
    NetworkPolicy,
    NetworkRule,
    PortRange,
    Rule,
    S3Config,
    Sandbox,
    TrafficPolicy,
)
from akernel_sdk import sandbox as sandbox_module
from akernel_sdk._dockercontext import LocalDockerContext
from akernel_sdk._dockerfile import DockerfileBuildError, DockerfileParseError
from akernel_sdk._dockerfile_runner import DockerfileApplyResult
from akernel_sdk.types import SandboxInfo


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.session.id = "physical-id"
        self.session.commands = MagicMock()
        self.session.files = MagicMock()
        self.session.pty = MagicMock()
        self.session.is_running.return_value = True
        self.session.get_info.return_value = SandboxInfo(
            id="physical-id",
            state="running",
            cpu=2000,
            memory=8192,
            image=None,
        )
        self.backend = MagicMock()
        self.backend.create.return_value = self.session
        self.load_backend = patch.object(
            sandbox_module,
            "load_backend",
            return_value=self.backend,
        )
        self.load_backend.start()
        self.addCleanup(self.load_backend.stop)

    def test_temporary_oci_mount_is_rejected_before_create_or_restore(self):
        root = "a.test/outputs/root@sha256:" + "a" * 64
        harness = "b.test/outputs/harness@sha256:" + "b" * 64
        mount = Mount(target="/harness", image_url=harness)
        ledger = MagicMock()
        with patch.object(
            sandbox_module.Retention, "for_image",
            side_effect=lambda image: ledger if image in {root, harness} else None,
        ):
            for image in (root, "durable.test/project/base:v1"):
                self.backend.snapshot_image.return_value = image
                for launch, options in (
                    (Sandbox, {"image": image}),
                    (Sandbox.create, {"snapshot_id": "saved"}),
                    (Sandbox.from_snapshot, {"snapshot_id": "saved"}),
                ):
                    with (
                        self.subTest(image=image, launch=launch),
                        self.assertRaisesRegex(ValueError, "/harness.*durable"),
                    ):
                        launch(mounts=[mount], **options)
        ledger.request.assert_not_called()
        self.backend.create.assert_not_called()
        self.backend.from_snapshot.assert_not_called()

    def test_temporary_root_accepts_durable_oci_and_host_mounts(self):
        root = "a.test/outputs/root@sha256:" + "a" * 64
        tool = "durable.test/tools/harness@sha256:" + "c" * 64
        mounts = [Mount("/harness", image_url=tool), Mount("/work", host_path="/data")]
        ledger = MagicMock()
        ledger.request.return_value = {"id": "use-1"}
        with patch.object(
            sandbox_module.Retention, "for_image",
            side_effect=lambda image: ledger if image == root else None,
        ) as scope:
            box = Sandbox(image=root, mounts=mounts)
            spec = self.backend.create.call_args.args[0]
            self.assertEqual(spec.mounts, tuple(mounts))
            queried = [call.args[0] for call in scope.call_args_list]
            self.assertCountEqual(queried, [tool, root])
            ledger.request.assert_any_call("bind", hold="use-1", environment_id=box.id)
            box.close()

    def test_temporary_sandbox_reserves_image_before_remote_create(self):
        reference = (
            f"registry.test/builds/{'c' * 32}/service-0@sha256:{'a' * 64}"
        )
        with patch.object(sandbox_module.Retention, "for_image") as scope:
            rpc = scope.return_value.request
            rpc.return_value = {"id": "use-1"}

            def create(spec):
                self.assertEqual(rpc.call_args.args, ("acquire",))
                self.assertEqual(rpc.call_args.kwargs, {
                    "reference": reference, "name": spec.name,
                })
                self.session.id = "default-" + spec.name
                return self.session

            self.backend.create.side_effect = create
            sandbox = Sandbox(image=reference)
            self.assertEqual(rpc.call_args.args, ("bind",))
            self.assertEqual(rpc.call_args.kwargs, {
                "hold": "use-1", "environment_id": sandbox.id,
            })
            def capture(name, timeout):
                self.assertEqual(rpc.call_args.args, ("protect-snapshots",))
                self.assertEqual(rpc.call_args.kwargs, {
                    "environment_id": sandbox.id, "reference": reference,
                })
                self.assertEqual((name, timeout), ("saved", 300))
                return "snapshot-result"

            self.session.create_snapshot.side_effect = capture
            self.assertEqual(sandbox.create_snapshot("saved"), "snapshot-result")
            self.session.terminate.return_value = True
            sandbox.kill()
            self.assertEqual(rpc.call_args.args, ("finish",))
            self.assertEqual(
                rpc.call_args.kwargs,
                {"hold": "use-1", "environment_id": sandbox.id},
            )
            self.assertEqual(rpc.call_count, 4)

    def test_failed_bind_reports_positive_rollback_without_masking_failure(self):
        image = (
            "example.test/builds/"
            + "a" * 32
            + "/service-0@sha256:"
            + "a" * 64
        )
        from akernel_sdk import BackendOperationError

        primary = BackendOperationError("bind unavailable")
        self.session.stop_generation = 15
        with patch.object(sandbox_module.Retention, "for_image") as scope:
            rpc = scope.return_value.request
            rpc.side_effect = [{"id": "own"}, primary, {}]
            self.session.rollback_creation.return_value = True
            with self.assertRaises(BackendOperationError) as caught:
                Sandbox(image=image)
            self.assertIs(caught.exception, primary)
            rpc.assert_called_with(
                "finish", hold="own", environment_id=self.session.id, generation=15
            )

    def test_rejected_bind_cancels_only_confirmed_reuse(self):
        image = f"example.test/builds/{'a' * 32}/service-0@sha256:{'a' * 64}"
        for reused in (True, None):
            with (
                self.subTest(reused=reused),
                patch.object(sandbox_module.Retention, "for_image") as scope,
            ):
                rpc = scope.return_value.request
                rpc.side_effect = [{"id": "own"}, RuntimeError("bind conflict"), {}]
                self.session.rollback_creation.return_value = False
                self.session.reused_existing = reused
                with self.assertRaisesRegex(RuntimeError, "bind conflict"):
                    Sandbox(image=image)
                self.assertEqual(rpc.call_count, 3 if reused else 2)
                if reused:
                    rpc.assert_called_with("cancel", hold="own")

    def test_uncertain_stop_and_lost_receipt_are_retryable(self):
        from akernel_sdk import BackendOperationError

        image = (
            "example.test/builds/"
            + "a" * 32
            + "/service-0@sha256:"
            + "a" * 64
        )
        with patch.object(sandbox_module.Retention, "for_image") as scope:
            rpc = scope.return_value.request
            lost = BackendOperationError("finish unavailable", status_code=503)
            rpc.side_effect = [{"id": "own"}, {}, lost, lost, {}]
            sb = Sandbox(image=image)
            self.session.stop_generation = 11
            self.session.terminate.side_effect = [False, True]
            with self.assertRaisesRegex(BackendOperationError, "unconfirmed"):
                sb.kill()
            with self.assertRaisesRegex(
                BackendOperationError, "finish unavailable"
            ) as caught:
                sb.kill()
            self.assertEqual(caught.exception.environment_id, sb.id)
            sb.kill()
            self.assertEqual(self.session.terminate.call_count, 2)
            self.assertEqual(
                [args[0] for args, _ in rpc.call_args_list],
                ["acquire", "bind", "finish", "finish", "finish"],
            )

    def test_unmanaged_image_uses_standard_lifecycle(self):
        image = "registry.test/python/runtime:3.12"
        with patch.object(
            sandbox_module.Retention, "for_image", return_value=None
        ) as scope:
            sandbox = Sandbox(image=image)
            sandbox.kill()
            scope.assert_called_once_with(image)
        self.assertEqual(self.backend.create.call_args.args[0].image, image)
        self.session.terminate.assert_called_once_with()

    def test_default_constructor_and_info(self):
        sandbox = Sandbox(cpu=2000, memory=8192)
        self.assertEqual(sandbox.id, "physical-id")
        self.assertIsNone(sandbox.reverse_tunnel)
        self.assertTrue(sandbox.is_running())
        self.assertEqual(sandbox.get_info().id, "physical-id")
        self.assertEqual(sandbox.get_info().cpu, 2000)
        self.assertIsNone(sandbox.get_info().xpu)
        self.assertIsNone(sandbox.get_info().storage_mb)
        self.assertIsNone(sandbox.startup_command)
        self.assertIs(sandbox.pty._driver, self.session.pty)

        spec = self.backend.create.call_args.args[0]
        self.assertEqual(spec.cpu, 2000)
        self.assertEqual(spec.memory, 8192)
        self.assertEqual(dict(spec.env), {})
        self.assertIsNone(spec.xpu)
        self.assertIsNone(spec.storage_mb)
        self.assertEqual(spec.storage_limit_mb, 0)
        self.assertFalse(spec.failover)
        self.assertFalse(spec.inherit_entrypoint)
        self.assertIsNone(spec.network_policy)
        self.assertEqual(dict(spec.extra_config), {})
        sandbox.kill()
        self.session.terminate.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_extra_config_is_validated_and_defensively_copied(self):
        labels = ["worker"]
        requested = {"featureFlag": True, "nested": {"labels": labels}}

        sandbox = Sandbox(extra_config=requested)
        spec = self.backend.create.call_args.args[0]
        requested["featureFlag"] = False
        labels.append("mutated")

        self.assertEqual(
            dict(spec.extra_config),
            {"featureFlag": True, "nested": {"labels": ["worker"]}},
        )
        sandbox.kill()

    def test_retired_runtime_selector_fails_before_create_or_restore(self):
        for config in (
            {"managedRuntimeProfile": None},
            {"managedRuntimeProfile": ""},
            {"managedRuntimeProfile": "old", "dind": True, "dockerStorageMB": 512},
        ):
            for options in ({}, {"snapshot_id": "saved"}):
                with self.subTest(config=config, options=options):
                    with self.assertRaisesRegex(ValueError, "dockerStorageMB"):
                        Sandbox.create(extra_config=config, **options)
        self.backend.create.assert_not_called()
        self.backend.snapshot_image.assert_not_called()
        self.backend.from_snapshot.assert_not_called()

    def test_extra_config_rejects_non_json_values(self):
        invalid = (
            (["not", "a", "mapping"], TypeError),
            ({1: "non-string key"}, TypeError),
            ({"value": object()}, TypeError),
            ({"value": float("inf")}, ValueError),
        )
        circular: dict[str, object] = {}
        circular["self"] = circular
        invalid += ((circular, ValueError),)

        for value, error_type in invalid:
            with self.subTest(value=value), self.assertRaises(error_type):
                Sandbox(extra_config=value)
        self.backend.create.assert_not_called()

    def test_kill_is_idempotent(self):
        sandbox = Sandbox()
        sandbox.kill()
        sandbox.kill()
        self.session.terminate.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_detached_sandbox_is_not_terminated_by_kill(self):
        sandbox = Sandbox(name="worker", detached=True)
        sandbox.kill()
        self.session.terminate.assert_not_called()
        self.session.close.assert_called_once_with()

    def test_termination_failure_still_closes_local_resources(self):
        remote_error = RuntimeError("remote delete failed")
        self.session.terminate.side_effect = [remote_error, None]
        sandbox = Sandbox()
        pty = MagicMock()
        sandbox._pty = pty

        with self.assertRaisesRegex(RuntimeError, "remote delete failed") as raised:
            sandbox.kill()

        self.assertIs(raised.exception, remote_error)
        pty._close.assert_called_once_with()
        self.session.close.assert_called_once_with()

        sandbox.kill()
        sandbox.kill()

        self.assertEqual(self.session.terminate.call_count, 2)
        pty._close.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_termination_error_takes_precedence_over_local_cleanup_error(self):
        remote_error = RuntimeError("remote delete failed")
        self.session.terminate.side_effect = remote_error
        self.session.close.side_effect = RuntimeError("client close failed")
        sandbox = Sandbox()
        pty = MagicMock()
        pty._close.side_effect = RuntimeError("PTY close failed")
        sandbox._pty = pty

        with (
            self.assertLogs(sandbox_module.logger, level="WARNING"),
            self.assertRaisesRegex(
                RuntimeError,
                "remote delete failed",
            ) as raised,
        ):
            sandbox.kill()

        self.assertIs(raised.exception, remote_error)
        pty._close.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_named_delete_hides_backend_namespace(self):
        Sandbox.delete("worker")
        self.backend.delete_named.assert_called_once_with("worker")

    def test_failover_is_validated_and_forwarded(self):
        sandbox = Sandbox(failover=True)
        spec = self.backend.create.call_args.args[0]
        self.assertTrue(spec.failover)
        sandbox.kill()

        with self.assertRaisesRegex(TypeError, "failover must be a boolean"):
            Sandbox(failover=1)

    def test_inherit_entrypoint_is_validated_and_forwarded(self):
        self.session.wait_entrypoint.return_value = 17
        self.session.entrypoint_exit_info = {
            "status": "exited",
            "shell_exit_code": 17,
        }
        sandbox = Sandbox(
            image="example/image:latest",
            inherit_entrypoint=True,
        )
        spec = self.backend.create.call_args.args[0]
        self.assertTrue(spec.inherit_entrypoint)
        self.assertEqual(sandbox.wait_entrypoint(), 17)
        self.assertEqual(
            sandbox.entrypoint_exit_info,
            {"status": "exited", "shell_exit_code": 17},
        )
        sandbox.kill()

        with self.assertRaisesRegex(
            TypeError,
            "inherit_entrypoint must be a boolean",
        ):
            Sandbox(image="example/image:latest", inherit_entrypoint=1)
        with self.assertRaisesRegex(
            ValueError,
            "inherit_entrypoint requires an image",
        ):
            Sandbox(inherit_entrypoint=True)

        sandbox = Sandbox(image="example/image:latest")
        with self.assertRaisesRegex(
            RuntimeError,
            "inherit_entrypoint was not enabled",
        ):
            sandbox.wait_entrypoint()
        self.assertIsNone(sandbox.entrypoint_exit_info)
        sandbox.kill()

    def test_reload_preserves_identity_and_facades(self):
        self.session.reload.return_value = True
        sandbox = Sandbox(failover=True)
        identity = sandbox.id
        commands = sandbox.commands
        files = sandbox.files
        pty = sandbox.pty

        self.assertTrue(sandbox.reload())
        self.assertEqual(sandbox.id, identity)
        self.assertIs(sandbox.commands, commands)
        self.assertIs(sandbox.files, files)
        self.assertIs(sandbox.pty, pty)
        self.session.reload.assert_called_once_with()

        sandbox.kill()
        self.assertFalse(sandbox.reload())
        self.session.reload.assert_called_once_with()

    def test_reload_returns_false_when_backend_does_not_complete(self):
        self.session.reload.return_value = False
        sandbox = Sandbox(failover=True)

        self.assertFalse(sandbox.reload())

        sandbox.kill()

    def test_rootfs_requires_s3_config(self):
        with self.assertRaisesRegex(TypeError, "S3Config"):
            Sandbox(rootfs={"type": "s3"})
        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            Sandbox(
                image="ubuntu:24.04",
                rootfs=S3Config("https://s3.example.com", "rootfs", "rootfs.img"),
            )
        self.backend.create.assert_not_called()

    def test_runtime_identifier_is_normalized_and_passed_to_backend(self):
        for runtime in ("gvisor-next", "firecracker-pvm"):
            with self.subTest(runtime=runtime):
                sandbox = Sandbox(runtime=f" {runtime} ")
                spec = self.backend.create.call_args.args[0]
                self.assertEqual(spec.runtime, runtime)
                sandbox.kill()

    def test_runtime_identifier_validation(self):
        for value in (None, 1):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(TypeError, "runtime must be a string"),
            ):
                Sandbox(runtime=value)
        for value in ("", "   "):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    ValueError, "runtime must be a non-empty string"
                ),
            ):
                Sandbox(runtime=value)
        self.backend.create.assert_not_called()

    def test_xpu_request_is_normalized_and_delegated_to_backend(self):
        sandbox = Sandbox(runtime="gpu-runtime", xpu=" GPU:L20:02 ")
        self.assertEqual(sandbox.get_info().xpu, "gpu:l20:2")
        spec = self.backend.create.call_args.args[0]
        self.assertEqual(spec.runtime, "gpu-runtime")
        self.assertEqual(spec.xpu, "gpu:l20:2")
        sandbox.kill()

    def test_xpu_request_validation(self):
        invalid = (
            (1, TypeError),
            ("gpu", ValueError),
            ("gpu::1", ValueError),
            ("npu:l20:1", ValueError),
            ("gpu:l20:0", ValueError),
            ("gpu:l20:1.5", ValueError),
            ("gpu:l20/evil:1", ValueError),
        )
        for value, error_type in invalid:
            with self.subTest(value=value), self.assertRaises(error_type):
                Sandbox(xpu=value)
        self.backend.create.assert_not_called()

    def test_storage_request_is_delegated_to_backend(self):
        sandbox = Sandbox(runtime="storage-runtime", storage_mb=256)
        self.assertEqual(sandbox.get_info().storage_mb, 256)
        spec = self.backend.create.call_args.args[0]
        self.assertEqual(spec.runtime, "storage-runtime")
        self.assertEqual(spec.storage_mb, 256)
        sandbox.kill()

    def test_storage_request_validation(self):
        for value in (True, 0, -1, 1.5):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                Sandbox(storage_mb=value)
        self.backend.create.assert_not_called()

    def test_storage_limit_is_delegated_to_backend(self):
        sandbox = Sandbox(storage_mb=4096, storage_limit_mb=30720)
        spec = self.backend.create.call_args.args[0]
        self.assertEqual(spec.storage_mb, 4096)
        self.assertEqual(spec.storage_limit_mb, 30720)
        sandbox.kill()

    def test_storage_limit_can_be_used_as_the_only_storage_value(self):
        sandbox = Sandbox(storage_limit_mb=30720)
        spec = self.backend.create.call_args.args[0]
        self.assertIsNone(spec.storage_mb)
        self.assertEqual(spec.storage_limit_mb, 30720)
        sandbox.kill()

    def test_storage_limit_validation(self):
        invalid = (
            (True, TypeError),
            (-1, ValueError),
            (1.5, TypeError),
            (False, TypeError),
        )
        for value, error_type in invalid:
            with self.subTest(value=value), self.assertRaises(error_type):
                Sandbox(storage_limit_mb=value)
        with self.assertRaisesRegex(ValueError, "greater than or equal"):
            Sandbox(storage_mb=4096, storage_limit_mb=2048)
        self.backend.create.assert_not_called()

    def test_inline_access_is_forwarded_for_fresh_sandboxes(self):
        headers = {"X-Probe": "test-value"}
        rules = [Rule.http("api.test", method="POST", set_request_headers=headers)]
        access = Access(rules=rules)
        headers.clear()
        rules.clear()
        self.assertEqual(access.rules[0].set_request_headers["X-Probe"], "test-value")
        self.assertNotIn("test-value", repr(access))
        for create in (Sandbox, Sandbox.create):
            with self.subTest(create=create):
                policy = NetworkPolicy.deny_dns("other.test")
                sandbox = create(access=access, network_policy=policy, runtime="runc")
                spec = self.backend.create.call_args.args[0]
                self.assertIs(spec.access, access)
                self.assertIs(spec.network_policy, policy)
                sandbox.kill()
        with self.assertRaisesRegex(TypeError, "access"):
            Sandbox(access={})
        with self.assertRaisesRegex(ValueError, "rule"):
            Access(rules=[])
        with self.assertRaisesRegex(TypeError, "Rule"):
            Access(rules=["bad"])

    def test_block_network_policy_is_passed_to_backend(self):
        policy = NetworkPolicy.block()

        sandbox = Sandbox(network_policy=policy)

        spec = self.backend.create.call_args.args[0]
        self.assertIs(spec.network_policy, policy)
        self.assertEqual(policy.to_dict(), {"blockNetwork": True})
        sandbox.kill()

    def test_dns_blacklist_is_normalized_and_passed_to_backend(self):
        policy = NetworkPolicy.deny_dns("GitHub.COM.", "*.GitHub.com", "github.com")

        sandbox = Sandbox(network_policy=policy)

        spec = self.backend.create.call_args.args[0]
        self.assertEqual(
            spec.network_policy.to_dict(),
            {"dnsBlacklist": ["github.com", "*.github.com"]},
        )
        sandbox.kill()

    def test_acl_v2_allowlist_is_normalized_and_passed_to_backend(self):
        policy = NetworkPolicy.allowlist(
            [
                NetworkRule(
                    cidr="10.20.30.40",
                    protocol="tcp",
                    port_range=22773,
                    priority=110,
                ),
                NetworkRule(
                    domain="BÜCHER.example.",
                    protocol="tcp",
                    port_range=PortRange(80, 443),
                ),
                NetworkRule(protocol="udp", port_range=53),
            ]
        )

        sandbox = Sandbox(network_policy=policy)

        spec = self.backend.create.call_args.args[0]
        self.assertIs(spec.network_policy, policy)
        self.assertEqual(
            policy.to_dict(),
            {
                "schemaVersion": 2,
                "traffic": {
                    "ingressDefaultAction": "allow",
                    "egressDefaultAction": "deny",
                    "mode": "stateful",
                    "rules": [
                        {
                            "action": "allow",
                            "direction": "egress",
                            "protocol": "tcp",
                            "priority": 110,
                            "peer": {
                                "cidr": "10.20.30.40/32",
                                "portRange": {"first": 22773, "last": 22773},
                            },
                        },
                        {
                            "action": "allow",
                            "direction": "egress",
                            "protocol": "tcp",
                            "priority": 100,
                            "peer": {
                                "domain": "xn--bcher-kva.example",
                                "portRange": {"first": 80, "last": 443},
                            },
                        },
                        {
                            "action": "allow",
                            "direction": "egress",
                            "protocol": "udp",
                            "priority": 100,
                            "peer": {"portRange": {"first": 53, "last": 53}},
                        },
                    ],
                },
            },
        )
        sandbox.kill()

    def test_acl_v2_supports_low_level_traffic_and_dns_policies(self):
        policy = NetworkPolicy(
            traffic=TrafficPolicy(
                ingress_default_action="deny",
                egress_default_action="allow",
                mode="stateless",
                rules=(
                    NetworkRule(
                        action="deny",
                        direction="ingress",
                        protocol="tcp",
                        cidr="192.0.2.129/24",
                        sandbox_port_range=PortRange(8000, 8010),
                        priority=200,
                    ),
                ),
            ),
            dns=DNSPolicy(
                default_action="deny",
                rules=(DNSRule("*.example.com", action="allow"),),
            ),
        )

        self.assertEqual(policy.to_dict()["schemaVersion"], 2)
        self.assertEqual(
            policy.to_dict()["traffic"]["rules"][0]["peer"]["cidr"],
            "192.0.2.0/24",
        )
        self.assertEqual(
            policy.to_dict()["dns"],
            {
                "defaultAction": "deny",
                "rules": [{"action": "allow", "pattern": "*.example.com"}],
            },
        )

    def test_empty_network_policy_is_treated_as_unrestricted(self):
        sandbox = Sandbox(network_policy=NetworkPolicy())

        spec = self.backend.create.call_args.args[0]
        self.assertIsNone(spec.network_policy)
        sandbox.kill()

    def test_invalid_network_policy_is_rejected_before_backend(self):
        invalid_factories = (
            lambda: NetworkPolicy(block_network="yes"),
            lambda: NetworkPolicy(dns_blacklist="github.com"),
            lambda: NetworkPolicy.deny_dns(),
            lambda: NetworkPolicy.deny_dns("github.*"),
            lambda: NetworkPolicy.deny_dns("github.com.."),
            lambda: NetworkPolicy(block_network=True, dns_blacklist=("github.com",)),
            lambda: PortRange(0),
            lambda: PortRange(100, 99),
            lambda: NetworkRule(cidr="2001:db8::/32"),
            lambda: NetworkRule(cidr="10.0.0.0/8", domain="example.com"),
            lambda: NetworkRule(domain="*.example.com", direction="both"),
            lambda: NetworkRule(protocol="any", port_range=443),
            lambda: NetworkRule(priority=(1 << 32) - 1),
            lambda: TrafficPolicy(rules=(NetworkRule(),) * 257),
            lambda: NetworkPolicy(
                block_network=True,
                traffic=TrafficPolicy(),
            ),
            lambda: NetworkPolicy.allowlist(()),
        )
        for factory in invalid_factories:
            with (
                self.subTest(factory=factory),
                self.assertRaises((TypeError, ValueError)),
            ):
                factory()
        with self.assertRaisesRegex(TypeError, "NetworkPolicy"):
            Sandbox(network_policy={"blockNetwork": True})
        self.backend.create.assert_not_called()

    def test_cwd_must_be_absolute(self):
        with self.assertRaisesRegex(ValueError, "absolute POSIX"):
            Sandbox(cwd="workspace")

    def test_common_resource_validation_happens_before_backend(self):
        with self.assertRaisesRegex(ValueError, "cpu_limit"):
            Sandbox(cpu=2000, cpu_limit=1000)
        for value in (0, -1, -2):
            with (
                self.subTest(schedule_timeout=value),
                self.assertRaisesRegex(ValueError, "schedule_timeout"),
            ):
                Sandbox(schedule_timeout=value)
        self.backend.create.assert_not_called()

    def test_port_forwardings_are_integer_ports(self):
        with self.assertRaisesRegex(TypeError, "integer"):
            Sandbox(port_forwardings=["8080"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            Sandbox(port_forwardings=[8080, 8080])

    def test_reverse_tunnel_is_passed_through_spec(self):
        tunnel = HttpReverseTunnel(
            "https://example.com",
            reverse_port=9000,
            listen_port=9001,
        )
        sandbox = Sandbox(reverse_tunnel=tunnel)
        self.assertIs(sandbox.reverse_tunnel, tunnel)
        self.assertEqual(sandbox.reverse_tunnel.url, "http://127.0.0.1:9001")
        spec = self.backend.create.call_args.args[0]
        self.assertIs(spec.reverse_tunnel, tunnel)
        sandbox.kill()
        self.session.close.assert_called_once_with()

    def test_reverse_tunnel_port_conflict(self):
        tunnel = HttpReverseTunnel(
            "http://127.0.0.1:8000",
            reverse_port=9000,
            listen_port=9001,
        )
        with self.assertRaisesRegex(ValueError, "conflict"):
            Sandbox(port_forwardings=[9000], reverse_tunnel=tunnel)
        with self.assertRaisesRegex(ValueError, "conflict"):
            Sandbox(port_forwardings=[9001], reverse_tunnel=tunnel)

    def test_backend_create_failure_is_reported(self):
        self.backend.create.side_effect = RuntimeError("timeout")
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            Sandbox(reverse_tunnel=HttpReverseTunnel("example.com"), detached=True)

    def test_partial_facade_initialization_rolls_back_remote_sandbox(self):
        with (
            patch.object(sandbox_module, "Pty", side_effect=RuntimeError("pty")),
            self.assertRaisesRegex(RuntimeError, "pty"),
        ):
            Sandbox(detached=True)
        self.session.rollback_creation.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_partial_facade_cleanup_preserves_initialization_error(self):
        self.session.rollback_creation.side_effect = RuntimeError(
            "remote delete failed"
        )
        self.session.close.side_effect = RuntimeError("client close failed")
        initialization_error = RuntimeError("PTY initialization failed")
        with (
            patch.object(
                sandbox_module,
                "Pty",
                side_effect=initialization_error,
            ),
            self.assertLogs(sandbox_module.logger, level="WARNING"),
            self.assertRaisesRegex(
                RuntimeError,
                "PTY initialization failed",
            ) as raised,
        ):
            Sandbox(name="worker", detached=True)

        self.assertIs(raised.exception, initialization_error)
        self.session.rollback_creation.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_dockerfile_signature_and_mutual_exclusion(self):
        parameters = inspect.signature(Sandbox).parameters
        self.assertIn("dockerfile", parameters)
        self.assertNotIn("context", parameters)
        self.assertNotIn("auto_start_cmd", parameters)
        self.assertNotIn("build_run_timeout", parameters)

        dockerfile = DockerfileLaunch(LocalDockerContext("FROM ubuntu\n"))
        for kwargs in (
            {"image": "ubuntu", "dockerfile": dockerfile},
            {
                "rootfs": S3Config("https://s3.example.com", "bucket", "rootfs"),
                "dockerfile": dockerfile,
            },
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "mutually exclusive"):
                    Sandbox(**kwargs)
        with self.assertRaisesRegex(TypeError, "dockerfile"):
            Sandbox(dockerfile=object())  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            Sandbox(context=LocalDockerContext("FROM ubuntu\n"))  # type: ignore[call-arg]
        self.backend.create.assert_not_called()

    def test_dockerfile_context_is_strict_before_backend_creation(self):
        unsupported = (
            "ADD https://example.test/a /opt/",
            'COPY ["a b", "/dest/"]',
            'ADD ["a b", "/dest/"]',
            'RUN ["printf", "%s", "x"]',
            "WORKDIR app",
            "ARG VERSION=1",
            "COPY --chmod=755 a /dest/",
            "COPY --link a /dest/",
            "COPY --parents a /dest/",
            "FROM --platform=linux/amd64 ubuntu",
        )
        for instruction in unsupported:
            with self.subTest(instruction=instruction):
                dockerfile = (
                    instruction
                    if instruction.startswith("FROM")
                    else f"FROM ubuntu\n{instruction}\n"
                )
                with self.assertRaises(DockerfileParseError):
                    Sandbox(dockerfile=DockerfileLaunch(LocalDockerContext(dockerfile)))
        self.backend.create.assert_not_called()

    def test_dockerfile_context_uses_base_image_and_applies_after_facades(self):
        context = LocalDockerContext("FROM ubuntu:24.04\nRUN true\n")
        dockerfile = DockerfileLaunch(
            context,
            auto_start_cmd=False,
            run_timeout=300,
        )
        apply_result = DockerfileApplyResult(
            start_cmd=None,
            startup_command=None,
            entrypoint=None,
            warnings=(),
        )
        with patch(
            "akernel_sdk._dockerfile_runner.apply_dockerfile",
            return_value=apply_result,
        ) as apply:
            sandbox = Sandbox(dockerfile=dockerfile)

        spec = self.backend.create.call_args.args[0]
        self.assertEqual(spec.image, "ubuntu:24.04")
        self.assertIs(apply.call_args.args[0], sandbox)
        self.assertIsNotNone(sandbox._files)
        self.assertIsNotNone(sandbox._commands)
        self.assertIsNotNone(sandbox._pty)
        self.assertIs(apply.call_args.args[2], context)
        self.assertFalse(apply.call_args.kwargs["auto_start_cmd"])
        self.assertEqual(apply.call_args.kwargs["run_timeout"], 300)
        self.assertIsNone(sandbox.startup_command)
        sandbox.kill()

    def test_dockerfile_context_exposes_startup_command_handle(self):
        context = LocalDockerContext('FROM ubuntu:24.04\nCMD ["server"]\n')
        startup_handle = object()
        apply_result = DockerfileApplyResult(
            start_cmd=("server",),
            startup_command=startup_handle,
            entrypoint=None,
            warnings=(),
        )
        with patch(
            "akernel_sdk._dockerfile_runner.apply_dockerfile",
            return_value=apply_result,
        ):
            sandbox = Sandbox(dockerfile=DockerfileLaunch(context))

        self.assertIs(sandbox.startup_command, startup_handle)
        sandbox.kill()

    def test_dockerfile_context_without_dispatched_command_has_no_startup_handle(self):
        context = LocalDockerContext("FROM ubuntu:24.04\n")
        for auto_start_cmd in (False, True):
            with self.subTest(auto_start_cmd=auto_start_cmd):
                apply_result = DockerfileApplyResult(
                    start_cmd=None,
                    startup_command=None,
                    entrypoint=None,
                    warnings=(),
                )
                with patch(
                    "akernel_sdk._dockerfile_runner.apply_dockerfile",
                    return_value=apply_result,
                ):
                    sandbox = Sandbox(
                        dockerfile=DockerfileLaunch(
                            context,
                            auto_start_cmd=auto_start_cmd,
                        )
                    )
                self.assertIsNone(sandbox.startup_command)
                sandbox.kill()

    def test_dockerfile_startup_dispatch_failure_rolls_back_and_closes_session(self):
        startup_error = DockerfileBuildError(
            "Failed to dispatch startup command",
            instruction="CMD",
        )
        with patch(
            "akernel_sdk._dockerfile_runner.apply_dockerfile",
            side_effect=startup_error,
        ):
            with self.assertRaises(DockerfileBuildError) as raised:
                Sandbox(
                    dockerfile=DockerfileLaunch(
                        LocalDockerContext('FROM ubuntu\nCMD ["server"]\n')
                    ),
                    detached=True,
                )

        self.assertIs(raised.exception, startup_error)
        self.session.rollback_creation.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_dockerfile_build_failure_rolls_back_and_closes_detached_session(self):
        build_error = DockerfileBuildError("RUN failed")
        with patch(
            "akernel_sdk._dockerfile_runner.apply_dockerfile",
            side_effect=build_error,
        ):
            with self.assertRaises(DockerfileBuildError) as raised:
                Sandbox(
                    dockerfile=DockerfileLaunch(
                        LocalDockerContext("FROM ubuntu\nRUN false\n")
                    ),
                    detached=True,
                )

        self.assertIs(raised.exception, build_error)
        self.session.rollback_creation.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_get_port_url(self):
        with patch.dict(
            os.environ,
            {"AKERNEL_SERVER_ADDRESS": "gateway.example.com"},
            clear=True,
        ):
            sandbox = Sandbox(port_forwardings=[8080])
            self.assertEqual(
                sandbox.get_port_url(8080),
                "http://gateway.example.com/physical-id/8080",
            )
            self.assertEqual(
                sandbox.get_port_url(8080, internal=True),
                "http://gateway.example.com/physical-id/8080",
            )
            with self.assertRaisesRegex(ValueError, "not in port_forwardings"):
                sandbox.get_port_url(9090)
            sandbox.kill()

    def test_update_network_policy_normalizes_and_delegates(self):
        sandbox = Sandbox()
        policy = NetworkPolicy.deny_dns("github.com")

        sandbox.update_network_policy(policy)
        sandbox.update_network_policy(NetworkPolicy())
        sandbox.update_network_policy(None)

        self.assertEqual(
            self.session.update_network_policy.call_args_list,
            [
                unittest.mock.call(policy),
                unittest.mock.call(None),
                unittest.mock.call(None),
            ],
        )
        with self.assertRaises(TypeError):
            sandbox.update_network_policy({"blockNetwork": True})
        sandbox.kill()
        with self.assertRaises(RuntimeError):
            sandbox.update_network_policy(None)


if __name__ == "__main__":
    unittest.main()
