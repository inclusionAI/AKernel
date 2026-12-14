#!/usr/bin/env python3

"""Real-provider plans for synthetic, credential-free CCE nodepool upgrades.

The production resources, lifecycle and Dragonfly server merge are preserved;
only their dependencies are inert fixtures. No live state, refresh or apply is
used. Flavor names model old 4 CPU / 8 GiB and new 16 CPU / 64 GiB selections.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
PROVIDER = "registry.terraform.io/huaweicloud/huaweicloud"
OLD_FLAVOR = "fixture.old-4cpu-8g"
NEW_FLAVOR = "fixture.new-16cpu-64g"
PINNED_FLAVOR = "fixture.pinned-8cpu-16g"
POOLS = {
    "default[0]": "default",
    'extra["fixture-inherited"]': "inherited-extra",
    'extra["fixture-pinned"]': "pinned-extra",
    'extra["dragonfly-server"]': "dragonfly-server",
    "dragonfly_seed[0]": "dragonfly-seed",
}
SCOPE = "synthetic prior state; no refresh, apply, or live cloud state"


class HuaweiNodepoolUpgradeTest(unittest.TestCase):
    def test_existing_pools_retain_their_creation_flavors(self):
        self.assertIsNotNone(shutil.which("terraform"), "Terraform is required")
        with tempfile.TemporaryDirectory(prefix="huawei-nodepool-upgrade-") as directory:
            base = Path(directory)
            module = base / "huaweicloud"
            module.mkdir()
            home = base / "home"
            home.mkdir()
            # Do not inherit cloud credentials, TF_VARs, or implicit CLI flags.
            env = {key: value for key, value in os.environ.items() if key in {
                "PATH", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR",
                "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy",
                "http_proxy", "no_proxy", "TF_CLI_CONFIG_FILE", "TF_PLUGIN_CACHE_DIR",
            }}
            env.update(HOME=str(home), TF_IN_AUTOMATION="1", CHECKPOINT_DISABLE="1")
            artifacts = os.environ.get("HUAWEI_NODEPOOL_TEST_ARTIFACT_DIR")
            evidence = Path(artifacts) if artifacts else None
            if evidence:
                evidence.mkdir(parents=True, exist_ok=True)

            def run(name, *arguments):
                result = subprocess.run(
                    ["terraform", *arguments], cwd=module, env=env,
                    capture_output=True, text=True, timeout=180,
                )
                if evidence:
                    (evidence / f"{name}.stdout").write_text(result.stdout)
                    (evidence / f"{name}.stderr").write_text(result.stderr)
                    with (evidence / "commands.jsonl").open("a") as output:
                        output.write(json.dumps({"stage": name, "arguments": arguments,
                                                 "returncode": result.returncode}) + "\n")
                self.assertEqual(
                    result.returncode, 0,
                    f"terraform {arguments[0]} failed:\n{result.stdout}\n{result.stderr}",
                )
                return result.stdout

            main = (ROOT / "huaweicloud/main.tf").read_text()
            resources = [re.search(
                rf'(?ms)^resource "huaweicloud_cce_node_pool" "{name}" \{{.*?^\}}',
                main,
            ).group() for name in ("default", "extra", "dragonfly_seed")]
            source_hash = hashlib.sha256("\n".join(resources).encode()).hexdigest()
            # Preserve the real Dragonfly input -> merged extra list -> for_each.
            server_pool = re.search(
                r"(?ms)^  dragonfly_server_pool = .*?^  \}\] : \[\]", main,
            ).group()
            merged_pools = re.search(r"(?m)^  all_extra_node_pools = .+$", main).group()
            source = "\n".join([*resources, "locals {", server_pool, merged_pools, "}"])
            for expression, replacement in {
                "huaweicloud_cce_cluster.this[0].id": '"fixture-cluster-id"',
                "huaweicloud_vpc_subnet.this[0].id": '"fixture-subnet-id"',
                "huaweicloud_networking_secgroup.this[0].id": '"fixture-security-group-id"',
            }.items():
                source = source.replace(expression, replacement)
            variables = (ROOT / "huaweicloud/variables.tf").read_text()
            blocks = [re.search(
                rf'(?ms)^variable "{name}" \{{.*?^\}}', variables,
            ).group() for name in sorted(set(re.findall(r"var\.(\w+)", source)))]
            (base / "shared").mkdir()
            shutil.copy2(ROOT / "shared/node-pid-budget.sh.tftpl", base / "shared")
            # Omit seed bootstrap to isolate flavors from provider script hashing.
            prefix = '''terraform {
  required_providers {
    huaweicloud = {
      source = "huaweicloud/huaweicloud"
      version = "= 1.101.0"
    }
  }
}
provider "huaweicloud" {
  region = "cn-east-3"
  access_key = "fixture-not-a-real-access-key"
  secret_key = "fixture-not-a-real-secret-key"
  project_id = "fixture-not-a-real-project-id"
}
variable "fixture_selected_flavor" { type = string }
locals {
  selected_node_flavor_id = var.fixture_selected_flavor
  selected_az = "cn-east-3a"
  node_pool_bootstrap_script = "#!/bin/sh\\n# inert fixture bootstrap"
  dragonfly_seed_postinstall = null
}
'''
            configuration = "\n".join([prefix, *blocks, source])
            (module / "main.tf").write_text(configuration)
            summary = {"scope": SCOPE, "provider_version": "1.101.0",
                       "source_resources_sha256": source_hash, "cases": []}
            if evidence:
                (evidence / "source.json").write_text(json.dumps(summary, indent=2))
            (module / "inputs.tfvars.json").write_text(json.dumps({
                "create_cluster": True, "cluster_name": "fixture-nodepool-upgrade",
                "node_pool_key_pair": "fixture-key-pair", "install_dragonfly": True,
                "dragonfly_server_node_pool": {"enabled": True},
                "dragonfly_seed_node_pool": {"enabled": True},
                "extra_node_pools": [
                    {"name": "fixture-inherited", "size": 1},
                    {"name": "fixture-pinned", "size": 1, "flavor_id": PINNED_FLAVOR},
                ],
            }))
            run("init", "init", "-backend=false", "-input=false", "-no-color")
            schema = json.loads(run("schema", "providers", "schema", "-json"))
            version = schema["provider_schemas"][PROVIDER]["resource_schemas"][
                "huaweicloud_cce_node_pool"]["version"]

            def plan(name, flavor, state=None, target=None):
                arguments = [
                    "plan", "-input=false", "-lock=false", "-refresh=false",
                    "-no-color", "-var-file=inputs.tfvars.json",
                    f"-var=fixture_selected_flavor={flavor}", f"-out={name}.tfplan",
                ]
                if state:
                    arguments.append(f"-state={state}")
                if target:
                    # Separate fixture plans prevent one provider rejection from
                    # canceling checks for the remaining pool instances.
                    arguments.append(f"-target=huaweicloud_cce_node_pool.{target}")
                run(name, *arguments)
                document = json.loads(run(f"{name}-json", "show", "-json", f"{name}.tfplan"))
                changes = {change["address"].removeprefix("huaweicloud_cce_node_pool."): change
                           for change in document["resource_changes"]}
                if target:
                    self.assertIn(target, changes)
                    return {target: changes[target]}
                self.assertEqual(set(changes), set(POOLS))
                return changes

            for force_new in (False, True):
                with self.subTest(enable_force_new=force_new):
                    label = "force-new" if force_new else "default"
                    fixture_configuration = configuration
                    if force_new:
                        # Test-only provider switch; lifecycle remains production.
                        fixture_configuration = re.sub(
                            r'(?m)^resource "huaweicloud_cce_node_pool" "\w+" \{$',
                            '\\g<0>\n  enable_force_new = "true"', configuration,
                        )
                    (module / "main.tf").write_text(fixture_configuration)
                    if evidence:
                        (evidence / f"{label}-main.tf").write_text(fixture_configuration)
                    created = plan(f"{label}-new-pools", NEW_FLAVOR)
                    for address, item in created.items():
                        self.assertEqual(item["change"]["actions"], ["create"])
                        expected = PINNED_FLAVOR if POOLS[address] == "pinned-extra" else NEW_FLAVOR
                        self.assertEqual(item["change"]["after"]["flavor_id"], expected)
                    prior = plan(f"{label}-old-pools-fixture", OLD_FLAVOR)
                    state_resources = {}
                    for address, item in prior.items():
                        attributes = copy.deepcopy(item["change"]["after"])
                        attributes["id"] = f"fixture-existing-{POOLS[address]}-id"
                        if force_new:
                            self.assertEqual(attributes["enable_force_new"], "true")
                        resource = state_resources.setdefault(item["name"], {
                            "mode": "managed", "type": "huaweicloud_cce_node_pool",
                            "name": item["name"], "provider": f'provider["{PROVIDER}"]',
                            "instances": [],
                        })
                        resource["instances"].append({
                            "index_key": item["index"], "schema_version": version,
                            "attributes": attributes, "sensitive_attributes": [],
                        })
                    # Real create plans supply schema/defaults. Only IDs and the
                    # state envelope are fabricated; no live state is read.
                    state = {
                        "version": 4, "terraform_version": "1.5.7", "serial": 1,
                        "lineage": "00000000-0000-4000-8000-000000000001", "outputs": {},
                        "resources": list(state_resources.values()),
                    }
                    state_name = f"{label}-synthetic-prior.tfstate"
                    (module / state_name).write_text(json.dumps(state))
                    if evidence:
                        (evidence / state_name).write_text(json.dumps(state, indent=2))
                    for address in POOLS:
                        with self.subTest(pool=POOLS[address], enable_force_new=force_new):
                            stage = f"{label}-{POOLS[address]}-upgrade"
                            case = {"pool": POOLS[address], "enable_force_new": force_new,
                                    "plan_stage": stage,
                                    "new_pool_flavor": created[address]["change"]["after"]["flavor_id"]}
                            summary["cases"].append(case)
                            upgraded = plan(stage, NEW_FLAVOR, state_name, target=address)
                            change = upgraded[address]["change"]
                            case.update(before_flavor=change["before"]["flavor_id"],
                                        after_flavor=change["after"]["flavor_id"],
                                        actions=change["actions"])
                            expected = PINNED_FLAVOR if POOLS[address] == "pinned-extra" else OLD_FLAVOR
                            self.assertEqual(change["before"]["flavor_id"], expected)
                            self.assertEqual(change["after"]["flavor_id"], expected)
                            self.assertNotIn("delete", change["actions"])
                            self.assertNotIn("create", change["actions"])
            if evidence:
                (evidence / "summary.json").write_text(json.dumps(summary, indent=2))
            print(json.dumps(summary, sort_keys=True), flush=True)


if __name__ == "__main__":
    unittest.main()
