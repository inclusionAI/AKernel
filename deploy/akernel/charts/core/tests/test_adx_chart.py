#!/usr/bin/env python3

"""Rendered-contract tests for the default ADX Kubernetes deployment."""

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

CHART = Path(__file__).resolve().parents[1]


def render(*settings: str, values: dict | None = None, umbrella: bool = False) -> tuple[list[dict], str]:
    result = subprocess.run(
        [
            "helm",
            "template",
            "akernel",
            str(CHART.parents[1] if umbrella else CHART),
            "--namespace",
            "akernel-system",
            "--set",
            ("core." if umbrella else "") + "adx.tls.existingSecret=adx-test-tls",
            "-f", "-",
            *[argument for value in settings for argument in ("--set", value)],
        ],
        input=yaml.safe_dump(values or {}),
        check=True,
        capture_output=True,
        text=True,
    )
    return [item for item in yaml.safe_load_all(result.stdout) if item], result.stdout


class AdxChartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.resources, cls.rendered = render()

    def resource(self, kind: str, name: str) -> dict:
        for resource in self.resources:
            if resource.get("kind") == kind and resource["metadata"]["name"] == name:
                return resource
        self.fail(f"missing {kind}/{name}")

    def test_ascend_worker_placement_configuration_and_mounts_are_opt_in(self):
        default = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        self.assertNotIn("akernel.io/ascend", default.get("nodeSelector", {}))
        self.assertFalse(any(v["name"].startswith("ascend-") for v in default["volumes"]))
        raw = self.resource("ConfigMap", "akernel-node-config")["data"]["sandboxd_config.toml"]
        self.assertNotIn("xpu", tomllib.loads(raw)["plugin"])

        resources, _ = render(
            "node.config.sandboxd.enableRunc=true",
            "node.config.sandboxd.enableAscend=true",
            "node.nodeSelector.pool=dedicated",
        )
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {
            "akernel.io/ascend": "true", "pool": "dedicated",
            "kubernetes.io/arch": "amd64", "kubernetes.io/os": "linux",
        })
        self.assertIn("prepare-runc-filesystems", [c["name"] for c in pod["initContainers"]])
        preparer = next(c for c in pod["initContainers"] if c["name"] == "prepare-runc-filesystems")
        self.assertIn("AKERNEL_ENABLE_ASCEND=true", preparer["command"][-1])
        paths = {
            "/usr/local/Ascend/driver": "Directory",
            "/usr/local/dcmi": "Directory", "/usr/local/bin/npu-smi": "File",
        }
        volumes = {v["name"]: v["hostPath"] for v in pod["volumes"]
                   if v["name"].startswith("ascend-")}
        mounts = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] in volumes]
        self.assertEqual({v["path"]: v["type"] for v in volumes.values()}, paths)
        self.assertEqual(len(mounts), len(paths))
        for mount in mounts:
            self.assertTrue(mount["readOnly"])
            self.assertEqual(mount["mountPath"], volumes[mount["name"]]["path"])
        node_config = next(r for r in resources if r["metadata"]["name"] == "akernel-node-config")
        plugin = tomllib.loads(node_config["data"]["sandboxd_config.toml"])["plugin"]
        self.assertEqual(plugin["xpu"]["ascend"], {
            "enabled": True, "adapter": "/usr/local/libexec/akernel/ascend-oci-adapter",
            "mount_profile": "/etc/akernel/ascend/mounts.json",
        })
        self.assertEqual(plugin["node_resource"]["sock_path"], "/var/run/resource.sock")
        self.assertNotIn("ascend-queue-schedule", volumes)
        queued, _ = render("node.config.sandboxd.enableRunc=true",
                           "node.config.sandboxd.enableAscend=true",
                           "node.config.sandboxd.mountAscendQueueSchedule=true")
        pod = next(r for r in queued if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        volume = next(v for v in pod["volumes"] if v["name"] == "ascend-queue-schedule")
        self.assertEqual(volume["hostPath"], {"path": "/var/queue_schedule", "type": "Directory"})
        mount = next(m for m in pod["containers"][0]["volumeMounts"] if m["name"] == volume["name"])
        self.assertEqual(mount["mountPath"], "/var/queue_schedule")
        self.assertTrue(mount["readOnly"])


    def test_invalid_ascend_settings_fail_render(self):
        enabled = "node.config.sandboxd.enableAscend=true"
        runc = "node.config.sandboxd.enableRunc=true"
        for settings, message in (
            ((enabled,), "requires enableRunc=true"),
            (("node.config.sandboxd.mountAscendQueueSchedule=true",), "requires enableAscend=true"),
            ((enabled, runc, r"node.nodeSelector.kubernetes\.io/arch=arm64"),
             "requires worker nodeSelector kubernetes.io/arch=amd64"),
        ):
            with self.subTest(settings=settings), self.assertRaises(subprocess.CalledProcessError) as error:
                render(*settings)
            self.assertIn(message, error.exception.stderr)

    def test_runc_filesystem_preparation_is_opt_in(self) -> None:
        default = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        self.assertNotIn("prepare-runc-filesystems", [c["name"] for c in default["initContainers"]])
        self.assertNotIn("runc-host-modules", [v["name"] for v in default["volumes"]])
        resources, _ = render("node.config.sandboxd.enableRunc=true",
                              "node.image.repository=registry.example.com/runc",
                              "node.image.tag=qualified",
                              "node.image.pullPolicy=Always")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        prepare = pod["initContainers"][0]
        self.assertEqual(prepare["name"], "prepare-runc-filesystems")
        self.assertEqual(prepare["image"], pod["containers"][0]["image"])
        self.assertEqual(prepare["imagePullPolicy"], "Always")
        self.assertEqual(prepare["imagePullPolicy"], pod["containers"][0]["imagePullPolicy"])
        self.assertEqual(prepare["securityContext"], {"privileged": True, "runAsUser": 0, "readOnlyRootFilesystem": True})
        self.assertEqual(prepare["volumeMounts"], [{"name": "runc-host-modules", "mountPath": "/host/lib", "readOnly": True}])
        volume = next(v for v in pod["volumes"] if v["name"] == "runc-host-modules")
        self.assertEqual(volume["hostPath"], {"path": "/lib", "type": "Directory"})

    def test_runc_volume_prerequisite_allows_missing_module_directory(self) -> None:
        resources, _ = render("node.config.sandboxd.enableRunc=true")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        volume = next(v for v in pod["volumes"] if v["name"] == "runc-host-modules")
        source = volume["hostPath"]
        self.assertEqual(source["type"], "Directory")
        with tempfile.TemporaryDirectory() as directory:
            host = Path(directory)
            (host / "lib").mkdir()
            # Model the rendered Directory prerequisite before any init command.
            def directory_available(host_path: dict) -> bool:
                self.assertEqual(host_path["type"], "Directory")
                return (host / host_path["path"].lstrip("/")).is_dir()

            self.assertTrue(directory_available(source))
            # The previous /lib/modules Directory prerequisite rejects this host.
            self.assertFalse(directory_available({"path": "/lib/modules", "type": "Directory"}))

    def test_runc_filesystem_preparation_loads_only_missing_and_fails_closed(self) -> None:
        resources, _ = render("node.config.sandboxd.enableRunc=true")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        script = pod["initContainers"][0]["command"][-1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            filesystems, calls = root / "filesystems", root / "calls"
            modprobe = root / "modprobe"
            (root / "grep").symlink_to(shutil.which("grep"))
            uname = root / "uname"
            uname.write_text('#!/bin/sh\nprintf "test-kernel\\n"\n')
            uname.chmod(0o755)
            for index, (registered, mode, module_tree, expected_calls, success) in enumerate((
                ("nodev\toverlay\nerofs\n", "missing-command", False, [], True),
                ("nodev\toverlay\n", "load", True, ["-d /host erofs"], True),
                ("", "load", True, ["-d /host overlay", "-d /host erofs"], True),
                ("overlay-extra\nerofs-extra\n", "load", True, ["-d /host overlay", "-d /host erofs"], True),
                ("nodev\toverlay\n", "fail", True, ["-d /host erofs"], False),
                ("nodev\toverlay\n", "noop", True, ["-d /host erofs"], False),
                ("nodev\toverlay\n", "load", False, [], False),
                ("nodev\toverlay\n", "missing-command", True, [], False),
            )):
                with self.subTest(registered=registered, mode=mode, module_tree=module_tree):
                    if modprobe.exists():
                        modprobe.unlink()
                    if mode != "missing-command":
                        modprobe.write_text('#!/bin/sh\nprintf "%s %s %s\\n" "$1" "$2" "$3" >> "$CALLS"\n'
                                            '[ "$#" -eq 3 ] && [ "$1" = -d ] && [ "$2" = /host ] || exit 24\n'
                                            'case "$MODE" in fail) exit 23;; noop) exit 0;; esac\n'
                                            'printf "%s\\n" "$3" >> "$FILESYSTEMS"\n')
                        modprobe.chmod(0o755)
                    module_root = root / str(index) / "lib/modules"
                    if module_tree:
                        (module_root / "test-kernel").mkdir(parents=True)
                    filesystems.write_text(registered)
                    calls.write_text("")
                    env = dict(os.environ, PATH=str(root),
                               CALLS=str(calls), FILESYSTEMS=str(filesystems), MODE=mode)
                    command = script.replace("/proc/filesystems", str(filesystems))
                    command = command.replace("/host/lib/modules", str(module_root))
                    result = subprocess.run(["/bin/sh", "-ec", command],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, success, result.stderr)
                    self.assertEqual(calls.read_text().splitlines(), expected_calls)
                    if mode == "noop":
                        self.assertIn("runc requires host filesystem erofs", result.stderr)
                        self.assertIn("module load did not register it", result.stderr)
                    if not success:
                        self.assertIn("erofs", result.stderr)
                        self.assertIn("test-kernel", result.stderr)
                    if not success and not module_tree:
                        self.assertIn("missing module directory", result.stderr)
                    if not success and mode in ("fail", "missing-command"):
                        self.assertIn("failed to load host filesystem erofs", result.stderr)

    def test_direct_ingress_has_no_external_proxy_resources(self) -> None:
        names = {item["metadata"]["name"] for item in self.resources}
        self.assertFalse(any("traefik" in name for name in names))
        self.assertFalse((CHART / "templates" / "traefik").exists())

    def test_supervisor_retries_without_a_restart_budget(self) -> None:
        configs = self.resource("ConfigMap", "akernel-adx-config")["data"]
        for name in ("coordinator.yaml", "ingress-api.yaml", "node.yaml"):
            with self.subTest(config=name):
                deployment = yaml.safe_load(configs[name])
                self.assertNotIn("restart_limit", deployment)
                self.assertEqual(deployment["restart_delay_ms"], 1000)

    def test_pod_shutdown_drains_before_container_stop(self) -> None:
        node = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        self.assertGreaterEqual(node["terminationGracePeriodSeconds"], 150)
        container = next(c for c in node["containers"] if c["name"] == "akernel-node")
        self.assertEqual(container["lifecycle"]["preStop"]["exec"]["command"],
                         ["systemctl", "stop", "adx.service"])
        for name, config, budget in (("coordinator", "coordinator", 120),
                                      ("ingress-api", "ingress-api", 210)):
            pod = self.resource("Deployment", "akernel-adx-" + name)["spec"]["template"]["spec"]
            self.assertGreaterEqual(pod["terminationGracePeriodSeconds"], budget)
            container = next(c for c in pod["containers"] if c["name"] == name)
            self.assertEqual(container["lifecycle"]["preStop"]["exec"]["command"],
                             ["/opt/adx/current/bin/adxctl", "--config", f"/etc/akernel/adx-{config}.yaml", "stop"])

    def test_uses_current_adx_role_names(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        self.assertIn("coordinator.yaml", config)
        self.assertIn("ingress-api.yaml", config)
        self.assertIn("role: coordinator", config["coordinator.yaml"])
        self.assertIn("role: apiserver", config["ingress-api.yaml"])
        self.assertIn("role: ingress", config["ingress-api.yaml"])
        self.assertIn("role: adxlet", config["node.yaml"])
        self.assertIn("ADX_EXECD_CONTROL_SOCKET_PATH", config["node.yaml"])
        self.assertIn("ADX_DATA_PLANE_RELAY_BIND", config["node.yaml"])

        self.assertIn("ADX_DATA_PLANE_ALLOWED_INGRESS_CIDRS", config["node.yaml"])
        self.assertIn("/__adx/usr/local/bin/adx-execd", config["node.yaml"])
        self.assertNotIn("role: master", self.rendered)
        self.assertNotIn("role: node-manager", self.rendered)
        self.assertNotIn("role: api-server", self.rendered)
        self.assertNotIn("role: edge", self.rendered)

    def test_collectors_receive_term_instead_of_the_image_systemd_signal(self) -> None:
        rendered = subprocess.check_output([
            "helm", "template", "akernel", str(CHART),
            "--set", "adx.tls.existingSecret=adx-test-tls",
            "--set", "monitoring.prometheusEndpoint=http://prometheus:9090/api/v1/write",
        ], text=True)
        pods = [r["spec"]["template"]["spec"] for r in yaml.safe_load_all(rendered)
                if r and r["kind"] == "Deployment"
                and r["metadata"]["name"] in ("akernel-adx-coordinator", "akernel-adx-ingress-api")]
        self.assertEqual(len(pods), 2)
        for pod in pods:
            collector = next(c for c in pod["containers"] if c["name"] == "otel-collector")
            self.assertEqual(collector["command"], ["/usr/local/bin/otelcol-contrib"])
            self.assertEqual(collector["lifecycle"]["preStop"]["exec"]["command"],
                             ["/bin/sh", "-c", "kill -TERM 1"])

    def test_port_host_domain_is_only_sent_to_ingress_when_configured(self) -> None:
        default_config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        self.assertNotIn(
            "ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN",
            default_config["ingress-api.yaml"],
        )
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "adx.ingressApi.portHostDomain=sandbox.example.test",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        config = next(
            item["data"]
            for item in yaml.safe_load_all(result.stdout)
            if item
            and item.get("kind") == "ConfigMap"
            and item["metadata"]["name"] == "akernel-adx-config"
        )
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        ingress = next(
            service
            for service in ingress_api["services"]
            if service["role"] == "ingress"
        )
        self.assertEqual(
            ingress["env"]["ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN"],
            "sandbox.example.test",
        )
        self.assertNotIn("ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN", config["node.yaml"])

    def test_ingress_routes_scheduler_administration_to_api_server(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        ingress = next(
            service
            for service in ingress_api["services"]
            if service["role"] == "ingress"
        )
        routes = ingress["env"]["ADX_DATA_PLANE_INGRESS_CONTROL_PLANE_ROUTES"]
        self.assertIn("prefix:/global-scheduler", routes.split(","))

    def test_api_server_prefers_node_local_create(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        api_server = next(
            service
            for service in ingress_api["services"]
            if service["role"] == "apiserver"
        )
        self.assertEqual(api_server["config"]["create_mode"], "local_first")

    def test_default_replaces_legacy_control_plane(self) -> None:
        self.resource("StatefulSet", "akernel-adx-redis")
        self.resource("Deployment", "akernel-adx-coordinator")
        self.resource("Service", "akernel-adx-coordinator")
        self.resource("Deployment", "akernel-adx-ingress-api")
        self.resource("Service", "akernel-adx-ingress-api")
        self.resource("DaemonSet", "akernel-node")
        names = {item["metadata"]["name"] for item in self.resources}
        self.assertNotIn("akernel-master", names)
        self.assertNotIn("akernel-frontend", names)
        self.assertNotIn("akernel-etcd", names)

    def test_coordinator_and_ingress_api_preserve_control_image_override(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "coordinator.image.repository=example.test/control,"
                "coordinator.image.tag=release",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        resources = [item for item in yaml.safe_load_all(result.stdout) if item]
        for name in ("akernel-adx-coordinator", "akernel-adx-ingress-api"):
            deployment = next(
                item
                for item in resources
                if item["kind"] == "Deployment" and item["metadata"]["name"] == name
            )
            image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
            self.assertEqual(image, "example.test/control:release")

    def test_coordinator_and_ingress_api_have_independent_adxctl_parents(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        coordinator = yaml.safe_load(config["coordinator.yaml"])
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        self.assertEqual(
            [item["role"] for item in coordinator["services"]], ["coordinator"]
        )
        self.assertEqual(
            [item["role"] for item in ingress_api["services"]], ["apiserver", "ingress"]
        )
        expected = {
            "akernel-adx-coordinator": "/etc/akernel/adx-coordinator.yaml",
            "akernel-adx-ingress-api": "/etc/akernel/adx-ingress-api.yaml",
        }
        for name, path in expected.items():
            container = self.resource("Deployment", name)["spec"]["template"]["spec"]
            container = container["containers"][0]
            self.assertEqual(container["command"], ["/opt/adx/current/bin/adxctl"])
            self.assertEqual(container["args"], ["--config", path, "run"])

    def test_node_migrates_only_retired_adx_supervisor_state(self) -> None:
        pod = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        migration = next(
            item
            for item in pod["initContainers"]
            if item["name"] == "migrate-adx-state"
        )
        command = migration["command"][2]
        self.assertIn("/home/akernel/adx/run/control", command)
        self.assertIn("/home/akernel/adx/run/config-[0-9]*", command)
        self.assertNotIn("/home/akernel/adx/checkpoints", command)
        self.assertNotIn("/home/akernel/adx/degraded", command)
        self.assertEqual(
            migration["volumeMounts"],
            [{"mountPath": "/home/akernel", "name": "home-disk"}],
        )

    def test_node_collector_reads_only_the_node_supervisor_logs(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "monitoring.lokiEndpoint=loki:3100",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        resources = [item for item in yaml.safe_load_all(result.stdout) if item]
        config = next(
            item
            for item in resources
            if item["kind"] == "ConfigMap"
            and item["metadata"]["name"] == "akernel-otel-collector-config"
        )
        collector = config["data"]["otel_config.yaml"]
        self.assertIn("/home/akernel/adx/run/node/logs/*.log", collector)
        self.assertNotIn("/home/akernel/adx/run/control", collector)
        self.assertNotIn("/home/akernel/adx/run/logs/*.log", collector)

    def test_retired_templates_are_removed(self) -> None:
        for directory in ("etcd", "frontend", "master", "traefik"):
            self.assertFalse((CHART / "templates" / directory).exists())
        self.assertNotIn("ETCD_ADDRESS", self.rendered)
        self.assertNotIn("YR_IMAGE_PROCESS_CONFIG", self.rendered)

    def test_internal_rpc_uses_network_identity_without_node_certificates(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        self.assertNotIn("node-pool:", config["coordinator.yaml"])
        self.assertIn("mode: network", config["coordinator.yaml"])
        self.assertIn("internal_security: network", config["ingress-api.yaml"])
        self.assertIn("mode: network", config["node.yaml"])
        self.assertNotIn(
            ".der",
            config["coordinator.yaml"]
            + config["ingress-api.yaml"]
            + config["node.yaml"],
        )
        self.assertIn(
            "state_dir: /home/akernel/adx/run/coordinator", config["coordinator.yaml"]
        )
        self.assertIn(
            "state_dir: /home/akernel/adx/run/ingress-api", config["ingress-api.yaml"]
        )
        self.assertIn("state_dir: /home/akernel/adx/run/node", config["node.yaml"])
        self.assertIn("node_id: ${NODE_NAME}", config["node.yaml"])
        self.assertIn("advertised_address: ${INSTANCE_IP}:19001", config["node.yaml"])
        daemonset = self.resource("DaemonSet", "akernel-node")
        container = daemonset["spec"]["template"]["spec"]["containers"][0]
        env = {item["name"]: item.get("value") for item in container["env"]}
        self.assertNotIn("AKERNEL_CONTROL_PLANE", env)
        self.assertEqual(env["AKERNEL_ADX_CONFIG"], "/etc/akernel/adx-node.yaml")

        volumes = {
            item["name"]: item
            for item in daemonset["spec"]["template"]["spec"]["volumes"]
        }
        self.assertNotIn("adx-credentials", volumes)
        coordinator = self.resource("Deployment", "akernel-adx-coordinator")
        coordinator_secret = next(
            v["secret"]
            for v in coordinator["spec"]["template"]["spec"]["volumes"]
            if v["name"] == "credentials"
        )
        self.assertEqual({i["key"] for i in coordinator_secret["items"]}, {"admin-key"})
        ingress_api = self.resource("Deployment", "akernel-adx-ingress-api")
        ingress_secret = next(
            v["secret"]
            for v in ingress_api["spec"]["template"]["spec"]["volumes"]
            if v["name"] == "credentials"
        )
        self.assertEqual(
            {i["key"] for i in ingress_secret["items"]}, {"public.pem", "public.key"}
        )

    def test_ingress_api_keeps_control_and_data_ports_separate(self) -> None:
        service = self.resource("Service", "akernel-adx-ingress-api")
        ports = {port["name"]: port["port"] for port in service["spec"]["ports"]}
        self.assertEqual(ports["control"], 8443)
        self.assertEqual(ports["data"], 8080)

    def test_public_ingress_service_is_opt_in(self) -> None:
        names = {
            item["metadata"]["name"]
            for item in self.resources
            if item.get("kind") == "Service"
        }
        self.assertNotIn("akernel-adx-public", names)

    def test_public_ingress_service_exposes_standard_sdk_ports(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--namespace",
                "akernel-system",
                "--set",
                "adx.ingressApi.publicService.enabled=true",
                "--set",
                "adx.ingressApi.publicService.type=LoadBalancer",
                "--set-string",
                "adx.ingressApi.publicService.annotations.example\\.com/exposure=trial",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        service = next(
            item
            for item in yaml.safe_load_all(result.stdout)
            if item
            and item.get("kind") == "Service"
            and item["metadata"]["name"] == "akernel-adx-public"
        )
        self.assertEqual(service["spec"]["type"], "LoadBalancer")
        self.assertEqual(
            service["metadata"]["annotations"]["example.com/exposure"],
            "trial",
        )
        self.assertEqual(
            service["spec"]["selector"], {"app": "akernel-adx-ingress-api"}
        )
        ports = {port["name"]: port for port in service["spec"]["ports"]}
        self.assertEqual(ports["control"]["port"], 443)
        self.assertEqual(ports["control"]["targetPort"], "control")
        self.assertEqual(ports["data"]["port"], 80)
        self.assertEqual(ports["data"]["targetPort"], "data")

    def test_public_ingress_accepts_custom_ports_and_rejects_conflicts(self) -> None:
        arguments = [
            "helm",
            "template",
            "akernel",
            str(CHART),
            "--set",
            "adx.ingressApi.publicService.enabled=true",
            "--set",
            "adx.ingressApi.publicService.controlPort=9443",
            "--set",
            "adx.ingressApi.publicService.dataPort=9080",
        ]
        result = subprocess.run(arguments, check=True, capture_output=True, text=True)
        service = next(
            item
            for item in yaml.safe_load_all(result.stdout)
            if item
            and item["kind"] == "Service"
            and item["metadata"]["name"] == "akernel-adx-public"
        )
        ports = {p["name"]: p["port"] for p in service["spec"]["ports"]}
        self.assertEqual(ports, {"control": 9443, "data": 9080})
        for port in ("9443", "0", "65536", "9080.5"):
            with self.subTest(data_port=port):
                invalid = subprocess.run(
                    arguments
                    + ["--set", f"adx.ingressApi.publicService.dataPort={port}"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(invalid.returncode, 0)
                self.assertIn("distinct ports", invalid.stderr)

    def test_public_service_handles_private_and_nodeport_exposure(self) -> None:
        for service_type in ("ClusterIP", "NodePort"):
            with self.subTest(service_type=service_type):
                result = subprocess.run(
                    [
                        "helm",
                        "template",
                        "akernel",
                        str(CHART),
                        "--set",
                        "adx.ingressApi.publicService.enabled=true",
                        "--set",
                        f"adx.ingressApi.publicService.type={service_type}",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                service = next(
                    item
                    for item in yaml.safe_load_all(result.stdout)
                    if item
                    and item["kind"] == "Service"
                    and item["metadata"]["name"] == "akernel-adx-public"
                )
                self.assertEqual(service["spec"]["type"], service_type)
                self.assertEqual(
                    "externalTrafficPolicy" in service["spec"],
                    service_type == "NodePort",
                )

    def test_redis_is_single_member_aof_with_persistent_storage(self) -> None:
        redis = self.resource("StatefulSet", "akernel-adx-redis")
        self.assertEqual(redis["spec"]["replicas"], 1)
        container = redis["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("--appendonly", container["args"])
        self.assertIn("everysec", container["args"])
        claims = redis["spec"]["volumeClaimTemplates"]
        self.assertEqual(claims[0]["metadata"]["name"], "data")

    def test_managed_redis_accepts_only_control_and_node_pods(self) -> None:
        redis = self.resource("StatefulSet", "akernel-adx-redis")
        args = redis["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("--protected-mode", args)
        self.assertEqual(args[args.index("--protected-mode") + 1], "no")
        policy = self.resource("NetworkPolicy", "akernel-adx-redis")
        self.assertEqual(
            policy["spec"]["podSelector"]["matchLabels"], {"app": "akernel-adx-redis"}
        )
        rule = policy["spec"]["ingress"][0]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 6379}])
        self.assertEqual(
            rule["from"],
            [
                {
                    "podSelector": {
                        "matchExpressions": [
                            {
                                "key": "app",
                                "operator": "In",
                                "values": [
                                    "akernel-adx-coordinator",
                                    "akernel-adx-ingress-api",
                                    "node",
                                ],
                            }
                        ]
                    }
                }
            ],
        )

    def test_managed_redis_requires_a_separate_secret(self) -> None:
        import base64

        secret = self.resource("Secret", "akernel-adx-redis-auth")
        password = base64.b64decode(secret["data"]["password"]).decode()
        self.assertRegex(password, r"^[A-Za-z0-9]{64}$")
        redis = self.resource("StatefulSet", "akernel-adx-redis")["spec"]["template"][
            "spec"
        ]["containers"][0]
        self.assertIn("--requirepass", " ".join(redis["command"]))
        self.assertEqual(
            redis["env"][0]["valueFrom"]["secretKeyRef"],
            {"name": "akernel-adx-redis-auth", "key": "password"},
        )
        for kind, name in (
            ("Deployment", "akernel-adx-coordinator"),
            ("Deployment", "akernel-adx-ingress-api"),
            ("DaemonSet", "akernel-node"),
        ):
            env = self.resource(kind, name)["spec"]["template"]["spec"]["containers"][
                0
            ]["env"]
            auth = next(
                i for i, item in enumerate(env) if item["name"] == "ADX_REDIS_PASSWORD"
            )
            url = next(
                i for i, item in enumerate(env) if item["name"] == "ADX_REDIS_URL"
            )
            self.assertLess(auth, url)
            self.assertEqual(
                env[auth]["valueFrom"]["secretKeyRef"],
                {"name": "akernel-adx-redis-auth", "key": "password"},
            )
            self.assertIn(":$(ADX_REDIS_PASSWORD)@", env[url]["value"])

    def test_coordinator_and_ingress_api_have_independent_probes(self) -> None:
        coordinator = self.resource("Deployment", "akernel-adx-coordinator")
        container = coordinator["spec"]["template"]["spec"]["containers"][0]
        for probe in ("readinessProbe", "livenessProbe"):
            command = " ".join(container[probe]["exec"]["command"])
            self.assertIn("/dev/tcp/127.0.0.1/19000", command)
            self.assertNotIn("18080", command)
        ingress_api = self.resource("Deployment", "akernel-adx-ingress-api")
        container = ingress_api["spec"]["template"]["spec"]["containers"][0]
        for probe in ("readinessProbe", "livenessProbe"):
            self.assertEqual(
                container[probe]["httpGet"], {"path": "/healthz", "port": "health"}
            )

    def test_control_generated_state_is_reset_on_container_restart(self) -> None:
        for name in ("akernel-adx-coordinator", "akernel-adx-ingress-api"):
            pod = self.resource("Deployment", name)["spec"]["template"]["spec"]
            mounts = pod["containers"][0]["volumeMounts"]
            self.assertNotIn("/home/akernel", [item["mountPath"] for item in mounts])

    def test_external_redis_uses_a_secret_and_omits_managed_redis(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--namespace",
                "akernel-system",
                "--set",
                "adx.redis.mode=external",
                "--set",
                "adx.redis.external.existingSecret=external-redis",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        resources = [item for item in yaml.safe_load_all(result.stdout) if item]
        names = {item["metadata"]["name"] for item in resources}
        self.assertNotIn("akernel-adx-redis", names)
        deployments = [
            item
            for item in resources
            if item["kind"] == "Deployment"
            and item["metadata"]["name"]
            in {"akernel-adx-coordinator", "akernel-adx-ingress-api"}
        ]
        self.assertEqual(len(deployments), 2)
        node = next(item for item in resources if item["kind"] == "DaemonSet")
        for workload in (*deployments, node):
            environment = workload["spec"]["template"]["spec"]["containers"][0]["env"]
            redis = next(
                item for item in environment if item["name"] == "ADX_REDIS_URL"
            )
            self.assertEqual(
                redis["valueFrom"]["secretKeyRef"],
                {"name": "external-redis", "key": "redis-url"},
            )

    def test_external_redis_requires_a_secret(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "adx.redis.mode=external",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("adx.redis.external.existingSecret is required", result.stderr)

    def test_adx_mode_does_not_render_unused_legacy_control_secrets(self) -> None:
        names = {item["metadata"]["name"] for item in self.resources}
        self.assertNotIn("akernel-component-tls", names)
        self.assertNotIn("akernel-master-secret", names)

    def test_production_profile_renders_in_core_and_umbrella(self) -> None:
        profile = yaml.safe_load((CHART / "values-production.yaml").read_text())
        for umbrella in (False, True):
            with self.subTest(umbrella=umbrella):
                values = {"core": profile, "monitor": {"enabled": False}} if umbrella else profile
                resources, _ = render(values=values, umbrella=umbrella)
                objects = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                for kind, name, role in (
                    ("Deployment", "akernel-adx-coordinator", "coordinator"),
                    ("Deployment", "akernel-adx-ingress-api", "ingressApi"),
                    ("StatefulSet", "akernel-adx-redis", "redis"),
                ):
                    spec = objects[kind, name]["spec"]
                    self.assertEqual(spec["template"]["spec"]["containers"][0]["resources"],
                                     profile["adx"][role]["resources"])
                self.assertEqual(objects["StatefulSet", "akernel-adx-redis"]["spec"]
                                 ["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"],
                                 profile["adx"]["redis"]["persistence"]["size"])
                for kind, name in (("DaemonSet", "akernel-node"), ("ConfigMap", "akernel-adx-config")):
                    self.assertEqual(objects[kind, name], self.resource(kind, name))

    def test_production_api_host_separation_and_disruption_budget(self) -> None:
        for replicas in (4, 8):
            with self.subTest(replicas=replicas):
                resources, _ = render(f"adx.ingressApi.replicas={replicas}",
                                      values=yaml.safe_load((CHART / "values-production.yaml").read_text()))
                objects = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                api = objects["Deployment", "akernel-adx-ingress-api"]["spec"]
                self.assertEqual(api["replicas"], replicas)
                pod = api["template"]["spec"]
                rule = pod["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
                self.assertEqual(rule["topologyKey"], "kubernetes.io/hostname")
                self.assertEqual(rule["labelSelector"]["matchLabels"], api["selector"]["matchLabels"])
                self.assertEqual(pod["topologySpreadConstraints"][0]["whenUnsatisfiable"], "ScheduleAnyway")
                self.assertEqual(api["strategy"]["rollingUpdate"], {"maxSurge": 0, "maxUnavailable": 1})
                self.assertEqual(objects["PodDisruptionBudget", "akernel-adx-ingress-api"]["spec"]["minAvailable"],
                                 replicas - 1)

    def test_redis_placement_preserves_storage_and_container_configuration(self) -> None:
        placement = {
            "nodeSelector": {"pool": "control"},
            "tolerations": [{"key": "control", "operator": "Exists", "effect": "NoSchedule"}],
            "affinity": {"podAntiAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{
                "weight": 100, "podAffinityTerm": {
                    "topologyKey": "kubernetes.io/hostname",
                    "labelSelector": {"matchLabels": {"app": "akernel-adx-coordinator"}},
                },
            }]}},
        }
        resources, _ = render(values={"adx": {"redis": placement}})
        actual = next(r for r in resources if r["kind"] == "StatefulSet" and
                      r["metadata"]["name"] == "akernel-adx-redis")
        expected = copy.deepcopy(self.resource("StatefulSet", "akernel-adx-redis"))
        expected["spec"]["template"]["spec"].update(placement)
        self.assertEqual(actual, expected)

    def test_multiple_coordinator_replicas_are_rejected(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "adx.coordinator.replicas=2",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("adx.coordinator.replicas must be 1", result.stderr)


if __name__ == "__main__":
    unittest.main()
