# Managed Docker runtime

This opt-in runtime profile delegates Dockerfile/Compose semantics to Docker's official Buildx remote driver and Compose/Bake frontend. It connects to an operator-provided BuildKit service without changing that service's deployment. `compose.py` changes publication targets and generates a separate image-reference override; it does not rewrite submitted task files or interpret Dockerfile instructions.

The runtime tool image contains Docker, Compose, Buildx and the AKernel snapshotter. Session endpoints and credentials are injected at launch, outside the image. Buildx pushes native Nydus OCI artifacts directly to an internal CNCF Distribution Registry and returns digest references. No OCI archive passes through the Harbor client and no task artifact is published to ACR.

Build targets are matched to services through native Compose service labels,
preserving case and punctuation. Image-only projects need no native build
targets; their images still pass through the native format-conversion exporter.
Publication names are unique within each invocation, and `outputs.json` retains
the service-to-target/reference mapping used to read Buildx results. Image
references are opaque handles; consumers must not derive them by lowercasing a
service name. A missing or ambiguous build target is an error, even when the
service also declares an image.

`image_provider.py` validates immutable build metadata through sandboxd's private Unix API. Managed Compose uses `docker pull` once per published digest through the DinD bridge. Allow the guest to reach the sandboxd bridge address on TCP 15272. The build profile only accepts digest requests within its session repository prefix. The generated Compose override uses these local images with `pull_policy: never`.

The Registry requires private routes from build workers for push and from runtime nodes for pull. Harbor clients do not require direct Registry access or Kubernetes credentials. Registry credentials are separate from AKernel API keys. Use TLS with a trust chain available to build workers, runtime nodes and the configured distribution path. Private HTTP requires an explicit isolated-network policy and compatible Dragonfly configuration. Standard scoped Bearer authentication can retain access control without applying a password hash to each manifest/blob request. `registry.insecure` is an explicit operator option, not a default.

BuildKit owns cache validity. Worker-local caches reuse steps on the same worker. Cache persistence and request affinity depend on the BuildKit deployment and are not guaranteed by this adapter. Cross-worker registry cache import/export is a separate native Buildx policy; runtime Nydus artifacts must not be represented as BuildKit cache records. ROFS and Dragonfly cache final content independently from build-step caches.

The runtime retains streamed Buildx diagnostics and allows at most three attempts
of the same native Bake command when Buildx definitively exits1 with the terminal
`failed to get compression blob "nydus": not found` export error, including its
`merge nydus layers: get compression blob` variant. Any native
`no-cache` target limits the operation to one attempt. Build failures, access
errors, process/transport exceptions, and signal exits propagate directly. This
is bounded recovery for that specific exporter/cache failure; it does not
repair the BuildKit implementation or establish an exactly-once contract for
external side effects in Dockerfile instructions. Final metadata and runtime
image pulls are used only after a successful Bake result.

`ComposeProject.bind_runtime(sandbox, descriptor)` binds a newly prepared runtime and permits initial peer-restricted tunnel creation. `ComposeProject.attach()` remains the restore binding: it must not start daemons, build, run Compose up or create replacement tunnels. `network_mode: service:...` is resolved using Docker's native namespace-owner inspection, preserving the task's network configuration.

Named single-container `image-build` returns verified artifact/process metadata through the authorized `/describe` operation without mounting or registering the task rootfs on its temporary build helper's node. The final single-container sandbox mounts that image through the ordinary runtime path.

The broker uses the collection lock for `/describe`. Image preparation and mount ownership belong to sandboxd. A checkpoint contains image dependencies and holds no local lease.

Run adapter regressions with `python3 -m unittest discover -s builder/managed-docker -p 'test_*.py'`. SDK changes additionally require `make sdk-check`; helper changes require `go test ./...` in `builder/image-bridge`. Use an owned namespace/data directory and delete sandbox/snapshot records before unmounting collections or deleting Registry storage.

To also validate plans with official Compose and Buildx, supply executable paths
from the selected runtime toolchain:

```sh
AKERNEL_TEST_DOCKER_COMPOSE=/path/to/docker-compose \
AKERNEL_TEST_BUILDX=/path/to/docker-buildx \
python3 -m unittest discover -s builder/managed-docker -p 'test_*.py'
```

