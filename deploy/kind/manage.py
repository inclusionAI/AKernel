#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Manage one disposable kind cluster per checkout, without using the current context."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
from string import Template
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import quote


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SECRET = "akernel-adx-tls"
LOCAL_REPOSITORY = "localhost/akernel/all-in-one"
# Same ADX source and split bootstrap contract as the AMD64 Dockerfile pins.
ARM64_ADX_ROOT = "https://agent-dx.obs.cn-southwest-2.myhuaweicloud.com/adx/daily/20261228122934-abb3fdbee56e/linux/arm64"
ARM64_ADX = {
    "ADX_RELEASE_URL": f"{ARM64_ADX_ROOT}/adx-release.tar.gz",
    "ADX_RELEASE_SHA256": "7f7c3f3d9f74bde0816dfa3e6a501fb89d3ca2c911336f491c46338ac521c9e9",
    "ADX_EXECD_URL": f"{ARM64_ADX_ROOT}/adx-execd.tar.gz",
    "ADX_EXECD_SHA256": "1e8cac37657182bb80a326fab00b76c31d2ca42ddaaa610a1bf45babc3335bec",
}
PROFILE_FILES = ("token", "public.pem", "sdk-env.sh", "kubeconfig", "cluster.json")
TAG = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}"
INVENTORY_HEADER = ["ID", "STATUS", "RUNTIME", "AGE", "CREATED"]
CURL = ("curl", "-q", "--noproxy", "*", "-s", "--max-time", "5")


class Failure(Exception):
    pass


def image_parts(image):
    repository, _, tag = image.rpartition(":")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*(?::[0-9]+/[a-z0-9._/-]+)?", repository) or not re.fullmatch(TAG, tag):
        raise Failure("KIND_IMAGE must be a tagged image (repository:tag)")
    return repository, tag


def local_image(archive):
    # Read the tag and platform from the export itself. Publishing one file
    # atomically keeps a failed build from mixing old layers with a new tag.
    try:
        with tarfile.open(archive) as tar:
            entry, = json.load(tar.extractfile("manifest.json"))
            image, = entry["RepoTags"]
            config = json.load(tar.extractfile(entry["Config"]))
            if (not re.fullmatch(re.escape(LOCAL_REPOSITORY) + r":kind-[a-f0-9]{12}", image)
                    or config["os"] != "linux" or config["architecture"] not in ("amd64", "arm64")):
                raise ValueError
            return image, config["architecture"]
    except (OSError, tarfile.TarError, KeyError, TypeError, ValueError, AttributeError):
        raise Failure("missing or invalid local image archive, run make kind-build") from None


def update_image_values(image):
    # Redis uses core.image and emptyDir. Replacing its Pod loses ADX state.
    repository, tag = image_parts(image)
    return ",".join(
        f"core.{role}.image.{key}={value}"
        for role in ("coordinator", "adx.ingressApi", "node")
        for key, value in (("repository", repository), ("tag", tag), ("pullPolicy", "Never"))
    )


def cluster_config():
    with socket.socket() as tls, socket.socket() as web:
        tls.bind(("127.0.0.1", 0))
        web.bind(("127.0.0.1", 0))
        ports = {"HTTPS_PORT": tls.getsockname()[1], "HTTP_PORT": web.getsockname()[1]}
        return Template((HERE / "cluster.yaml").read_text()).substitute(ports), ports


def has_capacity(response):
    payload = json.loads(response)
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return False
    for item in items:
        resources = item.get("allocatable") if isinstance(item, dict) else None
        if isinstance(resources, dict) and all(
            type(resources.get(key)) in (int, float) and resources[key] > 0 for key in ("CPU", "Memory")
        ):
            return True
    return False


