# Copyright (c) 2026 Ant Group Corporation.
#
# SPDX-License-Identifier: Apache-2.0

variable "region" {
  type        = string
  description = "Aliyun region ID, e.g. cn-hangzhou."
}

variable "acr_region" {
  type        = string
  description = "ACR region for pulling images, e.g. cn-hangzhou. Defaults to var.region."
  default     = ""
}

variable "acr_use_vpc" {
  type        = bool
  description = "Use ACR VPC endpoint (registry-vpc) for faster in-VPC pulls. Defaults to true when acr_region matches cluster region."
  default     = null
}

variable "acr_namespace" {
  type        = string
  description = "ACR namespace (repository group), e.g. akernel. Ignored when acr_registry_url is set."
  default     = "akernel"
}

variable "acr_registry_url" {
  type        = string
  description = "Full ACR enterprise registry URL, e.g. myinstance-registry-vpc.example.cr.aliyuncs.com/akernel. When set, acr_region/acr_use_vpc/acr_namespace are ignored."
  default     = ""
}

variable "acr_username" {
  type        = string
  description = "ACR username for imagePullSecret. Required for enterprise ACR."
  default     = ""
  sensitive   = true
}

variable "acr_password" {
  type        = string
  description = "ACR password for imagePullSecret. Required for enterprise ACR."
  default     = ""
  sensitive   = true
}

variable "akernel_env" {
  type        = string
  description = "Environment label for akernel monitoring (AKERNEL_ENV). Defaults to cluster_name if empty."
  default     = ""
}

variable "cluster_name" {
  type        = string
  description = "ACK cluster name."
  default     = "akernel-ack"
}

variable "create_cluster" {
  type        = bool
  description = "Whether to create ACK cluster and node pool. If false, use kubeconfig_path for an existing cluster."
  default     = true
}

variable "kubeconfig_path" {
  type        = string
  description = "Path to kubeconfig for an existing cluster when create_cluster=false."
  default     = ""
}

variable "kubeconfig_output_path" {
  type        = string
  description = "Path to write the generated kubeconfig when create_cluster=true. Defaults to .kubeconfig under this Terraform module."
  default     = ""
}

variable "tags" {
  type        = map(string)
  description = "Tags to apply to all created resources (VPC, vSwitches, ACK cluster, node pools). Helps identify and protect Terraform-managed resources."
  default     = {}
}

variable "vpc_id" {
  type        = string
  description = "Existing VPC ID to use. When set, vpc_cidr is ignored and no VPC is created."
  default     = ""
}

variable "existing_vswitch_ids" {
  type        = list(string)
  description = "Existing vSwitch IDs to reuse (pass-through, no describe API calls). When set, skips vSwitch creation. Requires vpc_id."
  default     = []
}

variable "security_group_id" {
  type        = string
  description = "Existing security group ID for ACK cluster. When empty, ACK auto-creates a default security group."
  default     = ""
}

variable "node_pool_security_group_ids" {
  type        = list(string)
  description = "Security group IDs for node pool instances (max 5). When empty, uses the cluster's security group."
  default     = []
}

variable "vpc_cidr" {
  type        = string
  description = "VPC CIDR block. Ignored when vpc_id is set."
  default     = "172.16.0.0/12"
}

variable "vswitch_cidrs" {
  type        = list(string)
  description = "CIDR blocks for vswitches. Ignored when vswitch_ids is set. Length should match zone_ids."
  default     = ["172.16.0.0/20", "172.16.16.0/20", "172.16.32.0/20"]
}

variable "zone_ids" {
  type        = list(string)
  description = "Zone IDs for vswitches, e.g. [\"cn-hangzhou-i\", \"cn-hangzhou-j\"]. Length should match vswitch_cidrs."
}

variable "k8s_version" {
  type        = string
  description = "ACK Kubernetes version."
  default     = "1.35.2-aliyun.1"
}

variable "network_addon" {
  type        = string
  description = "ACK network addon. Supported values: flannel, terway-eni, terway-eniip."
  default     = "terway-eniip"

  validation {
    condition     = contains(["flannel", "terway-eni", "terway-eniip"], var.network_addon)
    error_message = "network_addon must be one of: flannel, terway-eni, terway-eniip."
  }
}

variable "pod_cidr" {
  type        = string
  description = "Pod CIDR. Used when network_addon=flannel."
  default     = "10.10.0.0/16"
}

variable "pod_vswitch_ids" {
  type        = list(string)
  description = "Pod vSwitch IDs for Terway network addons. Empty means reusing created worker vSwitches when create_cluster=true."
  default     = []
}

