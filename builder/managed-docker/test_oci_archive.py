import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from oci_archive import select_image


class ArchiveFixture:
    def __init__(self):
        self.members = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}'}

    def blob(self, value, kind):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        hex_digest = hashlib.sha256(raw).hexdigest()
        self.members["blobs/sha256/" + hex_digest] = raw
        return {"digest": "sha256:" + hex_digest, "size": len(raw), "mediaType": kind}

    def image(self):
        config = self.blob(
            {"os": "linux", "architecture": "amd64"},
            "application/vnd.oci.image.config.v1+json",
        )
        layer = self.blob(
            b"sample layer", "application/vnd.oci.image.layer.v1.tar+gzip"
        )
        return self.blob(
            {"schemaVersion": 2, "layers": [layer], "config": config},
            "application/vnd.oci.image.manifest.v1+json",
        )

    def archive(self, roots, link=None):
        self.members["index.json"] = json.dumps(
            {"schemaVersion": 2, "manifests": roots}
        ).encode()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, raw in self.members.items():
                header = tarfile.TarInfo(name)
                if name == link:
                    header.type = tarfile.SYMTYPE
                    header.linkname = "../../outside"
                    tar.addfile(header)
                else:
                    header.size = len(raw)
                    tar.addfile(header, io.BytesIO(raw))
        buffer.seek(0)
        return tarfile.open(fileobj=buffer)


class ArchiveTests(unittest.TestCase):
    def test_buildx_027_annotations_and_attestations(self):
        fixture = ArchiveFixture()
        leaf = fixture.image()
        tagged = {
            "io.containerd.image.name": "docker.io/library/project:loaded",
            "org.opencontainers.image.ref.name": "loaded",
        }
        attestation = dict(
            leaf,
            platform={"os": "unknown", "architecture": "unknown"},
            annotations={"vnd.docker.reference.type": "attestation-manifest"},
        )
        index = fixture.blob(
            {"schemaVersion": 2, "manifests": [leaf, attestation]},
            "application/vnd.oci.image.index.v1+json",
        )
        for target in (leaf, index):
            with (
                self.subTest(target=target["digest"]),
                tempfile.TemporaryDirectory() as tmp,
            ):
                layout = Path(tmp) / "layout"
                with fixture.archive([dict(target, annotations=tagged)]) as archive:
                    self.assertEqual(
                        select_image(archive, layout),
                        ["docker.io/library/project:loaded"],
                    )
                selected = json.loads((layout / "index.json").read_bytes())["manifests"]
                self.assertEqual([d["digest"] for d in selected], [leaf["digest"]])

    def test_rejects_bad_digest_links_and_missing_blob(self):
        for problem in ("changed", "symlink", "missing"):
            fixture = ArchiveFixture()
            target = fixture.image()
            member = "blobs/sha256/" + target["digest"][7:]
            if problem == "changed":
                fixture.members[member] = b"!" * target["size"]
            if problem == "missing":
                del fixture.members[member]
            with (
                tempfile.TemporaryDirectory() as tmp,
                fixture.archive(
                    [target], member if problem == "symlink" else None
                ) as archive,
            ):
                with self.assertRaises((KeyError, ValueError)):
                    select_image(archive, Path(tmp) / "layout")
