# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Validate checkpoint mounts without modifying either the store or runtime state."""

from __future__ import annotations

import argparse
import json
import os
import re
import tomllib
from pathlib import Path

HOME_DISK = Path("/home/akernel")
MOUNTINFO = Path("/proc/self/mountinfo")


def shared_mount(root: Path, mountinfo: str, *, read_only: bool = False) -> tuple[str, str]:
    """Reject a missing, covered, or local substitute and return the device and source."""
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("shared mount root must be an absolute path without symlinks")
    mounts = []
    for line in mountinfo.splitlines():
        left, separator, right = line.partition(" - ")
        fields, filesystem = left.split(), right.split()
        if not separator or len(fields) < 6 or len(filesystem) < 3:
            continue
        path = Path(
            re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        )
        mounts.append((path, fields[5], filesystem, fields[2]))
    candidates = [item for item in mounts if item[0] == root]
    if len(candidates) != 1:
        raise ValueError("shared storage mount is missing, covered, or ambiguous")
    _, options, filesystem, device = candidates[0]
    kind, source = filesystem[:2]
    afs = (kind == "fuse" or kind.startswith("fuse.")) and source == "afs-dfs"
    juicefs = (
        kind == "fuse.juicefs" and source.startswith("JuiceFS:") and len(source) > 8
    )
    if read_only:
        if not juicefs or "ro" not in options.split(","):
            raise ValueError("read view requires a read-only JuiceFS mount")
    elif (
        "rw" not in options.split(",")
        or "rw" not in filesystem[2].split(",")
        or not (afs or juicefs)
    ):
        raise ValueError(
            "shared storage requires a writable AFS or JuiceFS mount at mount-root"
        )
    if any(path != root and root in path.parents for path, *_ in mounts):
        raise ValueError("shared storage contains a covering mount")
    return device, source


def check_spelling(table: dict, *names: str) -> None:
    # sandboxd folds case when decoding struct fields. A second spelling
    # alongside a canonical key would make the effective value ambiguous.
    for name in names:
        if any(key.lower() == name.lower() and key != name for key in table):
            raise ValueError(f"use the canonical sandboxd key {name}")


def validate_runtime_storage(source: str, *roots: Path) -> dict:
    """Check both lexical and resolved private paths against every input root."""
    for root in roots:
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("checkpoint root must be absolute without symlinks")
    config = tomllib.loads(source)
    plugin = config.get("plugin", {})
    runtime = plugin.get("runtime", {})
    image = plugin.get("image", {})
    dind = plugin.get("dind", {})
    check_spelling(config, "plugin", "rootDir", "storeDir")
    check_spelling(plugin, "runtime", "image", "dind")
    check_spelling(image, "root")
    check_spelling(dind, "root")
    check_spelling(runtime, "runsc", "filestore_dir", "filestore_dir_size", "firecracker",
                   "firecracker_pvm", "checkpoint_sync", "runtime_binary")
    check_spelling(runtime.get("checkpoint_sync", {}), "sync_output")
    if any(key != key.lower() for key in runtime.get("runsc", {})):
        raise ValueError("use lowercase plugin.runtime.runsc options")
    # Pod identity changes cause sandboxd to recursively clean the image root.
    paths = [
        config.get("rootDir"),
        config.get("storeDir"),
        runtime.get("filestore_dir"),
        image.get("root"),
    ]
    # An empty DinD root defaults to rootDir/dind, already covered above.
    if dind.get("root", "") != "":
        paths.append(dind["root"])
    for backend in ("firecracker", "firecracker_pvm"):
        settings = runtime.get(backend, {})
        check_spelling(settings, "storage_dir")
        if settings.get("storage_dir", "") != "":
            paths.append(settings["storage_dir"])
    for value in paths:
        if not isinstance(value, str):
            raise TypeError(
                "sandboxd runtime storage paths must be strings; "
                "rootDir, storeDir, filestore_dir and plugin.image.root are required"
            )
        directory = Path(value)
        if not directory.is_absolute() or ".." in directory.parts:
            raise ValueError(
                "sandboxd runtime paths must be absolute without traversal"
            )
        for path in (directory, directory.resolve()):
            for root in roots:
                if path == root or root in path.parents or path in root.parents:
                    raise ValueError("checkpoint storage overlaps private runtime storage")
    return runtime


def check_client_mode(root: Path, *, read_only: bool) -> None:
    # A read-only bind also masks a writable client that can compact on reads.
    # JuiceFS exposes the effective client configuration at the volume root.
    config = root / ".config"
    try:
        if config.is_symlink() or not config.is_file():
            raise ValueError
        with config.open("rb") as stream:
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError
        client = json.loads(data)
        if client["Meta"]["ReadOnly"] is not read_only:
            raise ValueError
        if not read_only and client["Chunk"]["Writeback"] is not False:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        # Never include the client configuration in an init-container log.
        expected = "ReadOnly=true" if read_only else "ReadOnly=false and Chunk.Writeback=false"
        raise ValueError(f"cannot verify JuiceFS client {expected} at {root}") from None