class Cluster:
    def __init__(self, data=ROOT / ".akernel/kind/data"):
        self.data = data
        self.state = data / "cluster.json"
        self.config = data / "kubeconfig"
        self.archive = data / "build.tar"
        self.env = dict(os.environ, KUBECONFIG=str(self.config), HELM_DRIVER="secret")
        # Do not pass an ambient deployment key to kind, Helm or uv.
        for key in ("AKERNEL_TOKEN", "KUBECTL"):
            self.env.pop(key, None)
        if self.env.get("SSL_CERT_FILE") == str(self.data / "public.pem"):
            self.env.pop("SSL_CERT_FILE")
        # Never let a Helm environment override redirect a local installation.
        for key in list(self.env):
            if key.startswith("HELM_KUBE") or key in ("HELM_DEBUG", "HELM_DRIVER_SQL_CONNECTION_STRING", "KUBERNETES_MASTER"):
                self.env.pop(key)
        # Different clients prefer different spellings. Preserve both bypass lists.
        bypass = ",".join((self.env.get("NO_PROXY", ""), self.env.get("no_proxy", ""), "127.0.0.1"))
        bypass = ",".join(dict.fromkeys(item.strip() for item in bypass.split(",") if item.strip()))
        self.env.update(NO_PROXY=bypass, no_proxy=bypass)

    def run(self, *args, capture=False, **options):
        options.setdefault("env", self.env)
        result = subprocess.run(args, cwd=ROOT, text=True, check=True,
                                stdout=subprocess.PIPE if capture else None, **options)
        if capture:
            return result.stdout.strip()

    def kubectl(self, *args, **options):
        return self.run("kubectl", "--kubeconfig", self.config, "--context", f"kind-{self.name}",
                        *args, **options)

    def save(self, record):
        tmp = self.state.with_suffix(".tmp")
        tmp.write_text(json.dumps(record) + "\n")
        tmp.replace(self.state)

    def config_hash(self):
        return hashlib.sha256(self.config.read_bytes()).hexdigest()

    def provider_settings(self):
        # Detect a changed provider/connection without persisting endpoint URLs.
        keys = ("KIND_EXPERIMENTAL_PROVIDER", "CONTAINER_CONNECTION", "CONTAINER_HOST",
                "DOCKER_HOST", "DOCKER_CONTEXT", "NERDCTL_NAMESPACE", "CONTAINERD_ADDRESS")
        settings = [self.env.get(key) for key in keys]
        return hashlib.sha256(json.dumps(settings).encode()).hexdigest()

    def nodes(self):
        return self.run("kind", "get", "nodes", "--name", self.name, capture=True, timeout=15)

    def verify(self, *, teardown=False):
        if (self.data / "iam-seed").exists():
            raise Failure("legacy kind profile, use its original checkout to manage this cluster")
        if not self.state.exists():
            raise Failure(f"missing {self.state}, check the private kubeconfig before cleanup")
        record = json.loads(self.state.read_text())
        self.name = record["name"]
        if not re.fullmatch(r"akernel-[0-9a-f]{12}", self.name):
            raise Failure("invalid local cluster name")
        confirmation = self.env.get("KIND_CONFIRM_DELETED") if teardown else None
        # An unfinished create can only be forgotten after explicit confirmation
        # of absence. Never use a partial kubeconfig to identify a live cluster.
        if record.get("creating") and (confirmation != self.name or self.config.exists()):
            raise Failure(
                f"creation of {self.name} was interrupted before its identity was saved. "
                "See 'Interrupted creation' in deploy/kind/README.md before retrying"
            )
        if record.get("deletion") and not teardown:
            raise Failure("deletion in progress, retry make kind-down")
        if self.config.exists() and self.config_hash() != record["identity"]:
            raise Failure("local kubeconfig changed, see 'Recover the private kubeconfig' in deploy/kind/README.md")
        if record.get("deletion") == "complete":
            return record
        nodes = self.nodes()
        if not nodes:
            # An empty list alone cannot identify the original provider or
            # prove that it finished removing volumes after deleting the node.
            if not record.get("provider"):
                raise Failure(f"no provider recorded for {self.name}, see 'Missing cluster' in deploy/kind/README.md")
            if record["provider"] != self.provider_settings():
                raise Failure("restore the original kind provider and connection before retrying")
            if confirmation != self.name:
                raise Failure(
                    f"no nodes found for {self.name}. Verify the original provider and any remaining volumes "
                    "as described in 'Missing cluster' in deploy/kind/README.md, then run "
                    f"make kind-down KIND_CONFIRM_DELETED={self.name}"
                )
            record.pop("creating", None)
            return dict(record, deletion="complete")
        if confirmation:
            raise Failure("KIND_CONFIRM_DELETED only applies when no nodes remain")
        if nodes.splitlines() != [self.name + "-control-plane"]:
            raise Failure("unexpected kind nodes, refusing to manage this cluster")
        if not self.config.exists():
            raise Failure("missing local kubeconfig, see 'Recover the private kubeconfig' in deploy/kind/README.md")
        # kind delete acts on the provider by name. Require the same cluster
        # CA even if a different provider now has a cluster with this name.
        live = self.run("kind", "get", "kubeconfig", "--name", self.name, capture=True)
        ca = re.compile(r"^\s*certificate-authority-data:\s*(\S+)", re.MULTILINE)
        expected = ca.findall(self.config.read_text())
        if len(expected) != 1 or ca.findall(live) != expected:
            raise Failure("cluster identity changed, check the kind provider and local profile")
        return record

    def archive_failed_create(self):
        # Podman can leave a volume labeled with the node name even if no node exists.
        recovery = self.data.parent / "recovery" / f"{self.name}.json"
        try:
            if self.nodes() or (self.config.exists() and self.config.stat().st_size):
                return
            recovery.parent.mkdir(mode=0o700, exist_ok=True)
            self.config.unlink(missing_ok=True)
            self.state.rename(recovery)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"kind: could not archive failed creation of {self.name}: {error}", file=sys.stderr)
        else:
            print(f"kind: saved {recovery} for checking leftover volumes. You can retry now.", file=sys.stderr)

    def create(self):
        if any((self.data / name).exists() for name in (*PROFILE_FILES, "iam-seed")):
            raise Failure("local profile already exists, use make kind-test or make kind-down")
        self.name = "akernel-" + secrets.token_hex(6)
        config, ports = cluster_config()
        node_image = self.env.get("KIND_NODE_IMAGE")
        # kind may already have provisioned a node when kubeconfig export fails.
        record = {"name": self.name, "provider": self.provider_settings(), **ports}
        self.save(dict(record, creating=True))
        try:
            self.run("kind", "create", "cluster", "--name", self.name, "--kubeconfig", self.config,
                     "--config", "-", "--wait", "180s", *(["--image", node_image] if node_image else []),
                     input=config)
        except subprocess.CalledProcessError as error:
            # A signal can interrupt kind's own rollback.
            if error.returncode > 0:
                self.archive_failed_create()
            raise
        record["identity"] = self.config_hash()
        self.save(record)
        print(f"Cluster: {self.name}\nKubeconfig: {self.config}", flush=True)
        return record

    def node_arch(self):
        node = self.name + "-control-plane"
        return self.kubectl("get", "node", node, "-o", "jsonpath={.status.nodeInfo.architecture}", capture=True)

    def build_arch(self, builder):
        if self.state.exists():
            self.verify()
            return self.node_arch()
        # The CLI and the engine can run on different architectures.
        template = "{{.Host.OS}}/{{.Host.Arch}}" if builder == "podman" else "{{.OSType}}/{{.Architecture}}"
        platform = self.run(builder, "info", "--format", template, capture=True)
        system, _, arch = platform.partition("/")
        if system != "linux" or arch not in ("amd64", "x86_64", "arm64", "aarch64"):
            raise Failure(f"expected a Linux amd64 or arm64 {builder} engine, or set AKERNEL_TARGETARCH")
        return arch

    def build(self):
        builder = self.env.get("BUILDER", "docker")
        if builder not in ("docker", "podman"):
            raise Failure("BUILDER must be docker or podman")
        if not (ROOT / "src/sandboxd/third_party/runtime-versions.env").is_file():
            raise Failure("initialize sandboxd with git submodule update --init src/sandboxd")
        env = self.env.copy()
        # The shared builder also supports overriding just one archive.
        # kind-update can only verify the platform manifest, not Execd.
        overrides = [env.get(key) for key in ARM64_ADX]
        if any(overrides) and not all(overrides):
            raise Failure("kind-build requires both ADX_RELEASE and ADX_EXECD URL/checksum pairs together")
        env.setdefault("AKERNEL_ENABLE_KATA", "false")
        env.setdefault("AKERNEL_ENABLE_FIRECRACKER", "false")
        if "AKERNEL_TARGETARCH" not in env and not env.get("DOCKER_DEFAULT_PLATFORM"):
            env["AKERNEL_TARGETARCH"] = self.build_arch(builder)
        target = env.get("AKERNEL_TARGETARCH", env.get("DOCKER_DEFAULT_PLATFORM"))
        if target in ("arm64", "aarch64", "linux/arm64") and not any(overrides):
            env.update(ARM64_ADX)
        tag = "kind-" + secrets.token_hex(6)
        image = f"{LOCAL_REPOSITORY}:{tag}"
        self.run("bash", ROOT / "deploy/scripts/build-image.sh", "--builder", builder,
                 "--repository", LOCAL_REPOSITORY, "--tag", tag, env=env)
        with tempfile.TemporaryDirectory(dir=self.data) as tmp:
            archive = Path(tmp) / "build.tar"
            self.run(builder, "save", *(["--format", "docker-archive"] if builder == "podman" else []),
                     "-o", archive, image, env=env)
            saved, arch = local_image(archive)
            if saved != image:
                raise Failure("exported image does not match this build")
            archive.replace(self.archive)
        print(f"Built {image} (linux/{arch})\nArchive: {self.archive}")

    def load_image(self, image, archive, target):
        arch = self.node_arch()
        print(f"kind node: linux/{arch}, image: {image}", flush=True)
        if target and target != arch:
            raise Failure(f"local image targets linux/{target}, rebuild with AKERNEL_TARGETARCH={arch}")
        if archive:
            self.run("kind", "load", "image-archive", str(Path(archive).resolve()), "--name", self.name)

    def helm(self, action, *options):
        self.run("helm", action, "akernel", HERE.parent / "akernel", "--namespace", "akernel",
                 "--kubeconfig", self.config, "--kube-context", f"kind-{self.name}",
                 *options, "--wait", "--timeout", "5m")

    def up(self):
        image = self.env.get("KIND_IMAGE")
        archive = self.env.get("KIND_IMAGE_ARCHIVE")
        target = None
        if not image:
            if archive or not self.archive.exists():
                raise Failure("run make kind-build or set KIND_IMAGE=repository:tag (see deploy/kind/README.md)")
            image, target = local_image(self.archive)
            archive = self.archive
        repository, tag = image_parts(image)
        if archive and not Path(archive).is_file():
            raise Failure("KIND_IMAGE_ARCHIVE must point to an existing image archive")
        record = self.verify() if self.state.exists() else self.create()
        if record.get("installing") or record.get("installed"):
            raise Failure("an installation already exists, use make kind-update, kind-test or kind-down")
        self.load_image(image, archive, target)
        self.run("bash", ROOT / "deploy/scripts/ensure-adx-secret.sh", "--kubeconfig", self.config,
                 "--namespace", "akernel", "--name", SECRET)
        self.save(dict(record, installing=True))
        self.helm("install", "-f", HERE / "values.yaml", "--set-string",
                  f"core.image.repository={repository},core.image.tag={tag}",
                  *(["--set", "core.image.pullPolicy=Never"] if archive else []))
        self.credentials(record)
        self.ready(record)
        record["installed"] = True
        self.save(record)
        print(f"SDK environment: source {shlex.quote(str(self.data / 'sdk-env.sh'))}")

    def installed(self):
        record = self.verify()
        if not record.get("installed"):
            raise Failure("AKernel is not installed, run make kind-up first")
        return record

    def probe_adx_manifest(self, image, manifest):
        # sha256sum can finish before kubectl attaches. Read the completed Pod's logs instead.
        pod = "adx-check-" + secrets.token_hex(6)
        # The API may accept creation even if kubectl times out before receiving the response.
        label = f"akernel.io/adx-probe={pod}"
        try:
            self.kubectl(
                "-n", "akernel", "run", pod, f"--image={image}", "--labels", label,
                "--image-pull-policy=Never", "--restart=Never",
                '--overrides={"spec":{"automountServiceAccountToken":false}}',
                "--command", "--", "sh", "-ec", 'test -x /usr/local/bin/akernel-entrypoint; exec "$@"',
                "check", "sha256sum", manifest, capture=True, timeout=15,
            )
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                phase = self.kubectl("-n", "akernel", "get", "pod", pod, "-o",
                                     "jsonpath={.status.phase}", capture=True, timeout=10)
                if phase == "Succeeded":
                    return self.kubectl("-n", "akernel", "logs", pod, capture=True, timeout=10)
                if phase == "Failed":
                    raise Failure(f"ADX manifest probe failed for {image}, check the entrypoint and {manifest}")
                time.sleep(1)
            raise Failure(f"ADX manifest probe timed out for {image} after 60s")
        finally:
            try:
                self.kubectl("-n", "akernel", "delete", "pod", "-l", label, "--ignore-not-found",
                             "--wait=false", capture=True, timeout=10)
            except (OSError, subprocess.SubprocessError) as error:
                print(f"kind: failed to clean up ADX probe Pod {pod}: {error}", file=sys.stderr)

    def check_adx_release(self, image):
        # A mixed ADX rollout can change the worker inspection protocol.
        manifest = "/opt/adx/current/manifest.json"
        worker = self.node_exec("sha256sum", manifest)
        coordinator = self.kubectl("-n", "akernel", "exec", "deployment/akernel-adx-coordinator",
                                   "-c", "coordinator", "--", "sha256sum", manifest, capture=True, timeout=15)
        candidate = self.probe_adx_manifest(image, manifest)
        for source, line in (("worker", worker), ("Coordinator", coordinator), ("candidate", candidate)):
            if not re.fullmatch(r"[0-9a-f]{64}  " + re.escape(manifest), line):
                raise Failure(f"invalid ADX manifest checksum from {source}")
        if worker != coordinator or worker != candidate:
            raise Failure("kind-update requires the same ADX release. Use a fresh cluster for a different release")

    def update(self):
        record = self.installed()
        image, arch = local_image(self.archive)
        self.load_image(image, self.archive, arch)
        self.check_adx_release(image)
        self.kubectl("-n", "akernel", "get", "secret", "akernel-adx-redis-auth", "akernel-secrets",
                     "-o", "name", capture=True)
        # Check immediately before the rollout, after the potentially long import.
        with tempfile.TemporaryDirectory(dir=self.data) as tmp:
            self.check_drained(record, Path(tmp) / "public.pem")
        self.helm("upgrade", "--reuse-values", "--atomic", "--set-string", update_image_values(image))
        for resource in ("deployment/akernel-adx-coordinator", "deployment/akernel-adx-ingress-api",
                         "daemonset/akernel-node"):
            self.kubectl("-n", "akernel", "rollout", "status", resource, "--timeout=5m")
            deployed = self.kubectl("-n", "akernel", "get", resource, "-o",
                                    "jsonpath={.spec.template.spec.containers[0].image}", capture=True)
            if deployed != image:
                raise Failure(f"{resource} did not roll out the requested image")
        self.credentials(record)
        self.ready(record)
        print(f"Updated {self.name} to {image}")

    def node_exec(self, *args):
        return self.kubectl("-n", "akernel", "exec", "ds/akernel-node", "-c", "akernel-node", "--",
                            *args, capture=True, timeout=15)

    def inventory(self):
        return self.node_exec("sbox", "--address", "/run/sandboxd/sandboxd.sock", "list")

    def control(self, record, path, cert, key):
        url = f"https://127.0.0.1:{record['HTTPS_PORT']}{path}"
        return self.run(*CURL, "-f", "--cacert", cert, "--header", "@-", url,
                        input=f"X-Auth: {key}\n", capture=True)

    def check_adx_inventory(self, record, cert):
        # Pausing can release the sandboxd instance while ADX still owns its
        # checkpoint. Query as the cluster administrator, across all tenants.
        pem, key = self.read_credentials()
        cert.write_bytes(pem)
        page_size = 100
        path = f"/api/instances?pageSize={page_size}"
        seen = set()
        query = path
        while True:
            try:
                page = json.loads(self.control(record, query, cert, key))
            except (subprocess.CalledProcessError, json.JSONDecodeError):
                raise Failure("unable to verify ADX sandbox inventory") from None
            if not isinstance(page, dict):
                raise Failure("invalid ADX sandbox inventory response")
            items, token = page.get("items"), page.get("nextPageToken")
            if not isinstance(items, list) or len(items) > page_size or not isinstance(token, str) or token in seen:
                raise Failure("invalid ADX sandbox inventory page or continuation token")
            for item in items:
                # Only terminal failures can be ignored. This also protects
                # in-flight transitions such as pausing and resuming.
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                    raise Failure("invalid ADX sandbox inventory entry")
                if item.get("status") != "failed":
                    raise Failure("drain all ADX sandboxes, including paused sandboxes, before continuing")
            if not token:
                return
            seen.add(token)
            query = f"{path}&pageToken={quote(token, safe='')}"

    def check_loop_control(self):
        # The bundled runsc rootfs needs an EROFS mount even on a native filestore.
        # Opening the control device does not allocate a loop device.
        result = self.node_exec(
            "sh", "-c", "if [ -c /dev/loop-control ] && ( : <>/dev/loop-control ) 2>/dev/null; "
            "then echo ok; else echo inaccessible; fi",
        )
        if result != "ok":
            raise Failure(
                "the AKernel worker cannot open /dev/loop-control for the runsc rootfs. "
                "See 'Loop device access' in deploy/kind/README.md"
            )

    def ready(self, record):
        path = "/api/environment/v1/resources"
        data = f"http://127.0.0.1:{record['HTTP_PORT']}{path}"
        key = (self.data / "token").read_text().strip()
        # A cold Coordinator can take several probes to report capacity.
        # Report the failing check at the deadline, without logging every retry.
        deadline = time.monotonic() + 120
        print("Waiting for ADX capacity, the data listener and sandboxd (up to 120s)...", flush=True)
        while True:
            check = "ADX resource API"
            try:
                response = self.control(record, path, self.data / "public.pem", key)
                capacity = has_capacity(response)
                # The plaintext data listener must reject control requests.
                check = "ADX data listener"
                status = self.run(*CURL, "-o", os.devnull, "-w", "%{http_code}", data, capture=True)
                if not capacity:
                    check = "ADX node CPU and memory"
                elif status == "426":
                    check = "sandboxd inventory"
                    listing = self.inventory().splitlines()
                    if listing and listing[0].split() == INVENTORY_HEADER:
                        self.check_loop_control()
                        return
            except subprocess.CalledProcessError as error:
                check += f" ({error.cmd[0]} exit {error.returncode})"
            except subprocess.TimeoutExpired:
                check += " (timeout)"
            except json.JSONDecodeError:
                check += " (invalid JSON)"
            if time.monotonic() >= deadline:
                raise Failure(
                    f"{check} not ready after 120s. Check the worker's sandboxd journal and log "
                    "(see 'Worker diagnostics' in deploy/kind/README.md)"
                )
            time.sleep(3)

    def read_credentials(self):
        # Fetch just the public certificate and API key, never the TLS private key.
        encoded = self.kubectl("-n", "akernel", "get", "secret", SECRET, "-o",
                               r'jsonpath={.data.public\.pem}{" "}{.data.admin-key}', capture=True)
        try:
            pem, key = (base64.b64decode(field, validate=True) for field in encoded.split())
            key = key.strip()
            if not pem.startswith(b"-----BEGIN CERTIFICATE-----") or not re.fullmatch(rb"[0-9a-f]{64}", key):
                raise ValueError
        except ValueError:
            raise Failure("invalid local ADX certificate or bootstrap key") from None
        return pem, key.decode("ascii")

    def credentials(self, record):
        token = self.data / "token"
        cert = self.data / "public.pem"
        pem, key = self.read_credentials()
        cert.write_bytes(pem)
        token.write_text(key)
        token.chmod(0o600)
        server = f"127.0.0.1:{record['HTTPS_PORT']}"
        addresses = {
            "AKERNEL_SERVER_ADDRESS": server,
            # Authenticated port forwarding and reverse tunnels require TLS.
            "AKERNEL_GATEWAY_ADDRESS": f"https://{server}",
            "AKERNEL_BACKEND": "adx",
        }
        self.env.update(addresses)
        exports = "set +x\n"
        exports += "".join(f"export {key}={shlex.quote(value)}\n" for key, value in addresses.items())
        exports += f"export AKERNEL_VERIFY_TLS=1\nexport SSL_CERT_FILE={shlex.quote(str(cert))}\n"
        # Merge the sourcing shell's current values, including on repeated source.
        exports += """NO_PROXY="$(printf '%s' "${NO_PROXY:-},${no_proxy:-},127.0.0.1" |
    awk -v RS=, '{gsub(/^[[:space:]]+|[[:space:]]+$/, "")}
                 length && !seen[$0]++ {printf "%s%s", sep, $0; sep=","}')"
export NO_PROXY no_proxy="$NO_PROXY"
"""
        exports += f'export AKERNEL_TOKEN="$(cat {shlex.quote(str(token))})"\n'
        (self.data / "sdk-env.sh").write_text(exports)

    def test(self):
        record = self.installed()
        self.credentials(record)
        self.ready(record)
        self.run("uv", "run", "--isolated", "--no-project", "--with-editable", "./sdk/python",
                 "python", "-I", HERE / "smoke.py", self.data)

    def container_started(self, app, container):
        pods = self.kubectl("-n", "akernel", "get", "pods", "-l", f"app={app}", "-o", "json", capture=True)
        for pod in json.loads(pods)["items"]:
            for status in pod.get("status", {}).get("containerStatuses", []):
                if status["name"] != container:
                    continue
                state = status.get("state", {})
                if ("running" in state or "terminated" in state or "terminated" in status.get("lastState", {})
                        or status.get("restartCount", 0) > 0):
                    return True
        return False

    def check_drained(self, record, cert):
        # Helm can time out after either service has started. Once observed, a
        # service going offline must never turn a failed check into a pass.
        worker = record.get("installed") or record.get("worker_seen") or (self.data / "token").exists()
        worker = worker or self.container_started("node", "akernel-node")
        adx = worker or record.get("adx_seen") or self.container_started("akernel-adx-ingress-api", "ingress-api")
        if adx and not record.get("installed"):
            record.update(worker_seen=bool(worker), adx_seen=True)
            self.save(record)
        if worker:
            try:
                inventory = self.inventory()
            except (OSError, subprocess.SubprocessError):
                raise Failure(
                    "unable to verify sandboxd inventory, see 'Worker diagnostics' in deploy/kind/README.md"
                ) from None
            if inventory.split() != INVENTORY_HEADER:
                raise Failure("drain all sandboxes before continuing")
        if adx:
            self.check_adx_inventory(record, cert)

    def delete_cluster(self, record, *, force):
        # kind removes the context before deleting nodes. Keep the verified
        # kubeconfig intact so a provider failure can be retried safely.
        with tempfile.TemporaryDirectory(dir=self.data) as tmp:
            if force:
                print(f"kind: forcing deletion of {self.name} without inventory checks. "
                      "All workloads and paused sandboxes will be lost.", file=sys.stderr)
            else:
                self.check_drained(record, Path(tmp) / "public.pem")
            config = Path(tmp) / "kubeconfig"
            shutil.copyfile(self.config, config)
            self.save(dict(record, deletion="pending", provider=self.provider_settings()))
            self.run("kind", "delete", "cluster", "--name", self.name, "--kubeconfig", config,
                     env=dict(self.env, KUBECONFIG=str(config)))

    def down(self, *, force=False):
        if not self.state.exists() and not self.config.exists():
            print("No local AKernel kind cluster.")
            return
        record = self.verify(teardown=True)
        if record.get("deletion") != "complete":
            self.delete_cluster(record, force=force)
        # Save the outcome before unlinking credentials or the kubeconfig.
        # cluster.json is always the last file removed.
        self.save(dict(record, deletion="complete"))
        for name in PROFILE_FILES:
            (self.data / name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=("create", "build", "up", "update", "test", "down"))
    parser.add_argument("--force", action="store_true", help="skip inventory checks and discard all workloads on down")
    args = parser.parse_args()
    if args.force and args.command != "down":
        parser.error("--force is only valid with down")
    os.umask(0o077)
    cluster = Cluster()
    try:
        tools = {
            "create": ("kind",),
            "build": ("bash", "git"),
            "up": ("kind", "kubectl", "helm", "curl", "bash", "openssl"),
            "update": ("kind", "kubectl", "helm", "curl"),
            "test": ("kind", "kubectl", "curl", "uv"),
            # A completed deletion needs only local file cleanup. Other
            # teardown paths report missing executables when invoked.
            "down": (),
        }
        for tool in tools[args.command]:
            if not shutil.which(tool):
                raise Failure(f"{tool} is required")
        cluster.data.mkdir(parents=True, exist_ok=True)
        with (cluster.data / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure("another kind command is running in this checkout, retry when it finishes") from None
            if args.command == "down":
                cluster.down(force=args.force)
            else:
                getattr(cluster, args.command)()
    except (Failure, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"kind: {error}\n")


if __name__ == "__main__":
    main()
