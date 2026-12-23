#!/usr/bin/python3 -I
"""Publish remote DinD builds and import them through the native Docker pull path."""

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

BUILDX = "/usr/local/libexec/docker/cli-plugins/docker-buildx"
NODE_BRIDGE = "/__dind/akernel-image-bridge"
GUEST_BRIDGE = "/opt/akernel-image-bridge"
# The supported local Docker socket lives in this shared guest directory.
SOCKET_DIR = "/var/run"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def capture(*args, data=None):
    return subprocess.check_output(args, text=True, input=data)


def image_bridge():
    if os.path.isfile(NODE_BRIDGE) and os.access(NODE_BRIDGE, os.X_OK):
        return NODE_BRIDGE
    return GUEST_BRIDGE


def normalize_images(aliases):
    if not aliases:
        return {}
    return json.loads(
        capture(
            image_bridge(),
            "--mode",
            "normalize-images",
            data=json.dumps(aliases),
        )
    )


def local_images(repository):
    ids = list(
        dict.fromkeys(capture("docker", "image", "ls", "-aq", "--no-trunc").split())
    )
    aliases = {}
    pulled = set()
    for i in range(0, len(ids), 128):
        rows = capture(
            "docker",
            "image",
            "inspect",
            "--format",
            "[{{json .Descriptor}},{{json .RepoTags}}]",
            *ids[i : i + 128],
        )
        for row in rows.splitlines():
            descriptor, names = json.loads(row)
            if not descriptor or not DIGEST.fullmatch(descriptor["digest"]):
                raise ValueError("DinD builds require Docker's containerd image store")
            ref = repository + "@" + descriptor["digest"]
            # Docker 28's containerd store includes its explicit digest record
            # in RepoTags. RepoDigests also synthesizes a digest for local tags.
            if ref in (names or []):
                pulled.add(ref)
            for name in names or []:
                if "@" not in name and aliases.setdefault(name, ref) != ref:
                    raise ValueError("local Docker tag changed during image inspection")
    return normalize_images(aliases), pulled


@contextmanager
def tag_lock(operation):
    fd = os.open(SOCKET_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, operation)
        yield
    finally:
        os.close(fd)


def alias_policy(repository):
    with tag_lock(fcntl.LOCK_SH):
        aliases, pulled = local_images(repository)
    return [
        {
            "action": "CONVERT",
            "selector": {"identifier": "docker-image://" + name, "matchType": "EXACT"},
            "updates": {"identifier": "docker-image://" + ref},
        }
        for name, ref in aliases.items()
        if ref in pulled
    ]


def options(command, argv):
    p = argparse.ArgumentParser(prog="docker buildx " + command, allow_abbrev=False)
    p.add_argument("--metadata-file")
    p.add_argument("--progress")
    if command == "bake":
        # Compose sends the resolved Bake plan on stdin and consumes rawjson.
        p.add_argument("-f", "--file", choices=["-"], required=True)
        p.add_argument("--allow", action="append", default=[])
    else:
        p.add_argument("-t", "--tag", action="append", default=[])
        p.add_argument("-f", "--file")
        p.add_argument("-q", "--quiet", action="store_true")
        p.add_argument("--iidfile")
        p.add_argument("--load", action="store_true")
        p.add_argument("--platform", choices=["linux/amd64"])
        p.add_argument("--provenance", choices=["false"])
        p.add_argument("--network", choices=["default", "none"])
        p.add_argument("--target")
        p.add_argument("--build-arg", action="append", default=[])
        p.add_argument("--label", action="append", default=[])
        p.add_argument("--no-cache", action="store_true")
        p.add_argument("--pull", action="store_true")
        p.add_argument("context")
    return p.parse_args(argv)


def build_args(opts, publication, exporter):
    args = [
        "--platform=linux/amd64",
        "--provenance=false",
        "--tag",
        publication,
        "--output",
        exporter,
    ]
    for flag in ("file", "network", "target", "build_arg", "label"):
        value = getattr(opts, flag)
        for item in value if isinstance(value, list) else [value]:
            if item is not None:
                args += ["--" + flag.replace("_", "-"), item]
    if opts.no_cache:
        args.append("--no-cache")
    if opts.pull:
        args.append("--pull")
    if opts.quiet:
        args.append("--quiet")
    return [*args, "--", opts.context]


