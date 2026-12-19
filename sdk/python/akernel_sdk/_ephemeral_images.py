"""Client for the AKernel build-image lifecycle API."""

from __future__ import annotations

import os
import re
import ssl
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._addresses import api_endpoint_from_env
from ._backends.base import BackendConfig
from ._backends.errors import (
    BackendOperationError,
    NotFoundException,
    ServiceBusyException,
)
from ._tls import create_ssl_context, verification_from_env


class _RetentionRouteUnavailable(BackendOperationError):
    """The public endpoint may belong to a deployment without image retention."""


def canonical_reference(image: str) -> str:
    value = image.strip()
    scheme, sep, reference = value.partition("://")
    return reference if sep and scheme.lower() in {"http", "https"} else value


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
        return cls._scope(config, reference=reference)

    @classmethod
    def require_durable_profile(cls, profile: str) -> None:
        if cls._scope(profile=profile) is not None:
            raise ValueError(
                "A temporary writer requires build_image() without an explicit profile"
            )

    @classmethod
    def durable_image(cls, profile: str) -> tuple[Retention, dict[str, Any]] | None:
        scoped = cls._scope_response(None, {"profile": profile}, durable_image=True)
        if scoped is None:
            return None
        client, response = scoped
        if response["managed"]:
            raise ValueError(
                "A temporary writer requires build_image() without an explicit profile"
            )
        if "durable_image" not in response:
            return None
        offer = response["durable_image"]
        if (
            not client.accepts_build_helper()
            or not isinstance(offer, dict)
            or offer.get("profile") != profile
            or set(offer) != {
                "profile", "build_helper", "id", "tag", "commit_image_process"
            }
        ):
            raise ValueError("Invalid durable build offer for this profile")
        return client, offer

    @classmethod
    def _configured(cls, config: BackendConfig | None = None) -> bool:
        if config is not None:
            return True
        if os.environ.get("AKERNEL_IMAGE_RETENTION_URL") or os.environ.get(
            "AKERNEL_IMAGE_RETENTION_TOKEN_FILE"
        ):
            return True
        return bool(
            os.environ.get("AKERNEL_SERVER_ADDRESS", "").strip()
            and os.environ.get("AKERNEL_TOKEN", "").strip()
        )

    @classmethod
    def explicit_compose_runtime(cls, profile: str) -> dict[str, Any] | None:
        if (
            not isinstance(profile, str)
            or re.fullmatch(r"[a-z][a-z0-9-]{0,62}", profile) is None
        ):
            raise ValueError("Invalid managed runtime profile")
        if not cls._configured() or not cls.accepts_build_helper():
            return None
        client = cls()
        try:
            response = client._post("compose-runtime", {}, compose_alias=profile)
        except _RetentionRouteUnavailable:
            if client._token_file is not None:
                raise
            return None
        except BackendOperationError as exc:
            if exc.status_code == 409:
                return None
            raise
        if "equivalent_profile" not in response:
            return None
        return response

    @classmethod
    def _scope(
        cls, config: BackendConfig | None = None, **selector: str
    ) -> Retention | None:
        scoped = cls._scope_response(config, selector)
        return scoped[0] if scoped and scoped[1]["managed"] else None

    @classmethod
    def _scope_response(
        cls, config: BackendConfig | None, selector: dict[str, str], *,
        durable_image: bool = False,
    ) -> tuple[Retention, dict[str, Any]] | None:
        if not cls._configured(config):
            return None
        client = cls(config)
        try:
            response = client._post("scope", selector, durable_image=durable_image)
        except _RetentionRouteUnavailable:
            if client._token_file is not None:
                raise
            return None
        owned = response.get("managed")
        if type(owned) is not bool:
            raise BackendOperationError("Invalid image scope response")
        return client, response

    def _credential(self) -> str:
        token = (
            self._token_file.read_text(encoding="utf-8").strip()
            if self._token_file is not None
            else self._token
        )
        if not token or re.search(r"\s", token):
            raise ValueError("The image retention credential is invalid")
        return token

    @staticmethod
    def accepts_build_helper() -> bool:
        if not verification_from_env():
            return False
        if not os.environ.get("AKERNEL_SERVER_ADDRESS", "").strip():
            return False
        return api_endpoint_from_env().scheme == "https"

    def request(self, action: str, **payload: object) -> dict[str, Any]:
        return self._post(action, payload)

    def _post(
        self,
        action: str,
        payload: Mapping[str, object],
        *,
        durable_image: bool = False,
        compose_alias: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._credential()}"}
        # Old servers ignore this header and keep the original begin payload.
        if (durable_image or action in ("begin", "compose-runtime")) and (
            self.accepts_build_helper()
        ):
            headers["Akernel-Ordinary-Placement"] = "2"
        if durable_image and self.accepts_build_helper():
            headers["Akernel-Durable-Image"] = "1"
        if action == "begin" and self.accepts_build_helper():
            headers["Akernel-Build-Helper"] = "1"
        if action == "compose-runtime" and self.accepts_build_helper():
            if compose_alias is not None:
                headers["Akernel-Compose-Alias"] = compose_alias
            else:
                headers["Akernel-Compose-Build"] = "1"
        try:
            response = httpx.post(
                f"{self.origin}/{action}",
                json=payload,
                headers=headers,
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
    # A lost response can be replayed without issuing another sandbox DELETE.
    try:
        client.request("finish", **payload)
    except BackendOperationError as error:
        if error.status_code not in {None, 502, 503, 504}:
            raise
        client.request("finish", **payload)
