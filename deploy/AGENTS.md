# Deploying AKernel

Follow the [root approval and credential rules](../AGENTS.md#protect-deployments-and-credentials).
Use the [deployment guide](README.md) for commands and defaults. Keep
standalone, chart and Terraform inputs aligned where they share a contract.

## Profiles and lifecycle

- **Cloud**. Confirm the account, region and selected `ENV`. Use
  `NON_INTERACTIVE=1` with explicit inputs for unattended setup. Match
  Aliyun zone and vSwitch CIDR counts. Review generated plans including
  optional Dragonfly pools and costs. Retain existing TLS, bootstrap key
  and Redis Secrets on upgrade. `make token` exposes administrator credentials.
  `make print-env >/dev/null` writes protected `token` and `sdk.env` files.
- **[Source standalone](standalone/README.md#quick-start-from-source)**.
  Keep the native Docker daemon architecture check, clean sandboxd gitlink,
  occupied-name preflight, profile lock, unique source image and node/gateway
  health checks. Check platform and image compatibility before changing
  credentials or resolvers. OrbStack needs native ARM64. Keep proxy credentials
  in the protected profile env-file.
- Verify recorded container IDs, images and mounts before status or stop.
  Drain sandboxes before stopping. Stop/removal failures must return nonzero.
  Preserve unrelated containers and stopped profile data. Keep
  `source-state.json` and `sdk-env.sh` in the source data directory. Direct
  startup uses `sdk.env` and a separate token. Preserve both listener ports.
- **[Kind](kind/README.md)**. Keep the builder independent of the provider.
  Select the verified node or builder architecture unless explicitly set.
  Keep ARM64 defaults local to kind. Resolve both ADX archive pairs from
  one manifest and record architecture and commit for mutable nightly URLs.
  Keep loopback bindings, private state, live identity checks, interrupted
  creation records and retryable deletion. Check worker access to
  `/dev/loop-control`. Drain both inventories before updating within the
  same ADX release. Preserve the ephemeral Redis Pod.
- **Kubernetes**. Keep Coordinator and Ingress/API Server in separate
  Deployments with independent supervisors and probes. Redis persists
  authoritative state. Keep control roles and Redis out of node Pods.
  Preserve adxlet's own state subtree, live Redis Secret lookup and CNI
  enforcement for NetworkPolicy.
- Preserve lowercase [`container=oci`](README.md#systemd-container-identity)
  in the final image, Helm and standalone. Otherwise privileged systemd
  shutdown can remount host filesystems read-only. Import ADX configuration,
  Redis and node identity from PID 1 while honoring explicit service overrides.
  Keep ADX and Collector preStop hooks and termination grace longer than stop
  budgets. Test shutdown on a dedicated idle cluster with the
  [node lifecycle regression](tests/kubernetes/node_lifecycle.py).

## Upgrades, storage and recovery

- Crossing the [ADX rc21/rc22 inspection boundary](README.md#adx-rc21rc22-offline-upgrade-and-rollback)
  requires an offline procedure in both directions. Stop internal and external
  producers. Verify all tenants and workers are drained, including paused
  environments. Stop on unknown inventory, ownership or outcomes. Hold old
  workers at the controller through staged values, verify zero workers and
  start the target Coordinator before matching workers. Never use a single-step
  upgrade, mixed-version rollout or automatic rollback across this boundary.
- [Pin the qualified runtime bytes](docs/runtime-rootfs-pinning.md) for
  compatible runsc snapshots. Check source and current Execd digests before
  mounting read-only. Preserve the pin during control-only upgrades and keep
  referenced cache files and superblock checks. Drain before bootstrap
  changes. Roll back matching configuration, binaries, rootfs and snapshot
  generation together. Keep API Server and adxlet bootstrap selection aligned.
- Local recovery points follow sandbox lifetime. Keep local-only mode and
  the persistent checkpoint directory configured together. Keep runtime
  state and private writable layers local with consistent in-container paths.
  Preserve background restore and output synchronization. Standalone uses a
  loop-backed filestore for disk quotas. Keep the ACK native XFS filestore
  unbounded to avoid reintroducing loop storage. Check FICLONE between
  local checkpoint inputs and filestore for native reflink.
- [S3 checkpoints](shared-storage/production.md) use object storage and local
  capture/restore paths. Share the credential Secret only with nodes and
  Coordinator. For [distributed_fs](shared-storage/README.md), only those
  roles mount the shared path. Match namespace, alias and prefix, reserve
  `local`, verify mount identity and path isolation, and keep reclamation
  with Coordinator. Drain before changing storage identity or mount.
- Managed JuiceFS is opt-in. Preserve client placement constraints and
  affinity, bounded readiness checks on every selected host, separate
  node-local cache, `cacheLargeWrite: true` and `writeback: false`. Drain
  consumers before replacing OnDelete clients, then recreate consumers.
  The idempotent format Job preserves existing volume settings. Change
  retention explicitly. Keep credentials, format, mount and GC in deployment.
- Keep [ChunkDB capacity](README.md#shared-chunkdb-capacity) uniform for
  all users on a node. Preserve the `# AKERNEL_CHUNK_DB_SIZE` template
  marker. Existing caches do not support in-place resizing. For
  [HostPath roots](docs/hostpath-roots.md) and
  [node directories](docs/node-local-directories.md) verify the operator's
  expected mount and keep helper and core/umbrella chart tests aligned.
- For [temporary images](registry-retention/README.md), discover the writer
  and bind each slot to its Registry origin and prefix. Verify publication,
  instance and checkpoint holds against ADX. Keep the original digest across
  restore and confirm worker stop before exclusive resumption. Separate
  writer and maintenance storage. Fence retired volumes before GC. Pressure
  eviction requires opt-in, confirmed use and idle grace.

## Runtime and networking

- Check advertised capacity. A node without usable KVM may still serve
  runsc. Kata and Firecracker require usable KVM and matching payloads.
  For [PVM](pvm-runtime.md), qualify the selected L1, module pair and
  guest bundle separately. Keep [build inputs](../builder/AGENTS.md#pvm)
  consistent with sandboxd.
- For Firecracker, standalone and direct Helm default to `Async` with
  virtio-fs disabled. The [ACK](terraform/aliyun/values-akernel.yaml.tmpl)
  and [CCE](terraform/huaweicloud/values-akernel.yaml.tmpl) Terraform templates
  enable virtio-fs and select `AsyncDirect`. Check effective overrides,
  io_uring for asynchronous I/O and STATX_DIOALIGN for direct I/O. Select
  a synchronous engine explicitly when required. Drain before VMM, kernel,
  initrd or virtiofsd changes. Restores retain the saved engine.
- Keep Firecracker file roots and mounts EROFS with private ext4 writes.
  OCI/Nydus directory roots require read-only virtio-fs from the existing
  image manager. Avoid extra conversion or reference counting. OCI image
  mounts remain unsupported. Retain external directories for restore.
- Runc shares the host kernel and requires build and runtime opt-in. Verify
  [worker preparation](README.md#runc-worker-preparation-and-recovery).
  Accept registered OverlayFS/EROFS without module files. A failed init blocks
  the entire Pod. Preserve [resolver separation](standalone/README.md#dns-resolver-sources)
  and direct-resolver markers. Require an explicit host source with
  systemd-resolved. Drain before replacing the node or resolver snapshot.
- For network ACLs, check TUN, bridge DNS ports, firewall forwarding and the
  [selected backend](standalone/README.md#network-backend). Drain existing
  records before enabling ACLs. Preserve unrestricted traffic without a
  policy and independent ingress, egress and DNS rules. Keep selective
  HTTP egress separate from Runtime Control protection. Match Relay and
  sandboxd ports, trust only the advertised control endpoint and preserve
  bridge-only defaults. Keep standalone local DNAT for shared Ingress.
- Keep HTTPS control/API/PTY and HTTP sandbox data on separate listeners
  with configurable public ports. Standalone must export an HTTPS gateway
  for private published ports, including custom ports. Keep the Terraform
  profile's data address mapping separate. Plaintext E2B is opt-in. Preserve TLS
  for native, admin and Agent control. Before an API-only image upgrade,
  verify the complete control package, mixed-role compatibility, old
  snapshots and server-rendered Pod templates.

## Capacity and observability

- [Pressure admission](README.md#disk-pressure-admission) is opt-in. Preserve
  node-visible disk paths independently of capacity discovery.
  [Oversubscription](README.md#resource-oversubscription) belongs only on
  the API Server. Omit it when disabled. Unit ratios still derive requests.
  Resumes retain saved resources. New snapshot-based sandboxes use current
  creation policy.
- Preserve [profile-specific memory defaults](README.md#aggregate-sandbox-memory-budget).
  Verify cgroup v2 and effective memory after ancestor limits, reserve,
  schedulable CPU, capacity and allocation/release accounting. Standalone
  `auto` does not guarantee scheduler alignment. Require an empty subtree
  before adding or lowering a parent cap. Retain stricter caps. Validate
  PVM opt-in separately on the target host and compare parsed TOML after
  rewriting, including unrelated fields.
- Follow [control-plane sizing and PVC migration](docs/control-plane-capacity.md).
  Preserve explicit node inputs and omitted limits inherited from requests.
  Pin existing CCE pool flavor and migrate capacity before raising requests.
  Keep the upgrade-plan regression on synthetic prior state without refresh
  or apply. Verify host, Pod and sandbox PID limits independently. Preserve
  [ACK pull modes](terraform/aliyun/README.md#ack-worker-image-pulls).
- Preserve explicit zero for [Coordinator reclamation](README.md#coordinator-memory-reclamation).
  Reused Helm values without an interval stay disabled. Keep missing
  measurements, stale snapshots and unknown outcomes visible. Patch only
  present ADX roles and preserve the loader's single-pass expansion rules.
- Scope dashboards, logs, TraceQL, joins and recording rules by `cluster`
  and `adx_env`. Align Collector and monitor identities. Preserve dashboard
  UIDs, normalized log metadata, runtime-control events and opt-in detail
  scrapes on the existing Prometheus instance. Keep API and autoscaling
  ports distinct. Use milliseconds for Grafana dates and seconds for source
  metrics. Align datasource intervals with scrapes and use `$__rate_interval`.
- Validate rendered monitoring rules with promtool and inspect live targets,
  samples and real SDK telemetry after collection changes. Exercise query
  bursts and browser interpolation when changing dashboard links. Storage
  monitoring does not qualify backup or isolated recovery.

## Verification

Start with the [root test matrix](../AGENTS.md#test). Run affected tests
from the repository root with the dependencies used in [CI](../.github/workflows/ci.yml).

| Change | Additional checks |
| --- | --- |
| Kubernetes ingress and ADX configuration | `python3 deploy/akernel/charts/core/tests/test_adx_chart.py -v`, `make deploy-adx-contract-test`, then the standalone `direct-ingress` group for real TLS, PTY and HTTP access |
| ACK image pulls | `make deploy-ack-image-pull-test` |
| Shared storage | `python3 deploy/shared-storage/tests/test_ha_layout.py -v` and actual mount, cross-node or failure tests for the claimed behavior |
| Runc filesystems | [Targeted probes](tests/kubernetes/runc_filesystems.py). Only structured scheduling rejection counts as the expected negative result. Record image, host, Pod, fault and recovery evidence. Separate synthetic recovery, real module loading and host loss. |
| Runtime compatibility | Select the [SDK integration tests](../sdk/python/README.md#examples-and-tests) on eligible nodes. For Firecracker test OCI and Nydus RAFS v5 directory roots, reload and independent writes. For native v6 use [named image tests](../sdk/python/README.md#named-image-integration-tests) with Linux/amd64 runsc. |

Run [native restore fault tests](tests/native_restore/README.md) only on
a dedicated empty backend with shared test paths. Use a dedicated empty
local standalone and installed SDK for [TCP/conntrack diagnostics](tests/checkpoint_conntrack/README.md).
Distinguish capture, file rollback and network recovery, and report setup
failures or unknown outcomes as incomplete coverage.
