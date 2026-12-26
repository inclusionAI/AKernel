# Remote builds inside DinD

A client can keep using `docker build`, `docker buildx build` and Compose.
The Go adapter passes the solve to official Buildx, exports a Nydus image
to a registry, pulls the immutable result through sandboxd, and assigns
the requested name locally. For example, a caller that uses
`--output=type=docker,name=harbor-prebuilt:demo` can immediately run
`docker run --pull=never harbor-prebuilt:demo`. No image archive is
imported into the sandbox.

## Prerequisites

Use a Linux/amd64 guest supporting [on-demand DinD pulls](../README.md#on-demand-pulls-with-a-user-image)
and install official Docker Buildx in a system plugin directory.
The adapter searches `docker/cli-plugins` under `/usr/local/lib`,
`/usr/local/libexec`, `/usr/lib` and `/usr/libexec`, skipping its own executable.
The adapter requires no guest Python. The node launcher was tested with
Docker Engine 29.10.2, Buildx 0.30.1 and Compose 2.40.3.

Use a trusted BuildKit endpoint with the Nydus RAFS v5 exporter and Nydus
base image support. The tested worker is
`ghcr.io/nydusaccelerator/buildkit:v0.31.1-nydus.1`. Allow the builder to
read base images and publish results under a dedicated prefix. Allow the
node image manager to read those results. Buildx connects directly to
the remote driver. A separate build service's executor credentials are
not automatically available on that connection. Set up registry access
before enabling builds and restrict access to trusted tenants.

## Enable at startup

Enable [DinD on the worker](../README.md#worker-setup) for trusted tenants
with `tools_dir = "/opt/akernel/dind"`. Configure the builder once per
deployment. For the AKernel Helm chart, use the following values.

```yaml
core:
  node:
    config:
      dind:
        buildkit:
          address: tcp://buildkit.internal:1234
          outputPrefix: harbor.internal/akernel-cache
          # driverOpts: cacert=/run/secrets/ca.pem,cert=/run/secrets/client.pem,key=/run/secrets/client.key
```

For standalone, create `deploy/standalone/config/buildkit.conf` before
starting the node. Use one literal `key=value` per line without shell quoting.

```ini
address=tcp://buildkit.internal:1234
outputPrefix=harbor.internal/akernel-cache
```

Both deployments mount the file read-only at `/__dind/buildkit.conf` in
DinD sandboxes. Roll out updated nodes before creating new sandboxes.
Use an address reachable from the guest. The optional
`driverOpts` value is passed to Buildx as one comma-separated driver option.
Provision TLS files separately at guest paths. Keep credentials out of this
shared file. The output repository is `<outputPrefix>/dind`.

On a fresh sandbox, `DockerRuntime().start()` registers the remote builder
`akernel` and links the image bridge as `docker-buildx` in the current
Docker configuration. Leave this plugin slot free. The caller only needs
a DinD image and storage settings.

```python
from akernel_sdk import DockerRuntime, Sandbox

with Sandbox.create(
    image="registry.internal/team/docker-env:v1",
    runtime="runsc",
    storage_mb=4096,
    extra_config={"dind": True, "dockerStorageMB": 4096},
) as sandbox:
    DockerRuntime().start(sandbox)
    sandbox.commands.run(
        r"""
        set -eu
        cd "$(mktemp -d)"
        printf 'FROM busybox:1.36\nCOPY message /message\n' >Dockerfile
        echo hello >message
        docker buildx build --output=type=docker,name=hello:v1 .
        docker run --rm --pull=never hello:v1 cat /message
        """,
        check=True,
        timeout=300,
    )
```

The node file takes precedence over all three legacy launcher variables.
Without it, the launcher still accepts `AKERNEL_DIND_BUILDKIT_ADDR`,
`AKERNEL_DIND_OUTPUT_PREFIX` and optional `AKERNEL_DIND_BUILDKIT_OPTS`.
With neither configuration, Docker keeps its original builder.

Do not repeat setup after restore. The saved builder must remain reachable
from the new node and published digests must remain available. For Compose use
`COMPOSE_BAKE=true docker compose build`, then `docker compose up --no-build --pull never`.

## Standalone install

If you already manage a named remote builder, install the adapter separately
and omit launcher registration. From the AKernel checkout, build the static
plugin and copy the result into the guest. Avoid overwriting official Buildx.

```sh
docker buildx build --output type=local,dest=./dind-plugin builder/dind/buildx
# Inside the guest with the packaged directory available
install -D -m 0755 dind-plugin/usr/local/lib/docker/cli-plugins/docker-buildx \
    "$HOME/.docker/cli-plugins/docker-buildx"
export AKERNEL_DIND_BUILDER=dind-remote
export AKERNEL_DIND_OUTPUT_PREFIX=registry.internal/akernel-cache
```

Both settings are required for standalone remote builds. With neither
setting nor launcher configuration the plugin delegates to official Buildx.
Use the default Docker context and local socket. The output prefix requires
an explicit internal registry and at least one path component.

After Docker starts, regular users with access to the guest Docker socket
can build with their own writable Docker configuration and remote instance.
The plugin reads public Engine image metadata through the Docker CLI and
locks the guest's `/var/run` directory inode with Linux `flock`. All plugin
users of the same daemon must see the same readable directory on a filesystem
that supports shared and exclusive locks. The daemon may use a custom PID
file. Finish in-flight builds before replacing an older plugin that locks
`/var/run/docker.pid`; the two versions use different lock inodes.

## Publication, local tags and reuse

BuildKit handles build caching. The adapter publishes every selected
result by digest to `<output-prefix>/dind` without a remote tag. Builders
in the same trust group can share the prefix. See the
[Harbor guide](../../../deploy/harbor/README.md) for retention settings.
Single builds and Compose use the same
Nydus image exporter with RAFS v5, OCI media types, forced compression and
provenance disabled. For every result the plugin reads the manifest digest
from Buildx metadata, calls native `docker pull <repository>@<digest>` and
checks Docker's RepoDigests. Only then does it assign the requested local
tags. `--load` has the same result locally. A failed solve, pull or digest
check leaves previous tags intact. An intermittent dual-target Nydus export
has failed with `failed to get compression blob "nydus": not found`. The
plugin returns the exporter error without a retry or format change. The current DinD pull path requires at
least one filesystem layer in the final image. A zero-layer result can be
published and then fail its native pull, leaving previous tags intact.
The exact output repository `<output-prefix>/dind` is reserved for published
results. Choose another repository for local output tags.

Plugin processes take a shared lock while reading the local parent aliases
and an exclusive lock while applying or rolling back tags. Concurrent
builds can take their snapshots together and release the lock before solving.
Native Docker clients can read or change tags independently during these
updates. On a multi-tag failure the plugin rolls back attempted assignments under the exclusive lock,
retaining and reporting any rollback backup whose restoration cannot be
verified. Docker has no group tag transaction. A daemon crash, external retag
or failure during rollback requires operator reconciliation.
Requested metadata and iid files are staged before tagging and replaced
after tagging succeeds. If a final rename fails, Docker tags have already
been applied; each output file is replaced individually.

Later builds use BuildKit source policies to resolve current local tags
to immutable digests already pulled from this output repository. This
applies to literal `FROM base:v1` and to `ARG BASE` followed by
`FROM ${BASE}`. A fresh remote worker can use the same parent with zero
build cache. In a fresh guest, first pull the published repository digest
and tag it locally, or supply that digest directly as the base. Keep
published manifests and blobs for the lifetime of dependent builds and
snapshots. Other base names resolve normally on the remote worker. Passing
`docker build --pull` or `docker compose build --pull` (when every selected
Bake target has `pull: true`) skips local parent alias rewriting so BuildKit
resolves the latest upstream image from the remote registry instead. If a
single Compose Bake plan mixes `pull: true` and non-`pull` targets while
local aliases exist, the plugin rejects the build rather than silently
overriding an explicit pull request.

## Supported commands

Use `docker build`, `docker buildx build --load`, or `docker compose build`.
For a single local tag, `docker buildx build --output=type=docker,name=<tag> .`
uses the same publish, pull and tag flow as `--load -t <tag>`. Use this form
on its own, without a destination file, additional outputs, `--load` or `-t`.
Compose selects the services and build dependencies. A `target:` context
outside the selected group stays in the Bake plan as a cache-only dependency.
Only selected services are published and tagged locally. The plugin also accepts
the same resolved local-image JSON plan via `docker buildx bake -f -`, and
the installed executable accepts `build` directly. The help command displays upstream Buildx help. Single-platform linux/amd64
builds support files, tags, build arguments, labels, targets, quiet output,
metadata and iid files. Backend, exporter, attestations and target platform
are fixed. Unsupported flags and incompatible Compose output plans fail.
The plugin forwards other Buildx subcommands to the official executable.
The legacy builder, direct Engine API builds, arbitrary Bake files,
`COMPOSE_BAKE=false` and third-party plugins are outside this CLI integration.
