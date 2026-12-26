# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Run the stock Ray + AKernel plugin acceptance test in a private kind cluster."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SD = REPO / "src/sandboxd"
RAY_COMMIT = "ed36ccdf82fc9afb65bef4b41193b5608a8cd428"
STATE = REPO / ".akernel/ray-sandboxd"
GUEST = os.getenv("SANDBOXD_TEST_IMAGE", "mirror.gcr.io/library/python:3.12-slim")
CONFIG = STATE / "kubeconfig"
RECORD = STATE / "cluster.json"
OWNER_LABEL = "akernel.io/ray-test"
AUTH_SECRET = "ray-sandboxd-cluster-auth"
AUTH_DIR = "/run/ray-cluster-auth"
SANDBOXD_DATA = "/var/lib/sandboxd"
# Keep the raylet probe outside ray start's default worker pool (10002-19999).
NODE_MANAGER_PORT = 20001
CONNECTION = os.getenv("CONTAINER_CONNECTION", "podman-machine-default-root")
ENV = dict(
    os.environ,
    KIND_EXPERIMENTAL_PROVIDER="podman",
    CONTAINER_CONNECTION=CONNECTION,
    KUBECONFIG=str(CONFIG),
)
for key in ("CONTAINER_HOST", "DOCKER_HOST", "DOCKER_CONTEXT"):
    ENV.pop(key, None)
for key in ("NO_PROXY", "no_proxy"):
    ENV[key] = ENV.get(key, "") + ",localhost,127.0.0.1"


def run(*args, capture=False, data=None, cwd=None, env=None):
    result = subprocess.run(
        [str(x) for x in args],
        env=env or ENV,
        cwd=cwd,
        input=data,
        text=not isinstance(data, bytes),
        stdout=subprocess.PIPE if capture else None,
        check=True,
    )
    return result.stdout.strip() if capture else None


def git(root, *args):
    return run("git", "-C", root, *args, capture=True)


def inputs():
    for tool in ("curl", "go", "git", "tar", "podman", "kind", "kubectl"):
        if not shutil.which(tool):
            raise SystemExit(f"Missing tool: {tool}")
    pin = git(REPO, "rev-parse", "HEAD:src/sandboxd")
    git(SD, "cat-file", "-e", pin + ":configs/sandboxd.toml")
    run("bash", "-n", HERE / "node.sh")
    if not os.getenv("AKERNEL_IMAGE"):
        raise SystemExit("Set AKERNEL_IMAGE to a local AKernel all-in-one image")
    wheels = []
    for name, prefix in (
        ("RAY_WHEEL", "ray-"),
        ("PLUGIN_WHEEL", "akernel_ray_backend-"),
    ):
        wheel = Path(os.getenv(name, "")).resolve()
        if (
            not wheel.name.startswith(prefix)
            or wheel.suffix != ".whl"
            or not wheel.is_file()
        ):
            raise SystemExit(f"Set {name} to the {prefix}*.whl file")
        wheels.append(wheel)
    with zipfile.ZipFile(wheels[0]) as archive:
        if RAY_COMMIT.encode() not in archive.read("ray/_version.py"):
            raise SystemExit(f"Expected the official Ray wheel for {RAY_COMMIT}")
    print(f"Ray {RAY_COMMIT}, sandboxd {pin}, Podman connection {CONNECTION}")
    return pin, wheels


def pins(path):
    return dict(
        line.strip().split("=", 1)
        for line in path.read_text().splitlines()
        if line and line[0].isupper() and "=" in line
    )