variable "service_cidr" {
  type        = string
  description = "Service CIDR."
  default     = "10.20.0.0/20"
}

variable "api_server_public_access" {
  type        = bool
  description = "Whether to enable ACK API server public endpoint for access outside VPC."
  default     = true
}

variable "auto_authorize_oos_lifecycle_role" {
  type        = bool
  description = "Whether to create/authorize AliyunOOSLifecycleHook4CSRole automatically for ACK node pool lifecycle hooks."
  default     = true
}

variable "node_pool_exclusive_eni" {
  type        = bool
  description = "Whether to enable exclusive ENI mode for the node pool (each Pod gets a dedicated ENI)."
  default     = true
}

variable "node_pool_instance_types" {
  type        = list(string)
  description = "ACK node pool instance types."
  default     = ["ecs.g7.4xlarge"]
}

variable "node_pool_image_type" {
  type        = string
  description = "ACK node pool OS image type."
  default     = "AliyunLinux3"
}

variable "node_pool_image_id" {
  type        = string
  description = "Optional ACK node pool image ID. When set, image_type is ignored."
  default     = ""
}

variable "node_image_pull_mode" {
  type        = string
  description = "direct preserves ACK pulls; auto initializes new ACK workers with a Dragonfly Service-domain mirror and ACR fallback. Existing nodes are not migrated."
  default     = "direct"
  validation {
    condition     = contains(["direct", "auto"], var.node_image_pull_mode)
    error_message = "node_image_pull_mode must be direct or auto."
  }
}

variable "node_pool_pre_user_data" {
  type        = string
  description = "Optional raw Bash User Data run by ACK before joining the default pool; Terraform base64-encodes it for ACK."
  default     = ""
}

variable "node_pool_user_data" {
  type        = string
  description = "Optional raw Bash appended to the default pool's existing runtime/PID initialization, before image-pull initialization."
  default     = ""
}

variable "node_pool_zone_id" {
  type        = string
  description = "Optional zone for node pool placement. Empty means using the first zone in zone_ids."
  default     = ""
}

variable "node_pool_pids_limit" {
  type        = number
  description = "Per-Pod PID budget for the default and user-supplied extra ACK node pools, shared by all sandboxes and runtime services."
  default     = 1620780
  nullable    = false

  validation {
    condition     = var.node_pool_pids_limit == -1 || (var.node_pool_pids_limit > 0 && floor(var.node_pool_pids_limit) == var.node_pool_pids_limit)
    error_message = "node_pool_pids_limit must be a positive integer or -1 (node allocatable PID capacity)."
  }
}

variable "node_pool_size" {
  type        = number
  description = "Desired node count in the default node pool."
  default     = 3
}

variable "node_pool_system_disk_category" {
  type        = string
  description = "System disk category for nodes."
  default     = "cloud_essd"
}

variable "node_pool_system_disk_size" {
  type        = number
  description = "System disk size (GiB) for nodes."
  default     = 300
}

variable "node_pool_data_disk_enabled" {
  type        = bool
  description = "Whether to attach a data disk to ACK node pool instances."
  default     = true
}

variable "node_pool_data_disk_category" {
  type        = string
  description = "Data disk category for nodes."
  default     = "cloud_essd"
}

variable "node_pool_data_disk_size" {
  type        = number
  description = "Data disk size (GiB) for nodes."
  default     = 300
}

variable "node_pool_extra_data_disk_enabled" {
  type        = bool
  description = "Whether to attach and mount a dedicated data disk for AKernel hostPath storage, separate from the container runtime data disk."
  default     = true
}

variable "node_pool_extra_data_disk_category" {
  type        = string
  description = "Extra data disk category."
  default     = "cloud_essd"
}

variable "node_pool_extra_data_disk_size" {
  type        = number
  description = "Extra data disk size (GiB)."
  default     = 300
}

variable "node_pool_extra_data_disk_mount_path" {
  type        = string
  description = "Path where ACK formats and mounts the dedicated AKernel data disk."
  default     = "/home/akernel"

  validation {
    condition     = startswith(var.node_pool_extra_data_disk_mount_path, "/") && var.node_pool_extra_data_disk_mount_path != "/"
    error_message = "node_pool_extra_data_disk_mount_path must be an absolute path other than /."
  }
}

