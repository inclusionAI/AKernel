"""Explicit clients must never leak credentials or configuration globally."""

import os
import ssl
import unittest
from unittest.mock import MagicMock, patch

import httpx

from akernel_sdk import Client, Mount, Sandbox
from akernel_sdk.types import SandboxInfo


class ClientTest(unittest.TestCase):
    def backend(self, identity):
        backend = MagicMock()
        session = backend.create.return_value
        session.id = identity
        session.get_info.return_value = SandboxInfo(
            identity, "running", 1000, 1024, "python"
        )
        return backend

    def test_two_clients_isolate_credentials_gateway_and_resource_factories(self):
        first, second, default = (self.backend(n) for n in ("a", "b", "default"))
        before = dict(os.environ)
        with (
            patch(
                "akernel_sdk._client.new_backend", side_effect=[first, second]
            ) as factory,
            patch("akernel_sdk.sandbox.load_backend", return_value=default),
        ):
            a = Client(
                api_url="https://api-a:8443",
                api_key="test-a",
                gateway_address="https://gateway-a",
            )
            b = Client(
                server_address="https://api-b",
                token="test-b",
                gateway_address="http://gateway-b:8080",
            )
            with a.Sandbox.create(image="python", port_forwardings=[8080]) as sa:
                with b.Sandbox.create(image="python", port_forwardings=[8080]) as sb:
                    with Sandbox() as sd:
                        self.assertEqual((sa.id, sb.id, sd.id), ("a", "b", "default"))
                        self.assertEqual(
                            sa.get_port_url(8080), "https://gateway-a/a/8080"
                        )
                        self.assertEqual(
                            sb.get_port_url(8080), "http://gateway-b:8080/b/8080"
                        )
            configs = [call.args[0] for call in factory.call_args_list]
            self.assertEqual([c.token for c in configs], ["test-a", "test-b"])
            self.assertEqual([c.api_endpoint.host for c in configs], ["api-a", "api-b"])
            self.assertNotIn("test-a", repr(configs[0]))
            self.assertEqual(dict(os.environ), before)

    def test_explicit_clients_bind_every_image_operation_to_their_cluster(self):
        reference = "registry.test/builds/root@sha256:" + "1" * 64
        for env in (
            {},
            {
                "AKERNEL_SERVER_ADDRESS": "other.test",
                "AKERNEL_TOKEN": "other",
                "AKERNEL_IMAGE_RETENTION_URL": "https://private.test",
                "AKERNEL_IMAGE_RETENTION_TOKEN_FILE": "/missing/credential",
            },
        ):
            backends = [self.backend(name) for name in ("a", "b")]
            actions = {"a": [], "b": []}

            def post(url, *, json, headers, verify, _actions=actions, **_):
                cluster = httpx.URL(url).host.split(".")[0]
                self.assertEqual(headers["Authorization"], "Bearer key-" + cluster)
                self.assertEqual(
                    verify.verify_mode,
                    ssl.CERT_REQUIRED if cluster == "a" else ssl.CERT_NONE,
                )
                action = url.rsplit("/", 1)[1]
                _actions[cluster].append(action)
                if action == "bind" or action == "finish":
                    self.assertEqual(json["hold"], cluster + "-lease")
                return httpx.Response(
                    200, json={"managed": True, "id": cluster + "-lease"}
                )

            with (
                self.subTest(environment=bool(env)),
                patch.dict(os.environ, env, clear=True),
                patch("akernel_sdk._client.new_backend", side_effect=backends),
                patch("akernel_sdk._ephemeral_images.httpx.post", side_effect=post),
            ):
                for cluster, backend in zip(("a", "b"), backends, strict=True):
                    client = Client(
                        api_url=f"https://{cluster}.test",
                        api_key="key-" + cluster,
                        verify_tls=cluster == "a",
                    )
                    backend.create.return_value.terminate.return_value = True
                    sandbox = client.Sandbox(image=reference)
                    sandbox.create_snapshot("work")
                    sandbox.kill()
                    for launch, options in (
                        (client.Sandbox, {}),
                        (client.Sandbox.from_snapshot, {"snapshot_id": "saved"}),
                    ):
                        with self.assertRaisesRegex(ValueError, "durable"):
                            launch(
                                mounts=[Mount("/tool", image_url=reference)], **options
                            )
                    self.assertEqual(
                        actions[cluster],
                        [
                            "scope",
                            "acquire",
                            "bind",
                            "protect-snapshots",
                            "finish",
                            "scope",
                            "scope",
                        ],
                    )
                    self.assertEqual(backend.create.call_count, 1)
                    backend.from_snapshot.assert_not_called()

    def test_explicit_origin_default_ports_ignore_scheme_case(self):
        with patch("akernel_sdk._client.new_backend") as factory:
            Client(
                api_url="HTTP://api",
                api_key="test",
                gateway_address="HTTPS://gateway",
            )
        config = factory.call_args.args[0]
        self.assertEqual(config.api_endpoint.base_url(), "http://api")
        self.assertEqual(config.gateway_endpoint.base_url(), "https://gateway")

    def test_api_ports_match_for_explicit_and_environment_addresses(self):
        for address, expected in (
            ("HTTP://api", "http://api:80"),
            ("http://api", "http://api:80"),
            ("http://api:8080", "http://api:8080"),
            ("api", "https://api:443"),
        ):
            with (
                self.subTest(address=address),
                patch.dict(os.environ, {"AKERNEL_SERVER_ADDRESS": address}, clear=True),
                patch("akernel_sdk._client.new_backend") as factory,
            ):
                Client(api_key="test")
                endpoint = factory.call_args.args[0].api_endpoint
                self.assertEqual(endpoint.base_url(omit_default_port=False), expected)
                Client(api_url=address, api_key="test")
                self.assertEqual(factory.call_args.args[0].api_endpoint, endpoint)

    def test_invalid_aliases_and_credentials_fail_before_backend(self):
        with patch("akernel_sdk._client.new_backend") as factory:
            for options in (
                {
                    "server_address": "https://api",
                    "api_url": "https://other",
                    "token": "test",
                },
                {"server_address": "https://api", "token": "test", "api_key": "other"},
                {"server_address": "https://api", "token": ""},
                {"server_address": 42, "token": "test"},
                {"server_address": "https://api/prefix", "token": "test"},
                {"server_address": "https://user:secret@api", "token": "test"},
                {"server_address": "ftp://api", "token": "test"},
                {"server_address": "https://api?key=bad", "token": "test"},
                {"server_address": "https://api", "token": "test", "verify_tls": 1},
            ):
                with (
                    self.subTest(options=options),
                    self.assertRaises((TypeError, ValueError)),
                ):
                    Client(**options)
            factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