def compose_plan(plan, publication, exporter):
    targets = plan["target"]
    selected = plan["group"]["default"]["targets"]
    if (
        not selected
        or not isinstance(selected, list)
        or not set(selected) <= targets.keys()
    ):
        raise ValueError("expected a resolved Compose build plan")
    # Compose includes plain depends_on services in the plan even without
    # --with-dependencies. Build dependencies (service: contexts) are selected.
    plan["target"] = {key: targets[key] for key in selected}
    tags = {}
    for i, (key, target) in enumerate(plan["target"].items()):
        if (
            target.get("output") != ["type=docker"]
            or target.get("attest")
            or target.get("cache-to")
            or target.get("inherits")
        ):
            raise ValueError(
                "only Compose builds targeting the local Docker store are supported"
            )
        if target.get("platforms") not in (None, [], ["linux/amd64"]):
            raise ValueError("only linux/amd64 builds are supported")
        if not isinstance(target.get("tags"), list) or not target["tags"]:
            raise ValueError("expected local Compose image names")
        if "pull" in target and not isinstance(target["pull"], bool):
            raise ValueError("Compose target pull option must be a boolean")
        tags[key] = target["tags"]
        target.update(
            tags=[f"{publication}-{i}"], output=[exporter], platforms=["linux/amd64"]
        )
    return tags


def output_tags(repository, tags):
    # The bridge accepts a name -> digest map. Only its normalized names
    # are needed here, before the solve has a result digest.
    placeholder = repository + "@sha256:" + "0" * 64
    result = {}
    for key, names in tags.items():
        normalized = normalize_images(dict.fromkeys(names, placeholder))
        if any(name.rsplit(":", 1)[0] == repository for name in normalized):
            raise ValueError(
                f"local tags in the build output repository {repository} are reserved"
            )
        result[key] = list(normalized)
    return result


def pull_results(repository, tags, receipts):
    # Resolve every result before updating any user-facing tag. Never re-resolve
    # the publication tag, even when the original build was requested by name.
    refs = []
    aliases = {}
    for key, names in tags.items():
        digest = receipts[key]["containerimage.digest"]
        if not DIGEST.fullmatch(digest):
            raise ValueError("invalid BuildKit manifest digest")
        ref = repository + "@" + digest
        refs.append(ref)
        for name in names:
            if aliases.setdefault(name, ref) != ref:
                raise ValueError("conflicting local Docker tags")
    ids = []
    for ref in refs:
        subprocess.run(
            ["docker", "pull", "--quiet", ref], check=True, stdout=subprocess.DEVNULL
        )
        image = json.loads(capture("docker", "image", "inspect", ref))[0]
        if ref not in (image.get("RepoDigests") or []) or not DIGEST.fullmatch(
            image["Id"]
        ):
            raise ValueError("Docker did not register the published digest")
        ids.append(image["Id"])
    return ids[0], aliases


@contextmanager
def defer_signals():
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    deferred = []
    previous = {}

    def record(signum, _frame):
        deferred.append(signum)

    for signum in (signal.SIGINT, signal.SIGTERM):
        handler = signal.getsignal(signum)
        if handler != signal.SIG_IGN:
            previous[signum] = handler
            signal.signal(signum, record)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        for signum in dict.fromkeys(deferred):
            signal.raise_signal(signum)


