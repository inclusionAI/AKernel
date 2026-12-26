# Copyright (c) 2026 Ant Group Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Import-time backend selection and lazy backend loading."""

from __future__ import annotations

import atexit
import importlib
import os
import threading
from dataclasses import replace
from importlib import metadata
from typing import Final

from .._addresses import Endpoint, api_endpoint_from_env, gateway_endpoint_from_env
from .._tls import verification_from_env
from .base import Backend, BackendConfig
from .errors import (
    BackendNotInstalledError,
    InvalidBackendError,
    UnsupportedBackendFeatureError,
)

ADX: Final = "adx"
RAY: Final = "ray"
SUPPORTED_BACKENDS: Final = (ADX, RAY)

_MODULES: Final = {
    ADX: "akernel_sdk._backends.adx",
    RAY: "akernel_sdk._backends.ray",
}
_DISTRIBUTIONS: Final = {
    ADX: "adx-environment",
    RAY: "httpx",
}


def _is_installed(distribution: str) -> bool:
    try:
        metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return False
    return True


def _select_backend() -> str | None:
    configured = os.environ.get("AKERNEL_BACKEND", "").strip()
    # Existing deployments can retain their backend selector during migration.
    if configured in ("openyuanrong-sandbox", "openyuanrong-sdk"):
        configured = ADX
    if configured:
        if configured not in SUPPORTED_BACKENDS:
            choices = ", ".join(SUPPORTED_BACKENDS)
            raise InvalidBackendError(
                f"unsupported AKERNEL_BACKEND {configured!r}; expected one of: "
                f"{choices}"
            )
        return configured
    # HTTPX is a shared dependency. Only explicit selection should enable Ray.
    return ADX if _is_installed(_DISTRIBUTIONS[ADX]) else None


_selected_backend = _select_backend()
_loaded_backend: Backend | None = None
_load_lock = threading.Lock()


def _reset_load_lock() -> None:
    # A thread initializing the backend in the parent cannot unlock it here.
    global _load_lock
    _load_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_load_lock)


def selected_backend() -> str | None:
    """Return the backend identifier selected when this module was imported."""

    return _selected_backend


def require_adx(feature: str) -> None:
    if _selected_backend == RAY:
        raise UnsupportedBackendFeatureError(f"{feature} is unavailable on Ray")


def _not_installed_error(backend: str | None) -> BackendNotInstalledError:
    if backend is None:
        return BackendNotInstalledError(
            "The default AKernel backend is not installed. Reinstall with:\n"
            "  pip install akernel-sdk"
        )
    command = "pip install akernel-sdk"
    return BackendNotInstalledError(
        f"Backend {backend!r} is not installed. Install it with:\n  {command}"
    )


def backend_endpoint_from_env() -> Endpoint:
    endpoint = api_endpoint_from_env()
    if (
        _selected_backend == RAY
        and endpoint.scheme == "http"
        and not endpoint.explicit_port
    ):
        return replace(endpoint, port=80)
    return endpoint


def _config_from_env() -> BackendConfig:
    token = os.environ.get("AKERNEL_TOKEN", "").strip()
    if not token:
        raise RuntimeError("AKERNEL_TOKEN is not set")
    endpoint = backend_endpoint_from_env()
    return BackendConfig(
        api_endpoint=endpoint,
        gateway_endpoint=endpoint
        if _selected_backend == RAY
        else gateway_endpoint_from_env(),
        token=token,
        verify_tls=verification_from_env(),
        environment_retention=_selected_backend == ADX,
    )


def load_backend() -> Backend:
    """Load and construct the selected backend once."""

    global _loaded_backend
    if _loaded_backend is not None:
        return _loaded_backend

    with _load_lock:
        if _loaded_backend is not None:
            return _loaded_backend
        backend_name = _selected_backend
        if backend_name is None or not _is_installed(_DISTRIBUTIONS[backend_name]):
            raise _not_installed_error(backend_name)
        backend = new_backend(_config_from_env())
        _loaded_backend = backend
        atexit.register(backend.close)
        return backend


def new_backend(config: BackendConfig) -> Backend:
    """Construct an isolated backend without changing the global default."""
    backend_name = _selected_backend
    if backend_name is None or not _is_installed(_DISTRIBUTIONS[backend_name]):
        raise _not_installed_error(backend_name)
    module = importlib.import_module(_MODULES[backend_name])
    return module.create_backend(config)
