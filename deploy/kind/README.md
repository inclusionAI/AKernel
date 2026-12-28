# Local Kubernetes with kind

Run AKernel on a disposable single-node [kind](https://kind.sigs.k8s.io/docs/user/quick-start/)
cluster. The launcher uses Helm and a private kubeconfig, leaving your default
context unchanged. Run commands from the repository root.

## Quick start

Install Make, Bash, Python 3.10+, kind, kubectl, Helm 3.17+, curl, OpenSSL
with `req -addext` and [uv](https://docs.astral.sh/uv/). Your provider must
support privileged Pods and cgroup v2.

Before `make kind-up`, check the Linux host running the container engine
(the provider VM on macOS) for [loop devices](#loop-device-access), EROFS,
`/dev/net/tun` and the [network ACL requirements](../README.md#network-acls).
If the kernel provides these features as modules, load them on that host.

```bash
sudo modprobe -a br_netfilter ip6table_filter ip_set_hash_ip erofs
```

### Local development

Like `make build`, `make kind-build` defaults to Docker BuildKit. Use
[`make kind-build BUILDER=podman`](../../builder/README.md#local-podman-builds)
for Podman. The kind provider is independent of the image builder.

```bash
git submodule update --init src/sandboxd  # once, before editing sandboxd
make kind-build
make kind-up
make kind-test
```

| What changed | Run |
| --- | --- |
| Python SDK | `make kind-test` |
| `src/sandboxd` or files packaged in the image | `make kind-build && make kind-update && make kind-test` |

`kind-test` installs the current SDK in editable mode and checks sandbox
creation, commands, file transfer and deletion. Exercise new APIs with a
focused test or [your own script](#using-the-sdk). Run `make deploy-kind-test`
for offline launcher and Helm tests.

`kind-build` compiles local sandboxd and exports a fresh image tag to
`.akernel/kind/data/build.tar`. It targets the verified kind node or, before
cluster creation, the selected container engine. `AKERNEL_TARGETARCH` and
then `DOCKER_DEFAULT_PLATFORM` take precedence over detection.

**Stop clients and release running and paused sandboxes before updating or
deleting.** `kind-update` loads the latest local build and upgrades the
Coordinator, Ingress/API and worker in place, keeping Redis on its original
image. Use a fresh cluster for a different ADX release or chart changes.
`make kind-down` deletes the entire cluster, including other workloads,
and removes local credentials. The image archive stays available.

### Using an existing image

Set `KIND_IMAGE` to a tagged AKernel all-in-one image for the kind node's
architecture. It takes precedence over a local build during `kind-up`.

```bash
make kind-up KIND_IMAGE=image:tag
make kind-test
```

For a local archive, also pass `KIND_IMAGE_ARCHIVE=/absolute/path/image.tar`
with the exact tag saved by `docker save` or `podman save --format docker-archive`.
Imports use `imagePullPolicy: Never`. `KIND_NODE_IMAGE` selects the Kubernetes
node image separately.

### Using the SDK

Keep `.akernel/kind/data/` private. It contains the cluster identity,
kubeconfig, TLS certificate and administrator key. With the [SDK](../../sdk/python/README.md)
installed, run your script in a subshell to scope the credentials and TLS settings.

```bash
(
  source .akernel/kind/data/sdk-env.sh
  python3 - <<'PY'
from akernel_sdk import Sandbox

with Sandbox(cpu=1000, memory=1024) as sb:
    print(sb.commands.run("echo hello").stdout)
PY
)
```

## Provider and build options

### Loop device access

The worker must open `/dev/loop-control` for runsc's EROFS mounts. If a
rootless Podman Machine denies access, check `podman system connection list`
and select its rootful connection in this shell **before** creating the cluster.

```bash
export KIND_EXPERIMENTAL_PROVIDER=podman
export CONTAINER_CONNECTION=podman-machine-default-root  # use your connection name
podman info --format '{{.Host.Security.Rootless}}'       # expect false
```

Keep the same provider and connection for all cluster commands through
`make kind-down`. Podman connections have separate image stores. A build
archive can move between them. Leave host device permissions unchanged.

### Building with an ADX nightly

By default, `kind-build` uses the Dockerfile pins on AMD64 and the
[ADX rc22 release](https://agent-dx.obs.cn-southwest-2.myhuaweicloud.com/adx/release/0.1.0rc22/linux/arm64/manifest.json)
on ARM64. The ARM64 release predates multi-path disk pressure checks and
Coordinator metric label changes. To opt into the
[official nightly](https://github.com/openJiuwen-ai/agent-dx/blob/master/.buildkite/README.md#master-nightly-schedule),
run this once in your build shell before `make kind-build`.

```bash
export AKERNEL_TARGETARCH=arm64
mkdir -p .akernel/kind
python3 deploy/kind/adx_build_env.py --arch arm64 > .akernel/kind/adx-build.env &&
  source .akernel/kind/adx-build.env
```

The helper records the source commit and checksums from one manifest.
On either architecture, override the platform and Execd archives together,
including both URLs and SHA-256 checksums.
Add `--commit "$(git rev-parse HEAD:src/agent-dx)"` to require the pinned
commit. Nightly URLs change. For repeatable builds, use
[immutable archive overrides](../../builder/README.md).

### Preparing a node before installation

`make kind-up` creates the cluster automatically. Optionally run
`make kind-create` first to inspect the architecture or adjust a low PID
limit on the selected provider. For example, with Podman, verify that the
connection owns the node before changing its limit.

```bash
make kind-create
config=.akernel/kind/data/kubeconfig
kubectl --kubeconfig "$config" get nodes -o wide
node=$(kubectl --kubeconfig "$config" get node -o jsonpath='{.items[0].metadata.name}')
podman update --pids-limit 8192 "$node"
```

## Inspection and recovery

The [local values](./values.yaml) use ephemeral Redis, a 2 GiB ChunkDB and
the kind node's filesystem. Monitoring and the aggregate 16 GiB memory
reserve are disabled. Individual sandbox limits still apply. Two loopback
ports in `cluster.json` map to the control and data NodePorts 30443 and 30080.

```bash
kubectl --kubeconfig .akernel/kind/data/kubeconfig -n akernel get pods
kubectl --kubeconfig .akernel/kind/data/kubeconfig -n akernel get events
```

### Worker diagnostics

If ADX reports no allocatable CPU or memory, check sandboxd for missing
kernel support even when all Pods are Ready.

```bash
config=.akernel/kind/data/kubeconfig
kubectl --kubeconfig "$config" -n akernel exec ds/akernel-node -c akernel-node -- \
  journalctl -u sandboxd.service -n 100 --no-pager
kubectl --kubeconfig "$config" -n akernel exec ds/akernel-node -c akernel-node -- \
  tail -n 100 /home/akernel/logs/sandboxd/sandboxd.log
```

After a failed install, run `make kind-down` before retrying. By default,
running or paused sandboxes, in-flight operations and failed sandboxd or ADX
inventory checks block deletion. Restore unavailable services to check again.

If the cluster is disposable and you cannot recover a service, use
`make kind-down-force` or `python3 deploy/kind/manage.py down --force`.
**This skips both inventory checks and destroys all workloads and checkpoints.**
The launcher still verifies the private kubeconfig, node membership and cluster
CA. The generic `FORCE` variable has no effect on `make kind-down`.

### Recover the private kubeconfig

If `.akernel/kind/data/kubeconfig` changed or is missing, use the original
provider and connection. Check `kind get nodes --name <recorded-name>` using
the name in `cluster.json`. If no nodes remain, follow [Missing cluster](#missing-cluster).

For a live cluster, run `kind export kubeconfig --name <recorded-name> --kubeconfig <new-file>`
with a **new** path under `.akernel/kind/data/`. Compare its SHA-256
(`shasum -a 256 <new-file>`) with `identity` in `cluster.json`. Only if they
match, move any changed kubeconfig aside, rename the export to `kubeconfig`
and retry. Never edit `identity` to match a new file.

If recovery fails and you want to discard the cluster, follow the ownership
checks and manual deletion steps in [Interrupted creation](#interrupted-creation).

### Missing cluster

After an interrupted deletion or an external `kind delete cluster`, retry
`make kind-down` on the original provider and connection. If no nodes remain,
check the name in `.akernel/kind/data/cluster.json` and the active engine
context, especially if you use the default connection.

1. Verify `kind get nodes --name <recorded-name>` succeeds with no nodes.
2. Check for leftover volumes, e.g. `podman volume ls --filter label=<recorded-name>-control-plane`.
   Remove only unused volumes verified to belong to this node.
3. Run `make kind-down KIND_CONFIRM_DELETED=<recorded-name>` to remove only
   the local profile. This requires matching provider settings and no nodes.

If an external tool rewrote the private kubeconfig, move that file aside
before step 3. For older profiles without a recorded provider, move the
private data directory aside under `.akernel/kind/` after steps 1 and 2.

### Interrupted creation

When `kind create` exits with an error, the launcher checks for nodes and a
partial kubeconfig. If the node list is empty and the kubeconfig is missing
or empty, it moves `cluster.json` to `.akernel/kind/recovery/<cluster-name>.json`
and prints the path. You can retry immediately.

Podman may have created a `/var` volume before the node failed to start.
Use the archived name on the original connection to check for leftover
volumes as described in steps 1 and 2 of [Missing cluster](#missing-cluster).

If the move fails, the record stays in `.akernel/kind/data/cluster.json`.
While this file contains `creating: true`, the launcher cannot verify ownership,
even with `--force`.

1. Wait for creation to exit. On the original connection, check `kind get nodes --name <recorded-name>`, creation time and the recorded loopback mappings.
2. Only after confirming ownership, a single control-plane node and no workloads to preserve, run `kind delete cluster --name <recorded-name> --kubeconfig .akernel/kind/data/recovery-kubeconfig`.
3. Once the cluster is absent, follow [Missing cluster](#missing-cluster) to clear the record. Move any partial kubeconfig aside first. Leave unverified clusters and profiles untouched.
