"""Guest-side managed Engine operations. Only the broker can authorize a mount."""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from compose import image_request
from oci_archive import archive_members, select_image


DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
PRIVATE_ENGINE = "/run/akernel-image-bridge/docker.sock"
CTR = [
    "ctr",
    "--address",
    "/run/akernel-image-bridge/containerd.sock",
    "--namespace",
    "moby",
]
AUTH = "/run/akernel-build/docker-config.json"
PROFILE = Path("/run/akernel-build/profile.json")
EXPORT_FORMAT = Path("/etc/akernel/managed-build-format")
PULL_REPOS = Path("/etc/akernel/managed-pull-repositories")
BRIDGE = "/opt/akernel-image-bridge"
MAX_ARCHIVE = 8 * 1024**3


class ImageMissing(Exception):
    pass


class IdentityConflict(Exception):
    pass


def run(argv, **kwargs):
    # Do not include client input, registry credentials or build output in Engine errors.
    return subprocess.run(
        argv,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=1800,
        **kwargs,
    ).stdout


class EngineConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(PRIVATE_ENGINE)


def inspect_image(name):
    connection = EngineConnection("localhost", timeout=30)
    try:
        connection.request("GET", "/images/" + quote(name, safe="") + "/json")
        response = connection.getresponse()
        if response.status == 404:
            raise ImageMissing()
        if response.status != 200:
            raise RuntimeError("Engine inspection failed")
        return json.loads(response.read(4 << 20))
    finally:
        connection.close()


def verify_metadata(directory, image):
    """Bind the target to its selected config and committed filesystem chain."""

    def read(descriptor):
        digest = descriptor["digest"]
        if not DIGEST.fullmatch(digest):
            raise IdentityConflict()
        data = (directory / (digest.replace(":", "-") + ".json")).read_bytes()
        if (
            len(data) != descriptor["size"]
            or "sha256:" + hashlib.sha256(data).hexdigest() != digest
        ):
            raise IdentityConflict()
        return json.loads(data)

    manifest = read(image["target"])
    for _ in range(4):
        if "manifests" not in manifest:
            break
        selected = [
            d
            for d in manifest["manifests"]
            if d.get("platform", {}).get("os") == "linux"
            and d.get("platform", {}).get("architecture") == "amd64"
        ]
        if len(selected) != 1:
            raise IdentityConflict()
        manifest = read(selected[0])
    if manifest.get("config") != image["config"]:
        raise IdentityConflict()
    config = read(image["config"])
    ids = config["rootfs"]["diff_ids"]
    if not ids or not all(DIGEST.fullmatch(v) for v in ids):
        raise IdentityConflict()
    chain = ids[0]
    for value in ids[1:]:
        chain = "sha256:" + hashlib.sha256((chain + " " + value).encode()).hexdigest()
    if chain != image["chain_id"] or (config["os"], config["architecture"]) != (
        "linux",
        "amd64",
    ):
        raise IdentityConflict()


def verify(profile, name):
    inspect = inspect_image(name)
    plan_path = Path(profile["plan"])
    plan = json.loads(plan_path.read_bytes())
    descriptor = inspect["Descriptor"]
    digest = descriptor["digest"]
    if "@" in name and name.rsplit("@", 1)[1] != digest:
        raise IdentityConflict()
    for image in plan["images"]:
        if image["target"]["digest"] != digest:
            continue
        if any(descriptor[k] != image["target"][k] for k in ("size", "mediaType")):
            raise IdentityConflict()
        # Docker 28's containerd image store reports the manifest/index ID
        # for metadata-only images. Other versions expose the selected config.
        if inspect["Id"] not in (digest, image["config"]["digest"]):
            raise IdentityConflict()
        verify_metadata(plan_path.parent, image)
        roots = {
            i["root"] for i in plan["images"] if i["chain_id"] == image["chain_id"]
        }
        info = json.loads(
            run(
                [
                    *CTR,
                    "snapshots",
                    "--snapshotter",
                    "akernel",
                    "info",
                    image["chain_id"],
                ]
            )
        )
        root = info.get("Labels", {}).get(
            "containerd.io/snapshot/agent-service.image-root"
        )
        if (
            info.get("Kind") != "Committed"
            or info.get("Parent")
            or root not in roots
            or not os.statvfs(root).f_flag & os.ST_RDONLY
        ):
            raise IdentityConflict()
        return {"image": image["reference"], "id": inspect["Id"]}
    raise IdentityConflict()