def stage_gvisor(context, src, arch):
    # A cached AKernel image may carry a different runsc release. Stage the
    # entire archive selected by the same gitlink as the daemon.
    manifest = pins(src / "third_party/runtime-versions.env")
    prefix = "GVISOR_" + arch.upper()
    digest = manifest[prefix + "_SHA512"]
    release = manifest["GVISOR_RELEASE"]
    stage = context / "gvisor"
    stage.mkdir()
    archive = stage / "gvisor.tar.bz2"
    cache = STATE / f"{digest}.tar.bz2"
    if cache.exists():
        shutil.copyfile(cache, archive)
    else:
        run(
            "curl",
            "-fsSL",
            "--proto",
            "=https",
            "--retry",
            "5",
            "--output",
            archive,
            manifest[prefix + "_URL"],
        )
    sha = hashlib.sha512()
    with archive.open("rb") as data:
        for chunk in iter(lambda: data.read(1024 * 1024), b""):
            sha.update(chunk)
    if sha.hexdigest() != digest:
        raise SystemExit(f"Invalid gVisor {release} {arch} archive digest")
    if not cache.exists():
        with tempfile.TemporaryDirectory(dir=STATE) as pending:
            staged = Path(pending) / "archive"
            shutil.copyfile(archive, staged)
            staged.replace(cache)
    shutil.copyfile(src / "third_party/install-gvisor.sh", stage / "install-gvisor.sh")
    shutil.copyfile(
        REPO / "builder/scripts/verify-elf-arch.sh", stage / "verify-elf-arch.sh"
    )
    print(f"Verified gVisor {release} for {arch} (SHA-512 {digest})")
    return release, digest


def prepare(context, pin, arch, wheels):
    for name in ("Containerfile", "node.sh", "driver.py", "live.py"):
        shutil.copyfile(HERE / name, context / name)
    shutil.copyfile(
        REPO / "builder/scripts/apt-get-update.sh", context / "apt-get-update.sh"
    )
    (context / "ray_commit").write_text(RAY_COMMIT + "\n")
    (context / "wheels").mkdir()
    for wheel in wheels:
        shutil.copyfile(wheel, context / "wheels" / wheel.name)
    # Export only the pinned source. Local edits and registry credentials stay out.
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp)
        git(SD, "archive", "--format=tar", "-o", src / "src.tar", pin)
        run("tar", "xf", src / "src.tar", "-C", src)
        run(
            sys.executable,
            REPO / "integrations/ray-sandboxd/worker/build.py",
            "--source",
            src,
            "--arch",
            arch,
            "--output",
            context / "sandboxd",
        )
        config = context / "config"
        config.mkdir()
        shutil.copyfile(
            REPO / "deploy/standalone/config/config.json", config / "oci.json"
        )
        for name in ("registry.json", "oss.json"):
            shutil.copyfile(src / "configs" / name, config / name)
        (config / "registry_auths.json").write_text('{"auths":{}}\n')
        (config / "oss_auths.json").write_text("{}\n")
        toml = (src / "configs/sandboxd.toml").read_text()
        for old, new in [
            ('runsc = ""', 'runsc = "/etc/sandboxd/oci.json"'),
            ("10.88.0.1/24", "10.190.44.1/22"),
            ("enable_network_acl = false", "enable_network_acl = true"),
            ('# chunk_db_size = "100GiB"', 'chunk_db_size = "2GiB"'),
        ]:
            if old not in toml:
                raise SystemExit(f"Missing sandboxd setting: {old}")
            toml = toml.replace(old, new)
        (config / "sandboxd.toml").write_text(toml)
        return stage_gvisor(context, src, arch)


