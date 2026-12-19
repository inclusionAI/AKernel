# Temporary image retention

The default `build_image(context)` path publishes single-Dockerfile outputs to
one of two privately operated Registries. Harbor uses the same AKernel address
and tenant token for builds, sandbox creation and snapshot recovery. One
SQLite ledger on its own volume tracks publication, expiry, instance use and
checkpoint dependencies. ADX supplies the authoritative instance and snapshot
catalogs. Workers keep reading the immutable image at its original address.

```mermaid
flowchart LR
    H["Harbor task<br/>Dockerfile or existing image"]
    SDK["AKernel SDK<br/>build_image with TTL<br/>Reserve image use before create"]
    R["AKernel retention service<br/>Digest, TTL and reference ledger"]
    DX["Agent DX<br/>Existing instance and snapshot APIs"]
    BK["Shared BuildKit"]
    W["Worker / Dragonfly"]
    A["Registry A + PVC A<br/>Read-only during GC"]
    B["Registry B + PVC B<br/>Accepts new builds"]
    O["Operator or capacity controller<br/>Volume measurements and rotation"]

    H --> SDK
    SDK -->|"Register publication and use<br/>Report confirmed stop"| R
    SDK -->|"Submit native build"| BK
    SDK -->|"Manage sandbox lifecycle"| DX
    R -->|"Verify stop and snapshot dependencies"| DX
    R -->|"Delete eligible manifests"| B
    BK -->|"Push new images"| B
    DX --> W
    W -->|"Pull retained digests"| A
    W -->|"Pull new digests"| B
    R -->|"Schedule capacity and periodic GC"| O
    O -.->|"Switch new builds to B"| R
    O -.->|"Fence writers, then run GC"| A

    classDef sdk fill:#dbeafe,stroke:#2563eb,color:#172554,stroke-width:2px;
    classDef retention fill:#ffedd5,stroke:#ea580c,color:#431407,stroke-width:2px;
    classDef storage fill:#ede9fe,stroke:#7c3aed,color:#2e1065,stroke-width:2px;
    class SDK sdk;
    class R retention;
    class A,B storage;
```

Blue marks the SDK changes, orange marks the retention service, and purple
marks the two independent storage endpoints. The diagram shows B active during
A's GC window. The service can sweep eligible manifests on A before A is sealed.
During GC, workers keep pulling retained digests from A's original endpoint.

## Configure

1. Provision A and B with independent storage and stable read addresses. Set
   each slot's `origin`, `profile` and dedicated `repository_prefix` under
   `registries`. Use the same Registry and repository prefix in the matching
   Sandboxd profile. Both writers can use the same BuildKit. Grant the
   collector manifest deletion only within that prefix, and reserve the
   namespace for lifecycle-managed publications. Configure a distinct durable
   runtime under `compose_profile`. The SDK obtains the writer with a
   publication reservation and checks explicit runtime selections against
   the configured temporary writers before publishing.
   For a private Dockerfile base, mount a separate pull credential scoped to
   the input repositories at the exact source hostname on the builder workers.
2. Copy the example configuration and supply a PVC-aware maintenance driver.
   Defaults are 24 hours for a build, seven days for the maximum override, one
   hour of idle grace, 80%/65% watermarks and a six-hour GC rotation. Expiry
   begins after the Registry confirms the published digest. Terminal receipts
   are pruned after seven days. Use `auto_delete: false` for initial observation.
   [Configuration example](config.example.json)
3. Run one service replica with its database on an independent persistent
   volume. Expose its admission routes under `/api/akernel/v1/images/` on the
   existing AKernel ingress. The sample NGINX location verifies the upstream
   certificate for `image-retention` through an operator-supplied CA. Define
   the `akernel_image_lifecycle` upstream for your private service. Bind the
   existing tenant's AKernel credential as `api_token_file` and configure the
   matching instance namespace under `tenant`. Each deployment and database
   serves one trusted tenant. Give its separate ADX observer read access to
   that tenant's instances and snapshots. The optional private `/v1/` endpoint
   accepts only `runner_token_file`. Maintenance operations stay on the local
   operator CLI. [Ingress location](nginx-location.conf)

   A ledger binds the tenant, ADX observer origin and Registry slot identities,
   including their prefixes. Supply settings that match the existing
   publications when opening the ledger. Use separate ledgers and storage
   for newly provisioned scopes while old publications still have live
   instances or checkpoints. Credentials can rotate at the same paths.

