# Docker in a user-supplied AKernel sandbox

Use this path when the workload decides what to pull at runtime. The caller
chooses the **outer** Linux/amd64 image and starts Docker explicitly.
Sandboxd provides the read-only image collection and registry endpoint.
The SDK runs on the client. The guest needs neither Python nor the SDK.

## On-demand pulls with a user image

### Build and publish the outer image

From the AKernel repository root, set `GUEST` to a new tag in a registry
your workers can pull from. The default target is `dind`. To use a different
Docker version, pass e.g. `--build-arg DIND_IMAGE=docker:29.10.2-dind`.

```sh
export GUEST=registry.example.com/team/docker-env:v1
docker buildx build --platform linux/amd64 -f builder/dind/Dockerfile -t "$GUEST" --push .
```

To adapt [the Dockerfile](Dockerfile) to your own base, keep these four files.

| File in the guest | Purpose |
| --- | --- |
| `/opt/akernel-image-bridge` | Build the static Snapshotter from the `bridge` stage. |
| [`/etc/containerd/config.toml`](containerd.toml) | Register the `akernel` Snapshotter socket. |
| [`/etc/docker/daemon.json`](daemon.json) | Use that Snapshotter and enable lazy pulls. |
| [`/usr/local/bin/start-docker`](start-docker) | Reference launcher. Replace it if you manage the processes yourself. |

Provide Docker CLI, dockerd, docker-proxy, containerd, ctr, the runc shim,
runc, and the shell tools used by the launcher. The official DinD base
supplies BusyBox (including `setsid`, `mountpoint` and `timeout`) and the legacy
iptables tools. The Dockerfile installs standalone containerd when missing.
For another distribution, install these tools and put legacy iptables first
in dockerd's PATH.

A custom launcher must link `/etc/docker/certs.d/_default/hosts.toml` to
`/opt/akernel-images/.metadata/hosts.toml`, use a separate writable mount
for the Snapshotter, and set up forwarding and MASQUERADE on `eth0`.
Start the bridge with the arguments in [start-docker](start-docker), then
containerd and dockerd. Keep `features.lazy-pull` enabled so Docker 29.9+
does not fetch the OCI layers already provided by the Snapshotter.
Sandboxd authenticates to upstream registries. Never bake the collection
token or registry credentials into the image.

Docker checks `/etc/docker/certs.d/<registry>/` before `_default`. Even an
empty directory or one containing only a private CA can bypass sandboxd
and prevent image registration. For registries served through sandboxd,
omit that directory or link its `hosts.toml` to the same collection file.

### Create a fresh sandbox and start Docker