variable "node_pool_extra_data_disk_fs_type" {
  type        = string
  description = "Filesystem type for the dedicated AKernel data disk. XFS enables the high-performance reflink checkpoint path; ext4 is retained for compatibility."
  default     = "xfs"

  validation {
    condition     = contains(["ext4", "xfs"], var.node_pool_extra_data_disk_fs_type)
    error_message = "node_pool_extra_data_disk_fs_type must be ext4 or xfs."
  }
}

variable "node_storage_init_image" {
  type        = string
  description = "Deprecated compatibility variable. ACK now formats and mounts the dedicated data disk before joining the node."
  default     = "busybox:1.36"
}

variable "node_pool_login_password" {
  type        = string
  description = "Login password for nodes (ignored if key_name is set)."
  default     = ""
  sensitive   = true
}

variable "node_pool_key_name" {
  type        = string
  description = "SSH key name for nodes."
  default     = ""
}

variable "node_pool_max_user_namespaces" {
  type        = number
  description = "Value for sysctl user.max_user_namespaces on each node. Required by gVisor/runsc."
  default     = 65536
}

variable "extra_node_pools" {
  type = list(object({
    name              = string
    size              = number
    instance_types    = optional(list(string))
    system_disk_size  = optional(number)
    data_disk_enabled = optional(bool, true)
    data_disk_size    = optional(number)
    # Worker participation is explicit; a data disk or instance type is not a runtime contract.
    node_image_pull_worker = optional(bool, false)
    pre_user_data          = optional(string, "")
    user_data              = optional(string, "")
    labels                 = optional(map(string), {})
    taints = optional(list(object({
      key    = string
      value  = string
      effect = string
    })), [])
  }))
  description = "Additional node pools with custom instance types, labels, and taints."
  default     = []
}

variable "sandboxd_nat_backend" {
  type        = string
  description = "Sandboxd NAT backend. The iptables mode loads IPv4/IPv6 bridge-netfilter modules at boot."
  default     = "iptables"
}

variable "schedule_placement_policy" {
  type        = string
  description = "YuanRong Unit scheduler placement policy. AKernel defaults to spread; use binpack for compact placement."
  default     = "spread"

  validation {
    condition     = contains(["binpack", "spread"], var.schedule_placement_policy)
    error_message = "schedule_placement_policy must be binpack or spread."
  }
}

variable "enable_runc" {
  type        = bool
  description = "Request the optional runc runtime; the selected node image must be built with AKERNEL_ENABLE_RUNC=true."
  default     = false
}

variable "node_home_use_csi_ephemeral" {
  type        = bool
  description = "Mount /home/akernel from a per-node CSI ephemeral volume instead of hostPath /home/akernel."
  default     = false
}

variable "node_home_csi_storage_class" {
  type        = string
  description = "StorageClass for node /home/akernel CSI ephemeral volume."
  default     = ""
}

variable "node_home_csi_size" {
  type        = string
  description = "Requested size for node /home/akernel CSI ephemeral volume."
  default     = "300Gi"
}

variable "core_namespace" {
  type        = string
  description = "Namespace for akernel core release."
  default     = "akernel"
}

variable "master_image_repository" {
  type        = string
  description = "All-in-one image repository for the control-plane service. Defaults to '<acr_registry>/all-in-one'."
  default     = ""
}

variable "master_image_tag" {
  type        = string
  description = "Image tag for the control-plane service."
  default     = ""
}

variable "node_image_repository" {
  type        = string
  description = "All-in-one image repository for akernel-node. Defaults to '<acr_registry>/all-in-one'."
  default     = ""
}

variable "node_image_tag" {
  type        = string
  description = "Image tag for akernel-node."
  default     = ""
}

variable "monitor_image_registry" {
  type        = string
  description = "Optional mirror registry prefix for Grafana, Prometheus, Loki, Tempo, and BusyBox. Empty uses their official public images."
  default     = ""
}

variable "dragonfly_image_registry" {
  type        = string
  description = "Global image registry for Dragonfly components (maps to global.imageRegistry in Dragonfly Helm chart)."
  default     = ""
}

variable "dragonfly_scheduler_image_tag" {
  type        = string
  description = "Image tag for Dragonfly scheduler. Empty means chart default."
  default     = ""
}

variable "dragonfly_seed_client_image_tag" {
  type        = string
  description = "Image tag for Dragonfly seed-client. Empty means chart default."
  default     = ""
}

variable "monitor_namespace" {
  type        = string
  description = "Namespace for monitor resources."
  default     = "akernel-monitor"
}

variable "install_monitor" {
  type        = bool
  description = "Whether to install akernel monitor chart."
  default     = false
}

