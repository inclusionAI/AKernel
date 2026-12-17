#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Check operator overrides, section ownership, and atomic rejection."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("configure_runtime", ROOT / "configure-runtime.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
TEMPLATE = (ROOT / "config/sandboxd_config.toml").read_text()


def sections(text):
    plugin = tomllib.loads(text)["plugin"]
    return {
        "plugin.resource": plugin["resource"],
        "plugin.runtime.runsc": plugin["runtime"]["runsc"],
        "plugin.runtime.firecracker": plugin["runtime"]["firecracker"],
    }


class RuntimeTuningTest(unittest.TestCase):
    def test_unset_controls_preserve_template_and_nil_extra_args(self):
        self.assertEqual(MODULE.render(TEMPLATE, {}), TEMPLATE)
        self.assertNotIn("extra_args", sections(TEMPLATE)["plugin.runtime.runsc"])

    def test_controls_are_scoped_and_preserve_other_runtime_configuration(self):
        args = ["--net-raw=true", "--restore-page-prefetch=none", "--restore-map-unit=65536"]
        rendered = sections(MODULE.render(TEMPLATE, {
            "AKERNEL_FIRECRACKER_CHECKPOINT_CONCURRENCY": "8",
            "AKERNEL_FIRECRACKER_RESTORE_CONCURRENCY": "32",
            "AKERNEL_RUNSC_CLI_GOMAXPROCS": "2",
            "AKERNEL_RUNSC_EXTRA_ARGS": json.dumps(args),
        }))
        self.assertEqual(rendered["plugin.resource"]["firecracker_checkpoint_concurrency"], 8)
        self.assertEqual(rendered["plugin.resource"]["firecracker_restore_concurrency"], 32)
        self.assertEqual(rendered["plugin.runtime.runsc"]["cli_gomaxprocs"], 2)
        self.assertEqual(rendered["plugin.runtime.runsc"]["extra_args"], args)
        self.assertEqual(rendered["plugin.runtime.runsc"]["background_restore"], True)
        self.assertNotIn("cli_gomaxprocs", rendered["plugin.resource"])
        self.assertEqual(dict(rendered["plugin.runtime.firecracker"]), dict(sections(TEMPLATE)["plugin.runtime.firecracker"]))

    def test_zero_and_explicit_empty_args_are_distinct_from_unset(self):
        rendered = sections(MODULE.render(TEMPLATE, {
            "AKERNEL_FIRECRACKER_RESTORE_CONCURRENCY": "0",
            "AKERNEL_RUNSC_EXTRA_ARGS": "[]",
        }))
        self.assertEqual(rendered["plugin.resource"]["firecracker_restore_concurrency"], 0)
        self.assertEqual(rendered["plugin.runtime.runsc"]["extra_args"], [])

    def test_integer_boundaries_and_bad_values(self):
        for name, section, key in MODULE.CONTROLS:
            auto = key == "firecracker_restore_concurrency"
            for value in ("0", "1", "1024", *(("-1",) if auto else ())):
                with self.subTest(name=name, value=value):
                    self.assertEqual(sections(MODULE.render(TEMPLATE, {name: value}))[section][key], int(value))
            for value in ("-2" if auto else "-1", "1025", "9999999999999999999999", "1.5", "1e2", "true", "01", " 2", "2\n"):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValueError, "between 0 and 1024"):
                        MODULE.render(TEMPLATE, {name: value})

    def test_extra_args_types_and_unicode(self):
        for value in ("null", "true", '"--flag"', "{}", "[1]", '["\\u0000"]', '["\\ud800"]', "["):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MODULE.render(TEMPLATE, {"AKERNEL_RUNSC_EXTRA_ARGS": value})
        args = ["--path=/tmp/中文/😀", "--text=quote\"\t", "--text=a=b", "--empty="]
        output = sections(MODULE.render(TEMPLATE, {"AKERNEL_RUNSC_EXTRA_ARGS": json.dumps(args)}))
        self.assertEqual(output["plugin.runtime.runsc"]["extra_args"], args)

    def test_invalid_and_managed_extra_args(self):
        invalid = (
            "", "-v", "--flag", "--=true", "--bad\tname=x", "--bad\x7fname=x",
            "--flag=\x00", "--flag=\r", "--flag=\n", "--flag=\x7f",
        )
        managed = (
            "root", "platform", "network", "overlay2", "ignore-cgroups", "debug-log",
            "bundle", "filestore-adopt-dir", "filestore-clone-on-adopt", "filestore-parent-mountns",
            "allow-rootfs-tar-annotation", "restore-spec-validation", "filestore-lazy-restore",
            "memory-dirty-tracking",
        )
        for arg in (*invalid, *(f"--{name}=x" for name in managed)):
            message = "--name=value" if arg in invalid else "sandboxd-managed"
            with self.subTest(arg=arg), self.assertRaisesRegex(ValueError, message):
                MODULE.render(TEMPLATE, {"AKERNEL_RUNSC_EXTRA_ARGS": json.dumps(["--net-raw=true", arg])})

    def test_restore_map_unit_conflict(self):
        config = TEMPLATE.replace("background_restore=true", "restore_map_unit=4096")
        with self.assertRaisesRegex(ValueError, "conflicts with restore_map_unit"):
            MODULE.render(config, {"AKERNEL_RUNSC_EXTRA_ARGS": '["--restore-map-unit=65536"]'})

    def test_checkpoint_memory_bytes_keep_exact_integer_output(self):
        name = "AKERNEL_FIRECRACKER_CHECKPOINT_MEMORY_MAX_BYTES"
        page = MODULE.host_page_size()
        for value in ("0", "2147483648", str((1 << 63) - page)):
            output = sections(MODULE.render(TEMPLATE, {name: value}))
            self.assertEqual(output["plugin.resource"]["firecracker_checkpoint_memory_max_bytes"], int(value))
            self.assertNotIn("firecracker_checkpoint_memory_max_bytes", output["plugin.runtime.runsc"])
        for value in ("-1", "2GiB", "1.5", "1e9", "true", "01", " 4096", "4096\n",
                      "1", "4097", "9007199254740993", "9223372036854775807", "9223372036854775808"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MODULE.render(TEMPLATE, {name: value})
        duplicate = TEMPLATE.replace(MODULE.MARKERS["plugin.resource"], MODULE.MARKERS["plugin.resource"] + "\nfirecracker_checkpoint_memory_max_bytes=0")
        with self.assertRaisesRegex(ValueError, "already set"):
            MODULE.render(duplicate, {name: "2147483648"})

    def test_linux_page_size_and_fallback(self):
        name = "AKERNEL_FIRECRACKER_CHECKPOINT_MEMORY_MAX_BYTES"
        with patch.object(MODULE.sys, "platform", "linux"):
            for page in (4096, 16384, 65536):
                with self.subTest(page=page), patch.object(os, "sysconf", return_value=page) as sysconf:
                    maximum = (1 << 63) - page
                    config = sections(MODULE.render(TEMPLATE, {name: str(maximum)}))
                    sysconf.assert_called_with("SC_PAGE_SIZE")
                    self.assertEqual(config["plugin.resource"]["firecracker_checkpoint_memory_max_bytes"], maximum)
                    with self.assertRaisesRegex(ValueError, str(maximum)):
                        MODULE.render(TEMPLATE, {name: str(page // 2)})
            with patch.object(os, "sysconf", side_effect=ValueError):
                self.assertEqual(MODULE.host_page_size(), 4096)

    def test_indented_marker_and_padded_header(self):
        marker = MODULE.MARKERS["plugin.resource"]
        template = TEMPLATE.replace("[plugin.resource]", "[ plugin.resource ] # resource")
        template = template.replace(marker, f"# Keep {marker}\n    {marker}")
        text = MODULE.render(template, {"AKERNEL_FIRECRACKER_CHECKPOINT_CONCURRENCY": "8",
                                        "AKERNEL_FIRECRACKER_RESTORE_CONCURRENCY": "-1"})
        self.assertIn(f"# Keep {marker}\n    firecracker_checkpoint_concurrency=8\n"
                      "    firecracker_restore_concurrency=-1\n", text)
        self.assertEqual(sections(text)["plugin.resource"]["firecracker_restore_concurrency"], -1)

    def test_missing_duplicate_misplaced_marker_and_existing_key_reject(self):
        marker = MODULE.MARKERS["plugin.resource"]
        cases = [
            TEMPLATE.replace(marker, ""),
            TEMPLATE.replace(marker, marker + "\n" + marker),
            TEMPLATE.replace(marker, "").replace("[plugin.runtime.runsc]", "[plugin.runtime.runsc]\n" + marker),
            TEMPLATE.replace(marker, marker + "\nfirecracker_checkpoint_concurrency=1"),
            TEMPLATE.replace(marker, marker + '\n"firecracker_checkpoint_concurrency" = 1'),
            TEMPLATE.replace(marker, marker + "\n'FIRECRACKER_CHECKPOINT_CONCURRENCY' = 1"),
            TEMPLATE.replace(marker, marker + "\nFirecrackerCheckpointConcurrency = 1"),
            TEMPLATE.replace("[plugin]", "[plugin]\nresource.firecracker_checkpoint_concurrency = 1"),
            TEMPLATE.replace(marker, "[[other]]\n" + marker),
            TEMPLATE.replace(marker, 'note="""\n' + marker + '\n"""'),
            TEMPLATE + "\nmalformed TOML",
        ]
        for template in cases:
            with self.subTest(template=template), self.assertRaises(ValueError):
                MODULE.render(template, {"AKERNEL_FIRECRACKER_CHECKPOINT_CONCURRENCY": "8"})

    def test_invalid_cli_keeps_existing_file_and_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(TEMPLATE)
            path.chmod(0o640)
            environment = {key: value for key, value in os.environ.items() if not key.startswith("AKERNEL_")}
            environment["AKERNEL_FIRECRACKER_RESTORE_CONCURRENCY"] = "1025"
            result = subprocess.run(["python3", str(ROOT / "configure-runtime.py"), str(path)], env=environment, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_text(), TEMPLATE)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(list(Path(temporary).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
