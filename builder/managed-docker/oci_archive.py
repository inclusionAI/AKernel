"""Select one runnable image from an OCI tar without extracting archive paths."""

import hashlib
import json
import re
import tarfile


DIGEST = re.compile(r"sha256:([0-9a-f]{64})\Z")
MAX_METADATA = 16 << 20
MAX_IMAGE = 8 << 30


def archive_members(tar):
    names = set()
    for member in tar:
        if len(names) >= 100000 or member.name in names:
            raise ValueError("Ambiguous or oversized image archive")
        if member.offset_data + member.size > MAX_IMAGE:
            raise ValueError("Expanded image archive exceeds staging limit")
        names.add(member.name)
    return names


def metadata(tar, name):
    member = tar.getmember(name)
    if (
        member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
        or member.size > MAX_METADATA
    ):
        raise ValueError("Invalid archive metadata")
    with tar.extractfile(member) as src:
        return json.load(src)


def select_image(tar, layout):
    if metadata(tar, "oci-layout") != {"imageLayoutVersion": "1.0.0"}:
        raise ValueError("Unsupported OCI layout")
    index = metadata(tar, "index.json")
    if index.get("schemaVersion") != 2:
        raise ValueError("Invalid OCI index")
    blobs = layout / "blobs/sha256"
    blobs.mkdir(parents=True)
    budget = MAX_IMAGE

    def copy_blob(descriptor, *, read_json=False):
        nonlocal budget
        match = DIGEST.fullmatch(descriptor.get("digest", ""))
        if not match or descriptor.get("urls"):
            raise ValueError("Expected an embedded SHA-256 blob")
        hex_digest = match.group(1)
        member = tar.getmember("blobs/sha256/" + hex_digest)
        if member.type not in (
            tarfile.REGTYPE,
            tarfile.AREGTYPE,
        ) or member.size != descriptor.get("size"):
            raise ValueError("Invalid OCI archive descriptor")
        if read_json and member.size > MAX_METADATA:
            raise ValueError("OCI metadata is too large")
        dest = blobs / hex_digest
        if not dest.exists():
            budget -= member.size
            if budget < 0:
                raise ValueError("Expanded OCI archive exceeds staging limit")
            checksum = hashlib.sha256()
            with tar.extractfile(member) as src, dest.open("xb") as out:
                while block := src.read(1024 * 1024):
                    checksum.update(block)
                    out.write(block)
            if checksum.hexdigest() != hex_digest:
                raise ValueError("OCI blob digest mismatch")
        if read_json:
            return json.loads(dest.read_bytes())

    def runnable(d):
        platform = d.get("platform", {})
        return d.get("annotations", {}).get(
            "vnd.docker.reference.type"
        ) != "attestation-manifest" and (
            not platform
            or (platform.get("os"), platform.get("architecture")) == ("linux", "amd64")
        )

    descriptors = [d for d in index["manifests"] if runnable(d)]
    if len({d["digest"] for d in descriptors}) != 1:
        raise ValueError("Expected one Linux/amd64 archive image")
    aliases = []
    for d in descriptors:
        annotations = d.get("annotations", {})
        full_name = annotations.get("io.containerd.image.name")
        # containerd's ref.name is only the tag when image.name is present.
        name = full_name or annotations.get("org.opencontainers.image.ref.name")
        if name and name not in aliases:
            aliases.append(name)
    desc = descriptors[0]
    manifest = copy_blob(desc, read_json=True)
    for _ in range(4):
        if "manifests" not in manifest:
            break
        choices = [d for d in manifest["manifests"] if runnable(d)]
        if len(choices) != 1:
            raise ValueError("Expected one runnable archive manifest")
        desc = choices[0]
        manifest = copy_blob(desc, read_json=True)
    if "manifests" in manifest or not manifest.get("layers"):
        raise ValueError("Unsupported OCI archive manifest")
    config = copy_blob(manifest["config"], read_json=True)
    if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
        raise ValueError("Unsupported OCI archive platform")
    for layer in manifest["layers"]:
        copy_blob(layer)
    # Give skopeo one verified image. Paths from the archive were used only
    # for exact lookup; every created pathname is a local constant or SHA-256.
    selected = dict(desc, annotations={"org.opencontainers.image.ref.name": "selected"})
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    (layout / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [selected]})
    )
    return aliases