def register(profile, reference, aliases):
    # Every writer of managed aliases uses the same guest lock. It survives
    # individual helper failures, unlike a lockfile existence convention.
    with open("/run/akernel-image-bridge/registration.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = image_request(profile, reference, "/prepare", allow_oci=True)
        if (
            result.get("reference") != reference
            or result.get("plan") != profile["plan"]
        ):
            raise IdentityConflict()
        run([BRIDGE, "--mode", "register", "--plan", profile["plan"]])
        receipt = verify(profile, reference)
        for name in dict.fromkeys(aliases):
            if name == reference:
                continue
            if "@" in name:
                if name.split("@")[1] != reference.split("@")[1]:
                    raise IdentityConflict()
                try:
                    verify(profile, name)
                    continue
                except ImageMissing:
                    pass
                run([*CTR, "images", "tag", reference, name])
            else:
                run([*CTR, "images", "tag", "--force", reference, name])
            if inspect_image(name)["Descriptor"]["digest"] != reference.split("@")[1]:
                raise IdentityConflict()
        return dict(receipt, names=aliases)


def tagged_names(names, reference):
    if not names or any(not isinstance(n, str) or not n for n in names):
        raise ValueError("At least one output tag is required")
    mapped = json.loads(
        run(
            [BRIDGE, "--mode", "normalize-images"],
            input=json.dumps(dict.fromkeys(names, reference)).encode(),
        )
    )
    return list(mapped)


def output_tag(profile):
    return f"{profile['registry']}/{profile['prefix'].rstrip('/')}/engine:build-{uuid.uuid4().hex}"


def published(tag, digest):
    if not DIGEST.fullmatch(digest):
        raise ValueError("Publisher did not supply a SHA-256 digest")
    return tag.rsplit(":", 1)[0] + "@" + digest


def copy_image(profile, directory, source, *, external=False, preserve=False):
    tag = output_tag(profile)
    path = directory / "digest"
    args = ["skopeo", "copy", "--dest-authfile", AUTH, "--digestfile", str(path)]
    if profile.get("registry_insecure"):
        args += ["--dest-tls-verify=false"]
    if external:
        args += ["--src-no-creds"]
    if preserve:
        args += ["--all"]  # The caller compares source and destination digests.
    run([*args, source, "docker://" + tag])
    if preserve:
        expected = source.rsplit("@", 1)[1]
        inspect = ["skopeo", "inspect", "--raw", "--authfile", AUTH]
        if profile.get("registry_insecure"):
            inspect.append("--tls-verify=false")
        actual = run([*inspect, "docker://" + tag])
        if "sha256:" + hashlib.sha256(actual).hexdigest() != expected:
            raw = run(["skopeo", "inspect", "--raw", "--no-creds", source])
            if "sha256:" + hashlib.sha256(
                raw
            ).hexdigest() != expected or not isinstance(
                json.loads(raw).get("manifests"), list
            ):
                raise IdentityConflict()
            run(
                [
                    BRIDGE,
                    "--mode",
                    "publish-index",
                    "--publication-tag",
                    tag.rsplit(":", 1)[1],
                ],
                input=raw,
            )
            actual = run([*inspect, "docker://" + tag])
            if actual != raw:
                raise IdentityConflict()
        return published(tag, expected)
    return published(tag, path.read_text().strip())


def pull(profile, directory, name):
    # The proxy canonicalizes Docker names using distribution/reference. Strip
    # the tag only from the last component so a registry port remains intact.
    repo = name.split("@")[0]
    head, tail = repo.rsplit("/", 1)
    repo = head + "/" + tail.split(":")[0]
    local = repo.startswith(
        profile["registry"] + "/" + profile["prefix"].rstrip("/") + "/"
    )
    if not local:
        if repo.startswith(profile["registry"] + "/"):
            raise PermissionError(
                "Session registry is restricted to its repository prefix"
            )
        allowed = PULL_REPOS.read_text().splitlines() if PULL_REPOS.exists() else []
        if repo not in allowed:
            raise PermissionError("Repository outside pull scope")
    digest = name.partition("@")[2]
    if not digest:
        args = ["skopeo", "inspect", "--raw"]
        args += ["--authfile", AUTH] if local else ["--no-creds"]
        if local and profile.get("registry_insecure"):
            args += ["--tls-verify=false"]
        raw = run([*args, "docker://" + name])
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if not DIGEST.fullmatch(digest):
        raise ValueError("Invalid source digest")
    source = repo + "@" + digest
    reference = (
        source
        if local
        else copy_image(
            profile, directory, "docker://" + source, external=True, preserve=True
        )
    )
    if reference.rsplit("@", 1)[1] != digest:
        raise IdentityConflict()
    return register(profile, reference, list(dict.fromkeys([source, name])))


def spool(body, path):
    size = 0
    with path.open("xb") as dst:
        while chunk := body.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ARCHIVE:
                raise ValueError("Archive exceeds staging limit")
            dst.write(chunk)


def load(profile, directory, query, body):
    if query.keys() - {"quiet", "platform"}:
        raise ValueError("Unsupported load options")
    archive = directory / "input.tar"
    spool(body, archive)
    # Never extract a submitted tar into the guest. skopeo reads the selected
    # image by tag and publishes its config and layers to the session repo.
    with tarfile.open(archive, "r:*") as contents:
        members = archive_members(contents)
        if "oci-layout" in members:
            layout = directory / "layout"
            names = select_image(contents, layout)
            source = "oci:" + str(layout) + ":selected"
        else:
            manifest = contents.getmember("manifest.json")
            if not manifest.isfile() or manifest.size > 1 << 20:
                raise ValueError("Invalid Docker archive manifest")
            images = json.load(contents.extractfile(manifest))
            if len(images) != 1:
                raise ValueError("Expected one Docker archive image")
            names = images[0].get("RepoTags") or []
            source = "docker-archive:" + str(archive)
    normalized = (
        tagged_names(names, published(output_tag(profile), "sha256:" + "0" * 64))
        if names
        else []
    )
    if source.startswith("docker-archive:") and normalized:
        source += ":" + normalized[0]
    ref = copy_image(profile, directory, source)
    return register(profile, ref, normalized)


def build_policy(profile, directory, digest_spellings):
    # BuildKit applies source policy after Dockerfile ARG/stage evaluation.
    # Pin existing local image aliases without interpreting Dockerfile syntax.
    scope = profile["registry"] + "/" + profile["prefix"].rstrip("/") + "/"
    rules = [{"action": "DENY", "selector": {"identifier": "*"}}]
    for allowed in (
        "local://*",
        "http://buildkit-session/*",
        "docker-image://" + scope + "*",
    ):
        rules.append({"action": "ALLOW", "selector": {"identifier": allowed}})
    # ctr lists fully qualified names. Only aliases whose current target is in
    # the runtime-owned plan can become BuildKit source substitutions.
    plan = json.loads(Path(profile["plan"]).read_bytes())
    targets = {im["target"]["digest"]: im["reference"] for im in plan["images"]}
    if targets:
        for line in run([*CTR, "images", "list"]).decode().splitlines()[1:]:
            fields = line.split()
            if len(fields) < 3:
                continue
            name, _, target = fields[:3]
            pinned = targets.get(target)
            if not pinned:
                continue
            if "@" in name and name.rsplit("@", 1)[1] != target:
                raise IdentityConflict()
            for spelling in (name, *digest_spellings.get(name, ())):
                if spelling == pinned:
                    continue
                rules.append(
                    {
                        "action": "CONVERT",
                        "selector": {
                            "identifier": "docker-image://" + spelling,
                            "matchType": "EXACT",
                        },
                        "updates": {"identifier": "docker-image://" + pinned},
                    }
                )
    path = directory / "sources.json"
    path.write_text(json.dumps({"rules": rules}))
    return path


def prepare_build_sources(profile, directory, archive, dockerfile, args, refresh):
    names = json.loads(
        run(
            [BRIDGE, "--mode", "build-sources", "--context-archive", str(archive)],
            input=json.dumps({"dockerfile": dockerfile, "args": args}).encode(),
        )
    )
    session = profile["registry"] + "/" + profile["prefix"].rstrip("/") + "/"
    allowed = set(PULL_REPOS.read_text().splitlines()) if PULL_REPOS.exists() else set()
    digest_spellings = {}
    for name in names:
        repo = name.split("@", 1)[0]
        head, tail = repo.rsplit("/", 1)
        repo = head + "/" + tail.split(":", 1)[0]
        if "@" in name:
            canonical = repo + "@" + name.split("@", 1)[1]
            if name != canonical:
                digest_spellings.setdefault(canonical, []).append(name)
            name = canonical
        # Existing guest-built aliases are local inputs. Only a configured
        # Registry source with a mutable tag can be refreshed by --pull.
        if not (
            refresh
            and "@" not in name
            and (repo in allowed or repo.startswith(session))
        ):
            try:
                verify(profile, name)
                continue
            except ImageMissing:
                pass
        pull(profile, directory, name)
    return digest_spellings


def build(profile, directory, q, body):
    # Docker CLI's legacy transport supplies a tar stream. Dockerfile evaluation
    # and compression are performed by the configured remote BuildKit.
    supported = {
        "t",
        "q",
        "version",
        "dockerfile",
        "platform",
        "buildargs",
        "labels",
        "target",
        "nocache",
        "pull",
        "rm",
        "forcerm",
        "networkmode",
        "shmsize",
        "memory",
        "memswap",
        "cpusetcpus",
        "cgroupparent",
        "cpuperiod",
        "cpuquota",
        "cpushares",
        "session",
    }
    if q.keys() - supported or q.get("version", ["1"])[0] != "1":
        raise ValueError("Unsupported Engine build mode")
    if q.get("networkmode", ["default"])[0] not in ("", "default", "none"):
        raise ValueError("Unsupported build network")
    if any(
        q.get(k, ["0"])[0] not in ("", "0")
        for k in (
            "shmsize",
            "memory",
            "memswap",
            "cpusetcpus",
            "cgroupparent",
            "cpuperiod",
            "cpuquota",
            "cpushares",
            "session",
        )
    ):
        raise ValueError("Unsupported build resource option")
    tag = output_tag(profile)
    names = (
        tagged_names(q["t"], published(tag, "sha256:" + "0" * 64)) if q.get("t") else []
    )
    metadata = directory / "metadata.json"
    selected = EXPORT_FORMAT.read_text().strip() if EXPORT_FORMAT.exists() else "nydus"
    exporters = {
        "nydus": "type=image,push=true,compression=nydus,force-compression=true,oci-mediatypes=true,fs-version=5",
        "oci": "type=image,push=true,oci-mediatypes=true",
    }
    if selected not in exporters:
        raise ValueError("Invalid managed build format")
    exporter = exporters[selected]
    if profile.get("registry_insecure"):
        exporter += ",registry.insecure=true"
    args = [
        "docker",
        "buildx",
        "build",
        "--builder",
        profile["builder"],
        "--platform",
        "linux/amd64",
        "--provenance=false",
        "--network=none",
        "--metadata-file",
        str(metadata),
        "--output",
        exporter,
        "--tag",
        tag,
    ]
    for key, flag in (("buildargs", "--build-arg"), ("labels", "--label")):
        for k, v in (json.loads(q.get(key, ["{}"])[0]) or {}).items():
            if not isinstance(v, str):
                raise ValueError("Build option must have an explicit value")
            args += [flag, k + "=" + v]
    for key, flag in (("dockerfile", "--file"), ("target", "--target")):
        if value := q.get(key, [""])[0]:
            if key == "dockerfile" and (
                Path(value).is_absolute() or ".." in Path(value).parts or value == "-"
            ):
                raise ValueError("Dockerfile must be inside the context")
            args += [flag, value]
    for key, flag in (("nocache", "--no-cache"), ("pull", "--pull")):
        if q.get(key, ["0"])[0].lower() in ("1", "true"):
            args.append(flag)
    archive = directory / "context.tar"
    spool(body, archive)
    digest_spellings = prepare_build_sources(
        profile,
        directory,
        archive,
        q.get("dockerfile", ["Dockerfile"])[0],
        json.loads(q.get("buildargs", ["{}"])[0]) or {},
        q.get("pull", ["0"])[0].lower() in ("1", "true"),
    )
    with archive.open("rb") as source:
        env = dict(
            os.environ,
            EXPERIMENTAL_BUILDKIT_SOURCE_POLICY=str(
                build_policy(profile, directory, digest_spellings)
            ),
        )
        run([*args, "-"], stdin=source, env=env)
    reference = published(
        tag, json.loads(metadata.read_bytes())["containerimage.digest"]
    )
    return register(profile, reference, names)


def commit(profile, directory, q, body):
    # Export a consistent filesystem without asking dockerd to materialize
    # missing base content. Keep the container's effective process config.
    if q.keys() - {"container", "repo", "tag", "pause", "author", "comment"}:
        raise ValueError("Unsupported commit option")
    raw = body.read(65537)
    if len(raw) > 65536 or (raw.strip() and json.loads(raw) not in (None, {})):
        raise ValueError("Commit config overrides are unsupported")
    tag = output_tag(profile)
    name = q["repo"][0] + ":" + q.get("tag", ["latest"])[0]
    names = tagged_names([name], published(tag, "sha256:" + "0" * 64))
    container = q["container"][0]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise ValueError("Invalid container")
    inspected = json.loads(run(["docker", "container", "inspect", container]))[0]
    ident = inspected["Id"]
    pause = (
        q.get("pause", ["1"])[0].lower() not in ("0", "false")
        and inspected["State"]["Running"]
        and not inspected["State"]["Paused"]
    )
    layout = directory / "layout"
    blobs = layout / "blobs/sha256"
    blobs.mkdir(parents=True)
    layer = directory / "rootfs.tar"
    if pause:
        run(["docker", "pause", ident])
    try:
        run(["docker", "container", "export", "--output", str(layer), ident])
    finally:
        if pause:
            run(["docker", "unpause", ident])
    with layer.open("rb") as stream:
        checksum = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
        diff_id = checksum.hexdigest()
    size = layer.stat().st_size
    layer.rename(blobs / diff_id)

    def blob(kind, data):
        raw = json.dumps(data, separators=(",", ":")).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (blobs / digest).write_bytes(raw)
        return {
            "mediaType": "application/vnd.oci.image." + kind + ".v1+json",
            "digest": "sha256:" + digest,
            "size": len(raw),
        }

    config = blob(
        "config",
        {
            "os": "linux",
            "architecture": "amd64",
            "config": inspected["Config"],
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "author": q.get("author", [""])[0],
            "history": [{"comment": q.get("comment", [""])[0]}],
            "rootfs": {"type": "layers", "diff_ids": ["sha256:" + diff_id]},
        },
    )
    manifest = blob(
        "manifest",
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": config,
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "digest": "sha256:" + diff_id,
                    "size": size,
                }
            ],
        },
    )
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    (layout / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [manifest]})
    )
    reference = copy_image(profile, directory, "oci:" + str(layout))
    return register(profile, reference, names)


