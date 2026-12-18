# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import smoke


class SmokeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        (self.data / "token").write_text("private-token\n")
        (self.data / "public.pem").write_text("test-certificate")
        self.env = {
            "AKERNEL_SERVER_ADDRESS": "127.0.0.1:54001",
            "AKERNEL_TOKEN": "ambient-token",
            "AKERNEL_VERIFY_TLS": "0",
            "SSL_CERT_FILE": "/foreign/ca.pem",
        }
        self.sdk = Mock()
        self.sandbox = self.sdk.Sandbox.return_value
        self.sandbox.id = "sandbox-123"
        self.sandbox.commands.run.return_value = Mock(exit_code=0, stdout="kind-ok")
        self.sandbox.files.read.return_value = "file-round-trip"

    def run_smoke(self, expected=1):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.dict(sys.modules, {"akernel_sdk": self.sdk}),
            patch.dict(os.environ, self.env, clear=True),
            patch("logging.disable"),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(smoke.main(self.data), expected)
        self.assertEqual("passed" in stdout.getvalue(), expected == 0)
        for secret in ("ambient-token", "private-token", "other-secret", "example.test"):
            self.assertNotIn(secret, stdout.getvalue() + stderr.getvalue())
        return stderr.getvalue()

    def test_uses_local_profile_and_releases_sandbox(self):
        def create(**kwargs):
            self.assertEqual(os.environ["AKERNEL_TOKEN"], "private-token")
            self.assertEqual(os.environ["AKERNEL_VERIFY_TLS"], "1")
            self.assertEqual(os.environ["SSL_CERT_FILE"], str(self.data / "public.pem"))
            return self.sandbox

        self.sdk.Sandbox.side_effect = create
        self.assertEqual(self.run_smoke(expected=0), "")
        self.sandbox.commands.run.assert_called_once_with("printf kind-ok")
        self.sandbox.files.write.assert_called_once_with("/tmp/kind-test.txt", "file-round-trip")
        self.sandbox.files.read.assert_called_once_with("/tmp/kind-test.txt")
        self.sandbox.kill.assert_called_once_with()

    def test_invalid_profile_never_falls_back_to_ambient_credentials(self):
        with patch.dict(self.env, AKERNEL_SERVER_ADDRESS="127.0.0.1:8443@foreign.example"):
            self.assertIn("local kind API", self.run_smoke())
        (self.data / "token").write_text("other-secret\ninvalid")
        self.assertIn("load credentials", self.run_smoke())
        (self.data / "token").write_text("private-token")
        (self.data / "public.pem").unlink()
        self.assertIn("load credentials", self.run_smoke())
        self.sdk.Sandbox.assert_not_called()

    def test_reports_workload_then_cleanup_failure_without_leaking_credentials(self):
        self.sandbox.id = "sandbox-private-token"
        self.sandbox.commands.run.side_effect = RuntimeError("command timed out with private-token")
        self.sandbox.kill.side_effect = RuntimeError("wss://example.test/?token=other-secret")
        workload, cleanup = self.run_smoke().splitlines()
        self.assertIn("run command: RuntimeError: command timed out", workload)
        self.assertIn("delete sandbox [redacted]", cleanup)
        self.sandbox.kill.assert_called_once_with()

    def test_failed_delete_fails_an_otherwise_successful_test(self):
        self.sandbox.kill.side_effect = RuntimeError("deletion unconfirmed")
        self.assertIn("delete sandbox sandbox-123: RuntimeError: deletion unconfirmed", self.run_smoke())
        self.sandbox.kill.assert_called_once_with()

    def test_adx_constructor_rollback_is_reported_without_replaying_delete(self):
        failure = RuntimeError("initialization failed")
        failure.environment_id = "environment-123"
        failure.cleanup_errors = (
            RuntimeError("X-Auth: other-secret"),
            RuntimeError("Authorization: Bearer other-secret"),
        )
        self.sdk.Sandbox.side_effect = failure
        errors = self.run_smoke()
        self.assertIn("initialization failed", errors)
        self.assertIn("rollback failed for sandbox environment-123", errors)
        self.sandbox.kill.assert_not_called()
