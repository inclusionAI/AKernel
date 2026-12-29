# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Render the local kind profile and its image update offline."""

import re
import shutil
import subprocess
import unittest

import manage

HERE = manage.HERE
CHART = HERE.parent / "akernel"
LOCAL = ("-f", str(HERE / "values.yaml"), "--set-string",
         "core.image.repository=example.org/akernel,core.image.tag=local,core.image.pullPolicy=Never")
PUBLIC = ("Service", "akernel-adx-public")
CONFIG = ("ConfigMap", "akernel-node-config")


def render(*options, chart=CHART):
    output = subprocess.check_output(
        ["helm", "template", "akernel", str(chart), "--namespace", "akernel", *options],
        text=True, stderr=subprocess.PIPE,
    )
    documents = {}
    for doc in output.split("\n---\n"):
        kind = re.search(r"^kind: (\S+)", doc, re.MULTILINE)
        name = re.search(r"^metadata:\n  name: (\S+)", doc, re.MULTILINE)
        if kind and name and kind[1] != "Secret":
            documents[kind[1], name[1]] = doc
    return documents


@unittest.skipUnless(shutil.which("helm"), "helm is required to render the chart")
class KindChartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.local = render(*LOCAL)
        cls.defaults = render("--set", "monitor.enabled=false")

    def test_local_node_ports_match_loopback_mappings(self):
        service = self.local[PUBLIC]
        self.assertIn("type: NodePort", service)
        self.assertEqual(sum(doc.count("nodePort:") for doc in self.local.values()), 2)
        cluster = (HERE / "cluster.yaml").read_text()
        for role, port, node_port, host in (("control", 443, 30443, "HTTPS_PORT"),
                                            ("data", 80, 30080, "HTTP_PORT")):
            self.assertRegex(service, rf"port: {port}\s+targetPort: {role}\s+nodePort: {node_port}\b")
            self.assertRegex(cluster, rf'containerPort: {node_port}\s+listenAddress: "127\.0\.0\.1"\s+'
                                      + re.escape("hostPort: ${" + host + "}"))

    def test_fixed_node_ports_are_opt_in(self):
        self.assertNotIn(PUBLIC, self.defaults)
        for service_type in ("ClusterIP", "LoadBalancer"):
            docs = render(*LOCAL, "--set", f"core.adx.ingressApi.publicService.type={service_type}")
            self.assertNotIn("nodePort:", docs[PUBLIC])
        # Reused values from an older release can omit the entire nodePorts map.
        docs = render("--is-upgrade", "--set", "adx.ingressApi.publicService.enabled=true",
                      "--set", "adx.ingressApi.publicService.type=NodePort",
                      "--set", "adx.ingressApi.publicService.nodePorts=null",
                      chart=CHART / "charts/core")
        self.assertIn("type: NodePort", docs[PUBLIC])
        self.assertNotIn("nodePort:", docs[PUBLIC])

    def test_image_update_rolls_adx_roles_without_replacing_ephemeral_redis(self):
        image = "localhost:5000/akernel/all-in-one:next"
        # Override old per-role policies retained by Helm during the upgrade.
        policies = ",".join(f"core.{role}.image.pullPolicy=IfNotPresent"
                            for role in ("coordinator", "adx.ingressApi", "node"))
        updated = render(*LOCAL, "--is-upgrade", "--set-string", policies,
                         "--set-string", manage.update_image_values(image))
        redis = ("StatefulSet", "akernel-adx-redis")
        self.assertIn("emptyDir: {}", self.local[redis])
        self.assertEqual(updated[redis], self.local[redis])
        self.assertIn("name: prepare-checkpoint-storage", updated["DaemonSet", "akernel-node"])
        self.assertIn("name: migrate-adx-state", updated["DaemonSet", "akernel-node"])
        self.assertIn("name: prepare-selective-egress", updated["DaemonSet", "akernel-node"])
        for kind, name, count in (("Deployment", "akernel-adx-coordinator", 1),
                                  ("Deployment", "akernel-adx-ingress-api", 1),
                                  ("DaemonSet", "akernel-node", 4)):
            with self.subTest(name=name):
                self.assertIn('image: "example.org/akernel:local"', self.local[kind, name])
                pod = updated[kind, name]
                images = re.findall(r"^ +image: (.+)$", pod, re.MULTILINE)
                self.assertEqual(images, [f'"{image}"'] * count)
                self.assertEqual(pod.count("imagePullPolicy: Never"), count)

    def test_local_storage_and_memory_policy(self):
        self.assertIn("ephemeral-storage: 1Gi", self.local["DaemonSet", "akernel-node"])
        self.assertRegex(self.local[CONFIG], r"""filestore_dir_size\s*=\s*['"]{2}""")
        self.assertRegex(self.local[CONFIG], r"""chunk_db_size\s*=\s*['"]2GiB['"]""")
        policy = r"\[plugin.resource.memory_limit\]\s+enabled = "
        self.assertRegex(self.defaults[CONFIG], policy + "true")
        self.assertRegex(self.local[CONFIG], policy + "false")
        settings = "core.node.config.sandboxd"
        pvm = render(*LOCAL, "--set", f"{settings}.firecrackerBackend=pvm",
                     "--set", f"{settings}.pvmMemoryLimitEnabled=true")
        self.assertRegex(pvm[CONFIG], policy + "true")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(*LOCAL, "--set-string", f"{settings}.memoryLimitEnabled=false")
        self.assertIn("memoryLimitEnabled must be a boolean", error.exception.stderr)


if __name__ == "__main__":
    unittest.main()
