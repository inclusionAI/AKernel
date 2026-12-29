# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import manage


def write_archive(path, image, arch):
    with tarfile.open(path, "w") as tar:
        for name, value in (
            ("manifest.json", [{"Config": "config.json", "RepoTags": [image]}]),
            ("config.json", {"os": "linux", "architecture": arch}),
        ):
            content = json.dumps(value).encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))


class FakeCluster(manage.Cluster):
    arch = "amd64"
    kubeconfig = "  certificate-authority-data: local-test-ca"
    partial_node = None
    partial_ingress = None
    node_removed = False
    fail_delete = False
    inventory_output = "ID STATUS RUNTIME AGE CREATED"
    loop_access = "ok"
    extra_node = False
    key = "abc123ef" * 8
    pem = b"-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n"
    capacity = '{"items":[{"allocatable":{"CPU":1,"Memory":1024}}]}'
    data_status = "426"
    release = "a" * 64 + "  /opt/adx/current/manifest.json"
    candidate = release
    probe_phase = "Succeeded"

    def __init__(self, data):
        super().__init__(data)
        self.calls = []
        self.probes = []
        self.pages = []

    def run(self, *args, **options):
        args = tuple(map(str, args))
        self.calls.append(args)
        if args[:2] == ("docker", "info"):
            return "linux/x86_64"
        if args[:2] == ("podman", "info"):
            return "linux/arm64"
        if args[:2] in (("docker", "save"), ("podman", "save")):
            write_archive(args[args.index("-o") + 1], args[-1], self.arch)
        if args[0] == "bash" and args[1].endswith("build-image.sh"):
            self.build_env = options["env"]
        if args[:3] == ("kind", "create", "cluster"):
            self.config.write_text(self.kubeconfig)
        if args[:3] == ("kind", "delete", "cluster"):
            # kind removes the context even if the provider fails afterwards.
            Path(options["env"]["KUBECONFIG"]).write_text("context removed")
            if self.fail_delete:
                raise subprocess.CalledProcessError(1, args)
        if args[:3] == ("kind", "get", "kubeconfig"):
            return self.kubeconfig
        if args[:3] == ("kind", "get", "nodes"):
            if self.node_removed:
                return ""
            return self.name + "-control-plane" + ("\nforeign-node" if self.extra_node else "")
        if args[0] == "kubectl":
            if "run" in args:
                return ""  # A fast probe can finish before attach sees any output.
            if "get" in args and "pod" in args:
                return self.probe_phase
            if "logs" in args:
                return self.candidate
            if "sha256sum" in args:
                return self.release
            if args[-1] == "jsonpath={.spec.template.spec.containers[0].image}":
                return manage.local_image(self.archive)[0]
            if "pods" in args:
                status = self.partial_node if "app=node" in args else self.partial_ingress
                return json.dumps({"items": [{"status": {"containerStatuses": [status]}}] if status else []})
            if "node" in args:
                return self.arch
            if "secret" in args:
                fields = (self.pem, (self.key + "\n").encode())
                return " ".join(base64.b64encode(field).decode() for field in fields)
            if "sbox" in args:
                return self.inventory_output
            if "exec" in args and "/dev/loop-control" in args[-1]:
                return self.loop_access
        if args[0] == "curl":
            self.probes.append((args, options.get("input")))
            if "/api/instances?" in args[-1]:
                if not self.pages:
                    return '{"items":[], "nextPageToken":""}'
                page = self.pages.pop(0)
                if isinstance(page, Exception):
                    raise page
                return page
            return self.capacity if args[-1].startswith("https://") else self.data_status


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"KUBECONFIG": "/foreign/config", "HELM_KUBEAPISERVER": "foreign",
               "KUBECTL": "/foreign/kubectl", "AKERNEL_TOKEN": "foreign", "KIND_IMAGE": "example.org/akernel:dev"}
        with patch.dict(os.environ, env, clear=True):
            self.c = FakeCluster(Path(tmp.name) / "data")
            self.c.data.mkdir()
        sockets = patch("manage.socket.socket")
        sock = sockets.start().return_value.__enter__.return_value
        sock.getsockname.side_effect = [("127.0.0.1", 53001), ("127.0.0.1", 53002)]
        self.addCleanup(sockets.stop)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def test_registry_lifecycle_isolated_from_user_context(self):
        c = self.c
        c.up()
        c.test()
        record = json.loads(c.state.read_text())
        self.assertNotEqual(record["HTTPS_PORT"], record["HTTP_PORT"])
        self.assertEqual(c.env["KUBECONFIG"], str(c.config))
        self.assertTrue({"HELM_KUBEAPISERVER", "AKERNEL_TOKEN", "KUBECTL"}.isdisjoint(c.env))
        self.assertEqual(c.env["AKERNEL_SERVER_ADDRESS"], f"127.0.0.1:{record['HTTPS_PORT']}")
        self.assertNotIn(c.key, (c.data / "sdk-env.sh").read_text())
        self.assertEqual((c.data / "token").stat().st_mode & 0o777, 0o600)
        uv = next(cmd for cmd in c.calls if cmd[0] == "uv")
        self.assertEqual(uv[uv.index("--with-editable") + 1], "./sdk/python")
        control, data = c.probes[-2:]
        self.assertEqual(control[1], f"X-Auth: {c.key}\n")
        self.assertIn(str(c.data / "public.pem"), control[0])
        self.assertIsNone(data[1])
        self.assertIn(f"http://127.0.0.1:{record['HTTP_PORT']}/", data[0][-1])
        c.down()
        c.down()
        self.assertFalse(any((c.data / name).exists() for name in manage.PROFILE_FILES))
        self.assertEqual(sum(cmd[:2] == ("kind", "delete") for cmd in c.calls), 1)
        self.assertNotIn(c.key, str(c.calls))
        for cmd in c.calls:
            if cmd[0] in ("kubectl", "helm") or cmd[:2] == ("kind", "create"):
                self.assertEqual(cmd[cmd.index("--kubeconfig") + 1], str(c.config))

    def test_sdk_env_preserves_proxy_bypasses_and_does_not_trace_credentials(self):
        self.c.up()
        for env, expected in (
            ({}, "127.0.0.1"),
            ({"NO_PROXY": "internal.example"}, "internal.example,127.0.0.1"),
            ({"no_proxy": ".svc,127.0.0.10"}, ".svc,127.0.0.10,127.0.0.1"),
            ({"NO_PROXY": "localhost, .svc", "no_proxy": ".svc,::1,127.0.0.1"},
             "localhost,.svc,::1,127.0.0.1"),
        ):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                launched = manage.Cluster(self.c.data).env
                self.assertEqual(launched["NO_PROXY"], expected)
                self.assertEqual(launched["no_proxy"], expected)
                result = subprocess.run(
                    ["bash", "-euxc", 'source "$1"; source "$1"; test "$AKERNEL_TOKEN" = "$(cat "$2")"; '
                     'test "$AKERNEL_VERIFY_TLS" = 1; test -s "$SSL_CERT_FILE"; printf "%s\n" "$NO_PROXY" "$no_proxy"',
                     "test", self.c.data / "sdk-env.sh", self.c.data / "token"],
                    env={"PATH": os.defpath, **env}, capture_output=True, text=True, check=True,
                )
                self.assertEqual(result.stdout.splitlines(), [expected, expected])
                self.assertNotIn(self.c.key, result.stderr)

    def test_readiness_requires_capacity_on_one_node_data_listener_and_inventory(self):
        c = self.c
        c.inventory_output += "\nsbox-1 RUNNING runsc 2m 2026"
        c.up()
        record = json.loads(c.state.read_text())
        for field, value in (
            ("capacity", "not-json"), ("capacity", '{"items":[]}'),
            ("capacity", '{"items":[{"allocatable":{"CPU":2}},{"allocatable":{"Memory":512}}]}'),
            ("capacity", '{"items":[{"allocatable":{"CPU":"2","Memory":512}}]}'),
            ("data_status", "200"), ("inventory_output", ""), ("inventory_output", "unknown"),
        ):
            with (self.subTest(field=field, value=value), patch.object(c, field, value),
                  patch("manage.time.monotonic", side_effect=[0, 121]),
                  self.assertRaisesRegex(manage.Failure, "not ready")):
                c.ready(record)

    def test_cold_start_retries_and_reports_only_the_failed_probe_on_timeout(self):
        c = self.c
        c.up()
        record = json.loads(c.state.read_text())
        timeout = subprocess.CalledProcessError(28, ["curl"], stderr=c.key)
        with patch.object(c, "run", side_effect=[timeout, c.capacity, "426", c.inventory_output, "ok"]), \
                patch("manage.time.sleep") as sleep:
            c.ready(record)
            sleep.assert_called_once_with(3)
        with patch.object(c, "run", side_effect=timeout), \
                patch("manage.time.monotonic", side_effect=[0, 121]), \
                self.assertRaisesRegex(manage.Failure, r"ADX resource API \(curl exit 28\) not ready") as error:
            c.ready(record)
        self.assertNotIn(c.key, str(error.exception))
        self.assertIn("sandboxd", str(error.exception))
        self.assertIn("Worker diagnostics", str(error.exception))

    def test_inaccessible_loop_control_blocks_readiness_but_allows_drained_teardown(self):
        c = self.c
        c.loop_access = "inaccessible"
        with self.assertRaisesRegex(manage.Failure, "/dev/loop-control"):
            c.up()
        self.assertFalse(json.loads(c.state.read_text()).get("installed"))
        c.down()
        self.assertFalse(c.state.exists())

    def test_malformed_secret_is_not_used_or_printed(self):
        self.c.key = "invalid\nAuthorization: test"
        with self.assertRaisesRegex(manage.Failure, "invalid local ADX") as error:
            self.c.up()
        self.assertNotIn("Authorization", str(error.exception))
        self.assertFalse(self.c.probes)
        self.assertFalse((self.c.data / "token").exists())

    def test_failed_create_only_archives_after_checking_for_nodes(self):
        failed = subprocess.CalledProcessError(1, ["kind", "create"])
        killed = subprocess.CalledProcessError(-15, ["kind", "create"])
        unavailable = subprocess.CalledProcessError(1, ["kind", "get", "nodes"])
        for failure, result in ((failed, ""), (failed, "remaining-node"), (failed, unavailable), (killed, "")):
            with self.subTest(failure=failure, result=result), tempfile.TemporaryDirectory() as tmp:
                c = FakeCluster(Path(tmp) / "data")
                c.data.mkdir()
                ports = {"HTTPS_PORT": 51001, "HTTP_PORT": 51002}
                with patch.object(manage, "cluster_config", return_value=("", ports)), \
                        patch.object(c, "run", side_effect=[failure, result]), \
                        contextlib.redirect_stderr(io.StringIO()) as err, \
                        self.assertRaises(subprocess.CalledProcessError) as error:
                    c.create()
                self.assertIs(error.exception, failure)
                name = c.name
                recovery = Path(tmp) / "recovery" / f"{name}.json"
                if result or failure is killed:
                    self.assertTrue(json.loads(c.state.read_text())["creating"])
                    self.assertFalse(recovery.exists())
                else:
                    self.assertFalse(c.state.exists())
                    self.assertIn(str(recovery), err.getvalue())
                    c.create()
                    self.assertNotEqual(c.name, name)
                    self.assertEqual(json.loads(recovery.read_text()), {
                        "name": name, "provider": c.provider_settings(), "creating": True, **ports,
                    })

    def test_archive_failure_keeps_active_creation_record(self):
        c = self.c
        failed = subprocess.CalledProcessError(1, ["kind", "create"])
        with patch.object(c, "run", side_effect=[failed, ""]), \
                patch.object(Path, "rename", side_effect=PermissionError("move failed")), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(subprocess.CalledProcessError) as error:
            c.create()
        self.assertIs(error.exception, failed)
        self.assertIn("move failed", err.getvalue())
        record = json.loads(c.state.read_text())
        self.assertEqual(record["name"], c.name)
        self.assertTrue(record["creating"])
        with self.assertRaisesRegex(manage.Failure, "local profile already exists"):
            c.create()

    def test_partial_kubeconfig_blocks_automatic_and_confirmed_cleanup(self):
        c = self.c

        def fail_export(*args, **options):
            c.config.write_text("partial")
            raise subprocess.CalledProcessError(1, args)

        with patch.object(c, "run", fail_export), patch.object(c, "nodes", return_value=""), \
                self.assertRaises(subprocess.CalledProcessError):
            c.create()
        self.assertTrue(json.loads(c.state.read_text())["creating"])
        c.node_removed = True
        c.env["KIND_CONFIRM_DELETED"] = c.name
        with self.assertRaisesRegex(manage.Failure, "Interrupted creation"):
            c.down()
        self.assertEqual(c.config.read_text(), "partial")
        self.assertTrue(c.state.exists())

    def test_interruption_before_kubeconfig_export_keeps_cluster_name(self):
        c = self.c

        def interrupt(*args, **options):
            record = json.loads(c.state.read_text())
            self.assertEqual(record["name"], args[args.index("--name") + 1])
            self.assertTrue(record["creating"])
            self.assertNotIn("identity", record)
            for key in ("HTTPS_PORT", "HTTP_PORT"):
                self.assertIn(f"hostPort: {record[key]}", options["input"])
            raise KeyboardInterrupt

        with patch.object(c, "run", interrupt), self.assertRaises(KeyboardInterrupt):
            c.create()
        for operation in (c.up, c.down, c.test):
            with self.assertRaisesRegex(manage.Failure, c.name):
                operation()
        # A kubeconfig appearing after the interruption is not proof of ownership.
        c.config.write_text(c.kubeconfig)
        with self.assertRaisesRegex(manage.Failure, c.name):
            c.down()
        with self.assertRaises(manage.Failure):
            c.create()
        self.assertTrue(c.state.exists())
        self.assertFalse(c.calls)

    def test_interrupted_create_confirmation_can_only_finish_local_cleanup(self):
        c = self.c
        with patch.object(c, "run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            c.create()
        c.env["KIND_CONFIRM_DELETED"] = c.name
        with self.assertRaisesRegex(manage.Failure, "only applies"):
            c.down(force=True)
        c.node_removed = True
        with patch.object(Path, "unlink", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            c.down()
        del c.env["KIND_CONFIRM_DELETED"]
        c.down()
        self.assertFalse(c.state.exists())
        self.assertTrue(all(cmd[:3] == ("kind", "get", "nodes") for cmd in c.calls))

    def test_delete_retry_rechecks_identity_and_sandbox_inventory(self):
        c = self.c
        c.up()
        with patch.object(c, "fail_delete", True), self.assertRaises(subprocess.CalledProcessError):
            c.down()
        self.assertEqual(c.config.read_text(), c.kubeconfig)
        self.assertEqual(json.loads(c.state.read_text())["deletion"], "pending")
        with patch.object(c, "kubeconfig", "certificate-authority-data: other"), \
                self.assertRaisesRegex(manage.Failure, "identity changed"):
            c.down()
        busy = c.inventory_output + "\nsbox-1 RUNNING runsc 2m 2026"
        with patch.object(c, "inventory_output", busy), self.assertRaisesRegex(manage.Failure, "drain"):
            c.down()
        c.pages = ['{"items":[{"id":"sb","status":"paused"}],"nextPageToken":""}']
        with self.assertRaisesRegex(manage.Failure, "paused"):
            c.down()
        c.down()
        self.assertFalse(c.state.exists())
        for cmd in c.calls:
            if cmd[:2] == ("kind", "delete"):
                self.assertNotEqual(cmd[cmd.index("--kubeconfig") + 1], str(c.config))

    def test_interrupted_delete_requires_verified_absence_and_explicit_recovery(self):
        c = self.c
        c.env.update(KIND_EXPERIMENTAL_PROVIDER="podman", CONTAINER_CONNECTION="local")
        c.up()
        with patch.object(c, "fail_delete", True), self.assertRaises(subprocess.CalledProcessError):
            c.down()
        c.calls.clear()
        c.node_removed = True
        with self.assertRaisesRegex(manage.Failure, "deletion in progress"):
            c.up()
        for confirmation in ("", "other-cluster"):
            c.env["KIND_CONFIRM_DELETED"] = confirmation
            with self.assertRaisesRegex(manage.Failure, "KIND_CONFIRM_DELETED=" + c.name):
                c.down()
        c.env["KIND_CONFIRM_DELETED"] = c.name
        for name in ("CONTAINER_CONNECTION", "KIND_EXPERIMENTAL_PROVIDER"):
            with patch.dict(c.env, {name: "different"}), self.assertRaisesRegex(manage.Failure, "provider"):
                c.down()
        with patch.object(c, "run", side_effect=subprocess.CalledProcessError(1, ["kind", "get", "nodes"])), \
                self.assertRaises(subprocess.CalledProcessError):
            c.down()
        with patch.object(c, "node_removed", False), self.assertRaisesRegex(manage.Failure, "only applies"):
            c.down()
        self.assertTrue(c.config.exists())
        c.down()
        self.assertTrue(all(cmd[:3] == ("kind", "get", "nodes") for cmd in c.calls))
        self.assertFalse(c.state.exists())

    def test_external_deletion_requires_original_provider_and_name(self):
        c = self.c
        c.up()
        c.calls.clear()
        c.node_removed = True
        with self.assertRaisesRegex(manage.Failure, "KIND_CONFIRM_DELETED=" + c.name):
            c.down(force=True)
        c.env["KIND_CONFIRM_DELETED"] = c.name
        with patch.dict(c.env, {"DOCKER_CONTEXT": "other"}), self.assertRaisesRegex(manage.Failure, "provider"):
            c.down()
        self.assertTrue(c.config.exists())
        c.down()
        self.assertFalse(any((c.data / name).exists() for name in manage.PROFILE_FILES))
        self.assertTrue(all(cmd[:3] == ("kind", "get", "nodes") for cmd in c.calls))

    def test_interruption_after_kubeconfig_unlink_only_retries_local_cleanup(self):
        c = self.c
        c.up()
        unlink = Path.unlink

        def interrupt(path, **kwargs):
            if path == c.state:
                raise KeyboardInterrupt
            unlink(path, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaises(KeyboardInterrupt):
            c.down()
        self.assertEqual(json.loads(c.state.read_text())["deletion"], "complete")
        self.assertFalse(c.config.exists())
        c.calls.clear()
        c.down()
        self.assertFalse(c.calls)
        self.assertFalse(c.state.exists())

    def test_teardown_checks_adx_even_when_runtime_inventory_is_empty(self):
        c = self.c
        c.up()
        for status in ("running", "paused", "pausing", "resuming", "unknown"):
            c.pages = [
                '{"items":[{"id":"old","status":"failed"}],"nextPageToken":"a+/="}',
                '{"items":[],"nextPageToken":"b"}',
                json.dumps({"items": [{"id": "retained", "status": status}], "nextPageToken": ""}),
            ]
            with self.subTest(status=status), self.assertRaisesRegex(manage.Failure, "drain"):
                c.down()
            self.assertFalse(c.pages)
            self.assertIn("/api/instances?pageSize=100&pageToken=a%2B%2F%3D", c.probes[-2][0][-1])
        c.pages = ['{"items":[{"id":"old","status":"failed"}],"nextPageToken":""}']
        c.down()
        self.assertFalse(c.state.exists())

    def test_invalid_or_incomplete_adx_inventory_prevents_deletion(self):
        c = self.c
        c.up()
        first = '{"items":[],"nextPageToken":"one"}'
        for page in ("not json", "[]", "{}", '{"items":[]}', '{"items":{},"nextPageToken":""}',
                     '{"items":[null],"nextPageToken":""}', '{"items":[],"nextPageToken":false}', first,
                     subprocess.CalledProcessError(22, ["curl"], stderr=c.key)):
            c.pages = [first, page]
            with self.subTest(page=page), self.assertRaisesRegex(manage.Failure, "ADX") as error:
                c.down()
            self.assertNotIn(c.key, str(error.exception))
        self.assertFalse(any(cmd[:2] == ("kind", "delete") for cmd in c.calls))
        self.assertTrue(c.state.exists())

    def test_prepared_node_and_architecture_specific_archive(self):
        c = self.c
        c.arch = "arm64"
        c.create()
        del c.env["KIND_IMAGE"]
        with self.assertRaisesRegex(manage.Failure, "KIND_IMAGE"):
            c.up()
        archive = c.data / "images.tar"
        archive.touch()
        c.env.update(KIND_IMAGE="localhost:5000/akernel:test", KIND_IMAGE_ARCHIVE=str(archive))
        c.up()
        self.assertEqual(sum(cmd[:2] == ("kind", "create") for cmd in c.calls), 1)
        self.assertIn(("kind", "load", "image-archive", str(archive.resolve()), "--name", c.name), c.calls)
        helm = next(cmd for cmd in c.calls if cmd[0] == "helm")
        self.assertIn("core.image.repository=localhost:5000/akernel,core.image.tag=test", helm)
        self.assertIn("core.image.pullPolicy=Never", helm)
        with self.assertRaises(manage.Failure):
            c.up()

    def prepare_build(self):
        root = self.c.data
        manifest = root / "src/sandboxd/third_party/runtime-versions.env"
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        checkout = patch.object(manage, "ROOT", root)
        checkout.start()
        self.addCleanup(checkout.stop)

    def test_local_build_install_and_update_keep_the_same_cluster_and_credentials(self):
        c = self.c
        del c.env["KIND_IMAGE"]
        self.prepare_build()
        c.build()
        first, arch = manage.local_image(c.archive)
        self.assertEqual(c.build_env["AKERNEL_TARGETARCH"], "x86_64")
        self.assertEqual(c.calls[-2][2:4], ("--builder", "docker"))
        self.assertEqual(c.calls[-1][:2], ("docker", "save"))
        self.assertNotIn("AKERNEL_TOKEN", c.build_env)
        c.up()
        self.assertIn("core.image.tag=" + first.split(":")[-1], str(c.calls))
        profile = {name: (c.data / name).read_bytes() for name in manage.PROFILE_FILES}
        # A previous external image must not mask the next workspace build.
        c.env.update(BUILDER="podman", KIND_IMAGE="example.org/old:dev", KIND_IMAGE_ARCHIVE="/stale")
        c.build()
        self.assertEqual(c.build_env["AKERNEL_TARGETARCH"], arch)
        self.assertEqual(c.calls[-2][2:4], ("--builder", "podman"))
        self.assertNotIn("--env", c.calls[-2])
        self.assertEqual(c.calls[-1][:4], ("podman", "save", "--format", "docker-archive"))
        second, _ = manage.local_image(c.archive)
        self.assertNotEqual(first, second)
        c.calls.clear()
        c.update()
        for name, data in profile.items():
            self.assertEqual((c.data / name).read_bytes(), data)
        self.assertIn(("kind", "load", "image-archive", str(c.archive.resolve()), "--name", c.name), c.calls)
        helm, = [call for call in c.calls if call[0] == "helm"]
        self.assertEqual(helm[:3], ("helm", "upgrade", "akernel"))
        self.assertIn("--reuse-values", helm)
        self.assertIn("--atomic", helm)
        self.assertIn(manage.update_image_values(second), helm)
        self.assertEqual(sum("rollout" in call for call in c.calls), 3)
        c.down()
        self.assertTrue(c.archive.exists())

    def test_arm64_daily_archives_match_the_platform_source(self):
        provenance = manage.ROOT / "builder/qualification-sources.json"
        source = json.loads(provenance.read_text())["agent_dx_platform_artifacts"]["source_commit"]
        for package in ("ADX_RELEASE", "ADX_EXECD"):
            url = manage.ARM64_ADX[package + "_URL"]
            if "/daily/" in url:
                self.assertIn(f"-{source[:12]}/linux/arm64/", url)

    def test_first_build_uses_selected_engine_unless_target_is_explicit(self):
        self.prepare_build()
        c = self.c
        c.env["BUILDER"] = "podman"
        c.arch = "arm64"
        c.build()
        self.assertEqual(c.build_env["AKERNEL_TARGETARCH"], "arm64")
        for package in ("ADX_RELEASE", "ADX_EXECD"):
            self.assertIn("/linux/arm64/", c.build_env[package + "_URL"])
            self.assertRegex(c.build_env[package + "_SHA256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("AKERNEL_ENABLE_E2B", c.build_env)
        c.env["DOCKER_DEFAULT_PLATFORM"] = "linux/amd64"
        c.arch = "amd64"
        c.build()
        self.assertNotIn("AKERNEL_TARGETARCH", c.build_env)
        self.assertFalse(manage.ARM64_ADX.keys() & c.build_env.keys())
        self.assertEqual(sum(cmd[1] == "info" for cmd in c.calls), 1)
        with patch.object(c, "run", return_value="windows/amd64"), self.assertRaises(manage.Failure):
            c.build_arch("docker")

    def test_adx_archive_overrides_are_all_or_nothing_on_both_architectures(self):
        self.prepare_build()
        c = self.c
        release = {"ADX_RELEASE_URL": "https://example.org/release.tar.gz", "ADX_RELEASE_SHA256": "a" * 64}
        execd = {"ADX_EXECD_URL": "https://example.org/execd.tar.gz", "ADX_EXECD_SHA256": "b" * 64}
        for arch in ("amd64", "arm64"):
            c.arch = c.env["AKERNEL_TARGETARCH"] = arch
            for overrides in (release, execd, {**release, "ADX_EXECD_URL": execd["ADX_EXECD_URL"]}):
                with self.subTest(arch=arch, keys=list(overrides)), patch.dict(c.env, overrides), \
                        patch.object(c, "run") as run, self.assertRaisesRegex(manage.Failure, "ADX_RELEASE.*ADX_EXECD"):
                    c.build()
                run.assert_not_called()
            with patch.dict(c.env, {**release, **execd}):
                c.build()
                self.assertEqual({key: c.build_env[key] for key in manage.ARM64_ADX}, {**release, **execd})

    def test_failed_export_preserves_last_valid_build(self):
        self.prepare_build()
        self.c.env["AKERNEL_TARGETARCH"] = "arm64"
        self.c.archive.write_bytes(b"previous")
        with patch.object(self.c, "run"), self.assertRaisesRegex(manage.Failure, "invalid local image"):
            self.c.build()
        self.assertEqual(self.c.archive.read_bytes(), b"previous")

    def test_update_requires_installed_cluster_and_matching_build(self):
        c = self.c
        with self.assertRaises(manage.Failure):
            c.update()
        c.create()
        with self.assertRaisesRegex(manage.Failure, "not installed"):
            c.update()
        c.up()
        c.calls.clear()
        with self.assertRaisesRegex(manage.Failure, "kind-build"):
            c.update()
        write_archive(c.archive, "localhost/akernel/all-in-one:kind-111111111111", "arm64")
        with self.assertRaisesRegex(manage.Failure, "AKERNEL_TARGETARCH=amd64"):
            c.update()
        c.kubeconfig = "certificate-authority-data: other"
        with self.assertRaisesRegex(manage.Failure, "identity changed"):
            c.update()
        self.assertFalse(any(call[0] == "helm" or call[:2] == ("kind", "load") for call in c.calls))

    def test_release_probe_reads_completed_pod_logs_and_always_cleans_up(self):
        c = self.c
        c.create()
        for phase, output, error in (
            ("Succeeded", c.release, None), ("Succeeded", "", "invalid"),
            ("Succeeded", "unexpected output", "invalid"), ("Failed", c.release, "failed"),
            ("Pending", "", "timed out"),
        ):
            with self.subTest(phase=phase, output=output):
                c.calls.clear()
                c.probe_phase, c.candidate = phase, output
                with (patch("manage.time.monotonic", side_effect=[0, 1, 61]), patch("manage.time.sleep"),
                      self.assertRaisesRegex(manage.Failure, error) if error else contextlib.nullcontext()):
                    c.check_adx_release("image:dev")
                run, = [call for call in c.calls if "run" in call]
                self.assertTrue({"--attach", "--rm"}.isdisjoint(run))
                name = run[run.index("run") + 1]
                self.assertEqual(any("logs" in call and name in call for call in c.calls), phase == "Succeeded")
                self.assertIn("delete", c.calls[-1])
                self.assertEqual(c.calls[-1][c.calls[-1].index("-l") + 1], run[run.index("--labels") + 1])

    def test_probe_create_timeout_attempts_cleanup_and_preserves_the_primary_error(self):
        timeout = subprocess.TimeoutExpired(["kubectl", "run"], 15)
        cleanup = subprocess.CalledProcessError(1, ["kubectl", "delete"])
        with (
            patch.object(self.c, "kubectl", side_effect=[timeout, cleanup]) as kubectl,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(subprocess.TimeoutExpired) as error,
        ):
            self.c.probe_adx_manifest("image:dev", "/opt/adx/current/manifest.json")
        self.assertIs(error.exception, timeout)
        self.assertIn("delete", kubectl.call_args.args)
        self.assertIn("failed to clean up", stderr.getvalue())

    def test_update_blocks_incompatible_release_and_busy_or_unverified_inventory(self):
        c = self.c
        c.up()
        write_archive(c.archive, "localhost/akernel/all-in-one:kind-111111111111", c.arch)
        c.calls.clear()
        c.candidate = "b" * 64 + "  /opt/adx/current/manifest.json"
        with self.assertRaisesRegex(manage.Failure, "same ADX"):
            c.update()
        c.candidate = c.release
        c.inventory_output = "busy"
        with self.assertRaisesRegex(manage.Failure, "drain"):
            c.update()
        c.inventory_output = FakeCluster.inventory_output
        for page in ('{"items":[{"id":"sb","status":"paused"}],"nextPageToken":""}', 'invalid'):
            c.pages = [page]
            with self.assertRaisesRegex(manage.Failure, "ADX"):
                c.update()
        self.assertFalse(any(call[0] == "helm" for call in c.calls))
        self.assertTrue(json.loads(c.state.read_text())["installed"])

    def test_legacy_profile_must_be_managed_by_its_original_checkout(self):
        c = self.c
        c.create()
        (c.data / "iam-seed").touch()
        c.calls.clear()
        for operation in (c.up, c.test, c.down):
            with self.assertRaisesRegex(manage.Failure, "legacy kind profile"):
                operation()
        self.assertFalse(c.calls)
        self.assertTrue(c.config.exists())

    def test_preserve_unowned_credentials(self):
        token = self.c.data / "token"
        token.write_text("previous")
        with self.assertRaises(manage.Failure):
            self.c.create()
        self.c.down()
        self.assertEqual(token.read_text(), "previous")
        self.assertFalse(self.c.calls)

    def test_invalid_options_fail_before_creating_cluster(self):
        for image in ("", "bad", "user:pass@host/image:tag", "a:tag,core.monitor.enabled=true"):
            self.c.env["KIND_IMAGE"] = image
            with self.assertRaises(manage.Failure):
                self.c.up()
        self.c.env.update(KIND_IMAGE="repo/name:test", KIND_IMAGE_ARCHIVE=str(self.c.data / "missing"))
        with self.assertRaises(manage.Failure):
            self.c.up()
        self.assertFalse(self.c.calls)

    def test_inherited_make_force_cannot_bypass_inventory_checks(self):
        env = dict(os.environ, MAKEFLAGS="FORCE=1")
        for target, force in (("kind-down", False), ("kind-down-force", True)):
            with self.subTest(target=target):
                command = subprocess.check_output(
                    ["make", "-n", target], cwd=manage.ROOT, env=env, text=True
                )
                self.assertEqual("--force" in command.split(), force)

    def test_force_still_requires_verified_cluster_identity(self):
        c = self.c
        c.up()
        with patch.object(c, "extra_node", True), self.assertRaisesRegex(manage.Failure, "unexpected kind nodes"):
            c.down(force=True)
        with patch.object(c, "kubeconfig", "certificate-authority-data: other"), \
                self.assertRaisesRegex(manage.Failure, "identity changed"):
            c.down(force=True)
        c.config.write_text("changed")
        with self.assertRaisesRegex(manage.Failure, "local kubeconfig changed.*Recover the private kubeconfig"):
            c.down(force=True)
        c.config.unlink()
        with self.assertRaisesRegex(manage.Failure, "missing local kubeconfig.*Recover the private kubeconfig"):
            c.down(force=True)
        self.assertFalse(any(cmd[:2] == ("kind", "delete") for cmd in c.calls))

    def failed_install(self):
        with patch.object(self.c, "helm", side_effect=subprocess.CalledProcessError(1, ["helm"])), \
                self.assertRaises(subprocess.CalledProcessError):
            self.c.up()
        self.assertTrue(json.loads(self.c.state.read_text())["installing"])

    def test_failed_install_with_no_service_ever_started_can_be_cleaned_up(self):
        self.failed_install()
        self.c.partial_node = {"name": "akernel-node", "state": {"waiting": {"reason": "ImagePullBackOff"}}}
        self.c.partial_ingress = {"name": "sidecar", "state": {"running": {}}}
        self.c.down()
        self.assertFalse(self.c.state.exists())
        self.assertFalse(self.c.probes)

    def test_failed_install_cannot_skip_worker_check_on_retry(self):
        self.failed_install()
        c = self.c
        c.partial_node = {"name": "akernel-node", "state": {"running": {"startedAt": "now"}}}
        c.inventory_output = "busy"
        with self.assertRaisesRegex(manage.Failure, "drain"):
            c.down()
        c.partial_node = None
        with self.assertRaisesRegex(manage.Failure, "drain"):
            c.down()
        c.inventory_output = FakeCluster.inventory_output
        c.down()
        self.assertFalse(c.state.exists())

    def test_failed_install_cannot_skip_paused_check_on_retry(self):
        self.failed_install()
        c = self.c
        c.partial_ingress = {"name": "ingress-api", "restartCount": 1, "state": {"waiting": {}}}
        c.pages = ['{"items":[{"id":"sb","status":"paused"}],"nextPageToken":""}']
        with self.assertRaisesRegex(manage.Failure, "paused"):
            c.down()
        self.assertFalse((c.data / "token").exists())
        c.partial_ingress = None
        c.pages = [subprocess.CalledProcessError(7, ["curl"])]
        with self.assertRaisesRegex(manage.Failure, "unable to verify ADX"):
            c.down()
        self.assertTrue(c.state.exists())
        c.down()
        self.assertFalse(c.state.exists())
        self.assertFalse((c.data / "token").exists())

    def test_failed_install_with_stopped_services_requires_inventory_on_first_teardown(self):
        self.failed_install()
        c = self.c
        c.partial_ingress = {"name": "ingress-api", "lastState": {"terminated": {"exitCode": 1}}}
        c.pages = [subprocess.CalledProcessError(7, ["curl"])]
        with self.assertRaisesRegex(manage.Failure, "unable to verify ADX"):
            c.down()
        c.partial_node = {"name": "akernel-node", "state": {"terminated": {"exitCode": 1}}}
        with patch.object(c, "inventory", side_effect=subprocess.CalledProcessError(1, ["kubectl"])), \
                self.assertRaisesRegex(manage.Failure, "unable to verify sandboxd inventory"):
            c.down()
        c.partial_node = c.partial_ingress = None
        c.pages = ['{"items":[{"id":"sb","status":"paused"}],"nextPageToken":""}']
        with self.assertRaisesRegex(manage.Failure, "paused"):
            c.down()
        self.assertFalse(any(cmd[:2] == ("kind", "delete") for cmd in c.calls))
        with patch.object(c, "check_drained", side_effect=AssertionError), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            c.down(force=True)
        self.assertIn(c.name, err.getvalue())
        self.assertFalse(c.state.exists())
        self.assertEqual(sum(cmd[:2] == ("kind", "delete") for cmd in c.calls), 1)


if __name__ == "__main__":
    unittest.main()
