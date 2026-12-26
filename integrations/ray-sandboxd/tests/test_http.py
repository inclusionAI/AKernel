# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from ray.experimental.sandbox.http.app import create_app
from ray.experimental.sandbox.http.resolver import RayActorHandleResolver
from ray.experimental.sandbox.http.schemas import SandboxAPISettings

from akernel_ray_backend.http import _create_app

PROFILE = "/api/v1/akernel/sandboxd"
SANDBOXES = "/api/v1/sandboxes"


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("RAY_SANDBOX_API_TOKEN", "test-token")
    monkeypatch.setenv("AKERNEL_RAY_NAMESPACE", "test")
    return SandboxAPISettings(
        namespace="test", allow_rootful=True, allowed_network_modes=["none"]
    )


def test_only_dedicated_app_advertises_sandboxd(settings, monkeypatch):
    handle = Mock()
    create = Mock(return_value=handle)
    monkeypatch.setattr(RayActorHandleResolver, "create", create)
    with TestClient(create_app(settings)) as stock:
        assert stock.get(PROFILE).status_code == 404
    with TestClient(_create_app(settings)) as client:
        assert client.get(PROFILE).json() == {"backend": "sandboxd", "version": 1}
        body = {
            "image": "python:3.12-slim",
            "rootless": False,
            "resources": {
                "cpu_request": 0.5,
                "memory_request_mb": 128,
                "custom": {"other": 1},
            },
        }
        assert client.post(SANDBOXES, json=body).status_code == 401
        create.assert_not_called()
        response = client.post(
            SANDBOXES, headers={"Authorization": "Bearer test-token"}, json=body
        )
        assert response.status_code == 202, response.text
        create.assert_called_once()
        options = create.call_args.args[1]
        assert options["num_cpus"] == 0.5
        assert options["memory"] == 128 * 1024**2
        assert options["resources"] == {"sandboxd_runsc": 0.001, "other": 1}
        assert options["runtime_env"]["env_vars"] == {
            "RAY_SANDBOX_BACKEND": "akernel_ray_backend:SandboxdSandboxBackend",
            "AKERNEL_RAY_NAMESPACE": "test",
        }
        handle.boot.remote.assert_called_once()


@pytest.mark.parametrize(
    "bad",
    [
        {"allow_unauthenticated": True},
        {"allow_rootful": False},
        {"allowed_network_modes": ["public", "none"]},
        {"namespace": "unmanaged"},
    ],
)
def test_reject_incompatible_service_configuration(settings, bad):
    with pytest.raises(ValueError):
        _create_app(settings.model_copy(update=bad))


def test_service_requires_token(settings, monkeypatch):
    monkeypatch.delenv("RAY_SANDBOX_API_TOKEN")
    with pytest.raises(ValueError, match="RAY_SANDBOX_API_TOKEN"):
        _create_app(settings)
