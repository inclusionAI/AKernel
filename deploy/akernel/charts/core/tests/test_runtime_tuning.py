#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Render runtime controls and reject unsafe or ambiguous configuration."""

import json
from pathlib import Path
import subprocess
import unittest

import yaml

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


CHART = Path(__file__).resolve().parents[1]
DEFAULT = yaml.safe_load((CHART / "values.yaml").read_text())["node"]["config"]["sandboxd"]["config"]
MARKER = "# AKERNEL_RUNTIME_RESOURCE_TUNING"
LIMITS = ("firecrackerCheckpointConcurrency", "firecrackerRestoreConcurrency", "runscCliGomaxprocs")


def render_values(values, umbrella=False):
    chart = CHART.parents[1] if umbrella else CHART
    prefix = "core." if umbrella else ""
    return subprocess.run(
        ["helm", "template", "akernel", str(chart), "--set", prefix + "adx.tls.existingSecret=test-tls",
         "-f", "-"], input=values, capture_output=True, text=True, timeout=20,
    )


def render(tuning=None, config=None, **settings):
    sandboxd = {"runtimeTuning": tuning if tuning is not None else {}, **settings}
    if config is not None:
        sandboxd["config"] = config
    # Helm rejects surrogate pairs and raw DEL before template evaluation.
    values = json.dumps({"node": {"config": {"sandboxd": sandboxd}}}, ensure_ascii=False)
    return render_values(values.replace("\x7f", "\\u007f"))


