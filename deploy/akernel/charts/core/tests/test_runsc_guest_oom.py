# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Rendered opt-in gVisor in-Sentry Guest OOM flags for sandboxd."""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

from test_adx_chart import CHART, render


def sandboxd_toml_and_checksum(
    *settings: str,
    values: dict | None = None,
    umbrella: bool = False,
    chart: Path = CHART,
) -> tuple[str, dict, str]:
    resources, _ = render(*settings, values=values, umbrella=umbrella, chart=chart)
    config_map = next(
        r
        for r in resources
        if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-node-config"
    )
    daemon_set = next(
        r
        for r in resources
        if r["kind"] == "DaemonSet" and r["metadata"]["name"] == "akernel-node"
    )
    raw = config_map["data"]["sandboxd_config.toml"]
    checksum = daemon_set["spec"]["template"]["metadata"]["annotations"][
        "checksum/node-config"
    ]
    return raw, tomllib.loads(raw), checksum


def guest_oom_values(
    policy: dict,
    *,
    umbrella: bool = False,
    extra_sandboxd: dict | None = None,
    extra_root: dict | None = None,
) -> dict:
    sandboxd = {"runscGuestOom": policy, **(extra_sandboxd or {})}
    core = {"node": {"config": {"sandboxd": sandboxd}}, **(extra_root or {})}
    return {"core": core} if umbrella else core


def copy_chart(destination: Path) -> None:
    shutil.copytree(
        CHART,
        destination,
        copy_function=lambda src, dst: shutil.copyfile(os.fspath(src), dst),
    )


