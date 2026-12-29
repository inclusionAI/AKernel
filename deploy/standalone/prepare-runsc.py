# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Validate the effective standalone runsc configuration before installing it."""

import json
from pathlib import Path
import re
import sys

try:
    import tomllib
except ModuleNotFoundError:
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        sys.exit("Standalone configuration requires Python 3.11+ or tomli on Python 3.10")


def configure(source: str, mode: str) -> str:
    marker = "# AKERNEL_RUNSC_CHECKPOINT_MODE"
    if mode == "incremental":
        settings = 'checkpoint_mode="incremental"\nlazy_demand_only=true\nrestore_map_unit=65536'
        source = source.replace(marker, settings + "\n" + marker)
    config = tomllib.loads(source)
    plugin = config["plugin"]
    runtime = plugin["runtime"]
    runsc = runtime.get("runsc", {})
    for table, name in ((config, "plugin"), (plugin, "runtime"), (runtime, "runsc")):
        if any(key.lower() == name and key != name for key in table):
            raise ValueError("use lowercase plugin.runtime.runsc table names")
    if any(key != key.lower() for key in runsc):
        raise ValueError("use lowercase plugin.runtime.runsc options")
    if runsc.get("checkpoint_mode", "full") != mode:
        raise ValueError("runsc checkpoint_mode does not match AKERNEL_RUNSC_CHECKPOINT_MODE")
    if runsc.get("checkpoint_ro_root") or runsc.get("checkpoint_rw_root"):
        raise ValueError("Standalone runsc cannot use shared checkpoint views")
    if mode == "full":
        return source
    platform = runsc.get("platform", "")
    if not isinstance(platform, str) or platform.strip().lower() not in ("", "systrap"):
        raise ValueError("incremental runsc requires systrap")
    if (runtime.get("filestore_dir_size")
            or runtime.get("checkpoint_sync", {}).get("sync_output") is not True
            or runsc.get("background_restore") is not True):
        raise ValueError("Incremental runsc requires native filestore, output sync and background restore")

    # An explicit list (even []) replaces sandboxd's default --net-raw.
    required = "--restore-parent-pages=immutable"
    flags = runsc.get("extra_args", ["--net-raw=true"])
    if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
        raise ValueError("runsc extra_args must be a list of strings")
    if any(f.partition("=")[0] == "--restore-map-unit" for f in flags):
        raise ValueError("remove --restore-map-unit from runsc extra_args "
                         "because incremental mode sets restore_map_unit=65536")
    if any(f.startswith("--restore-parent-pages=") and f != required for f in flags):
        raise ValueError("incremental runsc requires --restore-parent-pages=immutable")
    merged = [f for f in flags if f != required] + [required]
    line = "extra_args=" + json.dumps(merged, ensure_ascii=False)
    if "extra_args" in runsc:
        # Verify the parsed result to avoid editing another runtime or a string.
        source = source.replace(marker, "")
        pattern = r"""(?ms)^[ \t]*(?:extra_args|"extra_args"|'extra_args')[ \t]*=[ \t]*\[.*?\](?=[ \t]*(?:#|$))"""
        candidates = (source[:m.start()] + line + source[m.end():] for m in re.finditer(pattern, source))
    else:
        candidates = (source.replace(marker, line),)
    runsc["extra_args"] = merged
    for rendered in candidates:
        if tomllib.loads(rendered) == config:
            return rendered
    raise ValueError("cannot safely update plugin.runtime.runsc.extra_args")


if __name__ == "__main__":
    path = Path(sys.argv[1])
    try:
        path.write_text(configure(path.read_text(), sys.argv[2]))
    except (KeyError, ValueError, TypeError) as exc:
        sys.exit(f"Invalid sandboxd configuration: {exc}")
