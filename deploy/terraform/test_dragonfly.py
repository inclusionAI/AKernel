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
        r'(?ms)^variable "(?:install_dragonfly|dragonfly_\w+|storage_class|create_cluster|create_dragonfly_storage_class)" .*?^}',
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
                if provider == "aliyun":
                    pvc = seed["volumeClaimTemplates"][0]["spec"]
                    self.assertEqual(pvc["resources"]["requests"]["storage"], "500Gi")
                    self.assertEqual(pvc["storageClassName"], "alicloud-disk-essd-wffc")
                else:
                    self.assertNotIn("volumeClaimTemplates", seed)
                    paths = [v["hostPath"]["path"] for v in seed["template"]["spec"]["volumes"] if "hostPath" in v]
                    self.assertIn("/mnt/dragonfly-seed", paths)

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
