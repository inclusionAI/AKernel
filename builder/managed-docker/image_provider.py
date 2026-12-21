"""Verify immutable build outputs and return their process defaults."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import socket

DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
REFERENCE = re.compile(
    r"(?P<host>[^/]+)/(?P<repo>[a-z0-9][a-z0-9_./-]*)@(?P<digest>sha256:[0-9a-f]{64})\Z"
)


def digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=180)
        self.path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class ImageProvider:
    def __init__(
        self,
        registry: str,
        *,
        image_socket: str = "/run/sandboxd/image-api/image.sock",
        repository_prefix: str = "poc/",
        scheme: str = "https",
    ):
        if scheme not in {"https", "http"}:
            raise ValueError("Registry scheme must be http or https")
        self.registry = registry
        self.scheme = scheme
        self.image_socket = image_socket
        self.repository_prefix = repository_prefix

    def validate_reference(self, reference: str) -> tuple[str, str]:
        match = REFERENCE.fullmatch(reference)
        if not match or match["host"] != self.registry:
            raise ValueError(
                "Expected an immutable artifact in the authorized Registry"
            )
        repository = match["repo"]
        if not repository.startswith(self.repository_prefix) or any(
            p in {"", ".", ".."} for p in repository.split("/")
        ):
            raise ValueError("Artifact is outside the session repository prefix")
        return repository, match["digest"]

    def fetch(
        self, repository: str, kind: str, selected: str, descriptor: dict | None = None
    ) -> dict:
        if kind not in {"manifests", "blobs"} or not DIGEST.fullmatch(selected):
            raise ValueError("Expected a digest-addressed metadata object")
        # Authentication belongs to Sandboxd's Registry client, including native
        # Bearer challenges, scoped token reuse and refresh. Never parse Registry
        # credentials or implement a second authentication protocol in this broker.
        connection = UnixConnection(self.image_socket)
        try:
            connection.request(
                "POST",
                "/registry_metadata",
                body=json.dumps(
                    {
                        "reference": f"{self.registry}/{repository}@{selected}",
                        "kind": kind,
                        "insecure": self.scheme == "http",
                    }
                ),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(
                    f"Registry metadata preparation failed: HTTP {response.status}"
                )
            result = json.loads(response.read(24 * 1024**2))
            payload = base64.b64decode(result["data"], validate=True)
        finally:
            connection.close()
        if len(payload) > 16 * 1024**2 or digest(payload) != selected:
            raise ValueError("Metadata size or digest mismatch")
        if descriptor and (
            descriptor["size"] != len(payload) or descriptor["digest"] != selected
        ):
            raise ValueError("Metadata descriptor mismatch")
        return json.loads(payload)

    def describe_artifact(self, reference: str) -> dict:
        repository, selected = self.validate_reference(reference)
        manifest = self.fetch(repository, "manifests", selected)
        for _ in range(4):
            if "manifests" not in manifest:
                break
            matches = [
                d
                for d in manifest["manifests"]
                if d.get("platform", {}).get("os") == "linux"
                and d.get("platform", {}).get("architecture") == "amd64"
            ]
            if len(matches) != 1:
                raise ValueError("Expected exactly one linux/amd64 image")
            descriptor = matches[0]
            manifest = self.fetch(
                repository, "manifests", descriptor["digest"], descriptor
            )
        if "manifests" in manifest:
            raise ValueError("Image index nesting exceeds the limit")
        if not any(
            "nydus" in json.dumps(d).lower() for d in manifest.get("layers", [])
        ):
            raise ValueError("Managed artifact must contain Nydus layers")
        config_descriptor = manifest["config"]
        config = self.fetch(
            repository, "blobs", config_descriptor["digest"], config_descriptor
        )
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise ValueError("Image config platform mismatch")
        return {"reference": reference, "image_process": config.get("config", {})}
