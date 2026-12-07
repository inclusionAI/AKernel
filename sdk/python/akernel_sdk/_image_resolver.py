"""Automatically prepare immutable image roots; Docker still performs the build.

The bridge's host-side discovery command uses compose-go and BuildKit's actual
Dockerfile parser. Only OCI manifests/configs pass through the SDK client.
Layer data is supplied by AKernel's image manager through read-only mounts.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._image_plan import (
    _CONFIG_TYPES,
    _INDEX_TYPES,
    _MANIFEST_TYPES,
    DockerImagePreparationError,
    ImageMountPlan,
    _chain_id,
    _digest,
)

_LOG = logging.getLogger(__name__)
ACCEPT = ", ".join((*_INDEX_TYPES, *_MANIFEST_TYPES))
# Same metadata budget as sandboxd's registry_metadata endpoint.
_MAX_METADATA_BYTES = 16 << 20


@dataclass(frozen=True, repr=False)
class _DockerCredentials:
    basic_auth: tuple[str, str] | None = None
    identity_token: str = ""


def _docker_credentials(host: str) -> _DockerCredentials:
    config = Path(os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")))
    path = config / "config.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    server = "https://index.docker.io/v1/" if host == "docker.io" else host
    helpers = data.get("credHelpers", {})
    # Docker Hub uses the index URL. Accept the hostname as a legacy key.
    helper = helpers.get(server, helpers.get(host, data.get("credsStore")))
    if helper:
        result = subprocess.run(
            ["docker-credential-" + helper, "get"],
            input=server,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        if result.returncode:
            # Docker's credential helper protocol reports a missing entry on stdout.
            if result.stdout.strip() == "credentials not found in native keychain":
                return _DockerCredentials()
            raise RuntimeError(f"Docker credential helper failed for {host}")
        credential = json.loads(result.stdout)
        username, secret = credential["Username"], credential["Secret"]
        if not isinstance(username, str) or not isinstance(secret, str):
            raise ValueError("Invalid Docker credential helper response")
        if username == "<token>":
            return _DockerCredentials(identity_token=secret)
        return _DockerCredentials(basic_auth=(username, secret))
    auths = data.get("auths", {})
    for name in (server, host, "https://" + host):
        entry = auths.get(name, {})
        identity_token = entry.get("identitytoken")
        if identity_token:
            if not isinstance(identity_token, str):
                raise ValueError("Invalid Docker identity token")
            return _DockerCredentials(identity_token=identity_token)
        auth = entry.get("auth")
        if auth:
            username, password = (
                base64.b64decode(auth, validate=True).decode().split(":", 1)
            )
            return _DockerCredentials(basic_auth=(username, password))
    return _DockerCredentials()


class RegistryMetadata:
    def __init__(
        self, client: httpx.Client, directory: Path, *, limit: int | None = None
    ):
        self.client = client
        self.directory = directory
        self.limit = limit
        self.tokens: dict[tuple[str, str], str] = {}

    def fetch(
        self, host: str, repository: str, kind: str, selector: str
    ) -> tuple[bytes, str]:
        endpoint = "registry-1.docker.io" if host == "docker.io" else host
        url = f"https://{endpoint}/v2/{repository}/{kind}/{selector}"
        key = (host, repository)
        headers = {"Accept": ACCEPT}
        if key in self.tokens:
            headers["Authorization"] = "Bearer " + self.tokens[key]
        with self.client.stream("GET", url, headers=headers) as response:
            if response.status_code != 401:
                return self._read_metadata(response, selector)
            challenge = response.headers.get("www-authenticate", "")
            try:
                credentials = _docker_credentials(host)
            except (
                ValueError,
                KeyError,
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                raise httpx.RequestError(
                    f"Cannot read registry credentials for {host}"
                ) from exc
            auth = credentials.basic_auth
            if challenge.lower().startswith("bearer "):
                token = self._bearer_token(challenge, credentials)
                self.tokens[key] = token
                headers["Authorization"] = "Bearer " + token
                auth = None
            elif not (challenge.lower().startswith("basic ") and auth):
                response.raise_for_status()
        with self.client.stream("GET", url, headers=headers, auth=auth) as response:
            return self._read_metadata(response, selector)

    def _bearer_token(self, challenge: str, credentials: _DockerCredentials) -> str:
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = fields.get("realm", "")
        if urlsplit(realm).scheme != "https":
            raise httpx.RequestError("Registry token service must use HTTPS")
        if credentials.identity_token:
            # The POST body contains the refresh token. Keep it at the realm URL.
            response = self.client.request(
                "POST",
                realm,
                data={
                    "service": fields.get("service", ""),
                    "scope": fields.get("scope", ""),
                    "client_id": "docker",
                    "grant_type": "refresh_token",
                    "refresh_token": credentials.identity_token,
                },
                auth=None,
                follow_redirects=False,
            )
        else:
            response = self.client.get(
                realm,
                params={k: fields[k] for k in ("service", "scope") if k in fields},
                auth=credentials.basic_auth,
            )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("token") or payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise httpx.RequestError("Registry returned no bearer token")
        return token

    def _read_metadata(
        self, response: httpx.Response, selector: str
    ) -> tuple[bytes, str]:
        response.raise_for_status()
        payload = bytearray()
        for chunk in response.iter_bytes(65536):
            if self.limit is not None and len(payload) + len(chunk) > self.limit:
                raise ValueError(
                    "Image manifest or config exceeds the registry metadata limit"
                )
            payload.extend(chunk)
        actual = "sha256:" + hashlib.sha256(payload).hexdigest()
        for expected in (
            selector if selector.startswith("sha256:") else None,
            response.headers.get("docker-content-digest"),
        ):
            if expected and actual != _digest(expected):
                raise ValueError("Registry metadata digest mismatch")
        return bytes(payload), response.headers.get("Content-Type", "").split(";")[0]

    def prepare(self, reference: str) -> dict[str, Any]:
        repository, separator, selector = reference.partition("@")
        if not separator:
            repository, selector = reference.rsplit(":", 1)
        elif ":" in repository.rsplit("/", 1)[-1]:
            repository = repository.rsplit(":", 1)[0]
        host, name = repository.split("/", 1)
        blobs = []

        def fetch(kind: str, selected: str, descriptor: dict[str, Any] | None = None):
            if descriptor is not None and (
                descriptor["size"] < 0
                or (self.limit is not None and descriptor["size"] > self.limit)
            ):
                raise ValueError("Invalid image metadata descriptor size")
            payload, content_type = self.fetch(host, name, kind, selected)
            obj = json.loads(payload)
            if not isinstance(obj, dict):
                raise ValueError("Expected a registry metadata object")
            digest = "sha256:" + hashlib.sha256(payload).hexdigest()
            if descriptor is not None and len(payload) != descriptor["size"]:
                raise ValueError("Registry metadata size mismatch")
            media_type = (
                (descriptor or {}).get("mediaType")
                or obj.get("mediaType")
                or content_type
            )
            if kind == "manifests":
                supported = _INDEX_TYPES if "manifests" in obj else _MANIFEST_TYPES
                if (
                    media_type not in supported
                    or obj.get("mediaType", media_type) != media_type
                ):
                    raise ValueError("Unsupported image manifest media type")

            result = {"mediaType": media_type, "digest": digest, "size": len(payload)}
            filename = digest.replace(":", "-") + ".json"
            (self.directory / filename).write_bytes(payload)
            blobs.append({"descriptor": result, "file": filename})
            return obj, result

        manifest, target = fetch("manifests", selector)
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
                raise ValueError("Image must contain exactly one linux/amd64 manifest")
            manifest, _ = fetch("manifests", _digest(matches[0]["digest"]), matches[0])
        if "manifests" in manifest:
            raise ValueError("Image index nesting is too deep")
        descriptor = manifest["config"]
        if descriptor["mediaType"] not in _CONFIG_TYPES:
            raise ValueError("Expected an OCI or Docker image config")
        config, config_descriptor = fetch(
            "blobs", _digest(descriptor["digest"]), descriptor
        )
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise ValueError("Image config must match linux/amd64")
        diffs = [_digest(d) for d in config["rootfs"]["diff_ids"]]
        if not diffs:
            raise ValueError("An external image with an empty rootfs cannot be mounted")
        chain = _chain_id(diffs)
        return {
            "reference": repository + "@" + target["digest"],
            "root": "/opt/akernel-images/" + target["digest"][7:],
            "chain_id": chain,
            "target": target,
            "config": config_descriptor,
            "blobs": blobs,
        }


def prepare_compose_images(
    directory: str | Path,
    files: Sequence[str | Path],
    *,
    output_dir: str | Path,
    bridge_binary: str | Path,
    env: Mapping[str, str] | None = None,
) -> ImageMountPlan:
    """Discover Compose/Dockerfile image inputs without building or pulling layers.

    The operator supplies a source-built, version-matched image-bridge helper.
    Credentials stay on the client. Sandboxd's existing image manager owns layer
    distribution, ROFS mounts and shared caching; this stores metadata only.
    Original project files are read without modification.
    """
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    request = {
        "directory": str(Path(directory).resolve()),
        "files": [str(Path(p).resolve()) for p in files],
    }
    binary = str(Path(bridge_binary).resolve())
    # Probe without project data before invoking a possibly older helper. The
    # schema version requires client-file containment before reading Dockerfiles.
    capability = subprocess.run(
        [binary, "--mode", "capabilities"],
        env=dict(env or {}),
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    try:
        supported = (
            capability.returncode == 0
            and json.loads(capability.stdout).get("discover_schema") == 2
        )
    except (ValueError, AttributeError):
        supported = False
    if not supported:
        raise ValueError(
            "Image bridge helper must support discovery schema 2; "
            "install the helper matching this SDK"
        )
    result = subprocess.run(
        [binary, "--mode", "discover"],
        input=json.dumps(request),
        env=dict(env or {}),
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise ValueError("Automatic image discovery failed: " + result.stderr[-1500:])
    references = json.loads(result.stdout)["references"]
    return _prepare_image_plan({ref: ref for ref in references}, output, kind="compose")


def prepare_docker_images(
    images: Mapping[str, str],
    *,
    output_dir: str | Path,
    bridge_binary: str | Path,
) -> ImageMountPlan:
    """Prepare workload names mapped to digest-pinned OCI or Nydus references.

    Docker's reference parser normalizes names and detects conflicting aliases.
    Only manifest and config bytes are fetched on the client. Each successful
    call owns a directory below output_dir, retained for startup and restore.
    """
    if (
        not isinstance(images, Mapping)
        or not images
        or not all(
            isinstance(name, str) and isinstance(source, str)
            for name, source in images.items()
        )
    ):
        raise ValueError(
            "images must be a nonempty mapping of Docker names to pinned references"
        )
    result = subprocess.run(
        [str(Path(bridge_binary).resolve()), "--mode", "normalize-images"],
        input=json.dumps(dict(images)),
        env={},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            "Invalid Docker image mapping or incompatible image bridge: "
            + result.stderr.strip()
        )
    normalized: dict[str, str] = json.loads(result.stdout)
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="docker-images-", dir=output))
    try:
        return _prepare_image_plan(normalized, directory, kind="docker-images")
    except BaseException:
        shutil.rmtree(directory)
        raise


def _prepare_image_plan(
    names: Mapping[str, str], directory: Path, *, kind: str
) -> ImageMountPlan:
    images: dict[str, dict[str, Any]] = {}
    resolved: dict[str, str] = {}
    with httpx.Client(follow_redirects=True, timeout=60) as client:
        registry = RegistryMetadata(
            client,
            directory,
            limit=_MAX_METADATA_BYTES if kind == "docker-images" else None,
        )
        for source in dict.fromkeys(names.values()):
            started = time.monotonic()
            try:
                image = registry.prepare(source)
            except httpx.HTTPError as exc:
                if kind == "compose":
                    raise
                raise DockerImagePreparationError(
                    "registry", [source], str(exc)
                ) from exc
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                RuntimeError,
            ) as exc:
                if kind == "compose":
                    raise
                raise DockerImagePreparationError(
                    "validation", [source], str(exc)
                ) from exc
            images.setdefault(image["reference"], image)
            resolved[source] = image["reference"]
            if kind == "docker-images":
                _LOG.info(
                    "Resolved registry metadata for %s in %.3fs",
                    source,
                    time.monotonic() - started,
                )
    aliases = {name: resolved[source] for name, source in names.items()}
    path = directory / "plan.json"
    path.write_text(
        json.dumps(
            {
                "kind": kind,
                "images": list(images.values()),
                "services": {},
                "aliases": aliases,
                "automatic": kind == "compose",
            },
            indent=2,
        )
    )
    try:
        return ImageMountPlan.load(path, bases_only=True)
    except ValueError as exc:
        if kind == "compose":
            raise
        raise DockerImagePreparationError("validation", images, str(exc)) from exc
