# Copyright (c) 2026 Ant Group Corporation.
#
# SPDX-License-Identifier: Apache-2.0

variable "region" {
  type        = string
  description = "Huawei Cloud region ID, e.g. cn-north-4."
}

variable "create_cluster" {
  type        = bool
  description = "Whether to create CCE cluster and node pool. If false, use kubeconfig_path for an existing cluster."
  default     = true
}

variable "kubeconfig_path" {
  type        = string
  description = "Path to kubeconfig for an existing cluster when create_cluster=false."
  default     = ""
}

variable "kubeconfig_output_path" {
  type        = string
  description = "Path for the generated kubeconfig when create_cluster=true. Empty uses the module directory."
  default     = ""
}

variable "cluster_name" {
  type        = string
  description = "CCE cluster name."
  default     = "akernel-cce"
}

variable "cluster_type" {
  type        = string
  description = "CCE cluster type."
  default     = "VirtualMachine"
}

variable "cluster_flavor_id" {
  type        = string
  description = "CCE cluster flavor ID. If empty, Terraform auto-selects the first available flavor for cluster_type."
  default     = "cce.s2.small"
}

variable "k8s_version" {
  type        = string
  description = "CCE Kubernetes version."
  default     = ""
}

variable "container_network_type" {
  type        = string
  description = "CCE container network type. Use 'eni' for CCE Turbo."
  default     = "eni"
}

variable "pod_cidr" {
  type        = string
  description = "Pod CIDR."
  default     = "10.0.0.0/16"
}

variable "service_cidr" {
  type        = string
  description = "Service CIDR."
  default     = "10.247.0.0/16"
}

variable "cluster_api_public_access" {
  type        = bool
  description = "Whether to bind an EIP to CCE API server for public access."
  default     = true
}

variable "cluster_api_eip_type" {
  type        = string
  description = "Public IP type for CCE API server EIP."
  default     = "5_bgp"
}

variable "cluster_api_eip_bandwidth_size" {
  type        = number
  description = "Bandwidth size (Mbit/s) for CCE API server EIP."
  default     = 5
}

variable "cluster_api_eip_bandwidth_share_type" {
  type        = string
  description = "Bandwidth share type for CCE API server EIP."
  default     = "PER"
}

variable "cluster_api_eip_bandwidth_charge_mode" {
  type        = string
  description = "Bandwidth charge mode for CCE API server EIP."
  default     = "traffic"
}

variable "node_subnet_enable_snat" {
  type        = bool
  description = "Whether to enable NAT SNAT for node subnet outbound internet access."
  default     = true
}

variable "node_subnet_nat_spec" {
  type        = string
  description = "NAT gateway spec for node subnet SNAT (1: small, 2: medium, 3: large, 4: xlarge)."
  default     = "1"
}

variable "node_subnet_eip_type" {
  type        = string
  description = "Public IP type for node subnet SNAT EIP."
  default     = "5_bgp"
}

variable "node_subnet_eip_bandwidth_size" {
  type        = number
  description = "Bandwidth size (Mbit/s) for node subnet SNAT EIP."
  default     = 20
}

variable "node_subnet_eip_bandwidth_share_type" {
  type        = string
  description = "Bandwidth share type for node subnet SNAT EIP."
  default     = "PER"
}

variable "node_subnet_eip_bandwidth_charge_mode" {
  type        = string
  description = "Bandwidth charge mode for node subnet SNAT EIP."
  default     = "traffic"
}

variable "eni_subnet_name" {
  type        = string
  description = "ENI subnet name for CCE Turbo pod networking."
  default     = "akernel-eni-subnet"
}

variable "eni_subnet_cidr" {
  type        = string
  description = "ENI subnet CIDR block for CCE Turbo pod networking. Must be within VPC CIDR and not overlap with node subnet."
  default     = "192.168.16.0/20"
}

variable "pod_subnet_enable_snat" {
  type        = bool
  description = "Whether to enable NAT SNAT for pod/ENI subnet outbound internet access (CCE Turbo only)."
  default     = true
}

variable "pod_subnet_eip_bandwidth_size" {
  type        = number
  description = "Bandwidth size (Mbit/s) for pod subnet SNAT EIP."
  default     = 100
}

variable "multi_az" {
  type        = bool
  description = "Whether to enable multi-AZ for CCE cluster."
  default     = false
}

variable "availability_zone" {
  type        = string
  description = "Availability zone for subnet/node pool, e.g. cn-north-4a. Leave empty to auto-pick the first AZ."
  default     = ""
}