def _remove_new_tag(name):
    result = subprocess.run(
        ["docker", "image", "rm", name],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode == 0:
        return True
    inspect = subprocess.run(
        ["docker", "image", "inspect", name],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return inspect.returncode != 0


def _cleanup_backups(created_backups, backups, removable):
    backup_names = {backup: name for name, backup in backups.items()}
    retained = [backup for backup in created_backups if backup not in removable]
    try:
        for backup in created_backups:
            if backup in removable:
                try:
                    subprocess.run(
                        ["docker", "image", "rm", backup],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=(
                            subprocess.DEVNULL if backup not in backup_names else None
                        ),
                    )
                except Exception:
                    pass
    finally:
        if retained:
            details = ", ".join(
                f"{backup_names[b]}={b}" if b in backup_names else b for b in retained
            )
            print(f"Retained rollback backups: {details}", file=sys.stderr)


def tag_results(repository, aliases):
    if not aliases:
        return
    with tag_lock(fcntl.LOCK_EX):
        if len(aliases) == 1:
            ((name, ref),) = aliases.items()
            subprocess.run(["docker", "tag", ref, name], check=True)
            return
        existing, _ = local_images(repository)
        backups = {}
        created_backups = []
        attempted = []
        removable = set()
        try:
            for name in aliases:
                if name in existing:
                    backup = "akernel-rollback:" + uuid.uuid4().hex
                    created_backups.append(backup)
                    subprocess.run(["docker", "tag", name, backup], check=True)
                    backups[name] = backup
            for name, ref in aliases.items():
                attempted.append(name)
                subprocess.run(["docker", "tag", ref, name], check=True)
        except BaseException:
            with defer_signals():
                try:
                    attempted_set = set(attempted)
                    assigned_backups = set(backups.values())
                    for backup in created_backups:
                        if backup not in assigned_backups:
                            removable.add(backup)
                    for name, backup in backups.items():
                        if name not in attempted_set:
                            removable.add(backup)
                    for name in reversed(attempted):
                        if name in backups:
                            backup = backups[name]
                            try:
                                restored = (
                                    subprocess.run(
                                        ["docker", "tag", backup, name], check=False
                                    ).returncode
                                    == 0
                                )
                            except Exception:
                                restored = False
                            if restored:
                                removable.add(backup)
                            else:
                                print(
                                    f"Could not restore {name}, backup={backup}",
                                    file=sys.stderr,
                                )
                        else:
                            try:
                                removed = _remove_new_tag(name)
                            except Exception:
                                removed = False
                            if not removed:
                                print(
                                    f"Could not restore {name}, backup=None",
                                    file=sys.stderr,
                                )
                finally:
                    _cleanup_backups(created_backups, backups, removable)
            raise
        else:
            removable.update(created_backups)
            _cleanup_backups(created_backups, backups, removable)


def stage_result(stack, destination, data):
    path = Path(destination)
    if path.is_dir():
        raise IsADirectoryError(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        stack.callback(staged.unlink, missing_ok=True)
        output.write(data)
    return staged, path


def build(builder, repository, command, opts, directory):
    publication = repository + ":build-" + uuid.uuid4().hex
    exporter = (
        "type=image,push=true,compression=nydus,force-compression=true,"
        "oci-mediatypes=true,nydus-fs-version=5"
    )
    metadata = directory / "metadata.json"
    args = [
        BUILDX,
        command,
        "--builder",
        builder,
        "--metadata-file",
        str(metadata),
    ]
    if opts.progress:
        args += ["--progress", opts.progress]
    if command == "bake":
        plan = json.load(sys.stdin)
        tags = compose_plan(plan, publication, exporter)
        pulls = [bool(target.get("pull", False)) for target in plan["target"].values()]
        pull_mode = "all" if all(pulls) else ("mixed" if any(pulls) else "none")
        path = directory / "plan.json"
        path.write_text(json.dumps(plan))
        args += ["--file", str(path)]
        for allow in opts.allow:
            args += ["--allow", allow]
    else:
        tags = {"single": opts.tag}
        pull_mode = "all" if opts.pull else "none"
        args += build_args(opts, publication, exporter)
    tags = output_tags(repository, tags)
    env = dict(
        os.environ,
        BUILDX_NO_DEFAULT_ATTESTATIONS="1",
        BUILDX_METADATA_PROVENANCE="disabled",
    )
    # Compose calls Buildx directly. Docker calls it in CLI plugin mode.
    # Run the upstream solve in its standalone mode for both entry points.
    env.pop("DOCKER_CLI_PLUGIN_ORIGINAL_CLI_COMMAND", None)
    rules = [] if pull_mode == "all" else alias_policy(repository)
    if rules:
        if pull_mode == "mixed":
            raise ValueError(
                "cannot mix pull and non-pull Compose targets with local aliases"
            )
        if env.get("EXPERIMENTAL_BUILDKIT_SOURCE_POLICY"):
            raise ValueError(
                "cannot combine local aliases with a custom BuildKit source policy"
            )
        policy = directory / "sources.json"
        policy.write_text(json.dumps({"rules": rules}))
        env["EXPERIMENTAL_BUILDKIT_SOURCE_POLICY"] = str(policy)
    subprocess.run(
        args,
        env=env,
        check=True,
        stdout=subprocess.DEVNULL if getattr(opts, "quiet", False) else None,
    )
    receipt = json.loads(metadata.read_bytes())
    image_id, aliases = pull_results(
        repository, tags, receipt if command == "bake" else {"single": receipt}
    )
    with ExitStack() as stack:
        outputs = []
        if opts.metadata_file:
            outputs.append(
                stage_result(stack, opts.metadata_file, metadata.read_bytes())
            )
        if command == "build" and opts.iidfile:
            outputs.append(stage_result(stack, opts.iidfile, image_id.encode()))
        tag_results(repository, aliases)
        for staged, destination in outputs:
            staged.replace(destination)
    if command == "build" and opts.quiet:
        print(image_id)


def main(argv):
    # Docker CLI prefixes "buildx"; Compose executes the plugin directly.
    args = list(argv)
    while args and args[0] in ("--debug", "-D", "buildx"):
        args.pop(0)
    builder = os.environ.get("AKERNEL_DIND_BUILDER")
    prefix = os.environ.get("AKERNEL_DIND_OUTPUT_PREFIX")
    if builder is None and prefix is None:
        return os.execv(BUILDX, [BUILDX, *argv])
    if (
        args
        and args[0].startswith("-")
        and {"b", "build", "f", "bake"}.intersection(args)
    ):
        raise ValueError("unsupported global options for DinD builds")
    if args and args[0] in ("b", "f"):
        args[0] = {"b": "build", "f": "bake"}[args[0]]
    if args[:1] not in (["build"], ["bake"]):
        return os.execv(BUILDX, [BUILDX, *argv])
    if not builder or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", builder):
        raise ValueError("configure AKERNEL_DIND_BUILDER with a named remote driver")
    if not prefix or not re.fullmatch(
        r"(?:(?:localhost|[a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::[0-9]+)?|[a-z0-9-]+:[0-9]+)"
        r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+",
        prefix,
    ):
        raise ValueError(
            "AKERNEL_DIND_OUTPUT_PREFIX requires registry.domain/team[/path]"
        )
    if prefix.split("/", 1)[0].split(":", 1)[0] in {
        "docker.io",
        "index.docker.io",
        "registry-1.docker.io",
    }:
        raise ValueError("configure an internal output registry instead of Docker Hub")
    if (
        os.getenv("DOCKER_HOST", "")
        not in ("", "unix:///var/run/docker.sock", "unix:///run/docker.sock")
        or os.getenv("DOCKER_CONTEXT", "default") != "default"
    ):
        raise ValueError("DinD builds require the local Docker daemon")
    opts = options(args[0], args[1:])
    # Docker 28 injects the current context for the 'docker build' alias.
    if os.getenv("BUILDX_BUILDER") not in (None, "", "default", builder):
        raise ValueError("DinD builds require the configured remote builder")
    if capture("docker", "context", "show").strip() != "default":
        raise ValueError("DinD builds require the default Docker context")
    description = capture("docker", "buildx", "inspect", builder)
    if not re.search(r"^Driver:[ \t]+remote$", description, re.MULTILINE):
        raise ValueError("AKERNEL_DIND_BUILDER must use the Buildx remote driver")
    with tempfile.TemporaryDirectory(prefix="akernel-build-") as directory:
        build(builder, prefix + "/dind", args[0], opts, Path(directory))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode if error.returncode > 0 else 128 - error.returncode)
    except (KeyError, IndexError, OSError, TypeError, ValueError) as error:
        sys.exit(f"AKernel DinD build: {error}")