def pod(role, image, head_ip=None):
    env = [
        {"name": "POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
        {"name": "RAY_AUTH_MODE", "value": "token"},
        {"name": "RAY_AUTH_TOKEN_PATH", "value": f"{AUTH_DIR}/token"},
    ]
    container = {
        "name": role,
        "image": image,
        "imagePullPolicy": "Never",
        "command": ["/bin/bash", "/opt/smoke/node.sh"],
        "args": [role],
        "env": env,
        "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}},
        "volumeMounts": [
            {"name": "shm", "mountPath": "/dev/shm"},
            {"name": "ray-auth", "mountPath": AUTH_DIR, "readOnly": True},
        ],
        "securityContext": {"runAsUser": 0, "privileged": role == "worker"},
    }
    volumes = [
        {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "512Mi"}},
        {
            "name": "ray-auth",
            "secret": {"secretName": AUTH_SECRET, "defaultMode": 0o400},
        },
    ]
    if role == "worker":
        env.extend(
            [
                {"name": "HEAD_IP", "value": head_ip},
                {
                    "name": "RAY_SANDBOX_BACKEND",
                    "value": "akernel_ray_backend:SandboxdSandboxBackend",
                },
            ]
        )
        # Both OCI lower layers and runsc's private upper/work directories
        # must be off the container's overlay filesystem.
        volumes.append({"name": "sandboxd-data", "emptyDir": {}})
        container["volumeMounts"].append(
            {"name": "sandboxd-data", "mountPath": SANDBOXD_DATA}
        )
    container["readinessProbe"] = {
        "tcpSocket": {"port": NODE_MANAGER_PORT if role == "worker" else 6379},
        "periodSeconds": 2,
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": f"ray-{role}", "namespace": "default"},
        "spec": {
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "enableServiceLinks": False,
            "containers": [container],
            "volumes": volumes,
        },
    }


def kubectl(name, *args, **kwargs):
    return run(
        "kubectl",
        "--kubeconfig",
        CONFIG,
        "--context",
        "kind-" + name,
        "-n",
        "default",
        *args,
        **kwargs,
    )


def driver(name, action, *args):
    command = ["exec"]
    data = None
    if action == "test":
        sdk = Path(os.getenv("SDK_WHEEL", ""))
        if not sdk.is_file() or not sdk.match("akernel_sdk-*-py3-none-any.whl"):
            raise SystemExit(
                "Set SDK_WHEEL to the built akernel_sdk-*-py3-none-any.whl"
            )
        command.append("-i")
        data = sdk.read_bytes()
    kubectl(
        name,
        *command,
        "ray-head",
        "--",
        "python",
        "/opt/smoke/driver.py",
        action,
        *args,
        data=data,
    )


def create_pods(name, image):
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": AUTH_SECRET},
        "type": "Opaque",
        "immutable": True,
        "stringData": {"token": secrets.token_hex(32)},
    }
    kubectl(name, "create", "-f", "-", data=json.dumps(secret))

    ip = None
    for role in ("head", "worker"):
        spec = pod(role, image, ip)
        kubectl(name, "create", "-f", "-", data=json.dumps(spec))
        ip = wait_ready(name, role)
    driver(name, "serve")


def get_pod(name, role):
    raw = kubectl(
        name,
        "get",
        "pod",
        f"ray-{role}",
        "--ignore-not-found",
        "-o",
        "json",
        capture=True,
    )
    return json.loads(raw) if raw else None


def wait_ready(name, role, timeout=180):
    # With restartPolicy=Never a terminated container cannot become Ready.
    deadline = time.monotonic() + timeout
    while True:
        current = get_pod(name, role)
        if not current:
            raise SystemExit(f"ray-{role} disappeared during startup")
        status = current.get("status", {})
        phase = status.get("phase", "Pending")
        if phase in ("Failed", "Succeeded") or any(
            "terminated" in c.get("state", {})
            for c in status.get("containerStatuses", [])
        ):
            break
        if any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in status.get("conditions", [])
        ):
            return status["podIP"]
        if time.monotonic() >= deadline:
            break
        time.sleep(2)
    for args in (
        ("describe", "pod", f"ray-{role}"),
        ("logs", f"ray-{role}", "--tail=80"),
    ):
        try:
            kubectl(name, *args)
        except subprocess.CalledProcessError:
            pass
    raise SystemExit(
        f"ray-{role} did not become ready (phase={phase}). See diagnostics above."
    )


def save(record):
    staged = RECORD.with_suffix(".tmp")
    staged.write_text(json.dumps(record) + "\n")
    staged.replace(RECORD)