variable "vpc_name" {
  type        = string
  description = "VPC name."
  default     = "akernel-vpc"
}

variable "vpc_cidr" {
  type        = string
  description = "VPC CIDR block."
  default     = "192.168.0.0/16"
}

variable "subnet_name" {
  type        = string
  description = "Subnet name."
  default     = "akernel-subnet"
}

variable "subnet_cidr" {
  type        = string
  description = "Subnet CIDR block."
  default     = "192.168.10.0/24"
}

variable "security_group_name" {
  type        = string
  description = "Security group name for CCE nodes."
  default     = "akernel-sg"
}

variable "allowed_ssh_cidrs" {
  type        = list(string)
  description = "CIDR list allowed to SSH into CCE nodes (port 22)."
  default     = ["0.0.0.0/0"]
}

variable "node_flavor_id" {
  type        = string
  description = "New CCE node pool flavor ID. If empty, select by CPU/memory filters. Existing pools retain their creation-time flavor."
  default     = ""
}

variable "node_flavor_cpu" {
  type        = number
  description = "CPU core filter for a new node pool when node_flavor_id is empty."
  default     = 16
}

variable "node_flavor_memory" {
  type        = number
  description = "Memory filter in GiB for a new node pool when node_flavor_id is empty."
  default     = 64
}

variable "node_flavor_performance_type" {
  type        = string
  description = "Node flavor performance type when node_flavor_id is empty."
  default     = "normal"
}

variable "node_pool_size" {
  type        = number
  description = "Initial node count in default CCE node pool."
  default     = 3
}

variable "node_pool_min_size" {
  type        = number
  description = "Minimum node count for autoscaling node pool."
  default     = 1
}

variable "node_pool_max_size" {
  type        = number
  description = "Maximum node count for autoscaling node pool."
  default     = 5
}

variable "node_pool_max_pods" {
  type        = number
  description = "Maximum pod count per node."
  default     = 110
}

variable "node_pool_root_volume_type" {
  type        = string
  description = "Node root volume type."
  default     = "SSD"
}

variable "node_pool_root_volume_size" {
  type        = number
  description = "Node root volume size in GiB."
  default     = 100
}

variable "node_pool_data_volume_enabled" {
  type        = bool
  description = "Whether to attach a node data volume. Some non-local-disk flavors require this to be true."
  default     = true
}

variable "node_pool_data_volume_type" {
  type        = string
  description = "Node data volume type."
  default     = "SSD"
}

variable "node_pool_data_volume_size" {
  type        = number
  description = "Node data volume size in GiB."
  default     = 300
}

variable "node_pool_extra_data_volume_enabled" {
  type        = bool
  description = "Whether to attach an extra data volume for akernel hostPath storage (separate from the container runtime data volume)."
  default     = false
}

variable "node_pool_extra_data_volume_type" {
  type        = string
  description = "Extra data volume type."
  default     = "SSD"
}

variable "node_pool_extra_data_volume_size" {
  type        = number
  description = "Extra data volume size (GiB)."
  default     = 300
}

variable "node_pool_extra_data_volume_mount_path" {
  type        = string
  description = "Path to auto-format and mount the extra data volume. Typically /home/akernel."
  default     = "/home/akernel"
}

variable "node_pool_extra_data_volume_fs_type" {
  type        = string
  description = "Filesystem type for the extra data volume (ext4 or xfs)."
  default     = "ext4"
}

variable "node_pool_scale_down_cooldown_time" {
  type        = number
  description = "Node pool scale-down cooldown time in minutes."
  default     = 10
}

variable "node_pool_os" {
  type        = string
  description = "Node OS image name for CCE node pool. Use 'Huawei Cloud EulerOS 2.0' for 5.10 kernel."
  default     = "Huawei Cloud EulerOS 2.0"
}

variable "node_pool_login_password" {
  type        = string
  description = "Login password for CCE nodes (ignored if key pair is set)."
  default     = ""
  sensitive   = true
}

variable "node_pool_key_pair" {
  type        = string
  description = "SSH key pair name for CCE nodes."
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
    flavor_id         = optional(string)
    system_disk_size  = optional(number)
    data_disk_enabled = optional(bool, true)
    data_disk_size    = optional(number)
    labels            = optional(map(string), {})
    taints = optional(list(object({
      key    = string
      value  = string
      effect = string
    })), [])
  }))
  description = "Additional node pools with custom flavors, labels, and taints."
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
  default     = "csi-disk"
}

