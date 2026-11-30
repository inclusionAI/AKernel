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

"""Per-sandbox HTTP timeout through the real ADX request encoder."""

import json
import os
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import httpx

from akernel_sdk import BackendOperationError, HttpReverseTunnel
from akernel_sdk._addresses import Endpoint
from akernel_sdk._backends import adx
from akernel_sdk._backends.base import BackendConfig
from tests.unit.test_adx_backend import _spec
from tests.unit.test_restore_failures import restore_spec


class ReverseTunnelTimeoutTest(unittest.TestCase):
    def setUp(self):
        self.backend = adx.AdxBackend(
            BackendConfig(
                Endpoint("api.example", 443, "https", True),
                Endpoint("gateway.example", 443, "https", True),
                "test-only",
                True,
            )
        )

    @contextmanager
    def tunnel_session(self, tunnel, *, confirmed_seconds, restore=False):
        calls = []
        bodies = []

        def send(_client, request, **_kwargs):
            calls.append((request.method, request.url.path))
            if request.url.path.endswith("/capabilities"):
                return httpx.Response(
                    200,
                    json={"capabilities": ["tunnel-http-timeout-v1"]},
                    request=request,
                )
            if request.url.path.endswith("/environments"):
                bodies.append(json.loads(request.content))
                tunnel_response = {}
                if confirmed_seconds is not None:
                    tunnel_response["httpTimeoutSeconds"] = confirmed_seconds
                payload = {
                    "environmentId": "default-timeout-test",
                    "status": "running",
                    "newlyCreated": True,
                    "tunnel": tunnel_response,
                }
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content="event: final\ndata: " + json.dumps(payload) + "\n\n",
                    request=request,
                )
            if request.url.path == "/api/instances":
                return httpx.Response(
                    200,
                    json=[{"id": "default-timeout-test", "status": "running"}],
                    request=request,
                )
            if request.url.path.endswith("/pause"):
                return httpx.Response(
                    409, json={"message": "pause rejected"}, request=request
                )
            return httpx.Response(200, json={"processes": []}, request=request)

        with patch.object(httpx.Client, "send", autospec=True, side_effect=send):
            if restore:
                session = self.backend.from_snapshot(
                    restore_spec(reverse_tunnel=tunnel)
                )
            else:
                session = self.backend.create(_spec(reverse_tunnel=tunnel))
            try:
                self.assertEqual(len(bodies), 1)
                self.assertNotIn("ADX_TUNNEL_HTTP_TIMEOUT", bodies[0].get("env", {}))
                yield session, calls, bodies[0]
            finally:
                session.close()

    def exercise(self, seconds, *, restore=False):
        tunnel = HttpReverseTunnel(
            "http://127.0.0.1:9000", http_timeout_seconds=seconds
        )
        with patch("adx_environment.tunnel_client.TunnelClient") as client:
            client.return_value.start.return_value = True
            with self.tunnel_session(
                tunnel, confirmed_seconds=seconds, restore=restore
            ) as (_, calls, body):
                return calls, body, client.call_args.kwargs

    def test_fresh_create_confirms_timeout_and_configures_both_ends(self):
        calls, body, client = self.exercise(3600)
        self.assertEqual(calls[0][1], "/api/environment/v1/capabilities")
        self.assertEqual(body["tunnel"]["httpTimeoutSeconds"], 3600)
        self.assertEqual(client["http_timeout_seconds"], 3600)

    def test_omitted_timeout_preserves_deployment_and_sdk_defaults(self):
        calls, body, client = self.exercise(None)
        self.assertFalse(any(path.endswith("/capabilities") for _, path in calls))
        self.assertNotIn("httpTimeoutSeconds", body["tunnel"])
        self.assertNotIn("http_timeout_seconds", client)

    def test_snapshot_restore_inherits_without_sending_a_timeout_override(self):
        calls, body, client = self.exercise(3600, restore=True)
        self.assertEqual(body["snapshotId"], "saved")
        self.assertNotIn("httpTimeoutSeconds", body["tunnel"])
        self.assertFalse(any(path.endswith("/capabilities") for _, path in calls))
        self.assertEqual(client["http_timeout_seconds"], 3600)

    def test_failed_pause_preserves_effective_snapshot_tunnel_timeout(self):
        for requested, confirmed, effective in (
            (None, 3600, 3600),
            (1800, 3600, 3600),
            (None, None, 37.5),
        ):
            tunnel = HttpReverseTunnel(
                "http://127.0.0.1:9000", http_timeout_seconds=requested
            )
            with (
                self.subTest(requested=requested, confirmed=confirmed),
                patch.dict(os.environ, {"ADX_TUNNEL_HTTP_TIMEOUT": "37.5"}),
                patch.object(adx.TunnelClient, "start", return_value=True) as start,
                self.tunnel_session(
                    tunnel, confirmed_seconds=confirmed, restore=True
                ) as (session, _, _),
            ):
                native = session._sandbox
                initial = native._tunnel_client
                self.assertEqual(initial._http_timeout, httpx.Timeout(effective))
                with (
                    patch.dict(os.environ, {"ADX_TUNNEL_HTTP_TIMEOUT": "600"}),
                    self.assertRaises(BackendOperationError) as raised,
                ):
                    session.pause(timeout=30)
                self.assertEqual(raised.exception.status_code, 409)
                self.assertIsNot(native._tunnel_client, initial)
                self.assertEqual(start.call_count, 2)
                self.assertEqual(
                    native._tunnel_client._http_timeout, httpx.Timeout(effective)
                )

    def test_rebinding_preserves_explicit_client_timeout(self):
        sandbox = MagicMock(id="default-timeout-test")
        tunnel = HttpReverseTunnel(
            "http://127.0.0.1:9000", http_timeout_seconds=3600
        )
        with patch.object(adx, "TunnelClient") as client:
            client.return_value.start.return_value = True
            adx._bind_tunnel(sandbox, tunnel, self.backend._connection)
            self.assertEqual(client.call_args.kwargs["http_timeout_seconds"], 3600)

    def test_http_timeout_validates_integer_seconds(self):
        for seconds in (1, 3600, 86400):
            self.assertEqual(
                HttpReverseTunnel("localhost:9000", http_timeout_seconds=seconds)
                .http_timeout_seconds,
                seconds,
            )
        for seconds in (True, 1.5, "3600"):
            with self.subTest(seconds=seconds), self.assertRaises(TypeError):
                HttpReverseTunnel("localhost:9000", http_timeout_seconds=seconds)
        for seconds in (0, -1, 86401):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                HttpReverseTunnel("localhost:9000", http_timeout_seconds=seconds)