These additional tests use an empty client configuration and an unavailable
Docker socket. They exercise native parsing and `bake --print`, without a
daemon, builds, Registry traffic or cluster changes. Real publication and
checkpoint/restore require separate runtime integration tests.

## Platform-owned profile

Native builds publish to a fresh invocation tag and return immutable digests.
If Buildx exits with the specific post-publication `unknown blob ... in history`
error, the runtime inspects every planned output with the official Docker CLI
and verifies its raw manifest digest, size and platform. It adopts the published
outputs only after all checks pass, records the original error in a publication
receipt, and does not replay the build. A separate exact internal-deadline case
requires completed native manifest-push acknowledgements for every target and
matching Registry digests; explicit attestations are ineligible for this recovery.
Buildx exit 100 alone does not establish publication. Metadata-file provenance
defaults to Docker's supported `disabled` mode; an explicit operator setting is
preserved. This skips the optional client history lookup, without claiming to
repair server-side history or storage failures. Missing or partial publication, ordinary
build errors, authentication failures and unknown command outcomes still fail.

Managed builds export the original native Docker/Buildx targets directly. They do not append an application interpreter, synthetic harness layer or PATH entries. Whole-sandbox checkpoint/restore is performed externally by Sandboxd/runsc and requires no Python or process-tree stop/continue in task images. Runtime control tools may use Python in the platform's own tools image; this is separate from application image requirements.

`registry_auth_file` accepts Sandboxd's flat credential map or a standard Docker `auths` configuration for the platform-owned build client. Configure the image manager with a separate pull-only credential; do not give its account push permissions. With standard Registry token authentication, Buildx, the image manager and Nydus exchange credentials for short-lived, repository-scoped Bearer tokens. The private Registry and issuer require authenticated access; private networking is not an authorization policy.

The runtime broker delegates bounded, digest-addressed manifest/config reads to Sandboxd's private `/registry_metadata` Unix interface. Sandboxd reuses `go-containerregistry`'s standard challenge, scoped token reuse and refresh implementation. Neither the SDK nor the Python broker parses credentials or implements a second Bearer protocol. Metadata size/digest validation and collection repository-prefix checks remain mandatory; blob data continues through the existing Dragonfly/ROFS path. The Unix interface is platform-only and is never mounted in a sandbox.

See [the operator-only Sandboxd configuration](profile.example.toml).

Size the control plane separately from task sandboxes. The
[core-chart capacity overlay](control-capacity.example.yaml) provides an example
Coordinator budget for environment catalogs and retained snapshot tombstones. It changes no task resource limits and is not a concurrency
guarantee. Apply it as an operator Helm values file, nested under `core` when
using the umbrella chart. Track Coordinator memory, restarts and request latency;
catalog filtering fixes do not eliminate the need for a suitable control budget.

Harbor uses the deployment's managed writer for a Dockerfile and the
configured durable runtime for Compose. An operator can select a specific
durable runtime in the runner template. Temporary writer profiles are
selected through the [image retention service](../../deploy/registry-retention/README.md).
`DockerRuntime(profile=...)` forwards only that capability in `extra_config`.
Sandboxd authorizes the trusted ADX tenant label against the operator allowlist,
chooses the pinned tool image and creates a distinct collection for each fresh
environment, including independent verifiers. It injects readonly configuration,
credentials and collection mounts; client-selected reserved mounts are rejected.

Package `provider_service.py` and `image_provider.py` on the runtime node. The
all-in-one image includes the opt-in `akernel-managed-images.service`; operators
supply `/etc/akernel/managed-runtime.env` containing `MANAGED_RUNTIME_ROOT`,
`MANAGED_IMAGE_SOCKET`, `MANAGED_IMAGE_PORT`, configure matching Sandboxd
`[plugin.managed_runtime]` / `[plugin.managed_runtime.profiles.harbor-v1]`, then
run `systemctl enable --now akernel-managed-images.service`. No unit/profile is enabled by default. Keep the private broker
and Registry on reachable internal routes. Never expose the image Unix socket.

Use `AKERNEL_BOOTSTRAP_MODE=erofs` for standalone or `adx.bootstrapMode=erofs`
for Helm. Set the managed profile's `bootstrap_root` to
`/opt/adx/current/runtime/adx-bootstrap.img` so ADX and sandboxd select the
same read-only startup image.

