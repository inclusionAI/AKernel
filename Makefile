# Copyright (c) 2026 Ant Group Corporation.
#
# SPDX-License-Identifier: Apache-2.0

SHELL := /bin/bash

VENDOR ?= aliyun
ENV ?= default
IMAGE_TAG ?=
IMAGE_REPOSITORY ?=
FORCE ?= 0
NON_INTERACTIVE ?= 0
REGION ?=
CLUSTER_NAME ?=
ZONE_IDS ?=
AVAILABILITY_ZONE ?=
VSWITCH_CIDRS ?=
NODE_POOL_SIZE ?=
NODE_POOL_INSTANCE_TYPES ?=
NODE_FLAVOR_ID ?=
NODE_POOL_KEY_NAME ?=
NODE_POOL_LOGIN_PASSWORD ?=
ACR_NAMESPACE ?=
MONITOR_STORAGE_CLASS ?=
INSTALL_MONITOR ?=
INSTALL_DRAGONFLY ?=
NODE_IMAGE_PULL_MODE ?=
CHUNK_DB_SIZE ?=
SANDBOX_MEMORY_LIMIT_ENABLED ?=
COORDINATOR_RECLAIM_INTERVAL_SECONDS ?=
SANDBOX_MEMORY_TOTAL_RESERVE ?=
JUICEFS_ENABLED ?= false
JUICEFS_STORAGE_CLASS ?=
JUICEFS_CACHE_MIB ?= 4096
JUICEFS_CACHE_HOST_PATH ?=
JUICEFS_CACHE_LARGE_WRITE ?= true
CHECKPOINT_STORAGE_HOST_PATH ?=
CHECKPOINT_STORAGE_EXISTING_CLAIM ?=
ENABLE_RUNC ?=
SCHEDULE_PLACEMENT_POLICY ?=
GRAFANA_PUBLIC_ACCESS ?=
GRAFANA_ADMIN_PASSWORD ?=

.PHONY: help
help:
	@echo "AKernel helper targets"
	@echo
	@echo "  VENDOR defaults to aliyun."
	@echo
	@echo "  make check                         Check required local tools"
	@echo "  make config                        Create .akernel/default config"
	@echo "  make config ENV=<name>             Create or update a named config"
	@echo "  make config FORCE=1                Overwrite an existing config without prompting"
	@echo "  make config NON_INTERACTIVE=1 ...  Generate config from Make variables"
	@echo "  make config INSTALL_DRAGONFLY=true Enable optional P2P image distribution"
	@echo "  make config NODE_IMAGE_PULL_MODE=direct Use direct registry pulls on new ACK workers"
	@echo "  make config ENABLE_RUNC=true       Build and register the optional runc runtime"
	@echo "  make config SANDBOX_MEMORY_LIMIT_ENABLED=true SANDBOX_MEMORY_TOTAL_RESERVE=16GiB Opt into a qualified cgroup v2 sandbox budget"
	@echo "  make config COORDINATOR_RECLAIM_INTERVAL_SECONDS=0 Disable periodic Coordinator reclamation"
	@echo "  make config JUICEFS_ENABLED=true JUICEFS_STORAGE_CLASS=... Deploy JuiceFS/PostgreSQL/Ceph"
	@echo "  make config CHECKPOINT_STORAGE_HOST_PATH=/srv/shared Use an existing AFS/JuiceFS mount"
	@echo "  make config SCHEDULE_PLACEMENT_POLICY=binpack Use compact scheduling"
	@echo "  make build IMAGE_TAG=<tag>          Build the all-in-one image"
	@echo "  make build BUILDER=podman           Build both images locally with Podman"
	@echo "  make standalone                    Build current source and start local runsc"
	@echo "  make standalone-status             Show local source profile health"
	@echo "  make standalone-stop               Stop a drained local source profile"
	@echo "  make kind-create                   Prepare a disposable kind node (optional)"
	@echo "  make kind-build                    Build and export a local development image"
	@echo "  make kind-up                       Install the local build or KIND_IMAGE=<repo:tag>"
	@echo "  make kind-update                   Roll out the latest kind-build on the same cluster"
	@echo "  make kind-test                     Test sandbox commands and files through the SDK"
	@echo "  make kind-down                     Delete the local AKernel kind cluster"
	@echo "  make kind-down-force               Discard all workloads without checking sandbox inventories"
	@echo "  make deploy-kind-test              Test kind helpers and render the chart offline"
	@echo "  make build AKERNEL_ENABLE_KATA=false Exclude the optional Kata payload"
	@echo "  make build AKERNEL_ENABLE_FIRECRACKER=false Exclude Firecracker"
	@echo "  make build AKERNEL_ENABLE_RUNC=true Include the optional runc payload"
	@echo "  make build AKERNEL_TARGETARCH=arm64 AKERNEL_ENABLE_KATA=false AKERNEL_ENABLE_FIRECRACKER=false AKERNEL_ENABLE_RUNC=true Build native arm64 runc image"
	@echo "  make versions                       Show locally selected component versions"
	@echo "  make push                          Push the configured all-in-one image"
	@echo "  make plan                          Terraform plan"
	@echo "  make deploy                        Terraform apply"
	@echo "  make token                         Read the deployed ADX administrator API key"
	@echo "  make print-env                     Print SDK environment exports"
	@echo "  make sdk-check                     Lint, type-check, and test the Python SDK"
	@echo "  make deploy-script-check           Check deployment script syntax"
	@echo "  make deploy-ack-image-pull-test     Test ACK image-pull bootstrap without cloud access"
	@echo "  make deploy-standalone-test        Test standalone deployment helpers"
	@echo "  make standalone-source-test       Build, SDK-test and stop a fresh local profile"
	@echo "  make build-helper-test             Test image-build helpers without Docker"
	@echo "  make e2e                           Run the basic SDK e2e example"
	@echo "  make destroy                       Destroy cloud resources"