variable "storage_class" {
  type        = string
  description = "Default StorageClass for all PVCs (etcd, monitor, node homeDisk, dragonfly). Uses WaitForFirstConsumer binding mode to avoid cross-zone PVC/Pod scheduling issues."
  default     = "alicloud-disk-essd-wffc"
}

variable "create_storage_class" {
  type        = bool
  description = "Whether to create the WaitForFirstConsumer StorageClass. Set false if it already exists."
  default     = true
}

variable "monitor_storage_class" {
  type        = string
  description = "StorageClass for Grafana/Prometheus PVCs. Defaults to var.storage_class."
  default     = ""
}

variable "dragonfly_storage_class" {
  type        = string
  description = "StorageClass for Dragonfly seedClient PVCs. Empty means use var.storage_class."
  default     = ""
}

variable "dragonfly_storage_class_pl" {
  type        = string
  description = "ESSD performance level for Dragonfly StorageClass (PL0/PL1/PL2/PL3). Only used when create_dragonfly_storage_class=true."
  default     = "PL1"
}

variable "create_dragonfly_storage_class" {
  type        = bool
  description = "Whether to create a dedicated StorageClass for Dragonfly with specific performance level."
  default     = false
}

variable "dragonfly_seed_client_pvc_size" {
  type        = string
  description = "PVC size for Dragonfly seedClient persistent storage."
  default     = "500Gi"
}

variable "install_dragonfly" {
  type        = bool
  description = "Whether to install Dragonfly P2P image distribution system."
  default     = false
}

variable "dragonfly_chart_repository" {
  type        = string
  description = "Helm repository containing the Dragonfly chart."
  default     = "https://dragonflyoss.github.io/helm-charts/"
}

variable "dragonfly_chart_name" {
  type        = string
  description = "Dragonfly Helm chart name."
  default     = "dragonfly"
}

variable "dragonfly_chart_version" {
  type        = string
  description = "Pinned Dragonfly Helm chart version."
  default     = "1.11.4"
}

variable "dragonfly_namespace" {
  type        = string
  description = "Namespace for Dragonfly components."
  default     = "dragonfly-system"
}

variable "dragonfly_seed_node_pool" {
  description = "Seed node pool for Dragonfly seed-client. Autoscaling requires the ACK autoscaler RAM role."
  type = object({
    enabled                     = optional(bool, true)
    name                        = optional(string, "dragonfly-seed")
    size                        = optional(number, 3)
    auto_scaling_enabled        = optional(bool, false)
    min_size                    = optional(number, 1)
    max_size                    = optional(number, 10)
    instance_types              = optional(list(string))
    system_disk_category        = optional(string)
    system_disk_size            = optional(number)
    data_disk_enabled           = optional(bool, true)
    data_disk_category          = optional(string)
    data_disk_size              = optional(number, 500)
    data_disk_performance_level = optional(string, "PL1")
    node_label_key              = optional(string, "node-role")
    node_label_value            = optional(string, "dragonfly-seed")
    taint_key                   = optional(string, "dedicated")
    taint_value                 = optional(string, "dragonfly-seed")
    taint_effect                = optional(string, "NoSchedule")
    mount_local_nvme            = optional(bool, false)
    local_nvme_mount_path       = optional(string, "/mnt/dragonfly-seed")
  })
  default = {}
}

variable "dragonfly_server_node_pool" {
  description = "Server node pool for Dragonfly scheduler."
  type = object({
    enabled          = optional(bool, true)
    name             = optional(string, "dragonfly-server")
    size             = optional(number, 1)
    instance_types   = optional(list(string))
    system_disk_size = optional(number)
    data_disk_size   = optional(number, 200)
    node_label_key   = optional(string, "node-role")
    node_label_value = optional(string, "dragonfly-server")
    taint_key        = optional(string, "dedicated")
    taint_value      = optional(string, "dragonfly-server")
    taint_effect     = optional(string, "NoSchedule")
  })
  default = {}
}

variable "dragonfly_scheduler_resources" {
  description = "Resource requests/limits and replicas for Dragonfly scheduler. Set cpu_limit to an empty string to remove the CPU limit."
  type = object({
    replicas       = optional(number, 1)
    cpu_request    = optional(string, "500m")
    memory_request = optional(string, "512Mi")
    cpu_limit      = optional(string, "2")
    memory_limit   = optional(string, "4Gi")
  })
  default = {}
}