The Sandboxd profile owns `image` (digest pinned), `registry`, `repository_prefix`,
`registry_auth_file`, `registry_insecure` (explicit private-HTTP configuration only),
`buildkit_endpoint`, `provider_url`, `bootstrap_root`, `allowed_tenants`, `writable_mb`, and `minimum_root_mb` (defaults to 4096 MiB). The total writable-storage floor is the image upper plus this root-layer reservation. Before starting each worker, run `python3 builder/managed-docker/profile_metadata.py /path/to/sandboxd.toml` and merge the resulting labels into its ADXlet service `config.labels`. Labels contain only profile names and minimum MiB; regenerate them with every storage-geometry change. The SDK queries this authenticated resource metadata using its own connection before allocating a managed sandbox, reserves the default floor, and adds a hard placement condition for compatible workers. Explicit requests or limits below the floor fail before creation. Sandboxd checks the actual total quota again before any collection filesystem changes. Ordinary image sandboxes do not perform this preflight.

Managed Compose inputs are frozen and uploaded unchanged. The runtime's official `docker compose config` resolves services after startup, including native `!reset` and `!override` tags; the SDK does not parse or merge managed YAML. Call `start_runtime()` before obtaining service handles.

The snapshot compatibility fingerprint excludes `allowed_tenants`. Restore still checks the tenant against the current allowlist first: expanding or reordering authorization preserves compatibility; revocation denies restore. Tool, bootstrap, storage and other captured runtime configuration changes remain incompatible. An incompatible fingerprint/schema change requires draining the affected snapshot generation before a profile upgrade. Node-local lease recovery does not imply cross-node portability or a qualified arbitrary runtime upgrade.
The operator, rather than the Harbor user, builds and publishes the tool image
from this directory and supplies the matching image-bridge binary in its context.

