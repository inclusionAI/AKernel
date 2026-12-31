"""GCS ownership records shared by HTTP SandboxHost actors and the reaper."""

import json
import os
import re
from uuid import uuid4

import ray
from ray.experimental import internal_kv as kv

from .backend import instance_id


def namespace():
    return os.environ.get("AKERNEL_RAY_NAMESPACE", "ray_sandbox_api")


def current_lease():
    """A standalone Runtime has no HTTP identity. Do not auto-start Ray."""
    if not ray.is_initialized():
        return None
    context = ray.get_runtime_context()
    name = context.get_actor_name()
    if not name or not re.fullmatch(r"sb-[0-9a-f]{22}", name):
        return None
    # The job namespace can differ from the explicit namespace of a named actor.
    service = namespace()
    handle = ray.get_actor(name, namespace=service)
    if handle._actor_id.hex() != context.get_actor_id():
        raise RuntimeError("SandboxHost does not own the configured HTTP identity")
    return Lease(service, name)


class Lease:
    """One immutable placement per logical sandbox, with owner-scoped flags.

    Only the single reaper removes a placement after confirmed cleanup.
    A host may remove its own stale flags. GCS internal KV has create-if-absent
    but no compare-and-delete.
    """

    def __init__(self, namespace, sandbox_id, owner=None, *, attempt=None):
        self.ray_namespace = namespace
        self.id = sandbox_id
        self.owner = owner
        self.attempt = attempt
        self._space = "akernel.sandboxd." + namespace
        self._key = "active/" + sandbox_id

    @classmethod
    def active(cls, namespace):
        keys = kv._internal_kv_list(
            "active/", namespace="akernel.sandboxd." + namespace
        )
        return [cls(namespace, key.decode().split("/", 1)[1]) for key in keys]

    def binding(self):
        value = kv._internal_kv_get(self._key, namespace=self._space)
        return json.loads(value) if value else None

    def claim(self, node, owner):
        instance = instance_id(self.id, self.ray_namespace, owner)
        attempt = uuid4().hex
        record = json.dumps(
            {"node": node, "owner": owner, "instance": instance, "attempt": attempt}
        )
        if kv._internal_kv_put(
            self._key, record, overwrite=False, namespace=self._space
        ):
            raise RuntimeError("sandboxd Start already claimed for this ID")
        self.owner = owner
        self.attempt = attempt

    def _flag(self, name):
        if not self.owner:
            raise RuntimeError("Missing sandboxd owner")
        return f"{name}/{self.id}/{self.owner}"

    def _set(self, name):
        key = self._flag(name)
        kv._internal_kv_put(key, b"1", overwrite=False, namespace=self._space)
        # Check after writing: the reaper may already have retired this owner.
        # A cancellation can also precede the host's first claim.
        current = self.binding()
        if current is None and name == "stop" and self.attempt is None:
            return
        if current is None or current["owner"] != self.owner:
            kv._internal_kv_del(key, namespace=self._space)

    def _get(self, name):
        return bool(kv._internal_kv_get(self._flag(name), namespace=self._space))

    def stop(self):
        self._set("stop")

    def stopped(self):
        return self._get("stop")

    def mark_known(self):
        self._set("known")

    def known(self):
        return self._get("known")

    def finish(self):
        self._set("clean")

    def release_if_clean(self):
        if not self._get("clean"):
            return False
        current = self.binding()
        if current and current["owner"] == self.owner:
            kv._internal_kv_del(self._key, namespace=self._space)
            for flag in ("known", "stop", "clean"):
                kv._internal_kv_del(self._flag(flag), namespace=self._space)
        return True