variable "dragonfly_seed_tuning" {
  description = "Per-seed request limit for each of download, upload and proxy, prefetch bandwidth and optional registry hosts for caching digest manifests."
  type = object({
    request_rate_limit       = optional(number, 800)
    prefetch_bandwidth_limit = optional(string, "600MB")
    manifest_cache_hosts     = optional(set(string))
  })
  default = {}

  validation {
    condition     = var.dragonfly_seed_tuning.request_rate_limit > 0 && floor(var.dragonfly_seed_tuning.request_rate_limit) == var.dragonfly_seed_tuning.request_rate_limit
    error_message = "Dragonfly request_rate_limit must be a positive integer."
  }

  validation {
    condition     = can(regex("^[1-9][0-9]*([KMG]i?B|[0-9]B)$", var.dragonfly_seed_tuning.prefetch_bandwidth_limit))
    error_message = "Dragonfly prefetch_bandwidth_limit must be an integer of at least 10 bytes with a B, KB, MB, GB, KiB, MiB or GiB suffix."
  }
  validation {
    condition = alltrue([
      for host in coalesce(var.dragonfly_seed_tuning.manifest_cache_hosts, toset([])) :
      can(regex("^[a-z0-9][a-z0-9.-]*(:[0-9]+)?$", host))
    ])
    error_message = "manifest_cache_hosts must contain registry hostnames with optional ports, without a scheme or path."
  }
}

variable "dragonfly_seed_client_resources" {
  description = "Resource requests/limits for Dragonfly seed-client. Set cpu_limit to an empty string to remove the CPU limit."
  type = object({
    cpu_request    = optional(string, "500m")
    memory_request = optional(string, "512Mi")
    cpu_limit      = optional(string, "2")
    memory_limit   = optional(string, "4Gi")
  })
  default = {}
}

variable "install_prereqs" {
  type        = bool
  description = "Whether to install prerequisite cluster dependencies (currently OpenKruise) via Helm."
  default     = false
}

variable "prereq_namespace" {
  type        = string
  description = "Namespace for prerequisite components."
  default     = "kruise-system"
}

variable "prereq_kruise_repo" {
  type        = string
  description = "Helm repository URL for OpenKruise."
  default     = "https://openkruise.github.io/charts/"
}

variable "prereq_kruise_chart" {
  type        = string
  description = "Helm chart name for OpenKruise."
  default     = "kruise"
}

variable "prereq_kruise_chart_version" {
  type        = string
  description = "Helm chart version for OpenKruise. Empty means latest from repo."
  default     = ""
}

variable "grafana_public_access" {
  type        = bool
  description = "Whether to expose Grafana via its own LoadBalancer. When true, Grafana is served at root path (/) instead of /grafana subpath."
  default     = true
}

variable "grafana_acl_id" {
  type        = string
  description = "Alibaba Cloud ACL ID for Grafana LoadBalancer. Only effective when grafana_public_access=true."
  default     = ""
}

variable "grafana_admin_password" {
  type        = string
  description = "Grafana admin password. Leave empty to let the Helm chart generate one."
  default     = ""
  sensitive   = true
}

variable "coordinator_reclaim_interval_seconds" {
  type        = number
  description = "Coordinator allocator reclamation interval in seconds; 0 disables it. Requires a supporting ADX release."
  default     = 60

  validation {
    condition     = var.coordinator_reclaim_interval_seconds >= 0 && var.coordinator_reclaim_interval_seconds <= 86400 && floor(var.coordinator_reclaim_interval_seconds) == var.coordinator_reclaim_interval_seconds
    error_message = "coordinator_reclaim_interval_seconds must be an integer from 0 to 86400."
  }
}

variable "core_values_override_files" {
  type        = list(string)
  description = "Additional YAML values files for core chart overrides, appended in order."
  default     = []
}

variable "node_secret_create" {
  type        = bool
  description = "Whether to create akernel-secrets for node daemonset. Set false only if an existing secret already exists."
  default     = true
}

variable "oss_endpoint" {
  type        = string
  description = "OSS endpoint, e.g. oss-cn-hangzhou.aliyuncs.com."
  default     = ""
}

variable "oss_access_key_id" {
  type        = string
  description = "OSS access key ID for akernel node secret."
  default     = ""
  sensitive   = true
}

variable "oss_access_key_secret" {
  type        = string
  description = "OSS access key secret for akernel node secret."
  default     = ""
  sensitive   = true
}

variable "oss_bucket" {
  type        = string
  description = "OSS bucket name for akernel node secret."
  default     = ""
}

variable "oss_object_prefix" {
  type        = string
  description = "OSS object prefix."
  default     = "/"
}

