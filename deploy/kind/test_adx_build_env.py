# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import io
import json
import unittest
from unittest.mock import patch

import adx_build_env as adx


def nightly(arch="arm64"):
    root = f"adx/daily/master/linux/{arch}"
    return {
        "schema_version": 1, "platform": "linux", "arch": arch, "channel": "nightly",
        "commit": "a" * 40, "build_id": "example-123",
        "manifest_url": f"{adx.ORIGIN}/{root}/manifest.json",
        "artifacts": [
            {"name": name, "sha256": digit * 64, "object": f"{root}/{name}",
             "url": f"{adx.ORIGIN}/{root}/{name}"}
            for name, digit in (("adx-execd.tar.gz", "1"), ("adx-release.tar.gz", "2"),
                                ("adx-execd.tar.gz.sha256", "3"))
        ],
    }


class AdxBuildEnvTest(unittest.TestCase):
    def test_exports_one_matching_pair_from_a_single_request(self):
        for arch, options in (("arm64", ["--arch", "arm64"]), ("amd64", ["--arch", "amd64", "--commit", "a" * 40])):
            with self.subTest(arch=arch), patch.object(adx, "build_opener") as opener:
                manifest = nightly(arch)
                opener.return_value.open.return_value = io.BytesIO(json.dumps(manifest).encode())
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    adx.main(options)
                opener.return_value.open.assert_called_once_with(manifest["manifest_url"], timeout=20)
                execd, release, _ = manifest["artifacts"]
                self.assertEqual(output.getvalue().splitlines(), [
                    f"# ADX commit={'a' * 40} build_id=example-123",
                    f"export ADX_RELEASE_URL={release['url']}",
                    f"export ADX_RELEASE_SHA256={'2' * 64}",
                    f"export ADX_EXECD_URL={execd['url']}",
                    f"export ADX_EXECD_SHA256={'1' * 64}",
                ])

    def test_rejects_wrong_or_unsafe_identity(self):
        for key, value in (("schema_version", True), ("channel", "release"), ("platform", "darwin"), ("arch", "amd64"),
                           ("manifest_url", "https://example.org"), ("commit", "b" * 39),
                           ("build_id", "build\nexport OTHER=1"), ("artifacts", [None])):
            with self.subTest(key=key), patch.object(adx, "fetch", return_value=nightly() | {key: value}):
                with self.assertRaises(ValueError):
                    adx.build_env("arm64")
        with patch.object(adx, "fetch", return_value=nightly()) as fetch:
            with self.assertRaisesRegex(ValueError, "full"):
                adx.build_env("arm64", "a" * 12)
            fetch.assert_not_called()
            with self.assertRaisesRegex(ValueError, "differs"):
                adx.build_env("arm64", "b" * 40)

    def test_rejects_missing_duplicate_or_mixed_artifacts_without_partial_output(self):
        manifest = nightly()
        execd, release, _ = manifest["artifacts"]
        for invalid in ([], [execd, release, execd], [release, nightly("amd64")["artifacts"][0]],
                        [release, execd | {"name": "other.tar.gz"}],
                        [release, execd | {"build_id": "other-batch"}],
                        [release, execd | {"commit": "b" * 40}],
                        [release, execd | {"object": release["object"]}],
                        [release, execd | {"url": execd["url"].replace("https:", "http:")}],
                        [release, execd | {"url": "https://example.org/adx-execd.tar.gz"}],
                        [release, execd | {"url": execd["url"] + "?x=$(id)"}],
                        [release, execd | {"sha256": "a" * 64 + "\n"}]):
            with patch.object(adx, "fetch", return_value=manifest | {"artifacts": invalid}):
                with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        adx.main(["--arch", "arm64"])
                    self.assertNotEqual(error.exception.code, 0)
                    self.assertEqual(out.getvalue(), "")

    def test_rejects_ambiguous_or_excessive_json(self):
        for raw in (b'{"commit":"a","commit":"b"}', b" " * adx.MANIFEST_LIMIT + b"{}"):
            with patch.object(adx, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(raw)
                with self.assertRaises(ValueError):
                    adx.fetch("https://example.org")


if __name__ == "__main__":
    unittest.main()
