# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Rendered opt-in gVisor in-Sentry Guest OOM flags for sandboxd."""

from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path

import yaml

from test_adx_chart import CHART, render

TERRAFORM_ROOT = CHART.parents[2] / "terraform"


def extract_terraform_sandboxd_config(provider: str) -> str:
    template = (TERRAFORM_ROOT / provider / "values-akernel.yaml.tmpl").read_text()
    block = re.search(r"(?ms)^      config: \|-\n(.*?)(?=^ {0,6}\S|\Z)", template)
    if block is None:
        raise AssertionError(f"sandboxd TOML missing from {provider} template")
    config = textwrap.dedent(block.group(1))
    for placeholder, value in (
        ("${sandboxd_nat_backend}", "iptables"),
        ("${sandbox_memory_limit_enabled}", "false"),
        ("${jsonencode(sandbox_memory_total_reserve)}", '"16GiB"'),
    ):
        config = config.replace(placeholder, value)
    if "${" in config or "%{" in config:
        raise AssertionError(
            f"Unresolved Terraform expression in {provider} sandboxd config"
        )
    return config


def sandboxd_toml_and_checksum(
    *settings: str,
    values: dict | None = None,
    umbrella: bool = False,
    chart: Path = CHART,
    extra_values: str | None = None,
) -> tuple[str, dict, str]:
    resources, _ = render(
        *settings,
        values=values,
        umbrella=umbrella,
        chart=chart,
        extra_values=extra_values,
    )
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
                expected = (
                    "must be valid TOML with no duplicate fields"
                    if label == "inline_in_runtime"
                    else "conflicts with an existing extra_args entry under [plugin.runtime.runsc]"
                )
                self.assertIn(expected, error.exception.stderr)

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

    def test_terraform_provider_templates_render_with_feature_disabled_and_enabled(
        self,
    ) -> None:
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                provider_config = extract_terraform_sandboxd_config(provider)
                base_values = {
                    "node": {"config": {"sandboxd": {"config": provider_config}}}
                }
                baseline_values = {
                    "node": {
                        "config": {
                            "sandboxd": {
                                "config": provider_config.replace(
                                    "# AKERNEL_RUNSC_EXTRA_ARGS\n", ""
                                )
                            }
                        }
                    }
                }

                # Disabled path must strip the marker with zero diff relative to
                # a template without the marker.
                disabled_raw, disabled_parsed, disabled_checksum = (
                    sandboxd_toml_and_checksum(values=base_values)
                )
                baseline_raw, _, baseline_checksum = sandboxd_toml_and_checksum(
                    values=baseline_values
                )
                self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", disabled_raw)
                self.assertEqual(disabled_raw, baseline_raw)
                self.assertEqual(disabled_checksum, baseline_checksum)
                self.assertNotIn(
                    "extra_args", disabled_parsed["plugin"]["runtime"]["runsc"]
                )
                self.assertTrue(
                    disabled_parsed["plugin"]["runtime"]["runsc"]["background_restore"]
                )

                # Simulate Terraform core_values_override_files layered after
                # local.core_values.
                with tempfile.TemporaryDirectory() as directory:
                    disabled_override = Path(directory) / "disabled.yaml"
                    disabled_override.write_text(
                        yaml.safe_dump(
                            guest_oom_values(
                                {
                                    "enabled": False,
                                    "thresholdPct": 85,
                                    "hostThresholdPct": 85,
                                    "hostMinSandboxMb": 2048,
                                }
                            )
                        )
                    )
                    overridden_disabled_raw, _, overridden_disabled_checksum = (
                        sandboxd_toml_and_checksum(
                            values=base_values, extra_values=str(disabled_override)
                        )
                    )
                    self.assertEqual(overridden_disabled_raw, disabled_raw)
                    self.assertEqual(overridden_disabled_checksum, disabled_checksum)

                    enabled_override = Path(directory) / "enabled.yaml"
                    enabled_override.write_text(
                        yaml.safe_dump(
                            guest_oom_values(
                                {
                                    "enabled": True,
                                    "thresholdPct": 85,
                                    "hostThresholdPct": 85,
                                    "hostMinSandboxMb": 2048,
                                }
                            )
                        )
                    )
                    enabled_raw, enabled_parsed, enabled_checksum = (
                        sandboxd_toml_and_checksum(
                            values=base_values, extra_values=str(enabled_override)
                        )
                    )
                    self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", enabled_raw)
                    self.assertEqual(
                        enabled_parsed["plugin"]["runtime"]["runsc"]["extra_args"],
                        [
                            "--net-raw=true",
                            "--guest-oom-threshold-pct=85",
                            "--guest-oom-host-threshold-pct=85",
                            "--guest-oom-host-min-sandbox-mb=2048",
                        ],
                    )
                    self.assertTrue(
                        enabled_parsed["plugin"]["runtime"]["runsc"][
                            "background_restore"
                        ]
                    )
                    self.assertNotEqual(enabled_checksum, disabled_checksum)

    def test_handles_crlf_line_endings_and_multiline_string_marker_safely(self) -> None:
        default_config = yaml.safe_load((CHART / "values.yaml").read_text())["node"][
            "config"
        ]["sandboxd"]["config"]
        crlf_config = default_config.replace("\n", "\r\n")

        # Enabled CRLF config must replace the marker and parse as valid TOML.
        enabled_raw, enabled_parsed, _ = sandboxd_toml_and_checksum(
            values=guest_oom_values(
                {"enabled": True, "thresholdPct": 85},
                extra_sandboxd={"config": crlf_config},
            )
        )
        self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", enabled_raw)
        self.assertEqual(
            enabled_parsed["plugin"]["runtime"]["runsc"]["extra_args"],
            ["--net-raw=true", "--guest-oom-threshold-pct=85"],
        )

        # Disabled CRLF config (including marker at EOF with trailing CR) must
        # strip the marker cleanly.
        eof_cr_config = (
            default_config.replace("# AKERNEL_RUNSC_EXTRA_ARGS\n", "").rstrip("\r\n")
            + "\r\n# AKERNEL_RUNSC_EXTRA_ARGS\r"
        )
        for label, cfg in (("crlf", crlf_config), ("eof_cr", eof_cr_config)):
            with self.subTest(case=label):
                disabled_raw, disabled_parsed, _ = sandboxd_toml_and_checksum(
                    values=guest_oom_values(
                        {"enabled": False}, extra_sandboxd={"config": cfg}
                    )
                )
                self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", disabled_raw)
                self.assertNotIn(
                    "extra_args", disabled_parsed["plugin"]["runtime"]["runsc"]
                )

        # A marker hidden inside a multiline string under [plugin.runtime.runsc]
        # must fail closed instead of silently skipping extra_args injection.
        in_multiline = default_config.replace(
            "# AKERNEL_RUNSC_EXTRA_ARGS",
            'note = """\n# AKERNEL_RUNSC_EXTRA_ARGS\n"""',
            1,
        )
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(
                values=guest_oom_values(
                    {"enabled": True, "thresholdPct": 85},
                    extra_sandboxd={"config": in_multiline},
                )
            )
        self.assertIn("under [plugin.runtime.runsc]", error.exception.stderr)

        # Unrelated keys containing extra_args as a substring must not trigger
        # a false-positive conflict.
        unrelated_key = default_config.replace(
            "background_restore=true",
            'my_extra_args = ["keep"]\nbackground_restore=true',
            1,
        )
        _, parsed_unrelated, _ = sandboxd_toml_and_checksum(
            values=guest_oom_values(
                {"enabled": True, "thresholdPct": 85},
                extra_sandboxd={"config": unrelated_key},
            )
        )
        self.assertEqual(
            parsed_unrelated["plugin"]["runtime"]["runsc"]["extra_args"],
            ["--net-raw=true", "--guest-oom-threshold-pct=85"],
        )
        self.assertEqual(
            parsed_unrelated["plugin"]["runtime"]["runsc"]["my_extra_args"],
            ["keep"],
        )

    def test_requires_helm_3_17_when_enabled_and_stays_compatible_when_disabled(
        self,
    ) -> None:
        baseline_raw, _, baseline_checksum = sandboxd_toml_and_checksum()
        default_config = yaml.safe_load((CHART / "values.yaml").read_text())["node"][
            "config"
        ]["sandboxd"]["config"]
        unicode_conflict = default_config.replace(
            "background_restore=true",
            '"extra\\u005fargs" = ["--net-raw=true"]\nbackground_restore=true',
            1,
        )

        with tempfile.TemporaryDirectory() as directory:
            older_helm = Path(directory) / "core"
            copy_chart(older_helm)
            configmap = older_helm / "templates/node/configmap.yaml"
            source = configmap.read_text()
            self.assertIn(".Capabilities.HelmVersion.Version", source)
            configmap.write_text(
                source.replace(".Capabilities.HelmVersion.Version", '"v3.16.4"')
            )
            # Fail loudly if the disabled path ever evaluates fromToml, or if
            # the enabled path skips the Helm version check before validation.
            (older_helm / "scripts/validate-runsc-extra-args.tpl").write_text(
                '{{- fail "fromToml unavailable on Helm <3.17" -}}\n'
            )

            # Disabled path must remain compatible with older Helm versions.
            raw_default, _, checksum_default = sandboxd_toml_and_checksum(
                chart=older_helm
            )
            self.assertEqual(raw_default, baseline_raw)
            self.assertEqual(checksum_default, baseline_checksum)

            raw_disabled, _, checksum_disabled = sandboxd_toml_and_checksum(
                values=guest_oom_values(
                    {"enabled": False, "thresholdPct": 85, "hostThresholdPct": 85}
                ),
                chart=older_helm,
            )
            self.assertEqual(raw_disabled, baseline_raw)
            self.assertEqual(checksum_disabled, baseline_checksum)

            # Enabling runscGuestOom on Helm <3.17 must fail closed instead of
            # silently skipping TOML validation (including unicode-escaped keys).
            for label, values in (
                ("valid", guest_oom_values({"enabled": True, "thresholdPct": 85})),
                (
                    "unicode_escaped",
                    guest_oom_values(
                        {"enabled": True, "thresholdPct": 85},
                        extra_sandboxd={"config": unicode_conflict},
                    ),
                ),
            ):
                with self.subTest(case=label):
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        render(values=values, chart=older_helm)
                    self.assertIn(
                        "Enabling node.config.sandboxd.runscGuestOom requires Helm 3.17 or newer for TOML validation",
                        error.exception.stderr,
                    )
                    self.assertNotIn(
                        "fromToml unavailable on Helm <3.17",
                        error.exception.stderr,
                    )


if __name__ == "__main__":
    unittest.main()
