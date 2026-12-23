# Image build downloads

The shared `deploy/scripts/build-image.sh` helper builds the runtime rootfs and all-in-one image for `make build`, `make standalone` and [`make kind-build`](../deploy/kind/README.md#local-development). Downloads use official repositories and pinned upstream releases by default.

## Local Podman builds

`make build` uses Docker BuildKit by default. This command builds both
images in the active Podman connection.

```bash
make build BUILDER=podman IMAGE_REPOSITORY=akernel-all-in-one IMAGE_TAG=dev
```

The same architecture and ADX archive requirements apply. Podman prefixes
local image names with `localhost/` when no registry is specified. Use
`podman push` with a registry destination to publish the image. `make push`
and `make standalone` still call Docker. Podman builds disable automatic
proxy forwarding and reject `AKERNEL_BUILD_PROXY=true`.

If Podman cannot resolve a short image name, add an alias in
`~/.config/containers/registries.conf.d/shortnames.conf` on the build host
(inside the VM for Podman Machine). Replace the registry paths as needed.

```toml
[aliases]
"golang" = "docker.io/library/golang"
"rust" = "docker.io/library/rust"
```

## Default Execd and envd runtime

On AMD64, `make build` with the built-in ADX pins defaults to `execd-envd`
and copies the ADX EROFS into the node image. With custom archive inputs or on
ARM64, the build helper defaults to Execd-only. To build `execd-envd` with
custom inputs, explicitly select E2B and provide both archives from the same
ADX build:

```bash
AKERNEL_ENABLE_E2B=true \
ADX_RELEASE_URL="$RELEASE_URL" ADX_RELEASE_SHA256="$RELEASE_SHA256" \
ADX_EXECD_URL="$EXECD_URL" ADX_EXECD_SHA256="$EXECD_SHA256" \
make build
```

The selected ADX release must implement E2B compatibility. Its Execd component
must contain `adx-execd`, `adx-init`, `adx-bootstrap.img`,
`adx-runtime-rootfs.img`, `envd-manifest.json` and `envd-LICENSE`,
covered by the component manifest. When present, the separate `adx-envd`
must match both envd provenance and the platform's `bin/runtime/envd/envd`.
The node keeps the read-only `/opt/adx/runtime/envd` directory for bind
mounts. Earlier matched pairs without this file remain supported.
ADX's split-component CI builds the pinned
envd by default. Standalone ADX source builds require `ADX_ENVD_SOURCE`.
Keep the default platform and Execd pins aligned with `src/agent-dx`. Validate
the published manifests and archive checksums before updating them. Standard
ADX split-component archives use a GNU release target even though Execd itself
is a static musl executable.

Both build profiles require a split ADX release. AKernel keeps the installed
`/opt/adx/runtime/init` and `/opt/adx/runtime/execd/<sha256>` trees and
`/opt/adx/current/runtime/adx-bootstrap.img`. The Execd-only profile builds a
minimal rootfs without embedding Execd. Its component manifest travels to the
node verification stage so both profiles check commit, target, init, bootstrap
and Execd identities. Pre-split archive overrides require the previous builder.

For `execd-envd`, AKernel verifies the archive and component hashes, checks
the envd ELF and digest in the guest rootfs, rejects an embedded Execd, verifies
both binaries in the bootstrap EROFS and copies the original rootfs
unchanged as `akernel-runtime-rootfs.img`. The Node build verifies the copied
rootfs and metadata again and requires the platform release and runtime
component to match on ADX commit, target and Execd digest. When the platform
manifest also declares EROFS and envd artifact hashes, the Node build checks
those too. The manifests and envd license are installed under
`/opt/akernel/runtime/metadata/`.

Use `AKERNEL_ENABLE_E2B=false make build` for an Execd-only image. When
building the Dockerfiles directly for that profile, select `--target runtime-execd`
for the runtime and pass `--build-arg AKERNEL_RUNTIME_PROFILE=execd` to the node build.

For existing runsc checkpoints, follow the [runtime pinning and upgrade guide](../deploy/docs/runtime-rootfs-pinning.md#moving-from-the-execd-only-default)
before replacing workers that still need to restore from the old EROFS.

Packaging alone does not enable E2B routes. Supply a reviewed deployment YAML
through the existing `AKERNEL_ADX_CONFIG` entry point. With the separate
envd payload, runsc can use bind for default and custom roots. Adxlet maps
the packaged envd path below to `/__envd/envd` for E2B executions. For a
split package without the separate payload, select `adx.bootstrapMode=erofs`
in Helm or configure the independent `adx-bootstrap.img` in Standalone.
Merge these fields into the existing maps for a bind deployment.

```yaml
runtime_profile:
  bootstrap:
    type: bind
    root: /opt/adx/runtime/execd
    target: /__adx
    entrypoint: [/__adx_init/adx-init]
  env:
    ADX_ENVD_PATH: /__adx/usr/local/bin/envd
    ADX_ENVD_SHA256: REPLACE_WITH_ENVD_MANIFEST_SHA256_FIELD
    ADX_ENVD_DEFAULT_USER: user
    ADX_ENVD_DEFAULT_WORKDIR: /home/user
service_overrides:
  apiserver:
    config:
      e2b:
        domain: sandbox.example.com
        envdVersion: REPLACE_WITH_ENVD_MANIFEST_VERSION_FIELD
        envdIngressSources: [REPLACE_WITH_EXACT_RELAY_SOURCE_IPV4]
  ingress:
    env:
      ADX_DATA_PLANE_INGRESS_E2B_ENABLED: "true"
      ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN: sandbox.example.com
```

This fragment applies to profile-based standalone deployments. Explicit-service
deployments put the same API configuration and Ingress environment in their
existing service objects. Helm exposes `adx.e2b` for the shared native/E2B
control plane and worker pool; see [dual SDK and persistent logs](../deploy/docs/dual-sdk-and-application-logs.md). Configure matching trusted profiles on API Server and workers. Select
runsc, Firecracker or firecracker-pvm according to the ADX release's supported
backends and the actual node capability. Firecracker `fromImage` uses OCI
directory roots: enable `virtiofs_enabled = true` under
`[plugin.runtime.firecracker]` in the dedicated worker's sandboxd TOML. The
stock profile disables virtio-fs for its local EROFS runtime.
E2B lifecycle requests also need their
control-plane routes forwarded to API Server by Ingress; preserve the existing
native routes and include `/sandboxes`, `/v2/sandboxes`, `/snapshots`, `/templates`,
`/v2/templates` and `/v3/templates` as required by that release.

Use ADX's E2B deployment instructions for the complete route allowlist, OCI
capabilities, authentication, TLS/DNS and network isolation configuration.
In gateway-authenticated mode envd has no guest token: restrict external and
other-sandbox access to its port to the exact trusted Relay sources. This
build-time profile does not establish those network rules by itself. Use a
dedicated matching worker profile and retain old runtime artifacts for existing
instances and snapshots; building a new image does not migrate them.

`make build-helper-test` checks target selection, rejection of missing or
inconsistent artifacts, and byte-preserving assembly without compiling ADX or
running a sandbox. A full image build and E2B/native SDK lifecycle tests against
the resulting image remain separate acceptance steps.

## API/Ingress-only maintenance image

For a transport-only fix on an already qualified shared E2B/native deployment,
`deploy/scripts/build-control-image.py` accepts a digest-pinned all-in-one base
and a complete, clean amd64 ADX release archive with matching Execd/rootfs/envd
provenance. Build the archive from a fixed source commit with ADX's normal
`make platform-release`, `ADX_ENVD_SOURCE` set to its pinned upstream checkout,
and the Redis 7.2.5 binary pair. Verify the normal release manifest first.
Archive the directory contents, so `manifest.json` is at the archive root.

```bash
python3 deploy/scripts/build-control-image.py \
  --base "$BASE_IMAGE_DIGEST" --archive "$ADX_RELEASE_ARCHIVE" \
  --sha256 "$ADX_RELEASE_SHA256" --commit "$ADX_SOURCE_COMMIT" \
  --tag "$CONTROL_IMAGE_TAG"
```

The helper sends only the explicit archive and installer into Docker's build
context. Installation verifies the archive checksum, clean source identity,
architecture and package's complete file manifest, then uses ADX's installer.
It installs the full release under its new commit; it does not replace selected
binaries under an old manifest. The qualified execution rootfs at
`/opt/akernel/runtime/akernel-runtime-rootfs.img` must remain byte-identical.
This image is for API/Ingress only. It is not a newly qualified worker image.

Set `adx.ingressApi.image.repository/digest` to its verified image digest;
keep `coordinator.image` and `node.image` unchanged. The default ingress image
still inherits `coordinator.image`, then the global image. Qualify that exact
mixed-role combination in isolation before changing the cluster, including old
Snapshots. The roles must share the unchanged runtime profile and state services.
Do not use this path to mix unrelated protocol or execution-runtime changes.

## Package repositories

Select mirrors for one invocation without changing host package-manager or Docker daemon configuration:

```bash
make standalone AKERNEL_BUILD_MIRROR=aliyun
# The same option applies to make build.
```

`AKERNEL_BUILD_MIRROR` accepts `official` (the default) or `aliyun`. The Aliyun preset covers Ubuntu APT, Debian APT in the Go/Rust builder stages. Ubuntu ARM64 selects `ubuntu-ports`; AMD64 selects `ubuntu`. APT source rewriting preserves suites, components, signing keys and signature verification, and changes only recognized official repository URIs in `.list` and `.sources` files. Third-party repositories retain their own URLs. Go keeps its official proxy unless the caller explicitly sets `GOPROXY`; module checksum verification stays enabled.

APT uses the Aliyun HTTP endpoints because minimal Ubuntu images do not yet contain CA certificates; APT still verifies signed repository metadata and package hashes. An explicit HTTPS APT mirror requires a base image with a populated CA trust store; TLS verification is never disabled. See the official [Ubuntu](https://developer.aliyun.com/mirror/ubuntu), [Ubuntu Ports](https://developer.aliyun.com/mirror/ubuntu-ports), [Debian](https://developer.aliyun.com/mirror/debian), [Debian security](https://developer.aliyun.com/mirror/debian-security) mirror documentation.

Nonempty caller overrides take precedence over the preset. These public repository URLs are passed as Docker build arguments, so they must not contain credentials, query parameters or fragments:

| Environment variable | Scope |
| :--- | :--- |
| `AKERNEL_APT_UBUNTU_MIRROR` | Ubuntu AMD64 archive and security repository root |
| `AKERNEL_APT_UBUNTU_PORTS_MIRROR` | Ubuntu ARM64 ports repository root |
| `AKERNEL_APT_DEBIAN_MIRROR` | Debian archive repository root |
| `AKERNEL_APT_DEBIAN_SECURITY_MIRROR` | Debian security repository root |
| `GOPROXY` | Go module downloads; public URL with optional `,direct`, or `direct`/`off` |

Go repository selections are used only during builds; no mirror environment setting is added to the sandbox runtime. Selected APT repository URLs remain in the built images. Mirrors may lag upstream, and failures remain visible instead of automatically switching sources. Docker base-image pulls, GitHub release assets, GitLab source, Cargo packages, NVIDIA repositories use their existing sources. Docker registry mirrors belong to the daemon configuration.

Image builds retry failed APT index refreshes up to five times with increasing delays. Each attempt requires a complete index update and retains repository signature and hash verification. Persistent failures stop the build before package installation.

## Release artifacts

Initialize sandboxd with `git submodule update --init src/sandboxd`; existing checkouts should first run `git submodule sync -- src/sandboxd`. Helm and standalone enable runsc background restore and checkpoint output synchronization. The sandboxd runtime archive manifest supplies the build inputs for gVisor, runc and Firecracker.

Package mirrors do not serve the ADX packages or other release files. For an explicitly selected artifact cache or an unreleased build, the helper accepts these URL/checksum pairs:

| Environment variables | Build stage | Equivalent helper options |
| :--- | :--- | :--- |
| `ADX_EXECD_URL`, `ADX_EXECD_SHA256` | Execd archive | `--adx-execd-url`, `--adx-execd-sha256` |
| `ADX_RELEASE_URL`, `ADX_RELEASE_SHA256` | ADX platform archive | `--adx-release-url`, `--adx-release-sha256` |
| `OTELCOL_CONTRIB_URL`, `OTELCOL_CONTRIB_SHA256` | OTel collector archive | `--otelcol-contrib-url`, `--otelcol-contrib-sha256` |

The default ADX archives are pinned for AMD64. ARM64 builds require both ADX URL/checksum pairs from the same build. [`make kind-build`](../deploy/kind/README.md#building-with-an-adx-nightly) supplies these by default. ELF validation rejects AMD64 archives on ARM64.

Each pair is validated before either image build; downloads retain checksum and native ELF architecture checks. A mirror of the same release must use its existing pinned checksum. Runtime versions and gVisor, runc, Firecracker and distill-fs pins continue to come from their existing manifests.

Source version/revision labels and artifact URL overrides are declared near their uses so changing those inputs preserves preceding dependency layers.

### Environment API source builds

The AKernel source adapter uses the `adx-environment` dependency declared in
[`sdk/python/pyproject.toml`](../sdk/python/pyproject.toml) and
`/api/environment/v1`. The Dockerfiles pin the platform and Execd archive
URLs and SHA-256 values. Archive manifests identify the packaged binaries;
`src/agent-dx/` is a source reference. Keep both archives, that gitlink and
`builder/qualification-sources.json` aligned to the verified
packaging inputs. The recorded sandboxd gitlink is a source pin, not evidence of live runtime qualification. Verify the published SDK wheel against
`native_adx_sdk.wheel_sha256` and the platform's copy against
`agent_dx_platform_artifacts.bundled_sdk_wheel_sha256`. Wheels with the same
version can have different contents.

Use the published wheel for source validation. If the dependency is missing
from your package index, use the bundled wheel under `sdk/` only when its
SHA-256 also matches the published wheel:

```bash
export UV_FIND_LINKS=/absolute/path/to/extracted-adx-release/sdk
make standalone-source-test
```

Archive URL/checksum overrides remain available for validating another build;
select the platform and Execd archives from the same ADX revision and install
that release's SDK wheel. SDK publication requires the declared dependency
to be available from the configured package index.

## Build proxy and network

Export proxy variables for an endpoint reachable from the Docker builder, then opt into forwarding them:

```bash
make standalone AKERNEL_BUILD_PROXY=true
# The same option applies to make build.
```

`AKERNEL_BUILD_PROXY` accepts `true` or `false` and defaults to `false`. The helper forwards the predefined uppercase and lowercase `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, and `ALL_PROXY` build arguments by name to both builds. Keep their values out of command arguments, logs, saved configuration, and Dockerfile `ARG` declarations. Docker may also populate proxies from its [client configuration](https://docs.docker.com/engine/cli/proxy/); omitting this option does not disable those settings.

`AKERNEL_BUILD_NETWORK` accepts `default` (the default) or `host`. Selecting `host` passes `--network host` to both builds, allowing RUN instructions to reach host-local services, including a localhost proxy with OrbStack. These options affect image-build downloads only; standalone containers and sandbox traffic retain their deployment settings.

OrbStack can follow [macOS proxy settings](https://docs.orbstack.dev/docker/network) independently of container environment variables. An empty proxy environment or `curl --noproxy '*'` alone does not establish a direct outbound connection. Build and standalone helpers do not change host-wide proxy settings.