.PHONY: check
check:
	@./deploy/scripts/check-prereqs.sh --vendor "$(VENDOR)"

.PHONY: config
config:
	@args=(--vendor "$(VENDOR)" --env "$(ENV)"); \
	if [[ "$(FORCE)" == "1" ]]; then args+=(--force); fi; \
	if [[ "$(NON_INTERACTIVE)" == "1" ]]; then args+=(--non-interactive); fi; \
	if [[ -n "$(REGION)" ]]; then args+=(--region "$(REGION)"); fi; \
	if [[ -n "$(CLUSTER_NAME)" ]]; then args+=(--cluster-name "$(CLUSTER_NAME)"); fi; \
	if [[ -n "$(ZONE_IDS)" ]]; then args+=(--zone-ids "$(ZONE_IDS)"); fi; \
	if [[ -n "$(AVAILABILITY_ZONE)" ]]; then args+=(--availability-zone "$(AVAILABILITY_ZONE)"); fi; \
	if [[ -n "$(VSWITCH_CIDRS)" ]]; then args+=(--vswitch-cidrs "$(VSWITCH_CIDRS)"); fi; \
	if [[ -n "$(NODE_POOL_SIZE)" ]]; then args+=(--node-pool-size "$(NODE_POOL_SIZE)"); fi; \
	if [[ -n "$(NODE_POOL_INSTANCE_TYPES)" ]]; then args+=(--node-pool-instance-types "$(NODE_POOL_INSTANCE_TYPES)"); fi; \
	if [[ -n "$(NODE_FLAVOR_ID)" ]]; then args+=(--node-flavor-id "$(NODE_FLAVOR_ID)"); fi; \
	if [[ -n "$(NODE_POOL_KEY_NAME)" ]]; then args+=(--node-pool-key-name "$(NODE_POOL_KEY_NAME)"); fi; \
	if [[ -n "$(NODE_POOL_LOGIN_PASSWORD)" ]]; then args+=(--node-pool-login-password "$(NODE_POOL_LOGIN_PASSWORD)"); fi; \
	if [[ -n "$(ACR_NAMESPACE)" ]]; then args+=(--acr-namespace "$(ACR_NAMESPACE)"); fi; \
	if [[ -n "$(MONITOR_STORAGE_CLASS)" ]]; then args+=(--monitor-storage-class "$(MONITOR_STORAGE_CLASS)"); fi; \
	if [[ -n "$(IMAGE_REPOSITORY)" ]]; then args+=(--image-repository "$(IMAGE_REPOSITORY)"); fi; \
	if [[ -n "$(IMAGE_TAG)" ]]; then args+=(--image-tag "$(IMAGE_TAG)"); fi; \
	if [[ -n "$(INSTALL_MONITOR)" ]]; then args+=(--install-monitor "$(INSTALL_MONITOR)"); fi; \
	if [[ -n "$(INSTALL_DRAGONFLY)" ]]; then args+=(--install-dragonfly "$(INSTALL_DRAGONFLY)"); fi; \
	if [[ -n "$(NODE_IMAGE_PULL_MODE)" ]]; then args+=(--node-image-pull-mode "$(NODE_IMAGE_PULL_MODE)"); fi; \
	if [[ -n "$(CHUNK_DB_SIZE)" ]]; then args+=(--chunk-db-size "$(CHUNK_DB_SIZE)"); fi; \
	if [[ -n "$(SANDBOX_MEMORY_LIMIT_ENABLED)" ]]; then args+=(--sandbox-memory-limit-enabled "$(SANDBOX_MEMORY_LIMIT_ENABLED)"); fi; \
	if [[ -n "$(SANDBOX_MEMORY_TOTAL_RESERVE)" ]]; then args+=(--sandbox-memory-total-reserve "$(SANDBOX_MEMORY_TOTAL_RESERVE)"); fi; \
	if [[ -n "$(COORDINATOR_RECLAIM_INTERVAL_SECONDS)" ]]; then args+=(--coordinator-reclaim-interval-seconds "$(COORDINATOR_RECLAIM_INTERVAL_SECONDS)"); fi; \
	args+=(--juicefs-enabled "$(JUICEFS_ENABLED)"); \
	args+=(--juicefs-cache-mib "$(JUICEFS_CACHE_MIB)" --juicefs-cache-large-write "$(JUICEFS_CACHE_LARGE_WRITE)"); \
	if [[ -n "$(JUICEFS_CACHE_HOST_PATH)" ]]; then args+=(--juicefs-cache-host-path "$(JUICEFS_CACHE_HOST_PATH)"); fi; \
	if [[ -n "$(JUICEFS_STORAGE_CLASS)" ]]; then args+=(--juicefs-storage-class "$(JUICEFS_STORAGE_CLASS)"); fi; \
	if [[ -n "$(CHECKPOINT_STORAGE_HOST_PATH)" ]]; then args+=(--checkpoint-storage-host-path "$(CHECKPOINT_STORAGE_HOST_PATH)"); fi; \
	if [[ -n "$(CHECKPOINT_STORAGE_EXISTING_CLAIM)" ]]; then args+=(--checkpoint-storage-existing-claim "$(CHECKPOINT_STORAGE_EXISTING_CLAIM)"); fi; \
	if [[ -n "$(ENABLE_RUNC)" ]]; then args+=(--enable-runc "$(ENABLE_RUNC)"); fi; \
	if [[ -n "$(SCHEDULE_PLACEMENT_POLICY)" ]]; then args+=(--schedule-placement-policy "$(SCHEDULE_PLACEMENT_POLICY)"); fi; \
	if [[ -n "$(GRAFANA_PUBLIC_ACCESS)" ]]; then args+=(--grafana-public-access "$(GRAFANA_PUBLIC_ACCESS)"); fi; \
	if [[ -n "$(GRAFANA_ADMIN_PASSWORD)" ]]; then args+=(--grafana-admin-password "$(GRAFANA_ADMIN_PASSWORD)"); fi; \
	./deploy/scripts/configure.sh "$${args[@]}"

