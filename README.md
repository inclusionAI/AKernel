# AKernel: Programmable Datacenter-Scale Infrastructure for Agents

## Overview

**AKernel** (**A**gent **Kernel**) is a distributed kernel that combines the performance of [AFaaS](https://www.usenix.org/conference/osdi25/presentation/chai-xiaohu) with the Agent DX control and data plane, enabling **true "datacenter use"** — treating the entire datacenter as a programmable extension of your AI Agent.

Traditional infrastructure tools (IaC, Kubernetes-native platforms, multi-cloud Terraform, and vendor-specific CDKs) are designed for provisioning infrastructure, not operating it. They fall short for AI agents, RL training, and data pipelines that require runtime elasticity, dynamic workflows, and programmatic access to datacenter capabilities.

AKernel solves this with five key advantages:

### Datacenter Use: Unified Programming Interface

A single Python SDK (`akernel_sdk`) to programmatically control compute, networking, and storage — no YAML, no manual orchestration. Multi-language support is planned.

```python
from akernel_sdk import Sandbox

with Sandbox(cpu=2000, memory=4096) as sb:
    result = sb.commands.run("echo 'hello from AKernel'")
    print(result.stdout)
```

### One-Click Deployment: From Laptop to Multi-Cloud

One all-in-one image, multiple deployment targets — deploy in under 10 minutes:

| Mode | Target | Scale | Deploy Time |
|------|--------|-------|-------------|
| **Standalone** | Single machine | 1 node | ~1 min |
| **Private K8s** | On-premise cluster | 100 nodes | ~5 min |
| **Multi-Cloud** | Alibaba Cloud, Huawei Cloud, etc. | 100 nodes | ~10 min |

### Sandbox Isolation and Recovery

- **Sandbox isolation**: [gVisor](https://github.com/google/gvisor) by
  default, with [Kata Containers](https://github.com/kata-containers/kata-containers)
  and [Firecracker](https://github.com/firecracker-microvm/firecracker)
  available on KVM-capable nodes
- **Same-node recovery**: Checkpoint runsc and Firecracker workloads and reload
  the same logical sandbox

PVM is available as an opt-in `firecracker-pvm` runtime using matched OOT modules on an existing distribution host kernel, including an L1 without nested hardware virtualization. The [PVM integration guide](./deploy/pvm-runtime.md) covers module preparation, CPU/boot prerequisites, the PVM guest bundle, node configuration, and checkpoint compatibility.

### AI-Native Development and Operations

- **AI-contributed codebase**: Significant portions of AKernel code are authored by AI, enabling rapid iteration
- **AI-driven operations**: Cluster deployment, day-2 operations, and troubleshooting powered by AI agents
- **Agent-friendly**: Built as infrastructure that AI agents can programmatically control and reason about

### Full-Stack Observability

Built-in OpenTelemetry (OTEL) integration provides complete observability out of the box — not just resource management, but the full picture:

- **Metrics**: Prometheus-based collection for compute, networking, and sandbox performance
- **Dashboards**: Pre-configured Grafana dashboards for real-time cluster monitoring
- **Tracing & Logging**: End-to-end request tracing and centralized log aggregation

## Quick Start

### Quick Navigation

- [Python SDK and CLI](./sdk/python/README.md)
- 💡 [Examples](./sdk/python/examples/) - AKernel SDK examples and use cases
- 🏗️ [Architecture](#architecture) - System design and components
- 🚀 [Deployment](./deploy/README.md) - Installation and configuration guide

### Run Locally from Source

Run from the source checkout on Linux with native Docker. ARM64 and Apple Silicon OrbStack builds additionally require architecture-matched ADX archive URLs and checksums; see the [Standalone Guide](./deploy/standalone/README.md#runtime-selection).

```bash
make standalone && source "${AKERNEL_STANDALONE_DATA_DIR:-.akernel/standalone/data}/sdk-env.sh"
```

This builds and starts a runsc standalone instance. Use `make standalone-status` to inspect it and `make standalone-stop` after releasing its sandboxes. See the [Standalone Guide](./deploy/standalone/README.md) for prerequisites, SDK setup, and optional runtimes.

### Run Locally on Kubernetes

Run `make kind-build` then `make kind-up`, or supply an existing image with
`make kind-up KIND_IMAGE=<repository:tag>`. After server changes, run
`make kind-build && make kind-update` on the same cluster. See the
[kind guide](./deploy/kind/README.md) for setup, SDK tests and cleanup.

### Bootstrap a Cluster

AKernel provides guided Terraform deployment for Alibaba Cloud ACK and Huawei Cloud CCE. Clone the repository and prepare the cloud credentials before selecting one of the image options below.

The workflow requires Terraform, Docker, Helm, kubectl, Python 3, GNU Make, and cloud credentials with permission to create the required infrastructure. For Alibaba Cloud, export the credentials and region first:

```bash
git clone --recurse-submodules https://github.com/inclusionAI/AKernel.git
cd AKernel

export ALICLOUD_ACCESS_KEY="<your-access-key-id>"
export ALICLOUD_SECRET_KEY="<your-access-key-secret>"
export ALICLOUD_REGION="cn-hangzhou"
```

#### Option 1: Use the Official Image

Use the public AKernel image from Docker Hub:

```bash
make config VENDOR=aliyun \
  IMAGE_REPOSITORY=akerneldev/all-in-one \
  IMAGE_TAG=latest
make plan
```

#### Option 2: Build from Source

Configure a registry that your cluster can access, then build and push the all-in-one image before deployment:

```bash
make config VENDOR=aliyun \
  IMAGE_REPOSITORY=registry.example.com/akernel/all-in-one \
  IMAGE_TAG=your-release-tag
docker login registry.example.com
make build
make push
make plan
```

After reviewing the plan for your chosen option, run `make deploy` in a
private terminal. Review the Terraform changes at the apply prompt.
The deployment prints SDK exports including the administrator token.
Keep the output out of shared terminals and logs.

See the [Deployment Guide](./deploy/README.md) for prerequisites, cloud-specific
configuration, verification and cleanup, and the [Build Guide](./builder/README.md)
for image inputs and runtime profiles.

### Create a Sandbox

Install the Python SDK:

```bash
# PyPI
python -m pip install akernel-sdk

# Source
python -m pip install ./sdk/python
```

For release candidates and version selection, see
[SDK installation](sdk/python/README.md#install-and-configure).

AKernel SDK requires Python 3.10 or newer. Its ADX dependency is declared in
`sdk/python/pyproject.toml`. The ADX adapter uses
`adx_environment.Environment`; the public `akernel_sdk.Sandbox` API keeps its
existing names and behavior. Deploy the matching ADX Environment API before
using this SDK. Source installs and CI resolve the declared dependency from
PyPI.

For a remote deployment, set the server address and load the token from your protected configuration:

```bash
export AKERNEL_SERVER_ADDRESS="<your-akernel-server-address>"
export AKERNEL_TOKEN="$(cat /path/to/protected/token)"
```

For `make standalone`, use the [source startup commands](#run-locally-from-source).
The generated `sdk-env.sh` reads the protected token file.
Direct `start.sh` deployments use `sdk.env` and `token` in the selected data
directory (default `deploy/standalone/data/`).

For Terraform-managed Kubernetes, set `profile` to the name used for
deployment. In a private shell, load the exports only if the refresh succeeds.

```bash
profile=default
make print-env ENV="$profile" >/dev/null && source ".akernel/$profile/sdk.env"
```

Direct Helm deployments can read `admin-key` from
the `akernel-adx-tls` Secret. Keys are generated once and reused; see the
[deployment guide](./deploy/README.md#read-and-rotate-the-administrator-key) and
[standalone guide](./deploy/standalone/README.md#read-and-rotate-the-administrator-key)
for retrieval and rotation.

Use the SDK to create and interact with a sandbox:

```python
from akernel_sdk import Sandbox

with Sandbox(cpu=1000, memory=2048) as sandbox:
    result = sandbox.commands.run("echo 'hello from AKernel'")
    print(result.stdout)

    sandbox.files.write("/tmp/hello.txt", "hello from the SDK")
    print(sandbox.files.read("/tmp/hello.txt"))
```

Experimental gVisor sandboxes can request an exact NVIDIA GPU model:

```python
with Sandbox(xpu="gpu:l20:1") as sandbox:
    print(sandbox.commands.run("nvidia-smi -L").stdout)
```

GPU sandboxes require a compatible NVIDIA node and the gVisor `runsc`
runtime. `storage_mb` is measured in MiB and is supported by `runsc` and
Firecracker.

See the complete [basic usage example](./sdk/python/examples/basic_usage.py), the [sandbox runtime example](./sdk/python/examples/sandbox_runtime.py), and the other [SDK examples](./sdk/python/examples/) for more operations.

## Architecture

![AKernel architecture](./assets/akernel-architecture.svg)

### System Components

**Sandbox management**

Agent DX handles sandbox scheduling, lifecycle and request routing.

**Node-Level Infrastructure**
- **Sandbox runtimes**: gVisor by default; Kata Containers and Firecracker on
  KVM-capable nodes; and an explicitly enabled native Linux runc backend
- **sandboxd**: Sandbox lifecycle daemon with pluggable sandbox runtime integration
- **Execd**: the Agent DX runtime transport delivered through the
  [runtime bootstrap](./deploy/docs/runtime-rootfs-pinning.md#split-execd-bootstrap)
- **distill-fs**: Rust-based FUSE filesystem for lazy rootfs access, chunk caching, and deduplication; packaged from a static GitHub Release with its version and checksum pinned in AKernel

**Cluster-Wide Services**
- **ADX Ingress**: HTTPS control/PTY and HTTP sandbox-data entrypoints, exposed
  directly through a Kubernetes LoadBalancer Service
- **Object Storage**: Raw and Nydus rootfs images and read-only sandbox mounts
- **Cloud Provisioning**: Terraform modules for Alibaba Cloud ACK and Huawei Cloud CCE

### How It Works

1. **Agent Submits Workload**: Through unified API or SDK
2. **Scheduler Places Sandbox**: Selects a worker based on requested CPU,
   memory, storage, accelerator model, and available capacity
3. **Sandbox Created**: Prepares the rootfs and network and starts the selected sandbox runtime on the worker
4. **Workload Executes**: In secure, isolated sandboxes
5. **Resources Recycled**: Deletes the sandbox and returns its capacity to the cluster

## Roadmap

- [x] Kata Containers runtime on KVM-capable nodes
- [x] Firecracker microVM runtime on KVM-capable nodes
- [x] Optional native Linux runc runtime
- [x] Stateful sandbox network ACLs for CIDRs, domains, protocols, and ports
- [ ] Fork-based sandbox launch based on gVisor
- [x] Same-node checkpoint recovery for runsc and Firecracker
- [ ] Support for GKE and AWS
- [x] Cgroup v2 node support

## License

AKernel is licensed under the [Apache License 2.0](./LICENSE).
