# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Ray Serve entry point for a dedicated sandboxd cluster."""

from ray.experimental.sandbox.http.app import create_app
from ray.experimental.sandbox.http.resolver import RayActorHandleResolver
from ray.experimental.sandbox.http.schemas import SandboxAPISettings, _require_token_env

from .lifecycle import namespace


class _SandboxdResolver(RayActorHandleResolver):
    def create(self, name, actor_options, ctor_kwargs, get_if_exists=True):
        # Pin the backend on every host. A missing plugin must fail actor
        # startup instead of selecting Ray's default backend on that node.
        resources = dict(actor_options.get("resources", {}))
        resources["sandboxd_runsc"] = max(resources.get("sandboxd_runsc", 0), 0.001)
        options = dict(
            actor_options,
            resources=resources,
            runtime_env={
                "env_vars": {
                    "RAY_SANDBOX_BACKEND": "akernel_ray_backend:SandboxdSandboxBackend",
                    "AKERNEL_RAY_NAMESPACE": self._settings.namespace,
                }
            },
        )
        return super().create(name, options, ctor_kwargs, get_if_exists=get_if_exists)


def _create_app(settings):
    if settings.allow_unauthenticated:
        raise ValueError("The AKernel sandboxd service requires bearer authentication")
    _require_token_env(settings)
    if not settings.allow_rootful or settings.allowed_network_modes != ["none"]:
        raise ValueError("sandboxd requires allow_rootful=True and network mode none")
    if settings.namespace != namespace():
        raise ValueError(
            "Sandbox hosts and the reaper must share AKERNEL_RAY_NAMESPACE"
        )

    app = create_app(settings, handle_resolver=_SandboxdResolver(settings))

    @app.get("/api/v1/akernel/sandboxd")
    async def profile():
        # Public like /health. No credentials, placement or guest data.
        return {"backend": "sandboxd", "version": 1}

    return app


def build_app(args=None):
    """Build Ray's authenticated Sandbox API with sandboxd-only actor placement."""
    from ray import serve

    settings = SandboxAPISettings(**(args or {}))

    @serve.deployment(name="RaySandboxAPI", max_ongoing_requests=1000)
    @serve.ingress(_create_app(settings))
    class SandboxAPIIngress:
        pass

    return SandboxAPIIngress.options(num_replicas=settings.num_replicas).bind()
