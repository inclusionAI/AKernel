#!/usr/bin/env python3

"""Focused tests for the standalone deployment driver."""

from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("start.sh")


class StartScriptTest(unittest.TestCase):
    def test_launcher_network_defaults(self) -> None:
        for enabled, backend in ((None, "bpfnat"), ("true", "bpfnat"), ("false", "iptables")):
            with self.subTest(enabled=enabled):
                env = dict(os.environ)
                for key in ("AKERNEL_ENABLE_EGRESS", "AKERNEL_NAT_BACKEND", "AKERNEL_ENABLE_RUNC"):
                    env.pop(key, None)
                if enabled is not None:
                    env["AKERNEL_ENABLE_EGRESS"] = enabled
                result = subprocess.run(
                    ["bash", "-c", 'source "$1"; validate_network_options; '
                     'echo "$AKERNEL_ENABLE_EGRESS $AKERNEL_NAT_BACKEND $AKERNEL_ENABLE_RUNC"',
                     "_", str(SCRIPT)],
                    env=env, check=True, text=True, capture_output=True,
                )
                self.assertEqual(result.stdout.strip(), f"{enabled or 'true'} {backend} false")

    def test_reject_invalid_egress_and_bootstrap_options_at_preflight(self) -> None:
        for key in ("AKERNEL_ENABLE_EGRESS", "AKERNEL_BOOTSTRAP_MODE"):
            with self.subTest(key=key):
                result = subprocess.run(
                    ["bash", "-c", 'source "$1"; validate_host_platform', "_", str(SCRIPT)],
                    env={**os.environ, key: "invalid"}, text=True, capture_output=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(key, result.stdout + result.stderr)

    def test_sdk_environment_follows_selected_host_and_ports(self) -> None:
        cases = (
            ("localhost", "443", "80", "localhost", "https://localhost"),
            ("gateway.example.com", "18443", "18080",
             "gateway.example.com:18443", "https://gateway.example.com:18443"),
        )
        for host, control, data, expected_server, expected_gateway in cases:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                environment = dict(os.environ, TEST_DATA=str(root),
                                   TEST_HOST=host, TEST_CONTROL=control, TEST_PORT=data)
                command = (
                    f'source {SCRIPT}; DATA_DIR="$TEST_DATA"; '
                    'AKERNEL_ENDPOINT_HOST="$TEST_HOST"; '
                    'AKERNEL_CONTROL_PORT="$TEST_CONTROL"; '
                    'AKERNEL_DATA_PORT="$TEST_PORT"; write_sdk_env; '
                    'AKERNEL_GATEWAY_ADDRESS=stale; source "$DATA_DIR/sdk.env"; '
                    'printf "%s\\n%s\\n" "$AKERNEL_SERVER_ADDRESS" '
                    '"${AKERNEL_GATEWAY_ADDRESS:-}"'
                )
                result = subprocess.run(
                    ["bash", "-c", command], env=environment, check=True,
                    text=True, capture_output=True,
                )
                self.assertEqual(result.stdout.splitlines(),
                                 [expected_server, expected_gateway])
                self.assertEqual((root / "sdk.env").stat().st_mode & 0o777, 0o600)

    def test_deployment_generates_reuses_and_exposes_current_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = dict(os.environ, TEST_DATA=str(root))
            command = f'source {SCRIPT}; DATA_DIR="$TEST_DATA"; TOKEN_FILE="$DATA_DIR/token"; configure_auth'
            def initialize():
                return subprocess.run(["bash", "-c", command], env=env, check=True, capture_output=True)
            initialize()
            key = root / "adx/secrets/admin-key"
            token = root / "token"
            original = key.read_text().strip()
            self.assertRegex(original, r"^[0-9a-f]{64}$")
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(token.read_text().strip(), original)
            initialize()
            self.assertEqual(key.read_text().strip(), original)
            rotated = "b" * 64
            key.write_text(rotated)
            initialize()
            self.assertEqual(token.read_text(), rotated)

    def test_deployment_keeps_existing_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "token").write_text("existing-token-" + "a" * 40)
            subprocess.run(["bash", "-c", f'source {SCRIPT}; DATA_DIR="$TEST_DATA"; TOKEN_FILE="$DATA_DIR/token"; configure_auth'], env=dict(os.environ, TEST_DATA=str(root)), check=True, capture_output=True)
            self.assertTrue((root / "token").is_symlink())
            self.assertEqual((root / "token").read_text(), "existing-token-" + "a" * 40)


    def test_node_publishes_distinct_control_and_data_ports(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn(
            '-p "${AKERNEL_CONTROL_BIND}:${AKERNEL_CONTROL_PORT}:8443"',
            script,
        )
        self.assertIn(
            '-p "${AKERNEL_DATA_BIND}:${AKERNEL_DATA_PORT}:8080"',
            script,
        )
        self.assertNotIn("TRAEFIK", script)

    def test_capacity_probe_waits_for_a_registered_node(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / "admin-key"
            token.write_text("test-secret\n", encoding="utf-8")
            fake_curl = root / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/sh
                    cat > /dev/null
                    printf '%s' "$CAPACITY_RESPONSE"
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{root}:{environment['PATH']}"
            command = (
                f"source {SCRIPT!s}; "
                f"TOKEN_FILE={token!s}; "
                "probe_adx_capacity https://127.0.0.1:8443/api/environment/v1/resources"
            )

            for payload, expected in (
                ('{"items":[]}', 1),
                (
                    '{"items":[{"allocatable":{"CPU":1000,"Memory":2048}}]}',
                    0,
                ),
            ):
                with self.subTest(payload=payload):
                    environment["CAPACITY_RESPONSE"] = payload
                    result = subprocess.run(
                        ["bash", "-c", command],
                        check=False,
                        env=environment,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_data_listener_probe_requires_control_api_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_curl = root / "curl"
            fake_curl.write_text(
                "#!/bin/sh\nprintf '%s' \"$DATA_STATUS\"\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{root}:{environment['PATH']}"
            command = (
                f"source {SCRIPT!s}; "
                "probe_adx_data_listener "
                "http://127.0.0.1:8080/api/environment/v1/resources"
            )

            for status, expected in (("426", 0), ("200", 1), ("000", 1)):
                with self.subTest(status=status):
                    environment["DATA_STATUS"] = status
                    result = subprocess.run(
                        ["bash", "-c", command],
                        check=False,
                        env=environment,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_health_probe_reads_token_from_curl_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / "admin-key"
            token.write_text("test-secret\n", encoding="utf-8")
            fake_curl = root / "curl"
            captured = root / "curl-input"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/sh
                    cat > "$CAPTURED_CURL_INPUT"
                    printf '%s\\n' "$@" > "$CAPTURED_CURL_ARGS"
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)

            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{root}:{environment['PATH']}",
                    "CAPTURED_CURL_INPUT": str(captured),
                    "CAPTURED_CURL_ARGS": str(root / "curl-args"),
                }
            )
            command = (
                f"source {SCRIPT!s}; "
                f"TOKEN_FILE={token!s}; "
                "probe_adx_health https://127.0.0.1:8443/healthz"
            )
            subprocess.run(
                ["bash", "-c", command],
                check=True,
                env=environment,
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                captured.read_text(encoding="utf-8"),
                'header = "X-Auth: test-secret"\n',
            )
            arguments = (root / "curl-args").read_text(encoding="utf-8")
            self.assertIn("https://127.0.0.1:8443/healthz", arguments)
            self.assertNotIn("test-secret", arguments)

    def test_health_probe_waits_for_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing-key"
            command = (
                f"source {SCRIPT!s}; "
                f"TOKEN_FILE={missing!s}; "
                "! probe_adx_health https://127.0.0.1:8443/healthz"
            )
            subprocess.run(
                ["bash", "-c", command],
                check=True,
                capture_output=True,
                text=True,
            )

    def test_startup_uses_adx_control_and_data_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            captured = Path(directory) / "endpoints"
            command = (
                f"source {SCRIPT!s}; "
                f"DATA_DIR={directory!s}; "
                "AKERNEL_ENDPOINT_HOST=127.0.0.1; "
                "AKERNEL_CONTROL_PORT=18443; AKERNEL_DATA_PORT=18080; "
                "for name in check_prerequisites cleanup_existing ensure_image "
                "validate_host_platform validate_image_capabilities prepare_data "
                "configure_container_proxy configure_gpu configure_network "
                "prepare_host_network_modules configure_auth start_node_container "
                "show_status log_info; do eval \"$name() { :; }\"; done; "
                "wait_for_ready() { return 1; }; "
                f"wait_for_endpoints() {{ printf '%s\\n' \"$@\" > {captured!s}; }}; "
                "main"
            )
            subprocess.run(
                ["bash", "-c", command],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                captured.read_text().splitlines(),
                ["https://127.0.0.1:18443", "http://127.0.0.1:18080"],
            )


if __name__ == "__main__":
    unittest.main()