def validate_views(rw: Path, ro: Path, prefix: str, alias: str, mountinfo: str) -> None:
    rw_dev, rw_source = shared_mount(rw, mountinfo)
    ro_dev, ro_source = shared_mount(ro, mountinfo, read_only=True)
    if rw_dev == ro_dev or rw_source != ro_source:
        raise ValueError("expected independent clients of the same JuiceFS volume")
    home = HOME_DISK.stat().st_dev
    if f"{os.major(home)}:{os.minor(home)}" in (rw_dev, ro_dev):
        raise ValueError("home-disk must not share a device with either checkpoint view")
    check_client_mode(rw, read_only=False)
    check_client_mode(ro, read_only=True)
    # Coordinator initializes the namespace. A missing marker keeps this init
    # container unready until the same identity is visible through both views.
    for name, size in (("store-id", len(alias.encode())), ("store-scope", 36)):
        paths = [root / prefix / name for root in (rw, ro)]
        if any(path.resolve() != path or not path.is_file() for path in paths):
            raise ValueError(f"missing or invalid {name} on the checkpoint views")
        with paths[0].open("rb") as writer, paths[1].open("rb") as reader:
            value = writer.read(size + 1)
            if len(value) != size or value != reader.read(size + 1):
                raise ValueError(f"checkpoint views disagree on {name}")
        if name == "store-id" and value != alias.encode():
            raise ValueError("checkpoint store-id does not match alias")
        if name == "store-scope" and (
            not re.fullmatch(rb"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value)
            or value == b"00000000-0000-0000-0000-000000000000"
        ):
            raise ValueError("invalid checkpoint store-scope")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    location = parser.add_mutually_exclusive_group(required=True)
    location.add_argument("--mount-root", type=Path)
    location.add_argument("--local-cache-root", type=Path)
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--read-mount-root", type=Path)
    parser.add_argument("--prefix")
    parser.add_argument("--alias")
    args = parser.parse_args()
    roots = [args.local_cache_root or args.mount_root]
    if args.read_mount_root:
        roots.append(args.read_mount_root)
    runtime = validate_runtime_storage(args.config.read_text(), *roots)
    runsc = runtime.get("runsc", {})
    if runsc.get("checkpoint_mode", "full") != ("incremental" if args.incremental else "full"):
        raise ValueError("sandboxd checkpoint mode does not match the deployment")
    platform = runsc.get("platform", "")
    if args.incremental and (not isinstance(platform, str) or platform.strip().lower() not in ("", "systrap")):
        raise ValueError("incremental runsc requires systrap")
    if args.incremental and (
        runtime.get("filestore_dir_size")
        or runtime.get("checkpoint_sync", {}).get("sync_output") is not True
        or runsc.get("background_restore") is not True
    ):
        raise ValueError("incremental requires native filestore, output sync and background restore")
    if bool(args.read_mount_root) != (args.incremental and args.mount_root is not None):
        raise ValueError("shared incremental checkpoints require two views")
    if not args.read_mount_root and (runsc.get("checkpoint_ro_root") or runsc.get("checkpoint_rw_root")):
        raise ValueError("shared runtime roots require dual-view incremental checkpoints")
    if args.incremental:
        flags = runsc.get("extra_args", [])
        if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
            raise ValueError("runsc extra_args must be a list of strings")
        names = {f.partition("=")[0] for f in flags}
        if "--restore-map-unit" in names:
            raise ValueError("remove --restore-map-unit from runsc extra_args "
                             "because incremental mode sets restore_map_unit=65536")
        if args.read_mount_root and "--checkpoint-pin-dir" in names:
            raise ValueError("remove --checkpoint-pin-dir from runsc extra_args for dual-view checkpoints")
    if args.local_cache_root:
        return
    mountinfo = MOUNTINFO.read_text()
    if args.read_mount_root:
        if runtime.get("runtime_binary", {}).get("runsc") != "/usr/local/bin/runsc":
            raise ValueError("runtime_binary.runsc must match the packaged runsc verified by adxlet")
        if not args.alias or not args.prefix or not re.fullmatch(r"[a-zA-Z0-9_-]+(/[a-zA-Z0-9_-]+)*", args.prefix):
            parser.error("read view requires the store alias and relative prefix")
        if (runsc.get("checkpoint_rw_root") != str(args.mount_root / args.prefix)
                or runsc.get("checkpoint_ro_root") != str(args.read_mount_root / args.prefix)):
            raise ValueError("sandboxd checkpoint roots must match the configured namespace")
        validate_views(args.mount_root, args.read_mount_root, args.prefix, args.alias, mountinfo)
    else:
        shared_mount(args.mount_root, mountinfo)


if __name__ == "__main__":
    main()
