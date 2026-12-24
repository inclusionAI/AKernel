# Aliyun One-Click Deployment (ACK + Helm)

This Terraform module deploys AKernel on Alibaba Cloud ACK. It can either:
- Create a new ACK cluster and node pool, then install Helm charts, or
- Reuse an existing Kubernetes cluster via kubeconfig.

It installs:
- `akernel-core` to `core_namespace`
- Optional `akernel-monitor` to `monitor_namespace` (controlled by `install_monitor`)
- Optional Dragonfly to `dragonfly_namespace` (controlled by `install_dragonfly`)
- Optional prereq `openkruise` to `prereq_namespace` (controlled by `install_prereqs`)

New default node pools and guided profiles use `ecs.g7.4xlarge` (16 vCPU / 64Gi),
matching the Terraform control-component request budgets with room for system
overhead. Explicit instance-type overrides remain available. See
[component sizing and resource override compatibility](../../docs/control-plane-capacity.md#terraform-component-sizing).

## Resource oversubscription

Oversubscription is disabled by default. Add
`adx_oversubscription = { enabled = true, cpu = 4, memory = 2, disk = 1 }`
to `terraform.tfvars` to derive scheduling requests from runtime limits.
Ratios must be finite numbers at least 1; omitted ratios default to 1.
See [resource oversubscription](../../README.md#resource-oversubscription)
for request/limit semantics and snapshot behavior.

## Aggregate sandbox memory budget

The cloud profile leaves the parent memory policy disabled by default and
retains its existing OS selection. Standard `AliyunLinux3` uses cgroup v1;
the policy requires cgroup v2. Before opting in, select and qualify a v2 node
image, verify the actual node/container cgroup mode, and size the reserve for
that profile. The module does not convert an existing node's cgroup mode.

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

`node_pool_pids_limit` defaults to `1620780` for the default pool and all
user-supplied `extra_node_pools`; generated Dragonfly pools are excluded.
Override it in `terraform.tfvars` with a positive integer or `-1` (node
allocatable PID capacity). All sandboxes and runtime services share this
budget; the per-sandbox limit stays 4096. Size it for node capacity and monitor
memory pressure. Existing clusters require separate kubelet configuration.
Review rollout impact before applying, then verify actual Pod and ancestor
`pids.max` values: a kubelet config update alone may leave existing Pods stale.

The default AKernel node pool also sets host `kernel.pid_max=4194304`, raises
`kernel.threads-max` to at least `4194304`, and removes implicit systemd limits
on container scopes. Settings persist through ACK's customized sysctl file
and systemd drop-ins; Pod and sandbox limits remain in force. Extra and
Dragonfly pools are unchanged. Existing hosts need a separately reviewed
migration, including kubelet restart if its node-wide PID capacity is stale;
changing user data only updates future nodes. Verify every Pod ancestor limit.

## Prerequisites
- Terraform >= 1.5
- Alibaba Cloud account permissions for VPC/VSwitch/ACK/RAM resources
- Aliyun credentials available to Terraform provider (for example via environment variables):

```bash
export ALICLOUD_ACCESS_KEY="<your-access-key-id>"
export ALICLOUD_SECRET_KEY="<your-access-key-secret>"
export ALICLOUD_REGION="cn-hangzhou"
```

## Quick Start (Create ACK + Install Helm)

The repository-level Makefile wraps this Terraform module and is the preferred
path for normal deployments:

```bash
make config VENDOR=aliyun
make plan
make deploy
make print-env
```

The helper keeps generated local files under `.akernel/default/`, including
`terraform.tfvars`, `terraform.tfstate`, `terraform.tfplan`, the generated
kubeconfig, and mode-0600 SDK credential files after `make print-env`. Pass
`ENV=<name>` for multiple independent deployment profiles.

For non-interactive agent usage:

```bash
make config \
  VENDOR=aliyun \
  NON_INTERACTIVE=1 \
  FORCE=1 \
  REGION=cn-hangzhou \
  ZONE_IDS=cn-hangzhou-j,cn-hangzhou-j,cn-hangzhou-j \
  NODE_POOL_KEY_NAME=<your-ecs-key-name> \
  IMAGE_REPOSITORY=registry.example.com/akernel/all-in-one \
  IMAGE_TAG=<existing-image-tag>
```

If you want to run Terraform directly:

```bash
cd deploy/terraform/aliyun
terraform init
terraform apply \
  -var 'region=cn-hangzhou' \
  -var 'zone_ids=["cn-hangzhou-i","cn-hangzhou-j","cn-hangzhou-k"]' \
  -var 'kubeconfig_output_path=/abs/path/to/generated/kubeconfig' \
  -var 'node_pool_key_name=<your-ssh-key-name>'
```

If you prefer login password instead of SSH key:

```bash
terraform apply \
  -var 'region=cn-hangzhou' \
  -var 'zone_ids=["cn-hangzhou-i","cn-hangzhou-j","cn-hangzhou-k"]' \
  -var 'node_pool_login_password=<your-strong-password>' \
  -var 'node_pool_key_name='
```

## Use Existing Cluster
When `create_cluster=false`, this module skips ACK/VPC creation and installs Helm releases to an existing cluster.

```bash
cd deploy/terraform/aliyun
terraform init
terraform apply \
  -var 'create_cluster=false' \
  -var 'region=cn-hangzhou' \
  -var 'zone_ids=["cn-hangzhou-i","cn-hangzhou-j","cn-hangzhou-k"]' \
  -var 'kubeconfig_path=/abs/path/to/kubeconfig'
```

## Common Options
Enable ACK API server public endpoint:

```bash
terraform apply -var 'api_server_public_access=true'
```

Install OpenKruise before AKernel:

```bash
terraform apply \
  -var 'install_prereqs=true' \
  -var 'prereq_namespace=kruise-system' \
  -var 'prereq_kruise_chart_version=1.8.3'
```

Install monitor chart:

```bash
terraform apply \
  -var 'install_monitor=true' \
  -var 'grafana_public_access=true' \
  -var 'monitor_storage_class=alicloud-disk-essd'
```

## AKernel node storage

Use `core_values_override_files = ["/path/to/reviewed-core-values.yaml"]` to retain deployment-specific Helm configuration, including the shared native/E2B profile and persistent application logs. Files are applied in order after the generated defaults, matching the HuaweiCloud entry point. See [dual SDK and application log configuration](../../docs/dual-sdk-and-application-logs.md). Keep credentials outside these tracked overlays and preserve live registry Secrets during upgrades. Existing develop installations upgrade their core Helm release directly with their reviewed values and controlled post-renderer; do not apply an unrelated Terraform state over them.

New Terraform-managed ACK node pools attach two data disks by default. The
first remains available to ACK for the container runtime. The second is a
dedicated 300 GiB ESSD that ACK formats as XFS and mounts at
`/home/akernel` before the node joins the cluster. The same storage layout is
applied to user-defined `extra_node_pools`; dedicated Dragonfly pools retain
their own storage configuration.

AKernel stores both `/home/akernel/filestore` and
`/home/akernel/checkpoints` on that native XFS filesystem. The generated
sandboxd configuration intentionally leaves `filestore_dir_size` unset, so
sandboxd uses the directory directly instead of creating a loop-backed ext4
or XFS filesystem. Keeping the writable layer and checkpoint artifacts on
the same reflink-capable filesystem enables the fast Firecracker checkpoint
and restore path.

Change the dedicated disk capacity or category with
`node_pool_extra_data_disk_size` and
`node_pool_extra_data_disk_category`. Set
`node_pool_extra_data_disk_enabled=false` to opt out, for example when an
existing cluster already provisions `/home/akernel` itself. The option has no
effect when `create_cluster=false`; existing-cluster users must mount a
suitable host filesystem before deploying the chart. An explicit ext4
override remains supported for compatibility, but it cannot provide the XFS
reflink checkpoint path.

Changing these settings does not migrate live sandbox data on existing
nodes. Before replacing an existing node pool, drain its sandboxes and remove
or relocate lifecycle-bound checkpoints. Review the Terraform plan as the
default dedicated disk adds one cloud disk per AKernel node.

After provisioning a node, verify the effective layout with:

```bash
findmnt -no SOURCE,FSTYPE,TARGET /home/akernel
xfs_info /home/akernel | grep 'reflink=1'
```

Install Dragonfly P2P distribution:

```bash
terraform apply \
  -var 'install_dragonfly=true'
```

The module pins the public `dragonfly/dragonfly` chart via `dragonfly_chart_version`,
creates dedicated seed and server node pools by default, and injects
`http://dragonfly-seed-client.<namespace>.svc.cluster.local:4001` into the
AKernel node configuration. Set `oss_proxy_url` to override that address.
Review `dragonfly_seed_node_pool`, `dragonfly_server_node_pool`, storage, and
image registry settings before applying the plan.

For a larger deployment, pass
[`dragonfly-high-throughput.tfvars.example`](dragonfly-high-throughput.tfvars.example)
as a second `-var-file` after the base profile. It provisions five 10 TiB PL3
seed volumes and three Scheduler nodes. Object variables replace the entire
base value, so carry over any custom pool labels and taints. A private mirror
must provide `dragonfly-scheduler`, `dragonfly-client` and `busybox`.

## ACK worker image pulls

New ACR-based Aliyun profiles default to `NODE_IMAGE_PULL_MODE=auto`; other
registries and raw Terraform default to `direct`. Regenerating an old ENV,
including with `FORCE=1`, preserves its explicit mode or keeps legacy direct.
Existing ENVs cannot switch modes; use a fresh ENV, not a mode change for migration.

```bash
make config VENDOR=aliyun ENV=ack-new NODE_IMAGE_PULL_MODE=auto
```

`INSTALL_DRAGONFLY` remains independent and default-false. The mirror uses
`dragonfly-seed-client.<dragonfly_namespace>.svc.cluster.local:4001` with HTTPS
ACR fallback when the Service is absent or unavailable. It affects all images
from that registry host on participating workers. Private images need matching
pull credentials or an ACK credential provider; bootstrap does not copy registry
credentials into User Data.

The default worker pool participates. Extra ECS/ACK bare-metal compute pools opt
in with `node_image_pull_worker=true`; exclude seed/server/control pools and
preserve runtime labels. Raw Bash hooks are `node_pool_pre_user_data` and
`node_pool_user_data`; extra pools use `pre_user_data` and `user_data`. Pre scripts
keep ACK's pre-join phase. All auto workers retain standard module/PID setup,
then run post scripts as children before the helper, retaining failure status.
Keep bare-metal host prerequisites in these hooks.
ACK decoded User Data is limited to 16 KiB; complete hooks must fit, otherwise
use `direct` or a separately reviewed initialization plan.

The helper uses the node's kubelet identity, preserves kubelet's independent
upstream resolver, and points the host at existing CoreDNS before writing
`hosts.toml`. Worker readiness gates the first node-Pod pull; Terraform waits for
bootstrap and optional Dragonfly before core. Shared DNS configuration is unchanged.

Supported hosts use official Aliyun Linux 3 images (including Container Optimized),
Python 3.6+, NetworkManager, native IPv4 upstream DNS and compatible containerd.
Use `direct` for unqualified custom images, DNS stubs, NodeLocal DNS or other
providers. Bootstrap errors retain pending readiness; missing Dragonfly does not.

## Public endpoint model

The default cloud deployment exposes the embedded ADX Ingress directly through
`akernel-adx-public`, a two-port LoadBalancer Service:

- HTTPS 443 forwards API, command/file and PTY traffic to control port 8443.
- HTTP 80 forwards sandbox port-forwarding traffic to data port 8080.

ADX terminates HTTPS with the certificate in `akernel-adx-tls`. Use the
LoadBalancer host or IP with the existing SDK variables:

```bash
export AKERNEL_SERVER_ADDRESS=<adx-load-balancer-address>
```

`adx_public_service_enabled` controls exposure; `adx_service_annotations`
retains cloud load-balancer and security-group settings. `adx_control_port`
and `adx_data_port` select distinct external ports. `make print-env` reads
them from the public Service and generates a gateway override for custom ports.

Enable OSS auth injection for AKernel node secret:

```bash
terraform apply \
  -var 'oss_endpoint=oss-cn-hangzhou.aliyuncs.com' \
  -var 'oss_access_key_id=<oss-ak>' \
  -var 'oss_access_key_secret=<oss-sk>' \
  -var 'oss_bucket=<bucket-name>'
```

## Key Variable Notes
- `zone_ids` is required and should match `vswitch_cidrs` length when `create_cluster=true`.
- `create_cluster=true` requires at least 3 `vswitch_cidrs/zone_ids` (zones can repeat).
- `node_pool_key_name` and `node_pool_login_password` are mutually exclusive. Set only one.
- If neither SSH key nor login password is set, Terraform passes `password = null` to node pool creation.
- `kubeconfig_output_path` controls where the generated kubeconfig is written when `create_cluster=true`.
- `oss_auths` and `registry_auths` accept strongly typed credential maps; keep
  their generated `terraform.tfvars` private.
- `dragonfly_chart_repository` and `dragonfly_chart_version` select the
  public pinned chart; override the repository when using a private mirror.

## Outputs and Verification
Get kubeconfig path:

```bash
terraform output -raw kubeconfig_path
```

Basic checks:

```bash
KUBECONFIG=$(terraform output -raw kubeconfig_path)
kubectl --kubeconfig "${KUBECONFIG}" get ns
kubectl --kubeconfig "${KUBECONFIG}" -n akernel get pods
kubectl --kubeconfig "${KUBECONFIG}" -n akernel-monitor get pods
```

## Uninstall
```bash
cd deploy/terraform/aliyun
terraform destroy
```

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