For temporary builds, operators can set `commit_image_process` to `true`
after verifying that the retention service can read both manifests and OCI
config blobs directly from both Registry slots. Its Registry reader rejects
redirects. This option defaults to false. A compatible SDK and tool image
negotiate a digest-only build result during planning. The service verifies the
planned tag, immutable manifest and config before returning process defaults
with the commit receipt. Older clients and helpers keep their existing flow.
This option affects artifact delivery only. Builder placement, session
credentials and explicit durable profiles still use the deployment's runtime.

Clients can request early expiry with `POST /api/akernel/v1/images/release`
and `{"reference": "registry/repository@sha256:…"}`. An authenticated request
for a recorded digest returns HTTP 202 and its effective `expires_at`.
Repeating it preserves the deadline, including while deletion is in progress.
Unknown digests, external images and pruned receipts return `404 IMAGE_NOT_FOUND`.
No Registry delete permission is issued to clients. With `auto_delete=false`,
release closes ordinary new admission and leaves the publication available
for operator observation. Physical collection follows the normal GC cycle.

```sh
python3 retention.py --config /etc/retention/config.json \
  --database /var/lib/retention/state.sqlite serve --listen 0.0.0.0 \
  --tls-cert /etc/retention/tls/tls.crt --tls-key /etc/retention/tls/tls.key
```

The service protects busy, paused and pending instances after TTL. An owned
SDK sandbox reserves its stop against the current ADX assignment and reports
a generation-conditional worker stop. While its stop receipt is pending, new managed
creates with the same name wait for resolution (HTTP 409). Repeating an owned
handle's `kill()` can deliver a lost receipt. The service releases the holds for
that assignment after confirmation and reconciliation. ADX's immutable
`creation_generation` lets a bound hold follow the same sandbox across a
cross-node resume. Same-name replacements have their own first generation. During
a mixed-version rollout, an unknown lifetime keeps the digest protected unless
an independent hold covers the current assignment.
Deploy the ADX `/environments/{id}/stop` API before enabling managed traffic.
Stop requires a matching published worker receipt for running, paused and failed
assignments. Older gateways and directory-only deletion cannot supply one.
A lost worker can disappear from the directory before physical teardown.
Those holds require independent stop evidence.

Before capturing a reusable checkpoint the SDK registers its source digest
against an already bound instance. This survives timeouts and source deletion.
Once the source is gone the controller checks the complete ADX snapshot catalog
for that source. A ready checkpoint pins its digest across any number of
restores. Each restore first verifies the ready snapshot and acquires a fresh
instance hold, including after the publication TTL. The controller checks both
kinds of reference again when claiming a manifest for deletion. Uncertain
observations defer reclamation. Snapshot state is kept by the existing snapshot
store. The protected base layers stay on their original Registry PVC.

Instance and snapshot holds cover the sandbox root image. The tenant's ADX
snapshot catalog identifies the root image and omits additional OCI mounts.
The SDK therefore requires durable images for OCI mounts on create and restore.
Before enabling GC, drain any instances and retire any checkpoints that older
clients created with temporary mounts, or keep those digests available.

External images, shared BuildKit caches, and Compose service collections have
independent lifetimes. Compose uses the configured durable runtime because its
outer sandbox may reference multiple service images. Direct Nydus consumers
of temporary outputs must use a lifecycle-aware SDK. Explicit durable SDK
runtimes remain available for independent consumers.

The SDK asks the authenticated `scope` route whether a qualified image or a
named runtime belongs to the configured policy. Each temporary Registry's
namespace is reserved even when a specific digest has no publication record.
Admission and release validate the exact digest in the ledger. Install the
route before exposing temporary outputs and keep it enabled while serving
them. A missing public route represents a deployment without image retention.
Service errors propagate to the client.

Upgrade the service before deploying this SDK. These
guarantees apply to creates and stops routed through the same tenant ledger.
Drain older or direct clients before they can recycle the same names.
Inspect `status` for unresolved holds and `pending_stops` for the corresponding
instance, assignment generation, hold and stop request. Use `cancel-hold --confirmed-absent`
for a create known never to have started. An operator who verifies physical
teardown of an existing sandbox can use `release-hold --confirmed-stopped`.
The latter also checks that the instance is absent from ADX.

