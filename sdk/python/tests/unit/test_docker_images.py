"""Explicit workload names, metadata integrity and Docker readiness."""

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import httpx

from akernel_sdk import (
    CommandExitException,
    DockerImagePreparationError,
    DockerRuntime,
    ImageMountPlan,
    prepare_docker_images,
)
from akernel_sdk import _image_resolver as resolver


class DockerImagesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.payloads = {}

    def blob(self, media_type, content):
        payload = json.dumps(content).encode()
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        self.payloads[digest] = payload
        return {"size": len(payload), "digest": digest, "mediaType": media_type}

    def source(self, *, nydus=False, version="5"):
        layer = {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "size": 200,
            "digest": "sha256:" + "a" * 64,
        }
        if nydus:
            layer["annotations"] = {
                "containerd.io/snapshot/nydus-bootstrap": "true",
                "containerd.io/snapshot/nydus-fs-version": version,
            }
        config = self.blob(
            "application/vnd.oci.image.config.v1+json",
            {
                "architecture": "amd64",
                "os": "linux",
                "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "b" * 64]},
            },
        )
        media = "application/vnd.oci.image.manifest.v1+json"
        manifest = self.blob(
            media,
            {
                "schemaVersion": 2,
                "mediaType": media,
                "config": config,
                "layers": [layer],
            },
        )
        return "registry.example/fixture@" + manifest["digest"]

    def prepare(
        self, names, handle=None, *, credential_result=None, credential_server=None
    ):
        def metadata(request):
            return httpx.Response(
                200, content=self.payloads[request.url.path.rsplit("/", 1)[-1]]
            )

        client = httpx.Client(
            transport=httpx.MockTransport(handle or metadata), follow_redirects=True
        )
        commands = [SimpleNamespace(returncode=0, stdout=json.dumps(names))]
        if credential_result is not None:
            commands.append(credential_result)
        # Go's Docker reference parser is covered by its own tests.
        with (
            patch.object(resolver.subprocess, "run", side_effect=commands) as run,
            patch.object(resolver.httpx, "Client", return_value=client),
        ):
            plan = prepare_docker_images(
                names, output_dir=self.root, bridge_binary="bridge"
            )
        if credential_server is not None:
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0], credential_result.args)
            self.assertEqual(run.call_args.kwargs["input"], credential_server)
        return plan

    def prepare_with_registry_auth(
        self,
        names,
        token_requests,
        result=None,
        *,
        config=None,
        credential_server=None,
        token_response=None,
    ):
        directory = self.root / "docker"
        directory.mkdir(exist_ok=True)
        config = {"credsStore": "fixture"} if config is None else config
        (directory / "config.json").write_text(json.dumps(config))

        def metadata(request):
            if request.url.host == "token.example":
                token_requests.append(request)
                if token_response is not None:
                    return token_response
                return httpx.Response(200, json={"token": "fixture-token"})
            self.assertIn(
                request.url.host, {"registry.example", "registry-1.docker.io"}
            )
            if request.headers.get("Authorization") != "Bearer fixture-token":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": 'Bearer realm="https://token.example/token"'
                        ',service="fixture-registry",scope="repository:fixture:pull"'
                    },
                )
            selector = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, content=self.payloads[selector])

        with patch.dict(os.environ, {"DOCKER_CONFIG": str(directory)}):
            return self.prepare(
                names,
                metadata,
                credential_result=result,
                credential_server=credential_server,
            )

    def test_credentials_helper_missing_entry_uses_anonymous_token(self):
        names = {"fixture:test": self.source()}
        requests = []
        result = subprocess.CompletedProcess(
            ["docker-credential-fixture", "get"],
            1,
            "credentials not found in native keychain\n",
            "",
        )
        plan = self.prepare_with_registry_auth(names, requests, result)
        self.assertEqual(plan.aliases, names)
        (request,) = requests
        self.assertEqual(request.method, "GET")
        self.assertNotIn("Authorization", request.headers)

    def test_credentials_helper_entry_is_used_for_token(self):
        names = {"fixture:test": self.source()}
        requests = []
        result = subprocess.CompletedProcess(
            ["docker-credential-fixture", "get"],
            0,
            json.dumps({"Username": "fixture-user", "Secret": "fixture-secret"}),
            "",
        )
        plan = self.prepare_with_registry_auth(names, requests, result)
        self.assertEqual(plan.aliases, names)
        (request,) = requests
        auth = base64.b64encode(b"fixture-user:fixture-secret").decode()
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers["Authorization"], "Basic " + auth)

    def test_docker_hub_uses_canonical_credential_helper_key(self):
        server = "https://index.docker.io/v1/"
        source = self.source().replace("registry.example/", "docker.io/private/", 1)
        names = {"fixture:test": source}
        config = {
            "credHelpers": {server: "hub", "docker.io": "legacy-hub"},
            "credsStore": "default",
        }
        result = subprocess.CompletedProcess(
            ["docker-credential-hub", "get"],
            0,
            json.dumps({"Username": "fixture-user", "Secret": "fixture-secret"}),
            "",
        )
        requests = []
        plan = self.prepare_with_registry_auth(
            names, requests, result, config=config, credential_server=server
        )
        self.assertEqual(plan.aliases, names)
        (request,) = requests
        self.assertTrue(request.headers["Authorization"].startswith("Basic "))

    def test_registry_identity_token_uses_oauth_refresh_exchange(self):
        names = {"fixture:test": self.source()}
        helper_result = subprocess.CompletedProcess(
            ["docker-credential-fixture", "get"],
            0,
            json.dumps({"Username": "<token>", "Secret": "fixture-identity"}),
            "",
        )
        for config, result in (
            ({"credsStore": "fixture"}, helper_result),
            (
                {"auths": {"registry.example": {"identitytoken": "fixture-identity"}}},
                None,
            ),
        ):
            with self.subTest(config=config):
                requests = []
                plan = self.prepare_with_registry_auth(
                    names,
                    requests,
                    result,
                    config=config,
                    token_response=httpx.Response(
                        200, json={"access_token": "fixture-token"}
                    ),
                )
                self.assertEqual(plan.aliases, names)
                (request,) = requests
                self.assertEqual(request.method, "POST")
                self.assertNotIn("Authorization", request.headers)
                self.assertEqual(
                    parse_qs(request.content.decode()),
                    {
                        "client_id": ["docker"],
                        "grant_type": ["refresh_token"],
                        "refresh_token": ["fixture-identity"],
                        "service": ["fixture-registry"],
                        "scope": ["repository:fixture:pull"],
                    },
                )

    def test_registry_identity_token_exchange_does_not_follow_redirects(self):
        names = {"fixture:test": self.source()}
        requests = []
        config = {"auths": {"registry.example": {"identitytoken": "fixture-identity"}}}
        redirect = httpx.Response(
            307, headers={"Location": "https://redirect.example/token"}
        )
        with self.assertRaises(DockerImagePreparationError) as failure:
            self.prepare_with_registry_auth(
                names, requests, config=config, token_response=redirect
            )
        self.assertEqual(failure.exception.stage, "registry")
        (request,) = requests
        self.assertEqual(request.method, "POST")

    def test_credentials_helper_failures_stop_before_token_request(self):
        names = {"fixture:test": self.source()}
        args = ["docker-credential-fixture", "get"]
        for result in (
            subprocess.CompletedProcess(
                args, 1, "helper failed: credentials not found in native keychain", ""
            ),
            subprocess.CompletedProcess(args, 0, "not JSON", ""),
            FileNotFoundError(),
            subprocess.TimeoutExpired(args, 20),
        ):
            requests = []
            with (
                self.subTest(result=result),
                self.assertRaises(DockerImagePreparationError) as failure,
            ):
                self.prepare_with_registry_auth(names, requests, result)
            self.assertEqual(failure.exception.stage, "registry")
            self.assertIn("Cannot read registry credentials", str(failure.exception))
            self.assertEqual(requests, [])
            self.assertEqual(list(self.root.glob("docker-images-*")), [])

    def test_aliases_and_independent_plan_directories(self):
        oci, nydus = self.source(), self.source(nydus=True)
        names = {"local/first:v1": oci, "local/second:v2": oci, "local/nydus:v1": nydus}
        calls = []

        def fetch(request):
            selector = request.url.path.rsplit("/", 1)[-1]
            calls.append(selector)
            return httpx.Response(200, content=self.payloads[selector])

        plan = self.prepare(names, fetch)
        self.assertEqual(calls.count(oci.split("@")[1]), 1)
        self.assertEqual(len(plan.mounts(dict)), 2)
        self.assertEqual(plan.aliases, names)
        self.assertNotEqual(
            plan.directory, self.prepare({"local/first:v1": nydus}).directory
        )
        self.assertEqual(ImageMountPlan.load(plan.directory / "plan.json"), plan)
        with self.assertRaises(DockerImagePreparationError) as failure:
            DockerRuntime(images=plan).sandbox_options(runtime="firecracker")
        self.assertEqual(failure.exception.stage, "unsupported_runtime")

    def test_index_preserves_pinned_target_and_selects_only_linux_amd64(self):
        source = self.source(nydus=True)
        manifest = source.split("@")[1]
        other = "sha256:" + "f" * 64
        media = "application/vnd.oci.image.index.v1+json"
        index = self.blob(
            media,
            {
                "schemaVersion": 2,
                "mediaType": media,
                "manifests": [
                    {
                        "digest": digest,
                        "size": len(self.payloads[manifest]),
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "platform": {"os": "linux", "architecture": arch},
                    }
                    for digest, arch in [(other, "arm64"), (manifest, "amd64")]
                ],
            },
        )
        ref = "registry.example/fixture@" + index["digest"]
        plan = self.prepare({"fixture:test": ref})
        self.assertEqual(plan.images[0]["target"], index)
        self.assertEqual(len(plan.images[0]["blobs"]), 3)

    def test_mixed_v6_plan_requires_explicit_worker_placement(self):
        v6 = self.source(nydus=True, version="6")
        v5 = self.source(nydus=True)
        plan = self.prepare({"one:v6": v6, "two:v5": v5, "three:oci": self.source()})
        self.assertEqual(plan.rafs_versions, {v6: "6", v5: "5"})
        restored = ImageMountPlan.load(plan.directory / "plan.json")
        self.assertEqual(restored.rafs_versions, plan.rafs_versions)
        runtime = DockerRuntime(images=restored)
        with self.assertRaises(DockerImagePreparationError) as blocked:
            runtime.sandbox_options()
        self.assertEqual(blocked.exception.stage, "unsupported_format")
        self.assertEqual(blocked.exception.images, (v6,))
        with self.assertRaises(ValueError):
            runtime.sandbox_options(node_id=" ")
        options = runtime.sandbox_options(runtime="runsc", node_id="worker-v6")
        self.assertEqual(options["node_id"], "worker-v6")
        self.assertEqual(len(options["mounts"]), 3)

    def test_unsupported_nydus_and_oversized_metadata(self):
        ref = self.source(nydus=True, version="7")
        with self.assertRaises(DockerImagePreparationError) as failure:
            self.prepare({"fixture:test": ref})
        self.assertEqual(failure.exception.stage, "unsupported_format")
        self.assertEqual(failure.exception.images, (ref,))
        with (
            patch.object(resolver, "_MAX_METADATA_BYTES", 4),
            self.assertRaises(DockerImagePreparationError) as oversized,
        ):
            self.prepare({"fixture:test": self.source()})
        self.assertEqual(oversized.exception.stage, "validation")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_registry_and_digest_errors_release_partial_plan(self):
        good, other = self.source(), self.source(nydus=True)
        names = {"test/first:v1": good, "test/second:v2": other}
        for stage, response in [
            ("registry", httpx.Response(403)),
            ("validation", httpx.Response(200, content=b"{}")),
        ]:

            def handler(request, response=response):
                digest = request.url.path.rsplit("/", 1)[-1]
                if digest == other.split("@")[1]:
                    return response
                return httpx.Response(200, content=self.payloads[digest])

            with (
                self.subTest(stage=stage),
                self.assertRaises(DockerImagePreparationError) as failure,
            ):
                self.prepare(names, handler)
            self.assertEqual(failure.exception.stage, stage)
            self.assertEqual(failure.exception.images, (other,))
            self.assertEqual(list(self.root.iterdir()), [])

    def test_runtime_checks_helper_then_verifies_after_dockerd_is_ready(self):
        name = "registry.example/fixture:unpublished"
        plan = self.prepare(
            {name: self.source(), "registry.example/other:tag": self.source(nydus=True)}
        )
        runtime = DockerRuntime(images=plan)
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if "--mode capabilities" in cmd:
                return SimpleNamespace(stdout='{"docker_images_schema": 1}', stderr="")
            if "start.py --verify" in cmd:
                raise CommandExitException(
                    "",
                    json.dumps(
                        {"references": [name], "detail": "Docker target digest changed"}
                    ),
                    1,
                )
            return SimpleNamespace(stdout="[]", stderr="")

        sandbox = MagicMock()
        sandbox.commands.run.side_effect = run
        with self.assertRaises(DockerImagePreparationError) as failure:
            runtime.start(sandbox, network="host")
        self.assertEqual(failure.exception.stage, "registration")
        self.assertEqual(failure.exception.images, (name,))
        self.assertTrue("--verify" in calls[-1])
        self.assertLess(calls.index("docker info"), len(calls) - 1)
        self.assertFalse(any("docker compose" in cmd for cmd in calls))
        self.assertNotIn("runtime", runtime.sandbox_options())
        calls.clear()
        sandbox.commands.run.side_effect = lambda cmd, **kwargs: SimpleNamespace(
            stdout="{}", stderr=""
        )
        with self.assertRaises(DockerImagePreparationError) as failure:
            runtime.start(sandbox, network="host")
        self.assertEqual(failure.exception.stage, "unsupported_runtime")

    def test_runtime_distinguishes_missing_tools_from_package_install_failure(self):
        plan = self.prepare({"fixture:test": self.source()})
        runtime = DockerRuntime(images=plan)
        ready = SimpleNamespace(stdout="", stderr="")
        missing = CommandExitException("", "Docker runtime image is missing ctr", 127)
        install = SimpleNamespace(stdout="install\n", stderr="")
        unavailable = CommandExitException("", "temporary network error", 1)
        for stage, detail, results in (
            ("unsupported_runtime", missing.stderr, [ready, missing]),
            ("startup", unavailable.stderr, [ready, install, unavailable]),
        ):
            sandbox = MagicMock()
            sandbox.commands.run.side_effect = results
            with (
                self.subTest(stage=stage),
                self.assertRaises(DockerImagePreparationError) as failure,
            ):
                runtime.start(sandbox)
            self.assertEqual(failure.exception.stage, stage)
            self.assertIn(detail, str(failure.exception))
            self.assertEqual(sandbox.commands.run.call_count, len(results))