def config_text(result):
    if result.returncode:
        raise AssertionError(result.stderr)
    return next(r["data"]["sandboxd_config.toml"] for r in yaml.safe_load_all(result.stdout)
                if r and r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-node-config")


def plugin(result):
    return tomllib.loads(config_text(result))["plugin"]


class RuntimeTuningChartTest(unittest.TestCase):
    def test_unset_preserves_defaults(self):
        config = plugin(render())
        self.assertNotIn("extra_args", config["runtime"]["runsc"])
        self.assertNotIn("firecracker_checkpoint_concurrency", config["resource"])

    def test_controls_are_in_their_own_sections(self):
        args = ["--net-raw=true", "--restore-page-prefetch=none", "--restore-map-unit=65536"]
        config = plugin(render({
            "firecrackerCheckpointConcurrency": 8, "firecrackerRestoreConcurrency": 32,
            "runscCliGomaxprocs": 2, "runscExtraArgs": args,
        }))
        self.assertEqual(config["resource"]["firecracker_checkpoint_concurrency"], 8)
        self.assertEqual(config["resource"]["firecracker_restore_concurrency"], 32)
        self.assertEqual(config["runtime"]["runsc"]["cli_gomaxprocs"], 2)
        self.assertEqual(config["runtime"]["runsc"]["extra_args"], args)
        self.assertIs(config["runtime"]["runsc"]["background_restore"], True)

    def test_zero_and_explicit_empty_args(self):
        config = plugin(render({"firecrackerRestoreConcurrency": 0, "runscExtraArgs": []}))
        self.assertEqual(config["resource"]["firecracker_restore_concurrency"], 0)
        self.assertEqual(config["runtime"]["runsc"]["extra_args"], [])

    def test_checkpoint_memory_budget_preserves_exact_bytes(self):
        for value in (0, 4096, 2147483648, "2147483648", "9008000000008192", "9223372036854771712"):
            with self.subTest(value=value):
                config = plugin(render({"firecrackerCheckpointMemoryMaxBytes": value}))
                self.assertEqual(config["resource"]["firecracker_checkpoint_memory_max_bytes"], int(value))
                self.assertNotIn("firecracker_checkpoint_memory_max_bytes", config["runtime"]["runsc"])
        for value in (-1, True, [], {}, 1.5, "2GiB", "01", "1e9", "9223372036854775808", 9007199254740992):
            with self.subTest(value=value):
                self.assertNotEqual(render({"firecrackerCheckpointMemoryMaxBytes": value}).returncode, 0)

    def test_unaligned_memory_is_rejected_without_rounding(self):
        for value in (1, 4097, "9223372036854775807", "9007199254740993", "9008000000008193"):
            with self.subTest(value=value):
                result = render({"firecrackerCheckpointMemoryMaxBytes": value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("multiple of 4096 up to 9223372036854771712", result.stderr)

    def test_tuning_composes_with_native_filestore_and_reflink(self):
        args = ["--net-raw=true", "--restore-page-prefetch=none"]
        config = plugin(render(
            {"firecrackerRestoreConcurrency": 32, "runscExtraArgs": args},
            nativeFilestore=True, runscCheckpointMode="reflink",
        ))
        self.assertEqual(config["runtime"]["runsc"]["checkpoint_mode"], "reflink")
        self.assertEqual(config["runtime"]["runsc"]["extra_args"], args)
        self.assertEqual(config["runtime"]["filestore_dir_size"], "")
        self.assertEqual(config["resource"]["firecracker_restore_concurrency"], 32)

    def test_pvm_policy_rewrite_preserves_exact_tuning(self):
        config = plugin(render(
            {"firecrackerCheckpointMemoryMaxBytes": "9223372036854771712", "runscCliGomaxprocs": 2},
            firecrackerBackend="pvm", pvmMemoryLimitEnabled=False,
        ))
        self.assertIn("firecracker_pvm", config["runtime"])
        self.assertIs(config["resource"]["memory_limit"]["enabled"], False)
        self.assertEqual(config["resource"]["firecracker_checkpoint_memory_max_bytes"], 9223372036854771712)
        self.assertEqual(config["runtime"]["runsc"]["cli_gomaxprocs"], 2)

    def test_umbrella_chart_automatic_restores(self):
        config = plugin(render_values("""\
core:
  node:
    config:
      sandboxd:
        runtimeTuning:
          firecrackerRestoreConcurrency: -1
""", umbrella=True))
        self.assertEqual(config["resource"]["firecracker_restore_concurrency"], -1)
        self.assertNotIn("restore_concurrency", config["runtime"]["runsc"])

    def test_native_yaml_scalars(self):
        def native(name, scalar):
            return render_values(f"node:\n  config:\n    sandboxd:\n      runtimeTuning:\n        {name}: {scalar}\n")

        # Helm normalizes whole-valued YAML floats before template evaluation.
        for scalar in ("32", "32.0", "3.2e1"):
            with self.subTest(scalar=scalar):
                config = plugin(native("firecrackerRestoreConcurrency", scalar))
                self.assertEqual(config["resource"]["firecracker_restore_concurrency"], 32)
        for name in LIMITS:
            for scalar in ('"2"', "32.5", "true", "1e9"):
                with self.subTest(name=name, scalar=scalar):
                    self.assertNotEqual(native(name, scalar).returncode, 0)
        result = native("firecrackerCheckpointMemoryMaxBytes", "1e9")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("multiple of 4096", result.stderr)

    def test_bad_limits_and_arg_types_reject(self):
        for key in LIMITS:
            minimum = -1 if key == "firecrackerRestoreConcurrency" else 0
            for value in (minimum - 1, 1025, "2", "9999999999999999999", "1.5", "true", "01"):
                with self.subTest(key=key, value=value):
                    result = render({key: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("between 0 and 1024", result.stderr)
        for value in (True, "[]", [1], {}):
            with self.subTest(args=value):
                result = render({"runscExtraArgs": value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("array of strings", result.stderr)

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
            with self.subTest(arg=arg):
                result = render({"runscExtraArgs": ["--net-raw=true", arg]})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--name=value" if arg in invalid else "sandboxd-managed", result.stderr)

    def test_extra_arg_values_are_preserved(self):
        args = ["--empty=", "--path=/tmp/中文/😀", '--text=a=b"\t']
        self.assertEqual(plugin(render({"runscExtraArgs": args}))["runtime"]["runsc"]["extra_args"], args)

    def test_restore_map_unit_conflict(self):
        config = DEFAULT.replace("background_restore=true", "restore_map_unit=4096")
        result = render({"runscExtraArgs": ["--restore-map-unit=65536"]}, config)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with restore_map_unit", result.stderr)

    def test_only_the_exact_marker_line_is_replaced_with_its_indentation(self):
        for comment in (f"# Keep {MARKER} in custom templates", MARKER + "_FUTURE"):
            with self.subTest(comment=comment):
                config = DEFAULT.replace("[plugin.resource]", "[ plugin.resource ] # resource")
                config = config.replace(MARKER, f"{comment}\n    {MARKER}")
                text = config_text(render({"firecrackerCheckpointConcurrency": 8,
                                           "firecrackerRestoreConcurrency": 32}, config))
                self.assertIn(comment + "\n    firecracker_checkpoint_concurrency=8\n"
                              "    firecracker_restore_concurrency=32\n", text)
                self.assertEqual(tomllib.loads(text)["plugin"]["resource"]["firecracker_restore_concurrency"], 32)

    def test_toml_validation_rejects_a_marker_inside_a_string(self):
        config = DEFAULT.replace(MARKER, 'note="""\n' + MARKER + '\n"""')
        result = render({"firecrackerRestoreConcurrency": 32}, config)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not set firecracker_restore_concurrency", result.stderr)

    def test_marker_scope_and_duplicate_keys_reject(self):
        cases = (
            DEFAULT.replace(MARKER, ""),
            DEFAULT.replace(MARKER, MARKER + "\n" + MARKER),
            DEFAULT.replace(MARKER, "").replace("[plugin.runtime.runsc]", "[plugin.runtime.runsc]\n" + MARKER),
            DEFAULT.replace(MARKER, "[[other]]\n" + MARKER),
            DEFAULT.replace("[plugin]", "[plugin]\nresource.firecracker_restore_concurrency = 1"),
        )
        for index, config in enumerate(cases):
            with self.subTest(index=index):
                self.assertNotEqual(render({"firecrackerRestoreConcurrency": 32}, config).returncode, 0)
        for key in ("firecracker_restore_concurrency", '"firecracker_restore_concurrency"',
                    "'FIRECRACKER_RESTORE_CONCURRENCY'", "FirecrackerRestoreConcurrency"):
            with self.subTest(key=key):
                config = DEFAULT.replace(MARKER, f"{MARKER}\n{key} = 1")
                result = render({"firecrackerRestoreConcurrency": 32}, config)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("already set", result.stderr)

    def test_unknown_control_rejects(self):
        result = render({"firecrackerRestoreConcurency": 32})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown", result.stderr)

    def test_tuning_must_be_an_object(self):
        for value in (False, [], "enabled"):
            with self.subTest(value=value):
                result = render(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("must be an object", result.stderr)


if __name__ == "__main__":
    unittest.main()
