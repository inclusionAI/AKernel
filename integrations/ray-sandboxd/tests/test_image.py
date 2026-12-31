# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from ray.experimental.sandbox.exceptions import SandboxCreationError

from akernel_ray_backend.image import image_workdir


@pytest.fixture
def process_file(tmp_path):
    files = tmp_path / "containers" / "sbox-unit" / "sandbox-files"
    files.mkdir(parents=True)
    return files / "image-process.json"


@pytest.mark.parametrize("user", ["", "0", "0:0"])
def test_image_workdir_reads_daemon_metadata(tmp_path, process_file, user):
    process_file.write_text(
        json.dumps({"version": 1, "cwd": "/app with spaces", "user": user})
    )
    assert image_workdir(tmp_path, "sbox-unit") == "/app with spaces"


@pytest.mark.parametrize(
    "metadata",
    [
        {"version": 2, "cwd": "/app", "user": ""},
        {"version": 1, "cwd": "relative", "user": ""},
        {"version": 1, "cwd": "/app\0bad", "user": ""},
        {"version": 1, "user": ""},
        {"version": 1, "cwd": "/app"},
        {"version": 1, "cwd": "/app", "user": "1000"},
        {"version": 1, "cwd": "/app", "user": "0:1000"},
        {"version": 1, "cwd": "/app", "user": "nobody"},
    ],
)
def test_image_workdir_rejects_invalid_metadata(tmp_path, process_file, metadata):
    process_file.write_text(json.dumps(metadata))
    with pytest.raises(SandboxCreationError):
        image_workdir(tmp_path, "sbox-unit")


def test_image_workdir_requires_private_bundle_file(tmp_path, process_file):
    with pytest.raises(SandboxCreationError):
        image_workdir(tmp_path, "sbox-unit")
    other = tmp_path / "other"
    other.write_text(json.dumps({"version": 1, "cwd": "/other", "user": ""}))
    process_file.symlink_to(other)
    with pytest.raises(SandboxCreationError):
        image_workdir(tmp_path, "sbox-unit")
    with pytest.raises(SandboxCreationError):
        image_workdir(tmp_path, "sbox-other/../sbox-unit")
