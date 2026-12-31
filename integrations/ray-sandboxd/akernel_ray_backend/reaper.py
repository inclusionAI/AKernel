"""Run one independent sandboxd cleanup loop per Ray Sandbox HTTP namespace."""

import asyncio
import logging

import ray
from ray.core.generated.gcs_pb2 import ActorTableData
from ray.experimental import internal_kv as kv
from ray.util.scheduling_strategies import NodeAffinitySchedulingStrategy

from .backend import NodeClient, instance_id, reclaim
from .lifecycle import Lease, namespace

logger = logging.getLogger(__name__)


def cleanup_on_worker(service, sandbox_id, binding):
    if ray.get_runtime_context().get_node_id() != binding["node"]:
        raise RuntimeError("Cleanup requires the original sandboxd node")
    owner = binding["owner"]
    instance = instance_id(sandbox_id, service, owner)
    lease = Lease(service, sandbox_id, owner, attempt=binding.get("attempt"))
    if binding["instance"] != instance or lease.binding() != binding:
        return False
    client = NodeClient()
    try:
        return reclaim(client, lease, instance, owner)
    finally:
        client.channel.close()


_cleanup = ray.remote(num_cpus=0, max_retries=0)(cleanup_on_worker)


async def owner_dead(owner):
    identity = ray.ActorID.from_hex(owner)
    records = await kv.internal_kv_get_gcs_client().async_get_all_actor_info(
        actor_id=identity, timeout=3
    )
    actor = records.get(identity)
    # A missing name or unavailable actor can indicate a transient GCS failure.
    return bool(
        actor and actor.state == ActorTableData.DEAD and actor.max_restarts == 0
    )


async def reap(lease):
    binding = lease.binding()
    if not binding:
        return
    lease.owner = binding["owner"]
    if lease.release_if_clean():
        return
    if not lease.stopped():
        if not await owner_dead(lease.owner):
            return
        lease.stop()
    strategy = NodeAffinitySchedulingStrategy(node_id=binding["node"], soft=False)
    task = _cleanup.options(scheduling_strategy=strategy).remote(
        lease.ray_namespace, lease.id, binding
    )
    try:
        clean = await asyncio.wait_for(task, timeout=35)
    except asyncio.TimeoutError:
        ray.cancel(task)
        raise
    if clean:
        lease.finish()
        lease.release_if_clean()
        logger.info("Reclaimed guest %s on %s", binding["instance"], binding["node"])
    else:
        logger.warning("Start outcome still unknown for %s", lease.id)


class Reaper:
    async def run(self, service):
        logger.info("Watching sandboxd claims in %s", service)
        while True:
            try:
                active = Lease.active(service)
                for offset in range(0, len(active), 16):
                    await asyncio.gather(
                        *(self._check(item) for item in active[offset : offset + 16])
                    )
            except Exception:
                logger.exception("Failed to enumerate sandboxd claims")
            await asyncio.sleep(2)

    async def _check(self, lease):
        try:
            await reap(lease)
        except Exception:
            logger.exception("Will retry sandboxd cleanup for %s", lease.id)


def main():
    ray.init(address="auto")
    service = namespace()
    # Enforce a single writer across supervisors and Serve replica restarts.
    head = ray.get_runtime_context().get_node_id()
    worker = (
        ray.remote(Reaper)
        .options(
            name="akernel-sandboxd-reaper",
            namespace=service,
            num_cpus=0,
            scheduling_strategy=NodeAffinitySchedulingStrategy(
                node_id=head, soft=False
            ),
        )
        .remote()
    )
    ray.get(worker.run.remote(service))
