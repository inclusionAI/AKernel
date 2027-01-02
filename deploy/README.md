# AKernel Deployment

AKernel ships in three deployment modes. Pick the one that matches your target.

| Mode | Target | Directory |
|------|--------|-----------|
| **Standalone** | Single machine (Docker / Pouch, no K8s) | [`standalone/`](./standalone/) |
| **Kubernetes (Helm)** | Existing K8s cluster | [`akernel/`](./akernel/) |
| **Multi-Cloud (Terraform)** | Alibaba Cloud ACK / Huawei Cloud CCE | [`terraform/`](./terraform/) |

For incremental gVisor checkpoints use [local XFS or dual-view JuiceFS](shared-storage/README.md#incremental-runsc-checkpoints).
The default `full` mode also supports AFS, an existing shared claim and
[S3 with local materialization](shared-storage/production.md).

For one deployment serving both native and E2B SDKs with version-independent
application logs, see [the dual SDK/logging profile](docs/dual-sdk-and-application-logs.md).

For private Registries serving Nydus through Dragonfly, install the
[Registry connectivity guard](registry-connectivity/README.md). It maintains
namespace-and-Pod ingress selectors and verifies all configured seeds after Registry
moves or rollouts without changing Registry placement or storage.

## Upgrading custom ADX configurations

Before deploying the pinned ADX version, prepare the following migration for
custom configurations selected by `AKERNEL_ADX_CONFIG` that contain
`local_rootfs_templates`:

1. Remove `local_rootfs_templates` from both the API Server and adxlet role
   configurations. In profile-based YAML, these maps are under
   `service_overrides.apiserver.config` and
   `service_overrides.adxlet.config`.
2. For callers that use Local rootfs, set the API Server's
   `allowed_local_rootfs_dirs` to operator-controlled parent directories.
   Prepare and retain the required rootfs directory or file on every eligible
   worker, or select workers that provide it. Each requested absolute path
   must be a strict descendant of an allowed directory.
3. Replace named-template requests (`rootfs_template`) with
   `rootfs.type=local` and an explicit `rootfs.path`. Supply the required
   image environment and startup parameters through `env` and `process`.
   See the [pinned ADX Local rootfs interface](https://github.com/openJiuwen-ai/agent-dx/blob/482977aa4bfc03d28af809fe2b031afc8b6a58d0/platform/api/http/environment-create.md#caller-prepared-local-rootfs)
   for the request and runtime constraints.

The services reject the removed field at startup; `adxctl validate` or
`adxctl render` alone is insufficient to check this migration.

Retain the qualified complete runsc bundle and original EROFS bytes while
legacy workloads or checkpoints depend on them. Keep the original workers
available until those checkpoints are retired or candidate workers using the
retained artifacts pass restore and post-restore checks of process state and
file contents. Follow the
[runtime rootfs pinning guide](docs/runtime-rootfs-pinning.md) before changing
worker or guest runtime artifacts.

### ADX rc21/rc22 offline upgrade and rollback

ADX rc21 and rc22 have incompatible `InspectNode` protocols. An rc21 adxlet
can interpret an rc22 response as an empty authoritative directory and clean
up a live sandbox. **Do not cross this boundary with a single Helm upgrade,
Terraform apply, or mixed-version rolling rollout.** No incoming traffic is
insufficient: idle or paused sandboxes and periodic reconciliation still matter.

Use a maintenance window for the whole ADX deployment. Stop all public and
cluster-internal producers, scheduled creates/resumes and direct API clients;
retain private operator access for draining. The public Service's
`maintenance` selector only withholds its own traffic, not ClusterIP/direct
clients. Suspend GitOps, Terraform applies, autoscalers and other operators
that could undo the holds below until the transition finishes.

Before stopping any role, enumerate every tenant and every page/state through
the old API. Finish or explicitly delete the deployment's nonterminal
Environments through the normal lifecycle API, including paused Environments;
pause/snapshot alone is not a drain. Wait for pending operations to settle.
On every old worker, check `sbox --address /run/sandboxd/sandboxd.sock list`
inside its `akernel-node` container: there must be no sandbox rows. Reconcile
this with the authoritative tenant inventories; a zero traffic/CPU graph or
one tenant's default Running/Paused list is not proof of a cluster drain.
Stop if inventory, ownership or an operation's outcome is unknown. External
adxlets sharing this Coordinator must also be inventoried and stopped.

Retain restricted-permission backups of the old chart, complete values,
rendered manifest, credentials and durable-state recovery inputs. Preserve
Redis, PVCs, checkpoints and volumes; do not clear them to make an upgrade or
rollback start. Record the namespace UID and all worker identities. Do not run
ADX node-upgrade jobs during this transition. A rollback Coordinator must
accept the retained state before workers are released; rc22 node-upgrade jobs
can introduce metadata that rc21 cannot read.

The commands below use the existing release and its exact chart layout.
Set `KUBECONFIG`, `KUBE_CONTEXT`, `NS`, `RELEASE`, `TARGET_CHART`,
`TARGET_VALUES`, and a private `UPGRADE_DIR` outside tracked files. For an
upgrade, target means the qualified rc22 chart/images; for a rollback, target
means the retained rc21 chart/images/values. Pin **all** role image overrides
(`image`, `coordinator.image`, `node.image`, `adx.ingressApi.image`) to builds
with the same target ADX provenance, plus the matching guest-runtime artifacts.
Changing only `coordinator.image.tag` can leave rc21 workers unchanged forever.
Review the complete rendered target before applying it. Keep the same release,
namespace, credentials and storage identity in every phase.
Use a Helm 3 client for this procedure. Helm 4's default server-side apply
conflicts with the temporary `kubectl patch` field ownership; the preflight
below rejects other major versions before changing any workload.

```bash
set -euo pipefail
: "${KUBECONFIG:?}" "${KUBE_CONTEXT:?}" "${NS:?}" "${RELEASE:?}"
: "${TARGET_CHART:?}" "${TARGET_VALUES:?}" "${UPGRADE_DIR:?}"
case "$(helm version --template '{{.Version}}')" in
  v3.*) ;;
  *) echo "This offline procedure requires Helm 3" >&2; exit 1 ;;
esac
CHART_LAYOUT=core # use umbrella for deploy/akernel; core for its charts/core
NODE_DS=daemonsets.apps/akernel-node
# With core.kruise.enabled=true (umbrella), use instead:
# NODE_DS=daemonsets.apps.kruise.io/akernel-node
K=(kubectl --kubeconfig "$KUBECONFIG" --context "$KUBE_CONTEXT" --namespace "$NS")
umask 077
mkdir -p "$UPGRADE_DIR"
HOLD="hold-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
held_nodes="$("${K[@]}" get nodes -l "akernel.io/adx-upgrade-hold=$HOLD" -o name)" || exit 1
[ -z "$held_nodes" ] || exit 1
"${K[@]}" get namespace "$NS" -o jsonpath='{.metadata.uid}' > "$UPGRADE_DIR/namespace-uid"
helm get values "$RELEASE" --kubeconfig "$KUBECONFIG" --kube-context "$KUBE_CONTEXT" \
  --namespace "$NS" --all > "$UPGRADE_DIR/source-values.yaml"
helm get manifest "$RELEASE" --kubeconfig "$KUBECONFIG" --kube-context "$KUBE_CONTEXT" \
  --namespace "$NS" > "$UPGRADE_DIR/source-manifest.yaml"

wait_zero_pods() {
  local pods attempt
  for attempt in {1..60}; do
    pods="$("${K[@]}" get pods -l "$1" -o name)" || return 1
    if [ -z "$pods" ]; then return 0; fi
    sleep 5
  done
  echo "Pods still exist for $1; leave traffic closed and stop here" >&2
  return 1
}
```

Generate persistent release overlays. The unique hold label must remain absent
from every Kubernetes Node throughout the maintenance window. These overlays
preserve ordinary placement selectors and keep the hold in Helm's desired
manifest, so applying the staged release cannot recreate old workers.

```bash
python3 - "$UPGRADE_DIR" "$HOLD" "$CHART_LAYOUT" <<'PY'
import copy
import json
from pathlib import Path
import sys

directory, hold, layout = sys.argv[1:]
if layout not in ("core", "umbrella"):
    raise SystemExit("CHART_LAYOUT must be core or umbrella")
selector = {"akernel.io/adx-upgrade-hold": hold}
closed = {"adx": {"ingressApi": {"replicas": 0, "publicService": {"maintenance": True}}}}
workers_held = copy.deepcopy(closed)
workers_held["node"] = {"nodeSelector": selector}
all_held = copy.deepcopy(workers_held)
all_held["adx"]["coordinator"] = {"nodeSelector": selector}
probe = {"adx": {"ingressApi": {"publicService": {"maintenance": True}}}}
for name, values in (("all-held", all_held), ("workers-held", workers_held), ("probe", probe)):
    if layout == "umbrella":
        values = {"core": values}
    (Path(directory) / (name + ".json")).write_text(json.dumps(values) + "\n")
patch = {"spec": {"template": {"spec": {"nodeSelector": selector}}}}
(Path(directory) / "worker-hold-patch.json").write_text(json.dumps(patch) + "\n")
PY
```

1. **Stop the old workers before changing the Coordinator.** After the drain,
   patch the exact native/Kruise DaemonSet, not only its current Pods. Wait for
   all node Pods, including Terminating Pods, to disappear. Never force-delete
   a Pod whose old process may still run. Verify external workers are stopped
   as well. Then stop the old API and Coordinator and verify zero role Pods.

   ```bash
   "${K[@]}" patch "$NODE_DS" --type=merge --patch-file "$UPGRADE_DIR/worker-hold-patch.json"
   wait_zero_pods app=node
   "${K[@]}" scale deployment/akernel-adx-ingress-api --replicas=0
   wait_zero_pods app=akernel-adx-ingress-api
   "${K[@]}" scale deployment/akernel-adx-coordinator --replicas=0
   wait_zero_pods app=akernel-adx-coordinator
   ```

2. **Stage the complete target with both roles held.** Use `--reset-values`
   with the complete target values and the last overlay shown below; do not
   use `--reuse-values`, `--atomic`, automatic rollback or a concurrent
   Terraform apply. Omit `--wait` in this phase: the held Coordinator is
   intentionally unschedulable. Check that zero workers remain and the
   Coordinator template contains the hold before proceeding.

   ```bash
   helm upgrade "$RELEASE" "$TARGET_CHART" --kubeconfig "$KUBECONFIG" \
     --kube-context "$KUBE_CONTEXT" --namespace "$NS" --reset-values \
     -f "$TARGET_VALUES" -f "$UPGRADE_DIR/all-held.json"
   wait_zero_pods app=node
   "${K[@]}" get deployment/akernel-adx-coordinator -o yaml
   ```

3. **Start the target Coordinator while workers stay held.** Recheck that
   the hold label matches no Node. Apply `workers-held.json` last, then wait
   for the Coordinator and verify its running image ID and ADX build identity
   against the target receipt. The default chart does not enable `/readyz`,
   and its TCP probe alone does not prove recovered authority. Run the local
   metrics gate below in the current Coordinator Pod: in both pinned versions,
   this endpoint serves only after authoritative recovery and primary promotion.
   Require a positive, unchanged epoch and advancing, fresh lease renewals.
   Keep workers held if recovery, renewal or state-format validation fails.

   ```bash
   held_nodes="$("${K[@]}" get nodes -l "akernel.io/adx-upgrade-hold=$HOLD" -o name)" || exit 1
   [ -z "$held_nodes" ] || exit 1
   helm upgrade "$RELEASE" "$TARGET_CHART" --kubeconfig "$KUBECONFIG" \
     --kube-context "$KUBE_CONTEXT" --namespace "$NS" --reset-values \
     -f "$TARGET_VALUES" -f "$UPGRADE_DIR/workers-held.json" --wait --timeout 10m
   "${K[@]}" rollout status deployment/akernel-adx-coordinator --timeout=5m
   wait_zero_pods app=node
   ```

   ```bash
   "${K[@]}" exec -i deployment/akernel-adx-coordinator -c coordinator -- python3 - <<'PY'
   import time
   import urllib.request

   def lease_sample(text, now_ms):
       values = dict(line.split() for line in text.splitlines()
                     if line.startswith(("adx_coordinator_lease_epoch ",
                                         "adx_coordinator_lease_renewed_at_milliseconds ")))
       epoch = int(values["adx_coordinator_lease_epoch"])
       renewed = int(values["adx_coordinator_lease_renewed_at_milliseconds"])
       if epoch <= 0 or not 0 <= now_ms - renewed < 10_000:
           raise ValueError("Coordinator lease is not current")
       return epoch, renewed

   previous = None
   for attempt in range(60):
       try:
           with urllib.request.urlopen("http://127.0.0.1:19090/metrics", timeout=5) as response:
               current = lease_sample(response.read().decode(), int(time.time() * 1000))
           if previous and current[0] == previous[0] and current[1] > previous[1]:
               print("Recovered Coordinator is serving and renewing its primary lease")
               break
           previous = current
       except (OSError, KeyError, ValueError):
           previous = None
       time.sleep(2)
   else:
       raise SystemExit("Coordinator gate failed; keep workers held and traffic closed")
   PY
   ```

   Also inspect the current process's logs for recovery/storage errors. If the
   Coordinator container or supervised process restarts, repeat the gate in the
   new process before releasing workers; do not trust an earlier log marker.

4. **Start matching workers and privately verify reconciliation.** Apply the
   target with `probe.json` last. This removes the scheduling holds, restores
   the target API replicas and keeps the public Service in maintenance.
   Public and internal producers must still be stopped. Verify every worker's
   running image ID/build provenance, successful registration and complete
   reconciliation, fresh heartbeats and schedulable capacity. Pod Ready alone
   is insufficient. For native and Kruise DaemonSets, require observed generation
   to reach the current generation and desired/updated/ready/available counts
   to equal the planned, positive worker count; zero workers is not success.
   Through private operator access, run a disposable SDK
   create/exec/delete check and verify the sandbox is gone before reopening.

   ```bash
   helm upgrade "$RELEASE" "$TARGET_CHART" --kubeconfig "$KUBECONFIG" \
     --kube-context "$KUBE_CONTEXT" --namespace "$NS" --reset-values \
     -f "$TARGET_VALUES" -f "$UPGRADE_DIR/probe.json" --wait --timeout 10m
   "${K[@]}" get "$NODE_DS" -o yaml
   "${K[@]}" wait --for=condition=Ready pods -l app=node --timeout=10m
   "${K[@]}" rollout status deployment/akernel-adx-ingress-api --timeout=5m
   ```

5. **Reopen only after the checks pass.** Apply the same qualified target
   chart and complete values without temporary overlays, then restore the
   site's traffic gate/producers and resume the paused controllers. For a
   Terraform-owned release, first make its desired chart, image pins and
   values match the verified target; review its plan before resuming applies.

Any failure leaves traffic closed. Reapply the worker hold and verify zero
workers before changing the Coordinator again. **Do not use `helm rollback`
or an automatic Terraform rollback across this boundary:** an old revision
has no hold overlay. To roll back, repeat the same drain/stop/staged procedure
with the retained old chart and complete old values as the target. Retain the
hold until that Coordinator has accepted the durable state and is healthy.
Do not delete unknown Redis fields or substitute an empty store to bypass a
failed rollback. The procedure prevents mixed peers by stopping workers; it
does not add rc21/rc22 wire compatibility.

## Memory-pressure admission

Bundled standalone and Helm execution nodes disable ADX pressure admission by
default. When memory sampling is enabled, memory use at or above 90% closes
admission for new Environments; it reopens at or below 80%. Existing
Environments continue running. The sample uses whole-node memory from
`/proc/meminfo`, derived from `MemTotal` and `MemAvailable`. With memory-only
sampling, errors release the pressure gate. Capacity and maintenance
admission still apply.

Helm passes `adx.node.pressure` directly to adxlet using ADX field names. The
umbrella chart uses the `core.` prefix. Its defaults are:

```yaml
adx:
  node:
    pressure:
      memory_enabled: false
      disk_enabled: false
```

Set `memory_enabled: true` to enable memory sampling. To tune hysteresis, add
`thresholds.memory_high_percent` and `thresholds.memory_low_percent` to the map;
the low threshold must be smaller than the high threshold. Standalone uses the
same defaults in `builder/config/adx-standalone.yaml`. Custom configurations
selected by `AKERNEL_ADX_CONFIG` can set
`service_overrides.adxlet.config.pressure`; PVM, tracing and shared-checkpoint
preparation preserve that policy.

## Disk-pressure admission

Disk sampling defaults to off. To monitor the existing data directory in
the core chart, use the following values (under `core` for the umbrella chart).

```yaml
adx:
  node:
    pressure:
      memory_enabled: false
      disk_enabled: true
      disk_paths: [/home/akernel]
```

Standalone accepts the same pressure map under
`service_overrides.adxlet.config.pressure`. Keep `resource_source.disk_path`
for capacity reporting. Helm continues to use sandboxd for capacity.
Replace any legacy `pressure.disk_path` when setting `pressure.disk_paths`.

Use unique absolute paths visible to adxlet. With a list, admission waits
for the first complete sample. By default any disk at 90% usage closes
new admission. Read errors alone preserve the current state. Reopening
requires a complete sample with all enabled resources at or below 80%.
Set `require_distinct_mounts: true` only for mount points on distinct
filesystems. A missing or duplicate mount keeps admission closed in this mode.

## Coordinator memory reclamation

Terraform defaults to reclaiming allocator free pages every 60 seconds.
Helm and standalone YAML default to disabled (`0`). Use matching, verified ADX
platform/Execd archives supporting this setting before enabling reclamation.
Lifecycle cleanup fixes need no separate switch or SDK changes.

Set `adx.coordinator.memory.reclaimIntervalSeconds` in the core chart (prefix
`core.` for the umbrella chart), or `coordinator_reclaim_interval_seconds` in
either cloud Terraform module. Both accept integer seconds from 0 to 86400;
`0` disables periodic reclamation. Numeric strings are parsed as decimal,
including leading zeros. Reused Helm values without the memory map or interval
leave reclamation disabled. Guided configuration accepts
`make config COORDINATOR_RECLAIM_INTERVAL_SECONDS=0`. Site values in
`core_values_override_files` take precedence. Only Coordinator is affected.
For standalone use, see [the startup override](standalone/README.md#coordinator-memory-reclamation).
Remove any `adx.configChecksumMigration.coordinator` pin for the planned rollout.

Allocator selection is an ADX build feature: GNU system-allocator builds use
`malloc_trim(0)`; `coordinator-jemalloc` builds purge arenas. Reclamation releases
already-free pages; it does not delete instances, change tombstones or free
live objects. The **AKernel Control Plane** diagnostics show Coordinator RSS, encoded
history size and reclamation attempts and completions. Missing samples stay blank. Existing
Collector summary export (`monitoring.prometheusEndpoint`) carries these metrics;
`environmentDetails` is unnecessary. Check allocator identity, reclaim interval
and failure counters after upgrading, then compare memory under load and after
cleanup. A successful purge alone does not prove lifecycle retention is fixed.

## Aggregate sandbox memory budget

The direct Helm chart enables the cgroup v2 aggregate sandbox memory policy by
default for the ordinary KVM backend profile:

```toml
[plugin.resource.memory_limit]
enabled = true
total_reserve = "16GiB"
```

Effective node memory is the minimum of host `MemTotal` and visible finite
ancestor cgroup limits. Sandboxd subtracts the reserve, rounds the result down
to a page boundary and preserves any existing stricter `/akernel/memory.max`.
The sandboxd resource socket is clipped to that effective parent ceiling,
without subtracting the reserve a second time. Helm and cloud Adxlet configs
consume that socket. For example, effective memory of 64 GiB and this reserve
produce a candidate of 48 GiB; an existing 40 GiB cap remains 40 GiB.

Standalone keeps the policy disabled by default, with `total_reserve="16GiB"`
available for explicit configuration. Its bundled ADX profile retains the
`auto` resource source, including PVM, trace and shared-storage variants.
`auto` does not guarantee public scheduling capacity follows the sandbox parent
ceiling. Before enabling the policy, operators must configure a compatible ADX
`resource_source` and qualify memory capacity against the parent budget,
allocation and release after sandbox create/delete, and schedulable CPU. This
also applies to custom ADX configurations. The disabled default does not repair
or qualify resource-source behavior; CPU discovery is unchanged by this policy.

Enabling the policy requires cgroup v2 and effective memory greater than the
reserve, with enough remaining capacity for the requested sandboxes.
Docker/OrbStack VM limits and visible ancestor limits participate in this
calculation. Use a matching node image built with the pinned sandboxd's
`total_reserve` support. On a smaller node, explicitly choose a smaller positive
`total_reserve` or keep `enabled=false` in the sandboxd TOML before starting.
Standalone reads its source config template; Helm uses
`node.config.sandboxd.config` (`core.node.config.sandboxd.config` in the umbrella
chart). Cloud profiles expose the enabled flag and reserve described below,
alongside their existing complete-config override. Values use integer bytes or
`B`, `KiB`, `MiB`, `GiB`, `TiB`; `16G`, percentages and `auto` are not accepted.
Verify schedulable CPU from the selected resource provider as well as memory
before rollout, including when using Helm's sandboxd source.

The PVM profile keeps this policy disabled by default because enabled parent
enforcement has not been qualified on its matching host. Selecting PVM overrides
the TOML `enabled` value through standalone
`AKERNEL_PVM_MEMORY_LIMIT_ENABLED=false` or Helm
`node.config.sandboxd.pvmMemoryLimitEnabled=false` (`core.` prefix in the umbrella
chart). Explicitly set that switch to `true` and choose a suitable positive
`total_reserve` in the source TOML or complete Helm config to opt in for host
qualification. Both switches accept only `true` or `false` and affect only PVM.
PVM CI retains the disabled policy and does not claim parent-limit coverage.

Both cloud Terraform profiles keep the policy disabled by default. Their
`sandbox_memory_limit_enabled` input is an explicit opt-in, with
`sandbox_memory_total_reserve="16GiB"`. Guided profiles expose the same inputs:

```bash
make config SANDBOX_MEMORY_LIMIT_ENABLED=true SANDBOX_MEMORY_TOTAL_RESERVE=16GiB
```

Select and qualify a cgroup v2 node image before enabling it: the current standard Aliyun
`node_pool_image_type="AliyunLinux3"` default uses cgroup v1, and Huawei's
selected node image also needs cgroup-mode verification. These options do not
change the node operating system or migrate existing nodes to cgroup v2.

This reserve is deployment policy, not a measured component budget or a
guarantee against host OOM. Distill-fs retains its independent 64 GiB limit and
is not automatically deducted. Control components, other Pods and host kernel
memory remain outside the sandbox parent; their limits, reclaim behavior and
peak demand need separate consideration. In particular, kernel memory excluded
by a host's `cgroup.memory=nokmem` setting is not covered by the parent limit.

For existing nodes, adding a finite cap to an unlimited parent or lowering a
cap requires an empty sandbox subtree and residual usage below the new limit.
An equal or stricter existing cap can be reused with live sandboxes; a larger
candidate never automatically raises it. Review the rollout before upgrading:
ConfigMap checksums trigger Pod replacement, and the current chart permits
200 unavailable nodes. Use a canary or a separately constrained rollout after
draining, rather than enabling the policy across live nodes together. Custom
TOML containing the removed reserve fields must be migrated even when the
policy is disabled. See the pinned sandboxd
[memory-limit guide](../src/sandboxd/doc/node-memory-limit.md) for migration and
the complete startup contract.

## Guided deployment

The image installs the complete gVisor bundle pinned by sandboxd's runtime manifest: runsc, the containerd shim, and adjacent `gvisor-bin/` helpers. Its SHA-512 verifies the archive, not a standalone runsc binary. Keep these executables together when building custom images; replacing only runsc can leave mismatched checkpoint/restore helpers.

For a fresh cloud deployment, prefer the repository-level Makefile. It keeps
local deployment state under `.akernel/<env>/`, builds the all-in-one image,
plans/applies Terraform, creates the HTTPS and API key Secret, and reads the
bootstrap administrator API key for SDK access.

```bash
make check
make config VENDOR=aliyun
make build
make push
make plan
make deploy
make print-env
make e2e
```

The SDK uses the `adx-environment` dependency declared in
[`sdk/python/pyproject.toml`](../sdk/python/pyproject.toml) and `/api/environment/v1`.
The public `akernel_sdk.Sandbox` API retains its existing names. Source
installs resolve the declared dependency from PyPI.
See [image build downloads](../builder/README.md#environment-api-source-builds)
for platform and Execd archive pins, source validation and download overrides.

When advancing ADX, update the URL, checksum and `ADX_VERSION` in both
Dockerfiles together. Keep the platform and Execd archives from the same
release and verify their checksums before building.

The Collector archive URL and SHA-256 are also pinned in `builder/node.Dockerfile`.
Upstream's `v0.120.0` archive contains the Collector Contrib `0.120.1` binary;
the download tag and archive name use `0.120.0`, not the binary's version.
The all-in-one build defaults to `linux/amd64`. For native ARM64, see
[build inputs](../builder/README.md#default-execd-and-envd-runtime).
[Local kind builds](./kind/README.md#local-development) select the architecture
and matching ADX packages automatically.

Source builds can package Kata and Firecracker. The published image omits
both. For VM pools, use a matching image and explicitly register the handlers
with `node.config.sandboxd.enableKata` or `node.config.sandboxd.enableFirecracker`.
For standalone, set `AKERNEL_ENABLE_KATA=true` or `AKERNEL_ENABLE_FIRECRACKER=true`
at launch. Keep existing VM pools opted in during upgrades until drained.
A configured but unavailable handler blocks reboot inventory checks.

Both KVM handlers require `/dev/kvm` to be available to the node container. Nodes without a usable KVM device remain ready for runsc workloads
and do not advertise either VM runtime. If no eligible node advertises a
requested runtime, `Sandbox(runtime="kata")` or
`Sandbox(runtime="firecracker")` fails scheduling with a no-resource error.

The bundled Firecracker VMM and guest kernel are selected by sandboxd's shared
runtime manifest, and its guest-agent initrd is built from that same sandboxd
revision. AKernel also builds pinned virtiofsd 1.14.0 with its release lockfile
and packages it for optional virtio-fs profiles. Standalone and Helm default to EROFS roots with virtio-fs disabled. Compatible profiles can enable OCI/Nydus directory roots, using the image manager's directory directly without EROFS conversion, and explicitly read-only or writable host directory binds. Host backing files remain caller-owned and must be retained for local checkpoint/restore. The sandbox's writable layer remains a private ext4 image; OCI image mounts are unsupported. EROFS roots and mounts remain supported. Set `AKERNEL_ENABLE_FIRECRACKER=false` while building to exclude the VMM, kernel, virtiofsd, and initrd.

The default writable disk policy is buffered `Async` with `Writeback`. Hosts
must provide usable `io_uring`; use an explicit `Sync` policy without it.
Direct I/O profiles (`AsyncDirect` or `SyncDirect`) additionally require
filesystem alignment queries through `statx(STATX_DIOALIGN)`.
There is no automatic policy fallback. Configure the engine under
`[plugin.runtime.firecracker]` in the standalone config or Helm's
`node.config.sandboxd.config`. Keep `writable_cache_type="Writeback"`.

Drain sandboxes before replacing the Firecracker stack. Checkpoints record
VMM, kernel, initrd, and, when used, virtiofsd digests; mismatched stacks are
rejected on restore. Changing the writable I/O default does not convert the
engine saved in an existing checkpoint. For the full contract, see the
[sandbox runtime comparison](https://github.com/inclusionAI/sandboxd/blob/main/doc/runtime.md).

By default, `make build` packages runc and runc-shim. Set
`AKERNEL_ENABLE_RUNC=false` to omit them. Runtime registration remains opt-in
because runc uses the host kernel. Guided cloud profiles set both packaging
and registration via `make config ENABLE_RUNC=true`. Direct Helm users
enable runc with `node.config.sandboxd.enableRunc=true` on an image that
includes both binaries.

PVM-backed Firecracker is an experimental opt-in node profile. It uses paired OOT `kvm.ko`/`kvm-pvm.ko` modules on the existing distribution host kernel and a separately validated PVM guest bundle, and advertises `firecracker-pvm`. Host/L1 VMX/SVM is unnecessary; the other CPU/boot prerequisites still apply. Standalone selects `AKERNEL_FIRECRACKER_BACKEND=pvm`; Helm selects `node.config.sandboxd.firecrackerBackend=pvm`. The default remains hardware KVM. See [PVM node setup, validation, and restore boundaries](./pvm-runtime.md) before preparing a dedicated pool.

The iptables sandbox NAT backend remains the default. Terraform deployments
can set `sandboxd_nat_backend = "bpfnat"` to use sandboxd's experimental
embedded TC eBPF backend on nodes without iptables NAT or conntrack modules.
The node must support TC eBPF and bpffs. bpfnat does not manage host firewall
policy, so custom host-network deployments must allow forwarding to and from
the sandbox bridge when their `FORWARD` policy is `DROP`.

Grafana uses a 15-second Prometheus datasource interval to match business
sampling; Collector rate queries override it to 30 seconds. The 200-point target
is approximate because Grafana rounds query steps to standard durations. Rate
windows cover the actual step so wide views preserve bursts between samples.

### Runc worker preparation and recovery

With `node.config.sandboxd.enableRunc=true`
(`core.node.config.sandboxd.enableRunc=true` in the umbrella chart), Helm runs
`prepare-runc-filesystems` before starting the node services.
The host kernel must support OverlayFS and EROFS, either built in or through
modules. Already registered filesystems in `/proc/filesystems` need no module
loading or module files. The host's `/lib` must resolve to a directory;
Kubelet resolves the host path on usrmerged systems. It is mounted read-only at
`/host/lib` in the init container, so absent `/lib/modules` does not prevent the
already-registered path. Otherwise the host must supply a self-contained
`/lib/modules/$(uname -r)` tree with matching modules and dependency metadata.
The init uses `modprobe -d /host`; external absolute `.ko` symlinks are not
relocated into this mount. The selected node image must provide `/bin/sh`,
`grep`, `uname`, and a compatible `modprobe` (the bundled image includes kmod).
Host policy must permit its privileged root process to load modules,
including any module-signing or lockdown requirements. A privileged Pod cannot
provide missing kernel support or override the host's module-loading policy.

Preparation fails closed if loading fails or either filesystem remains
unregistered. Kubernetes retries the init container; the Pod can remain in
`Init:Error` or `Init:CrashLoopBackOff`. A volume setup failure instead appears
in Pod events before the command starts. The entire AKernel node Pod is blocked,
including other runtimes configured in it. A Kubernetes `Ready` node therefore
does not establish usable AKernel capacity. A fresh worker blocked here has not
started adxlet to register its resources; an existing worker's retained ADX
record must not be mistaken for a live, schedulable worker.

Qualify each host image/kernel, node image, and node-pool provisioning profile
on an idle dedicated deployment before admitting workloads. All probe modes
require the complete visible running/paused sandbox inventory to be empty.
Negative mode also requires an empty resource view, including no retained node
records; it cannot be run against a deployment with other registered workers:

1. Record the candidate and base commits, deployed init/node `imageID` values,
   component release identities and SDK version. Retain the host kernel,
   filesystem registration/module availability, Pod UID, observation timestamps,
   and SHA-256 of the actual rendered init script. Exercise preparation twice,
   including a filesystem not yet registered when safe on that disposable
   worker. Real loading must use the selected image's shell, grep, uname, kmod
   and libraries; substituting host kmod does not qualify those image tools.
   An already-registered host validates only the skip path.
2. Use the configured SDK credentials with the maintained probe below. Keep
   fresh evidence files outside Git. `inventory` records the complete resource
   view, including nodes filtered out by `ak resources`; match the target's
   `NodeInfo.id`, status, capacity and allocatable resources. `positive` targets
   that worker for a real runc command/private write and deletes its sandbox:

   ```bash
   python deploy/tests/kubernetes/runc_filesystems.py \
     --mode inventory --node-id "$NODE_ID" --schedule-timeout 8 \
     --output "$EVIDENCE/inventory.json"
   python deploy/tests/kubernetes/runc_filesystems.py \
     --mode positive --node-id "$NODE_ID" --schedule-timeout 8 \
     --output "$EVIDENCE/positive.json"
   ```

3. On the disposable worker, qualify unavailable modules or denied loading while
   a required filesystem is unregistered. Record Pod events, init status/logs,
   and the fault source: synthetic injection or a real host/module-policy
   failure. While the worker is blocked, require a target-specific rejection:

   ```bash
   python deploy/tests/kubernetes/runc_filesystems.py \
     --mode negative --node-id "$NODE_ID" --schedule-timeout 8 \
     --output "$EVIDENCE/negative.json"
   ```

   Only a structured scheduling rejection during sandbox construction is an
   expected negative result. Communication, command or deletion failures must
   fail the probe; they do not prove unavailable capacity. Record the resource
   view as well as the create outcome rather than inferring capacity from Pod
   status alone.
4. Restore the supported profile and repeat `positive` with a fresh output path.
   Record the recovery action and all fixture/sandbox cleanup results. Keep
   Kind fault-injection/capacity-recovery evidence separate from real first
   module-loading evidence, with untested boundaries explicit. Shell fixtures
   do not replace worker qualification. Normal Pod replacement does not qualify
   hard host-loss detection or recovery.

For detection, compare the expected workers with initialized node Pods and
usable ADX resources within the operator's provisioning deadline. Monitor
DaemonSet unavailable Pods and persistent init failures through the cluster's
monitoring, or inspect them directly (use the selected namespace and Pod):

```bash
kubectl -n akernel-system get pods -l app=node -o wide
kubectl -n akernel-system describe pod <node-pod>
kubectl -n akernel-system logs <node-pod> -c prepare-runc-filesystems
```

Add `--previous` to retrieve a prior init attempt. The node's own Collector
cannot report while its main container has not started.

This chart does not install automatic node replacement for init failures.
Document the selected node pool/autoscaler's actual health signal and timeout:
a scheduled Pod failing initialization is not an unschedulable Pod waiting for
CPU or memory, and generic autoscaling or Kubernetes `NodeReady` checks do not
establish recovery for this condition. The fallback is operator detection and
repair of the host modules, permissions or selected image, followed by a retry
and the acceptance probe above; replace an incompatible worker with a qualified
host profile if repair is unsuitable. Drain existing sandboxes before replacing
an existing worker. Repeatedly replacing workers from the same incompatible
profile does not fix the prerequisite.

### Node service CPU scheduling

Helm nodes run sandboxd, the ADX node process, and the Collector in the shared
`system.slice`. Configure their aggregate CPU controls with
`node.config.resourceControl` (`core.node.config.resourceControl` in the
umbrella chart):

```yaml
node:
  config:
    resourceControl:
      cpuQuota: "800%"
      cpuWeight: 1000
```

The direct Helm chart and both cloud Terraform profiles use these CPU defaults.
On cgroup v2, `cpuWeight` sets the group's relative CPU share against sibling
groups, including the `/akernel` sandbox group. Valid weights are 1 through
10000; higher values favor the group during contention. Idle CPU remains
available to other groups. `cpuQuota: "800%"` caps the system services together
at eight CPUs. Weight remains subject to this quota and any ancestor limits;
it does not reserve cores or guarantee a response time. These settings do not
change Pod CPU requests or Kubernetes Node Allocatable.

Both cloud Terraform profiles set the shared `system.slice` memory limit to
`4G` through `node.config.resourceControl.memoryLimit`.

Changing these values updates the node ConfigMap checksum and triggers a node
Pod rollout. Drain existing sandboxes before applying the change. The systemd
drop-in is mounted through `subPath`, so existing containers do not pick up a
ConfigMap-only edit. Run these read-only checks in the replacement node
container; use its actual CPU controller mount and systemd group path:

```bash
systemd --version
systemctl show system.slice -p ControlGroup -p CPUWeight -p CPUQuotaPerSecUSec
cpu_group="$(systemctl show system.slice --property=ControlGroup --value)"
test -n "$cpu_group"
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
  cat "/sys/fs/cgroup${cpu_group}/cpu.weight"
  cat "/sys/fs/cgroup${cpu_group}/cpu.max"
else
  cpu_mount="$(findmnt -rn -t cgroup -o TARGET,OPTIONS |
    awk '$2 ~ /(^|,)cpu(,|$)/ { print $1; exit }')"
  test -n "$cpu_mount"
  cat "${cpu_mount}${cpu_group}/cpu.shares"
  cat "${cpu_mount}${cpu_group}/cpu.cfs_quota_us"
  cat "${cpu_mount}${cpu_group}/cpu.cfs_period_us"
fi
```

With the defaults, cgroup v2 reports weight `1000` and a quota/period ratio
of `8` (normally `800000 100000`). The default AliyunLinux3 host profile uses
cgroup v1. The Ubuntu 24.04 node image's systemd 255
[translates CPUWeight to CPU shares](https://github.com/systemd/systemd/blob/v255/src/core/cgroup.c#L1255-L1261),
so weight `1000` becomes `cpu.shares=10240`; the quota/period ratio is also `8`.
Read the kernel files to confirm the applied values, including when using a
custom node image. Check the CPU group path and weight of the sandbox peer
group as well, and inspect ancestor quotas if service throttling persists.

### Per-service resource limits on Helm workers

During cold starts, sandboxd can fill its cgroup with file cache while
extracting image layers. On cgroup v2, setting its `MemoryHigh` below the
shared budget lets the kernel start reclaiming that cache before the whole
slice comes under pressure. A higher CPU weight gives the ADX node service
more CPU time relative to sandboxd when they compete.

The following opt-in values target workers with enough headroom for both
services and the Collector. Nest `node` under `core` in the umbrella chart.

```yaml
node:
  config:
    resourceControl:
      serviceLimits:
        enabled: true
        sandboxd:
          cpuQuota: "500%"
          cpuWeight: 100
          memoryHighMiB: 4096
          memoryMaxMiB: 5120
        adxlet:
          cpuQuota: "200%"
          cpuWeight: 500
          memoryHighMiB: 512
          memoryMaxMiB: 1024
```

The chart mounts read-only systemd drop-ins for `sandboxd.service` and
`adx.service` (the node supervisor, including adxlet). The limits apply to
each unit's process tree. They leave `system.slice`, Pod resources and
sandbox quotas unchanged. The feature defaults to disabled.

**Size the limits against the existing parent first.** The cloud profiles'
`4G` parent can reach its cap before the example sandboxd threshold takes
effect. Choose lower child limits for smaller budgets and verify the
daemon's working set fits. Ancestor limits still apply and child caps do
not reserve memory. The soft threshold requires cgroup v2.

After the node rollout, check the effective settings and compare the
services' `memory.events.local` and `memory.stat` counters during cold starts.

```bash
systemctl show sandboxd.service adx.service -p ControlGroup -p CPUQuotaPerSecUSec \
  -p CPUWeight -p MemoryHigh -p MemoryMax
```

### systemd container identity

Helm stops node ADX services with `systemctl stop adx.service` and control
services with `adxctl stop`; control Collectors receive SIGTERM. Pod termination
grace is 150s for nodes, 120s for Coordinator and 210s for Ingress/API.

For Coordinator restart, worker outage and Node Pod deletion regression, run
`deploy/tests/kubernetes/node_lifecycle.py --help` with the ADX SDK installed.
Run this opt-in fault test only on an **idle dedicated cluster**. For shared
checkpoint storage, pass `--shared-storage-path` with the configured container
mount path; omit it for local checkpoint storage.

For native unknown-Restore qualification, use Python 3.12+ to run
`deploy/tests/native_restore/run.py --help`. Supply an empty dedicated Sandboxd
with the pinned runtime bundle and identical checkpoint paths on the test host.
The fixture exercises production ADX Controllers with an in-process authority.

The all-in-one image, Helm node template, and standalone launcher set
`container=oci` so PID 1 systemd recognizes the container and does not remount
shared host filesystems read-only during shutdown. Preserve this variable in
custom launchers. Applying the fix requires replacing the node Pod or
standalone container; it does not repair an already read-only filesystem.

### Runtime control stream

Helm and the bundled standalone config enable the Execd-to-adxlet control
stream. Application checkpoint requests notify adxlet immediately and enter the
Environment's serialized lifecycle queue, without waiting for periodic monitoring.
Both ADX and the runtime rootfs must contain the matching control-stream release.

Helm and standalone advertise the sandbox bridge gateway (default
`10.88.0.1:19003`). Helm uses `adx.runtimeControl.port` and advertises the node
Pod IP when `adx.bridgeOnly=false`. Allow sandboxes to reach this endpoint.
Lifecycle events require the control stream.

Drain existing executions before upgrading Coordinator and adxlet together.
Pin all role images to the same ADX build, including any worker image override.
A reused tag with `IfNotPresent` can leave a cached worker image in use.
Helm keeps `runtime_control.key_file` so older workers can parse the node
configuration during the transition. Current adxlet ignores this field and
stores a digest of each execution's control token in its runtime record.

During startup recovery, Coordinator marks legacy Running records without a
token digest as Failed and initially keeps their reservations. For ordinary
terminal failures, adxlet can release local capacity once it has retired
routes and managed egress, even if runtime removal times out. Coordinator
releases its reservation when it accepts that update. The old workload may
still consume resources while cleanup retries. Pending recovery and protected
resources such as exclusive devices or managed volumes require confirmed
runtime shutdown before release.

With two or more Ingress replicas, rolling updates replace one old replica at
a time and keep the others available. This also allows updates when pod
anti-affinity already occupies every eligible node. A single replica retains
surge-first updates.

The default standalone and Helm OCI specifications mount a private 64 MiB tmpfs
at `/dev/shm` with mode `1777`, `nosuid`, `nodev` and `noexec`. Non-root processes,
including PostgreSQL, can create POSIX shared-memory objects there. This mount
belongs to the sandbox and follows its checkpoint/restore; it is not the node's
shared-memory directory. Custom OCI specifications own their mount options.
Drain existing sandboxes and snapshots before replacing their OCI mount layout.

### Selective HTTP egress

Standalone and Helm enable selective HTTP egress by default. Only sandboxes
created with `access` rules register selectors. Other sandboxes keep their
ordinary network path and any configured network policy.

Drain the node and check the kernel requirements below before upgrading.
To disable the Relay and sandboxd selectors together, set
`AKERNEL_ENABLE_EGRESS=false` in standalone or `adx.egress.enabled=false`
in the core chart (`core.adx.egress.enabled=false` in the umbrella chart).
Terraform accepts the core chart setting through `core_values_override_files`.
With the feature disabled on all workers, requests with `access` fail.

Both runsc and explicitly enabled runc support `iptables` and TC eBPF
(`bpfnat`). Choose the backend with `AKERNEL_NAT_BACKEND` or `nat_backend`
under `[plugin.network]` in the Helm sandboxd config. Keep
`enable_network_acl=true`. Use matching ADX and sandboxd versions on each worker.

Wait for the requested runtime in the accepting node's `ADX_INLINE_ACCESS`
label on the ADX resources API. For example, `v1:runc,runsc` supports both,
while legacy `v1` covers runsc alone. Ordinary creation can succeed before
the listener and policy replay are ready. Access creation requires an
administrator key and a stateful network policy when supplying an ACL.

In addition to the ACL prerequisites below, provide nftables with IPv4 TPROXY,
policy routing, and iproute2 with `ss --inet-sockopt`. Reserve mark bits 24–26,
table 31901 and priorities 10901–10902. The iptables backend requires
br_netfilter for ACLs and TC flower, skbedit and mirred to send selected
traffic to the bridge master. Neither backend requires NFT_BRIDGE_META.
Use a dedicated node network namespace. Keep Relay TCP 19004 private.
Standalone trusts the exact Runtime Control address `10.88.0.1:19003`.

Helm binds Runtime Control and Relay to the sandbox bridge by default
(`adx.bridgeOnly=true`, or `core.adx.bridgeOnly=true` in the umbrella chart).
This requires network ACLs and IPv4 nftables even when egress is disabled.
To retain wildcard listeners and advertise the Pod IPv4, explicitly set
`adx.bridgeOnly=false` or `core.adx.bridgeOnly=false` before upgrading.
Drain the node before changing modes or the network range. Use a matching node image with
bridge-aware sandboxd and Relay. The gateway is the host address in
`[plugin.network].ip_range`. The node waits up to 60 seconds for sandbox0
and the input guard before starting ADX. Execd connects to that gateway
on the configured Runtime Control port even with egress disabled. Only
registered sources on the bridge reach Runtime Control and still require
authentication. Relay accepts transparent delivery on the gateway when
enabled. Direct connections to its gateway port are dropped. Other services
continue to use the Pod address.

The control guard stays active during a sandboxd restart. For an in-place
downgrade that keeps the node network namespace, drain the node and stop ADX
first. Run the bridge-aware sandboxd once with `bridge_control_port = 0`
before switching to an older image. With Helm, set `adx.bridgeOnly=false`
on the matching image before the downgrade.

Use [AKernel SDK inline access](../sdk/python/README.md#selective-http-egress)
with the ADX Environment dependency pinned by the SDK. Reinstall with
dependencies when upgrading to pick up tunnel recovery and command wait fixes.

Only use non-secret header values. This feature covers IPv4 HTTP/1.1.
The guest must query managed DNS. A matching learned address and port route
through Relay, which checks Host, method and path. Unrelated ports and new
connections after DNS expiry follow the underlying ACL. To restrict outbound
traffic, use an explicit deny-by-default policy with matching domain and port
permissions. See the [ADX example](../src/agent-dx/platform/sdk/environment/python/examples/access_quickstart.py).

### Network ACLs

The bundled standalone, Helm, and Terraform sandboxd configurations enable
per-sandbox network ACLs. Runsc, Kata, and Firecracker require the host `tun`
module and a usable `/dev/net/tun` for their pooled TAP endpoints. A sandbox
created without a policy remains on the unrestricted fast path. The default
`iptables` backend additionally requires the `iptables`, `ip6tables`, and
`ipset` userspace commands; IPv4/IPv6 filter-table, `br_netfilter`,
`xt_physdev`, conntrack and conntrack-netlink, connmark/CONNMARK, and
timeout-capable `hash:ip` ipset support; and both bridge netfilter sysctls for
iptables and ip6tables set to `1`. Sandboxd probes the IPv6 physdev rule and
the required ipset type when it initializes this backend. The optional `bpfnat`
backend instead requires Linux 5.17 or newer for `bpf_loop`, eBPF
`SCHED_CLS`, TC `clsact`,
supported hash and array maps, a writable bpffs at `/sys/fs/bpf` (or
permission to mount one), and permission to load BPF programs and manage TC
filters. Both backends require TCP and UDP port 53 on the sandbox bridge to be
free and at least one usable upstream nameserver. AKernel's privileged node
container prepares the selected backend's namespace-local settings. Host
provisioning must load the required kernel modules before the node pod starts;
the Terraform node bootstrap does this automatically.

Drain all sandboxes from a node before enabling ACLs or upgrading an existing
deployment to a release that enables them. Sandboxd deliberately refuses to
start ACL support when its store contains pre-ACL sandboxes, preventing a
silent fail-open migration. Start new sandboxes only after the upgraded
sandboxd is healthy.

Sandboxd selects the ACL implementation matching the configured `iptables` or
`bpfnat` NAT backend. DNS policies manage each sandbox's `/etc/resolv.conf`; a
caller mount that owns that path is rejected while ACL support is enabled.
Schema v2 domain traffic rules also use the managed DNS proxy to install
TTL-bound address grants, even when no separate DNS policy is supplied.

`make config` is interactive by default. It writes:

- `.akernel/default/config.env`
- `.akernel/default/terraform.tfvars`
- `.akernel/default/grafana-admin-password`
- `.akernel/default/kubeconfig` after `make deploy`
- `.akernel/default/terraform.tfstate` after `make plan` / `make deploy`
- `.akernel/default/terraform.tfplan` after `make plan`
- `.akernel/default/token` and `.akernel/default/sdk.env` after `make print-env`

These files are intentionally ignored by Git because they can contain local
deployment state and secrets.

`VENDOR` selects the cloud vendor and defaults to `aliyun`. The guided flow
supports `aliyun` for ACK and `huaweicloud` for CCE. Both vendors store their
generated configuration, Terraform state, deployment secrets, and kubeconfig
under the same `.akernel/<env>/` layout. Cloud access credentials remain in the
process environment. Future AWS and GCP providers should follow this same
public entrypoint and local-state contract.

If `.akernel/default/` already exists, `make config` asks before overwriting
the generated config files. The ADX identity Secret is created during
`make deploy`; an existing Secret is retained so certificates and the
administrator API key remain stable across updates.

For agent or CI usage, provide values as Make variables and set
`NON_INTERACTIVE=1`. This is also the recommended path when you want to reuse an
already-pushed all-in-one image and skip `make build` / `make push`. Query the
target account first and set `REGION`, `ZONE_IDS`, and `VSWITCH_CIDRS`; the zone
and CIDR list lengths must match.

```bash
ENV_NAME=agent-e2e
make config \
  ENV="${ENV_NAME}" \
  VENDOR=aliyun \
  NON_INTERACTIVE=1 \
  REGION="${REGION}" \
  ZONE_IDS="${ZONE_IDS}" \
  VSWITCH_CIDRS="${VSWITCH_CIDRS}" \
  IMAGE_REPOSITORY=akerneldev/all-in-one \
  IMAGE_TAG=latest

make plan ENV="${ENV_NAME}"
# After reviewing the plan and approving the cloud changes:
make deploy ENV="${ENV_NAME}"
```

Inspect an existing profile before reusing its name. Use `FORCE=1` only after
explicitly approving replacement of its generated configuration.

Dragonfly is optional and disabled by default. Enable it in either interactive
configuration or non-interactive configuration with:

```bash
make config INSTALL_DRAGONFLY=true
```

The generated Terraform profile installs the pinned Dragonfly chart in lightweight
mode. Seed Clients discover Schedulers through the headless Service. There is
no Manager, database or per-worker Client DaemonSet. The profile configures
`sandboxd` to use the seed-client HTTP proxy for registry-backed OCI
and Nydus downloads and as the optional object-storage proxy. The Aliyun module
creates dedicated seed and server node pools by default, so review their size
and disk settings in `.akernel/<env>/terraform.tfvars` before applying the
plan.

Use the pinned chart and its default images for lightweight discovery.
Scheduler and Seed Client images must support running without Manager.
Use Scheduler v2.5.1 or later and Seed Client v1.5.0 or later. Verify
this requirement separately for private tags without a recognizable
release version.

Each Seed and Scheduler needs a separate node within its pool. Both modules use the
configured pool labels to exclude those nodes from AKernel worker placement.

Set `cpu_limit = ""` in either
component's resource settings to allow bursting beyond the CPU request.
`dragonfly_seed_tuning` controls the request rate per endpoint and the
prefetch bandwidth per seed. Supply a positive integer with a B, KB, MB,
GB, KiB, MiB or GiB suffix and a minimum rate of 10 bytes per second.
See the [optional high-throughput ACK example](terraform/aliyun/dragonfly-high-throughput.tfvars.example).

Run `make deploy-dragonfly-test` with Terraform, Helm and PyYAML to verify both
cloud profiles. For offline runs, set `DRAGONFLY_CHART` to a local copy of the
pinned chart archive. The test checks its SHA-256 in either mode.

For multiple deployments, pass an explicit local profile name:

```bash
make config ENV=staging
make plan ENV=staging
make deploy ENV=staging
```

Read the deployed bootstrap administrator API key after `make deploy`:

```bash
make token
make print-env
```

`make token` reads `admin-key` from the `akernel-adx-tls` Secret through the
Terraform kubeconfig. `make print-env` writes mode-0600 `token` and `sdk.env`
files under the selected `.akernel/<env>/` directory and prints the SDK
exports. Treat both commands' output as secret material.

## 1. Standalone

From the repository root, `make standalone` builds the current source and starts a single-node runsc instance on Linux with native AMD64/ARM64 Docker or Apple Silicon Mac with OrbStack. Use `make standalone-status` and `make standalone-stop` for the same local profile. The direct image launcher remains available for Docker or Pouch. See the [standalone guide](./standalone/README.md) for prerequisites, SDK setup, optional runtimes, and profile management.

## 2. Kubernetes (Helm)

For a disposable local cluster, see the [kind guide](./kind/README.md).
Use `make kind-build && make kind-update` to test server changes on the
same cluster, or `make kind-test` for SDK-only changes.

For operator-owned sandbox HostPath sources, use [node-local directory preparation](docs/node-local-directories.md) and its supported values overlay.

The umbrella chart in [`akernel/`](./akernel/) deploys AKernel's control
service, persistent state store, one worker Pod per eligible node, and the
public ingress. They use the same AKernel all-in-one image.

The default chart runs ADX Ingress and API Server in one
`akernel-adx-ingress-api` Pod, with 2 CPU requested and an 8 CPU limit.
Override `core.adx.ingressApi.resources` for your node shape and workload.
Measure capacity with the [Create benchmark](../sdk/python/benchmarks/create_throughput/README.md).
For larger installations, use the opt-in [production control-plane capacity
profile](docs/control-plane-capacity.md), including placement, SSD selection,
capacity qualification and existing-PVC migration requirements.

The `monitor` subchart remains optional and contains Prometheus, Grafana, Loki,
and Tempo. Kubernetes nodes must support privileged Pods and the runtime
requirements described earlier in this guide. Managed Redis requires a default
StorageClass or an explicit `core.adx.redis.persistence.storageClassName`.

### Grafana dashboards

The monitor chart provisions eight dashboards. Start with **AKernel Schedule**
for capacity, then choose a dashboard based on the question you need to answer.
[Dashboard filenames](akernel/charts/monitor/dashboards) follow the dashboard
titles. Grafana URLs use the stable UIDs below so existing links keep working.

| Dashboard | What to check | UID |
| --- | --- | --- |
| AKernel Schedule | Running sandboxes and reservations on schedulable nodes | `adx-schedule` |
| AKernel Node Resources | Worker CPU, memory, filesystem, conntrack and BPF map pressure | `akernel-node-resources` |
| AKernel Sandbox Job Resources | Peak and per-sandbox resources for a job | `akernel-sandbox-job-resources` |
| AKernel Sandbox Detail | State, placement, CPU and memory for one exact sandbox ID | `sandbox-metrics` |
| AKernel Sandbox Lifecycle | Creation outcomes, latency, queueing and recovery | `adx-sandbox-lifecycle` |
| AKernel Control Plane | Scrape status, process resources, PVCs and Coordinator diagnostics | `akernel-control-plane-pods` |
| AKernel Data Plane | Ingress response headers, HTTP errors, Relay streams and traffic | `adx-data-plane` |
| Dragonfly Cluster | Peer and origin traffic, download latency and scheduler load | `dragonfly-cluster` |

Use matching `core.monitoring.clusterName` and `monitor.prometheusServer.config.clusterName`
values. Select one cluster and environment for ADX metrics. Node Resources uses
the worker environment and host labels. PVC and Dragonfly metrics use their own
namespace filters on the local datasource. Enable
`monitor.prometheusServer.config.dragonflyMetrics.enabled` for Dragonfly
metrics. Missing samples and ratios with no observations are left blank.

On Node Resources, check **Conntrack entries** and **Conntrack utilization**
per worker, especially with the default iptables backend. The dashed guides
mark 70%, 85% and 95%. Compare the count with `nf_conntrack_count` in the
worker network namespace. The host namespace can have a different count.
Missing samples leave gaps. Utilization requires a positive limit.

On Linux 6.8, configure `net.netfilter.nf_conntrack_max` on the host after
loading `nf_conntrack`. For externally managed workers, persist the setting
in the host sysctl configuration and verify the effective value after reboot.
Preserve higher operator settings. Size the limit against peak usage and
available kernel memory. The limit applies separately to each network
namespace. Sandboxd only reads it.

Compare BPF map utilization by host before interpreting
eviction and failure rates. A capacity failure counts a failed kernel write
even if sandboxd recovers on retry. The panels require a bpfnat worker with
sandboxd node-resource reporting and BPF map metrics. Older workers and
iptables workers leave these panels blank.

For Sandbox Detail, enable `monitor.environmentDetails.enabled`. Match the
detail namespace and environment to the workload. Select a cluster, environment
and time range covering the run, then search **Sandbox ID** for one SDK ID.
A deleted sandbox can have historical samples even when the inventory is empty.

For Job Resources, set both umbrella chart values below. When installing the
charts separately, omit the `core.` and `monitor.` prefixes.

```yaml
core:
  adx:
    coordinator:
      metrics:
        exportEnvironmentLabels: true
monitor:
  environmentDetails:
    enabled: true
```

Both settings default to off. Enabling the detail scrape alone does not export
labels. The Coordinator exports **all eligible scheduling labels** as
`label_<key>` on its private `/metrics/environments` endpoint. Review access
to inventory and Prometheus first. Avoid sensitive or frequently changing
labels, which can expose data or increase series cardinality. The bundled
Coordinator accepts ASCII letters, digits and underscores in keys, limits
values to 128 bytes and defaults to a 512-byte encoded budget per environment.
Check `adx_environment_labels_dropped` if a label is missing.

To verify, create a sandbox with `Sandbox.create(labels={"job_id": "demo"})`
without setting a name. Keep it running for at least two detail scrapes.
Check for its ID in `adx_environment_info{label_job_id="demo",state="Running"}`
and select **demo** under **Job ID** in Grafana. Choose a time range covering
the run. Creation panels use Loki and cover only IDs observed in inventory.
The CPU panel shows usage in cores. The bundled detail scrape provides a
memory limit but no per-sandbox CPU limit.

**Before upgrading**, export any custom edits to provisioned dashboards.
Grafana removes files retired by the chart. Replace links to `adx-environments`
with `sandbox-metrics` and links to `adx-process-resources` with
`akernel-control-plane-pods`. Use Explore for Loki logs and Tempo traces.
The standalone Environment Logs and Scaling Operations pages are retired.
The former `grafanaServer.dashboards.scalingOperations` setting has no effect.
Export Scaling Operations to a separate, user-managed UID before upgrading if
you still need the controller-specific view. Collection and retention do not change.

Use the Prometheus datasource's POST method when it sits behind a proxy with
a URL length limit. The bundled datasource uses POST by default.

Adxlet reads scheduling capacity and accelerator inventory from sandboxd's
`/resource` endpoint over `/var/run/resource.sock`. The core chart and both
cloud deployment profiles enable sandboxd's Kubernetes resource provider;
keep its socket path aligned with adxlet's `resource_source.socket`.

### Create the HTTPS and API key Secret

Create the public HTTPS certificate and API key before installing the chart. The helper is
idempotent and leaves an existing Secret unchanged:

```bash
./deploy/scripts/ensure-adx-secret.sh \
  --namespace akernel \
  --name akernel-adx-tls
```

The Secret contains only `public.pem`, `public.key`, and `admin-key`. Internal
RPC and worker forwarding use network mode without component certificates;
keep these listeners within the deployment network. Node sessions, capsule
ownership, tenant permissions and user API keys are still checked.

### Read and rotate the administrator key

Terraform-managed deployments use `make token ENV=<env>` or
`make print-env ENV=<env>`. Each call reads the current Secret. For a directly
installed Helm chart, retrieve it with:

```bash
export AKERNEL_TOKEN="$(kubectl -n akernel get secret akernel-adx-tls -o jsonpath='{.data.admin-key}' | base64 -d)"
```

Generate a replacement without changing the public HTTPS certificate, then
restart the Coordinator Deployment so it reads the mounted `key_file` again:

```bash
python3 -c 'import json,secrets; print(json.dumps({"stringData":{"admin-key":secrets.token_hex(32)}}))' \
  | kubectl -n akernel patch secret akernel-adx-tls --type merge --patch-file /dev/stdin
kubectl -n akernel rollout restart deployment/akernel-adx-coordinator
kubectl -n akernel rollout status deployment/akernel-adx-coordinator
```

Read the new key again using the command above (or `make token`) and update SDK
processes. The updated ADX Coordinator atomically replaces its administrator key set
and persistently revokes removed keys. Tenant keys are preserved. Old keys
cannot be reused, even after restart. Existing ingress caches remain bounded by
the configured authentication TTL (10 seconds here); in-flight requests and
established streams are not canceled by rotation. Keep Redis data during rotation.
Use an ADX release with administrator reconciliation. Before production rotation,
qualify the procedure on an isolated deployment using the selected image: verify
new-key access, old-key rejection after the cache TTL and Coordinator restart,
and continued tenant-key access. Record that deployment's validation results.

### Install with managed Redis

Managed mode is the default. It creates one Redis StatefulSet with AOF enabled,
`appendfsync=everysec`, and a persistent volume. Helm generates an independent
64-character Redis password in `akernel-adx-redis-auth` and reuses it on upgrades
through a live Secret lookup. Use `helm install/upgrade` against the cluster;
offline `helm template` cannot recover an existing password. Coordinator, Ingress/API Server,
and node Pods receive the password through Secret references. Redis requires
authentication for Pod connections. An ingress NetworkPolicy also limits port 6379 to the
Coordinator, Ingress/API Server, and node Pods in the same namespace when the CNI enforces
NetworkPolicy. Redis is exposed only by a ClusterIP Service. Coordinator and Ingress/API Server
have independent readiness/liveness checks and independent `adxctl` supervisors.
The supervisors retry failed child processes without a restart budget, with
`restart_delay_ms: 1000` between attempts. The deployment YAML does not use the
removed `restart_limit` setting.
Their generated configuration and logs are container-local under
`/home/akernel/adx/run/<role>` and reset on Pod replacement; the authoritative cluster
state remains in Redis. Node supervisor state and logs use
`/home/akernel/adx/run/node` on the configured home disk.

The node Pod mounts a dedicated `emptyDir` at `/opt/adx/relay`. Adxlet stores
`upgrade-control.json` beside the Relay socket. A release survives process and
container restarts in that Pod. A replacement Pod starts with an empty directory
even when it reuses the same home disk. Finish any active node upgrade before
switching layouts. Rolling back to the previous chart can expose an old
`upgrade-control.json` on the home disk again.

During an upgrade from the retired all-in-one control layout, the node init
container removes only the obsolete
`/home/akernel/adx/run/control` subtree and root-level numeric
`/home/akernel/adx/run/config-<pid>` directories. Checkpoints, the degradation
journal, and the new `run/node` subtree are preserved.
A minimal values file is:

```yaml
core:
  image:
    repository: registry.example.com/akernel/all-in-one
    tag: "<release-tag>"
  adx:
    tls:
      existingSecret: akernel-adx-tls
    redis:
      persistence:
        storageClassName: fast-rwo
        size: 20Gi
```

Render first, then install:

```bash
helm dependency build ./akernel
helm template akernel ./akernel \
  --namespace akernel \
  -f my-values.yaml > /tmp/akernel-rendered.yaml

helm upgrade --install akernel ./akernel \
  --namespace akernel --create-namespace \
  -f my-values.yaml
```

### Resource oversubscription

Oversubscription is disabled by default. The API Server preserves caller-supplied
requests and limits while disabled. To enable it with the umbrella chart:

```yaml
core:
  adx:
    oversubscription:
      enabled: true
      cpu: 4
      memory: 2
      disk: 1
```

For the core chart, omit `core`. Ratios default to 1 and must be finite numbers
at least 1. When enabled, new sandboxes reserve `ceil(limit / ratio)`. A missing
or zero limit uses the request. An enabled ratio of 1 still derives the request
from the limit. Existing sandboxes and resumes keep their saved resources.

The first chart upgrade rolls the API Server to mount the policy ConfigMap.
Pair it with an image that supports `oversubscription_file`. Remove any
`adx.configChecksumMigration.ingress-api` pin for that rollout, and upgrade
Coordinator before changing live ratios. Rolling back to an older image also
requires its matching chart configuration. The chart keeps the existing
`ingress-api.yaml` ConfigMap entry for replacement Pods from the old ReplicaSet
if the first upgrade is interrupted. New Pods mount `ingress-api-file.yaml`.

After that rollout, apply ratio or enablement changes with the usual Helm
upgrade. Only `akernel-adx-oversubscription` changes. Kubelets may project the
update at different times. On each API Server replica, check
`adx_apiserver_oversubscription_enabled` and `adx_apiserver_oversubscription_ratio`
to confirm the active policy. An increase in
`adx_apiserver_oversubscription_reload_total{outcome="error"}` indicates a failed
reload.

Running API Servers retain their last valid policy after an invalid update.
New and restarted API Servers require a readable, valid policy file at startup.
Correct the ConfigMap before restarting or scaling out.

Both Terraform providers accept the same opt-in in `terraform.tfvars`:

```hcl
adx_oversubscription = { enabled = true, cpu = 4, memory = 2, disk = 1 }
```

For fixed startup ratios, see [standalone oversubscription](standalone/README.md#resource-oversubscription).

### Install with external Redis

Store the complete Redis URL in a Kubernetes Secret. This keeps credentials out
of the rendered ConfigMap:

```bash
read -r -s -p "Redis URL: " ADX_REDIS_URL
printf '%s' "${ADX_REDIS_URL}" | kubectl -n akernel create secret generic akernel-adx-redis \
  --from-file=redis-url=/dev/stdin
unset ADX_REDIS_URL
```

Select external mode in the values file:

```yaml
core:
  adx:
    redis:
      mode: external
      external:
        existingSecret: akernel-adx-redis
        urlKey: redis-url
```

External mode omits the bundled Redis Service, StatefulSet, PVC, authentication
Secret and NetworkPolicy. The URL
must use the `redis://` scheme accepted by the current ADX release.

### Sandbox placement policy

The existing placement setting remains `spread` (default) or `binpack`:

```yaml
core:
  coordinator:
    schedulePlacementPolicy: spread
```

The API Server sends new sandbox requests to the Coordinator for placement
(`create_mode: central`). This lets the Coordinator compare eligible nodes
before accepting a request. In earlier charts, a successful `local_first`
claim bypassed that comparison. Changing the placement policy affects only
future requests.

Both policies prefer nodes in the selected shard that already run a sandbox
for the same tenant with the exact same custom rootfs image reference.
Default, local-path and S3 root filesystems receive no image preference.
Resource constraints and explicit user preferences still take precedence.
With `spread`, requests for the same image may land on fewer nodes.

The Coordinator enables this preference by default. Helm omits the field
when enabled so older Coordinators can still read the configuration.
To disable it after upgrading the Coordinator, set
`core.adx.coordinator.imageAffinity=false` (omit `core.` for the core chart).
Disabling image affinity keeps central scheduling in effect.

### Staged ADX upgrade from RC25 and rollback

Upgrade the Coordinator first and roll it back last. An RC25 Coordinator
omits the capture details from its reply to a newer adxlet. Sandbox creation
can succeed while pause and snapshot creation fail with HTTP 409, even
with an empty cleanup queue.

To upgrade only the Coordinator binary from RC25, keep the compatible chart
from the running release and leave `core.node.image` and
`core.adx.ingressApi.image` pinned. Ingress/API inherits
`core.coordinator.image` unless explicitly overridden. Check the rendered
images and digests for all three roles before rollout.

Upgrade to the file-backed oversubscription chart together with a compatible
Ingress/API image. This changes the configuration checksum and rolls the
Deployment. When moving from `local_first`, monitor create latency and
Coordinator load as traffic shifts to central scheduling.

For runsc bind mounts, a new request needs a worker matching the Execd
digest selected by the API Server. If no worker matches, the scheduler
rejects all candidates with `runtime_fit`.

Before replacing node images or rolling them back, verify that paused
sandboxes can recover with the original Execd and rootfs. Local checkpoints
default to no Execd history. Keeping the previous binary on disk alone
does not enable recovery across a digest change.

To roll back to RC25, keep the newer Coordinator running until step 5.

1. Quiesce traffic and stop new captures, including workload checkpoints,
   pause requests and snapshots. Wait for in-flight captures and all
   pending checkpoint cleanup batches to finish. A successful sandbox
   deletion can still leave background cleanup pending. In the Coordinator's
   Redis database, check that `HEXISTS adx:{akernel}:control:v1 header`
   returns 1 and `HLEN adx:{akernel}:control:v1:checkpoint-cleanups`
   returns 0. Replace `akernel` with the ADX namespace, keeping the braces.
2. Check for shared snapshots with `deferred_reclamation=true`. RC25 cannot
   read those records. Keep the compatible Coordinator and storage available
   until their references are released and the records are reclaimed.
3. Roll back any upgraded workers and Ingress/API, keeping Execd digests
   aligned. Restore the compatible chart configuration when rolling back
   Ingress/API to RC25. Verify that no newer adxlet is serving. Recheck captures and
   cleanup batches and wait for both to drain before continuing.
4. Reset `core.adx.coordinator.imageAffinity=true` explicitly, including
   with `--reuse-values`. Verify that the rendered `coordinator.yaml` omits
   `image_affinity`. RC25's `adxctl validate` accepts the field, but the
   Coordinator fails to start if it is present.
5. Roll back the Coordinator. Verify create, pause, resume and snapshot
   creation before reopening traffic.

### Public ADX entrypoint

Expose the embedded ADX Ingress directly through its public Service:

```yaml
core:
  adx:
    ingressApi:
      publicService:
        enabled: true
        type: LoadBalancer
        controlPort: 443
        dataPort: 80
        annotations: {}
```

`akernel-adx-public` selects the Ingress/API Server Pods. The Service forwards
HTTPS control/API/PTY traffic from 443 to 8443 and HTTP sandbox-port traffic
from 80 to 8080. ADX terminates TLS using `public.pem` and `public.key` in
`core.adx.tls.existingSecret`; its bootstrap API key remains in the same Secret.
Supply a certificate matching the public hostname when client verification is enabled.

For the default ports, configure the SDK address and API key, or run
`make print-env`. The generated environment clears any previous gateway override:

```bash
kubectl -n akernel get service akernel-adx-public
export AKERNEL_SERVER_ADDRESS=<adx-load-balancer-address>
unset AKERNEL_GATEWAY_ADDRESS
export AKERNEL_TOKEN="$(kubectl -n akernel get secret akernel-adx-tls \
  -o jsonpath='{.data.admin-key}' | base64 -d)"
```

Custom external ports use the same configuration fields. For control 9443 and
data 9080, set `AKERNEL_SERVER_ADDRESS=<address>:9443` and
`AKERNEL_GATEWAY_ADDRESS=http://<address>:9080`; `make print-env` discovers both
ports from the Service. Disabling `publicService.enabled` leaves the internal
8443/8080 Service available for private access or port forwarding.

For existing deployments, replace retired ingress options in profile tfvars
with the `adx_*` options in the provider examples, inspect the plan, and verify
the new public Service address before updating SDK clients. Helm removes
retired ingress resources during upgrade; load-balancer addresses may change.
Cloud deployment and resource deletion require an approved plan.

### Verify the deployment

```bash
kubectl -n akernel rollout status statefulset/akernel-adx-redis  # managed mode
kubectl -n akernel rollout status deployment/akernel-adx-coordinator
kubectl -n akernel rollout status deployment/akernel-adx-ingress-api
kubectl -n akernel rollout status daemonset/akernel-node
kubectl -n akernel get pods -o wide
kubectl -n akernel logs deployment/akernel-adx-coordinator --tail=200
kubectl -n akernel logs deployment/akernel-adx-ingress-api --tail=200
kubectl -n akernel exec deployment/akernel-adx-coordinator -- \
  tail -n 200 /home/akernel/adx/run/coordinator/logs/coordinator.log
kubectl -n akernel exec deployment/akernel-adx-ingress-api -- \
  tail -n 200 /home/akernel/adx/run/ingress-api/logs/apiserver.log
```

There must be one ready `akernel-node` Pod for every eligible Kubernetes node.
The Coordinator and Ingress/API Server Deployments become ready independently. In external
Redis mode, verify that Redis is reachable from both deployments and every node
Pod before diagnosing ADX discovery. `kubectl logs` shows the `adxctl`
supervisor stream; component output is stored under each role's
`state_dir/logs`. The node-local Collector reads
`/home/akernel/adx/run/node/logs/*.log` when log export is configured.

## 3. Multi-Cloud (Terraform)

Provision a cluster and deploy AKernel in one flow on Alibaba Cloud (ACK) or
Huawei Cloud (CCE):

```bash
cd terraform/aliyun        # or terraform/huaweicloud

cp terraform.tfvars.example terraform.tfvars
vi terraform.tfvars        # set region, node pool, image repositories, etc.

terraform init
terraform plan
terraform apply
```

Per-vendor details are in
[`terraform/aliyun/README.md`](./terraform/aliyun/README.md) and
[`terraform/huaweicloud/README.md`](./terraform/huaweicloud/README.md).

The Alibaba Cloud Terraform defaults follow the recommended public layout:
separate ADX Coordinator and Ingress/API Server Deployments, one Adxlet DaemonSet,
managed Redis, the ADX public Service on 443/80, and Grafana exposed
through its own LoadBalancer when `install_monitor=true`. Set
`install_dragonfly=true` to install the pinned official Dragonfly chart and
inject its seed-client proxy into the node runtime configuration.

Terraform-managed Alibaba Cloud nodes also receive a dedicated 300 GiB XFS
disk mounted at `/home/akernel` by default. sandboxd consumes that native
filesystem directly for writable layers and local checkpoints, without a
loop-backed filestore. See the Aliyun guide for capacity, opt-out, and node
replacement details.

Only the AKernel all-in-one image is pushed to the registry selected by
`make config`. Managed Redis, Grafana, Prometheus, Loki, Tempo, and
BusyBox use pinned public images by default. Set the per-component image
overrides when a private cluster requires mirrored third-party images.

## Directory Layout

```
deploy/
├── standalone/     # single-machine deployment
├── akernel/        # Helm umbrella chart (core + monitor subcharts)
├── terraform/      # multi-cloud provisioning (aliyun, huaweicloud, shared)
└── scripts/        # deployment and image helper scripts
```

### distill-fs release dependency

The all-in-one image downloads the static Linux/amd64 distill-fs release pinned in `builder/distill-fs-versions.env`. It does not compile `src/distill-fs`; that checkout is optional source reference. `make versions` reports the release tag and archive SHA-256. The AKernel installer at `builder/scripts/install-distill-fs.sh` checks the archive, package provenance, CLI version, and static ELF linkage, and retains licenses and provenance in `/usr/local/share/distill-fs`.

Publish and verify the distill-fs release before updating the AKernel version, URL, and checksum pin together. Missing or invalid pins stop `make build` before either image is built. There is no source-build fallback.

Validate installation against a downloaded candidate or release with `python3 builder/scripts/test-install-distill-fs.py /path/to/distill-fs-vX.Y.Z-linux-amd64.tar.gz` on Linux/amd64 with curl, jq, and binutils. This checks normal installation and rejects missing/invalid pins, corrupted archives, version/architecture mismatch, binary hash mismatch, and dynamically linked executables.

## Shared ChunkDB capacity

The node image uses distill-fs with a configurable shared ChunkDB capacity. The Linux default remains 100 GiB when omitted. Set `AKERNEL_CHUNK_DB_SIZE=64GiB` for standalone, `core.node.config.sandboxd.chunkDbSize=64GiB` in the umbrella Helm chart (`node.config.sandboxd.chunkDbSize` in the core chart), or `chunk_db_size = "64GiB"` in either cloud Terraform module. Guided profiles accept `make config CHUNK_DB_SIZE=64GiB`; this records the value in the generated Terraform configuration. Use a node image built with the matching sandboxd and distill-fs pins before enabling this option.

Whole bytes and integer `B`, `KiB`, `MiB`, `GiB`, or `TiB` values are supported. Sandboxd validates the minimum of 1 MiB, addressability, and host page alignment and supplies the same capacity to mounts, stats, GC, and recovered daemons. This is the LMDB map limit, not a memory reservation, a whole-cache disk quota, or a sandbox `storage_mb` limit.

Resizing an existing cache is unsupported. Same-Pod service restarts retain it; a replacement Pod with a changed hostname clears the image-manager root and creates a new cache with the configured capacity. Drain workloads before replacement. Standalone deployments must stop all users and select a fresh image-manager cache directory when changing capacity. Custom sandboxd configuration templates must retain the `# AKERNEL_CHUNK_DB_SIZE` marker when using the standalone or Helm override.

Internal network mode requires an ADX package containing the optional internal
transport implementation. Validate control and sandbox traffic with the selected
package before deploying these templates.