variable "oss_proxy_url" {
  type        = string
  description = "Optional proxy URL for OSS access."
  default     = ""
}

variable "oss_auths" {
  type = map(object({
    access_key_id     = string
    access_key_secret = string
  }))
  description = "OSS auth credentials keyed by 'endpoint/bucket'. Merges with auto-generated entry from oss_endpoint/oss_bucket vars."
  default     = {}
}

variable "registry_auths" {
  type = map(object({
    username = string
    password = string
  }))
  description = "Container registry auth credentials keyed by registry host (e.g. 'registry.example.com')."
  default     = {}
  sensitive   = true
}

# --- Component resource specifications ---

variable "etcd_resources" {
  description = "Resource requests/limits and PVC size for managed Redis (retained input name)."
  type = object({
    cpu               = optional(string, "4")
    memory            = optional(string, "32Gi")
    cpu_limit         = optional(string)
    memory_limit      = optional(string)
    ephemeral_storage = optional(string, "1Gi")
    pvc_size          = optional(string, "50Gi")
  })
  default = {
    cpu_limit    = "8"
    memory_limit = "64Gi"
  }
}

variable "coordinator_resources" {
  description = "Resource requests/limits for Coordinator."
  type = object({
    cpu          = optional(string, "8")
    memory       = optional(string, "16Gi")
    cpu_limit    = optional(string, "16")
    memory_limit = optional(string, "32Gi")
  })
  default = {}
}

variable "master_resources" {
  description = "Resource requests/limits for the combined Ingress/API service (retained input name)."
  type = object({
    cpu               = optional(string, "4")
    memory            = optional(string, "8Gi")
    cpu_limit         = optional(string)
    memory_limit      = optional(string)
    ephemeral_storage = optional(string, "1Gi")
  })
  default = {
    cpu_limit    = "8"
    memory_limit = "16Gi"
  }
}

variable "node_resources" {
  description = "Resource requests/limits for akernel-node."
  type = object({
    ephemeral_storage = optional(string, "50Gi")
  })
  default = {}
}

variable "grafana_resources" {
  description = "Resource requests/limits and PVC size for Grafana."
  type = object({
    cpu               = optional(string, "1")
    memory            = optional(string, "2Gi")
    ephemeral_storage = optional(string, "1Gi")
    pvc_size          = optional(string, "20Gi")
  })
  default = {}
}

variable "prometheus_resources" {
  description = "Resource requests/limits and PVC size for Prometheus."
  type = object({
    cpu               = optional(string, "1")
    memory            = optional(string, "2Gi")
    ephemeral_storage = optional(string, "1Gi")
    pvc_size          = optional(string, "20Gi")
  })
  default = {}
}

variable "loki_resources" {
  description = "Resource requests/limits and PVC size for Loki."
  type = object({
    cpu               = optional(string, "1")
    memory            = optional(string, "2Gi")
    ephemeral_storage = optional(string, "1Gi")
    pvc_size          = optional(string, "20Gi")
  })
  default = {}
}

variable "tempo_resources" {
  description = "Resource requests/limits and PVC size for Tempo."
  type = object({
    cpu               = optional(string, "1")
    memory            = optional(string, "2Gi")
    ephemeral_storage = optional(string, "1Gi")
    pvc_size          = optional(string, "20Gi")
  })
  default = {}
}

variable "sandbox_memory_limit_enabled" {
  type        = bool
  description = "Opt into the aggregate sandbox parent memory limit only on qualified cgroup v2 nodes. Drain before adding or lowering a cap."
  default     = false
}

variable "sandbox_memory_total_reserve" {
  type        = string
  description = "Memory excluded from the aggregate sandbox budget when enabled; effective node memory must exceed this deployment-specific reserve."
  default     = "16GiB"
  validation {
    condition     = can(regex("^0*[1-9][0-9]*(B|KiB|MiB|GiB|TiB)?$", var.sandbox_memory_total_reserve))
    error_message = "sandbox_memory_total_reserve must be positive whole bytes or an integer with B/KiB/MiB/GiB/TiB."
  }
}

variable "chunk_db_size" {
  type        = string
  description = "Shared distill-fs ChunkDB map capacity, e.g. 64GiB; empty uses the Linux default of 100 GiB. Existing caches must not be resized."
  default     = ""
  validation {
    condition     = var.chunk_db_size == "" || can(regex("^[0-9]+(B|KiB|MiB|GiB|TiB)?$", var.chunk_db_size))
    error_message = "chunk_db_size must be empty, whole bytes, or an integer with B/KiB/MiB/GiB/TiB."
  }
}

