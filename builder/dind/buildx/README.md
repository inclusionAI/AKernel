# Remote builds inside DinD

Install this optional Docker CLI plugin in a Linux/amd64 outer image that
supports the [on-demand DinD pull path](../README.md#on-demand-pulls-with-a-user-image).
It uses the Docker 28.3.3 CLI, official Buildx v0.27.0 and Compose v2.39.2,
Python 3 at `/usr/bin/python3`, and the image bridge for Docker name
normalization. For normalization, the plugin prefers the node's read-only
mounted `/__dind/akernel-image-bridge` when executable and falls back to the
guest-installed `/opt/akernel-image-bridge`. Keep the official Buildx
executable at `/usr/local/libexec/docker/cli-plugins/docker-buildx`.

## Install

The default `dind` target in [the DinD Dockerfile](../Dockerfile) is
Python-free. Because this plugin executes with `/usr/bin/python3`, install
Python 3 in the guest image alongside the plugin. From the AKernel checkout,
add these lines to the Dockerfile for an Alpine-based guest image (such as
`docker:28.3.3-dind`), with the repository root as the build context (for
another distribution, install its Python 3 package so `/usr/bin/python3` is
available).

```dockerfile
RUN apk add --no-cache python3
COPY --chmod=0755 builder/dind/buildx/dind_buildx.py /usr/local/lib/docker/cli-plugins/docker-buildx
```

Alternatively, package just the plugin and copy its filesystem into an
existing compatible image or guest with Python 3 installed at
`/usr/bin/python3`.

```sh
docker buildx build --output type=local,dest=./dind-plugin builder/dind/buildx
# Inside an Alpine-based guest, with dind-plugin available:
apk add --no-cache python3
install -D -m 0755 dind-plugin/usr/local/lib/docker/cli-plugins/docker-buildx \
    /usr/local/lib/docker/cli-plugins/docker-buildx
```

The upstream Docker CLI searches this system directory before libexec.
Check for higher-priority user plugins in the selected Docker configuration.
Remove the installed file to uninstall. Installing it starts no daemons.

## Configure and use

Start Docker in the user-selected guest when required. Provision a trusted
remote BuildKit worker with both the Nydus RAFS v5 exporter and Nydus base
image support. The verified worker is
`ghcr.io/nydusaccelerator/buildkit:v0.31.1-nydus.1`; its exporter reads
`nydus-fs-version=5`. The builder needs access to the base and output repositories.
The node image manager needs separate read access to the output repository
via the existing DinD pull configuration. Restrict network access and
registry permissions to the intended tenant and prefix.

Build and publish your chosen outer image with the plugin installed as above.
The example assumes your deployment provisions the three builder TLS files
under `/run/secrets` in the new guest and registry access in the invoking
user's Docker configuration. Substitute your image, endpoint and prefix.
Run this with the [configured SDK](../../../sdk/python/README.md#install-and-configure).

```python
from akernel_sdk import Sandbox

sandbox = Sandbox.create(
    image="registry.internal/team/docker-env:v1",
    runtime="runsc",
    storage_mb=4096,
    extra_config={"dind": True, "dockerStorageMB": 4096},
)
try:
    sandbox.commands.run("start-docker", check=True)
    result = sandbox.commands.run(
        r"""
        set -eu
        docker buildx create --name dind-remote --driver remote \
          --driver-opt cacert=/run/secrets/ca.pem,cert=/run/secrets/client.pem,key=/run/secrets/client.key \
          tcp://buildkit.internal:1234
        export AKERNEL_DIND_BUILDER=dind-remote
        export AKERNEL_DIND_OUTPUT_PREFIX=registry.internal/team/session
        cd "$(mktemp -d)"
        printf 'FROM busybox:1.36\nCOPY message /message\n' >Dockerfile
        echo hello >message
        docker build -t hello:v1 .
        docker run --rm --pull=never hello:v1 cat /message
    """,
        check=True,
        timeout=300,
    )
    print(result.stdout)
finally:
    sandbox.kill()
```

The sample reserves 4 GiB for the sandbox root and 4 GiB for Docker writable
layers (8 GiB total), and uses the guest-packaged `start-docker` launcher.
When the node mounts DinD tools read-only at `/__dind` (`tools_dir`), start
Docker with `DockerRuntime().start(sandbox)` (imported from `akernel_sdk`)
instead. The plugin itself only needs the running guest Engine, its containerd
image store and the tools listed above.
For a Compose project, use the same client configuration with
`COMPOSE_BAKE=true docker compose build`, then `docker compose up --no-build --pull never`.

Provision certificates and registry credentials at runtime. Buildx stores
the named instance and driver TLS material in its client state. Protect
that directory with the same permissions as the source secrets. The
endpoint and output prefix have independent settings. A prefix has an
explicit DNS registry (optionally a port) and at least one lowercase path
component. Use a trusted internal registry for outputs. Docker Hub output
prefixes are rejected before solving. Docker Hub names remain valid for local
tags and base images.

With both `AKERNEL_DIND_*` variables unset the plugin delegates to official
Buildx. Setting either one enables validation of both for build commands.
A configured build uses the named remote driver and the guest's default
Docker context. Keep the standard local socket and Compose Bake integration.
Registry operations on public or private base images follow the builder's
own resolver configuration.

After Docker starts, regular users with access to the guest Docker socket
can build with their own writable Docker configuration and remote instance.
The plugin reads public Engine image metadata through the Docker CLI and
locks the guest's `/var/run` directory inode with Linux `flock`. All plugin
users of the same daemon must see the same readable directory on a filesystem
that supports shared and exclusive locks. The daemon may use a custom PID
file. Finish in-flight builds before replacing an older plugin that locks
`/var/run/docker.pid`; the two versions use different lock inodes.

## Publication, local tags and reuse

Each solve pushes a unique tag under `<output-prefix>/dind` using a single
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
updates. On a tag failure or interruption the plugin reconciles any in-flight
tag assignment and rolls back prior assignments under the exclusive lock,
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
Compose selects the services and build dependencies. The plugin also accepts
the same resolved local-image JSON plan via `docker buildx bake -f -`, and
the installed executable accepts `build` directly. Run `docker buildx build --help` with
configuration set for the supported flags. Single-platform linux/amd64
builds support files, tags, build arguments, labels, targets, quiet output,
metadata and iid files. Backend, exporter, attestations and target platform
are fixed. Unsupported flags and incompatible Compose output plans fail.
The plugin forwards other Buildx subcommands to the official executable.
The legacy builder, direct Engine API builds, arbitrary Bake files,
`COMPOSE_BAKE=false` and third-party plugins are outside this CLI integration.
