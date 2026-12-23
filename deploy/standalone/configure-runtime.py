#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Render opt-in sandboxd controls without changing their default semantics."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


CONTROLS = (
    ("AKERNEL_FIRECRACKER_CHECKPOINT_CONCURRENCY", "plugin.resource", "firecracker_checkpoint_concurrency"),
    ("AKERNEL_FIRECRACKER_RESTORE_CONCURRENCY", "plugin.resource", "firecracker_restore_concurrency"),
    ("AKERNEL_RUNSC_CLI_GOMAXPROCS", "plugin.runtime.runsc", "cli_gomaxprocs"),
)
MARKERS = {
    "plugin.resource": "# AKERNEL_RUNTIME_RESOURCE_TUNING",
    "plugin.runtime.runsc": "# AKERNEL_RUNTIME_RUNSC_TUNING",
}


# Keep in sync with sandboxd's runsc.validateExtraArgs.
MANAGED_FLAGS = {
    "--root", "--platform", "--network", "--overlay2", "--ignore-cgroups",
    "--debug-log", "--bundle", "--filestore-adopt-dir", "--filestore-clone-on-adopt",
    "--filestore-parent-mountns", "--allow-rootfs-tar-annotation",
    "--restore-spec-validation", "--memory-dirty-tracking", "--filestore-lazy-restore",
}


def extra_args(raw):
    try:
        args = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("AKERNEL_RUNSC_EXTRA_ARGS must be a JSON array of strings") from error
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("AKERNEL_RUNSC_EXTRA_ARGS must be a JSON array of strings")
    for arg in args:
        if not re.fullmatch(r"--[^=\x00-\x1f\x7f]+=[^\x00\r\n\x7f]*", arg) or re.search(r"[\ud800-\udfff]", arg):
            raise ValueError("AKERNEL_RUNSC_EXTRA_ARGS requires --name=value without NUL, CR, LF or DEL")
        name = arg.partition("=")[0]
        if name in MANAGED_FLAGS:
            raise ValueError(f"AKERNEL_RUNSC_EXTRA_ARGS cannot override sandboxd-managed flag {name}")
    return args


def host_page_size():
    if sys.platform == "linux":
        try:
            size = os.sysconf("SC_PAGE_SIZE")
            if size > 0:
                return size
        except (OSError, ValueError):
            pass
    return 4096


def runtime_fields(environ):
    fields = {section: {} for section in MARKERS}
    for name, section, key in CONTROLS:
        value = environ.get(name, "")
        if not value:
            continue
        auto = key == "firecracker_restore_concurrency"
        if not (auto and value == "-1") and (
            not re.fullmatch(r"0|[1-9][0-9]{0,3}", value) or int(value) > 1024
        ):
            suffix = " or -1 for automatic restores" if auto else ""
            raise ValueError(f"{name} must be an integer between 0 and 1024{suffix}")
        fields[section][key] = int(value)
    memory_name = "AKERNEL_FIRECRACKER_CHECKPOINT_MEMORY_MAX_BYTES"
    memory = environ.get(memory_name, "")
    if memory:
        page = host_page_size()
        maximum = ((1 << 63) - 1) // page * page
        if not re.fullmatch(r"0|[1-9][0-9]{0,18}", memory) or int(memory) > maximum or int(memory) % page:
            raise ValueError(f"{memory_name} must be 0 or a multiple of {page} up to {maximum} bytes")
        fields["plugin.resource"]["firecracker_checkpoint_memory_max_bytes"] = int(memory)
    args = environ.get("AKERNEL_RUNSC_EXTRA_ARGS", "")
    if args:
        fields["plugin.runtime.runsc"]["extra_args"] = extra_args(args)
    return fields


def render(text, environ):
    fields = runtime_fields(environ)
    if not any(fields.values()):
        return text

    # Keep the default launch path dependency-free on Python 3.10.
    try:
        import tomllib
    except ModuleNotFoundError:
        try:
            import tomli as tomllib
        except ModuleNotFoundError:
            raise ValueError("runtime tuning requires Python 3.11+ or tomli on Python 3.10") from None

    # Resolve dotted and quoted keys using TOML itself. Compare the entire
    # result so a marker in a string or an array of tables cannot redirect it.
    expected = tomllib.loads(text)
    lines = text.split("\n")
    for section, values in fields.items():
        if not values:
            continue
        marker = MARKERS[section]
        positions = [i for i, line in enumerate(lines) if line.strip() == marker]
        if len(positions) != 1:
            raise ValueError(f"runtime tuning requires exactly one {marker} under [{section}]")
        table = expected
        for part in section.split("."):
            table = table.get(part)
            if not isinstance(table, dict):
                raise ValueError(f"{marker} must be under [{section}]")
        # The daemon also accepts Go field names and case variants.
        existing = {key.lower().replace("_", "") for key in table}
        for key in values:
            if key.replace("_", "") in existing:
                raise ValueError(f"{key} is already set under [{section}]")
        if "extra_args" in values and any(arg.startswith("--restore-map-unit=") for arg in values["extra_args"]):
            if any(value for key, value in table.items() if key.lower().replace("_", "") == "restoremapunit"):
                raise ValueError("--restore-map-unit conflicts with restore_map_unit")
        table.update(values)
        index = positions[0]
        indent = lines[index][:len(lines[index]) - len(lines[index].lstrip())]
        lines[index] = "\n".join(
            f"{indent}{key}={json.dumps(value, ensure_ascii=False)}" for key, value in values.items()
        )
    rendered = "\n".join(lines)
    if tomllib.loads(rendered) != expected:
        raise ValueError("runtime tuning markers must be under their respective TOML sections")
    return rendered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--check", action="store_true", help="validate without writing")
    args = parser.parse_args()
    try:
        original = args.path.read_text()
        rendered = render(original, os.environ)
        if args.check or rendered == original:
            return
        descriptor, temporary = tempfile.mkstemp(prefix=args.path.name + ".", dir=args.path.parent)
        try:
            os.fchmod(descriptor, stat.S_IMODE(args.path.stat().st_mode))
            with os.fdopen(descriptor, "w") as output:
                descriptor = None
                output.write(rendered)
            os.replace(temporary, args.path)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if os.path.exists(temporary):
                os.unlink(temporary)
    except (OSError, ValueError) as error:
        parser.exit(2, f"runtime tuning: {error}\n")


if __name__ == "__main__":
    main()
