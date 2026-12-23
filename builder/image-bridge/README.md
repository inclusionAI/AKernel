# Managed Docker image bridge

This helper exposes sandboxd-provided immutable ROFS image mounts as committed containerd snapshots, with private upper/work directories owned by the sandbox. It does not introduce another registry layer cache. Metadata-only image registration and source Dockerfile/Compose discovery use containerd, compose-go and BuildKit parsers.

Source attribution is retained in [NOTICE](NOTICE).

The operator packages this helper in the [managed runtime](../managed-docker/README.md). Platform-managed clients do not need a local helper, Go toolchain, Registry credentials or node paths. The following discovery/startup details apply to client-managed mode.

In client-managed mode, run the client helper on Linux and build it for the
client's architecture. The sandbox uses a Linux/amd64 helper. Build on Linux
with the Go version required by [go.mod](go.mod):

```sh
cd builder/image-bridge
CGO_ENABLED=0 go test ./...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o /path/to/akernel-image-bridge .
```

In client-managed mode, the Python SDK's `prepare_compose_images()` invokes `--mode discover`, resolves tags and verifies OCI manifest/config bytes. Credentials stay on the client; the runtime image manager must independently be authorized to fetch the pinned images. Only metadata is uploaded. Layer bytes are mounted by the existing sandboxd OCI/ROFS provider, which owns node-wide caching and distribution.

`DockerRuntime.sandbox_options()` supplies the ROFS mounts and `fileBackedTmpfsMounts` to fresh creation and snapshot restore. `DockerRuntime.start()` uploads the helper when configured, starts its private containerd and bridge, registers original image aliases, then starts dockerd. Call start only once on a fresh sandbox; never on a restored sandbox. Failed startup is cleaned up by the owner deleting the newly created sandbox, not by touching shared node state.

Automatic Compose uses these mounted roots for image-only services as well as build bases. After registration, the SDK verifies aliases against their pinned target digests and checks the committed ROFS snapshots. It does not use native Compose pull for those inputs: Docker Compose can pull digest references even with `--policy missing`, which would incorrectly enter the ordinary layer extraction path. Automatic `up` also disables repeat pulls. An absent registration fails instead of bypassing the mount plan or silently copying image layers into private storage. Different image manifests/configurations can legitimately share one chain ID; the validated configuration and chain bind their ROFS roots before verification allows that sharing.