Checkpoint output includes `extra_images.json` with pinned image dependencies. Each restore checks current admission and profile compatibility and creates a new collection. Keep published digests available for all retained checkpoints. Use the matching guest and node versions together. See [DinD checkpoint requirements](../dind/README.md#checkpoint-and-restore).

Call `project.pull()` before checkpointing a build-backed project. After
restore, `project.pull()` reuses each exact `repository@digest` listed in
Docker's local `RepoDigests`. The new session cannot pull from the old
repository prefix. If a local reference was deleted or an output was never
pulled, rebuild it in the new session.

## Packaging and compatibility

For a default `build_image(context)` call, planning returns the exact
repository and tag before Bake pushes. The AKernel retention service uses
that plan to track the configured TTL and sandbox use. [Temporary image retention](../../deploy/registry-retention/README.md)

Build the all-in-one image with the repository's maintained build helper. The
Sandboxd gitlink and runtime manifests select the runtime implementation; the
Agent DX source reference and platform/Execd URL/checksum pairs must identify the
same published source. Verify complete package manifests, architecture and
matching platform/component Execd bytes before packaging. Downloaded optional
AFS/envd payloads do not enable those services.

For control-only upgrades, retain the deployment's qualified guest-rootfs pin
and complete compatible runsc bundle while snapshots depend on them. Changing
the guest runtime, provider identity or captured profile requires an explicit
compatibility and retention plan. See
[runtime-rootfs pinning](../../deploy/docs/runtime-rootfs-pinning.md).

Record tested sources, image digests, workload results and cleanup in release
qualification evidence. Keep run-specific measurements, PR status and rollout
history outside this operator guide.


## Image-only projects on ordinary DinD

`DockerRuntime.managed()` follows the tenant's authenticated Compose selection.
With `dind-images-v1` it selects the deployed tool digest, node and file-backed
upper. Call `Sandbox(**project.sandbox_options())` then `project.start_runtime(sandbox)`
once. This starts guest Docker on its native socket. Native Compose resolves the
active services; a build service requires a build-enabled runtime. For an
image-only project, `build()` validates that no publication is needed. Call
`pull()` before `up()`. Preparation records each service's exact repository
digest and writes an override. The resulting `up` uses `--no-build --pull never`.

Keep `project.descriptor` with the checkpoint. A bound project's
`sandbox_options()`, or explicit `sandbox_options(restore=True)`, supplies the
captured placement and `dockerStorageMB` DinD storage configuration to
`Sandbox.from_snapshot`. Direct `DockerRuntime` users can also pass
`runtime.sandbox_options(restore=True)`.
After reconnect or restore use `ComposeProject.attach(sandbox, descriptor)`;
`reconnect_network()` remains a compatibility no-op because restored Docker
networking uses the stable guest `eth0` interface with `MASQUERADE`. These
operations preserve the daemon,
containers and tunnel identities. Use `down()` and the usual sandbox and
checkpoint cleanup when finished.

A repeated preparation first checks Docker's local RepoDigests. Only a matching
repository and digest can satisfy an immutable input. An absent artifact requires
a pull under the current session authority. For named build profiles, a missing
source-session output may require a fresh authorized build. Marked image-only
snapshots require a compatible SDK; older schema-1 descriptors keep their original
profile and tool. [Deployment selection](../../deploy/registry-retention/README.md#ordinary-image-only-compose-runtime)

## Opt-in durable Compose builds on ordinary DinD

The SDK advertises `Akernel-Compose-Build: 1` to the authenticated Compose
selector when ADX uses verified HTTPS. The stock selector keeps its existing
behavior. A deployment offering ordinary builds returns `dind-build-v1` only
to capable clients and advertises the matching tool digest, storage geometry
and approved BuildKit endpoint on the selected node. A pool without build
supply should continue selecting its existing named writer for build tenants.
Keep image-only tenants on `dind-images-v1`.

On a fresh project's `build()`, the same authenticated route receives
`phase=open-build`, the bound `environment_id`, a unique `publication` ID,
and the native active service names. A supplier must verify the current
tenant, instance generation, tool and node placement, reserve capacity and
restrict the worker and registry writes to that instance and its assigned
ordinal service repositories. Its response contains only the nonsecret
`endpoint` and `repository` (ending in `/<publication>/service-0`).
It must honor an idempotent `close-build` keyed by the same instance and ID,
including a close arriving before open, and expire orphaned access independently.
The stock deployment does not supply these sessions.

The guest runs native Bake once and records a service-to-digest receipt only
after all outputs are known. Its durable output must remain readable by the
tenant's existing DinD reader after writer closure. Writes are closed on both
success and failure. After a lost result, use the original project and call
`pull()` to reconcile an existing receipt. A missing receipt requires operator
reconciliation before starting a new project. Attach and restore can read
captured artifacts and run services without opening another build session.

### Explicit durable single-image builds

`build_image(context, profile=alias)` retains the caller's selected alias.
On verified ADX HTTPS the SDK advertises `Akernel-Durable-Image: 1` on the
existing profile scope request. A temporary writer is rejected. An ordinary
`managed: false` reply selects the named path. To opt in, a trusted supplier
includes `durable_image` with the exact profile, fresh ID, matching build tag,
`commit_image_process: true`, and the same v1 `build_helper` fields used for a
temporary build. The scope query only selects coordinates. No write access
or temporary reservation is created. The stock supplier keeps its old response.

After the native plan matches the assigned tag the SDK opens the same durable
session as Compose, passing the explicit profile and the singleton service
`single`. The supplier must bind the alias, authenticated tenant, actual
helper placement and generation, publication and repository before granting
writes. After one solve, close revokes access and verifies the immutable
reference against the assigned tag, manifest, Nydus format and OCI config.
The close receipt contains `reference` and `image_process`. On failure or a
lost reply the SDK releases the session and helper without submitting another
solve. The supplier must complete revocation even if verification fails or a
client disappears. Durable outputs have no SDK expiry or pressure eviction.

An explicit Compose runtime (`DockerRuntime(profile=alias)`) remains offline on
construction, direct `sandbox_options()`, and snapshot attach/restore. During
fresh `ComposeProject.prepare()` under verified ADX HTTPS, the SDK negotiates
`Akernel-Compose-Alias: <alias>` on `compose-runtime`; only an explicit
`equivalent_profile` reply for `dind-images-v1` switches that alias to ordinary
DinD. Unmatched aliases, name-only matches, single-image offers, and
build-enabled explicit profiles stay on the legacy named path and fail closed on
pools without legacy profile labels.
