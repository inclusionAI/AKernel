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

"""Read the image metadata sandboxd prepares alongside the OCI bundle."""

import json
from pathlib import Path

from ray.experimental.sandbox.exceptions import SandboxCreationError

# StartRequest.inject_entrypoint asks sandboxd to resolve the same image it
# actually mounted, including registry credentials and platform selection.
IMAGE_PROCESS_PATH = "/.ray-sandboxd-image-process.json"


def image_workdir(root: Path, instance: str) -> str:
    """Read sandboxd's private copy of the versioned image process spec."""
    if not instance.startswith("sbox-") or "/" in instance or "\0" in instance:
        raise SandboxCreationError("Invalid sandboxd instance ID")
    try:
        path = (
            root.resolve()
            / "containers"
            / instance
            / "sandbox-files"
            / "image-process.json"
        )
        if path.resolve(strict=True) != path or not path.is_file():
            raise SandboxCreationError("Invalid sandboxd image process path")
        spec = json.loads(path.read_bytes())
    except (OSError, RuntimeError, ValueError) as exc:
        raise SandboxCreationError(
            f"Could not read sandboxd image process metadata for {instance}"
        ) from exc
    if not isinstance(spec, dict) or spec.get("version") != 1:
        raise SandboxCreationError("Unsupported sandboxd image process metadata")
    if spec.get("user") not in ("", "0", "0:0"):
        raise SandboxCreationError("sandboxd requires an image with UID/GID 0")
    # The daemon normalizes an image with no WORKDIR to "/".
    cwd = spec.get("cwd")
    if not isinstance(cwd, str) or not cwd.startswith("/") or "\0" in cwd:
        raise SandboxCreationError("Invalid sandboxd image working directory")
    return cwd


class PassthroughImageManager:
    """Delegate image acquisition to sandboxd during Start."""

    images_dir = ""

    def pull_image(self, image: str, timeout_seconds: float = 120.0, **kwargs) -> str:
        return image

    def release_image(self, *args, **kwargs) -> None:
        pass
