#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Print opt-in AKernel build overrides from one official ADX nightly manifest."""

import argparse
from http.client import HTTPException
import json
import re
from urllib.request import HTTPRedirectHandler, build_opener


ORIGIN = "https://agent-dx.obs.cn-southwest-2.myhuaweicloud.com"
ARCHES = ("arm64", "amd64")
COMMIT = re.compile(r"[0-9a-f]{40}")
MANIFEST_LIMIT = 64 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def fetch(url):
    with build_opener(NoRedirect).open(url, timeout=20) as response:
        data = response.read(MANIFEST_LIMIT + 1)
    if len(data) > MANIFEST_LIMIT:
        raise ValueError("oversized ADX manifest")
    return json.loads(data, object_pairs_hook=unique_keys)


def build_env(arch, expected_commit=None):
    if arch not in ARCHES:
        raise ValueError("unsupported architecture")
    if expected_commit is not None and not COMMIT.fullmatch(expected_commit):
        raise ValueError("--commit requires a full 40-character lowercase Git SHA")

    root = f"adx/daily/master/linux/{arch}"
    url = f"{ORIGIN}/{root}/manifest.json"
    manifest = fetch(url)
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1
            or manifest.get("channel") != "nightly" or manifest.get("platform") != "linux"
            or manifest.get("arch") != arch or manifest.get("manifest_url") != url):
        raise ValueError(f"expected the ADX nightly manifest for linux/{arch}")

    commit = manifest.get("commit")
    build_id = manifest.get("build_id")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError("invalid ADX source commit")
    if not isinstance(build_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", build_id):
        raise ValueError("invalid ADX build ID")
    if expected_commit is not None and commit != expected_commit:
        raise ValueError(f"nightly commit {commit} differs from --commit {expected_commit}")

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not all(isinstance(a, dict) for a in artifacts):
        raise ValueError("invalid ADX artifacts")
    lines = [f"# ADX commit={commit} build_id={build_id}"]
    for component in ("release", "execd"):
        name = f"adx-{component}.tar.gz"
        matches = [a for a in artifacts if a.get("name") == name]
        if len(matches) != 1:
            raise ValueError(f"expected exactly one {name}")
        item = matches[0]
        if item.get("build_id", build_id) != build_id or item.get("commit", commit) != commit:
            raise ValueError(f"mismatched ADX build for {name}")
        digest = item.get("sha256")
        # Construct shell values locally. Never interpolate arbitrary manifest URLs.
        path = f"{root}/{name}"
        if item.get("object") != path or item.get("url") != f"{ORIGIN}/{path}":
            raise ValueError(f"unexpected ADX location for {name}")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"invalid SHA-256 for {name}")
        key = f"ADX_{component.upper()}"
        lines.extend((f"export {key}_URL={ORIGIN}/{path}", f"export {key}_SHA256={digest}"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=ARCHES, required=True, help="Linux architecture of the target node")
    parser.add_argument("--commit", help="require this full Git SHA for the current nightly")
    args = parser.parse_args(argv)
    try:
        print(build_env(args.arch, args.commit))
    except (OSError, HTTPException, ValueError, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