.PHONY: build
build:
	@args=(--env "$(ENV)" --builder "$${BUILDER-docker}"); \
	if [[ -n "$(IMAGE_REPOSITORY)" ]]; then args+=(--repository "$(IMAGE_REPOSITORY)"); fi; \
	if [[ -n "$(IMAGE_TAG)" ]]; then args+=(--tag "$(IMAGE_TAG)"); fi; \
	./deploy/scripts/build-image.sh "$${args[@]}"

.PHONY: versions
versions:
	@./deploy/scripts/build-image.sh --print-component-versions

.PHONY: standalone standalone-status standalone-stop
standalone:
	@python3 deploy/standalone/manage.py up

standalone-status:
	@python3 deploy/standalone/manage.py status

standalone-stop:
	@python3 deploy/standalone/manage.py stop

.PHONY: kind-create kind-build kind-up kind-update kind-test kind-down kind-down-force deploy-kind-test
kind-create kind-build kind-up kind-update kind-test kind-down:
	@python3 deploy/kind/manage.py $(@:kind-%=%)

kind-down-force:
	@python3 deploy/kind/manage.py down --force

deploy-kind-test:
	@python3 -m unittest discover -s deploy/kind -p 'test_*.py'

.PHONY: push
push:
	@if [[ "$${BUILDER-docker}" != docker ]]; then echo "make push uses Docker only. Use podman push for Podman images." >&2; exit 1; fi
	@./deploy/scripts/push-image.sh --vendor "$(VENDOR)" --env "$(ENV)"

