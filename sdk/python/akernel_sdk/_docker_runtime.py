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

    Pass sandbox_options() to fresh creation and restore. Call start() once
    on a fresh sandbox. The default runtime uses the node's DinD launcher
    and needs an explicit writable_mb for Docker. Managed profiles and image
    plans supply their own helpers. Restore retains the running daemon.
    """

    default_image: ClassVar[str] = "docker.io/library/docker:28.3.3-dind"

    images: ImageMountPlan | None = None
    bridge_binary: Path | None = None
    writable_mb: int | None = None
    writable_backing: str = "file"
    log_dir: Path | None = None
    profile: str | None = None

    @classmethod
    def managed(cls, *, log_dir: Path | None = None) -> DockerRuntime:
        """Prepare Compose with the durable runtime selected by the deployment."""
        from ._ephemeral_images import Retention

        receipt = Retention().request("compose-runtime")
        return cls._from_selection(receipt, log_dir)

    def _for_fresh_compose(self) -> DockerRuntime:
        # Direct DockerRuntime construction and all restore operations stay offline.
        if type(self) is not DockerRuntime or self.profile is None:
            return self
        from ._ephemeral_images import Retention

        receipt = Retention.explicit_compose_runtime(self.profile)
        if receipt is None:
            return self
        if (
            receipt.get("profile") != self.profile
            or receipt.get("equivalent_profile") != self.profile
            or receipt.get("runtime_mode") != "dind-images-v1"
        ):
            raise ValueError(
                "Deployment did not authorize this equivalent Compose reader"
            )
        return self._from_selection(receipt, self.log_dir)

    @classmethod
    def _from_selection(
        cls, receipt: dict[str, Any], log_dir: Path | None
    ) -> DockerRuntime:
        from ._ephemeral_images import Retention

        selected = receipt["profile"]
        if not isinstance(selected, str):
            raise ValueError("Invalid managed Compose runtime")
        legacy = _SelectedNamedRuntime(profile=selected, log_dir=log_dir)
        if "runtime_mode" not in receipt:
            if "placement_version" in receipt:
                raise ValueError(
                    "Managed Compose placement version requires runtime_mode"
                )
            return legacy
        mode = receipt["runtime_mode"]
        if mode not in ("dind-images-v1", "dind-build-v1"):
            raise ValueError("Unknown managed Compose runtime mode")
        if not Retention.accepts_build_helper():
            raise ValueError("Ordinary managed Compose requires verified ADX HTTPS")
        from ._resources import admits_storage, resources

        version = receipt.get("placement_version", 1)
        if type(version) is not int or version not in (1, 2):
            raise ValueError("Unknown managed Compose placement version")
        key = "AKERNEL_COMPOSE_RUNTIME_" + selected
        for node in resources():
            if node.status != 0 or key not in node.labels:
                continue
            values = node.labels[key]
            if len(values) != 1:
                raise ValueError("Ambiguous managed Compose runtime configuration")
            match = re.fullmatch(
                re.escape(mode) + r" ([a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+"
                r"@sha256:[0-9a-f]{64}) ([1-9][0-9]{0,13}) ([1-9][0-9]{0,13})",
                values[0],
            )
            if match is None:
                raise ValueError("Unsupported managed Compose runtime configuration")
            image, upper, total = match.groups()
            if not (0 < int(upper) < int(total) < 1 << 44):
                raise ValueError("Invalid managed Compose storage geometry")
            if version == 2:
                if not admits_storage(node, int(total)):
                    continue
            elif total not in node.labels.get(
                "AKERNEL_RUNTIME_PROFILE_" + selected, []
            ):
                raise ValueError("Invalid managed Compose storage geometry")
            endpoints = (
                tuple(node.labels.get("AKERNEL_BUILD_ENDPOINT_V1", ()))
                if mode == "dind-build-v1"
                else ()
            )
            if mode == "dind-build-v1" and not endpoints:
                raise ValueError("No approved BuildKit endpoint for managed Compose")
            return _OrdinaryComposeRuntime(
                profile=selected, log_dir=log_dir, writable_mb=int(upper),
                tool_image=image, worker=node.id, total_mb=int(total),
                mode=mode, build_endpoints=endpoints,
            )
        raise ValueError("No ready node for the advertised managed Compose runtime")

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
        if self.writable_mb is None and self.images is not None:
            # Pre-registered image plans retain their existing default.
            object.__setattr__(self, "writable_mb", 1024)
        if self.writable_mb is not None and (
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
        self, *, runtime: str | None = None, node_id: str | None = None,
        restore: bool = False,
    ) -> dict[str, Any]:
        """Use restore=True for a captured runtime. Named images require runsc."""
        options: dict[str, Any] = {}
        if self._named_images and runtime not in (None, "runsc"):
            assert self.images is not None
            raise DockerImagePreparationError(
                "unsupported_runtime",
                self.images.aliases,
                f"named Docker images require linux/amd64 runsc, got {runtime!r}",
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
            if runtime not in (None, "runsc"):
                raise ValueError("DinD requires the runsc runtime")
            if self.writable_mb is None or self.writable_backing != "file":
                raise ValueError("DinD requires explicit writable_mb and file backing")
            options["extra_config"] = {
                "dind": True,
                "dockerStorageMB": self.writable_mb,
            }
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
        assert plan is not None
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

    def _start_dind(self, sandbox: Sandbox) -> None:
        launcher = "/__dind/start-docker"
        if not sandbox.files.exists(launcher):
            raise ValueError(
                "Create the sandbox with dind=true and dockerStorageMB on a "
                "node with DinD tools enabled"
            )
        # Preserve guest settings such as DNS and address pools. Keep both
        # input files intact and give the node's required settings priority.
        guest = "/etc/docker/daemon.json"
        command = launcher
        if sandbox.files.exists(guest):
            config = json.loads(sandbox.files.read(guest))
            defaults = json.loads(sandbox.files.read("/__dind/daemon.json"))
            config.setdefault("features", {}).update(defaults.pop("features"))
            networks = config.setdefault("default-network-opts", {})
            for driver, options in defaults.pop("default-network-opts", {}).items():
                networks.setdefault(driver, {}).update(options)
            config.update(defaults)
            merged = "/run/akernel-dind-daemon.json"
            sandbox.files.write(merged, json.dumps(config))
            command = f"AKERNEL_DOCKER_DAEMON_CONFIG={merged} {launcher}"
        result = sandbox.commands.run(command, timeout=60, check=True)
        self._log("startup.log", result.stdout + result.stderr)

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
        if self.images is None:
            if network != "bridge":
                raise ValueError(
                    "Select host networking on the container or Compose service"
                )
            self._start_dind(sandbox)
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
            # gVisor supports legacy MASQUERADE, but not all of Docker's netfilter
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
        """Compatibility no-op. Restored Docker networking needs no refresh."""


class _SelectedNamedRuntime(DockerRuntime):
    """Named choice already resolved by the deployment selector."""


@dataclass(frozen=True, kw_only=True)
class _OrdinaryComposeRuntime(DockerRuntime):
    """Operator-selected ordinary runsc sandbox with private Docker storage."""

    mode: str
    build_endpoints: tuple[str, ...]
    tool_image: str
    worker: str
    total_mb: int

    def sandbox_options(
        self, *, runtime: str | None = None, node_id: str | None = None,
        restore: bool = False,
    ) -> dict[str, Any]:
        if runtime not in (None, "runsc") or node_id not in (None, self.worker):
            raise ValueError("Managed Compose placement conflicts with deployment")
        options: dict[str, Any] = {
            "node_id": self.worker,
            "extra_config": {
                "dind": True,
                "fileBackedTmpfsMounts": [{
                    "target": "/var/lib/akernel-image-snapshots",
                    "sizeMB": self.writable_mb,
                }],
            },
        }
        if not restore:
            options.update(image=self.tool_image, runtime="runsc",
                           storage_mb=self.total_mb, storage_limit_mb=self.total_mb)
        return options

    def start(self, sandbox: Sandbox, *, network: str = "bridge") -> None:
        if network != "bridge":
            raise ValueError("Managed Compose requires bridge networking")
        result = sandbox.commands.run("start-docker", timeout=180, check=True)
        self._log("startup.log", result.stdout + result.stderr)
