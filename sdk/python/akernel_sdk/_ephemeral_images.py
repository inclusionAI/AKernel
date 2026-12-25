"""Client for the AKernel build-image lifecycle API."""

from __future__ import annotations

import json
import os
import re
import ssl
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from ._addresses import api_endpoint_from_env
from ._backends.base import BackendConfig
from ._backends.errors import (
    BackendOperationError,
    NotFoundException,
    ServiceBusyException,
)
from ._tls import create_ssl_context

if TYPE_CHECKING:
    from .sandbox import Sandbox


def assignment_fence(session: object) -> dict[str, int]:
    fence: dict[str, int] = {}
    for field, key in (
        ("assignment_generation", "owner_generation"),
        ("creation_generation", "creation_generation"),
    ):
        value = getattr(session, field, None)
        if type(value) is int:
            fence[key] = value
    return fence


def bind_dind_cache(sandbox: Sandbox, *, restored: bool) -> None:
    """Share only a DinD session with the guest, never the SDK credential."""
    origin = os.environ.get("AKERNEL_DIND_CACHE_URL")
    if not origin:
        return
    path = "/run/akernel-dind-cache.json"
    exists = sandbox.files.exists(path)
    if restored and not exists:
        return
    session = json.loads(sandbox.files.read(path))["session"] if exists else None
    retention = Retention(sandbox._bound_config)
    response = retention.request(
        "dind-session",
        environment_id=sandbox.id,
        session=session,
        **assignment_fence(sandbox._session),
    )
    sandbox._dind_hold = (retention, response["session"])
    if not exists:
        sandbox.files.write(
            path, json.dumps({"url": origin, "session": response["session"]})
        )


class _RetentionRouteUnavailable(BackendOperationError):
    """The public endpoint may belong to a deployment without image retention."""


def canonical_reference(image: str) -> str:
    value = image.strip()
    scheme, sep, reference = value.partition("://")
    return reference if sep and scheme.lower() in {"http", "https"} else value


def release_image(image: str) -> None:
    """Request early expiry of one tenant-owned build by immutable reference.

    Existing sandboxes and checkpoints keep their holds. Physical collection
    follows the deployment's asynchronous maintenance policy.
    """
    reference = canonical_reference(image)
    if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", reference):
        raise ValueError("An immutable image reference is required")
    Retention().request("release", reference=reference)


class Retention:
    """Use the AKernel API identity, or an operator-provided private endpoint."""

    def __init__(self, config: BackendConfig | None = None) -> None:
        origin = os.environ.get("AKERNEL_IMAGE_RETENTION_URL", "")
        token_file = os.environ.get("AKERNEL_IMAGE_RETENTION_TOKEN_FILE", "")
        self._token_file: Path | None = None
        if config is not None:
            self.origin = config.api_endpoint.base_url() + "/api/akernel/v1/images"
            self._token = config.token
            self._tls = create_ssl_context(config.verify_tls)
        elif origin or token_file:
            parsed = urlsplit(origin)
            loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
            if (
                not parsed.hostname
                or (
                    parsed.scheme != "https"
                    and not (parsed.scheme == "http" and loopback)
                )
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or not token_file
            ):
                raise ValueError(
                    "Private image retention requires AKERNEL_IMAGE_RETENTION_URL and "
                    "AKERNEL_IMAGE_RETENTION_TOKEN_FILE"
                )
            self.origin = origin.rstrip("/") + "/v1"
            self._token_file = Path(token_file)
            self._token = ""
            self._tls = ssl.create_default_context()
        else:
            self.origin = api_endpoint_from_env().base_url() + "/api/akernel/v1/images"
            self._token = os.environ.get("AKERNEL_TOKEN", "").strip()
            self._tls = create_ssl_context()
        self._credential()

    @classmethod
    def for_image(
        cls, image: str | None, config: BackendConfig | None = None
    ) -> Retention | None:
        if image is None:
            return None
        reference = canonical_reference(image)
        if "/" not in reference:
            return None
        private = os.environ.get("AKERNEL_IMAGE_RETENTION_URL") or os.environ.get(
            "AKERNEL_IMAGE_RETENTION_TOKEN_FILE"
        )
        if config is None and not private and not (
            os.environ.get("AKERNEL_SERVER_ADDRESS", "").strip()
            and os.environ.get("AKERNEL_TOKEN", "").strip()
        ):
            return None
        client = cls(config)
        try:
            response = client.request("scope", reference=reference)
        except _RetentionRouteUnavailable:
            if client._token_file is not None:
                raise
            return None
        owned = response.get("managed")
        if type(owned) is not bool:
            raise BackendOperationError("Invalid image scope response")
        return client if owned else None

    def _credential(self) -> str:
        token = (
            self._token_file.read_text(encoding="utf-8").strip()
            if self._token_file is not None
            else self._token
        )
        if not token or re.search(r"\s", token):
            raise ValueError("The image retention credential is invalid")
        return token

    def request(self, action: str, **payload: object) -> dict[str, Any]:
        try:
            response = httpx.post(
                f"{self.origin}/{action}",
                json=payload,
                headers={"Authorization": f"Bearer {self._credential()}"},
                verify=self._tls,
                follow_redirects=False,
                trust_env=False,
                timeout=15,
            )
        except httpx.HTTPError as exc:
            raise BackendOperationError("Image retention request failed") from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code == 404:
            if isinstance(body, dict) and body.get("code") == "IMAGE_NOT_FOUND":
                raise NotFoundException(
                    "Managed image was not found in this tenant",
                    code="IMAGE_NOT_FOUND",
                    status_code=404,
                )
            raise _RetentionRouteUnavailable(
                "The AKernel image lifecycle route is unavailable at this address",
                status_code=404,
            )
        if not isinstance(body, dict):
            raise BackendOperationError(
                "Invalid image retention response", status_code=response.status_code
            )
        if not response.is_success:
            message = body.get("error")
            if not isinstance(message, str):
                message = "Image retention request failed"
            if (
                action in {"begin", "plan"}
                and response.status_code == 503
                and body.get("code") == "REGISTRY_CAPACITY_UNAVAILABLE"
            ):
                raise ServiceBusyException(
                    message,
                    code="REGISTRY_CAPACITY_UNAVAILABLE",
                    status_code=503,
                    outcome="not_started",
                )
            code = body.get("code")
            raise BackendOperationError(
                message,
                code=code if isinstance(code, str) else None,
                status_code=response.status_code,
                request_id=response.headers.get("X-Request-Id"),
            )
        return body


def finish_image_hold(
    client: Retention, hold: str, environment_id: str, generation: int | None
) -> None:
    payload: dict[str, object] = {"hold": hold, "environment_id": environment_id}
    if type(generation) is int:
        payload["generation"] = generation
    deliver_receipt(client, "finish", **payload)


def deliver_receipt(client: Retention, action: str, **payload: object) -> None:
    # A lost response can be replayed without issuing another sandbox DELETE.
    try:
        client.request(action, **payload)
    except BackendOperationError as error:
        if error.status_code not in {None, 502, 503, 504}:
            raise
        client.request(action, **payload)
