mock_provider "huaweicloud" {}
mock_provider "helm" {}
mock_provider "local" {}
mock_provider "null" {}

variables {
  region                  = "cn-north-4"
  availability_zone       = "cn-north-4a"
  node_flavor_id          = "c6.large.2"
  node_pool_key_pair      = "test"
  master_image_repository = "example.org/akernel"
  master_image_tag        = "test"
  node_image_repository   = "example.org/akernel"
  node_image_tag          = "test"
  install_dragonfly       = true
}

run "cache_pvc" {
  command = plan
  assert {
    condition = (
      length(huaweicloud_cce_node_pool.dragonfly_seed[0].data_volumes) == 1 &&
      yamldecode(local.dragonfly_values).seedClient.persistence.storageClass == "csi-disk"
    )
    error_message = "CCE needs a separate cache PVC alongside the runtime disk."
  }
}

run "nvme_seed" {
  command = plan
  variables {
    dragonfly_seed_node_pool = {
      mount_local_nvme      = true
      local_nvme_mount_path = "/data/dragonfly"
      data_disk_enabled     = false
    }
  }
  assert {
    condition     = length(huaweicloud_cce_node_pool.dragonfly_seed[0].data_volumes) == 0
    error_message = "The seed opted out of the runtime disk."
  }
  assert {
    condition = (
      strcontains(huaweicloud_cce_node_pool.dragonfly_seed[0].postinstall, "mountpoint -q '/data/dragonfly' || exit 1") &&
      yamldecode(local.dragonfly_values).seedClient.persistence.hostPath.path == "/data/dragonfly/cache"
    )
    error_message = "Bootstrap and the Seed must use the same verified mount."
  }
}
