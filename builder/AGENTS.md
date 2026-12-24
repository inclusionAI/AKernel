# Building AKernel

Use the [repository checks](../AGENTS.md#test) from the repository root.
See the [build guide](README.md) for mirror, network, artifact and override
options. Keep deployment defaults aligned with [deployment rules](../deploy/AGENTS.md).

## Build inputs

- Initialize `src/sandboxd` at the parent gitlink before building. Check
  the URL, revision and working tree. The build compiles this checkout,
  including the Firecracker guest agent. Use `make versions` to inspect
  inputs. Keep component versions independent of parent OCI labels.
- Use sandboxd's `third_party/runtime-versions.env` for gVisor, runc and
  Firecracker. Test a new runtime through a sandboxd revision that pins it.
  Keep pooled TAP compatibility and the final image checks together.
  Install the complete gVisor archive with `third_party/install-gvisor.sh`.
  Verify the archive SHA-512 and ship runsc, shim and matching helpers.
- Use [distill-fs release pins](distill-fs-versions.env) and
  [the installer](scripts/install-distill-fs.sh). Verify the published
  archive, provenance, version, binary hash and static ELF contract. Ship
  licenses and manifest. Reject missing or invalid pins without guessing a
  checksum or falling back to the source checkout.
- Align default ADX pins with the `src/agent-dx` gitlink. To test another
  revision, use matching platform and Execd archives from that build.
  Keep E2B guest verification in the runtime stage. In the node stage,
  cross-check manifests, commit, target and Execd digest for both profiles.
  Keep collector checksums aligned with `OTELCOL_CONTRIB_VERSION`. Every
  URL override needs its checksum.
- Keep official downloads, repository verification, signing keys and TLS
  checks as defaults. Preserve bounded, complete APT refreshes through
  [apt-get-update.sh](scripts/apt-get-update.sh). Use Docker's predefined
  proxy arguments by name only. Never log or persist credential values.

## Profiles and runtime layout

Use Docker BuildKit by default. `make build BUILDER=podman` selects Podman
for both local image stages. Keep standalone, push and explicit proxy
forwarding on Docker. Configure the image repository and tag in the profile
consumed by both build and push. A command-line build override does not update
the profile. Skip both steps for a deployment using an existing image.

For `make build`, resolve `AKERNEL_TARGETARCH`, then a supported single
`DOCKER_DEFAULT_PLATFORM`, then amd64. Explicit flags override the selected
profile, which overrides defaults. Validate merged flags and pins before
building. Set both platforms and sandboxd's target architecture. Check ELF
headers with [verify-elf-arch.sh](scripts/verify-elf-arch.sh) even under
emulation. Run `make build-helper-test`.

- Built-in amd64 pins default to `execd-envd`. Keep the original ADX EROFS
  bytes. Custom inputs and ARM64 default to Execd-only. For custom E2B
  builds require both matching archive pairs and explicit opt-in. Route
  activation is separate. For Execd-only omit xattrs, file capabilities
  and extended ACLs from the local EROFS to keep runsc compatibility.
- Preserve the [split bootstrap](../deploy/docs/runtime-rootfs-pinning.md).
  Keep Execd outside the rootfs, with read-only init, digest-addressed
  Execd, manifest and independent bootstrap EROFS. API Server and adxlet
  must agree on selection. Use bind for runsc/runc and erofs for VM or
  managed Docker. Preserve lowercase `container=oci` for systemd PID 1.
- Native ARM64 requires matching ADX archive pairs. Kind supplies defaults
  locally. Use runsc or optional runc and reject VM payloads and NVIDIA GPU
  requests. Runc requires explicit inclusion and operator enablement.
- Package the pinned virtiofsd source and lockfile build, libraries and
  licenses only with the Firecracker VMM, kernel and matching guest initrd.
  Use EROFS roots by default. Directory roots require an explicit compatible
  virtio-fs profile. Verify actual node capabilities before runtime tests.

## PVM

Follow the [PVM guide](../deploy/pvm-runtime.md) and the single
[host profile](../deploy/pvm/host-profile.json). Derive exports from that
profile. Verify the host kernel, compiler, receipt, fixtures and OOT module
pair. Build against the existing distribution kernel without replacing it.
Keep host and guest sources separate. PVM replaces Kata in the selected
profile and leaves ordinary hardware KVM defaults intact.

Use sandboxd's independent `third_party/firecracker-pvm.json` for a locked
candidate or the unchanged promoted asset. Fail on checksum mismatches.
The maintainer-dispatched PVM workflow needs an immutable allowed ref,
the expected profile and a bounded disposable L1. Prevent stale ignored
bundles in both disposable CI checkouts, including the sandboxd submodule.
Qualify the actual backend. Hardware KVM tests do not cover PVM, and strict
TSC does not establish raw-TSC continuity or heterogeneous migration.

## Managed Docker and DinD

Consult the [managed builder](managed-docker/README.md), [image bridge](image-bridge/README.md),
[DinD guide](dind/README.md) and [SDK rules](../sdk/python/AGENTS.md#docker-and-compose)
for the lifecycle in scope.

- Derive storage metadata from the sandboxd profile via
  [profile_metadata.py](managed-docker/profile_metadata.py). Advertise it
  through ADXlet labels. Reserve the profile floor and constrain placement
  before creation. The node enforces current authorization and storage on
  every restore. Exclude allowlists from the compatibility fingerprint.
- Pass unmodified YAML including merge tags to official Compose. Delegate
  remote builds to Docker CLI, Compose and the Buildx remote driver. Use the
  configured BuildKit and Registry. For single images get process defaults
  via metadata-only `/describe`. Acquire the rootfs in the final sandbox.
- Publish under fresh invocation tags. Only reconcile the recognized
  post-publication Buildx history error after official Docker inspection
  verifies immutable manifests for every output. The internal deadline
  case also needs a completed push acknowledgement matching every digest.
  Explicit attestations require native completion. Exit 100 alone proves
  nothing. Preserve the original failure for partial or unknown results.
  Never replay an uncertain build. Default optional provenance to disabled
  and preserve overrides.
- Reuse sandboxd's image manager and Dragonfly/ROFS cache. Use an authorized
  private collection and the DinD bridge. Check pinned references and committed
  snapshots for image-only services and Dockerfile bases, including during
  `up`. Reject missing registrations. Preserve extraction checks and keep
  replacement lower layers out of the private upper.
- Separate live owner references and checkpoint dependencies in
  `extra_images.json`. Restore immutable backends into a fresh collection.
  Hold the collection lock for metadata access. Mount release and capability
  expiry never authorize Registry deletion. Follow the
  [temporary image retention contract](../deploy/registry-retention/README.md).
- For [on-demand pulls](dind/README.md#on-demand-pulls-with-a-user-image),
  keep node tools separate from sandbox credentials. Test the read-only
  `/__dind/start-docker` launcher and in-image path. Keep the default target
  Python-free and separate from `runner` and `runner-guest`. Preserve original
  task PATH and native build targets. Start Docker only on fresh creation.

Run the affected managed builder and Buildx unit suites and image bridge
Go tests as defined in [CI](../.github/workflows/ci.yml). Verify SDK changes
with `make sdk-check` and the affected integration scenarios.
