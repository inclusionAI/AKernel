import base64
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

module_spec = importlib.util.spec_from_file_location(
    "provider", Path(__file__).with_name("image_provider.py")
)
provider = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(provider)


class ImageProviderTests(unittest.TestCase):
    def test_metadata_uses_node_authentication_and_checks_digest(self):
        data = b'{"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
        identity = provider.digest(data)
        connection = MagicMock()
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(
            {"data": base64.b64encode(data).decode(), "media_type": "application/json"}
        ).encode()
        with patch.object(provider, "UnixConnection", return_value=connection):
            obj = self.provider.fetch("poc/main", "manifests", identity)
        self.assertEqual(obj["mediaType"], "application/vnd.oci.image.manifest.v1+json")
        self.assertEqual(
            connection.request.call_args.args[:2], ("POST", "/registry_metadata")
        )
        self.assertNotIn(
            "Authorization", connection.request.call_args.kwargs["headers"]
        )
        connection.close.assert_called_once()

    def setUp(self):
        self.provider = provider.ImageProvider("registry.test")


    def test_only_authorized_digest_references_are_accepted(self):
        digest = provider.digest(b"artifact")
        self.assertEqual(
            self.provider.validate_reference("registry.test/poc/main@" + digest),
            ("poc/main", digest),
        )
        for value in [
            "registry.test/poc/main:latest",
            "foreign.test/poc/main@" + digest,
            "registry.test/private/main@" + digest,
            "registry.test/poc/../other@" + digest,
            "registry.test/poc/main@sha256:bad",
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.provider.validate_reference(value)

    def test_single_image_artifact_reads_config_without_mount_or_registration(self):
        config = {
            "os": "linux",
            "architecture": "amd64",
            "rootfs": {"diff_ids": [provider.digest(b"root")]},
            "config": {"Env": ["MODE=native"], "WorkingDir": "/app", "User": "1000"},
        }
        payload = json.dumps(config).encode()
        config_desc = {"digest": provider.digest(payload), "size": len(payload)}
        manifest = {
            "config": config_desc,
            "layers": [{"mediaType": "application/vnd.oci.image.layer.nydus.blob.v1"}],
        }
        reference = "registry.test/poc/main@" + provider.digest(
            json.dumps(manifest).encode()
        )

        def fetch(_repository, kind, selected, descriptor=None):
            if kind == "manifests":
                return manifest
            self.assertEqual(descriptor, config_desc)
            return config

        with patch.object(self.provider, "fetch", side_effect=fetch):
            actual = self.provider.describe_artifact(reference)
        self.assertEqual(
            actual, {"reference": reference, "image_process": config["config"]}
        )