variable "adx_public_service_enabled" {
  type        = bool
  description = "Expose ADX control and data listeners directly through a Kubernetes Service."
  default     = true
}

variable "adx_service_type" {
  type        = string
  description = "Type of the ADX public Service."
  default     = "LoadBalancer"
  validation {
    condition     = contains(["LoadBalancer", "NodePort", "ClusterIP"], var.adx_service_type)
    error_message = "ADX service type must be LoadBalancer, NodePort or ClusterIP."
  }
}

variable "adx_service_annotations" {
  type        = map(string)
  description = "Cloud load-balancer annotations for the ADX public Service."
  default     = {}
}

variable "adx_load_balancer_ip" {
  type        = string
  description = "Optional address of an existing ADX load balancer."
  default     = ""
}

variable "adx_control_port" {
  type        = number
  description = "ADX public HTTPS control and PTY port."
  default     = 443
  validation {
    condition     = var.adx_control_port >= 1 && var.adx_control_port <= 65535 && floor(var.adx_control_port) == var.adx_control_port
    error_message = "ADX control port must be an integer between 1 and 65535."
  }
}

variable "adx_data_port" {
  type        = number
  description = "ADX public HTTP sandbox data port."
  default     = 80
  validation {
    condition     = var.adx_data_port >= 1 && var.adx_data_port <= 65535 && floor(var.adx_data_port) == var.adx_data_port
    error_message = "ADX data port must be an integer between 1 and 65535."
  }
}

# Shared checkpoints can use a pre-mounted filesystem, an existing RWX claim,
# or the optional managed JuiceFS/PostgreSQL/Ceph stack below.
variable "checkpoint_storage" {
  type = object({
    kind           = optional(string, "local")
    alias          = optional(string, "akernel-checkpoints")
    mount_path     = optional(string, "/mnt/akernel-shared")
    host_path      = optional(string, "")
    existing_claim = optional(string, "")
    prefix         = optional(string, "akernel/checkpoints")
    s3 = optional(object({
      bucket             = optional(string, "")
      region             = optional(string, "")
      endpoint           = optional(string, "")
      allow_http         = optional(bool, false)
      credentials_secret = optional(string, "")
      cache_root         = optional(string, "/home/akernel/adx/checkpoint-s3-cache")
      cache_budget_bytes = optional(number, 53687091200)
      cache_max_entries  = optional(number, 500)
    }), {})
  })
  default     = {}
  nullable    = false
  description = "ADX checkpoint storage; shared storage is reclaimed by Coordinator."
  validation {
    condition = (
      contains(["local", "distributed_fs", "s3"], var.checkpoint_storage.kind) &&
      (var.checkpoint_storage.kind == "local" || (
        var.checkpoint_storage.alias != "local" &&
        can(regex("^[A-Za-z0-9-]+$", var.checkpoint_storage.alias))
      )) &&
      can(regex("^(/[A-Za-z0-9_-]+)+$", var.checkpoint_storage.mount_path)) &&
      can(regex("^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$", var.checkpoint_storage.prefix)) &&
      alltrue([for path in ["/home/akernel", "/opt/adx", "/etc", "/run", "/var/run", "/proc", "/sys", "/dev"] :
        var.checkpoint_storage.mount_path != path &&
        !startswith(var.checkpoint_storage.mount_path, "${path}/") &&
        !startswith(path, "${var.checkpoint_storage.mount_path}/")
      ]) &&
      (var.checkpoint_storage.host_path == "" ||
        (startswith(var.checkpoint_storage.host_path, "/") && var.checkpoint_storage.host_path != "/" &&
      !contains(split("/", var.checkpoint_storage.host_path), "..")))
    )
    error_message = "Use local, distributed_fs or s3 with a safe alias, relative prefix, dedicated absolute mount_path and absolute host_path."
  }
  validation {
    condition = var.checkpoint_storage.kind != "s3" || (
      var.checkpoint_storage.s3.bucket != "" && var.checkpoint_storage.s3.region != "" &&
      var.checkpoint_storage.s3.credentials_secret != "" &&
      (var.checkpoint_storage.s3.endpoint == "" || can(regex("^https?://[^/?#@]+/?$", var.checkpoint_storage.s3.endpoint))) &&
      (!startswith(var.checkpoint_storage.s3.endpoint, "http://") || var.checkpoint_storage.s3.allow_http) &&
      can(regex("^/home/akernel/adx/[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$", var.checkpoint_storage.s3.cache_root)) &&
      alltrue([for path in ["/home/akernel/adx/run", "/home/akernel/adx/logs", "/home/akernel/adx/degraded"] :
      var.checkpoint_storage.s3.cache_root != path && !startswith(var.checkpoint_storage.s3.cache_root, "${path}/")]) &&
      var.checkpoint_storage.s3.cache_budget_bytes > 0 && floor(var.checkpoint_storage.s3.cache_budget_bytes) == var.checkpoint_storage.s3.cache_budget_bytes &&
      var.checkpoint_storage.s3.cache_max_entries > 0 && floor(var.checkpoint_storage.s3.cache_max_entries) == var.checkpoint_storage.s3.cache_max_entries
    )
    error_message = "S3 checkpoints require bucket, region, credentials_secret, a safe local cache and explicit allow_http for HTTP endpoints."
  }
}