def live_node(record):
    """Check everything kind deletes by name, including stopped nodes and volumes."""
    name = record["name"]
    node = name + "-control-plane"
    nodes = run("kind", "get", "nodes", "--name", name, capture=True).splitlines()
    volumes = run(
        "podman", "volume", "ls", "--filter", f"label={node}", "--quiet", capture=True
    ).splitlines()
    if not nodes:
        # Never turn a failed inspection or an unlabelled replacement into absence.
        inventory = run(
            "podman",
            "ps",
            "-a",
            "--no-trunc",
            "--format",
            "{{.ID}} {{.Names}}",
            capture=True,
        )
        for line in inventory.splitlines():
            identifier, current = line.split(maxsplit=1)
            if current == node or identifier == record["node"]:
                raise SystemExit(f"Unexpected Podman container for {name}")
        if volumes:
            raise SystemExit(
                f"Podman volumes remain for {name}. Inspect before retrying."
            )
        return None
    if nodes != [node]:
        raise SystemExit(f"Unexpected kind nodes for {name}")
    (info,) = json.loads(run("podman", "container", "inspect", node, capture=True))
    identifier = info.get("Id") or info.get("ID")
    labels = info["Config"].get("Labels") or {}
    attached = {
        mount["Name"]
        for mount in info.get("Mounts", [])
        if mount.get("Type") == "volume" and mount.get("Destination") == "/var"
    }
    if (
        not re.fullmatch("[0-9a-f]{64}", identifier or "")
        or info.get("Name", "").lstrip("/") != node
        or labels.get("io.x-k8s.kind.cluster") != name
        or labels.get("io.x-k8s.kind.role") != "control-plane"
        or not set(volumes) <= attached
    ):
        raise SystemExit(f"Unexpected kind identity or volumes for {name}")
    if record["node"] is not None:
        if identifier != record["node"]:
            raise SystemExit(f"Podman node identity changed for {name}")
    else:
        # Before kubeconfig export kind writes node labels into kubeadm.conf.
        # A same-name replacement must never be adopted on the name alone.
        marker = record.get("owner", "")
        if not re.fullmatch("[0-9a-f]{32}", marker):
            raise SystemExit(f"No saved ownership marker for {name}")
        run(
            "podman",
            "exec",
            identifier,
            "grep",
            "-Fq",
            f"{OWNER_LABEL}={marker}",
            "/kind/kubeadm.conf",
        )
    return identifier


def build_image(tmp, image):
    pin, wheels = inputs()
    base = os.environ["AKERNEL_IMAGE"]
    (metadata,) = json.loads(run("podman", "image", "inspect", base, capture=True))
    arch = metadata["Architecture"]
    host = run(
        "podman",
        "info",
        "--format",
        "{{.Host.Arch}} {{.Host.Security.Rootless}}",
        capture=True,
    )
    if arch not in ("arm64", "amd64") or host != f"{arch} false":
        raise SystemExit(
            "Select a matching rootful Podman connection using CONTAINER_CONNECTION"
        )
    distill = pins(REPO / "builder/distill-fs-versions.env")
    labels = metadata.get("Labels") or metadata["Config"]["Labels"]
    if (
        labels.get("org.akernel.distill-fs.archive.sha256")
        != distill[f"DISTILL_FS_{arch.upper()}_SHA256"]
    ):
        raise SystemExit("Use an AKernel image with the pinned distill-fs release")
    context = tmp / "context"
    context.mkdir()
    release, digest = prepare(context, pin, arch, wheels)
    run(
        "podman",
        "build",
        "--pull=never",
        "--http-proxy=false",
        "--build-arg",
        f"BASE={base}",
        "--build-arg",
        f"ARCH={arch}",
        "--build-arg",
        f"GVISOR_SHA512={digest}",
        "--build-arg",
        "DISTILL_VERSION=" + distill["DISTILL_FS_RELEASE"].removeprefix("v"),
        "--label",
        f"org.akernel.gvisor.release={release}",
        "--label",
        f"org.akernel.gvisor.archive.sha512={digest}",
        "-t",
        image,
        context,
    )


