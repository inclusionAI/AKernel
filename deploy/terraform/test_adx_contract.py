#!/usr/bin/env python3

"""Static cross-provider contract for guided Agent DX deployments."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MEMORY_INPUTS = ("sandbox_memory_limit_enabled", "sandbox_memory_total_reserve",
                 "coordinator_reclaim_interval_seconds")
RESOURCE_INPUTS = ("master_resources", "coordinator_resources", "etcd_resources")


def sandboxd_config(values):
    # ACK's Python 3.10 tests share evaluate_fixture without parsing TOML.
    import tomllib

    block = re.search(r"(?ms)^      config: \|-\n(.*?)(?=^ {0,6}\S|\Z)", values)
    if block is None:
        raise AssertionError("sandboxd TOML missing from generated cloud values")
    return tomllib.loads(textwrap.dedent(block.group(1)))


@unittest.skipUnless(shutil.which("terraform"), "Terraform is required for template evaluation")
class SandboxMemoryPolicyValidationTest(unittest.TestCase):
    def render(self, provider, inputs, raw=False):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            variables = (ROOT / provider / "variables.tf").read_text()
            blocks = [
                re.search(rf'(?ms)^variable "{name}" {{.*?^}}', variables).group()
                for name in MEMORY_INPUTS + RESOURCE_INPUTS
            ]
            main = (ROOT / provider / "main.tf").read_text()
            mapping = re.search(
                r'(?ms)^  core_values = templatefile\("\$\{path.module\}/values-akernel.yaml.tmpl", \{.*?^  \}\)',
                main,
            ).group()
            # Keep the production templatefile call and memory-input wiring.
            # Other deployment inputs use inert fixtures: no cloud providers,
            # credentials, node pools or Helm releases participate in the plan.
            booleans = {
                "acr_secret_enabled", "enable_kruise", "install_monitor",
                "adx_public_service_enabled", "enable_runc", "native_filestore",
                "node_home_use_csi_ephemeral", "node_secret_create", "node_image_pull_auto", "install_dragonfly",
            }

            def fixture_input(match):
                key = match.group(1)
                if key in MEMORY_INPUTS or any(f"var.{name}." in match.group() for name in RESOURCE_INPUTS):
                    return match.group()
                fixtures = {"dragonfly_pools": [], "adx_oversubscription": {"enabled": False},
                            "checkpoint_storage": {"kind": "local"},
                            "adx_service_annotations": {}, "oss_auths": {}, "registry_auths": {},
                            "schedule_placement_policy": "spread", "runsc_checkpoint_mode": "full",
                            "install_monitor": True, "monitor_namespace": "monitor"}
                value = fixtures.get(key, False if key in booleans else "")
                return f"    {key} = {json.dumps(value)}"

            mapping = re.sub(r"(?m)^    (\w+)\s+= .*?$", fixture_input, mapping)
            blocks.append("locals {\n" + mapping + "\n}")
            blocks.append('output "rendered" { value = local.core_values }')
            (fixture / "main.tf").write_text("\n".join(blocks))
            shutil.copy2(ROOT / provider / "values-akernel.yaml.tmpl", fixture)
            (fixture / "inputs.tfvars.json").write_text(json.dumps(inputs))
            subprocess.run(
                ["terraform", "init", "-backend=false", "-input=false", "-no-color"],
                cwd=fixture, capture_output=True, text=True, check=True,
            )
            result = subprocess.run(
                ["terraform", "plan", "-input=false", "-lock=false", "-refresh=false",
                 "-no-color", "-var-file=inputs.tfvars.json", "-out=plan"],
                cwd=fixture, capture_output=True, text=True,
            )
            if result.returncode:
                return result, None
            plan = subprocess.run(
                ["terraform", "show", "-json", "plan"],
                cwd=fixture, capture_output=True, text=True, check=True,
            )
            rendered = json.loads(plan.stdout)["planned_values"]["outputs"]["rendered"]["value"]
            return result, rendered if raw else sandboxd_config(rendered)

    def pod_specs(self, provider, inputs):
        import yaml

        result, values = self.render(provider, inputs, raw=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        chart = ROOT.parent / "akernel/charts/core"
        rendered = subprocess.run(
            ["helm", "template", "akernel", str(chart), "-n", "fixture", "-f", "-"],
            input=values, check=True, capture_output=True, text=True,
        )
        names = {"akernel-adx-coordinator", "akernel-adx-ingress-api", "akernel-adx-redis"}
        pods = {r["metadata"]["name"]: r["spec"]["template"]["spec"]
                for r in yaml.safe_load_all(rendered.stdout)
                if r and r["kind"] in ("Deployment", "StatefulSet") and r["metadata"]["name"] in names}
        self.assertEqual(set(pods), names)
        return pods

    def assert_pod_requests_fit(self, provider, inputs, capacities):
        def quantity(value, resource):
            value = str(value)
            if resource == "cpu":
                return float(value[:-1]) / 1000 if value.endswith("m") else float(value)
            match = re.fullmatch(r"([0-9.]+)(Ki|Mi|Gi)?", value)
            self.assertIsNotNone(match, value)
            return float(match[1]) * {None: 1, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}[match[2]]

        for name, pod in self.pod_specs(provider, inputs).items():
            with self.subTest(provider=provider, pod=name):
                self.assertFalse(pod.get("nodeSelector"))
                self.assertNotIn("requiredDuringSchedulingIgnoredDuringExecution",
                                 pod.get("affinity", {}).get("nodeAffinity", {}))
                requests = {r: sum(quantity(c.get("resources", {}).get("requests", {}).get(r, 0), r)
                                   for c in pod["containers"]) for r in ("cpu", "memory")}
                for resource in requests:
                    requests[resource] = max([requests[resource], *[
                        quantity(c.get("resources", {}).get("requests", {}).get(resource, 0), resource)
                        for c in pod.get("initContainers", [])]])
                # Reserve 2 CPU and 8Gi for kube/system and worker overhead;
                # this is a per-Pod budget regression, not a live scheduler test.
                self.assertTrue(any(requests["cpu"] <= cpu - 2 and requests["memory"] <= (memory - 8) * 2**30
                                    for cpu, memory in capacities), (requests, capacities))

    def node_capacities(self, provider, node):
        # Published ECS specifications; keep the catalog tied to the selected
        # SKU: https://www.alibabacloud.com/help/en/ecs/user-guide/overview-of-instance-families
        aliyun_capacity = {"ecs.c7.3xlarge": (12, 24), "ecs.g7.4xlarge": (16, 64)}
        if provider == "aliyun":
            return [aliyun_capacity[sku] for sku in node[0]]
        self.assertEqual(node[0], "", "Explicit Huawei flavor IDs need a qualified capacity catalog")
        return [node[1:]]

    @unittest.skipUnless(shutil.which("helm"), "Helm is required for Pod resource contracts")
    def test_default_pod_requests_fit_an_eligible_node_with_system_headroom(self):
        for provider in ("aliyun", "huaweicloud"):
            variables = (ROOT / provider / "variables.tf").read_text()
            names = (("node_pool_instance_types",) if provider == "aliyun" else
                     ("node_flavor_id", "node_flavor_cpu", "node_flavor_memory"))
            blocks = [re.search(rf'(?ms)^variable "{name}" {{.*?^}}', variables).group() for name in names]
            blocks.append('output "node" { value = [' + ", ".join("var." + name for name in names) + '] }')
            result, output = evaluate_fixture("\n".join(blocks), {})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_pod_requests_fit(provider, {}, self.node_capacities(provider, output["node"]))

    @unittest.skipUnless(shutil.which("helm"), "Helm is required for Pod resource contracts")
    def test_copied_tfvars_examples_fit_an_eligible_node_with_system_headroom(self):
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                root = ROOT / provider
                names = (("node_pool_instance_types",) if provider == "aliyun" else
                         ("node_flavor_id", "node_flavor_cpu", "node_flavor_memory"))
                blocks = [(root / "variables.tf").read_text()]
                blocks.append('output "node" { value = [' + ", ".join("var." + name for name in names) + '] }')
                blocks.append('output "inputs" { value = {\n' + "\n".join(
                    f"  {name} = var.{name}" for name in MEMORY_INPUTS + RESOURCE_INPUTS) + '\n} }')
                # Load the complete copied example through Terraform so resource
                # overrides and node choices both participate in the Helm budget.
                result, output = evaluate_fixture("\n".join(blocks), {}, files={
                    "terraform.tfvars": (root / "terraform.tfvars.example").read_text(),
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_pod_requests_fit(provider, output["inputs"],
                                             self.node_capacities(provider, output["node"]))

    @unittest.skipUnless(shutil.which("helm"), "Helm is required for upgrade resource contracts")
    def test_legacy_resource_overrides_inherit_requests_as_limits(self):
        for provider in ("aliyun", "huaweicloud"):
            for master in ({"cpu": "12", "memory": "24Gi"},
                           {"cpu": "12", "memory": "24Gi", "cpu_limit": "16", "memory_limit": "32Gi"}):
                with self.subTest(provider=provider, master=master):
                    pods = self.pod_specs(provider, {"master_resources": master, "etcd_resources": {"memory": "80Gi"}})
                    for pod, container_name, requests, limits in (
                        ("akernel-adx-ingress-api", "ingress-api", {"cpu": "12", "memory": "24Gi"},
                         {"cpu": master.get("cpu_limit", "12"), "memory": master.get("memory_limit", "24Gi")}),
                        ("akernel-adx-redis", "redis", {"cpu": "4", "memory": "80Gi"}, {"cpu": "4", "memory": "80Gi"}),
                    ):
                        container = next(c for c in pods[pod]["containers"] if c["name"] == container_name)
                        self.assertEqual(container["resources"]["requests"], requests)
                        self.assertEqual(container["resources"]["limits"], limits)

    def test_cloud_defaults_and_explicit_memory_policy_overrides(self):
        for provider in ("aliyun", "huaweicloud"):
            for inputs, enabled, reserve in (
                ({}, False, "16GiB"),
                ({"sandbox_memory_limit_enabled": True}, True, "16GiB"),
                ({"sandbox_memory_limit_enabled": True, "sandbox_memory_total_reserve": "2GiB"}, True, "2GiB"),
                ({"sandbox_memory_limit_enabled": False, "sandbox_memory_total_reserve": "2GiB"}, False, "2GiB"),
            ):
                with self.subTest(provider=provider, inputs=inputs):
                    result, config = self.render(provider, inputs)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    resource = config["plugin"]["resource"]
                    self.assertEqual(resource["memory_limit"], {"enabled": enabled, "total_reserve": reserve})
                    self.assertIs(resource["memory_limit"]["enabled"], enabled)
                    self.assertEqual(resource["cgroup_root_name"], "/akernel")
                    self.assertEqual(resource["max_instance_num"], 1000)
                    self.assertIs(resource["enable_cache_in_stock_mode"], True)
                    self.assertEqual(config["plugin"]["image"]["cgroup_memory_limit"], "64GiB")

    def test_terraform_component_resource_defaults(self):
        import yaml

        for provider in ("aliyun", "huaweicloud"):
            result, rendered = self.render(provider, {}, raw=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            adx = yaml.safe_load(rendered)["adx"]
            for role, cpu, memory, cpu_limit, memory_limit in (
                ("coordinator", "8", "16Gi", "16", "32Gi"),
                ("ingressApi", "4", "8Gi", "8", "16Gi"),
                ("redis", "4", "32Gi", "8", "64Gi"),
            ):
                with self.subTest(provider=provider, role=role):
                    self.assertEqual(adx[role]["resources"], {
                        "requests": {"cpu": cpu, "memory": memory},
                        "limits": {"cpu": cpu_limit, "memory": memory_limit},
                    })
            self.assertEqual(adx["ingressApi"]["replicas"], 1)

    def test_coordinator_reclamation_defaults_disable_and_validation(self):
        import yaml

        for provider in ("aliyun", "huaweicloud"):
            for interval in (None, 0, 120, 86400, -1, 86401, 1.5):
                with self.subTest(provider=provider, interval=interval):
                    inputs = {} if interval is None else {"coordinator_reclaim_interval_seconds": interval}
                    result, rendered = self.render(provider, inputs, raw=True)
                    if interval in (-1, 86401, 1.5):
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("coordinator_reclaim_interval_seconds", result.stderr)
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    values = yaml.safe_load(rendered)
                    self.assertEqual(values["adx"]["coordinator"]["memory"]["reclaimIntervalSeconds"],
                                     60 if interval is None else interval)

    def test_invalid_reserves_fail_before_deployment(self):
        for provider in ("aliyun", "huaweicloud"):
            for reserve in ("", "0", "0GiB", "16G", "auto", "-1GiB", "16GiB\"\nenabled=true"):
                with self.subTest(provider=provider, reserve=reserve):
                    result, _ = self.render(provider, {"sandbox_memory_total_reserve": reserve})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("sandbox_memory_total_reserve", result.stderr)

    @unittest.skipUnless(shutil.which("helm"), "Helm is required for runscGuestOom contracts")
    def test_provider_values_render_runsc_guest_oom_disabled_and_enabled(self):
        import tomllib
        import yaml

        chart = ROOT.parent / "akernel/charts/core"

        def render_sandboxd(base_path: Path, override_path: Path | None = None):
            command = ["helm", "template", "akernel", str(chart), "-n", "fixture", "-f", str(base_path)]
            if override_path is not None:
                command.extend(["-f", str(override_path)])
            rendered = subprocess.run(command, check=True, capture_output=True, text=True)
            docs = [doc for doc in yaml.safe_load_all(rendered.stdout) if doc]
            config_map = next(
                doc for doc in docs
                if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "akernel-node-config"
            )
            daemon_set = next(
                doc for doc in docs
                if doc["kind"] == "DaemonSet" and doc["metadata"]["name"] == "akernel-node"
            )
            raw = config_map["data"]["sandboxd_config.toml"]
            checksum = daemon_set["spec"]["template"]["metadata"]["annotations"]["checksum/node-config"]
            return raw, tomllib.loads(raw), checksum

        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                result, values = self.render(provider, {}, raw=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                with tempfile.TemporaryDirectory() as directory:
                    base = Path(directory) / "values.yaml"
                    base.write_text(values)
                    without_marker = Path(directory) / "values-without-marker.yaml"
                    without_marker.write_text(
                        re.sub(r"(?m)^[ \t]*# AKERNEL_RUNSC_EXTRA_ARGS[ \t]*\r?\n", "", values)
                    )

                    disabled_raw, disabled_parsed, disabled_checksum = render_sandboxd(base)
                    baseline_raw, _, baseline_checksum = render_sandboxd(without_marker)
                    self.assertNotIn("# AKERNEL_RUNSC_EXTRA_ARGS", disabled_raw)
                    self.assertEqual(disabled_raw, baseline_raw)
                    self.assertEqual(disabled_checksum, baseline_checksum)
                    self.assertNotIn("extra_args", disabled_parsed["plugin"]["runtime"]["runsc"])
                    self.assertTrue(disabled_parsed["plugin"]["runtime"]["runsc"]["background_restore"])

                    disabled_override = Path(directory) / "disabled-override.yaml"
                    disabled_override.write_text(yaml.safe_dump({
                        "node": {"config": {"sandboxd": {"runscGuestOom": {
                            "enabled": False,
                            "thresholdPct": 85,
                            "hostThresholdPct": 85,
                            "hostMinSandboxMb": 2048,
                        }}}},
                    }))
                    overridden_raw, _, overridden_checksum = render_sandboxd(base, disabled_override)
                    self.assertEqual(overridden_raw, disabled_raw)
                    self.assertEqual(overridden_checksum, disabled_checksum)

                    enabled_override = Path(directory) / "enabled-override.yaml"
                    enabled_override.write_text(yaml.safe_dump({
                        "node": {"config": {"sandboxd": {"runscGuestOom": {
                            "enabled": True,
                            "thresholdPct": 85,
                            "hostThresholdPct": 85,
                            "hostMinSandboxMb": 2048,
                        }}}},
                    }))
                    enabled_raw, enabled_parsed, enabled_checksum = render_sandboxd(base, enabled_override)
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
                    self.assertTrue(enabled_parsed["plugin"]["runtime"]["runsc"]["background_restore"])
                    self.assertNotEqual(enabled_checksum, disabled_checksum)


@unittest.skipUnless(shutil.which("terraform"), "Terraform is required for values composition")
class CoreResourceOverlayTest(unittest.TestCase):
    def test_existing_clusters_do_not_require_node_inventory(self):
        for provider in ("huaweicloud", "aliyun"):
            root = ROOT / provider
            variables = (root / "variables.tf").read_text()
            main = (root / "main.tf").read_text()
            if provider == "huaweicloud":
                names = ("create_cluster", "node_flavor_id")
                selection = re.search(r"(?m)^  selected_node_flavor_id\s+= .+$", main).group()
                selection = selection.replace("data.huaweicloud_compute_flavors.this", "local.catalog")
                inputs = {"create_cluster": False}
                locals_ = 'catalog = []\n' + selection
                output = "local.selected_node_flavor_id"
            else:
                names = ("create_cluster", "node_pool_zone_id", "zone_ids")
                selection = re.search(r"(?ms)^  node_pool_zone_id = .*?^  \)", main).group()
                inputs = {"create_cluster": False, "zone_ids": []}
                locals_ = 'zones_with_preferred_type = distinct(var.zone_ids)\n' + selection
                output = "local.node_pool_zone_id"
            blocks = [re.search(rf'(?ms)^variable "{name}" {{.*?^}}', variables).group()
                      for name in names]
            blocks += ['locals {\n' + locals_ + '\n}', 'output "selection" { value = ' + output + ' }']
            with self.subTest(provider=provider):
                result, outputs = evaluate_fixture("\n".join(blocks), inputs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(outputs["selection"], "")

    def test_both_provider_release_paths_preserve_override_order(self):
        for provider in ("aliyun", "huaweicloud"):
            root = ROOT / provider
            main = (root / "main.tf").read_text()
            variable = re.search(r'(?ms)^variable "core_values_override_files" {.*?^}',
                                 (root / "variables.tf").read_text()).group()
            releases = re.findall(r'(?ms)^resource "helm_release" "akernel_core[^" ]*" {.*?^}', main)
            self.assertEqual(len(releases), 2 if provider == "aliyun" else 1)
            files = [str(root / "../../akernel/charts/core" / name)
                     for name in ("values.yaml", "values-production.yaml")]
            for release in releases:
                expression = re.search(r"(?m)^  values\s+= (.+)$", release).group(1)
                fixture = variable + '\nlocals { core_values = "generated" }\n'
                fixture += 'output "values" { value = ' + expression + ' }'
                result, outputs = evaluate_fixture(fixture, {"core_values_override_files": files})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(outputs["values"], ["generated", *(Path(f).read_text() for f in files)])


class GuidedMemoryPolicyTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.fixture = Path(self.temporary.name)
        scripts = self.fixture / "deploy/scripts"
        scripts.mkdir(parents=True)
        for name in ("configure.sh", "common.sh", "shared_storage_config.py"):
            shutil.copy2(ROOT.parent / "scripts" / name, scripts)
        shutil.copy2(ROOT.parents[1] / "Makefile", self.fixture)
        policy = self.fixture / "deploy/terraform/aliyun/node-image-pull-policy.json"
        policy.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "aliyun" / policy.name, policy)
        commands = self.fixture / "bin"
        commands.mkdir()
        formatter = commands / "terraform"
        # Profile generation only calls terraform fmt; evaluated rendering and
        # validation are covered separately with the real Terraform CLI above.
        formatter.write_text('#!/bin/sh\n[ "$1" = fmt ]\n')
        formatter.chmod(0o755)
        self.environment = dict(os.environ, PATH=str(commands) + os.pathsep + os.environ["PATH"])
        for name in ("SANDBOX_MEMORY_LIMIT_ENABLED", "SANDBOX_MEMORY_TOTAL_RESERVE", "FORCE",
                     "COORDINATOR_RECLAIM_INTERVAL_SECONDS"):
            self.environment.pop(name, None)

    def generate(self, provider, name, *settings):
        return subprocess.run(
            ["make", "config", f"VENDOR={provider}", f"ENV={name}", "NON_INTERACTIVE=1",
             "NODE_POOL_KEY_NAME=fixture", "IMAGE_REPOSITORY=example.invalid/fixture",
             "IMAGE_TAG=fixture", *settings],
            cwd=self.fixture, env=self.environment, capture_output=True, text=True,
        )

    def test_reclamation_profile_inputs(self):
        for provider in ("aliyun", "huaweicloud"):
            for name, settings, interval in (
                ("defaults", (), "60"),
                ("disabled", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=0",), "0"),
                ("custom", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=120",), "120"),
                ("decimal", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=00060",), "60"),
                ("six-digit-decimal", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=000060",), "60"),
                ("long-zero-prefix", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=" + "0" * 128 + "60",), "60"),
                ("long-zero-upper-bound", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=" + "0" * 128 + "86400",), "86400"),
                ("all-zero", ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=" + "0" * 128,), "0"),
            ):
                with self.subTest(provider=provider, name=name):
                    profile_name = f"{provider}-{name}"
                    result = self.generate(provider, profile_name, *settings)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    profile = self.fixture / ".akernel" / profile_name
                    tfvars = (profile / "terraform.tfvars").read_text()
                    config = (profile / "config.env").read_text()
                    self.assertIn(f"coordinator_reclaim_interval_seconds = {interval}\n", tfvars)
                    self.assertIn(f"COORDINATOR_RECLAIM_INTERVAL_SECONDS={interval}\n", config)
            for setting in ("COORDINATOR_RECLAIM_INTERVAL_SECONDS=-1",
                            "COORDINATOR_RECLAIM_INTERVAL_SECONDS=86401", "COORDINATOR_RECLAIM_INTERVAL_SECONDS=1.5",
                            "COORDINATOR_RECLAIM_INTERVAL_SECONDS=99999999999999999999",
                            "COORDINATOR_RECLAIM_INTERVAL_SECONDS=" + "0" * 128 + "86401",
                            "COORDINATOR_RECLAIM_INTERVAL_SECONDS=" + "0" * 128 + "9" * 128,
                            "COORDINATOR_RECLAIM_INTERVAL_SECONDS=1+1"):
                with self.subTest(provider=provider, invalid=setting):
                    result = self.generate(provider, f"{provider}-invalid", setting)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("COORDINATOR_RECLAIM_INTERVAL_SECONDS must be an integer", result.stderr)
                    self.assertFalse((self.fixture / ".akernel" / f"{provider}-invalid").exists())

    def test_guided_node_defaults_follow_the_cloud_modules(self):
        for provider in ("aliyun", "huaweicloud"):
            result = self.generate(provider, provider)
            self.assertEqual(result.returncode, 0, result.stderr)
            profile = (self.fixture / ".akernel" / provider / "terraform.tfvars").read_text()
            if provider == "aliyun":
                variables = (ROOT / provider / "variables.tf").read_text()
                selected = re.search(r'(?ms)^variable "node_pool_instance_types" {.*?default\s*=\s*(\[[^\n]+\])', variables)[1]
                self.assertIn("ecs.g7.4xlarge", selected)
                self.assertRegex(profile, r"node_pool_instance_types\s*=\s*" + re.escape(selected))
            else:
                self.assertRegex(profile, r'node_flavor_id\s*=\s*""')

    def test_generated_profiles_default_to_opt_out_and_preserve_explicit_opt_in(self):
        for provider in ("aliyun", "huaweicloud"):
            for name, settings, enabled, reserve in (
                ("default", (), "false", "16GiB"),
                ("enabled", ("SANDBOX_MEMORY_LIMIT_ENABLED=true",), "true", "16GiB"),
                ("small", ("SANDBOX_MEMORY_LIMIT_ENABLED=true", "SANDBOX_MEMORY_TOTAL_RESERVE=2GiB"), "true", "2GiB"),
            ):
                profile_name = f"{provider}-{name}"
                with self.subTest(provider=provider, profile=name):
                    result = self.generate(provider, profile_name, *settings)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    profile = self.fixture / ".akernel" / profile_name
                    tfvars = (profile / "terraform.tfvars").read_text()
                    config = (profile / "config.env").read_text()
                    self.assertIn(f"sandbox_memory_limit_enabled = {enabled}\n", tfvars)
                    self.assertIn(f'sandbox_memory_total_reserve = "{reserve}"\n', tfvars)
                    self.assertIn(f"SANDBOX_MEMORY_LIMIT_ENABLED={enabled}\n", config)
                    self.assertIn(f"SANDBOX_MEMORY_TOTAL_RESERVE={reserve}\n", config)

    def test_invalid_input_and_existing_profiles_are_not_replaced(self):
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                result = self.generate(provider, provider)
                self.assertEqual(result.returncode, 0, result.stderr)
                profile = self.fixture / ".akernel" / provider
                original = {name: (profile / name).read_bytes() for name in ("config.env", "terraform.tfvars")}
                for settings in (
                    ("SANDBOX_MEMORY_LIMIT_ENABLED=maybe",),
                    ("SANDBOX_MEMORY_TOTAL_RESERVE=0GiB",),
                    ("SANDBOX_MEMORY_TOTAL_RESERVE=16G",),
                    ("SANDBOX_MEMORY_LIMIT_ENABLED=true",),
                ):
                    result = self.generate(provider, provider, *settings)
                    self.assertNotEqual(result.returncode, 0)
                    for name, data in original.items():
                        self.assertEqual((profile / name).read_bytes(), data)


def evaluate_fixture(main, inputs, files=None):
    """Evaluate real Terraform expressions without cloud resources or credentials."""
    with tempfile.TemporaryDirectory() as directory:
        fixture = Path(directory)
        (fixture / "main.tf").write_text(main)
        (fixture / "inputs.tfvars.json").write_text(json.dumps(inputs))
        for name, contents in (files or {}).items():
            (fixture / name).write_text(contents)
        subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color"],
                       cwd=fixture, capture_output=True, text=True, check=True)
        result = subprocess.run(
            ["terraform", "plan", "-input=false", "-lock=false", "-refresh=false", "-no-color",
             "-var-file=inputs.tfvars.json", "-out=plan"],
            cwd=fixture, capture_output=True, text=True, check=False)
        if result.returncode:
            return result, None
        plan = subprocess.run(["terraform", "show", "-json", "plan"],
                              cwd=fixture, capture_output=True, text=True, check=True)
        return result, {key: item["value"] for key, item in
                        json.loads(plan.stdout)["planned_values"]["outputs"].items()}


@unittest.skipUnless(
    shutil.which("terraform"), "Terraform is required for evaluated storage validation"
)
class CheckpointStorageValidationTest(unittest.TestCase):
    def test_s3_forwards_identity_and_local_cache_without_mount_requirements(self):
        for provider in ("aliyun", "huaweicloud"):
            value = {"kind": "s3", "alias": "checkpoints-s3", "s3": {
                "bucket": "checkpoints", "region": "us-east-1",
                "endpoint": "https://rgw.example.com", "credentials_secret": "s3-credentials"}}
            result, output = self.run_plan(provider, value)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output["s3"]["credentialsSecret"], "s3-credentials")
            self.assertEqual(output["s3"]["cacheBudgetBytes"], 53687091200)
            result, _ = self.run_plan(provider, value, mode="incremental")
            self.assertNotEqual(result.returncode, 0)
            value["s3"]["endpoint"] = "http://rgw.example.com"
            result, _ = self.run_plan(provider, value)
            self.assertNotEqual(result.returncode, 0)
            value["s3"]["allow_http"] = True
            result, _ = self.run_plan(provider, value)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_shared_incremental_maps_managed_and_external_read_views(self):
        for provider in ("aliyun", "huaweicloud"):
            managed = {"enabled": True, "ceph_storage_class": "block",
                       "postgres_storage_class": "filesystem", "host_mount_path": "/srv/jfs"}
            result, values = self.run_plan(provider, {}, managed, mode="incremental")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(values["readHostPath"], "/srv/jfs-ro")
            result, values = self.run_plan(provider, {}, managed)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(values["readHostPath"], "")
            result, values = self.run_plan(provider, {}, mode="incremental")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(values["kind"], "local")
            self.assertEqual(values["readHostPath"], "")
            ext = {"kind": "distributed_fs", "host_path": "/srv/rw"}
            for view in ("", "/srv/rw"):
                result, _ = self.run_plan(provider, dict(ext, read_host_path=view), mode="incremental")
                self.assertNotEqual(result.returncode, 0)
            result, values = self.run_plan(provider, dict(ext, read_host_path="/srv/ro"), mode="incremental")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(values["readHostPath"], "/srv/ro")
            result, _ = self.run_plan(provider, {}, mode="reflink")
            self.assertNotEqual(result.returncode, 0)

    def test_incremental_requires_native_filestore_and_persistent_local_checkpoints(self):
        for provider in ("aliyun", "huaweicloud"):
            for invalid in ({"native_filestore": False}, {"node_home_use_csi_ephemeral": True}):
                with self.subTest(provider=provider, invalid=invalid):
                    result, _ = self.run_plan(provider, {}, mode="incremental", **invalid)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(next(iter(invalid)), result.stderr)
            result, _ = self.run_plan(provider, {}, native_filestore=False, node_home_use_csi_ephemeral=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def run_plan(self, provider, storage, juicefs=None, mode="full", **overrides):
        variables = (ROOT / provider / "variables.tf").read_text()
        # Evaluate the real input validation and shared output preconditions.
        blocks = [re.search(rf'(?ms)^variable "{name}" {{.*?^}}', variables).group()
                  for name in ("checkpoint_storage", "juicefs", "runsc_checkpoint_mode",
                               "native_filestore", "node_home_use_csi_ephemeral")]
        shared = (ROOT / "shared-storage/main.tf").read_text()
        blocks.append(re.search(r"(?ms)^locals {.*?^}", shared).group())
        blocks.append((ROOT / "shared-storage/outputs.tf").read_text())
        result, outputs = evaluate_fixture("\n".join(blocks), {
            "checkpoint_storage": storage, "juicefs": juicefs or {}, "runsc_checkpoint_mode": mode,
            "native_filestore": mode == "incremental", **overrides,
        })
        return result, outputs["helm_values"] if outputs else None

    def test_alias_validation_in_both_provider_roots_and_effective_modes(self):
        for provider in ("aliyun", "huaweicloud"):
            for alias in ("local", "team_cache", "", "cache/path", "缓存"):
                for managed in (False, True):
                    with self.subTest(provider=provider, alias=alias, managed=managed):
                        storage = {"alias": alias}
                        juicefs = (
                            {
                                "enabled": True,
                                "ceph_storage_class": "block",
                                "postgres_storage_class": "filesystem",
                            }
                            if managed
                            else {}
                        )
                        if not managed:
                            storage.update(
                                kind="distributed_fs", host_path="/srv/shared"
                            )
                        result, _ = self.run_plan(provider, storage, juicefs)
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn("alias", result.stderr)

    def test_valid_shared_alias_and_local_reserved_name(self):
        for provider in ("aliyun", "huaweicloud"):
            for alias in ("akernel-checkpoints", "Team9", "-cache", "LOCAL"):
                with self.subTest(provider=provider, alias=alias):
                    result, _ = self.run_plan(
                        provider,
                        {
                            "kind": "distributed_fs",
                            "alias": alias,
                            "host_path": "/srv/shared",
                        },
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
            result, value = self.run_plan(provider, {"kind": "local", "alias": "local"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(value["nodeSelector"], {})

    def test_managed_consumer_selector_includes_values_overlays(self):
        with tempfile.TemporaryDirectory() as directory:
            overlay = Path(directory) / "values.yaml"
            overlay.write_text(
                "juicefs:\n  nodeSelector:\n    pool: fast\n    disk: local\n"
            )
            for provider in ("aliyun", "huaweicloud"):
                with self.subTest(provider=provider):
                    result, value = self.run_plan(
                        provider,
                        {},
                        {
                            "enabled": True,
                            "ceph_storage_class": "block",
                            "postgres_storage_class": "filesystem",
                            "client_node_selector": {"pool": "slow"},
                            "values_files": [str(overlay)],
                        },
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        value["nodeSelector"],
                        {"kubernetes.io/os": "linux", "pool": "fast", "disk": "local"},
                    )
                    self.assertEqual(value["kind"], "distributed_fs")

    def test_managed_clients_cannot_target_non_linux_nodes(self):
        for provider in ("aliyun", "huaweicloud"):
            result, _ = self.run_plan(
                provider,
                {},
                {
                    "enabled": True,
                    "ceph_storage_class": "block",
                    "postgres_storage_class": "filesystem",
                    "client_node_selector": {"kubernetes.io/os": "windows"},
                },
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Linux", result.stderr)


@unittest.skipUnless(shutil.which("terraform"), "Terraform is required for ratio validation")
class OversubscriptionValidationTest(unittest.TestCase):
    def test_both_providers_forward_validated_ratios_with_disabled_defaults(self):
        for provider in ("aliyun", "huaweicloud"):
            path = ROOT / provider
            variable = re.search(r'(?ms)^variable "adx_oversubscription" {.*?^}',
                                 (path / "variables.tf").read_text()).group()
            self.assertRegex((path / "main.tf").read_text(),
                             r"adx_oversubscription\s*= var.adx_oversubscription")
            template = (path / "values-akernel.yaml.tmpl").read_text()
            line = next(line for line in template.splitlines() if "  oversubscription:" in line)
            main = variable + '\noutput "policy" { value = templatefile("policy.yaml", { adx_oversubscription = var.adx_oversubscription }) }'
            for policy in (None, {"enabled": True, "cpu": 1.4, "memory": 2, "disk": 8},
                           {"enabled": True, "cpu": 4}, {"enabled": True, "cpu": 0.5}):
                with self.subTest(provider=provider, policy=policy):
                    inputs = {} if policy is None else {"adx_oversubscription": policy}
                    result, output = evaluate_fixture(main, inputs, {"policy.yaml": line})
                    if policy and policy.get("cpu") == 0.5:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("finite numbers at least 1", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        expected = {"enabled": False, "cpu": 1, "memory": 1, "disk": 1}
                        expected.update(policy or {})
                        self.assertEqual(json.loads(output["policy"].split(":", 1)[1]), expected)


class AdxTerraformContractTest(unittest.TestCase):
    def test_cloud_memory_policy_is_explicitly_wired_and_defaults_off(self):
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                values = (ROOT / provider / "values-akernel.yaml.tmpl").read_text()
                main = (ROOT / provider / "main.tf").read_text()
                variables = (ROOT / provider / "variables.tf").read_text()
                for name, default in zip(MEMORY_INPUTS, ("false", '"16GiB"', "60")):
                    self.assertRegex(main, rf"{name}\s*= var\.{name}")
                    variable = re.search(rf'(?ms)^variable "{name}" {{.*?^}}', variables).group()
                    self.assertRegex(variable, rf"default\s*= {default}")
                self.assertIn("enabled = ${sandbox_memory_limit_enabled}", values)
                self.assertIn("total_reserve = ${jsonencode(sandbox_memory_total_reserve)}", values)
                config = sandboxd_config(values.replace("${sandbox_memory_limit_enabled}", "false").replace(
                    "${jsonencode(sandbox_memory_total_reserve)}", '"16GiB"'))
                resource = config["plugin"]["resource"]
                self.assertEqual(
                    resource["memory_limit"],
                    {"enabled": False, "total_reserve": "16GiB"},
                )
                self.assertIs(resource["memory_limit"]["enabled"], False)
                self.assertEqual(resource["cgroup_root_name"], "/akernel")
                self.assertEqual(resource["max_instance_num"], 1000)
                self.assertIs(resource["enable_cache_in_stock_mode"], True)
                self.assertEqual(
                    config["plugin"]["image"]["cgroup_memory_limit"], "64GiB"
                )

    def test_each_provider_exposes_adx_control_and_data_directly(self) -> None:
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                values = (ROOT / provider / "values-akernel.yaml.tmpl").read_text()
                self.assertIn("publicService:", values)
                self.assertIn("enabled: ${adx_public_service_enabled}", values)
                self.assertIn("controlPort: ${adx_control_port}", values)
                self.assertIn("dataPort: ${adx_data_port}", values)
                self.assertNotIn("traefik", values.lower())
                main = (ROOT / provider / "main.tf").read_text()
                variables = (ROOT / provider / "variables.tf").read_text()
                self.assertNotIn("traefik", main.lower())
                self.assertNotIn("traefik", variables.lower())

    def test_each_provider_prepares_identity_before_helm(self) -> None:
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                main = (ROOT / provider / "main.tf").read_text()
                self.assertIn('resource "null_resource" "ensure_adx_secret"', main)
                self.assertIn("../../scripts/ensure-adx-secret.sh", main)
                helm = main[main.index('resource "helm_release" "akernel_core"') :]
                self.assertIn("null_resource.ensure_adx_secret", helm)

    def test_each_provider_renders_the_adx_topology(self) -> None:
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                values = (ROOT / provider / "values-akernel.yaml.tmpl").read_text()
                self.assertIn("adx:", values)
                self.assertIn("  coordinator:\n    memory:\n      reclaimIntervalSeconds: ${coordinator_reclaim_interval_seconds}\n    replicas: 1", values)
                self.assertIn("  ingressApi:\n    replicas: 1", values)
                self.assertIn('repository: "${master_image_repository}"', values)
                self.assertIn('tag: "${master_image_tag}"', values)
                self.assertIn(
                    'schedulePlacementPolicy: "${schedule_placement_policy}"', values
                )
                self.assertIn("existingSecret: akernel-adx-tls", values)
                self.assertIn("mode: managed", values)
                self.assertIn("appendfsync: everysec", values)
                self.assertIn("replicas: 1", values)

    def test_each_provider_includes_runsc_extra_args_marker(self) -> None:
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                values = (ROOT / provider / "values-akernel.yaml.tmpl").read_text()
                self.assertEqual(
                    len(re.findall(r"(?m)^[ \t]*# AKERNEL_RUNSC_EXTRA_ARGS[ \t]*$", values)),
                    1,
                )
                runsc_section = values.split("[plugin.runtime.runsc]", 1)[1].split("\n        [", 1)[0]
                self.assertRegex(runsc_section, r"(?m)^[ \t]*# AKERNEL_RUNSC_EXTRA_ARGS[ \t]*$")


if __name__ == "__main__":
    unittest.main()