variable "juicefs" {
  type = object({
    enabled                = optional(bool, false)
    namespace              = optional(string, "akernel-storage")
    create_namespace       = optional(bool, true)
    install_rook           = optional(bool, true)
    host_mount_path        = optional(string, "/srv/akernel-shared")
    cache_mib              = optional(number, 4096)
    cache_host_path        = optional(string, "")
    cache_large_write      = optional(bool, true)
    gateway_tcp_nodelay    = optional(bool, true)
    ceph_storage_class     = optional(string, "")
    postgres_storage_class = optional(string, "")
    osd_count              = optional(number, 3)
    osd_size               = optional(string, "100Gi")
    mon_count              = optional(number, 3)
    replicas               = optional(number, 3)
    postgres_size          = optional(string, "10Gi")
    storage_node_selector  = optional(map(string), {})
    client_node_selector   = optional(map(string), {})
    values_files           = optional(list(string), [])
    rook_values_files      = optional(list(string), [])
  })
  default     = {}
  nullable    = false
  description = "Optional managed JuiceFS, PostgreSQL and PVC-backed Rook Ceph RGW deployment; enabling it selects distributed_fs checkpoints."
  validation {
    condition = (
      can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.juicefs.namespace)) &&
      length(var.juicefs.namespace) <= 40 &&
      can(regex("^(/[A-Za-z0-9_-]+)+$", var.juicefs.host_mount_path)) &&
      alltrue([for path in ["/home/akernel", "/etc", "/run", "/var", "/proc", "/sys", "/dev"] :
        var.juicefs.host_mount_path != path &&
        !startswith(var.juicefs.host_mount_path, "${path}/") &&
        !startswith(path, "${var.juicefs.host_mount_path}/")
      ]) &&
      var.juicefs.cache_mib >= 0 && floor(var.juicefs.cache_mib) == var.juicefs.cache_mib &&
      (var.juicefs.cache_host_path == "" || can(regex("^(/[A-Za-z0-9_-]+)+$", var.juicefs.cache_host_path))) &&
      var.juicefs.osd_count >= var.juicefs.replicas &&
      floor(var.juicefs.osd_count) == var.juicefs.osd_count &&
      var.juicefs.replicas >= 1 && floor(var.juicefs.replicas) == var.juicefs.replicas &&
      contains([1, 3, 5], var.juicefs.mon_count)
    )
    error_message = "JuiceFS requires a safe namespace and host mount path, non-negative integer cache_mib, integer osd_count >= replicas >= 1, and mon_count of 1, 3, or 5."
  }
}

variable "runsc_checkpoint_mode" {
  description = "Native gVisor checkpoint mode; reflink requires node-local checkpoint inputs and native_filestore."
  type        = string
  default     = "full"
  validation {
    condition     = contains(["full", "reflink"], var.runsc_checkpoint_mode)
    error_message = "runsc_checkpoint_mode must be full or reflink."
  }
}

variable "native_filestore" {
  description = "Keep runtime filestore on the node filesystem instead of a loop device."
  type        = bool
  default     = false
}

variable "adx_oversubscription" {
  description = "Opt-in API Server scheduling ratios; execution limits remain unchanged."
  type = object({
    enabled = optional(bool, false)
    cpu     = optional(number, 1)
    memory  = optional(number, 1)
    disk    = optional(number, 1)
  })
  default  = {}
  nullable = false
  validation {
    condition = !var.adx_oversubscription.enabled || alltrue([
      for ratio in [var.adx_oversubscription.cpu, var.adx_oversubscription.memory, var.adx_oversubscription.disk] :
      ratio >= 1 && can(jsonencode(ratio))
    ])
    error_message = "Enabled oversubscription ratios must be finite numbers at least 1."
  }
}