class RunscGuestOomTest(unittest.TestCase):
    def test_disabled_by_default_produces_valid_toml_without_extra_args_or_marker(
        self,
    ) -> None:
        for umbrella in (False, True):
            with self.subTest(umbrella=umbrella):
                raw, parsed, checksum = sandboxd_toml_and_checksum(umbrella=umbrella)
                self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", raw)
                runsc = parsed["plugin"]["runtime"]["runsc"]
                self.assertNotIn("extra_args", runsc)
                self.assertTrue(runsc["background_restore"])

                # Keeping tuned thresholds while disabled must leave rendered output
                # and rollout checksum identical to default.
                disabled = guest_oom_values(
                    {
                        "enabled": False,
                        "thresholdPct": 85,
                        "hostThresholdPct": 85,
                        "hostMinSandboxMb": 2048,
                    },
                    umbrella=umbrella,
                )
                raw_disabled, parsed_disabled, checksum_disabled = (
                    sandboxd_toml_and_checksum(values=disabled, umbrella=umbrella)
                )
                self.assertEqual(raw_disabled, raw)
                self.assertEqual(parsed_disabled, parsed)
                self.assertEqual(checksum_disabled, checksum)

    def test_reused_legacy_values_without_runsc_guest_oom_render_identically(
        self,
    ) -> None:
        baseline_raw, _, baseline_checksum = sandboxd_toml_and_checksum()
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / "core"
            copy_chart(legacy)
            prior_values = copy.deepcopy(defaults)
            del prior_values["node"]["config"]["sandboxd"]["runscGuestOom"]
            prior_values["node"]["config"]["sandboxd"]["config"] = prior_values[
                "node"
            ]["config"]["sandboxd"]["config"].replace(
                "        # AKERNEL_RUNSC_EXTRA_ARGS\n", ""
            )
            prior_values["node"]["config"]["sandboxd"]["config"] = prior_values[
                "node"
            ]["config"]["sandboxd"]["config"].replace(
                "# AKERNEL_RUNSC_EXTRA_ARGS\n", ""
            )
            (legacy / "values.yaml").write_text(yaml.safe_dump(prior_values))

            legacy_raw, legacy_parsed, legacy_checksum = sandboxd_toml_and_checksum(
                chart=legacy
            )
            self.assertEqual(legacy_raw, baseline_raw)
            self.assertEqual(legacy_checksum, baseline_checksum)
            self.assertNotIn("extra_args", legacy_parsed["plugin"]["runtime"]["runsc"])

            # Opting in without migrating the marker must fail closed.
            with self.assertRaises(subprocess.CalledProcessError) as error:
                render(
                    values=guest_oom_values({"enabled": True, "thresholdPct": 85}),
                    chart=legacy,
                )
            self.assertIn("# AKERNEL_RUNSC_EXTRA_ARGS", error.exception.stderr)

    def test_single_sandbox_mode_renders_expected_flags_and_updates_checksum(
        self,
    ) -> None:
        for umbrella in (False, True):
            _, _, baseline_checksum = sandboxd_toml_and_checksum(umbrella=umbrella)
            for threshold in (50, 85, 99):
                with self.subTest(umbrella=umbrella, threshold=threshold):
                    values = guest_oom_values(
                        {"enabled": True, "thresholdPct": threshold},
                        umbrella=umbrella,
                    )
                    raw, parsed, checksum = sandboxd_toml_and_checksum(
                        values=values, umbrella=umbrella
                    )
                    self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", raw)
                    self.assertEqual(
                        parsed["plugin"]["runtime"]["runsc"]["extra_args"],
                        ["--net-raw=true", f"--guest-oom-threshold-pct={threshold}"],
                    )
                    self.assertNotEqual(checksum, baseline_checksum)

    def test_host_pressure_only_mode_renders_expected_flags(self) -> None:
        for umbrella in (False, True):
            for policy, expected_min_mb in (
                (
                    {"enabled": True, "hostThresholdPct": 85, "hostMinSandboxMb": 2048},
                    2048,
                ),
                (
                    {"enabled": True, "hostThresholdPct": 50, "hostMinSandboxMb": 0},
                    0,
                ),
                ({"enabled": True, "hostThresholdPct": 99}, 256),
            ):
                with self.subTest(umbrella=umbrella, policy=policy):
                    values = guest_oom_values(policy, umbrella=umbrella)
                    _, parsed, _ = sandboxd_toml_and_checksum(
                        values=values, umbrella=umbrella
                    )
                    self.assertEqual(
                        parsed["plugin"]["runtime"]["runsc"]["extra_args"],
                        [
                            "--net-raw=true",
                            f"--guest-oom-host-threshold-pct={policy['hostThresholdPct']}",
                            f"--guest-oom-host-min-sandbox-mb={expected_min_mb}",
                        ],
                    )

    def test_dual_mode_renders_all_four_flags_in_order(self) -> None:
        for umbrella in (False, True):
            with self.subTest(umbrella=umbrella):
                values = guest_oom_values(
                    {
                        "enabled": True,
                        "thresholdPct": 85,
                        "hostThresholdPct": 85,
                        "hostMinSandboxMb": 2048,
                    },
                    umbrella=umbrella,
                )
                _, parsed, _ = sandboxd_toml_and_checksum(
                    values=values, umbrella=umbrella
                )
                self.assertEqual(
                    parsed["plugin"]["runtime"]["runsc"]["extra_args"],
                    [
                        "--net-raw=true",
                        "--guest-oom-threshold-pct=85",
                        "--guest-oom-host-threshold-pct=85",
                        "--guest-oom-host-min-sandbox-mb=2048",
                    ],
                )

    def test_helm_set_integer_and_boolean_flags_work(self) -> None:
        _, parsed, _ = sandboxd_toml_and_checksum(
            "node.config.sandboxd.runscGuestOom.enabled=true",
            "node.config.sandboxd.runscGuestOom.thresholdPct=85",
            "node.config.sandboxd.runscGuestOom.hostThresholdPct=90",
            "node.config.sandboxd.runscGuestOom.hostMinSandboxMb=1024",
        )
        self.assertEqual(
            parsed["plugin"]["runtime"]["runsc"]["extra_args"],
            [
                "--net-raw=true",
                "--guest-oom-threshold-pct=85",
                "--guest-oom-host-threshold-pct=90",
                "--guest-oom-host-min-sandbox-mb=1024",
            ],
        )

    def test_rejects_non_boolean_enabled_and_non_map_section(self) -> None:
        for invalid in (1, 0, "true", "TRUE", "false", "", None):
            with self.subTest(enabled=invalid):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(values=guest_oom_values({"enabled": invalid}))
                self.assertIn(
                    "node.config.sandboxd.runscGuestOom.enabled must be a boolean",
                    error.exception.stderr,
                )

        for cli_setting in (
            "node.config.sandboxd.runscGuestOom.enabled=1",
            "node.config.sandboxd.runscGuestOom.enabled=0",
            "node.config.sandboxd.runscGuestOom.enabled=yes",
        ):
            with self.subTest(cli_setting=cli_setting):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(cli_setting)
                self.assertIn(
                    "node.config.sandboxd.runscGuestOom.enabled must be a boolean",
                    error.exception.stderr,
                )

        for str_value in ("true", "TRUE", "false", "1"):
            with self.subTest(set_string=str_value):
                result = subprocess.run(
                    [
                        "helm",
                        "template",
                        "akernel",
                        str(CHART),
                        "--namespace",
                        "akernel-system",
                        "--set-string",
                        f"node.config.sandboxd.runscGuestOom.enabled={str_value}",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "node.config.sandboxd.runscGuestOom.enabled must be a boolean",
                    result.stderr,
                )

        for non_map in (True, "enabled", 42, []):
            with self.subTest(non_map=non_map):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(
                        values={
                            "node": {
                                "config": {"sandboxd": {"runscGuestOom": non_map}}
                            }
                        }
                    )
                self.assertIn(
                    "node.config.sandboxd.runscGuestOom must be a map",
                    error.exception.stderr,
                )

    def test_rejects_both_thresholds_zero_when_enabled(self) -> None:
        for policy in (
            {"enabled": True},
            {"enabled": True, "thresholdPct": 0, "hostThresholdPct": 0},
        ):
            with self.subTest(policy=policy):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(values=guest_oom_values(policy))
                self.assertIn(
                    "requires thresholdPct or hostThresholdPct to be between 50 and 99",
                    error.exception.stderr,
                )

    def test_rejects_out_of_range_or_non_integer_thresholds(self) -> None:
        invalid_thresholds = (
            -1,
            1,
            49,
            100,
            150,
            85.5,
            True,
            False,
            "85",
            "0",
            "",
            float("inf"),
            float("-inf"),
            float("nan"),
        )
        for field in ("thresholdPct", "hostThresholdPct"):
            for value in invalid_thresholds:
                with self.subTest(field=field, value=value):
                    policy = {"enabled": True, field: value}
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        render(values=guest_oom_values(policy))
                    self.assertIn(
                        f"node.config.sandboxd.runscGuestOom.{field}",
                        error.exception.stderr,
                    )

    def test_rejects_invalid_host_min_sandbox_mb(self) -> None:
        invalid_min_mb = (
            -1,
            -256,
            256.5,
            2**31,
            True,
            False,
            "256",
            "",
            float("inf"),
            float("-inf"),
            float("nan"),
        )
        for base in (
            {"enabled": True, "hostThresholdPct": 85},
            {"enabled": True, "thresholdPct": 85},
        ):
            for value in invalid_min_mb:
                with self.subTest(base=base, value=value):
                    policy = {**base, "hostMinSandboxMb": value}
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        render(values=guest_oom_values(policy))
                    self.assertIn(
                        "node.config.sandboxd.runscGuestOom.hostMinSandboxMb",
                        error.exception.stderr,
                    )

    def test_rejects_missing_duplicate_or_misplaced_marker(self) -> None:
        default_config = yaml.safe_load((CHART / "values.yaml").read_text())["node"][
            "config"
        ]["sandboxd"]["config"]
        policy = {"enabled": True, "thresholdPct": 85}

        missing = default_config.replace("# AKERNEL_RUNSC_EXTRA_ARGS\n", "")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(
                values=guest_oom_values(policy, extra_sandboxd={"config": missing})
            )
        self.assertIn("# AKERNEL_RUNSC_EXTRA_ARGS", error.exception.stderr)

        duplicate = default_config.replace(
            "# AKERNEL_RUNSC_EXTRA_ARGS",
            "# AKERNEL_RUNSC_EXTRA_ARGS\n# AKERNEL_RUNSC_EXTRA_ARGS",
            1,
        )
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(
                values=guest_oom_values(policy, extra_sandboxd={"config": duplicate})
            )
        self.assertIn("single # AKERNEL_RUNSC_EXTRA_ARGS", error.exception.stderr)

        misplaced = missing.replace(
            "[plugin.runtime.runc]\n",
            "[plugin.runtime.runc]\n# AKERNEL_RUNSC_EXTRA_ARGS\n",
            1,
        )
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(
                values=guest_oom_values(policy, extra_sandboxd={"config": misplaced})
            )
        self.assertIn("under [plugin.runtime.runsc]", error.exception.stderr)

    def test_rejects_conflicting_existing_extra_args_and_preserves_custom_when_disabled(
        self,
    ) -> None:
        default_config = yaml.safe_load((CHART / "values.yaml").read_text())["node"][
            "config"
        ]["sandboxd"]["config"]
        policy = {"enabled": True, "thresholdPct": 85}

        # Existing custom extra_args stays intact when runscGuestOom is disabled.
        custom_disabled = default_config.replace(
            "# AKERNEL_RUNSC_EXTRA_ARGS",
            'extra_args=["--net-raw=false"]',
            1,
        )
        _, parsed_disabled, _ = sandboxd_toml_and_checksum(
            values=guest_oom_values(
                {"enabled": False}, extra_sandboxd={"config": custom_disabled}
            )
        )
        self.assertEqual(
            parsed_disabled["plugin"]["runtime"]["runsc"]["extra_args"],
            ["--net-raw=false"],
        )

        # A commented-out extra_args example must NOT block enabling runscGuestOom.
        commented = default_config.replace(
            "# AKERNEL_RUNSC_EXTRA_ARGS",
            '# extra_args=["--net-raw=true"]\n# AKERNEL_RUNSC_EXTRA_ARGS',
            1,
        )
        _, parsed_commented, _ = sandboxd_toml_and_checksum(
            values=guest_oom_values(policy, extra_sandboxd={"config": commented})
        )
        self.assertEqual(
            parsed_commented["plugin"]["runtime"]["runsc"]["extra_args"],
            ["--net-raw=true", "--guest-oom-threshold-pct=85"],
        )

        # Conflicting active extra_args declarations must all fail rendering.
        conflicts = {
            "bare": default_config.replace(
                "background_restore=true",
                'extra_args=["--net-raw=true"]\nbackground_restore=true',
                1,
            ),
            "spaced": default_config.replace(
                "background_restore=true",
                'extra_args = ["--net-raw=false"]\nbackground_restore=true',
                1,
            ),
            "double_quoted": default_config.replace(
                "background_restore=true",
                '"extra_args" = ["--net-raw=true"]\nbackground_restore=true',
                1,
            ),
            "single_quoted": default_config.replace(
                "background_restore=true",
                "'extra_args' = [\"--net-raw=true\"]\nbackground_restore=true",
                1,
            ),
            "uppercase_alias": default_config.replace(
                "background_restore=true",
                'ExtraArgs = ["--net-raw=true"]\nbackground_restore=true',
                1,
            ),
            "unicode_escaped": default_config.replace(
                "background_restore=true",
                '"extra\\u005fargs" = ["--net-raw=true"]\nbackground_restore=true',
                1,
            ),
            "dotted_in_runtime": default_config.replace(
                "[plugin.runtime]\n",
                '[plugin.runtime]\nrunsc.extra_args = ["--net-raw=true"]\n',
                1,
            ),
            "inline_in_runtime": default_config.replace(
                "[plugin.runtime]\n",
                '[plugin.runtime]\nrunsc = { extra_args = ["--net-raw=true"] }\n',
                1,
            ),
            "dotted_top_level": 'plugin.runtime.runsc.extra_args = ["--net-raw=true"]\n'
            + default_config,
        }
        for label, candidate in conflicts.items():
            with self.subTest(conflict=label):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(
                        values=guest_oom_values(
                            policy, extra_sandboxd={"config": candidate}
                        )
                    )
                self.assertRegex(
                    error.exception.stderr,
                    "conflicts with an existing extra_args|duplicate fields",
                )

    def test_compatible_with_reflink_native_filestore_runc_chunk_db_and_memory_override(
        self,
    ) -> None:
        values = guest_oom_values(
            {
                "enabled": True,
                "thresholdPct": 85,
                "hostThresholdPct": 88,
                "hostMinSandboxMb": 1024,
            },
            extra_sandboxd={
                "runscCheckpointMode": "reflink",
                "nativeFilestore": True,
                "enableRunc": True,
                "chunkDbSize": "64GiB",
                "memoryLimitEnabled": False,
            },
        )
        _, parsed, _ = sandboxd_toml_and_checksum(values=values)
        runtime = parsed["plugin"]["runtime"]
        self.assertEqual(runtime["filestore_dir_size"], "")
        self.assertEqual(runtime["runsc"]["checkpoint_mode"], "reflink")
        self.assertTrue(runtime["runsc"]["background_restore"])
        self.assertEqual(
            runtime["runsc"]["extra_args"],
            [
                "--net-raw=true",
                "--guest-oom-threshold-pct=85",
                "--guest-oom-host-threshold-pct=88",
                "--guest-oom-host-min-sandbox-mb=1024",
            ],
        )
        self.assertEqual(runtime["runtime_binary"]["runc"], "/usr/local/bin/runc")
        self.assertEqual(parsed["plugin"]["image"]["chunk_db_size"], "64GiB")
        self.assertIs(parsed["plugin"]["resource"]["memory_limit"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
