"""Build submission and opaque runtime artifact handles; no Dockerfile parser."""

from __future__ import annotations

import json
import logging
import re
import shlex
import tarfile
import tempfile
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ._backends.errors import BackendOperationError, retain_failure_context
from ._ephemeral_images import Retention, canonical_reference

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .sandbox import Sandbox

logger = logging.getLogger(__name__)

_PREPARATION_CPU_MILLICORES = 1000
_PREPARATION_MEMORY_MIB = 2048


def validate_build_location(endpoint_url: str, repository: str, identity: str) -> None:
    """Validate nonsecret Buildx coordinates and the reserved repository scope."""
    host, _, path = repository.partition("/")
    if not re.fullmatch(
        r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", host
    ) or not re.fullmatch(
        r"(?:[a-z0-9]+(?:[._-][a-z0-9]+)*/)+" + identity + "/service-0", path
    ):
        raise ValueError("Invalid build publication repository")
    endpoint = urlsplit(endpoint_url)
    if (
        endpoint.scheme != "tcp"
        or not endpoint.hostname
        or not endpoint.port
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.path
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("Invalid BuildKit endpoint")


@dataclass
class DurableGrant:
    endpoint: str
    repository: str
    reference: str | None = None
    receipt: dict[str, Any] | None = None


@contextmanager
def durable_session(
    client: Retention, environment_id: str, identity: str, services: list[str],
    endpoints: tuple[str, ...], *, profile: str | None = None,
) -> Iterator[DurableGrant]:
    binding = {"environment_id": environment_id, "publication": identity}
    if profile is not None:
        binding["profile"] = profile
    grant = None
    failure = None
    try:
        reply = client.request(
            "compose-runtime", phase="open-build", services=services, **binding,
        )
        if set(reply) != {"endpoint", "repository"}:
            raise ValueError("Invalid durable build session")
        endpoint, repository = reply["endpoint"], reply["repository"]
        if endpoint not in endpoints or not isinstance(repository, str):
            raise ValueError("Unapproved durable build location")
        validate_build_location(endpoint, repository, identity)
        grant = DurableGrant(endpoint, repository)
        yield grant
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            metadata = {}
            if failure is None and grant is not None and grant.reference is not None:
                metadata["reference"] = grant.reference
            receipt = client.request(
                "compose-runtime", phase="close-build", **binding, **metadata
            )
            if grant is not None:
                grant.receipt = receipt
        except Exception as cleanup:
            if failure is None:
                raise
            retain_failure_context(failure, environment_id, cleanup)


@dataclass(frozen=True)
class _BuildHelper:
    image: str
    node_id: str
    storage_mb: int
    endpoint: str
    repository: str

    @classmethod
    def from_publication(cls, publication: dict[str, Any]) -> _BuildHelper:
        from ._resources import admits_storage, resources

        helper = publication["build_helper"]
        if (
            publication.get("commit_image_process") is not True
            or not isinstance(helper, dict)
            or type(helper.get("version")) is not int
            or helper["version"] not in (1, 2)
        ):
            raise ValueError("Unsupported build helper contract")
        fields = helper.copy()
        version = fields.pop("version")
        try:
            spec = cls(**fields)
        except TypeError as error:
            raise ValueError("Invalid build helper fields") from error
        strings = (spec.image, spec.node_id, spec.endpoint, spec.repository)
        if not all(isinstance(value, str) for value in strings):
            raise ValueError("Invalid build helper fields")
        if not re.fullmatch(
            r"[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+@sha256:[a-f0-9]{64}", spec.image
        ):
            raise ValueError("Build helper requires an immutable tool image")
        identity = publication["id"]
        if (
            not isinstance(identity, str)
            or not re.fullmatch(r"[0-9a-f]{32}", identity)
            or publication.get("tag") != "build-" + identity
        ):
            raise ValueError("Invalid build publication identity")
        validate_build_location(spec.endpoint, spec.repository, identity)
        if (
            not spec.node_id
            or type(spec.storage_mb) is not int
            or not 0 < spec.storage_mb < 1 << 44
        ):
            raise ValueError("Invalid build helper placement or storage")
        profile = publication.get("profile")
        if not isinstance(profile, str) or not profile:
            raise ValueError("Invalid build publication profile")
        profile_label = "AKERNEL_RUNTIME_PROFILE_" + profile
        for node in resources():
            if node.id != spec.node_id or node.status != 0:
                continue
            if spec.endpoint not in node.labels.get("AKERNEL_BUILD_ENDPOINT_V1", []):
                continue
            tools = node.labels.get("AKERNEL_BUILD_HELPER_IMAGE_V1", [])
            if version == 2:
                # Admit the exact tool and its operator-approved reservation together.
                if f"{spec.image} {spec.storage_mb}" in tools and admits_storage(
                    node, spec.storage_mb
                ):
                    return spec
            elif spec.image in tools and any(
                floor.isascii()
                and floor.isdecimal()
                and len(floor) <= 14
                and 0 < int(floor) <= spec.storage_mb
                for floor in node.labels.get(profile_label, [])
            ):
                return spec
        raise ValueError(
            "No ready build helper node admits this tool image and storage"
        )


@dataclass(frozen=True)
class BuiltImage:
    """Immutable image and public process defaults returned by the runtime.

    ``has_startup_command`` indicates whether its effective OCI ENTRYPOINT/CMD
    is nonempty. An image with neither can still host an interactive sandbox;
    leave ``Sandbox.inherit_entrypoint`` disabled for that image.
    """

    reference: str
    envs: dict[str, str]
    cwd: str | None = None
    user: str | None = None
    has_startup_command: bool = True
    expires_at: int | None = None
    pressure_evictable: bool = False


def release_image(image: str | BuiltImage) -> None:
    """Request early expiry of one tenant-owned build by immutable reference.

    Existing sandboxes and checkpoints keep their holds. Physical collection
    follows the deployment's asynchronous maintenance policy.
    """
    value = image.reference if isinstance(image, BuiltImage) else image
    reference = canonical_reference(value)
    if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", reference):
        raise ValueError("An immutable image reference is required")
    Retention().request("release", reference=reference)


def upload_context(sandbox: Sandbox, source: Path, destination: str) -> None:
    """Transfer a directory as ordinary files/links, retaining native build inputs."""
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("Build context must be a directory")
    archive = destination + ".upload.tar.gz"
    with tempfile.TemporaryDirectory(prefix="akernel-context-") as temporary:
        local = Path(temporary) / "context.tar.gz"
        with tarfile.open(local, "w:gz", dereference=False) as output:
            output.add(source, arcname=".")
        sandbox.files.copy_from_local(str(local), archive)
    sandbox.commands.run(
        shlex.join(["mkdir", "-p", destination]), timeout=20, check=True
    )
    sandbox.commands.run(
        shlex.join(["tar", "-xzf", archive, "-C", destination]), timeout=120, check=True
    )
    sandbox.commands.run(shlex.join(["rm", "-f", archive]), timeout=20, check=True)


def build_image(
    context: str | Path,
    *,
    profile: str | None = None,
    no_cache: bool = False,
    timeout: int = 1800,
    schedule_timeout: int = 180,
    log_path: str | Path | None = None,
    cpu_request: int | None = None,
    memory_request: int | None = None,
    ttl_seconds: int | None = None,
) -> BuiltImage:
    """Build an original Dockerfile using the platform-managed image lifecycle.

    The platform supplies the builder image, endpoint, publication credentials
    and image provider. No host Docker daemon, helper binary or Registry route
    is needed on this client. The temporary preparation Sandbox is deleted on
    success/failure; unknown outcomes are not replayed. Cleanup errors preserve
    the preparation Sandbox identity. The platform selects a writable Registry
    by default and accepts a positive `ttl_seconds` within the operator's
    limit. An explicit `profile` uses that runtime's storage policy. The reported
    `expires_at` is the Unix timestamp after which new consumers are rejected.
    If `pressure_evictable` is true, capacity maintenance can retire a consumed,
    idle image sooner. Running consumers keep the image protected. Timeouts are seconds.

    Optional preparation CPU and memory requests are positive integers in
    millicores and MiB. The SDK caps each request at the preparation sandbox's
    execution limit of 1000 millicores or 2048 MiB. Omitted requests use those
    limits as their defaults.
    """
    from ._docker_runtime import DockerRuntime
    from .sandbox import Sandbox

    source = Path(context).resolve(strict=True)
    if not source.is_dir() or not (source / "Dockerfile").is_file():
        raise ValueError("Native build requires a context containing Dockerfile")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise ValueError("Build timeout must be a positive integer")
    for name, request in (
        ("cpu_request", cpu_request),
        ("memory_request", memory_request),
    ):
        if request is not None and (
            isinstance(request, bool)
            or not isinstance(request, int)
            or request < 1
        ):
            raise ValueError(f"{name} must be a positive integer")
    retention = None
    publication = None
    durable = profile is not None
    if profile is None:
        if ttl_seconds is not None and (
            type(ttl_seconds) is not int or ttl_seconds < 1
        ):
            raise ValueError("ttl_seconds must be a positive integer")
        retention = Retention()
        publication = retention.request("begin", ttl_seconds=ttl_seconds)
    elif ttl_seconds is not None:
        raise ValueError("Omit profile to set ttl_seconds on a managed build")
    else:
        offered = Retention.durable_image(profile)
        if offered is not None:
            # Apply the same public alias validation as the named path.
            DockerRuntime(profile=profile)
            retention, publication = offered
    failure: BaseException | None = None
    builder = None
    publication_planned = False
    process_from_receipt = False
    try:
        helper = None
        if publication is not None:
            profile = publication["profile"]
            if "build_helper" in publication:
                if retention is None or not retention.accepts_build_helper():
                    raise ValueError("Unexpected build helper offer")
                helper = _BuildHelper.from_publication(publication)
        if helper is not None and publication is not None:
            options: dict[str, Any] = {
                "name": publication["tag"],
                "image": helper.image,
                "runtime": "runsc",
                "node_id": helper.node_id,
                "storage_mb": helper.storage_mb,
                "storage_limit_mb": helper.storage_mb,
            }
        else:
            options = DockerRuntime(profile=profile).sandbox_options()
        builder = Sandbox(
            cpu=min(
                cpu_request or _PREPARATION_CPU_MILLICORES, _PREPARATION_CPU_MILLICORES
            ),
            memory=min(
                memory_request or _PREPARATION_MEMORY_MIB, _PREPARATION_MEMORY_MIB
            ),
            cpu_limit=_PREPARATION_CPU_MILLICORES,
            mem_limit=_PREPARATION_MEMORY_MIB,
            idle_timeout=max(300, timeout + 60),
            schedule_timeout=schedule_timeout,
            **options,
        )
        upload_context(builder, source, "/work/context")
        command = [
            "python3",
            "/usr/lib/akernel/compose.py",
            "image-build",
            "--context",
            "/work/context",
            "--result",
            "/work/artifact.json",
            *(["--no-cache"] if no_cache else []),
        ]
        session: AbstractContextManager[DurableGrant | None] = nullcontext(None)
        if retention is not None and publication is not None:
            if helper:
                registry, prefix = helper.repository.removesuffix("/service-0").split(
                    "/", 1
                )
                session_file = "/work/build-session.json"
                builder.files.write(session_file, json.dumps({
                    "registry": registry,
                    "prefix": prefix,
                    "endpoint": helper.endpoint,
                    "builder": "akernel-remote",
                }))
                command += ["--profile", session_file]
            command += ["--publication-tag", publication["tag"]]
            builder.commands.run(
                shlex.join([*command, "--plan-only"]), timeout=20, check=True
            )
            planned = json.loads(
                builder.commands.run(
                    "cat /work/artifact.json", timeout=20, check=True
                ).stdout
            )
            if helper and (
                planned.get("reference_only") is not True
                or planned.get("tag") != helper.repository + ":" + publication["tag"]
            ):
                raise ValueError("Build helper plan does not match the reserved output")
            if durable:
                assert helper is not None
                session = durable_session(
                    retention, builder.id, publication["id"], ["single"],
                    (helper.endpoint,), profile=profile,
                )
                command.append("--single-attempt")
            else:
                retention.request(
                    "plan", publication=publication["id"], tag=planned["tag"]
                )
                publication_planned = True
            process_from_receipt = (
                publication.get("commit_image_process") is True
                and planned.get("reference_only") is True
            )
            if process_from_receipt:
                command.append("--reference-only")
        with session as grant:
            if grant and helper and grant.repository != helper.repository:
                raise ValueError("Durable grant differs from the selected repository")
            result = builder.commands.run(
                shlex.join(command),
                timeout=timeout,
            )
            if log_path is not None:
                target = Path(log_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(result.stdout + result.stderr)
            from .commands import _checked_result

            _checked_result(result, True)
            handle = json.loads(
                builder.commands.run(
                    "cat /work/artifact.json", timeout=20, check=True
                ).stdout
            )
            reference = handle["reference"]
            if (
                not isinstance(reference, str)
                or re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", reference) is None
            ):
                raise ValueError("Runtime returned an invalid artifact reference")
            if grant:
                if reference.split("@", 1)[0] != grant.repository:
                    raise ValueError("Unexpected durable publication reference")
                grant.reference = reference
        expires_at = None
        pressure_evictable = False
        process = handle.get("image_process", {})
        if grant:
            receipt = grant.receipt
            if (
                not isinstance(receipt, dict)
                or set(receipt) != {"reference", "image_process"}
                or receipt.get("reference") != reference
                or not isinstance(receipt.get("image_process"), dict)
            ):
                raise ValueError("Invalid verified durable image receipt")
            process = receipt["image_process"]
            for key, value in process.items():
                if key in ("WorkingDir", "User") and isinstance(value, str):
                    continue
                if (
                    key in ("Env", "Entrypoint", "Cmd")
                    and isinstance(value, list)
                    and all(isinstance(item, str) for item in value)
                ):
                    continue
                raise ValueError("Invalid durable receipt OCI process field")
        elif retention is not None and publication is not None:
            receipt = retention.request(
                "commit",
                publication=publication["id"],
                reference=reference,
                **({"include_image_process": True} if process_from_receipt else {}),
            )
            if process_from_receipt:
                process = receipt.get("image_process")
                if not isinstance(process, dict):
                    raise ValueError("Registry receipt lacks OCI process metadata")
            expires_at = receipt["expires_at"]
            pressure_evictable = receipt.get("pressure_evictable") is True
        return BuiltImage(
            reference=reference,
            envs=dict(
                value.split("=", 1) for value in process.get("Env", []) if "=" in value
            ),
            cwd=process.get("WorkingDir") or None,
            user=process.get("User") or None,
            has_startup_command=bool(process.get("Entrypoint") or process.get("Cmd")),
            expires_at=expires_at,
            pressure_evictable=pressure_evictable,
        )
    except BaseException as error:
        failure = error
        if (
            retention is not None
            and publication is not None
            and not durable
            and not publication_planned
        ):
            try:
                retention.request("cancel-build", publication=publication["id"])
            except Exception as cleanup:
                retain_failure_context(error, builder.id if builder else None, cleanup)
                logger.warning("Could not release the build reservation", exc_info=True)
        if (
            isinstance(error, BackendOperationError)
            and error.command_result is not None
            and log_path is not None
        ):
            try:
                target = Path(log_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                partial = error.command_result
                target.write_text(partial.stdout + partial.stderr)
            except OSError as logging_error:
                add_note = getattr(error, "add_note", None)
                if callable(add_note):
                    add_note(
                        "Could not preserve partial build log: "
                        + type(logging_error).__name__
                    )
        raise
    finally:
        if builder is not None:
            try:
                builder.kill()
            except BaseException as cleanup:
                if failure is not None:
                    retain_failure_context(failure, builder.id, cleanup)
                else:
                    cleanup_failure = BackendOperationError(
                        "Managed build preparation cleanup failed",
                        environment_id=builder.id,
                    )
                    retain_failure_context(cleanup_failure, builder.id, cleanup)
                    raise cleanup_failure from cleanup
