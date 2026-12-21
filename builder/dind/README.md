# DinD image runner

Use the runner to start a fresh Linux/amd64 runsc sandbox for a task that
already invokes Docker. The task supplies its Docker names and registry
references pinned by SHA-256 digest. OCI and prebuilt Nydus images can share the
same plan. The worker provides the read-only image roots, and the sandbox owns
its Docker state and writable layers.

## Build

Build both images from the same AKernel checkout. The runner installs that
checkout's SDK and builds the client image bridge for its own Linux
architecture. Build the DinD guest for Linux/amd64. It contains the guest
bridge and the Docker startup tools.

```sh
docker buildx build --target runner --load -f builder/dind/Dockerfile -t akernel-dind-runner:local .
docker buildx build --target dind --platform linux/amd64 --load -f builder/dind/Dockerfile -t akernel-dind:local .
```

Use the deployment's image registry to make the DinD image available to the
workers. Configure the runner with its published digest and record the
source revision and digests of both images when updating the deployment.

## On-demand pulls with a user image

Use the `dind` target above, or include its Docker tools, bridge binary and
startup helpers in your own image. The SDK accepts the usual image reference.
Start Docker explicitly on a fresh sandbox.

**Recommended configuration for disk-backed Docker writes.** Reserve
4 GiB of the 8 GiB storage budget for the container writable layers.
The remaining 4 GiB is available to the outer sandbox root filesystem.

```python
from akernel_sdk import Sandbox

sandbox = Sandbox.create(
    image="registry.example.com/team/docker-env:v1",
    runtime="runsc",
    storage_mb=8192,
    extra_config={
        "dind": True,
        "fileBackedTmpfsMounts": [
            {"target": "/var/lib/akernel-image-snapshots", "sizeMB": 4096},
        ],
    },
)
sandbox.commands.run("start-docker", check=True)
sandbox.commands.run("docker run --rm alpine:3.22 echo ready", check=True)
```

Use this mode only for sandboxes trusted with all images the node can pull.
On each eligible runsc node, configure sandboxd with the ADX tenant IDs and
optionally the private registry whose tags qualify for Nydus lookup.

```toml
[plugin.dind]
allowed_tenants = ["trusted"]
registry = "registry.example.com"
```

Allow TCP from the sandbox to the node's bridge IP on port 15272 in the
sandbox ACL and host firewall. The generated outer `/etc/hosts` maps
`sandboxd.akernel.internal` to this IP. Preserve that mapping if supplying
your own hosts file and bypass HTTP proxies for this name. The read-only
`/opt/akernel-images` mount supplies the collection token and prepared
image roots. Keep the token private. The Docker socket stays in the guest.

runsc requires a separate filesystem for the inner overlay upper and work
directories. Keep the target path shown above. Before starting the
snapshotter, containerd and dockerd, `start-docker` reuses the mount
provided by sandboxd. It appears as `tmpfs` inside the guest, with file
data backed by the node's filestore. Page cache can still use memory.

Setting `storage_mb` alone leaves the launcher using a memory-backed
tmpfs. Keep the sum of all `sizeMB` values strictly below `storage_mb`.

### Checkpoint and restore

Finish pulls before capture. Transfer the full checkpoint including `extra_images.json` and the file-backed upper. Restore with the same outer image, `dind` flag, writable mount settings and bridge address. The target node needs compatible runsc and filesystem support plus access to the saved registry digests. It can start with an empty image cache. Keep these digests available while the checkpoint exists.

Sandboxd creates an independent collection on every restore. Docker reads `hosts.toml` through a symlink to the read-only collection and the snapshotter reads the current token for new prepares. Deleting the last sandbox using a backend releases its local reference even if the checkpoint is retained. Upgrade the guest image and sandboxd together. Drain old managed checkpoints before upgrading.

The host TAP and sandbox IP may change on restore. The guest uplink stays
`eth0`, and `MASQUERADE` uses its current address for new TCP and UDP traffic.
Leave Docker running. You can pull images and resume container traffic
immediately, including with host networking. Managed Compose only needs
`ComposeProject.attach()`. Existing external connections may need to reconnect.

Before upgrading, drain checkpoints with rules tied to the old TAP or IP.
Rebuild the DinD image with the matching launcher and network helper, then
create fresh checkpoints on the new runtime.

Use [the tested Docker and containerd versions](../image-bridge/README.md#versions-and-upgrade-checks)
and the [runsc networking flags](../image-bridge/README.md#runtime-requirements).
This path supports pull, run and image-only Compose. The runner below uses
the separate pre-registration workflow.

## Run a task

Set the [SDK connection and TLS settings](../../sdk/python/README.md#install-and-configure)
in the runner environment. Set `AKERNEL_DIND_IMAGE` to the pinned DinD image
reference. For a private registry, configure read access for the runner and
for the workers. A Docker credential helper used by the runner must be
available inside its image. Pass credentials through the deployment's
existing environment or secret mounts.

Supply the workload's image mapping and original command. The values in
`--images` contain the registry and repository as well as the digest. The
following command passes the service endpoint, token and DinD image to the
runner.

```sh
docker run --rm \
  -e AKERNEL_SERVER_ADDRESS -e AKERNEL_GATEWAY_ADDRESS -e AKERNEL_VERIFY_TLS \
  -e AKERNEL_TOKEN -e AKERNEL_DIND_IMAGE \
  akernel-dind-runner:local \
  --images '{"task:current":"registry.example/team/task@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}' \
  -- docker run --rm --pull=never task:current
```

The runner starts Docker with the bridge already in the guest image, forwards
the command's output and returns its exit code. A signal termination returns
`128 + signal number`. On sandbox deletion failure, the runner reports the
sandbox ID on stderr and returns 1 if the workload succeeded. It preserves a
nonzero workload exit status.

The runner requests 4 GiB of sandbox storage. Set `--timeout` to change the
command wait deadline from its default of 60 seconds. Retryable status-read
failures reuse the existing command and its remaining wait budget. When the
deadline is reached, the runner tries to cancel the command and then gives the
SDK up to five seconds to collect more output. It forwards the available output and returns
124 after attempting sandbox cleanup. Use `-- sh -c '...'` for shell syntax.
The sandbox is scoped to the command.

Use a runsc worker pool where every eligible worker supports the requested
image format. See the [SDK guide](../../sdk/python/README.md#prepare-named-docker-images-in-a-fresh-sandbox)
for worker requirements and snapshot-based workloads.
