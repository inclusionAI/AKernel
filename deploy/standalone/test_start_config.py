# Copyright (c) 2026 Ant Group Corporation.
#
# SPDX-License-Identifier: Apache-2.0
"""Exercise the launcher's config generation without starting containers."""

import configparser
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


STANDALONE_DIR = Path(__file__).resolve().parent
DIRECT_MARKER = "# AKERNEL_DIRECT_RESOLVER"
DIRECT_PATH = '"/home/akernel/sandboxd/config/direct-resolv.conf"'


class StartConfigTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.config_dir = self.directory / "config"
        self.config_dir.mkdir()
        self.template = self.config_dir / "sandboxd_config.toml"
        self.template.write_text(
            (STANDALONE_DIR / "config/sandboxd_config.toml").read_text()
        )
        self.data_dir = self.directory / "data"
        self.resolver_output = self.data_dir / "sandboxd/config/direct-resolv.conf"
        self.resolver_output.parent.mkdir(parents=True)
        self.config_output = self.data_dir / "sandboxd/config.toml"
        self.source = self.directory / "approved resolver.conf"
        self.resolver_content = (
            "nameserver 192.0.2.53\nsearch corp.example\noptions ndots:2\n"
        )
        self.source.write_text(self.resolver_content)
        script = (STANDALONE_DIR / "start.sh").read_text()
        # Extract only the real generator; the launcher's main sequence must
        # never run in an unprivileged unit test.
        function = re.search(
            r"^configure_network\(\) \{\n.*?^\}", script, re.MULTILINE | re.DOTALL
        )
        self.assertIsNotNone(function)
        self.function = function.group()

    def generate(self, **overrides):
        environment = dict(os.environ)
        environment.pop("BASH_ENV", None)
        environment.pop("AKERNEL_ENABLE_EGRESS", None)
        environment.update(
            SCRIPT_DIR=str(STANDALONE_DIR),
            CONFIG_DIR=str(self.config_dir),
            DATA_DIR=str(self.data_dir),
            SANDBOXD_CONFIG_FILE=str(self.config_output),
            AKERNEL_NAT_BACKEND="iptables",
            AKERNEL_ENABLE_RUNC="true",
            AKERNEL_ENABLE_KATA="false",
            AKERNEL_ENABLE_FIRECRACKER="false",
            AKERNEL_FIRECRACKER_BACKEND="kvm",
            AKERNEL_PVM_MEMORY_LIMIT_ENABLED="false",
            AKERNEL_RUNC_RESOLV_CONF=str(self.source),
            AKERNEL_CHUNK_DB_SIZE="",
            AKERNEL_RUNSC_CHECKPOINT_MODE="full",
            AKERNEL_AFS_MOUNT="",
        )
        environment.update(overrides)
        return subprocess.run(
            [
                "bash",
                "-e",
                "-c",
                "log_info() { :; }; log_warn() { :; }; "
                'log_error() { printf "%s\\n" "$1" >&2; };\n'
                + self.function
                + "\nconfigure_network\n",
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_maintenance_inventory_matches_configured_handlers(self):
        for extra in ((), ("kata",), ("firecracker",), ("kata", "firecracker")):
            with self.subTest(extra=extra):
                flags = {f"AKERNEL_ENABLE_{name.upper()}": "true" for name in extra}
                result = self.generate(AKERNEL_ENABLE_RUNC="false", **flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                runtime = tomllib.loads(self.config_output.read_text())["plugin"]["runtime"]
                self.assertEqual(set(runtime["runtime_binary"]), {"runsc", *extra})

    def test_incremental_uses_native_local_storage_and_preserves_other_runtimes(self):
        result = self.generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        default = tomllib.loads(self.config_output.read_text())["plugin"]["runtime"]
        self.assertEqual(default["runsc"].get("checkpoint_mode", "full"), "full")
        self.assertEqual(default["filestore_dir_size"], "50G")

        result = self.generate(AKERNEL_RUNSC_CHECKPOINT_MODE="incremental")
        self.assertEqual(result.returncode, 0, result.stderr)
        runtime = tomllib.loads(self.config_output.read_text())["plugin"]["runtime"]
        self.assertEqual(runtime["filestore_dir_size"], "")
        self.assertEqual(runtime["runsc"]["checkpoint_mode"], "incremental")
        self.assertNotIn("checkpoint_ro_root", runtime["runsc"])
        self.assertNotIn("checkpoint_rw_root", runtime["runsc"])
        self.assertTrue(runtime["runsc"]["background_restore"])
        self.assertTrue(runtime["runsc"]["lazy_demand_only"])
        self.assertEqual(runtime["runsc"]["extra_args"],
                         ["--net-raw=true", "--restore-parent-pages=immutable"])
        self.assertTrue(runtime["checkpoint_sync"]["sync_output"])
        self.assertEqual(runtime["firecracker"], default["firecracker"])

    def test_runsc_platform_and_dind_flags(self):
        template = self.template.read_text()
        flags = ["--net-raw=true", "--allow-packet-socket-write=true"]
        required = "--restore-parent-pages=immutable"
        for mode, platform in (("full", "kvm"), ("incremental", " SyStrap ")):
            for args in (flags, flags + [required], [], ["--net-raw=false"]):
                with self.subTest(mode=mode, args=args):
                    self.template.write_text(template.replace(
                        "[plugin.runtime.runsc]",
                        f'[plugin.runtime.runsc]\nplatform="{platform}"\nextra_args = {json.dumps(args, indent=2)}',
                    ))
                    result = self.generate(AKERNEL_RUNSC_CHECKPOINT_MODE=mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    runsc = tomllib.loads(self.config_output.read_text())["plugin"]["runtime"]["runsc"]
                    expected = args + ([required] if mode == "incremental" and required not in args else [])
                    self.assertEqual(runsc["extra_args"], expected)

    def test_incremental_never_falls_back_to_full_or_a_shared_single_view(self):
        for mode in ("reflink", "auto", ""):
            with self.subTest(mode=mode):
                self.assertNotEqual(self.generate(AKERNEL_RUNSC_CHECKPOINT_MODE=mode).returncode, 0)
        self.assertNotEqual(self.generate(
            AKERNEL_RUNSC_CHECKPOINT_MODE="incremental", AKERNEL_AFS_MOUNT="/shared"
        ).returncode, 0)
        self.template.write_text(self.template.read_text().replace("# AKERNEL_RUNSC_CHECKPOINT_MODE", ""))
        self.assertNotEqual(self.generate(AKERNEL_RUNSC_CHECKPOINT_MODE="incremental").returncode, 0)

    def test_incremental_rejects_custom_map_unit_without_replacing_full_config(self):
        template = self.template.read_text()
        for unit in (65536, 4096):
            with self.subTest(unit=unit):
                args = ["--net-raw=true", "--allow-packet-socket-write=true", f"--restore-map-unit={unit}"]
                self.template.write_text(template.replace(
                    "[plugin.runtime.runsc]", f"[plugin.runtime.runsc]\nextra_args={json.dumps(args)}",
                ))
                result = self.generate()
                self.assertEqual(result.returncode, 0, result.stderr)
                previous = self.config_output.read_bytes()
                result = self.generate(AKERNEL_RUNSC_CHECKPOINT_MODE="incremental")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--restore-map-unit", result.stderr)
                self.assertEqual(self.config_output.read_bytes(), previous)

    def test_invalid_effective_checkpoint_config_does_not_replace_previous_config(self):
        template = self.template.read_text()
        self.config_output.write_text("last good config")
        for mode, before, after in (
            ("full", "# AKERNEL_RUNSC_CHECKPOINT_MODE", 'checkpoint_mode="incremental"'),
            ("full", "# AKERNEL_RUNSC_CHECKPOINT_MODE", 'checkpoint_rw_root="/shared"'),
            ("incremental", "background_restore=true", 'background_restore=true\nplatform="kvm"'),
            ("incremental", "background_restore=true",
             'background_restore=true\nextra_args=["--restore-parent-pages=other"]'),
            ("full", "# AKERNEL_RUNSC_CHECKPOINT_MODE", 'CHECKPOINT_MODE="incremental"'),
            ("full", "# AKERNEL_RUNSC_CHECKPOINT_MODE", 'CHECKPOINT_RW_ROOT="/shared"'),
            ("full", "[plugin.runtime.runsc]", '[Plugin.Runtime.Runsc]\ncheckpoint_mode="incremental"'),
            ("full", "# AKERNEL_RUNSC_CHECKPOINT_MODE", 'checkpoint_mode="full"\nCheckpoint_Mode="full"'),
            ("incremental", "sync_output=true", "sync_output=false"),
            ("incremental", "background_restore=true", "background_restore=false"),
            ("incremental", "background_restore=true", 'background_restore=true\ncheckpoint_ro_root="/ro"'),
        ):
            with self.subTest(mode=mode, after=after):
                self.template.write_text(template.replace(before, after))
                result = self.generate(AKERNEL_RUNSC_CHECKPOINT_MODE=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.config_output.read_text(), "last good config")

    def test_selective_egress_defaults_on_and_can_be_disabled(self):
        for backend in ("iptables", "bpfnat"):
            for enabled in (None, "true", "false"):
                with self.subTest(backend=backend, enabled=enabled):
                    options = {"AKERNEL_NAT_BACKEND": backend}
                    if enabled is not None:
                        options["AKERNEL_ENABLE_EGRESS"] = enabled
                    result = self.generate(**options)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    network = tomllib.loads(self.config_output.read_text())["plugin"]["network"]
                    self.assertEqual(network["nat_backend"], backend)
                    self.assertTrue(network["enable_network_acl"])
                    if enabled != "false":
                        self.assertEqual(network["selective_egress_port"], 19004)
                        self.assertEqual(network["trusted_local_endpoints"], ["10.88.0.1:19003"])
                    else:
                        self.assertNotIn("selective_egress_port", network)
                        self.assertNotIn("trusted_local_endpoints", network)

    def read_sections(self):
        # The template uses simple section/key assignments. Inspect their
        # placement without requiring a TOML dependency on Python 3.10.
        config = configparser.ConfigParser(interpolation=None)
        config.read_string("[root]\n" + self.config_output.read_text())
        return config

    def assert_rejected_without_replacing_config(self, message):
        self.config_output.write_text("existing config\n")
        result = self.generate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.config_output.read_text(), "existing config\n")
        self.assertFalse(self.resolver_output.exists())

    def assert_memory_config(self, enabled, reserve):
        config = self.read_sections()
        policy = tomllib.loads(self.config_output.read_text())["plugin"]["resource"]["memory_limit"]
        self.assertEqual(policy, {"enabled": enabled == "true", "total_reserve": reserve})
        self.assertIs(policy["enabled"], enabled == "true")
        self.assertEqual(config["plugin.resource"]["cgroup_root_name"], '"/akernel"')
        self.assertEqual(config["plugin.resource"]["max_instance_num"], "1000")
        self.assertEqual(
            config["plugin.resource"]["enable_cache_in_stock_mode"], "true"
        )
        self.assertEqual(config["plugin.image"]["cgroup_memory_limit"], '"64GiB"')

    def test_generated_config_disables_parent_limit_with_16gib_reserve(self):
        result = self.generate(AKERNEL_ENABLE_RUNC="false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_memory_config("false", "16GiB")

    def test_generated_config_preserves_explicit_memory_policy_overrides(self):
        original = self.template.read_text()
        for enabled, reserve in (("false", "16GiB"), ("true", "2GiB")):
            with self.subTest(enabled=enabled, reserve=reserve):
                custom, count = re.subn(
                    r"(?ms)^\[plugin\.resource\.memory_limit\]\n.*?(?=^\[|\Z)",
                    "[plugin.resource.memory_limit]\n"
                    f"enabled = {enabled}\ntotal_reserve = \"{reserve}\"\n\n",
                    original,
                )
                self.assertEqual(count, 1)
                self.template.write_text(custom)
                result = self.generate(AKERNEL_ENABLE_RUNC="false")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_memory_config(enabled, reserve)

    def test_pvm_selection_preserves_direct_resolver_configuration(self):
        result = self.generate(AKERNEL_FIRECRACKER_BACKEND="pvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.read_sections()
        self.assertIn("plugin.runtime.firecracker_pvm", config)
        self.assertNotIn("plugin.runtime.firecracker", config)
        self.assertIn("firecracker-pvm", config["plugin.runtime.runtime_binary"])
        self.assertNotIn("firecracker", config["plugin.runtime.runtime_binary"])
        self.assertNotIn("kata", config["plugin.runtime.runtime_binary"])
        self.assertEqual(self.resolver_output.read_text(), self.resolver_content)
        self.assert_memory_config("false", "16GiB")

    def test_pvm_parent_limit_requires_explicit_opt_in_and_preserves_reserve(self):
        original = self.template.read_text().replace('total_reserve = "16GiB"', 'total_reserve = "2GiB"')
        for key in ("enabled", '"enabled"', "'enabled'"):
            for source_enabled in ("false", "true"):
                self.template.write_text(original.replace("enabled = false", f"{key} = {source_enabled}", 1))
                for enabled in ("false", "true"):
                    with self.subTest(key=key, source_enabled=source_enabled, enabled=enabled):
                        result = self.generate(
                            AKERNEL_FIRECRACKER_BACKEND="pvm",
                            AKERNEL_PVM_MEMORY_LIMIT_ENABLED=enabled,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assert_memory_config(enabled, "2GiB")

    def test_pvm_memory_opt_in_does_not_override_kvm_memory_policy(self):
        original = self.template.read_text()
        for enabled in ("false", "true"):
            with self.subTest(enabled=enabled):
                self.template.write_text(original.replace("enabled = false", f"enabled = {enabled}", 1))
                result = self.generate(AKERNEL_PVM_MEMORY_LIMIT_ENABLED="true")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_memory_config(enabled, "16GiB")

    def test_pvm_rejects_policy_rewrites_without_a_standard_memory_table(self):
        original = self.template.read_text()
        header = "[plugin.resource.memory_limit]"
        for form in ("quoted", "inline", "escaped", "dotted"):
            for enabled, source in (("false", "true"), ("true", "false")):
                with self.subTest(form=form, enabled=enabled):
                    canonical = original.replace("enabled = false", f"enabled = {source}", 1)
                    if form == "quoted":
                        custom = canonical.replace(header, '[plugin."resource".memory_limit]')
                    elif form == "escaped":
                        custom = canonical.replace(header, r'[plugin."res\u006furce".memory_limit]')
                    else:
                        if form == "inline":
                            policy = f'memory_limit = {{ enabled = {source}, total_reserve = "16GiB" }}'
                        else:
                            policy = f'memory_limit.enabled = {source}\nmemory_limit.total_reserve = "16GiB"'
                        custom = re.sub(
                            r"(?ms)^\[plugin\.resource\.memory_limit\]\n.*?(?=^\[|\Z)",
                            policy + "\n\n", canonical,
                        )
                    self.assertEqual(tomllib.loads(custom), tomllib.loads(canonical))
                    self.template.write_text(custom)
                    self.config_output.write_text("existing config\n")
                    result = self.generate(
                        AKERNEL_FIRECRACKER_BACKEND="pvm",
                        AKERNEL_PVM_MEMORY_LIMIT_ENABLED=enabled,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Use [plugin.resource.memory_limit]", result.stderr)
                    self.assertEqual(self.config_output.read_text(), "existing config\n")
                    self.assertFalse(self.resolver_output.exists())
                    result = self.generate(
                        AKERNEL_FIRECRACKER_BACKEND="pvm",
                        AKERNEL_PVM_MEMORY_LIMIT_ENABLED=source,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assert_memory_config(source, "16GiB")
                    self.resolver_output.unlink()

    def test_pvm_preserves_omitted_disabled_memory_policy_but_rejects_opt_in(self):
        original = self.template.read_text()
        without_table = re.sub(
            r"(?ms)^\[plugin\.resource\.memory_limit\]\n.*?(?=^\[|\Z)",
            "", original,
        )
        without_enabled = original.replace("enabled = false\n", "", 1)
        for custom, has_table in ((without_table, False), (without_enabled, True)):
            with self.subTest(has_table=has_table):
                self.template.write_text(custom)
                result = self.generate(AKERNEL_FIRECRACKER_BACKEND="pvm")
                self.assertEqual(result.returncode, 0, result.stderr)
                config = self.read_sections()
                self.assertFalse(config.getboolean("plugin.resource.memory_limit", "enabled", fallback=False))
                self.assertEqual(config.has_section("plugin.resource.memory_limit"), has_table)
                if has_table:
                    self.assertEqual(dict(config["plugin.resource.memory_limit"]), {"total_reserve": '"16GiB"'})
                self.assertIn("plugin.runtime.firecracker_pvm", config)
                self.assertIn("firecracker-pvm", config["plugin.runtime.runtime_binary"])
                generated = self.config_output.read_text()
                result = self.generate(
                    AKERNEL_FIRECRACKER_BACKEND="pvm",
                    AKERNEL_PVM_MEMORY_LIMIT_ENABLED="true",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("boolean enabled field when opting in", result.stderr)
                self.assertEqual(self.config_output.read_text(), generated)

    def test_pvm_rejects_invalid_or_duplicate_memory_enabled_fields(self):
        original = self.template.read_text()
        for field in ('enabled = "true"', "enabled = 1", '"enabled" = "true"', "'enabled' = 1",
                      "enabled = true\nenabled = false", 'enabled = true\n"enabled" = false',
                      "enabled = true\n'enabled' = false"):
            for opt_in in ("false", "true"):
                with self.subTest(field=field, opt_in=opt_in):
                    self.template.write_text(original.replace("enabled = false", field, 1))
                    result = self.generate(
                        AKERNEL_FIRECRACKER_BACKEND="pvm",
                        AKERNEL_PVM_MEMORY_LIMIT_ENABLED=opt_in,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertRegex(result.stderr, "boolean enabled field|duplicate fields")
                    self.assertFalse(self.config_output.exists())

    def test_pvm_rejects_invalid_memory_opt_in(self):
        for value in ("", "1", "TRUE", "yes", "true; false"):
            with self.subTest(value=value):
                result = self.generate(
                    AKERNEL_FIRECRACKER_BACKEND="pvm",
                    AKERNEL_PVM_MEMORY_LIMIT_ENABLED=value,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AKERNEL_PVM_MEMORY_LIMIT_ENABLED must be true or false", result.stderr)
                self.assertFalse(self.config_output.exists())

    def test_direct_source_is_under_runtime_and_node_source_is_preserved(self):
        for backend in ("iptables", "bpfnat"):
            with self.subTest(backend=backend):
                result = self.generate(AKERNEL_NAT_BACKEND=backend)
                self.assertEqual(result.returncode, 0, result.stderr)
                config = self.read_sections()
                self.assertEqual(
                    config["plugin.network"]["nat_backend"], f'"{backend}"'
                )
                self.assertEqual(config["plugin.network"]["enable_network_acl"], "true")
                self.assertEqual(
                    config["plugin.runtime"]["resolv_conf_path"], '"/etc/resolv.conf"'
                )
                self.assertEqual(
                    config["plugin.runtime"]["direct_resolv_conf_path"], DIRECT_PATH
                )
                self.assertNotIn("resolv_conf_path", config["plugin.runtime.runc"])
                self.assertNotIn(
                    "direct_resolv_conf_path", config["plugin.runtime.runc"]
                )
                self.assertEqual(
                    config["plugin.runtime.runtime_binary"]["runc"],
                    '"/usr/local/bin/runc"',
                )
                self.assertEqual(
                    self.resolver_output.read_text(), self.resolver_content
                )
                self.assertEqual(self.resolver_output.stat().st_mode & 0o777, 0o644)

    def test_runc_disabled_does_not_read_or_generate_a_direct_source(self):
        result = self.generate(
            AKERNEL_ENABLE_RUNC="false",
            AKERNEL_RUNC_RESOLV_CONF=str(self.directory / "missing.conf"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.read_sections()
        self.assertNotIn("direct_resolv_conf_path", config["plugin.runtime"])
        self.assertNotIn("runc", config["plugin.runtime.runtime_binary"])
        self.assertEqual(
            config["plugin.runtime"]["resolv_conf_path"], '"/etc/resolv.conf"'
        )
        self.assertFalse(self.resolver_output.exists())

    def test_custom_node_resolver_is_not_replaced(self):
        self.template.write_text(
            self.template.read_text().replace(
                'resolv_conf_path="/etc/resolv.conf"',
                'resolv_conf_path="/etc/node-resolv.conf"',
            )
        )
        result = self.generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.read_sections()
        self.assertEqual(
            config["plugin.runtime"]["resolv_conf_path"], '"/etc/node-resolv.conf"'
        )
        self.assertEqual(
            config["plugin.runtime"]["direct_resolv_conf_path"], DIRECT_PATH
        )

    def test_missing_direct_marker_is_rejected(self):
        self.template.write_text(self.template.read_text().replace(DIRECT_MARKER, ""))
        self.assert_rejected_without_replacing_config("# AKERNEL_DIRECT_RESOLVER")

    def test_misplaced_direct_marker_is_rejected(self):
        self.template.write_text(
            self.template.read_text().replace(DIRECT_MARKER, "")
            + "\n"
            + DIRECT_MARKER
            + "\n"
        )
        self.assert_rejected_without_replacing_config("under [plugin.runtime]")

    def test_duplicate_direct_marker_is_rejected(self):
        self.template.write_text(
            self.template.read_text().replace(
                DIRECT_MARKER, f"{DIRECT_MARKER}\n{DIRECT_MARKER}"
            )
        )
        self.assert_rejected_without_replacing_config("exactly one")

    def test_missing_runtime_marker_is_rejected(self):
        self.template.write_text(
            self.template.read_text().replace("# AKERNEL_RUNTIME_RUNC", "")
        )
        self.assert_rejected_without_replacing_config("# AKERNEL_RUNTIME_RUNC")

    def test_invalid_explicit_source_is_rejected(self):
        self.source.write_text("nameserver 127.0.0.11\n")
        self.assert_rejected_without_replacing_config("another network namespace")

    def test_missing_explicit_source_is_rejected(self):
        self.source.unlink()
        self.assert_rejected_without_replacing_config("absolute regular file")


if __name__ == "__main__":
    unittest.main()