variable "node_home_csi_size" {
  type        = string
  description = "Requested size for node /home/akernel CSI ephemeral volume."
  default     = "300Gi"
}

variable "kubeconfig_duration" {
  type        = number
  description = "Kubeconfig certificate duration in minutes when create_cluster=true."
  default     = 1440
}

variable "core_namespace" {
  type        = string
  description = "Namespace for akernel core release."
  default     = "akernel"
}

variable "master_image_repository" {
  type        = string
  description = "Image repository for the control-plane service."
  default     = ""
}

variable "master_image_tag" {
  type        = string
  description = "Image tag for the control-plane service."
  default     = ""
}

variable "node_image_repository" {
  type        = string
  description = "Image repository for akernel-node."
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

variable "master_elb_bandwidth_size" {
  type        = number
  description = "Bandwidth size (Mbit/s) for auto-created public load balancers."
  default     = 5
}

variable "master_elb_bandwidth_charge_mode" {
  type        = string
  description = "Bandwidth charge mode for auto-created ELB."
  default     = "traffic"
}

variable "master_elb_eip_type" {
  type        = string
  description = "EIP type for auto-created ELB."
  default     = "5_bgp"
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

variable "grafana_public_access" {
  type        = bool
  description = "Whether Grafana receives a public Huawei Cloud LoadBalancer."
  default     = true
}

variable "monitor_storage_class" {
  type        = string
  description = "StorageClass for Grafana/Prometheus PVCs."
  default     = "csi-disk"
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

variable "dragonfly_storage_class" {
  type        = string
  description = "StorageClass for each Dragonfly Seed PVC when local NVMe is disabled."
  default     = "csi-disk"
}

variable "dragonfly_seed_client_pvc_size" {
  type        = string
  description = "Capacity of each Dragonfly Seed PVC, separate from the CCE runtime disk."
  default     = "500Gi"
}

variable "dragonfly_seed_node_pool" {
  description = "Seed node pool for Dragonfly seed-client (storage-intensive, autoscaling)."
  type = object({
    enabled               = optional(bool, true)
    name                  = optional(string, "dragonfly-seed")
    size                  = optional(number, 3)
    min_size              = optional(number, 1)
    max_size              = optional(number, 10)
    flavor_id             = optional(string)
    system_disk_size      = optional(number)
    data_disk_enabled     = optional(bool, true)
    data_disk_size        = optional(number, 500)
    node_label_key        = optional(string, "node-role")
    node_label_value      = optional(string, "dragonfly-seed")
    taint_key             = optional(string, "dedicated")
    taint_value           = optional(string, "dragonfly-seed")
    taint_effect          = optional(string, "NoSchedule")
    mount_local_nvme      = optional(bool, false)
    local_nvme_mount_path = optional(string, "/mnt/dragonfly-seed")
  })
  default = {}

  validation {
    condition = !var.dragonfly_seed_node_pool.mount_local_nvme || (
      can(regex("^(/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)+$", var.dragonfly_seed_node_pool.local_nvme_mount_path))
    )
    error_message = "Use an absolute, non-root Seed NVMe mount path without a trailing slash or shell metacharacters."
  }
}

variable "dragonfly_server_node_pool" {
  description = "Server node pool for Dragonfly scheduler."
  type = object({
    enabled          = optional(bool, true)
    name             = optional(string, "dragonfly-server")
    size             = optional(number, 1)
    flavor_id        = optional(string)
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
  description = "Helm chart version for OpenKruise."
  default     = "1.8.3"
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
  description = "Additional YAML values files for core chart overrides. Each file content is appended to Helm values."
  default     = []
}

variable "monitor_values_override_files" {
  type        = list(string)
  description = "Additional YAML values files for monitor chart overrides. Each file content is appended to Helm values."
  default     = []
}

variable "grafana_admin_password" {
  type        = string
  description = "Grafana admin password. Leave empty to let the Helm chart generate one."
  default     = ""
  sensitive   = true
}

variable "akernel_env" {
  type        = string
  description = "Environment label for akernel monitoring (AKERNEL_ENV). Defaults to cluster_name if empty."
  default     = ""
}

variable "node_secret_create" {
  type        = bool
  description = "Whether to create akernel-secrets for node daemonset. Set false only if an existing secret already exists."
  default     = true
}

variable "oss_endpoint" {
  type        = string
  description = "OSS endpoint."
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
    pvc_size          = optional(string, "10Gi")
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

variable "adx_public_access" {
  type        = bool
  description = "Automatically provision a public Huawei Cloud ELB for ADX."
  default     = true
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
