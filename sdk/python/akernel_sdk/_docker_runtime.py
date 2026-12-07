"""Managed Docker runtime using sandboxd's shared ROFS and private upper mounts."""

from __future__ import annotations

import json
import logging
import re
import shlex
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from ._backends.errors import CommandExitException
from ._image_plan import DockerImagePreparationError, ImageMountPlan
from .types import Mount

if TYPE_CHECKING:
    from .sandbox import Sandbox


_LOG = logging.getLogger(__name__)
_GUEST_ROOT = "/opt/akernel-docker-runtime"


_CHECK_RUNTIME_TOOLS = r"""set -eu
for tool in docker dockerd containerd ctr; do
    command -v "$tool" >/dev/null 2>&1 || {
        echo "Docker runtime image is missing $tool" >&2
        exit 127
    }
done
ready=true
for tool in bash python3 findmnt mount tar xz realpath usermod; do
    command -v "$tool" >/dev/null 2>&1 || ready=false
done
if [ "$ready" = false ]; then
    if ! command -v apk >/dev/null 2>&1; then
        printf '%s\n' 'Missing Docker support tools; install bash, python3,' \
            'util-linux, coreutils, shadow, tar and xz in the runtime image.' >&2
        exit 127
    fi
    printf '%s\n' install
fi
"""