def up():
    if RECORD.exists() or CONFIG.exists():
        raise SystemExit(f"Existing profile at {STATE}. Check status or down first.")
    name = "ak-ray-" + secrets.token_hex(5)
    image = f"localhost/akernel-ray-test:{name}"
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        build_image(tmp, image)
        bundle = tmp / "ray.tar"
        run("podman", "save", "--format", "docker-archive", "-o", bundle, image)
        print(f"Creating dedicated cluster {name} with image {image}")
        options = (
            ["--image", os.environ["KIND_NODE_IMAGE"]]
            if os.getenv("KIND_NODE_IMAGE")
            else []
        )
        record = {
            "name": name,
            "connection": CONNECTION,
            "image": image,
            "node": None,
            "owner": secrets.token_hex(16),
        }
        config = {
            "kind": "Cluster",
            "apiVersion": "kind.x-k8s.io/v1alpha4",
            "nodes": [
                {"role": "control-plane", "labels": {OWNER_LABEL: record["owner"]}}
            ],
        }
        # Persist ownership before kind starts, even if the parent is interrupted.
        save(record)
        run(
            "kind",
            "create",
            "cluster",
            "--name",
            name,
            "--kubeconfig",
            CONFIG,
            "--config",
            "-",
            "--retain",
            "--wait",
            "180s",
            *options,
            data=json.dumps(config),
        )
        record["node"] = live_node(record)
        if not record["node"]:
            raise SystemExit(f"Missing kind node for {name}")
        record["config_sha256"] = hashlib.sha256(CONFIG.read_bytes()).hexdigest()
        save(record)
        run("podman", "update", "--pids-limit", "8192", record["node"])
        run("kind", "load", "image-archive", bundle, "--name", name)
    create_pods(name, image)


def existing(action):
    if not RECORD.is_file():
        if action == "down" and not RECORD.exists() and not CONFIG.exists():
            return
        raise SystemExit(f"No test profile in {STATE}")
    state = json.loads(RECORD.read_text())
    name = state["name"]
    if (
        not re.fullmatch("ak-ray-[0-9a-f]{10}", name)
        or not CONNECTION
        or state["connection"] != CONNECTION
        or run(
            "podman", "info", "--format", "{{.Host.Security.Rootless}}", capture=True
        )
        != "false"
    ):
        raise SystemExit("Invalid profile or changed Podman connection.")
    if (
        CONFIG.exists()
        and "config_sha256" in state
        and hashlib.sha256(CONFIG.read_bytes()).hexdigest() != state["config_sha256"]
    ):
        raise SystemExit("Local kubeconfig changed. Refusing to operate.")
    node = live_node(state)
    if action == "down":
        if node:
            state.update(node=node, deleting=True)
            save(state)
            # kind removes its context before it deletes nodes. Keep the original
            # intact on partial failure, including when creation never exported it.
            with tempfile.TemporaryDirectory(dir=STATE) as tmp:
                config = Path(tmp) / "kubeconfig"
                run(
                    "kind",
                    "delete",
                    "cluster",
                    "--name",
                    name,
                    "--kubeconfig",
                    config,
                    env=dict(ENV, KUBECONFIG=str(config)),
                )
            if live_node(state):
                raise SystemExit(f"Kind node still present for {name}. Retry down.")
        CONFIG.unlink(missing_ok=True)
        RECORD.unlink()
    elif not state["node"] or state.get("deleting") or not node or not CONFIG.is_file():
        raise SystemExit(f"Incomplete cluster {name}. Retry down.")
    elif action == "test":
        driver(name, "test", GUEST)
    else:
        kubectl(name, "get", "pods", "-o", "wide")
        for role in ("head", "worker"):
            kubectl(name, "logs", "ray-" + role, "--tail=60")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "up", "test", "status", "down"))
    action = parser.parse_args().action
    if action == "check":
        inputs()
        return
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as profile:
        try:
            fcntl.flock(profile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("A test or cluster operation is already in progress.")
        if action == "up":
            up()
        else:
            existing(action)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