.PHONY: plan
plan:
	@./deploy/scripts/deploy.sh --vendor "$(VENDOR)" --env "$(ENV)" --plan

.PHONY: deploy
deploy:
	@./deploy/scripts/deploy.sh --vendor "$(VENDOR)" --env "$(ENV)" --apply

.PHONY: token
token:
	@./deploy/scripts/get-adx-admin-key.sh \
		--vendor "$(VENDOR)" \
		--env "$(ENV)" \
		--print-export \
		--write-file ".akernel/$(ENV)/token"

.PHONY: print-env
print-env:
	@./deploy/scripts/print-sdk-env.sh --vendor "$(VENDOR)" --env "$(ENV)"

.PHONY: e2e
e2e:
	@./deploy/scripts/run-e2e.sh --env "$(ENV)"

.PHONY: sdk-test
sdk-test:
	@PYTHONPATH=sdk/python python3 -m unittest discover \
		-s sdk/python/tests/unit -t sdk/python -v
	@PYTHONPATH=sdk/python python3 -m unittest discover \
		-s sdk/python/benchmarks/tests -v
	@PYTHONPATH=sdk/python python3 -m unittest discover -s builder/dind -v

.PHONY: sdk-check
sdk-check: sdk-test
	@python3 -m ruff check --config sdk/python/pyproject.toml builder/dind
	@set -e; \
	cd sdk/python; \
	python3 -m ruff check akernel_sdk tests benchmarks; \
	python3 -m mypy akernel_sdk ../../builder/dind/runner.py

.PHONY: deploy-script-check
deploy-script-check:
	@set -euo pipefail; \
	while IFS= read -r -d '' script; do \
		bash -n "$$script"; \
	done < <(git ls-files -z -- 'deploy/**/*.sh'); \
	while IFS= read -r -d '' template; do \
		if ! bash -n <( \
			sed \
				-e '/^[[:space:]]*%{.*}[[:space:]]*$$/d' \
				-e 's/[$$][$$]/$$/g' \
				"$$template" \
		); then \
			echo "Invalid shell template syntax: $$template" >&2; \
			exit 1; \
		fi; \
	done < <(git ls-files -z -- 'deploy/**/*.sh.tftpl'); \
	git ls-files -z -- 'deploy/**/*.py' | \
		xargs -0 -r python3 -c \
		'import pathlib, sys; [compile(pathlib.Path(path).read_bytes(), path, "exec") for path in sys.argv[1:]]'

.PHONY: deploy-ack-image-pull-test
deploy-ack-image-pull-test:
	@command -v terraform >/dev/null || { echo "Terraform is required for ACK image-pull contract tests" >&2; exit 1; }
	@python3 deploy/scripts/test_configure.py
	@python3 deploy/terraform/aliyun/tests/test_node_image_pull.py
	@python3 deploy/terraform/test_node_image_pull_terraform.py

.PHONY: deploy-standalone-test
deploy-standalone-test:
	@python3 -m unittest discover -s deploy/standalone -p 'test_*.py'

.PHONY: deploy-dragonfly-test
deploy-dragonfly-test:
	@python3 deploy/terraform/test_dragonfly.py

.PHONY: deploy-adx-contract-test
deploy-adx-contract-test:
	@command -v terraform >/dev/null || { echo "Terraform is required for ADX deployment contract tests" >&2; exit 1; }
	@python3 deploy/terraform/test_adx_contract.py
	@python3 deploy/terraform/test_huawei_nodepool_upgrade.py

.PHONY: build-helper-test
build-helper-test:
	@python3 builder/scripts/test_control_release.py
	@python3 builder/scripts/test-build-image.py
	@python3 builder/scripts/test_e2b_runtime.py
	@python3 builder/scripts/test-apt-mirror.py
	@python3 builder/scripts/test-apt-get-update.py
	@python3 builder/scripts/test-elf-arch.py

.PHONY: standalone-source-test
standalone-source-test:
	@bash deploy/standalone/test-source.sh

.PHONY: destroy
destroy:
	@args=(--vendor "$(VENDOR)" --env "$(ENV)"); \
	if [[ "$(AUTO_APPROVE)" == "1" ]]; then args+=(--yes); fi; \
	./deploy/scripts/destroy.sh "$${args[@]}"
