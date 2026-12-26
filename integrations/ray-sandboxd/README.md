# AKernel sandboxd backend for Ray

Install this experimental plugin on trusted Linux workers in a dedicated Ray
cluster. It connects Ray SandboxRuntime to a node-local sandboxd over its
private Unix socket. The public client uses the existing
[Ray HTTP adapter](../../sdk/python/README.md#experimental-ray-sandbox-backend).
Install the same plugin on the Head for cleanup. The
client only needs akernel-sdk.

## Install and run

Use the official Ray master wheel for
[`ed36ccdf82`](https://github.com/ray-project/ray/commit/ed36ccdf82fc9afb65bef4b41193b5608a8cd428)
on all nodes. Ray's Sandbox API and the GCS APIs used for recovery are
experimental. Re-run the [cluster test](../../deploy/tests/ray_sandboxd/)
before moving to another commit.
Build the plugin from the AKernel checkout with
`python -m build --wheel integrations/ray-sandboxd`. For example, with RAY_WHEEL and
PLUGIN_WHEEL pointing to the downloaded and built wheels, run the following.

```bash
python -m pip install "${RAY_WHEEL}[serve]" "$PLUGIN_WHEEL"
export RAY_SANDBOX_BACKEND=akernel_ray_backend:SandboxdSandboxBackend
export AKERNEL_RAY_NAMESPACE=ray_sandbox_api
```

Build the dedicated Worker daemon from the pinned sandboxd submodule. Run
from the AKernel root and choose the Linux Worker's architecture.

```bash
git submodule update --init src/sandboxd
python3 integrations/ray-sandboxd/worker/build.py \
  --source src/sandboxd --arch arm64 --output /tmp/ray-worker-sandboxd
```

Install that binary as `sandboxd` on the Worker. The build uses a temporary
Go overlay to mark preparation failures and add a gRPC interceptor to the
pinned daemon. The source checkout and protobuf schema stay unchanged.
The kind test builds this variant automatically. A stock daemon can run
the plugin, but an unpublished failed Start can leave a pending claim.

Set the variables **before starting Ray**. Use a zero-CPU Head and only
sandboxd-capable Workers. Require positive CPU and whole-MiB memory limits.
Keep the node's management socket private and serve only trusted Ray jobs.
On each Worker set these paths to match its sandboxd configuration.

```bash
export RAY_SANDBOXD_SOCKET=/run/sandboxd/sandboxd.sock
export RAY_SANDBOXD_ROOT=/var/lib/sandboxd/root
export RAY_SANDBOXD_RUNSC=/usr/local/bin/runsc
```

The worker process needs access to the matching runsc executable, state root,
OCI bundles, /proc and cgroup v2 hierarchy. Enable sandboxd network ACLs,
CPU quota and memory limits. The dedicated OCI template uses UID/GID 0
inside the guest and Ray's Docker default capability set for bounding,
effective and permitted capabilities. The daemon controls user namespaces
and runtime credentials. Use the supplied test deployment as a reference.

Run `python -m akernel_ray_backend` under supervision on the Head
connected to the same cluster. Start the stock Ray Sandbox HTTP app with
a private RAY_SANDBOX_API_TOKEN, namespace matching AKERNEL_RAY_NAMESPACE
and allowed_network_modes set to ["none"]. The example below assumes the
Head is already running and the variables above have been set.

```python
import os
import ray
from ray import serve
from ray.experimental.sandbox.http.app import build_app

ray.init(address="auto")
serve.start(proxy_location="HeadOnly", http_options={"host": "127.0.0.1"})
serve.run(
    build_app(
        {
            "namespace": os.environ["AKERNEL_RAY_NAMESPACE"],
            "allowed_network_modes": ["none"],
        }
    )
)
```

For a local SandboxRuntime, pass
`backend="akernel_ray_backend:SandboxdSandboxBackend"`. The direct caller
owns deletion and can retry an ambiguous create's cleanup with the instance
ID on the exception. HTTP SandboxHost actors have additional crash recovery.

## Scope and recovery

Use writable OCI images containing `/usr/local/bin/python3` and `/bin/sh`.
sandboxd fetches the image during Start. Allow time for a cold pull in
`init_timeout`. Ray reserves the SDK's `cpu` and `memory` on the Worker.
The backend checks the guest process's cgroup against `cpu_limit` and
`mem_limit`, which default to the requested amounts. Command execution and
absolute-path file I/O use runsc exec and Python inside the guest. The
plugin supports isolated networking only. Snapshots, pause/resume, custom
capabilities, GPU, mounts and disk limits are outside this profile.

Before Start, a named HTTP host claims the logical ID in GCS. The daemon
instance ID includes the namespace, sandbox ID and owning Actor ID. The
reaper dispatches cleanup to the original node after a stop request or
confirmed permanent actor death. It verifies ownership and absence before
releasing the claim. A retry can see a conflict until the old claim clears.
HTTP termination is logical. Verify physical cleanup against sandboxd on
the original node and check Ray reservations separately.

Each Start has a fresh attempt ID. If the RPC deadline expires during image
preparation, sandboxd may finish rollback after the caller stops waiting.
The Worker records failures in filesystem or resource preparation and image
process resolution before runtime launch. It publishes that evidence once
the handler returns. A subsequent by-ID List must report absence and match
the attempt in the original claim. Overlapping Starts invalidate the evidence.
An error after launch can leave an unpublished guest if rollback fails.
The plugin keeps that claim pending even when List reports absence.
It never repeats Start or infers failure from elapsed time.

Keep the reaper and original Worker available until all claims are cleared.
The daemon keeps up to 4,096 failed attempts in memory. A restart, eviction
or a claim created before this feature can leave no matching evidence.
Missing actor records, unreachable nodes and unconfirmed absent instances
stay pending. Check the reaper logs and node inventory before recovery.
The ownership registry depends on this Ray
cluster's GCS and the original node identity. Whole-cluster state loss and
node replacement require operator reconciliation.

## Test the installed wheel

In a fresh virtual environment, set `RAY_WHEEL` to the matching wheel for
the test machine. Run from the AKernel repository root.

```bash
python -m pip install "${RAY_WHEEL}[serve]" "${PLUGIN_WHEEL}[test]"
python -I -m pytest -q integrations/ray-sandboxd/tests
```

These tests use the official SandboxRuntime and HTTP host with local doubles
for sandboxd and runsc. The [kind test](../../deploy/tests/ray_sandboxd/)
also checks real cgroups, command execution, lost replies after successful
and failed Starts, and recovery after killing a host actor.

## Refresh the sandboxd bindings

The [sandboxd protocol](../../src/sandboxd/api/runtime/v1/sandbox-api.proto)
defines the messages and gRPC service. The wheel includes both generated
Python modules. Installing or using it requires neither the submodule nor a
protobuf compiler.

After staging a sandboxd gitlink update, run these commands from the AKernel
root. The script reads the schema at the revision in the Git index. It uses
an isolated generator environment so the plugin's runtime dependencies stay
independent of the compiler.

```bash
git submodule update --init src/sandboxd
uv run --script integrations/ray-sandboxd/scripts/generate_protos.py
uv run --script integrations/ray-sandboxd/scripts/generate_protos.py --check
```

Include the updated files under `akernel_ray_backend/generated/` with the
gitlink change. Use `--check` alone to verify them without rewriting files.
