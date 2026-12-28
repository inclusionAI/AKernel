# Huawei Cloud Deployment (CCE + Helm)

This Terraform module creates a Huawei Cloud CCE cluster and installs the
AKernel core and optional monitor charts. It follows the same deployment
contract as the Aliyun module: one all-in-one AKernel image, an Agent DX
identity Secret, managed Redis, a direct ADX public Service, optional public
Grafana, and local state under `.akernel/<env>/`.

New default node pools select a flavor with 16 vCPU / 64Gi, matching the
Terraform control-component request budgets with room for system overhead.
An explicit `node_flavor_id` still takes precedence. See
[component sizing and resource override compatibility](../../docs/control-plane-capacity.md#terraform-component-sizing).

## Existing node pools

Default, extra, Dragonfly Server and Dragonfly Seed pools retain their
creation-time `flavor_id`. Changes to automatic selection filters,
`node_flavor_id` or per-pool flavor inputs apply when creating a pool.
Terraform ignores flavor changes for existing pools. The default pool also
retains its existing `postinstall` policy.

Before upgrading an existing guided profile, read each pool's current flavor
from its Terraform state. Pin the default pool with `node_flavor_id` and pin
extra or Dragonfly pools with their per-pool `flavor_id` values in the profile's
`terraform.tfvars`. Keep state backups outside the repository
with restricted permissions. Retain existing component resource budgets through
`core_values_override_files` while the current nodes lack capacity for the new
requests.

Provision a separate, explicitly approved pool with enough allocatable CPU and
memory for the target control Pods, collectors and system overhead. Wait for its
nodes to become Ready, then configure the existing role placement settings and
storage-compatible locations before increasing the component budgets. Preserve
the old pool until workload migration and application checks complete.
Give the new pool an explicit qualified flavor when the profile's global
selection remains pinned to an older pool.

Inspect `terraform plan` against the existing state before each phase. The
original pools must retain their flavors and have no planned replacement
or deletion. New pools and node removal remain explicit infrastructure actions.
Enabling the provider's `enable_force_new` option does not perform this migration.
The regression plan uses synthetic prior state and performs no refresh or apply.

## Resource oversubscription

Oversubscription is disabled by default. Add
`adx_oversubscription = { enabled = true, cpu = 4, memory = 2, disk = 1 }`
to `terraform.tfvars` to derive scheduling requests from runtime limits.
Ratios must be finite numbers at least 1; omitted ratios default to 1.
See [resource oversubscription](../../README.md#resource-oversubscription)
for request/limit semantics and snapshot behavior.

## Aggregate sandbox memory budget

The cloud profile leaves the parent memory policy disabled by default and
retains its existing OS selection. Before opting in, qualify cgroup v2 on the
actual CCE node image and inside the AKernel container, then size the reserve
for that profile. The OS name alone does not establish the cgroup mode, and
the module does not convert existing nodes to cgroup v2.

Set `sandbox_memory_limit_enabled=true` and
`sandbox_memory_total_reserve="16GiB"` in `terraform.tfvars`, or pass
`SANDBOX_MEMORY_LIMIT_ENABLED=true SANDBOX_MEMORY_TOTAL_RESERVE=16GiB` to
`make config`. Effective memory, including finite ancestors, must exceed the
reserve and leave room for sandbox requests. Smaller nodes require an explicit
smaller positive reserve. These settings also apply when reusing a cluster;
complete TOML overrides remain responsible for their own memory policy.

Adding or lowering a parent cap requires drained sandboxes. The reserve is
deployment policy rather than a host-OOM guarantee; distill-fs has an independent
limit. See [the memory budget and upgrade contract](../../README.md#aggregate-sandbox-memory-budget)
before enabling the policy on existing nodes.

## Pod PID budget

[CCE documents `pod-pids-limit=-1` by default](https://support.huaweicloud.com/intl/en-us/usermanual-cce/cce_10_0652.html),
so no ACK-specific override is applied. For customized pools, verify actual
Pod and ancestor PID limits and adjust via CCE node pool configuration if
needed. The per-sandbox limit remains 4096.

The default AKernel node pool additionally persists `kernel.pid_max=4194304`,
raises `kernel.threads-max` to at least `4194304`, and removes implicit systemd
limits on containerd/Docker scopes. Extra and Dragonfly pools are unchanged.
Existing CCE pools ignore `postinstall` updates: migrate existing hosts and
future-node initialization separately after review, and restart kubelet if
its node-wide PID capacity is stale. Verify all Pod ancestor limits; a high
kernel ceiling alone does not remove a smaller container or Pod limit.

## Prerequisites

- Terraform 1.5 or later
- Docker, Helm, kubectl, and Python 3
- Huawei Cloud permissions for VPC, CCE, ECS, ELB, EIP, and NAT resources
- An AKernel all-in-one image pushed to a registry reachable by CCE nodes

Export Huawei Cloud credentials before planning or deploying:

```bash
export HW_ACCESS_KEY="<your-access-key-id>"
export HW_SECRET_KEY="<your-secret-access-key>"
export HW_REGION_NAME="cn-north-4"
```

## Guided deployment

Run the repository-level workflow from the AKernel root:

```bash
make config VENDOR=huaweicloud
make plan VENDOR=huaweicloud
make deploy VENDOR=huaweicloud
make token VENDOR=huaweicloud
make print-env VENDOR=huaweicloud
```

The generated profile contains Terraform variables, state, kubeconfig, and the
Grafana administrator password under `.akernel/default/`. After deployment,
`make print-env` stores mode-0600 SDK credential files there. Use `ENV=<name>`
for an independent deployment profile.

For non-interactive agent usage, provide all values explicitly:

```bash
make config \
  VENDOR=huaweicloud \
  NON_INTERACTIVE=1 \
  FORCE=1 \
  REGION=cn-north-4 \
  AVAILABILITY_ZONE=cn-north-4a \
  NODE_POOL_KEY_NAME=<your-ecs-key-pair> \
  IMAGE_REPOSITORY=swr.cn-north-4.myhuaweicloud.com/akernel/all-in-one \
  IMAGE_TAG=<existing-image-tag>
```

Set `NODE_POOL_LOGIN_PASSWORD` instead of `NODE_POOL_KEY_NAME` when password
login is required. The two settings are mutually exclusive.

## Network model

The generated profile enables the public CCE API endpoint and node-subnet SNAT
so Terraform can reach the cluster and worker nodes can pull public images.
ADX is exposed directly through a public ELB with two ports:

- HTTPS 443 forwards API, command/file and PTY traffic to ADX control port 8443.
- HTTP 80 forwards sandbox-port traffic to ADX data port 8080.

The generated ADX Secret provides the HTTPS certificate and API key.
`adx_public_service_enabled` controls public Service creation;
`adx_public_access` controls public ELB auto-provisioning. Configure an existing
load balancer with `adx_service_annotations` / `adx_load_balancer_ip` when required.
`adx_control_port` and `adx_data_port` select distinct external ports.

```bash
export AKERNEL_SERVER_ADDRESS=<adx-elb-address>
```

For custom ports, `make print-env VENDOR=huaweicloud` discovers the Service
ports and writes the corresponding gateway override.

Grafana uses a separate public ELB when monitoring and public Grafana access
are enabled. Its generated administrator password is stored at
`.akernel/<env>/grafana-admin-password`.

## Images

ADX control and node workloads use the same configured AKernel all-in-one
image. Managed Redis, Grafana, Prometheus, Loki, Tempo, and BusyBox
use pinned public images by default. Use the component image variables or
`monitor_image_registry` only when the cluster requires private mirrors.

## Optional components

Enable monitoring or Dragonfly during profile generation:

```bash
make config \
  VENDOR=huaweicloud \
  INSTALL_MONITOR=true \
  INSTALL_DRAGONFLY=true
```

Dragonfly is disabled by default. When enabled, the module installs the pinned
lightweight chart, creates dedicated node pools, and injects its seed-client
proxy into the AKernel node configuration. Each Scheduler needs a distinct
server node. Each Seed Client requests a separate 500 GiB `csi-disk` PVC
by default, in addition to the node's runtime disk. Set `dragonfly_storage_class`
and `dragonfly_seed_client_pvc_size` to adjust it. Disable `data_disk_enabled`
only on flavors that support omitting the runtime disk.

For an existing multi-AZ cluster, prefer `dragonfly_storage_class = "csi-disk-topology"`
where available, or an EVS class with `WaitForFirstConsumer`. This lets the
scheduler select an eligible Seed node before the volume's zone is chosen.

With `mount_local_nvme = true` the Seed uses `<local_nvme_mount_path>/cache`
instead of a PVC. Bootstrap creates the directory only after verifying the
mount. On unmanaged nodes prepare the same directory on the mounted volume.

To check the node pool with mock providers, run
`terraform test -test-directory=mock-tests` in this module after
`terraform init -backend=false` with Terraform 1.7 or later.

A private mirror must provide `dragonflyoss/scheduler`, `dragonflyoss/client`
and `busybox`.

OpenKruise is not required by the default AKernel charts. The
`install_prereqs` Terraform option remains available only for deployments that
add their own Kruise-based overrides.

## Direct Terraform usage

The Makefile workflow is preferred because it keeps generated files outside
the module directory. Advanced users can instead copy
`terraform.tfvars.example` and provide an
external state path explicitly:

```bash
terraform -chdir=deploy/terraform/huaweicloud init
terraform -chdir=deploy/terraform/huaweicloud apply \
  -state="$(pwd)/.akernel/default/terraform.tfstate" \
  -var-file="$(pwd)/deploy/terraform/huaweicloud/terraform.tfvars"
```

The module can reuse an existing cluster by setting `create_cluster=false` and
providing `kubeconfig_path`. Environment-specific chart overrides can be added
with `core_values_override_files` and `monitor_values_override_files`.

## Verification and cleanup

```bash
kubectl --kubeconfig .akernel/default/kubeconfig -n akernel get pods

make destroy VENDOR=huaweicloud
```

The monitor namespace defaults to `akernel-monitor`. If CCE is still
initializing during the first apply, wait for the cluster and node pool to
become ready, then rerun `make deploy VENDOR=huaweicloud`.

## Shared checkpoint storage

The `checkpoint_storage` object connects an existing AFS/JuiceFS host mount or
RWX claim to both execution nodes and Coordinator. Defaults retain local
checkpoints. Alternatively, `juicefs.enabled=true` deploys PostgreSQL,
PVC-backed Rook/Ceph RGW, a bucket, the format Job and FUSE mount clients, then
selects that shared filesystem for ADX. Specify `ceph_storage_class` with raw
Block support and `postgres_storage_class` with filesystem support.

The guided entry point is `make config JUICEFS_ENABLED=true
JUICEFS_STORAGE_CLASS=YOUR_STORAGE_CLASS`; use the generated `terraform.tfvars`
for placement, capacity and separate classes. Review `make plan` before
deploying. See [the complete storage guide](../../shared-storage/README.md) for
HA limits, retained data, mount lifecycle, external storage and acceptance.