For prebuilt workload images, the client uses `--mode normalize-images` with
a JSON mapping from workload names to digest references. The guest capability
`docker_images_schema: 1` supports this plan kind. Registration uses the same
mounts, metadata and private containerd namespace as the Compose path. After
dockerd starts, the SDK checks every name and committed root. The explicit
plan delegates ordinary layer extraction to the sandbox's overlay snapshotter
for native Docker pulls. Compose plans retain their existing extraction guard.
The public API and test fixture contract are in the
[SDK guide](../../sdk/python/README.md#prepare-named-docker-images-in-a-fresh-sandbox).

Client-managed discovery requires **discovery schema 2**. Check with `akernel-image-bridge --mode capabilities` before uploading project data. The probe sends no project data. Discovery rejects Dockerfile/build-context paths or `.env` links escaping the frozen project and does not inherit unspecified client environment variables. External `include` / `extends.file`, remote contexts and platform emulation are outside client-managed discovery; pass explicit supported Compose files instead. Use matching SDK and helper capability contracts.

Use `DockerRuntime.default_image`, the public Docker Hub `docker.io/library/docker:28.3.3-dind` image. Fresh startup installs missing Alpine support packages, so no custom runtime image build or push is required. An explicitly supplied outer image must provide Docker 28.3.3, containerd/ctr, Python 3, findmnt/mount, Bash, iproute tools, iptables-legacy and iptables-legacy-restore. The `runner-guest` target in `builder/dind/Dockerfile` packages these and the guest helper; use repository root as build context. The SDK can upload the matching helper from the client. No helper binary is downloaded automatically.

## On-demand Docker pulls

The [guest launcher](../dind/README.md#on-demand-pulls-with-a-user-image)
starts the helper with `--dind http://sandboxd.akernel.internal:15272`.
Docker keeps its standard socket.
Its `/etc/docker/certs.d/_default/hosts.toml` points to sandboxd for all
registries. Avoid per-registry overrides in the tool image. Sandboxd uses
the original registry (`ns`) to resolve the manifest and config, then maps
the ordered diff IDs to a chain ID in the collection. The default registry
endpoint and snapshot requests use the same collection token.

The helper wraps containerd's overlay snapshotter. For Snapshots v1
`Prepare` it commits each remote prefix and returns `AlreadyExists` to skip
guest layer downloads. It uses the remaining layers in
`containerd.io/snapshot/cri.image-layers` to request only the complete
root via `POST /snapshot/prepare?chain=sha256:...`. If a cached prefix is
later run as a base image, the first mount can request that missing root.
The read-only directory at `/opt/akernel-images/<chain hex>` replaces
only the image lowerdirs. Docker's init layer and private upper remain
local. DinD needs no plan, image registration or reverse containerd RPC.

### Versions and upgrade checks

The tested Linux/amd64 configuration uses `docker:28.3.3-dind`, Docker Engine and CLI 28.3.3, containerd and ctr 1.7.27, and Compose 2.39.2 on runsc systrap and KVM. Verify the guest binaries with `docker version`, `ctr version` and `docker compose version`. Docker's [vendored client](https://github.com/moby/moby/blob/v28.3.3/vendor.mod#L29-L30) and the [bridge dependencies](go.mod) have independent versions.

Qualify other versions before deployment. The bridge uses [Snapshots v1](https://github.com/containerd/containerd/blob/v1.7.27/vendor/github.com/containerd/containerd/api/services/snapshots/v1/snapshots.proto), but Docker controls layer downloads. [Docker 29.9.0](https://github.com/moby/moby/blob/docker-v29.9.0/daemon/containerd/image_pull.go#L225-L246) and [29.10.2](https://github.com/moby/moby/blob/docker-v29.10.2/daemon/containerd/image_pull.go#L309-L348) omit `akernel` from the default lazy-pull list. Keep `features.lazy-pull=true` in the [DinD daemon config](../dind/daemon.json). Docker 28.3.3 accepts this setting. For Docker 29.10.2, test with standalone containerd and ctr 2.4.3. Verify that the guest content store contains the manifest and config but no layer blobs after a fresh pull.

1. Run a pre-registered digest with `--pull=never`, then exercise native pull, run and image-only Compose in a sandbox with `storage_mb=8192` and `extra_config={"dind": True, "dockerStorageMB": 49152}`.
2. Run two siblings and then their base. Check file visibility and private writes.
3. Compare cold and warm registry requests by digest. Guests should fetch only metadata. Check OCI, Nydus and absence of public conversion requests.
4. Release one sandbox while the other runs, then check cleanup after the last owner exits.

## Runtime requirements

The default Linux/amd64 runsc profile preserves default/custom IPv4 Compose bridge networks, DNS and TCP/UDP userland port mappings. The operator must enable `extra_args = ["--net-raw=true", "--allow-packet-socket-write=true"]` under `[plugin.runtime.runsc]` for Docker 28. The DinD launcher configures forwarding and MASQUERADE on the stable guest interface `eth0`. Managed Compose also uses SDK-managed service tunnels. Docker owns bridges, IPAM and DNS. [Restore](../dind/README.md#checkpoint-and-restore) requires no manual network refresh. Task Dockerfiles and Compose files remain unchanged. Host networking is an explicit compatibility option. Unregistered image names require on-demand pulls. Remote contexts and platform emulation remain out of scope. Client-managed native builds run inside the sandbox; the platform-managed profile delegates builds to remote BuildKit. This is not a complete shared Docker content store: exporting/saving/pushing an image may still fetch layers.

The file-backed upper requires sandboxd managed tmpfs support and runsc checkpoint support for those mounts. For on-demand DinD the SDK adds the Docker capacity to the sandbox storage request and limit. Reflink must be configured by the deployment, on a compatible filesystem and same mount; the SDK does not change deployment durability policy or replace runtime bundles. Memory mode is an explicit alternative and counts file contents toward memory snapshots.