### Ordinary image-only Compose runtime

For an opted-in tenant, set `compose_profile` to its durable reader and
`compose_runtime_mode` to `dind-images-v1`. This adds `runtime_mode` to the
authenticated `compose-runtime` reply. Omitting the option keeps the named
runtime. Keep that reader available to older SDKs and existing checkpoints.
This selector issues no BuildKit or Registry write grant.

Enable this mode only for tenants already authorized to pull every image the
selected node can access through standalone DinD. Configure the node's
`[plugin.dind].allowed_tenants` accordingly. Use a separate reader pool if the
old project requires narrower repository access. In ADXlet `config.labels`
on each eligible node, advertise both of the following reader-specific values:

```text
AKERNEL_COMPOSE_RUNTIME_<reader> = dind-images-v1 <tool image@sha256:digest> <upper MiB> <total MiB>
AKERNEL_RUNTIME_PROFILE_<reader> = <total MiB>
```

For no-profile pools without `AKERNEL_RUNTIME_PROFILE_<reader>`, set
`compose_placement_version` to `2`. Verified HTTPS clients advertise
`Akernel-Ordinary-Placement: 2`; the selector returns `placement_version: 2`
only to capable clients, and the SDK checks the node's advertised `Disk`
capacity and allocatable space against `<total MiB>` instead of the legacy
profile label. Optionally list qualified image-only aliases in
`compose_equivalent_readers` so fresh `ComposeProject.prepare(..., runtime=DockerRuntime(profile=alias))`
can explicitly negotiate `Akernel-Compose-Alias` and receive
`equivalent_profile` only when the tenant's read scope and geometry match.
Every alias listed in `compose_equivalent_readers`—including aliases distinct
from `compose_profile`—must also advertise its own
`AKERNEL_COMPOSE_RUNTIME_<alias>` label on each eligible target node (and
`AKERNEL_RUNTIME_PROFILE_<alias>` if using placement v1).