Use the [SDK connection settings](../../sdk/python/README.md#install-and-configure)
on the client. Choose an **inner** image available to sandboxd. This example reserves 8 GiB for the sandbox root and 48 GiB for Docker.

```python
import os
from akernel_sdk import CommandExitException, DockerRuntime, Sandbox

with Sandbox.create(
    image=os.environ["GUEST"],
    runtime="runsc",
    storage_mb=8192,
    extra_config={"dind": True, "dockerStorageMB": 49152},
) as sandbox:
    try:
        DockerRuntime().start(sandbox)
    except CommandExitException as exc:
        print(exc.stderr)
        raise
    result = sandbox.commands.run(
        "docker run --rm alpine:3.22 echo ready", timeout=300, check=True
    )
    print(result.stdout)
```

The SDK uses the node launcher once on fresh creation. If the launcher is packaged in the guest instead, run `sandbox.commands.run("start-docker", check=True)` once. It checks the local sockets and
the `akernel` storage driver. For subsequent commands, leave `DOCKER_HOST`
and `DOCKER_CONTEXT` unset and use Docker's default local context.

The daemons share a 45-second readiness budget. If a daemon exits or
fails to become ready, the launcher prints the tail of its log to stderr.
The example prints it before the `with` block cleans up the sandbox.

### Worker setup

Use this mode only for sandboxes trusted with all images the node can pull.
The default deployment templates leave the entire table commented out. On each eligible runsc node, enable it with the ADX tenant IDs and
optionally the private registry whose tags qualify for Nydus lookup.

```toml
[plugin.dind]
allowed_tenants = ["trusted"]
registry = "registry.example.com"
registry_insecure = false
pull_timeout = "10m"
oci_fallback_on_nydus_error = false
# Optional for guests that use the tools packaged in the AKernel node.
tools_dir = "/opt/akernel/dind"
```

Before upgrading from `7a24de4e`, drain native sandboxes and finish collection cleanup on the old daemon. Keep any custom `[plugin.managed_runtime].root` until cleanup completes. Remove old broker settings, named profiles and placement labels after draining their callers.

On the new node, move any custom root to `[plugin.dind].root` and remove the retired table. The default root needs no override. Review the [network requirements](../../deploy/README.md#selective-http-egress) before replacing workers.

The previous #167 node wrote v1 DinD manifests. The [pinned sandboxd revision](../qualification-sources.json) accepts only v2 DinD manifests.
Restore a v1 checkpoint on its original compatible node, or recreate the
workload on a v2 node and take a new checkpoint. Matching tools, paths and
registry digests cannot convert a v1 checkpoint to v2.

The node builds `SHA256SUMS` from the four packaged files for the target architecture. Keep the matching node image available until its checkpoints expire. A restore needs the same tools at the same path, including the exact bridge executable. Route older checkpoints to a matching node pool and avoid replacing files in place.

With `tools_dir` set, run `/__dind/start-docker` once in the fresh guest. The node supplies the bridge, launcher and daemon configuration through a read-only bind mount. The guest still supplies the Docker and containerd binaries and networking tools listed above. Set `AKERNEL_DOCKER_DAEMON_CONFIG` to a guest-side merged configuration if you need custom daemon settings. Leave `tools_dir` unset for the original guest-only layout. Restore with the same mount configuration and compatible tools.

Allow TCP from the sandbox to the node's bridge IP on port 15272 in the
sandbox ACL and host firewall. The generated outer `/etc/hosts` maps
`sandboxd.akernel.internal` to this IP. Preserve that mapping if supplying
your own hosts file and bypass HTTP proxies for this name. The read-only
`/opt/akernel-images` mount supplies the collection token and prepared
image roots. Keep the token private. The Docker socket stays in the guest.

The SDK adds `dockerStorageMB` (a positive integer in MiB) to the root request and limit for ADX. In this example ADX receives 56 GiB. Sandboxd allocates a separate 48 GiB file-backed tmpfs at `/var/lib/akernel-image-snapshots`, leaving 8 GiB for the root filesystem. Leave this path free of additional mounts. The launcher fails if the node did not provide it.

### Checkpoint and restore

Finish pulls before capture. Transfer the full checkpoint including `extra_images.json` and both filestores. Restore with the same outer image, `dind` flag, `dockerStorageMB` and bridge address. The target node needs compatible runsc and filesystem support plus access to the saved registry digests. It can start with an empty image cache. Keep these digests available while the checkpoint exists.

Sandboxd creates an independent collection on every restore. Docker reads `hosts.toml` through a symlink to the read-only collection and the snapshotter reads the current token for new prepares. Deleting the last sandbox using a backend releases its local reference even if the checkpoint is retained. Upgrade runsc, sandboxd and the launcher together. Legacy runtime-profile snapshots cannot be converted in place. Recreate those workloads on the target node version and take new native checkpoints there.

The host TAP and sandbox IP may change on restore. The guest uplink stays
`eth0`, and `MASQUERADE` uses its current address for new TCP and UDP traffic.
Leave Docker running. You can pull images and resume container traffic
immediately, including with host networking. A restored SDK Compose project only needs
`ComposeProject.attach()`. Existing external connections may need to reconnect.

Before upgrading, drain checkpoints with rules tied to the old TAP or IP.
Rebuild the DinD image with the matching launcher and Snapshotter, then
create fresh checkpoints on the new runtime.

Use [the tested Docker and containerd versions](../image-bridge/README.md#versions-and-upgrade-checks)
and the [runsc networking flags](../image-bridge/README.md#runtime-requirements).
Use ordinary `docker pull`, `docker run` and `docker compose` in the guest.
Build outputs depend on the selected Docker builder and snapshotter. For remote
Nydus publication, enable the [Buildx adapter](buildx/README.md) when
starting Docker. The guest needs official Buildx. The adapter is part of the image bridge.

## Run a task with pre-registered images

If the client knows every image digest before launch, use the separate
Python runner and its `runner-guest` target. Build both from one checkout.
Publish the guest, set `AKERNEL_DIND_IMAGE` to its registry digest, and
record the source revision and image digests together.

```sh
docker buildx build --target runner --load -f builder/dind/Dockerfile -t akernel-dind-runner:local .
docker buildx build --target runner-guest --platform linux/amd64 --load -f builder/dind/Dockerfile -t akernel-dind-runner-guest:local .
```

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