@dataclass(frozen=True)
class DockerRuntime:
    """Prepare a private Docker daemon inside a fresh sandbox.

    Pass sandbox_options() to both fresh creation and from_snapshot(). Call
    start() only on fresh creation: snapshot restore retains the actual daemon,
    containers, sockets and bridge processes. The public default_image provides
    Docker, containerd and Compose; fresh startup installs missing Alpine support
    packages. Custom images must provide these tools. The matching helper is
    source-built from builder/image-bridge, or preinstalled by the operator at
    /opt/akernel-image-bridge. No code is downloaded at runtime.
    """

    default_image: ClassVar[str] = "docker.io/library/docker:28.3.3-dind"

    images: ImageMountPlan | None = None
    bridge_binary: Path | None = None
    writable_mb: int = 1024
    writable_backing: str = "file"
    log_dir: Path | None = None
    profile: str | None = None

    @classmethod
    def managed(cls, *, log_dir: Path | None = None) -> DockerRuntime:
        """Prepare Compose with the durable runtime selected by the deployment."""
        from ._ephemeral_images import Retention

        selected = Retention().request("compose-runtime")["profile"]
        if not isinstance(selected, str):
            raise ValueError("Invalid managed Compose runtime")
        return cls(profile=selected, log_dir=log_dir)

    def __post_init__(self) -> None:
        if self.profile is not None:
            if (
                not isinstance(self.profile, str)
                or re.fullmatch(r"[a-z][a-z0-9-]{0,62}", self.profile) is None
            ):
                raise ValueError("Invalid managed runtime profile")
            if self.images is not None or self.bridge_binary is not None:
                raise ValueError(
                    "Managed runtime profile owns image preparation and helpers"
                )
        if (
            isinstance(self.writable_mb, bool)
            or not isinstance(self.writable_mb, int)
            or self.writable_mb < 1
        ):
            raise ValueError("writable_mb must be a positive integer")
        if self.writable_backing not in {"file", "memory"}:
            raise ValueError("writable_backing must be file or memory")
        if self.bridge_binary is not None and not Path(self.bridge_binary).is_file():
            raise ValueError("bridge_binary must be an existing matching executable")

    @property
    def _named_images(self) -> bool:
        return self.images is not None and self.images.kind == "docker-images"

    def sandbox_options(
        self, *, runtime: str | None = None, node_id: str | None = None
    ) -> dict[str, Any]:
        """Options for fresh creation or restore. Named images require runsc."""
        options: dict[str, Any] = {}
        if self._named_images and runtime not in (None, "runsc"):
            assert self.images is not None
            raise DockerImagePreparationError(
                "unsupported_runtime",
                self.images.aliases,
                f"named Docker images require linux/amd64 runsc, got {runtime!r}",
            )
        if self._named_images and self.images is not None and node_id is None:
            v6 = [
                ref
                for ref, version in self.images.rafs_versions.items()
                if version == "6"
            ]
            if v6:
                raise DockerImagePreparationError(
                    "unsupported_format",
                    v6,
                    "Select a worker with native RAFS v6 support via "
                    "sandbox_options(node_id=...)",
                )
        if node_id is not None:
            if not isinstance(node_id, str) or not node_id.strip():
                raise ValueError("node_id must be a non-empty string")
            options["node_id"] = node_id
        if runtime is not None:
            options["runtime"] = runtime
        if self.profile is not None:
            options["extra_config"] = {"managedRuntimeProfile": self.profile}
            return options
        if self.images is None:
            return options
        options["mounts"] = self.images.mounts(Mount)
        if self.writable_backing == "file":
            options["extra_config"] = {
                "fileBackedTmpfsMounts": [
                    {
                        "target": "/var/lib/akernel-image-snapshots",
                        "sizeMB": self.writable_mb,
                    }
                ]
            }
        return options

    def _log(self, name: str, content: str) -> None:
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            (self.log_dir / name).write_text(content)

    @contextmanager
    def _image_stage(self, stage: str) -> Iterator[None]:
        try:
            yield
        except Exception as exc:
            if not self._named_images or isinstance(exc, DockerImagePreparationError):
                raise
            assert self.images is not None
            detail = (
                (exc.stderr.strip().splitlines() or [str(exc)])[-1]
                if isinstance(exc, CommandExitException)
                else str(exc)
            )
            affected = list(self.images.aliases)
            if isinstance(exc, CommandExitException) and stage == "registration":
                try:
                    failure = json.loads(detail)
                except ValueError:
                    failure = None
                if isinstance(failure, dict) and isinstance(
                    failure.get("references"), list
                ):
                    affected = [
                        name
                        for name, ref in self.images.aliases.items()
                        if ref in failure["references"] or name in failure["references"]
                    ] or affected
                    detail = failure.get("detail", detail)
            raise DockerImagePreparationError(stage, affected, detail) from exc

    def _bridge(self, sandbox: Sandbox) -> list[str]:
        plan = self.images
        if plan is None:
            return ["--storage-driver=vfs"]
        remote = _GUEST_ROOT
        sandbox.files.make_dir(remote + "/metadata")
        sandbox.files.write(
            remote + "/metadata/plan.json",
            json.dumps(
                {
                    "images": plan.images,
                    "services": plan.services,
                    "aliases": plan.aliases,
                    "automatic": plan.automatic,
                    "kind": plan.kind,
                }
            ),
        )
        for name in sorted(
            {b["file"] for image in plan.images for b in image["blobs"]}
        ):
            sandbox.files.copy_from_local(
                str(plan.directory / name), remote + "/metadata/" + name
            )
        if self.bridge_binary is not None:
            sandbox.files.copy_from_local(
                str(self.bridge_binary), "/opt/akernel-image-bridge"
            )
            sandbox.commands.run(
                "chmod 755 /opt/akernel-image-bridge", timeout=20, check=True
            )
        if self._named_images:
            with self._image_stage("unsupported_runtime"):
                capability = sandbox.commands.run(
                    "/opt/akernel-image-bridge --mode capabilities",
                    timeout=15,
                    check=True,
                )
                if json.loads(capability.stdout).get("docker_images_schema") != 1:
                    raise ValueError(
                        "install the matching image bridge for named Docker images"
                    )
        # A packaged module is a wheel/sdist resource, not a Harbor source path.
        sandbox.files.copy_from_local(
            str(Path(__file__).with_name("_image_bridge_guest.py")),
            remote + "/start.py",
        )
        command = shlex.join(
            [
                "python3",
                remote + "/start.py",
                "--root",
                remote,
                "--plan",
                remote + "/metadata/plan.json",
                "--writable-tmpfs-mb",
                str(self.writable_mb),
                "--writable-backing",
                self.writable_backing,
            ]
        )
        try:
            result = sandbox.commands.run(command, timeout=150, check=True)
            self._log("startup.log", result.stdout + result.stderr)
        except Exception:
            try:
                logs = sandbox.commands.run(
                    f"tail -100 {remote}/snapshotter.log {remote}/containerd.log "
                    f"{remote}/image-registration.log",
                    timeout=20,
                    check=True,
                )
                self._log("services.log", logs.stdout + logs.stderr)
            except Exception:
                pass
            raise
        flags = json.loads(result.stdout)
        if not isinstance(flags, list) or not all(isinstance(x, str) for x in flags):
            raise ValueError("Image bridge returned invalid Docker arguments")
        return flags

    def start(self, sandbox: Sandbox, *, network: str = "bridge") -> None:
        """Start bridge, containerd and dockerd once; caller owns sandbox cleanup.

        Never call on a connected/restored sandbox. Fail closed on an existing
        daemon so a retry cannot replace its mounted image/upper state.
        """
        if self.profile is not None:
            if network != "bridge":
                raise ValueError(
                    "Managed runtime profile owns Docker network configuration"
                )
            result = sandbox.commands.run(
                "python3 /usr/lib/akernel/compose.py start", timeout=180, check=True
            )
            self._log("startup.log", result.stdout + result.stderr)
            return
        if network not in {"host", "bridge"}:
            raise ValueError("Docker network must be host or bridge")
        started = time.monotonic()
        guard = "test ! -S /var/run/docker.sock"
        if self._named_images:
            # Claim fresh startup before uploading metadata or starting helpers.
            guard += " && mkdir /run/akernel-docker-images-started"
        with self._image_stage("startup"):
            sandbox.commands.run(guard, timeout=20, check=True)
        with self._image_stage("unsupported_runtime"):
            tools = sandbox.commands.run(
                shlex.join(["sh", "-c", _CHECK_RUNTIME_TOOLS]), timeout=20, check=True
            )
        if tools.stdout.strip() == "install":
            with self._image_stage("startup"):
                sandbox.commands.run(
                    "apk add --no-cache bash python3 coreutils "
                    "util-linux shadow tar xz",
                    timeout=300,
                    check=True,
                )
        if not self._named_images:
            sandbox.commands.run(
                "docker compose version >/dev/null", timeout=20, check=True
            )
        with self._image_stage("registration"):
            flags = self._bridge(sandbox)
        with self._image_stage("startup"):
            self._start_dockerd(sandbox, flags, network)
        if self._named_images:
            assert self.images is not None
            with self._image_stage("registration"):
                sandbox.commands.run(
                    f"python3 {_GUEST_ROOT}/start.py --verify "
                    f"--plan {_GUEST_ROOT}/metadata/plan.json",
                    timeout=max(
                        60,
                        30 * (len(self.images.images) * 2 + len(self.images.aliases)),
                    ),
                    check=True,
                )
            _LOG.info(
                "Docker startup and image verification completed in %.3fs for %s",
                time.monotonic() - started,
                self.images.aliases,
            )

    def _start_dockerd(self, sandbox: Sandbox, flags: list[str], network: str) -> None:
        if network == "host":
            flags += ["--iptables=false", "--ip6tables=false", "--bridge=none"]
        else:
            # gVisor supports legacy SNAT, but not all of Docker's netfilter
            # matchers. Keep Docker's bridges/IPAM/DNS and userland port proxies;
            # configure forwarding inside this sandbox rather than rewriting
            # service networks or installing rules on the node.
            script = Path(__file__).with_name("_docker_network_guest.py").read_text()
            sandbox.commands.run(
                shlex.join(["python3", "-c", script, "bootstrap"]),
                timeout=20,
                check=True,
            )
            flags += ["--iptables=false", "--ip6tables=false", "--userland-proxy=true"]
        sandbox.commands.run(
            "PATH=/opt/akernel-docker-runtime/network-bin:"
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
            + shlex.join(["dockerd", *flags])
            + " > /var/log/akernel-dockerd.log 2>&1",
            background=True,
        )
        for _ in range(30):
            try:
                sandbox.commands.run("docker info", timeout=10, check=True)
                return
            except Exception:
                time.sleep(2)
        logs = sandbox.commands.run(
            "cat /var/log/akernel-dockerd.log", timeout=10, check=True
        )
        self._log("dockerd.log", logs.stdout + logs.stderr)
        raise RuntimeError(
            "Docker daemon readiness failed; inspect /var/log/akernel-dockerd.log"
        )

    @staticmethod
    def reconnect_network(sandbox: Sandbox, *, network: str = "bridge") -> None:
        """Refresh owned egress rules after a new outer TAP is assigned.

        Call after snapshot restore, before resuming work. This never starts
        dockerd, containers, image helpers or listeners. It preserves inner
        connections; external connections do not gain IP-migration guarantees.
        """
        if network not in {"host", "bridge"}:
            raise ValueError("Docker network must be host or bridge")
        if network == "bridge":
            script = Path(__file__).with_name("_docker_network_guest.py").read_text()
            sandbox.commands.run(
                shlex.join(["python3", "-c", script, "reconnect"]),
                timeout=20,
                check=True,
            )