Use the pinned DinD tool image containing the matching bridge, `start-docker`
and Compose adapter. Reserve the full writable budget, including root storage
above the snapshotter upper. The SDK requires verified ADX HTTPS, a ready
matching node, and a single valid geometry. Keep the same pool and digest
available to restore its checkpoints. The new descriptor pins the selected
node. See the [managed Compose workflow](../../builder/managed-docker/README.md#image-only-projects-on-ordinary-dind)
for the fresh and restore calls.

### Ordinary build helper offer

A verified HTTPS ADX client sends `Akernel-Build-Helper: 1` on temporary
`begin` requests. The body still contains only `ttl_seconds`. The bundled
service ignores the header and returns its usual writer. An integration with
an existing tenant-scoped session issuer may add the following **nonsecret**
fields to the authenticated receipt when the header is present:

```text
commit_image_process = true
build_helper = {version: 1, image: <tool digest reference>, node_id: <ADX node>,
                storage_mb: <reserved and total MiB>, endpoint: <tcp://host:port>,
                repository: <registry>/<prefix>/<publication id>/service-0}
```

Advertise the tool and endpoint in that ready worker's ADX labels
`AKERNEL_BUILD_HELPER_IMAGE_V1` and `AKERNEL_BUILD_ENDPOINT_V1`. For `version: 1`
offers keep the existing writer storage-floor label; for `version: 2` offers
(negotiated when the client sends `Akernel-Ordinary-Placement: 2`) advertise
`<tool digest reference> <storage_mb>` in `AKERNEL_BUILD_HELPER_IMAGE_V1`, and
the SDK verifies that exact pair together with ADX's published `Disk` capacity
and allocatable budget without requiring `AKERNEL_RUNTIME_PROFILE_<alias>`. The
SDK places a regular runsc sandbox named after the publication tag, sends the
context and nonsecret Buildx settings, then checks the helper's plan against
the exact repository and tag. An invalid offer fails before publication. Durable
builds keep their named profile unless explicitly offered via `scope`.

The issuer must independently authorize the workload against the actual
tenant, node, helper instance and image. Enable access only after a matching
plan, limit writes to its reserved repository and reconcile grants after
disconnect, helper exit or expiry. A node label, a predictable sandbox name
or knowledge of the TCP address confers no authority. Keep builder transport
and registry authorization outside the SDK. The bundled service has no grant
provider; leave the offer absent wherever these conditions are unmet.


## Capacity management

With the supplied capacity configuration, `serve` starts the periodic sweeper
and the capacity controller together. The controller measures both volumes
during physical GC. Admission starts after fresh volume observations. Operating
an external controller is also supported by starting `serve --external-maintenance`
and one `maintain` process with the same database and configuration.

```json
"capacity": {
  "driver": "/etc/retention/registry-maintenance",
  "storage_ids": {"a": "registry-a-volume-uid", "b": "registry-b-volume-uid"},
  "high_watermark_percent": 80,
  "low_watermark_percent": 65,
  "max_in_flight_builds": 16,
  "prepare_seconds": 600,
  "poll_seconds": 10,
  "max_sample_age_seconds": 60,
  "rotation_interval_seconds": 21600,
  "drain_seconds": 1800,
  "driver_timeout_seconds": 3600,
  "lru_idle_seconds": 3600
}
```

Admission stops at the high watermark and resumes at the low watermark.
Each build reserves a place before it starts a preparation sandbox, and the
reservation counts towards the per-writer limit through publication. The
SDK releases unused reservations after preparation failures. Set
`prepare_seconds` for the time allowed to schedule the sandbox, upload the
context and register its publication plan. An expired reservation cannot
start a push. Admission and planning both require a fresh volume measurement.
A capacity rejection returns HTTP 503 with code
`REGISTRY_CAPACITY_UNAVAILABLE`. Size the headroom and concurrency limit for the
largest concurrent builds because the registry learns blob sizes during upload.

The controller rotates at the high watermark or on the configured interval.
It also rotates when the build limit stays occupied entirely by stale plans, so an
interrupted publication can be reconciled after fencing. Set
`rotation_interval_seconds` to zero to disable periodic rotation.
Rotation starts new builds on a healthy standby and gives planned builds on the
retiring slot up to `drain_seconds` to finish before fencing. Set that window
for the build time you want to allow during rotation. When both volumes are
blocked, the controller first tries to reclaim the standby. If it comes back
without enough headroom, the controller pauses new build admission and drains
the former writer for its own maintenance. Each restore must pass the write
check and the capacity threshold before it can reopen admission. If both
volumes remain blocked, maintenance retries alternate after a five-minute
cooldown. Existing sandboxes keep reading their original digest and endpoint.
If a write check fails after GC, the controller records a pending restore and
keeps that slot sealed. A blocked writer can then drain and collect its own
volume. Future attempts resume at restore and wait when a fresh measurement
shows zero available bytes. Inspect `status` for measurements, queued
maintenance, pending restores, publication states,
and the per-slot count of abandoned repositories awaiting cleanup.

Set `lru_idle_seconds` to a positive idle grace to allow early eviction of
temporary images published with that policy. The receipt exposes
`pressure_evictable`. Pressure maintenance first sweeps expired publications,
then considers opted-in publications in order of their last confirmed sandbox
stop. Never-used images keep their TTL. A hold still protects any live or
uncertain sandbox, including an instance occasionally reading a Nydus blob.
Scheduled rotation uses the TTL policy. Each sweep considers up to 256
publications, with space usage remeasured after physical GC.

### Maintenance driver

Supply a deployment-owned executable at `capacity.driver`. The controller runs
it directly with three arguments, `<action> <slot> <storage-id>`. Bind each slot
to its existing endpoint and independent filesystem or PVC, and verify the
provided storage identity on every action. Use the Registry volume's measured
filesystem capacity. All actions must be safe to retry after a timeout or a
restart.

| Action | Required behavior |
| --- | --- |
| `measure` | Write a JSON object to stdout with `storage_id`, `total_bytes`, `available_bytes` and `writable` (boolean). Verify the mounted volume, reachable Registry and effective write mode. This action may run during another action. |
| `fence` | Drain or stop outstanding writers for this slot, keep the original read endpoint, put the Registry in read-only mode and disable the upload purger. Keep this fence in effect throughout GC, including across driver restarts. Ensure stopped builds cannot resume an upload when the endpoint is writable again. The controller calls this action before GC even if the Registry already reports read-only mode. |
| `gc` | Recheck the identity and write fence. Apply the abandoned-repository plan on stdin when present, then dry-run and run Distribution GC with the same Registry version and configuration. Serialize this work on the volume and report success only after GC completes. |
| `restore` | Verify that GC has stopped, restore the writable Registry and pass a push/read smoke check on the same endpoint before reporting success. |

Run the driver with the permissions scoped to these two Registries. Its
`measure` loss or a failed step keeps the affected slot out of new build
selection. The controller keeps the maintenance job in SQLite and retries it.
When providing the driver for Kubernetes, validate it against the dedicated
namespace and the actual PVC identities before enabling it for that deployment.

After fencing, the controller reconciles each exact planned tag. A tag that
resolves to a digest is recorded as a publication. For plans whose tag is
absent, the `gc` driver receives a JSON object on stdin with an
`abandoned_repositories` array of up to 256 repository paths. It receives empty
stdin when that batch is empty. Scope cleanup to the listed, private
per-build repositories. Keep tag-bearing repositories and report them as
deferred by leaving them out of the receipt.

For the filesystem backend, run
`python3 cleanup_abandoned.py --rootdirectory <rootdirectory> --repository-prefix <slot-prefix> --writers-fenced`
with the received JSON. Use the prefix from the fenced slot's operator
configuration. Ship `registry.py` alongside the helper. Use the
effective filesystem rootdirectory from the fenced Registry configuration,
mounted for the helper at a verified absolute path without nested mounts.
The helper rechecks for current tags and removes the repository metadata and
staged upload files only within the listed paths. Distribution's default GC
then reclaims unreferenced shared blob data. Keep the fence through both steps.
After GC completes, forward the helper's JSON `cleaned_repositories` receipt
to stdout. Send operational output to stderr when returning a receipt. A missing
path counts as already cleaned so the driver can retry after an interruption.
Any unconfirmed paths stay pending for a later fenced maintenance pass.

## Reclaim and rotate

Use the same configuration and database when running operator commands.
`switch`, `seal` and `ready` can be used for manual rotation when the
maintenance process is stopped and all queued maintenance and restores are complete.
`sweep` lists expired and unreferenced manifest candidates. With `auto_delete`
enabled, the service periodically applies those candidates. It verifies the
original tag and manifest graph and records the deletion worklist before
deleting. Interrupted deletions resume that exact worklist.

1. Verify the standby endpoint can publish and serve an owned image, then run
   `switch <standby>`. New builds go to the standby. Already planned
   publications can finish on the previous target.
2. Drain accepted writes on the previous Registry and fence its BuildKit
   writers. Let manifest reclamation run for eligible images before switching
   that Registry to read-only. Disable its upload purger for the maintenance
   window. Then run `seal <old> --writers-fenced` to reconcile interrupted
   publications against the Registry.
3. Run Distribution's GC dry run and then GC against only the fenced storage
   with its exact Registry version and configuration. Keep its read path
   available. Use the default mark-and-sweep options, which retain manifests
   addressable only by digest. Record actual bytes freed and verify retained
   digests before resuming writes. The capacity controller handles the
   scoped cleanup of abandoned pushes during automatic maintenance.
4. Restore the retired Registry's writable configuration. After it passes
   write and read smoke checks, run `ready <old>` to make it eligible for a
   later switch.

For the first cleanup of a legacy storage domain, review its retained-reference
inventory and verify recoverability on a clone. Historic repositories are
outside the automatic manifest policy. The Registry sweep covers its whole
filesystem and requires a no-writer window for that filesystem.
[Distribution 3.1.2 maintenance](https://github.com/distribution/distribution/blob/v3.1.2/docs/content/about/garbage-collection.md)

## Rollback

Set `auto_delete` to false and restart the service. Check for in-flight
maintenance and restore any fenced endpoint after its collector finishes.
Roll new builds back to the previous runner and durable runtime. Keep both
Registry read addresses, snapshot storage, admission routes and SQLite ledger
available to existing temporary sandboxes and checkpoints until the references
drain. Restore the service and database consistently from the same backup
when recovering its state. Deleting a manifest or collecting blobs requires a
storage backup to reverse.
