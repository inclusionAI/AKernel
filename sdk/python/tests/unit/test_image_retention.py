import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from akernel_sdk import release_image
from akernel_sdk._backends.errors import BackendOperationError
from akernel_sdk._ephemeral_images import Retention


class ImageRetentionTest(unittest.TestCase):
    def test_release_requires_a_digest_and_identifies_missing_receipts(self):
        from akernel_sdk import NotFoundException

        ref = "registry.test/repo@sha256:" + "a" * 64
        with (
            patch.dict(
                "os.environ",
                {
                    "AKERNEL_TOKEN": "fixture",
                    "AKERNEL_SERVER_ADDRESS": "http://localhost",
                },
                clear=True,
            ),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            with self.assertRaisesRegex(ValueError, "immutable"):
                release_image("registry.test/repo:latest")
            post.assert_not_called()
            post.return_value = httpx.Response(202, json={"expires_at": 42})
            release_image(ref)
            self.assertTrue(post.call_args.args[0].endswith("/images/release"))
            self.assertEqual(post.call_args.kwargs["json"], {"reference": ref})
            post.return_value = httpx.Response(404, json={"code": "IMAGE_NOT_FOUND"})
            with self.assertRaises(NotFoundException) as caught:
                release_image(ref)
            self.assertEqual(caught.exception.status_code, 404)
            post.return_value = httpx.Response(307, json={})
            with self.assertRaises(BackendOperationError):
                release_image(ref)

    def test_public_scope_resolves_arbitrary_qualified_images(self):
        image = "registry.test/team/export@sha256:" + "e" * 64
        with (
            patch.dict(
                "os.environ",
                {
                    "AKERNEL_TOKEN": "fixture",
                    "AKERNEL_SERVER_ADDRESS": "http://localhost",
                },
                clear=True,
            ),
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            self.assertIsNone(Retention.for_image(None))
            self.assertIsNone(Retention.for_image("busybox:latest"))
            post.assert_not_called()
            post.return_value = httpx.Response(200, json={"managed": False})
            self.assertIsNone(Retention.for_image(image))
            post.return_value = httpx.Response(200, json={"managed": True})
            self.assertIsInstance(Retention.for_image("https://" + image), Retention)
            self.assertEqual(post.call_args.kwargs["json"], {"reference": image})
            post.return_value = httpx.Response(404, text="no route")
            self.assertIsNone(Retention.for_image(image))
            for response in (
                httpx.Response(200, json={"managed": 1}),
                httpx.Response(401, json={"error": "credential rejected"}),
                httpx.Response(503, json={"error": "policy unavailable"}),
                httpx.Response(307, text="unexpected redirect"),
            ):
                with self.subTest(status=response.status_code):
                    post.return_value = response
                    with self.assertRaises(BackendOperationError):
                        Retention.for_image(image)

    def test_explicit_retention_endpoint_requires_a_scope_response(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("akernel_sdk._ephemeral_images.httpx.post") as post,
        ):
            token = Path(directory) / "token"
            token.write_text("fixture")
            post.return_value = httpx.Response(404, text="missing")
            with (
                patch.dict(
                    "os.environ",
                    {
                        "AKERNEL_IMAGE_RETENTION_URL": "http://127.0.0.1:9880",
                        "AKERNEL_IMAGE_RETENTION_TOKEN_FILE": str(token),
                    },
                    clear=True,
                ),
                self.assertRaisesRegex(BackendOperationError, "lifecycle route"),
            ):
                Retention.for_image("registry.test/team/export:latest")