def main():
    op, raw = sys.argv[1:]
    profile = json.loads(PROFILE.read_bytes())
    q = json.loads(raw)
    with tempfile.TemporaryDirectory(prefix="managed-image-") as staging:
        directory = Path(staging)
        if op == "pull":
            result = pull(profile, directory, q["name"][0])
        elif op == "verify":
            result = verify(profile, q["name"][0])
        else:
            result = {"load": load, "build": build, "commit": commit}[op](
                profile, directory, q, sys.stdin.buffer
            )
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        sys.exit({401: 41, 403: 43}.get(error.code, 51))
    except URLError:
        sys.exit(51)
    except subprocess.CalledProcessError as error:
        tool = error.cmd[0]
        if tool == "skopeo":
            sys.exit(52 if error.cmd[1] == "inspect" else 53)
        if tool == "docker" and "buildx" in error.cmd:
            sys.exit(54)
        if tool == BRIDGE and any(
            mode in error.cmd for mode in ("normalize-images", "build-sources")
        ):
            sys.exit(40)
        sys.exit(55)
    except ImageMissing:
        sys.exit(44)
    except IdentityConflict:
        sys.exit(49)
    except PermissionError:
        sys.exit(43)
    except (ValueError, KeyError, tarfile.TarError):
        sys.exit(40)
