# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Readiness and host-coverage regressions for the OnDelete mount clients."""

import copy
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import yaml

DEPLOY = Path(__file__).resolve().parents[4]
STORAGE = DEPLOY / "shared-storage/charts/juicefs"
SPEC = importlib.util.spec_from_file_location(
    "readiness", STORAGE / "scripts/wait_for_clients.py"
)
READINESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(READINESS)


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.ds = {
            "metadata": {"generation": 2, "uid": "current-ds"},
            "status": {
                "observedGeneration": 2,
                "desiredNumberScheduled": 2,
                "updatedNumberScheduled": 2,
                "numberReady": 2,
                "numberAvailable": 2,
            },
        }
        self.nodes = [
            {"metadata": {"name": node}} for node in ("worker", "coordinator")
        ]
        self.pods = [
            {
                "metadata": {
                    "ownerReferences": [{"uid": "current-ds", "controller": True}]
                },
                "spec": {"nodeName": node},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }
            for node in ("worker", "coordinator")
        ]

    def test_ready_current_clients_cover_both_consumer_hosts(self):
        self.assertEqual(READINESS.pending(self.ds, self.nodes, self.pods), "")

    def test_empty_selector_match_never_succeeds(self):
        ds = copy.deepcopy(self.ds)
        ds["status"] = {}
        self.assertIn("No nodes", READINESS.pending(ds, [], []))

    def test_old_ondelete_template_does_not_pass_even_if_ready(self):
        self.ds["status"]["updatedNumberScheduled"] = 1
        self.assertIn("drain", READINESS.pending(self.ds, self.nodes, self.pods))

    def test_controller_must_observe_current_generation(self):
        self.ds["status"]["observedGeneration"] = 1
        self.assertIn("generation", READINESS.pending(self.ds, self.nodes, self.pods))

    def test_new_consumer_host_must_be_covered(self):
        self.nodes.append({"metadata": {"name": "new-worker"}})
        self.assertIn("coverage", READINESS.pending(self.ds, self.nodes, self.pods))

    def test_missing_unready_terminating_and_unrelated_pods_cannot_cover_host(self):
        for mutation in ("missing", "unready", "terminating", "unrelated"):
            with self.subTest(mutation=mutation):
                pods = copy.deepcopy(self.pods)
                if mutation == "missing":
                    pods.pop()
                elif mutation == "unready":
                    pods[-1]["status"]["conditions"][0]["status"] = "False"
                elif mutation == "terminating":
                    pods[-1]["metadata"]["deletionTimestamp"] = "now"
                else:
                    pods[-1]["metadata"]["ownerReferences"][0]["uid"] = "old-ds"
                self.assertIn(
                    "coordinator", READINESS.pending(self.ds, self.nodes, pods)
                )

    def test_status_alone_does_not_prove_mount_coverage(self):
        self.pods[-1]["spec"]["nodeName"] = "worker"
        self.assertIn("coordinator", READINESS.pending(self.ds, self.nodes, self.pods))

    def test_unavailable_current_clients_block_release(self):
        self.ds["status"]["numberAvailable"] = 1
        self.assertIn("available", READINESS.pending(self.ds, self.nodes, self.pods))

    def test_wait_retries_until_ready(self):
        check = Mock(side_effect=["mount missing", ""])
        sleep = Mock()
        READINESS.wait(check, 10, now=Mock(side_effect=[0, 1]), sleep=sleep)
        sleep.assert_called_once_with(5)
        self.assertEqual(check.call_count, 2)

    def test_wait_timeout_retains_last_diagnostic(self):
        check = Mock(return_value="missing coordinator mount")
        sleep = Mock()
        with self.assertRaisesRegex(TimeoutError, "missing coordinator mount"):
            READINESS.wait(check, 2, now=Mock(side_effect=[0, 1, 2]), sleep=sleep)
        sleep.assert_called_once_with(1)

    def test_paginated_api_keeps_node_selector(self):
        client = READINESS.Kubernetes.__new__(READINESS.Kubernetes)
        client.get = Mock(
            side_effect=[
                {"items": ["worker"], "metadata": {"continue": "next/token"}},
                {"items": ["coordinator"], "metadata": {}},
            ]
        )
        self.assertEqual(
            client.items("/api/v1/nodes?labelSelector=pool%3Dworkers"),
            ["worker", "coordinator"],
        )
        self.assertEqual(
            client.get.call_args.args[0],
            "/api/v1/nodes?labelSelector=pool%3Dworkers&continue=next%2Ftoken",
        )

    def test_completed_format_does_not_bypass_unready_mount_clients(self):
        # The prerequisite reads mount client readiness independently of the
        # normal format Job that Helm has already finished waiting for.
        ds = copy.deepcopy(self.ds)
        ds["spec"] = {"template": {"spec": {"nodeSelector": {"pool": "consumers"}}}}
        client = Mock()
        client.get.return_value = ds
        client.items.side_effect = [self.nodes, []]

        def verify(check, timeout):
            self.assertIn("coordinator", check())
            self.assertEqual(timeout, 10)

        with (
            patch.object(READINESS, "Kubernetes", return_value=client),
            patch.object(READINESS, "wait", side_effect=verify),
            patch.dict(
                READINESS.os.environ,
                {
                    "POD_NAMESPACE": "storage",
                    "CLIENT_DAEMONSET": "clients",
                    "READINESS_TIMEOUT_SECONDS": "10",
                },
            ),
        ):
            READINESS.main()
        self.assertEqual(
            client.items.call_args_list[0].args[0],
            "/api/v1/nodes?labelSelector=pool%3Dconsumers",
        )

    def test_api_error_is_not_treated_as_ready_or_logged_with_response_body(self):
        client = Mock()
        client.get.side_effect = HTTPError(
            "https://kubernetes.default.svc", 403, "private response", {}, None
        )

        def verify(check, timeout):
            reason = check()
            self.assertEqual(reason, "Cannot verify JuiceFS mount readiness: HTTPError")

        with (
            patch.object(READINESS, "Kubernetes", return_value=client),
            patch.object(READINESS, "wait", side_effect=verify),
            patch.dict(
                READINESS.os.environ,
                {
                    "POD_NAMESPACE": "storage",
                    "CLIENT_DAEMONSET": "clients",
                    "READINESS_TIMEOUT_SECONDS": "10",
                },
            ),
        ):
            READINESS.main()

    def render(self, *settings, chart=STORAGE):
        rendered = subprocess.run(
            [
                "helm",
                "template",
                "akernel-juicefs",
                str(chart),
                "--namespace",
                "storage-test",
                "--set",
                "ceph.storageClass=block",
                "--set",
                "postgres.storageClass=filesystem",
                "--set",
                "juicefs.nodeSelector.pool=consumers",
                *settings,
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        return {
            (obj["kind"], obj["metadata"]["name"]): obj
            for obj in yaml.safe_load_all(rendered.stdout)
            if obj
        }

    def test_reuse_pre_pool_values_preserves_managed_postgres(self):
        # Helm 3 --reuse-values supplies the previous chart defaults.
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "juicefs"
            shutil.copytree(STORAGE, chart)
            values = chart / "values.yaml"
            old = yaml.safe_load(values.read_text())
            del old["postgres"]["resources"], old["postgres"]["terminationGracePeriodSeconds"]
            values.write_text(yaml.safe_dump(old))
            pool = "juicefs.connectionPool."
            opts = ("--set", f"{pool}maxOpenConns=4,{pool}maxIdleConns=4,{pool}maxIdleTimeSeconds=30")
            db = ("StatefulSet", "akernel-juicefs-postgres")
            for settings, memory in (
                ((), "1Gi"),
                (opts, "1Gi"),
                (("--set", "postgres.resources.limits.memory=8Gi"), "8Gi"),
            ):
                with self.subTest(settings=settings):
                    pod = self.render(*settings, chart=chart)[db]["spec"]["template"]["spec"]
                    self.assertEqual(pod["containers"][0]["resources"], {
                        "requests": {"cpu": "250m", "memory": "256Mi"}, "limits": {"memory": memory},
                    })
                    self.assertEqual(pod["terminationGracePeriodSeconds"], 30)

    def test_managed_postgres_connection_limit_leaves_room_for_workers(self):
        self.render("--set", "postgres.maxConnections=262121")
        with self.assertRaises(subprocess.CalledProcessError):
            self.render("--set", "postgres.maxConnections=262122")

    def test_mount_connection_budget_and_managed_database(self):
        profile = STORAGE.parents[1] / "examples/juicefs-100-workers.yaml"

        def metadata_urls(resources):
            pod = resources[("DaemonSet", "akernel-juicefs-client")]["spec"]["template"]["spec"]
            job = next(v for (k, n), v in resources.items() if k == "Job" and "-format-" in n)
            containers = pod["initContainers"] + pod["containers"] + job["spec"]["template"]["spec"]["containers"]
            return {c["name"]: env["value"] for c in containers for env in c.get("env", []) if env["name"] == "META_URL"}

        db = ("StatefulSet", "akernel-juicefs-postgres")
        default = self.render()
        service = "akernel-juicefs-postgres.storage-test.svc.cluster.local"
        self.assertEqual(set(metadata_urls(default).values()), {
            f"postgres://juicefs@{service}:5432/juicefs?sslmode=disable",
        })
        previous = default[db]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(previous["resources"]["limits"]["memory"], "1Gi")
        self.assertNotIn("max_connections=", " ".join(previous["args"]))

        opts = ("-f", str(profile), "--set", "juicefs.dualMount=true")
        tuned = self.render(*opts)
        urls = metadata_urls(tuned)
        self.assertEqual(set(urls), {"wait-for-format", "format", "juicefs", "juicefs-ro"})
        managed = f"postgres://juicefs@{service}.:5432/juicefs?sslmode=disable&max_open_conns=4"
        shared = f"{managed}&max_idle_conns=4&max_idle_time=30"
        uncapped = shared.replace("&max_open_conns=4", "")
        self.assertEqual(urls["juicefs-ro"], shared)
        for name in ("juicefs", "format", "wait-for-format"):
            self.assertEqual(urls[name], uncapped)
        self.assertEqual(metadata_urls(self.render("-f", str(profile)))["juicefs"], uncapped)
        writer = metadata_urls(self.render(
            *opts, "--set", "juicefs.connectionPool.maxIdleConns=1,juicefs.connectionPool.writerMaxIdleConns=4",
        ))
        self.assertEqual(writer.pop("juicefs"), uncapped)
        self.assertEqual(writer.pop("juicefs-ro"), f"{managed}&max_idle_conns=1&max_idle_time=30")
        self.assertEqual(set(writer.values()), {uncapped.replace("max_idle_conns=4", "max_idle_conns=1")})
        no_idle = metadata_urls(self.render(*opts, "--set", "juicefs.connectionPool.writerMaxIdleConns=0"))
        self.assertIn("&max_idle_conns=0&", no_idle["juicefs"])
        self.assertEqual(no_idle["juicefs-ro"], urls["juicefs-ro"])
        server = tuned[db]["spec"]["template"]["spec"]
        self.assertEqual(server["terminationGracePeriodSeconds"], 90)
        pg = server["containers"][0]
        self.assertEqual(pg["args"], previous["args"] + ["-c", "max_connections=1024"])
        self.assertEqual(pg["resources"]["requests"]["memory"], "4Gi")
        self.assertEqual(pg["resources"]["limits"]["memory"], "8Gi")
        external = self.render(
            *opts, "--set", "postgres.mode=external,postgres.external.host=db.example",
            "--set", "postgres.existingSecret=db,postgres.external.caSecret=ca",
            "--set", "juicefs.connectionPool.maxIdleConns=0,juicefs.connectionPool.writerMaxIdleConns=4",
        )
        self.assertNotIn(db, external)
        for client, url in metadata_urls(external).items():
            self.assertIn("@db.example:5432/", url)
            self.assertIn("sslmode=verify-full&sslrootcert=/etc/juicefs/postgres/ca.crt&", url)
            self.assertEqual("&max_open_conns=4" in url, client == "juicefs-ro")
            self.assertIn("&max_idle_conns=4&" if client == "juicefs" else "&max_idle_conns=0&", url)

        for setting in (
            "maxIdleConns=5", "maxOpenConns=0", "maxIdleTimeSeconds=-1", "maxOpenConns=2.5",
            "writerMaxIdleConns=5", "writerMaxIdleConns=-1", "writerMaxIdleConns=2.5",
        ):
            with self.subTest(setting=setting), self.assertRaises(subprocess.CalledProcessError):
                self.render(*opts, "--set", "juicefs.connectionPool." + setting)

    def test_dual_mount_has_two_independent_clients_in_the_same_readiness_gate(self):
        resources = self.render("--set", "juicefs.dualMount=true", "--set", "juicefs.compression=lz4")
        pod = resources[("DaemonSet", "akernel-juicefs-client")]["spec"]["template"]["spec"]
        rw, ro = pod["containers"]
        self.assertNotIn("--read-only", rw["args"])
        self.assertIn("--read-only", ro["args"])
        self.assertIn("--cache-large-write=false", ro["args"])
        self.assertEqual(rw["env"], ro["env"])
        for client in (rw, ro):
            self.assertIn("--writeback=false", client["args"])
            self.assertIn("readinessProbe", client)
            self.assertEqual(client["args"][client["args"].index("--max-readahead") + 1], "4")
        paths = {vol["name"]: vol["hostPath"]["path"] for vol in pod["volumes"] if "hostPath" in vol}
        for volume, mount in (("shared", "/shared"), ("cache", "/cache")):
            self.assertEqual(paths[volume + "-ro"], paths[volume] + "-ro")
            for client, suffix in ((rw, ""), (ro, "-ro")):
                mounts = {m["mountPath"]: m["name"] for m in client["volumeMounts"]}
                self.assertEqual(mounts[mount], volume + suffix)
        job = next(o for (kind, name), o in resources.items() if kind == "Job" and "-format-" in name)
        self.assertIn("--compress lz4", job["spec"]["template"]["spec"]["containers"][0]["args"][0])
        for conflict in ("juicefs.cacheHostPath=/srv/akernel-shared-ro",
                         "ceph.dataDirHostPath=/srv/akernel-shared-ro/osd"):
            with self.subTest(conflict=conflict), self.assertRaises(subprocess.CalledProcessError):
                self.render("--set", "juicefs.dualMount=true", "--set", conflict)

    def test_read_client_tuning_is_opt_in_and_does_not_change_the_writer(self):
        def clients(*args):
            resources = self.render(*args)
            ds = resources[("DaemonSet", "akernel-juicefs-client")]
            return ds["spec"]["template"]["spec"]["containers"]

        dual = ("--set", "juicefs.dualMount=true")
        tuning = ("--set", "juicefs.readClient.bufferMiB=1024",
                  "--set", "juicefs.readClient.memoryLimitGiB=8")
        rw, ro = clients(*dual)
        self.assertNotIn("--buffer-size", ro["args"])
        self.assertEqual(ro["resources"]["limits"]["memory"], "2Gi")
        self.assertEqual(ro["resources"]["requests"]["memory"], "256Mi")
        tuned_rw, tuned_ro = clients(*dual, *tuning)
        self.assertEqual(rw, tuned_rw)
        self.assertEqual(clients(), clients(*tuning))
        args = tuned_ro["args"]
        self.assertEqual(args[args.index("--buffer-size") + 1], "1024")
        self.assertEqual(args[args.index("--cache-size") + 1], "4096")
        self.assertEqual(args[args.index("--max-readahead") + 1], "4")
        self.assertIn("--read-only", args)
        self.assertIn("--writeback=false", args)
        self.assertEqual(tuned_ro["resources"]["limits"]["memory"], "8Gi")
        self.assertEqual(tuned_ro["resources"]["requests"]["memory"], "256Mi")
        for setting in ("bufferMiB=0", "bufferMiB=2048", "memoryLimitGiB=-1",
                        "cacheMiB=-1", "readaheadMiB=-1", "bufferMiB=1Gi"):
            with self.subTest(setting=setting), self.assertRaises(subprocess.CalledProcessError):
                self.render(*dual, "--set", "juicefs.readClient." + setting)

    def test_each_client_uses_its_effective_cache_and_readahead(self):
        for writer_cache, overrides, expected in (
            (128, {}, (128, 8)),
            (128, {"cacheMiB": 0}, (0, 8)),
            (128, {"readaheadMiB": 0}, (128, 0)),
            (4096, {"cacheMiB": 0, "readaheadMiB": 0}, (0, 0)),
            (0, {"cacheMiB": 64, "readaheadMiB": 2}, (64, 2)),
            (0, {}, (0, 8)),
        ):
            with self.subTest(writer_cache=writer_cache, overrides=overrides):
                args = ["--set", "juicefs.dualMount=true", "--set", f"juicefs.cacheMiB={writer_cache}",
                        "--set", "juicefs.readaheadMiB=8"]
                for key, value in overrides.items():
                    args.extend(["--set", f"juicefs.readClient.{key}={value}"])
                resources = self.render(*args)
                ds = resources[("DaemonSet", "akernel-juicefs-client")]
                pod = ds["spec"]["template"]["spec"]
                for client, suffix, (cache, ahead) in zip(
                    pod["containers"], ("", "-ro"), ((writer_cache, 8), expected), strict=True
                ):
                    flags = client["args"]
                    self.assertEqual(flags[flags.index("--cache-size") + 1], str(cache))
                    self.assertEqual(flags[flags.index("--max-readahead") + 1], str(ahead))
                    self.assertEqual(flags[flags.index("--cache-dir") + 1], "/cache" if cache else "memory")
                    self.assertEqual("cache" + suffix in [v["name"] for v in pod["volumes"]], bool(cache))
                    self.assertEqual("/cache" in [v["mountPath"] for v in client["volumeMounts"]], bool(cache))
                    self.assertEqual("check-local-cache" + suffix in [c["name"] for c in pod["initContainers"]],
                                     bool(cache))
                    self.assertEqual("--read-only" in flags, bool(suffix))
                    self.assertIn("--writeback=false", flags)

    def test_chart_hook_blocks_install_and_upgrade_without_replacing_clients(self):
        resources = self.render()
        ds = resources[("DaemonSet", "akernel-juicefs-client")]
        self.assertEqual(len(ds["spec"]["template"]["spec"]["containers"]), 1)
        self.assertEqual(ds["spec"]["updateStrategy"], {"type": "OnDelete"})
        self.assertEqual(
            ds["spec"]["template"]["spec"]["nodeSelector"],
            {"kubernetes.io/os": "linux", "pool": "consumers"},
        )
        job = resources[("Job", "akernel-juicefs-readiness")]
        self.assertEqual(
            job["metadata"]["annotations"]["helm.sh/hook"], "post-install,post-upgrade"
        )
        self.assertNotIn(
            "hook-failed", job["metadata"]["annotations"]["helm.sh/hook-delete-policy"]
        )
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 940)
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        pod = job["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "akernel-juicefs-readiness")
        script = resources[("ConfigMap", "akernel-juicefs-readiness")]["data"][
            "wait_for_clients.py"
        ]
        self.assertEqual(
            script.strip(),
            (STORAGE / "scripts/wait_for_clients.py").read_text().strip(),
        )
        for obj in resources.values():
            if obj["kind"] in ("Role", "ClusterRole"):
                for rule in obj["rules"]:
                    self.assertTrue(set(rule["verbs"]) <= {"get", "list"})
                    self.assertNotIn("secrets", rule["resources"])


if __name__ == "__main__":
    unittest.main()
