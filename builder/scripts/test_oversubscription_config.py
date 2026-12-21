#!/usr/bin/env python3
"""Exercise standalone oversubscription configuration and launcher handoffs."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "prepare_oversubscription", ROOT / "builder/scripts/prepare-adx-config.py"
)
CONFIG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONFIG)


class OversubscriptionConfigTest(unittest.TestCase):
    def prepare(self, source, policy="", *, pvm=False):
        with tempfile.TemporaryDirectory() as directory:
            src, dst = Path(directory) / "source.yaml", Path(directory) / "result.yaml"
            src.write_text(yaml.safe_dump(source))
            with patch.dict(os.environ, {"AKERNEL_OVERSUBSCRIPTION": policy, "ENABLE_TRACE": "true"}):
                CONFIG.configure(src, dst, None, "unused", pvm=pvm)
            return yaml.safe_load(dst.read_text())

    def test_egress_and_vm_bootstrap_preserve_runtime_control_and_rootfs(self):
        source = yaml.safe_load((ROOT / "builder/config/adx-standalone.yaml").read_text())
        node = source["service_overrides"]["adxlet"]["config"]
        self.assertNotIn("egress", node)
        self.assertEqual(source["runtime_profile"]["bootstrap"]["type"], "bind")
        with patch.dict(os.environ, {"AKERNEL_ENABLE_EGRESS": "true", "AKERNEL_BOOTSTRAP_MODE": "erofs"}):
            prepared = self.prepare(source)
        updated = prepared["service_overrides"]["adxlet"]["config"]
        self.assertEqual(updated["runtime_control"], node["runtime_control"])
        self.assertEqual(updated["egress"], {"endpoint": "0.0.0.0:19004"})
        self.assertEqual(prepared["runtime_profile"]["rootfs"], source["runtime_profile"]["rootfs"])
        self.assertEqual(prepared["runtime_profile"]["bootstrap"]["root"],
                         "/opt/adx/current/runtime/adx-bootstrap.img")

    def test_default_is_absent_and_native_operator_policy_is_preserved(self):
        source = yaml.safe_load((ROOT / "builder/config/adx-standalone.yaml").read_text())
        for pvm in (False, True):
            prepared = self.prepare(source, pvm=pvm)
            self.assertNotIn("oversubscription", prepared["service_overrides"]["apiserver"]["config"])
        for policy in (None, {}, {"cpu": 3}):
            source["service_overrides"]["apiserver"]["config"]["oversubscription"] = policy
            prepared = self.prepare(source)
            self.assertEqual(prepared["service_overrides"]["apiserver"]["config"]["oversubscription"], policy)

    def test_only_api_servers_receive_ratios_in_compact_and_explicit_profiles(self):
        for source in (
            {"profile": "standalone"},
            {"services": [{"id": role, "role": role} for role in ("apiserver", "adxlet", "coordinator", "ingress")]},
            {"profile": "node"},
        ):
            for policy in ({"cpu": 1.4, "memory": 2, "disk": 8}, {"cpu": 4}, {}):
                prepared = self.prepare(source, json.dumps(policy), pvm=True)
                services = prepared.get("service_overrides", {})
                services = services.items() if services else ((s["role"], s) for s in prepared["services"])
                for role, service in services:
                    config = service.get("config", {})
                    if role == "apiserver":
                        self.assertEqual(config["oversubscription"], policy)
                    else:
                        self.assertNotIn("oversubscription", config)

    def test_invalid_policy_does_not_replace_destination(self):
        for policy in ('null', '[]', '{', '{"cpu":0.9}', '{"memory":true}',
                       '{"disk":"2"}', '{"cpu":NaN}', '{"cpu":Infinity}', '{"gpu":2}'):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as directory:
                dst = Path(directory) / "result.yaml"
                dst.write_text("existing")
                with patch.dict(os.environ, {"AKERNEL_OVERSUBSCRIPTION": policy}):
                    with self.assertRaises(ValueError):
                        CONFIG.configure(ROOT / "builder/config/adx-standalone.yaml", dst, None, "unused")
                self.assertEqual(dst.read_text(), "existing")

    def test_service_generates_and_reuses_policy_profile_without_trace_or_afs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = root / "adx-service.sh"
            fake = root / "adxctl"
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            fake.chmod(0o755)
            launcher.write_text((ROOT / "builder/scripts/adx-service.sh").read_text()
                               .replace("/usr/local/libexec/prepare-adx-config.py", str(ROOT / "builder/scripts/prepare-adx-config.py"))
                               .replace("/opt/adx/current/bin/adxctl", str(fake)))
            environment = dict(os.environ, AKERNEL_ADX_STATE_DIR=str(root),
                               AKERNEL_ADX_CONFIG=str(ROOT / "builder/config/adx-standalone.yaml"),
                               AKERNEL_OVERSUBSCRIPTION='{"cpu":4}',
                               AKERNEL_ADX_MANAGED_CREDENTIALS="local", ENABLE_TRACE="false",
                               AKERNEL_AFS_CHECKPOINTS="false")
            for interval in ("", "0", "60"):
                environment["AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS"] = interval
                for action in ("run", "stop"):
                    result = subprocess.run(
                        ["bash", "-c", 'source "$1"; ensure_public_tls() { :; }; ln() { :; }; main "$2"',
                         "_", str(launcher), action], env=environment, check=False, capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), ["--config", str(root / "standalone-overrides.yaml"), action])
                prepared = yaml.safe_load((root / "standalone-overrides.yaml").read_text())
                self.assertEqual(prepared["service_overrides"]["apiserver"]["config"]["oversubscription"], {"cpu": 4})
                self.assertEqual(prepared["service_overrides"]["coordinator"]["config"]["memory"],
                                 {"reclaim_interval_seconds": int(interval or "0")})

    def test_standalone_launcher_passes_the_exact_policy_to_the_container(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / "docker"
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURED_ARGS"\n')
            fake.chmod(0o755)
            captured = root / "args"
            for policy in ("", '{"cpu": 1.4, "memory": 2}'):
                environment = dict(os.environ, AKERNEL_OVERSUBSCRIPTION=policy,
                                   AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS="0",
                                   CAPTURED_ARGS=str(captured))
                subprocess.run(
                    ["bash", "-c", 'source "$1"; DOCKER_CMD="$2"; start_node_container',
                     "_", str(ROOT / "deploy/standalone/start.sh"), str(fake)],
                    env=environment, check=True, capture_output=True, text=True,
                )
                arguments = captured.read_text().splitlines()
                index = arguments.index("AKERNEL_OVERSUBSCRIPTION=" + policy)
                self.assertEqual(arguments[index - 1], "-e")
                index = arguments.index("AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS=0")
                self.assertEqual(arguments[index - 1], "-e")


if __name__ == "__main__":
    unittest.main()
