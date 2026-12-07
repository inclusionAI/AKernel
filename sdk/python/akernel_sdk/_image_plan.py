"""Startup-declared, immutable Docker images mounted by AKernel.

The snapshotter and guest bootstrap originate from tianyuzhou95's image-bridge
POC, agent-worker commit 9b3434d36086d920b6bb7f3322da642381a254b8.
Docker keeps ownership of container lifecycle; this module stages the mount plan.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


class DockerImagePreparationError(RuntimeError):
    """A preparation failure, with its stage and the affected image references."""

    def __init__(self, stage: str, images: Iterable[str], detail: str):
        self.stage = stage
        self.images = tuple(images)
        super().__init__(f"{stage} [{', '.join(self.images)}]: {detail}")


def _digest(value: Any) -> str:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None
    ):
        raise ValueError("Image bridge requires sha256 image and metadata digests")
    return value


def _chain_id(diffs: list[str]) -> str:
    if not diffs:
        raise ValueError("Mounted external images require a nonempty rootfs")
    chain = _digest(diffs[0])
    for diff in diffs[1:]:
        chain = (
            "sha256:" + hashlib.sha256(f"{chain} {_digest(diff)}".encode()).hexdigest()
        )
    return chain


_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_CONFIG_TYPES = (
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
)


def _validate_named_manifest(reference: str, manifest: dict[str, Any]) -> str | None:
    if (
        manifest.get("schemaVersion") != 2
        or manifest["config"]["mediaType"] not in _CONFIG_TYPES
    ):
        raise ValueError("Expected a schema 2 image manifest and image config")
    layers = manifest["layers"]
    if not isinstance(layers, list) or not layers:
        raise ValueError("A named image requires a nonempty layer list")
    nydus_blob = "application/vnd.oci.image.layer.nydus.blob.v1"
    bootstrap = layers[-1].get("annotations", {})
    version = None
    if "containerd.io/snapshot/nydus-bootstrap" in bootstrap:
        version = bootstrap.get("containerd.io/snapshot/nydus-fs-version")
        if version is not None and version not in ("5", "6"):
            raise DockerImagePreparationError(
                "unsupported_format",
                [reference],
                f"Unknown Nydus RAFS version {version!r}",
            )
    elif any(layer.get("mediaType") == nydus_blob for layer in layers):
        raise ValueError("Nydus layers require a final bootstrap layer")
    for layer in layers:
        _digest(layer["digest"])
        if (
            type(layer["size"]) is not int
            or layer["size"] < 0
            or not layer.get("mediaType")
        ):
            raise ValueError("Invalid image layer descriptor")
    return version


def _validate_image_config(
    image: dict[str, Any], payloads: dict[str, Any], *, named: bool = False
) -> str | None:
    """Bind the mounted chain to the selected immutable OCI configuration."""
    try:
        manifest = payloads[image["target"]["digest"]]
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
                raise ValueError("Image plan requires one linux/amd64 manifest")
            manifest = payloads[_digest(matches[0]["digest"])]
        version = (
            _validate_named_manifest(image["reference"], manifest) if named else None
        )
        expected = manifest["config"]
        if any(
            expected[k] != image["config"][k] for k in ("digest", "size", "mediaType")
        ):
            raise ValueError("Image config is not selected by its target manifest")
        config = payloads[_digest(expected["digest"])]
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise ValueError("Image config must match linux/amd64")
        rootfs = config["rootfs"]
        diffs = rootfs["diff_ids"]
        if (
            rootfs.get("type") != "layers"
            or not isinstance(diffs, list)
            or len(diffs) != len(manifest["layers"])
        ):
            raise ValueError("Image rootfs and manifest layer list disagree")
        if _chain_id(diffs) != image["chain_id"]:
            raise ValueError("Image chain ID does not match its rootfs configuration")
        return version
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(
            "Image plan has incomplete OCI manifest/config metadata"
        ) from error


def _validate_image(
    image: dict[str, Any], directory: Path, *, named: bool
) -> str | None:
    reference = image["reference"]
    digest = _digest(image["target"]["digest"])
    if (
        not reference.endswith("@" + digest)
        or image["root"] != "/opt/akernel-images/" + digest[7:]
    ):
        raise ValueError("Image reference, digest and immutable mount disagree")
    _digest(image["chain_id"])
    descriptors = {}
    payloads = {}
    for blob in image["blobs"]:
        name = blob["file"]
        if not isinstance(name, str) or Path(name).name != name:
            raise ValueError("Image metadata must be a sibling filename")
        metadata = directory / name
        if metadata.is_symlink():
            raise ValueError("Image metadata must not be a symlink")
        payload = metadata.read_bytes()
        descriptor = blob["descriptor"]
        actual = "sha256:" + hashlib.sha256(payload).hexdigest()
        if (
            actual != _digest(descriptor["digest"])
            or len(payload) != descriptor["size"]
        ):
            raise ValueError("Image metadata digest or size mismatch")
        descriptors[actual] = descriptor
        payloads[actual] = json.loads(payload)
    for descriptor in (image["target"], image["config"]):
        stored = descriptors.get(_digest(descriptor["digest"]))
        if stored is None or any(
            stored[key] != descriptor[key] for key in ("size", "mediaType")
        ):
            raise ValueError(
                "Image plan is missing its matching manifest or config descriptor"
            )
    return _validate_image_config(image, payloads, named=named)


@dataclass(frozen=True)
class ImageMountPlan:
    directory: Path
    images: list[dict[str, Any]]
    services: dict[str, str]
    aliases: dict[str, str] = field(default_factory=dict)
    automatic: bool = False
    kind: str = "compose"
    rafs_versions: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path, *, bases_only: bool = False) -> ImageMountPlan:
        path = Path(path).resolve()
        data = json.loads(path.read_text())
        images, services = data.get("images"), data.get("services")
        kind = data.get("kind", "compose")
        if kind not in ("compose", "docker-images"):
            raise ValueError("Unrecognized image plan kind")
        named = kind == "docker-images"
        automatic = data.get("automatic", False)
        if named and (automatic or services or not data.get("aliases")):
            raise ValueError(
                "Docker image plans require aliases and no Compose services"
            )
        if not isinstance(automatic, bool):
            raise ValueError("Image plan automatic marker must be a boolean")
        if not isinstance(images, list) or (
            not images and not (bases_only and automatic)
        ):
            raise ValueError("Image plan requires a nonempty images list")
        if not isinstance(services, dict) or (
            "main" not in services and not (bases_only or named)
        ):
            raise ValueError("Image plan requires a services map including main")
        by_reference = {}
        rafs_versions = {}
        for image in images:
            reference = image["reference"]
            if reference in by_reference:
                raise ValueError("Duplicate image reference in mount plan")
            try:
                version = _validate_image(image, path.parent, named=named)
                if version is not None:
                    rafs_versions[reference] = version
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                if named:
                    raise DockerImagePreparationError(
                        "validation", [reference], str(exc)
                    ) from exc
                raise
            by_reference[reference] = image
        for service, reference in services.items():
            if (
                not isinstance(service, str)
                or not service
                or reference not in by_reference
            ):
                raise ValueError(
                    "Every planned service must reference a declared image"
                )
        aliases = data.get("aliases", {})
        if not isinstance(aliases, dict) or any(
            not isinstance(alias, str) or not alias or reference not in by_reference
            for alias, reference in aliases.items()
        ):
            raise ValueError("Image aliases must reference declared immutable images")
        if named and set(aliases.values()) != by_reference.keys():
            raise ValueError("Every explicit image must have a workload name")
        selected = (
            list(by_reference)
            if bases_only or named
            else list(dict.fromkeys(services.values()))
        )
        return cls(
            path.parent,
            [by_reference[r] for r in selected],
            dict(services),
            {
                alias: reference
                for alias, reference in aliases.items()
                if reference in selected
            },
            automatic,
            kind,
            rafs_versions,
        )

    def mounts(self, factory: Callable[..., Any]) -> list[Any]:
        # Different registry names can refer to the same immutable image root.
        by_root = {i["root"]: i for i in self.images}
        return [
            factory(target=i["root"], image_url=i["reference"])
            for i in by_root.values()
        ]
