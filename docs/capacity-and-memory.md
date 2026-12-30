# AKernel capacity and memory planning

Size an AKernel deployment around the application's retained sandboxes, actual
CPU/memory demand, active-call concurrency and lifecycle/connection activity.
The public SDK, deployment resource budgets and the underlying ADX runtime
each control a different part of that budget.

## Platform reference measurements

ADX retained **57,942 Running environments on 58 Workers and two utility nodes**
while executing lightweight Python commands across the complete population.
The nodes were homogeneous 32-vCPU/64-GiB machines.

| Target calls/s | Successful calls/s | Mean ms | P95 upper bound ms | P99 upper bound ms | Window | Errors |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| 500 | 499.783 | 26.649 | 27.693 | 59.582 | 600 s | 0 |
| 1,000 | 1,000.773 | 17.858 | 32.151 | 61.388 | 600 s | 0 |
| 3,000 | 2,996.340 | 23.145 | 49.319 | 69.865 | 600 s | 0 |

These are underlying-platform execution measurements from 2026-12-05.
Coordinator used source `a2c6de86aa43b277599aec91edeb78057aa5c746`; API,
adxlet and Ingress reused verified release binaries from
`1dbd3db35bacdc722112214a9988a429d37d72f7`. SDK was
`adx-environment 0.1.0rc3`, sandboxd was
`69e38e113025fd88722c758c70da8d9c6ab5015e`, and Coordinator used
System/glibc 2.39 with 60-second periodic reclamation enabled.
The deployment used same-AZ `ac9.8xlarge.2`, HCE3, cgroup v2, central scheduling,
hot local EROFS and ACL disabled. Requests were
10 mCPU/32 MiB per environment with configured 1-CPU/256-MiB limits. The measured
999-per-Worker density matched that network-pool configuration.

Use this as a platform reference when designing an AKernel qualification case.
An application's SDK path, image/runtime, connection model and workload are
part of its own end-to-end capacity result.

## Choose sandbox resources for the application

The [SDK resource contract](../sdk/python/README.md#resources-and-lifecycle)
defines `cpu` in millicores and `memory` in MiB, with independent `cpu_limit`
and `mem_limit`. The SDK defaults are 1,000 mCPU and 4,096 MiB; density-test
requests are a different workload configuration.

Set explicit resources for a measured business workload, for example:

```python
from akernel_sdk import Sandbox

with Sandbox(cpu=1000, memory=2048, cpu_limit=2000, mem_limit=4096) as sandbox:
    print(sandbox.commands.run("printf 'resource-check\\n'").stdout)
```

The context manager releases this temporary sandbox. Named creation can reuse
an existing successful sandbox and its saved allocation; inspect `get_info()`
when comparing a requested configuration with the retained one.

| Budget | AKernel entry point | Planning input |
| --- | --- | --- |
| Sandbox request | `Sandbox(cpu=..., memory=...)` | Scheduling allocation after the configured admission policy |
| Individual execution peak | `cpu_limit`, `mem_limit` | Actual guest/runtime consumption and burst duration |
| Cluster allocation | `ak resources` / SDK resources | Published capacity and reservation ledger |
| Control services | Helm/Terraform resource values | Coordinator, API/Ingress and Redis demand |
| Sandbox aggregate | sandboxd memory-parent policy | Effective cgroup/host memory and explicit reserve |
| Physical host | OS/runtime monitoring | System, kernel, image service, other Pods and peak concurrency |

`ak resources` reports scheduling allocations, not measured CPU or RSS.
Oversubscription is an explicit deployment choice: see
[resource oversubscription](../deploy/README.md#resource-oversubscription).
When enabled, the API derives requests from limits and the configured ratios;
existing sandboxes retain their saved allocation. Budget correlated peaks as
well as average consumption. With a 128 MiB effective request and a 256 MiB
`mem_limit` per sandbox, 512 sandboxes represent 64 GiB of scheduler reservations
and 128 GiB in combined memory limits. Budget host and runtime memory outside
those limits separately, and account for placement and per-node concurrency.

## Separate control-plane and worker sizing

Use [control-plane capacity and placement](../deploy/docs/control-plane-capacity.md)
for the opt-in production Helm profile, node placement and Redis storage
requirements. It owns the resource values; site overrides and cloud node sizes
remain independent inputs.

A separate ADX reference run retained 30,000 environments on 34 Workers plus
two utility nodes. With the System/glibc allocator and Coordinator periodic
reclamation disabled, the 1,200-second lightweight-command window achieved
998.832 successful calls/s against a target of 1,000 calls/s.

| Component | Configured CPU / memory cap | Mean CPU cores | Sampled RSS peak MiB |
| --- | --- | ---: | ---: |
| Coordinator | 16 / 16 GiB | 0.4869 | 1,757.59 |
| API 1 with embedded Ingress | 8 / 8 GiB | 0.0607 | 359.48 |
| API 2 with embedded Ingress | 8 / 8 GiB | 0.1133 | 341.16 |
| Redis | 2 / 24 GiB | 0.0152 | 281.37 |
| Generator Python process group | 16 / 16 GiB | 0.7313 | 677.48 |

That 2026-12-07/08 batch used source
`479fc548895b0be51fdb39b4fd7fa1a88c5ba5d3` and `adx-environment 0.1.0rc20`,
with the same SKU/kernel and warm-rootfs setup. API and embedded Ingress share
a process. CPU is an effective-sampling mean, RSS a sampled peak, and generator
RSS a logical process-group sum. These are reference observations, not chart
defaults or minimum production sizes.

Inspect actual runtime parents when budgeting execution memory. AKernel's
[deployment guide](../deploy/README.md) describes sandboxd's cgroup-v2 aggregate
memory policy and the explicit cloud-profile opt-in. Reserve host and
control-service memory separately; a Worker Pod limit covers only its own cgroup
scope, and the image service has an independent budget.

## Keep memory and lifecycle behavior predictable

| Application behavior | Recommended practice |
| --- | --- |
| Retained sandbox population | Track current state and explicitly release completed work |
| Bursts of create/delete or directory recovery | Bound concurrency, batch work and stagger recovery |
| Long-lived subscriptions and reverse tunnels | Reuse connections, consume responses promptly, close unused handles and back off reconnects |
| Large temporary task allocations | Bound per-sandbox peaks and aggregate in-flight memory |
| Completed work with elevated RSS | Compare state-holder counts, process memory and allocator reclamation over the same process lifetime |

For Coordinator allocator behavior, use the settings and metrics supported by
the pinned ADX release. Reclamation returns eligible allocator-free pages;
live directories and connection buffers have their own release conditions.
The deployed image/package manifests and effective service configuration are
the authority for available controls.

## Validate with the public AKernel path

Start with a representative sandbox and then a retained cohort. Measure both
current Running population and successful business operations. Separate warm
creation, cold-image acquisition, steady commands, file traffic and reverse
tunnel workloads, keeping their payload and connection models explicit.

Maintained workload building blocks include
[Create throughput](../sdk/python/benchmarks/create_throughput/README.md),
[resident/mixed pressure](../sdk/python/benchmarks/mixed_pressure.py) and
[verified reverse HTTP](../sdk/python/benchmarks/bench_tunnel.py). Choose their
parameters from the application's demand rather than treating a small smoke
test as a retained-capacity result.

Record actual throughput, latency, errors, operation coverage and generator
headroom alongside API/Ingress, Coordinator, Redis, node/runtime and host load.
Use the [troubleshooting guide](troubleshooting.md) to follow any change in the
business-visible result through those layers.
