"""Client for the AKernel build-image lifecycle API."""

from __future__ import annotations

import os
import re
import ssl
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._addresses import api_endpoint_from_env
from ._backends.errors import (
    BackendOperationError,
    NotFoundException,
    ServiceBusyException,
)
from ._tls import create_ssl_context

LEGACY_PROFILE = "harbor-ephemeral"
_REPOSITORY = re.compile(r"akernel-ephemeral/[0-9a-f]{32}/service-0")


def temporary_reference(image: str | None) -> bool:
    if image is None:
        return False
    _, _, path = canonical_reference(image).partition("/")
    repository = path.partition("@")[0].partition(":")[0]
    return _REPOSITORY.fullmatch(repository) is not None


def canonical_reference(image: str) -> str:
    value = image.strip()
    scheme, sep, reference = value.partition("://")
    return reference if sep and scheme.lower() in {"http", "https"} else value


class Retention:
    """Use the AKernel API identity, or an operator-provided private endpoint."""

    def __init__(self) -> None:
        origin = os.environ.get("AKERNEL_IMAGE_RETENTION_URL", "")
        token_file = os.environ.get("AKERNEL_IMAGE_RETENTION_TOKEN_FILE", "")
        self._token_file: Path | None = None
        if origin or token_file:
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
    def for_image(cls, image: str | None) -> Retention | None:
        if image is None or not temporary_reference(image):
            return None
        client = cls()
        response = client.request("scope", reference=canonical_reference(image))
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
            raise BackendOperationError(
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
            raise BackendOperationError(message, status_code=response.status_code)
        return body


def finish_image_hold(
    client: Retention, hold: str, environment_id: str, generation: int | None
) -> None:
    payload: dict[str, object] = {"hold": hold, "environment_id": environment_id}
    if type(generation) is int:
        payload["generation"] = generation
    # A lost response can be replayed without issuing another sandbox DELETE.
    try:
        client.request("finish", **payload)
    except BackendOperationError as error:
        if error.status_code not in {None, 502, 503, 504}:
            raise
        client.request("finish", **payload)
