import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class AdxServiceTest(unittest.TestCase):
    def test_inherits_only_adx_container_environment_and_preserves_overrides(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "environ"
            source.write_bytes(
                b"AKERNEL_ADX_BRIDGE_IP=10.99.0.7\0"
                b"AKERNEL_ADX_CONFIG=/etc/akernel/adx-node.yaml\0"
                b"AKERNEL_ENABLE_EGRESS=true\0AKERNEL_BOOTSTRAP_MODE=erofs\0"
                b"AKERNEL_ADX_MANAGED_CREDENTIALS=external\0"
                b'AKERNEL_OVERSUBSCRIPTION={"cpu":4}\0'
                b"ADX_REDIS_URL=redis://example/\0"
                b"ADX_EXECD_HTTP_TOKEN=test-execd-token\0"
                b"EXECD_HTTP_TOKEN=must-not-inherit-directly\0"
                b"ADX_NODE_UPGRADE_ISOLATED=true\0"
                b"NODE_NAME=node-from-pod\0INSTANCE_IP=192.0.2.10\0"
                b"AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS=60\0"
                b"AWS_ACCESS_KEY_ID=test-access\0AWS_SECRET_ACCESS_KEY=test-secret\0"
                b"AWS_SESSION_TOKEN=test-session\0AWS_EC2_METADATA_DISABLED=true\0"
                b"UNRELATED_PRIVATE_SETTING=must-not-inherit\0"
            )
            environment = {
                "PATH": os.environ["PATH"],
                "NODE_NAME": "explicit-node",
            }
            script = Path(__file__).with_name("adx-service.sh")
            result = subprocess.run(
                ["bash", "-c", 'source "$1"; load_container_environment "$2"; '
                 'python3 -c "import json, os; print(json.dumps(dict(os.environ)))"',
                 "_", str(script), str(source)],
                check=True, env=environment, capture_output=True, text=True,
            )
            inherited = json.loads(result.stdout)
            self.assertEqual(inherited["AKERNEL_ADX_BRIDGE_IP"], "10.99.0.7")
            self.assertEqual(inherited["AKERNEL_ADX_CONFIG"], "/etc/akernel/adx-node.yaml")
            self.assertEqual(inherited["AKERNEL_ADX_MANAGED_CREDENTIALS"], "external")
            self.assertEqual(inherited["AKERNEL_ENABLE_EGRESS"], "true")
            self.assertEqual(inherited["AKERNEL_BOOTSTRAP_MODE"], "erofs")
            self.assertEqual(inherited["ADX_REDIS_URL"], "redis://example/")
            self.assertEqual(inherited["ADX_EXECD_HTTP_TOKEN"], "test-execd-token")
            self.assertNotIn("EXECD_HTTP_TOKEN", inherited)
            self.assertEqual(inherited["ADX_NODE_UPGRADE_ISOLATED"], "true")
            self.assertEqual(json.loads(inherited["AKERNEL_OVERSUBSCRIPTION"]), {"cpu": 4})
            self.assertEqual(inherited["NODE_NAME"], "explicit-node")
            self.assertEqual(inherited["INSTANCE_IP"], "192.0.2.10")
            self.assertEqual(inherited["AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS"], "60")
            self.assertEqual(inherited["AWS_ACCESS_KEY_ID"], "test-access")
            self.assertEqual(inherited["AWS_SECRET_ACCESS_KEY"], "test-secret")
            self.assertEqual(inherited["AWS_SESSION_TOKEN"], "test-session")
            self.assertEqual(inherited["AWS_EC2_METADATA_DISABLED"], "true")
            self.assertNotIn("UNRELATED_PRIVATE_SETTING", inherited)

    def test_only_generates_and_reuses_public_https_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "adx"
            script = Path(__file__).with_name("adx-service.sh")
            environment = dict(os.environ, AKERNEL_ADX_STATE_DIR=str(state))

            subprocess.run(["bash", "-c", 'source "$1"; ensure_public_tls "$AKERNEL_ADX_STATE_DIR"', "_", str(script)], check=True, env=environment)
            initial = {
                p.relative_to(state): p.read_bytes()
                for p in state.rglob("*")
                if p.is_file()
            }
            subprocess.run(["bash", "-c", 'source "$1"; ensure_public_tls "$AKERNEL_ADX_STATE_DIR"', "_", str(script)], check=True, env=environment)
            self.assertEqual(
                initial,
                {
                    p.relative_to(state): p.read_bytes()
                    for p in state.rglob("*")
                    if p.is_file()
                },
            )

            tls = state / "tls"
            self.assertEqual(
                {p.name for p in tls.iterdir()},
                {"ingress-public.pem", "ingress-public.key"},
            )
            subprocess.run(
                [
                    "openssl",
                    "verify",
                    "-CAfile",
                    tls / "ingress-public.pem",
                    tls / "ingress-public.pem",
                ],
                check=True, capture_output=True, text=True,
            )
            self.assertFalse((state / "secrets/admin-key").exists())


if __name__ == "__main__":
    unittest.main()
