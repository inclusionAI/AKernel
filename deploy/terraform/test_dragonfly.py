"""Render the cloud modules' real Dragonfly values with the pinned chart."""

import hashlib
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen

import yaml

from test_adx_contract import ROOT, evaluate_fixture

VERSION = "1.11.4"
SHA256 = "1c4b53c1667a867cc2f38ee2dca9ae230a0fc481b2d44424354b62803e29bb78"


def plan(provider, inputs, example=False):
    module = ROOT / provider
    main = (module / "main.tf").read_text()
    variables = (module / "variables.tf").read_text()
    blocks = re.findall(
        r'(?ms)^variable "(?:install_dragonfly|dragonfly_\w+|storage_class|create_storage_class|create_cluster|create_dragonfly_storage_class)" .*?^}',
        variables,
    )
    storage = re.findall(r"(?m)^  effective_(?:dragonfly_)?storage_class += .*$", main)
    values = re.search(r'(?ms)^  dragonfly_values = .*?^  }\) : ""', main).group()
    values = values.replace("${path.module}/../shared", str(ROOT / "shared"))
    release = main.split('resource "helm_release" "dragonfly" {', 1)[1].split("\n}", 1)[0]
    lifecycle = re.search(r"(?ms)^  lifecycle {.*?^  }", release).group()
    blocks.extend([
        "locals {\n" + "\n".join(storage + [values]) + "\n}",
        'resource "terraform_data" "check" {\n count = var.install_dragonfly ? 1 : 0\n' + lifecycle + '\n}',
        'output "values" { value = local.dragonfly_values }',
        'output "version" { value = var.dragonfly_chart_version }',
    ])
    if provider == "aliyun":
        resource = main.split('resource "null_resource" "create_dragonfly_storage_class" {', 1)[1]
        guard = re.search(r"(?ms)^  count = .*?^  lifecycle {.*?^  }", resource).group()
        blocks.append('resource "terraform_data" "storage_class" {\n' + guard + '\n}')
    files = {}
    if example:
        files["example.auto.tfvars"] = (module / "dragonfly-high-throughput.tfvars.example").read_text()
    return evaluate_fixture("\n".join(blocks), inputs, files)


class DragonflyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.chart = Path(directory.name) / "dragonfly.tgz"
        if os.environ.get("DRAGONFLY_CHART"):
            data = Path(os.environ["DRAGONFLY_CHART"]).read_bytes()
        else:
            url = ("https://github.com/dragonflyoss/helm-charts/releases/download/"
                   f"dragonfly-{VERSION}/dragonfly-{VERSION}.tgz")
            with urlopen(url, timeout=60) as response:
                data = response.read()
        if hashlib.sha256(data).hexdigest() != SHA256:
            raise ValueError("Unexpected Dragonfly chart checksum")
        cls.chart.write_bytes(data)

    def render(self, provider, inputs=None, example=False):
        if not example:
            inputs = {"install_dragonfly": True, **(inputs or {})}
        result, outputs = plan(provider, inputs or {}, example)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs["version"], VERSION)
        output = subprocess.check_output(
            ["helm", "template", "dragonfly", str(self.chart), "--namespace", "df-test", "-f", "-"],
            input=outputs["values"], text=True,
        )
        return {(doc["kind"], doc["metadata"]["name"]): doc
                for doc in yaml.safe_load_all(output) if doc}

    def test_shared_registry_manifest_cache(self):
        for provider in ("aliyun", "huaweicloud"):
            docs = self.render(provider, {"dragonfly_seed_tuning": {
                "manifest_cache_hosts": ["acr.example:5000"]}})
            data = docs["ConfigMap", "dragonfly-seed-client"]["data"]
            rules = yaml.safe_load(data["dfdaemon.yaml"])["proxy"]["rules"]

            def cached(url):
                return any(re.search(rule["regex"], url) for rule in rules)

            for host in ("acr.example:5000", "harbor.internal"):
                self.assertTrue(cached(f"https://{host}/v2/team/app/blobs/sha256:abc"))
                self.assertFalse(cached(f"https://{host}/v2/team/app/manifests/latest"))
            self.assertTrue(cached("https://acr.example:5000/v2/team/app/manifests/sha256:abc"))
            self.assertFalse(cached("http://harbor.internal/v2/team/app/manifests/sha256:abc"))
            self.assertFalse(cached("https://acrXexample:5000/v2/team/app/manifests/sha256:abc"))

    def test_optional_and_lightweight(self):
        for provider in ("aliyun", "huaweicloud"):
            with self.subTest(provider=provider):
                result, outputs = plan(provider, {})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(outputs["values"], "")
                docs = self.render(provider)
                self.assertEqual(set(docs), {
                    (kind, f"dragonfly-{component}") for kind in ("StatefulSet", "Service", "ConfigMap")
                    for component in ("scheduler", "seed-client")
                } | {("Service", f"dragonfly-{c}-metrics") for c in ("scheduler", "seed-client")})
                service = docs["Service", "dragonfly-seed-client"]["spec"]
                self.assertIn(4001, [p["port"] for p in service["ports"]])
                self.assertEqual(docs["Service", "dragonfly-scheduler"]["spec"]["clusterIP"], "None")
                data = docs["ConfigMap", "dragonfly-seed-client"]["data"]
                self.assertEqual(yaml.safe_load(data["dynconfig.yaml"])["scheduler"]["addr"],
                                 "dragonfly-scheduler.df-test.svc.cluster.local:8002")
                cfg = yaml.safe_load(data["dfdaemon.yaml"])
                for endpoint in ("download", "upload", "proxy"):
                    self.assertEqual(cfg[endpoint]["server"]["requestRateLimit"], 800)
                self.assertEqual(cfg["proxy"]["prefetchBandwidthLimit"], "600MB")
                self.assertTrue(cfg["proxy"]["prefetch"])
                self.assertEqual(cfg["proxy"]["rules"], [
                    {"regex": f"{name}/sha256.*", "schedulingPolicy": "auto"}
                    for name in ("blobs", "manifests")
                ])
                self.assertEqual(cfg["download"]["concurrentPieceCount"], 8)
                self.assertEqual(cfg["download"]["backToSourceConcurrentPieceCount"], 8)
                self.assertEqual(cfg["storage"]["writebackMode"], "async")
                self.assertTrue(cfg["storage"]["keep"])
                for key in ("readBufferSize", "writeBufferSize"):
                    self.assertEqual(cfg["storage"][key], 2 * 1024 * 1024)
                self.assertEqual(cfg["dynconfig"]["refreshInterval"], "10s")
                self.assertEqual(cfg["scheduler"]["announceInterval"], "10s")
                self.assertEqual(cfg["scheduler"]["scheduleTimeout"], "20m")
                self.assertEqual(cfg["gc"]["interval"], "180s")
                self.assertEqual(cfg["gc"]["policy"]["diskHighThresholdPercent"], 80)
                self.assertEqual(cfg["gc"]["policy"]["diskLowThresholdPercent"], 72)
                self.assertEqual(cfg["gc"]["policy"]["taskTTL"], "720h")
                for component, replicas in (("scheduler", 1), ("seed-client", 3)):
                    spec = docs["StatefulSet", f"dragonfly-{component}"]["spec"]
                    self.assertEqual(spec["replicas"], replicas)
                    pod = spec["template"]["spec"]
                    rules = pod["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
                    self.assertEqual(rules[0]["topologyKey"], "kubernetes.io/hostname")
                    self.assertEqual(rules[0]["labelSelector"]["matchLabels"], spec["selector"]["matchLabels"])
                    self.assertEqual(pod["containers"][0]["resources"]["limits"]["cpu"], "2")
                seed = docs["StatefulSet", "dragonfly-seed-client"]["spec"]
                pvc = seed["volumeClaimTemplates"][0]["spec"]
                self.assertEqual(pvc["resources"]["requests"]["storage"], "500Gi")
                expected = "alicloud-disk-essd-wffc" if provider == "aliyun" else "csi-disk"
                self.assertEqual(pvc["storageClassName"], expected)

    def test_cce_local_cache_requires_mounted_directory(self):
        docs = self.render("huaweicloud", {"dragonfly_seed_node_pool": {
            "mount_local_nvme": True, "local_nvme_mount_path": "/data/dragonfly",
        }})
        seed = docs["StatefulSet", "dragonfly-seed-client"]["spec"]
        self.assertNotIn("volumeClaimTemplates", seed)
        volumes = seed["template"]["spec"]["volumes"]
        cache = next(v["hostPath"] for v in volumes if v["name"] == "storage")
        self.assertEqual(cache, {"path": "/data/dragonfly/cache", "type": "Directory"})

    def test_workers_exclude_dedicated_pools(self):
        for provider in ("aliyun", "huaweicloud"):
            module = ROOT / provider
            core = (module / "values-akernel.yaml.tmpl").read_text()
            affinity = core.split("node:\n", 1)[1].split("  image:\n", 1)[0]
            mapping = re.search(r"(?m)^    dragonfly_pools += .*", (module / "main.tf").read_text()).group()
            for key, seed, server in (("node-role", "dragonfly-seed", "dragonfly-server"),
                                      ("workload", "seed", "scheduler")):
                fixture = """
variable "dragonfly_seed_node_pool" {}
variable "dragonfly_server_node_pool" {}
output "node" {
  value = templatefile("affinity.tmpl", {
    node_image_pull_auto = false
    install_dragonfly = true
""" + mapping + "\n  })\n}"
                inputs = {f"dragonfly_{role}_node_pool": {"node_label_key": key, "node_label_value": value}
                          for role, value in (("seed", seed), ("server", server))}
                result, outputs = evaluate_fixture(fixture, inputs, {"affinity.tmpl": affinity})
                self.assertEqual(result.returncode, 0, result.stderr)
                node = yaml.safe_load(outputs["node"])["affinity"]["nodeAffinity"]
                terms = node["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
                self.assertEqual(terms, [{"matchExpressions": [
                    {"key": key, "operator": "NotIn", "values": [value]} for value in (seed, server)
                ]}])

    def test_mirror_and_tuning(self):
        for provider, prefix in (("aliyun", "dragonfly-"), ("huaweicloud", "dragonflyoss/")):
            docs = self.render(provider, {
                "dragonfly_image_registry": "registry.example.org/team",
                "dragonfly_scheduler_image_tag": "s1",
                "dragonfly_seed_client_image_tag": "c1",
                "dragonfly_seed_tuning": {"request_rate_limit": 400, "prefetch_bandwidth_limit": "200MB"},
            })
            for name, image in (("scheduler", "scheduler:s1"), ("seed-client", "client:c1")):
                pod = docs["StatefulSet", "dragonfly-" + name]["spec"]["template"]["spec"]
                self.assertEqual(pod["containers"][0]["image"], "registry.example.org/team/" + prefix + image)
            seed = docs["StatefulSet", "dragonfly-seed-client"]["spec"]["template"]["spec"]
            self.assertEqual(seed["initContainers"][0]["image"], "registry.example.org/team/busybox:1.37.0-musl")
            cfg = yaml.safe_load(docs["ConfigMap", "dragonfly-seed-client"]["data"]["dfdaemon.yaml"])
            self.assertEqual(cfg["proxy"]["server"]["requestRateLimit"], 400)
            self.assertEqual(cfg["proxy"]["prefetchBandwidthLimit"], "200MB")

    def test_high_throughput_example(self):
        docs = self.render("aliyun", example=True)
        for name, count in (("scheduler", 3), ("seed-client", 5)):
            spec = docs["StatefulSet", "dragonfly-" + name]["spec"]
            self.assertEqual(spec["replicas"], count)
            self.assertNotIn("cpu", spec["template"]["spec"]["containers"][0]["resources"]["limits"])
        pvc = docs["StatefulSet", "dragonfly-seed-client"]["spec"]["volumeClaimTemplates"][0]["spec"]
        self.assertEqual(pvc["resources"]["requests"]["storage"], "10Ti")
        self.assertEqual(pvc["storageClassName"], "dragonfly-essd-pl3-wffc")

    def assert_rejected(self, provider, inputs, message):
        with self.subTest(provider=provider, inputs=inputs):
            result, _ = plan(provider, {"install_dragonfly": True, **inputs})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message, result.stderr)

    def test_lightweight_prerequisites(self):
        for provider in ("aliyun", "huaweicloud"):
            self.assert_rejected(provider, {"dragonfly_chart_version": "1.6.21"}, "tested chart")
            for tag in ("v2.4.3", "v2.5.0", "2.5.0"):
                self.assert_rejected(provider, {"dragonfly_scheduler_image_tag": tag}, "require Manager")
            for tag in ("v1.3.0", "v1.4.1"):
                self.assert_rejected(provider, {"dragonfly_seed_client_image_tag": tag}, "require Manager")
            self.render(provider, {"dragonfly_scheduler_image_tag": "v2.5.1",
                                   "dragonfly_seed_client_image_tag": "v1.5.0"})
            for value in (0, 0.5):
                self.assert_rejected(provider, {"dragonfly_seed_node_pool": {"size": value}}, "positive integers")
                self.assert_rejected(provider, {"dragonfly_scheduler_resources": {"replicas": value}}, "positive integers")
            for rate in ("", "0MB", "9B", "fast", "2Mb/s"):
                self.assert_rejected(provider, {"dragonfly_seed_tuning": {"prefetch_bandwidth_limit": rate}},
                                     "at least 10 bytes")

    def test_ack_capacity(self):
        self.assert_rejected("aliyun", {"dragonfly_seed_node_pool": {
            "auto_scaling_enabled": True, "size": 5, "max_size": 3,
        }}, "max_size")
        pl3 = {"create_dragonfly_storage_class": True, "dragonfly_storage_class_pl": "PL3"}
        self.assert_rejected("aliyun", pl3, "distinct dragonfly_storage_class")
        self.assert_rejected("aliyun", {**pl3, "dragonfly_storage_class": "alicloud-disk-essd-wffc"},
                             "distinct dragonfly_storage_class")
        pl3["dragonfly_storage_class"] = "alicloud-disk-essd-pl3-wffc"
        for size in ("500Gi", "1260Gi", "1Ti"):
            self.assert_rejected("aliyun", {**pl3, "dragonfly_seed_client_pvc_size": size}, "1261 GiB")
        self.render("aliyun", {**pl3, "dragonfly_seed_client_pvc_size": "1261Gi"})

    def test_invalid_rate(self):
        for provider in ("aliyun", "huaweicloud"):
            result, _ = plan(provider, {"dragonfly_seed_tuning": {"request_rate_limit": 0}})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("positive integer", result.stderr)

    def test_insufficient_scheduler_nodes(self):
        for provider in ("aliyun", "huaweicloud"):
            result, _ = plan(provider, {"install_dragonfly": True, "dragonfly_scheduler_resources": {"replicas": 2}})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("separate server node", result.stderr)


if __name__ == "__main__":
    unittest.main()
