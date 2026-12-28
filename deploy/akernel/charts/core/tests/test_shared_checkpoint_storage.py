# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Shared checkpoint deployment contracts, without a Kubernetes cluster."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parents[1]


def render(
    *settings: str, set_files: dict[str, Path] | None = None
) -> dict[tuple[str, str], dict]:
    command = ["helm", "template", "akernel", str(CHART), "--namespace", "akernel-test"]
    for setting in settings:
        command.extend(["--set-string", setting])
    for key, path in (set_files or {}).items():
        command.extend(["--set-file", f"{key}={path}"])
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(result.stdout)
        if item
    }


class SharedCheckpointStorageTests(unittest.TestCase):
    def assert_memory_config(self, config, enabled, reserve):
        resource = config["plugin"]["resource"]
        self.assertEqual(
            resource["memory_limit"],
            {"enabled": enabled, "total_reserve": reserve},
        )
        self.assertIs(resource["memory_limit"]["enabled"], enabled)
        self.assertEqual(resource["cgroup_root_name"], "/akernel")
        self.assertEqual(resource["max_instance_num"], 1000)
        self.assertIs(resource["enable_cache_in_stock_mode"], True)
        self.assertEqual(config["plugin"]["image"]["cgroup_memory_limit"], "64GiB")

    def test_default_parent_memory_limit_uses_16gib_total_reserve(self):
        config = tomllib.loads(
            render()[("ConfigMap", "akernel-node-config")]["data"][
                "sandboxd_config.toml"
            ]
        )
        self.assert_memory_config(config, True, "16GiB")

    def test_complete_config_override_preserves_disabled_and_small_node_policy(self):
        default = render()[("ConfigMap", "akernel-node-config")]["data"][
            "sandboxd_config.toml"
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-sandboxd.toml"
            for enabled, reserve in ((False, "16GiB"), (True, "2GiB")):
                with self.subTest(enabled=enabled, reserve=reserve):
                    custom = default.replace(
                        "enabled = true", f"enabled = {str(enabled).lower()}", 1
                    ).replace(
                        'total_reserve = "16GiB"', f'total_reserve = "{reserve}"', 1
                    )
                    path.write_text(custom)
                    resources = render(set_files={"node.config.sandboxd.config": path})
                    rendered = resources[("ConfigMap", "akernel-node-config")]["data"][
                        "sandboxd_config.toml"
                    ]
                    self.assertEqual(rendered.rstrip(), custom.rstrip())
                    self.assert_memory_config(tomllib.loads(rendered), enabled, reserve)

    def test_pvm_parent_limit_is_disabled_unless_explicitly_enabled(self):
        default = render()[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pvm-sandboxd.toml"
            original = default.replace('total_reserve = "16GiB"', 'total_reserve = "2GiB"', 1)
            for key in ("enabled", '"enabled"', "'enabled'"):
                for source_enabled in ("false", "true"):
                    path.write_text(original.replace("enabled = true", f"{key} = {source_enabled}", 1))
                    for enabled in ("false", "true"):
                        with self.subTest(key=key, source_enabled=source_enabled, enabled=enabled):
                            resources = render(
                                "node.config.sandboxd.firecrackerBackend=pvm",
                                f"node.config.sandboxd.pvmMemoryLimitEnabled={enabled}",
                                set_files={"node.config.sandboxd.config": path},
                            )
                            config = tomllib.loads(resources[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"])
                            self.assert_memory_config(config, enabled == "true", "2GiB")
                            self.assertIn("firecracker_pvm", config["plugin"]["runtime"])
            resources = render("node.config.sandboxd.firecrackerBackend=pvm")
            config = tomllib.loads(resources[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"])
            self.assert_memory_config(config, False, "16GiB")

    def test_pvm_memory_opt_in_does_not_override_kvm_memory_policy(self):
        default = render()[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "kvm-sandboxd.toml"
            path.write_text(default.replace("enabled = true", "enabled = false", 1))
            resources = render(
                "node.config.sandboxd.pvmMemoryLimitEnabled=true",
                set_files={"node.config.sandboxd.config": path},
            )
            config = tomllib.loads(resources[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"])
            self.assert_memory_config(config, False, "16GiB")

    def test_pvm_parent_switch_accepts_equivalent_toml_policy_forms(self):
        default = render()[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"]
        header = "[plugin.resource.memory_limit]"
        section = r"(?ms)^\[plugin\.resource\.memory_limit\]\n.*?(?=^\[|\Z)"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pvm-sandboxd.toml"
            for enabled, source in (("false", "true"), ("true", "false")):
                canonical = default.replace("enabled = true", f"enabled = {source}", 1)
                forms = {
                    "canonical": canonical,
                    "quoted": canonical.replace(header, '[plugin."resource".memory_limit]'),
                    "escaped": canonical.replace(header, r'[plugin."res\u006furce".memory_limit]'),
                    "inline": re.sub(
                        section,
                        f'memory_limit = {{ enabled = {source}, total_reserve = "16GiB" }}\n\n',
                        canonical,
                    ),
                    "dotted": re.sub(
                        section,
                        f'memory_limit.enabled = {source}\nmemory_limit.total_reserve = "16GiB"\n\n',
                        canonical,
                    ),
                }
                expected = None
                for form, candidate in forms.items():
                    with self.subTest(enabled=enabled, form=form):
                        self.assertEqual(tomllib.loads(candidate), tomllib.loads(canonical))
                        path.write_text(candidate)
                        resources = render(
                            "node.config.sandboxd.firecrackerBackend=pvm",
                            f"node.config.sandboxd.pvmMemoryLimitEnabled={enabled}",
                            set_files={"node.config.sandboxd.config": path},
                        )
                        config = tomllib.loads(resources[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"])
                        self.assert_memory_config(config, enabled == "true", "16GiB")
                        if expected is None:
                            expected = config
                        else:
                            self.assertEqual(config, expected)

    def test_pvm_preserves_omitted_disabled_memory_policy_but_rejects_opt_in(self):
        default = render()[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"]
        without_table = re.sub(
            r"(?ms)^\[plugin\.resource\.memory_limit\]\n.*?(?=^\[|\Z)",
            "", default,
        )
        without_enabled = default.replace("enabled = true\n", "", 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-sandboxd.toml"
            for custom, has_table in ((without_table, False), (without_enabled, True)):
                with self.subTest(has_table=has_table):
                    path.write_text(custom)
                    resources = render(
                        "node.config.sandboxd.firecrackerBackend=pvm",
                        set_files={"node.config.sandboxd.config": path},
                    )
                    config = tomllib.loads(resources[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"])
                    memory = config["plugin"]["resource"].get("memory_limit", {})
                    self.assertFalse(memory.get("enabled", False))
                    self.assertEqual("memory_limit" in config["plugin"]["resource"], has_table)
                    if has_table:
                        self.assertEqual(memory, {"total_reserve": "16GiB"})
                    self.assertIn("firecracker_pvm", config["plugin"]["runtime"])
                    self.assertIn("firecracker-pvm", config["plugin"]["runtime"]["runtime_binary"])
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        render(
                            "node.config.sandboxd.firecrackerBackend=pvm",
                            "node.config.sandboxd.pvmMemoryLimitEnabled=true",
                            set_files={"node.config.sandboxd.config": path},
                        )
                    self.assertIn("boolean enabled field when opting in", error.exception.stderr)

    def test_pvm_rejects_invalid_or_duplicate_memory_enabled_fields(self):
        default = render()[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-sandboxd.toml"
            for field in ('enabled = "true"', "enabled = 1", '"enabled" = "true"', "'enabled' = 1",
                          "enabled = true\nenabled = false", 'enabled = true\n"enabled" = false',
                          "enabled = true\n'enabled' = false"):
                for opt_in in ("false", "true"):
                    with self.subTest(field=field, opt_in=opt_in):
                        path.write_text(default.replace("enabled = true", field, 1))
                        with self.assertRaises(subprocess.CalledProcessError) as error:
                            render(
                                "node.config.sandboxd.firecrackerBackend=pvm",
                                f"node.config.sandboxd.pvmMemoryLimitEnabled={opt_in}",
                                set_files={"node.config.sandboxd.config": path},
                            )
                        self.assertRegex(error.exception.stderr, "boolean enabled field|duplicate fields")

    def test_pvm_rejects_invalid_memory_opt_in(self):
        for value in ("1", "TRUE", "yes", ""):
            with self.subTest(value=value):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(f"node.config.sandboxd.pvmMemoryLimitEnabled={value}")
                self.assertIn("pvmMemoryLimitEnabled must be true or false", error.exception.stderr)

    def test_control_service_budgets_protect_voluntary_disruption(self):
        for replicas in (1, 3):
            resources = render(f"adx.ingressApi.replicas={replicas}")
            self.assertEqual(resources[("PodDisruptionBudget", "akernel-adx-coordinator")]["spec"]["minAvailable"], 1)
            if replicas == 1:
                self.assertNotIn(("PodDisruptionBudget", "akernel-adx-ingress-api"), resources)
            else:
                self.assertEqual(resources[("PodDisruptionBudget", "akernel-adx-ingress-api")]["spec"]["minAvailable"], 2)

    def test_core_images_accept_a_shared_immutable_digest(self):
        digest = "sha256:" + "a" * 64
        resources = render("image.repository=example/akernel", f"image.digest={digest}")
        for key in [("Deployment", "akernel-adx-coordinator"),
                    ("Deployment", "akernel-adx-ingress-api"), ("DaemonSet", "akernel-node")]:
            pod = resources[key]["spec"]["template"]["spec"]
            self.assertEqual(pod["containers"][0]["image"], f"example/akernel@{digest}")
        with self.assertRaises(subprocess.CalledProcessError):
            render("image.digest=latest")

    def test_control_services_use_control_pool_without_losing_mount_placement(self):
        resources = self.shared_resources(
            "adx.checkpointStorage.nodeSelector.storage=juicefs",
            "adx.coordinator.nodeSelector.node-role=akernel-control-plane",
            "adx.coordinator.tolerations[0].key=dedicated",
            "adx.coordinator.tolerations[0].value=akernel-control-plane",
            "adx.coordinator.tolerations[0].effect=NoSchedule",
            "adx.ingressApi.nodeSelector.node-role=akernel-control-plane",
        )
        coord = resources[("Deployment", "akernel-adx-coordinator")]["spec"]["template"]["spec"]
        self.assertEqual(coord["nodeSelector"], {"storage": "juicefs", "node-role": "akernel-control-plane"})
        self.assertEqual(coord["tolerations"][0]["value"], "akernel-control-plane")
        ingress = resources[("Deployment", "akernel-adx-ingress-api")]["spec"]["template"]["spec"]
        self.assertEqual(ingress["nodeSelector"], {"node-role": "akernel-control-plane"})
        with self.assertRaises(subprocess.CalledProcessError):
            self.shared_resources("adx.checkpointStorage.nodeSelector.pool=workers", "adx.coordinator.nodeSelector.pool=control")

    def test_worker_selector_can_target_a_canary_without_selecting_coordinator(self):
        resources = self.shared_resources(
            "adx.checkpointStorage.nodeSelector.storage=juicefs",
            "node.nodeSelector.generation=canary",
        )
        node = resources[("DaemonSet", "akernel-node")]["spec"]["template"]["spec"]
        coordinator = resources[("Deployment", "akernel-adx-coordinator")]["spec"]["template"]["spec"]
        self.assertEqual(node["nodeSelector"], {"storage": "juicefs", "generation": "canary"})
        self.assertEqual(coordinator["nodeSelector"], {"storage": "juicefs"})
        with self.assertRaises(subprocess.CalledProcessError):
            self.shared_resources("adx.checkpointStorage.nodeSelector.pool=clients", "node.nodeSelector.pool=other")

    def test_shared_consumers_use_mount_client_placement_and_keep_affinity(
        self,
    ) -> None:
        resources = self.shared_resources(
            "adx.checkpointStorage.nodeSelector.storage=juicefs",
            "node.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0].matchExpressions[0].key=pool",
            "node.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0].matchExpressions[0].operator=In",
            "node.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0].matchExpressions[0].values[0]=workers",
        )
        for kind, name in (
            ("Deployment", "akernel-adx-coordinator"),
            ("DaemonSet", "akernel-node"),
        ):
            pod = resources[(kind, name)]["spec"]["template"]["spec"]
            self.assertEqual(pod["nodeSelector"], {"storage": "juicefs"})
        node = resources[("DaemonSet", "akernel-node")]["spec"]["template"]["spec"]
        self.assertEqual(
            node["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"][0]["matchExpressions"][0]["key"],
            "pool",
        )
        for kind, name in (
            ("Deployment", "akernel-adx-coordinator"),
            ("DaemonSet", "akernel-node"),
        ):
            self.assertNotIn(
                "nodeSelector", render()[(kind, name)]["spec"]["template"]["spec"]
            )

    def test_firecracker_default_preserves_erofs_without_virtiofs(self) -> None:
        config = tomllib.loads(
            render()[("ConfigMap", "akernel-node-config")]["data"][
                "sandboxd_config.toml"
            ]
        )
        self.assertFalse(config["plugin"]["runtime"]["firecracker"]["virtiofs_enabled"])
        standalone = tomllib.loads(
            (CHART.parents[2] / "standalone/config/sandboxd_config.toml").read_text()
        )
        self.assertFalse(
            standalone["plugin"]["runtime"]["firecracker"]["virtiofs_enabled"]
        )

    def test_aliases_follow_filesystem_backend_contract(self) -> None:
        for alias in ("akernel-checkpoints", "Team9", "-cache", "LOCAL"):
            with self.subTest(alias=alias):
                self.shared_resources(f"adx.checkpointStorage.alias={alias}")
        # Local mode does not instantiate the distributed filesystem store.
        render("adx.checkpointStorage.alias=local")

    def test_ingress_rollout_preserves_one_replica_without_a_spare_node(self) -> None:
        for replicas in (1, 2, 3):
            with self.subTest(replicas=replicas):
                spec = render(f"adx.ingressApi.replicas={replicas}")[
                    ("Deployment", "akernel-adx-ingress-api")
                ]["spec"]
                self.assertEqual(
                    spec["strategy"],
                    {
                        "type": "RollingUpdate",
                        "rollingUpdate": {
                            "maxSurge": 0 if replicas > 1 else 1,
                            "maxUnavailable": 1 if replicas > 1 else 0,
                        },
                    },
                )

    def test_runtime_push_keeps_legacy_worker_config(self) -> None:
        legacy = render("node.image.tag=rc23")
        pod = legacy[("DaemonSet", "akernel-node")]["spec"]["template"]["spec"]
        worker = next(c for c in pod["containers"] if c["name"] == "akernel-node")
        self.assertTrue(worker["image"].endswith(":rc23"))
        self.assertEqual(worker["imagePullPolicy"], "IfNotPresent")
        for resources in (render(), self.shared_resources(), legacy):
            node = yaml.safe_load(
                resources[("ConfigMap", "akernel-adx-config")]["data"]["node.yaml"]
            )["services"][0]["config"]
            self.assertEqual(
                node["runtime_control"],
                {
                    "listen": "10.88.0.1:19003",
                    "advertised_address": "http://10.88.0.1:19003",
                    "key_file": "/home/akernel/adx/runtime-control-key",
                },
            )

    def test_runtime_push_port_and_required_lifecycle_events(self) -> None:
        resources = render("adx.runtimeControl.port=19023")
        node = yaml.safe_load(
            resources[("ConfigMap", "akernel-adx-config")]["data"]["node.yaml"]
        )["services"][0]["config"]
        self.assertEqual(node["runtime_control"]["listen"], "10.88.0.1:19023")
        self.assertEqual(
            node["runtime_control"]["advertised_address"], "http://10.88.0.1:19023"
        )
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render("adx.runtimeControl.enabled=false")
        self.assertIn("lifecycle events require runtime control", error.exception.stderr)

    def test_runtime_push_rejects_invalid_ports(self) -> None:
        for port in ("0", "65536", "-1", "invalid", "19003.5"):
            with (
                self.subTest(port=port),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                render(f"adx.runtimeControl.port={port}")

    def shared_resources(self, *settings: str) -> dict[tuple[str, str], dict]:
        return render(
            "adx.checkpointStorage.kind=distributed_fs",
            "adx.checkpointStorage.hostPath=/srv/juicefs",
            *settings,
        )

    def test_local_default_keeps_node_checkpoint_directory(self) -> None:
        resources = render()
        configs = resources[("ConfigMap", "akernel-adx-config")]["data"]
        node = yaml.safe_load(configs["node.yaml"])["services"][0]["config"]
        self.assertEqual(node["checkpoint_dir"], "/home/akernel/adx/checkpoints")
        self.assertNotIn("checkpoint_storage", node)
        coordinator = yaml.safe_load(configs["coordinator.yaml"])["services"][0][
            "config"
        ]
        self.assertNotIn("checkpoint_reclaimers", coordinator)
        pod = resources[("DaemonSet", "akernel-node")]["spec"]["template"]["spec"]
        names = [c["name"] for c in pod["initContainers"]]
        self.assertLess(names.index("prepare-checkpoint-storage"), names.index("migrate-adx-state"))

    incremental = ("node.config.sandboxd.nativeFilestore=true",
                   "node.config.sandboxd.runscCheckpointMode=incremental")

    def test_dind_runsc_flags_survive_checkpoint_selection(self):
        template = yaml.safe_load((CHART / "values.yaml").read_text())["node"]["config"]["sandboxd"]["config"]
        flags = ["--net-raw=true", "--allow-packet-socket-write=true"]
        required = "--restore-parent-pages=immutable"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sandboxd.toml"
            for args in (flags, flags + [required], [], ["--net-raw=false"]):
                path.write_text(template.replace(
                    "[plugin.runtime.runsc]", f"[plugin.runtime.runsc]\nextra_args = {json.dumps(args)}",
                ))
                for settings in ((), self.incremental):
                    with self.subTest(args=args, settings=settings):
                        resources = render(*settings, set_files={"node.config.sandboxd.config": path})
                        config = resources[("ConfigMap", "akernel-node-config")]["data"]["sandboxd_config.toml"]
                        runsc = tomllib.loads(config)["plugin"]["runtime"]["runsc"]
                        expected = args + ([required] if settings and required not in args else [])
                        self.assertEqual(runsc["extra_args"], expected)

    def test_incremental_is_local_by_default_and_uses_two_views_only_on_workers(self):
        local = render(*self.incremental)
        shared = self.shared_resources(
            *self.incremental, "adx.checkpointStorage.readHostPath=/srv/juicefs-ro",
            "adx.checkpointStorage.prefix=team/cr", "adx.checkpointStorage.mountPath=/mnt/data",
        )
        for resources in (local, shared):
            data = resources[("ConfigMap", "akernel-node-config")]["data"]
            runtime = tomllib.loads(data["sandboxd_config.toml"])["plugin"]["runtime"]
            self.assertEqual(runtime["filestore_dir_size"], "")
            self.assertTrue(runtime["checkpoint_sync"]["sync_output"])
            runsc = runtime["runsc"]
            self.assertEqual(runsc["checkpoint_mode"], "incremental")
            self.assertTrue(runsc["background_restore"])
            self.assertTrue(runsc["lazy_demand_only"])
            self.assertEqual(runsc["restore_map_unit"], 65536)
            self.assertEqual(runsc["extra_args"], ["--net-raw=true", "--restore-parent-pages=immutable"])
            self.assertNotIn("checkpoint_mode", runtime["firecracker"])
            pod = resources[("DaemonSet", "akernel-node")]["spec"]["template"]["spec"]
            init = next(c for c in pod["initContainers"] if c["name"] == "prepare-checkpoint-storage")
            self.assertIn("--incremental", init["args"])
            if resources is local:
                self.assertNotIn("checkpoint_rw_root", runsc)
                self.assertNotIn("checkpoint_ro_root", runsc)
                self.assertIn("/home/akernel/adx/checkpoints", init["args"])
                self.assertNotIn("--mount-root", init["args"])
                continue
            self.assertEqual(runsc["checkpoint_rw_root"], "/mnt/data/team/cr")
            self.assertEqual(runsc["checkpoint_ro_root"], "/mnt/data-ro/team/cr")
            self.assertIn("/mnt/data-ro", init["args"])
            self.assertIn("team/cr", init["args"])
            for container in (init, pod["containers"][0]):
                mount = next(m for m in container["volumeMounts"] if m["name"] == "checkpoint-storage-ro")
                self.assertTrue(mount["readOnly"])
                self.assertEqual(mount["mountPath"], "/mnt/data-ro")
            volumes = {v["name"]: v for v in pod["volumes"]}
            self.assertEqual(volumes["checkpoint-storage-ro"]["hostPath"],
                             {"path": "/srv/juicefs-ro", "type": "Directory"})
            adx = resources[("ConfigMap", "akernel-adx-config")]["data"]
            node = yaml.safe_load(adx["node.yaml"])["services"][0]["config"]
            self.assertEqual(node["checkpoint_runtime_binaries"], {"runsc": runtime["runtime_binary"]["runsc"]})
            self.assertEqual(node["checkpoint_storage"]["mount_root"], "/mnt/data")
            for role in ("coordinator", "ingress-api"):
                service = resources[("Deployment", f"akernel-adx-{role}")]
                self.assertNotIn("checkpoint-storage-ro", str(service))

    def test_rejects_stale_modes_and_unsafe_incremental_views(self):
        read = "adx.checkpointStorage.readHostPath=/srv/juicefs-ro"
        for settings in [("node.config.sandboxd.runscCheckpointMode=reflink",),
                         ("node.config.sandboxd.runscCheckpointMode=auto",),
                         (self.incremental[1],), (*self.incremental, read)]:
            with self.subTest(settings=settings), self.assertRaises(subprocess.CalledProcessError):
                render(*settings)
        for settings in [(read,), self.incremental,
                         (*self.incremental, read, "adx.bootstrapMode=erofs"),
                         (*self.incremental, "adx.checkpointStorage.readHostPath=/srv/juicefs"),
                         (*self.incremental, "adx.checkpointStorage.readHostPath=/srv/juicefs/nested"),
                         (*self.incremental, "adx.checkpointStorage.readHostPath=/home/akernel/ro")]:
            with self.subTest(settings=settings), self.assertRaises(subprocess.CalledProcessError):
                self.shared_resources(*settings)

    def test_home_disk_is_private_and_local_incremental_requires_persistence(self):
        read = "adx.checkpointStorage.readHostPath=/srv/juicefs-ro"
        for path in ("/srv", "/srv/juicefs", "/srv/juicefs/data", "/srv/juicefs-ro",
                     "/srv/juicefs-ro/data"):
            with self.subTest(path=path):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    self.shared_resources(*self.incremental, read, f"node.hostDiskPath={path}")
                self.assertIn("node.hostDiskPath", error.exception.stderr)
        self.shared_resources(*self.incremental, read, "node.hostDiskPath=/srv/juicefs-local")
        ephemeral = "node.homeDisk.useEphemeralPVC=true"
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(*self.incremental, ephemeral)
        self.assertIn("useEphemeralPVC", error.exception.stderr)
        render(ephemeral)
        self.shared_resources(*self.incremental, read, ephemeral, "node.hostDiskPath=/srv/juicefs")

    def test_nodes_and_coordinator_share_one_storage_contract(self) -> None:
        resources = self.shared_resources()
        configs = resources[("ConfigMap", "akernel-adx-config")]["data"]
        node = yaml.safe_load(configs["node.yaml"])["services"][0]["config"]
        coordinator = yaml.safe_load(configs["coordinator.yaml"])["services"][0][
            "config"
        ]
        storage = {
            "kind": "distributed_fs",
            "alias": "akernel-checkpoints",
            "mount_root": "/mnt/akernel-shared",
            "prefix": "akernel/checkpoints",
        }
        self.assertEqual(node["checkpoint_storage"], storage)
        self.assertNotIn("checkpoint_dir", node)
        self.assertEqual(coordinator["checkpoint_reclaimers"], [storage])
        for kind, name in (
            ("Deployment", "akernel-adx-coordinator"),
            ("DaemonSet", "akernel-node"),
        ):
            with self.subTest(component=name):
                pod = resources[(kind, name)]["spec"]["template"]["spec"]
                volume = next(
                    item
                    for item in pod["volumes"]
                    if item["name"] == "checkpoint-storage"
                )
                self.assertEqual(
                    volume["hostPath"], {"path": "/srv/juicefs", "type": "Directory"}
                )
                mount = next(
                    item
                    for item in pod["containers"][0]["volumeMounts"]
                    if item["name"] == "checkpoint-storage"
                )
                self.assertEqual(mount["mountPath"], storage["mount_root"])
                self.assertEqual(mount["mountPropagation"], "HostToContainer")
        ingress = resources[("Deployment", "akernel-adx-ingress-api")]["spec"][
            "template"
        ]["spec"]
        self.assertFalse(
            any(item["name"] == "checkpoint-storage" for item in ingress["volumes"])
        )

    def test_shared_checkpoint_mount_leaves_private_runtime_on_node_disk(self) -> None:
        resources = self.shared_resources()
        node = resources[("DaemonSet", "akernel-node")]["spec"]["template"]["spec"]
        init = next(
            item
            for item in node["initContainers"]
            if item["name"] == "prepare-checkpoint-storage"
        )
        self.assertEqual(
            init["args"],
            [
                "--config",
                "/config/sandboxd_config.toml",
                "--mount-root",
                "/mnt/akernel-shared",
            ],
        )
        local = next(m for m in init["volumeMounts"] if m["name"] == "home-disk")
        self.assertEqual(
            local, {"name": "home-disk", "mountPath": "/home/akernel", "readOnly": True}
        )
        mounts = node["containers"][0]["volumeMounts"]
        self.assertEqual(
            [m["mountPath"] for m in mounts if m["name"] == "checkpoint-storage"],
            ["/mnt/akernel-shared"],
        )
        home = next(m for m in mounts if m["mountPath"] == "/home/akernel")
        self.assertEqual(home["name"], "home-disk")
        config = next(
            item
            for item in mounts
            if item["mountPath"] == "/home/akernel/sandboxd/config.toml"
        )
        self.assertEqual(config["name"], "sandboxd-egress")
        shared_config = resources[("ConfigMap", "akernel-node-config")]["data"][
            "sandboxd_config.toml"
        ]
        local_config = render()[("ConfigMap", "akernel-node-config")]["data"][
            "sandboxd_config.toml"
        ]
        self.assertEqual(shared_config, local_config)

    def test_existing_rwx_claim_mounts_in_both_roles(self) -> None:
        resources = render(
            "adx.checkpointStorage.kind=distributed_fs",
            "adx.checkpointStorage.existingClaim=juicefs-rwx",
        )
        for kind, name in (
            ("Deployment", "akernel-adx-coordinator"),
            ("DaemonSet", "akernel-node"),
        ):
            pod = resources[(kind, name)]["spec"]["template"]["spec"]
            volume = next(
                item for item in pod["volumes"] if item["name"] == "checkpoint-storage"
            )
            self.assertEqual(
                volume["persistentVolumeClaim"], {"claimName": "juicefs-rwx"}
            )
            self.assertNotIn("hostPath", volume)
            self.assertEqual(
                [
                    m["mountPath"]
                    for m in pod["containers"][0]["volumeMounts"]
                    if m["name"] == "checkpoint-storage"
                ],
                ["/mnt/akernel-shared"],
            )

    def test_invalid_shared_storage_configuration_fails_rendering(self) -> None:
        invalid = (
            ["adx.checkpointStorage.kind=unknown"],
            ["adx.checkpointStorage.kind=distributed_fs"],
            ["adx.checkpointStorage.existingClaim=also-a-claim"],
            ["adx.checkpointStorage.mountPath=/"],
            ["adx.checkpointStorage.mountPath=/home"],
            ["adx.checkpointStorage.mountPath=/home/akernel/adx"],
            ["adx.checkpointStorage.mountPath=/mnt/../etc"],
            ["adx.checkpointStorage.prefix=../checkpoints"],
            ["adx.checkpointStorage.alias=local"],
            ["adx.checkpointStorage.alias=team_cache"],
            ["adx.checkpointStorage.alias="],
            ["adx.checkpointStorage.alias=cache/path"],
            ["adx.checkpointStorage.alias=缓存"],
        )
        for settings in invalid:
            with (
                self.subTest(settings=settings),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                if settings[0] in (
                    "adx.checkpointStorage.kind=unknown",
                    "adx.checkpointStorage.kind=distributed_fs",
                ):
                    render(*settings)
                else:
                    self.shared_resources(*settings)


if __name__ == "__main__":
    unittest.main()
