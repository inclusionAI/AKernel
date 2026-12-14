# Troubleshooting AKernel

AI agents can start with the [AKernel troubleshooting skill](../.agent/skill/akernel-troubleshooting/SKILL.md).
It follows the customer-facing checks below and invokes the bundled
[ADX troubleshooting skill](../.agent/skill/adx-troubleshooting/SKILL.md) for
platform-owned issues. The packaged ADX copy records its upstream revision and
file digests; customers do not need a separate ADX checkout to use the workflow.

For example, ask: "Use `$akernel-troubleshooting` to investigate this sandbox's
command timeout and identify the next read-only check." To use the skills outside
this checkout, install both `.agent/skill/akernel-troubleshooting` and
`.agent/skill/adx-troubleshooting` as sibling skill folders in the agent's skill
directory. The consistency helper works from that relocated bundle as well.

Start with the public operation that failed, identify the sandbox and deployment,
then follow the owning layer. This keeps SDK, routing, scheduling, runtime and
application failures distinguishable while preserving the evidence needed for
recovery.

## Establish the client and deployment identity

Record the installed `akernel-sdk` and `adx-environment` versions, AKernel source
or image digest, runtime, server/gateway addresses, tenant and time window.
Use the [SDK connection contract](../sdk/python/README.md#install-and-configure)
for TLS and endpoint selection. `AKERNEL_GATEWAY_ADDRESS` changes port/tunnel
routing; command/file traffic still uses `AKERNEL_SERVER_ADDRESS`.

Read the resource directory and inventory through the same authenticated endpoint:

```sh
ak --verify-tls --ca-file /path/to/public-ca.pem resources
ak --verify-tls --ca-file /path/to/public-ca.pem list
```

Use your deployment's public CA. Tenant keys and administrator keys can have
different inventory visibility. `ak resources` describes the scheduling ledger,
so pair it with measured resource usage when investigating pressure.

For one existing sandbox, use `Sandbox.get_info(id)` and its structured state
and failure details. Preserve the logical sandbox ID together with the backend
Environment, operation and request IDs when present. Querying an existing
identity is preferable to creating another sandbox to infer the first result.

## Classify the public result

The [backend error contract](../sdk/python/README.md#backend-errors) preserves
`code`, `retry`, `outcome`, `status_code`, `request_id`, `operation_id` and
`environment_id`, with scheduling, readiness and runtime details when supplied.

| Observation | Next check |
| --- | --- |
| Authentication/TLS or endpoint failure | Selected address, CA policy, key/tenant and the deployed entrypoint |
| Create waits or resource refusal | `ak resources`, runtime eligibility, placement, queue age and node admission |
| Create/readiness failure | Image/runtime initialization and application probe result |
| Command nonzero exit | Command stdout/stderr and sandbox state; a command failure is not itself sandbox termination |
| Forwarding or file/PTY failure | API/Ingress route, node Relay and Execd, retaining the original sandbox identity |
| Confirmed runtime OOM/failure | Structured directory failure plus guest/parent limits, host pressure and matching timestamps |

An incomplete response can have `outcome="unknown"`. Follow the returned
retry policy and retain operation identity; a fresh create or replay of a
side-effecting command is a new business action. The final structured result
governs recovery even when `first_error` preserves an earlier attempt.

## Inspect the deployment without replacing it

For source standalone deployments:

```sh
make standalone-status
docker inspect --format '{{.Id}} {{.Config.Image}} {{.State.Status}} {{.State.OOMKilled}}' akernel-node
docker logs --tail 200 --timestamps akernel-node
```

The [standalone guide](../deploy/standalone/README.md) describes the profile's
recorded image/container identity and persistent data directory. Use that
identity before reading a container with a reused name.

For Kubernetes, select the intended context and namespace explicitly:

```sh
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get pods -o wide
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get events --field-selector type=Warning --sort-by=.lastTimestamp
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" logs deployment/akernel-adx-coordinator --tail=200 --timestamps
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" logs deployment/akernel-adx-ingress-api --tail=200 --timestamps
```

Use Pod UID, restart count, node and image ID to separate samples across restarts.
Each eligible execution node should have its ready `akernel-node` Pod. A ready
control Pod establishes process health; an actual SDK operation checks the
business path.

`kubectl logs` shows the `adxctl` supervisor stream. Component logs are under the
role's `state_dir/logs`, for example:

```sh
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" exec deployment/akernel-adx-coordinator -- \
  tail -n 200 /home/akernel/adx/run/coordinator/logs/coordinator.log
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" exec deployment/akernel-adx-ingress-api -- \
  tail -n 200 /home/akernel/adx/run/ingress-api/logs/apiserver.log
```

See [deployment verification](../deploy/README.md#verify-the-deployment) for
Redis reachability and the current service layout. Keep credentials in protected
profile/Secret files; share redacted log/config excerpts rather than complete
environment or Secret dumps.

## Follow logs, traces and component resources

| Layer | Useful evidence |
| --- | --- |
| SDK/client | Package versions, structured error, operation IDs, client concurrency and connection reuse |
| API/Ingress | Request result, route, request/trace ID, latency, active connections, CPU and FD pressure |
| Coordinator | Queue age, placement/admission, node heartbeat, directory/subscription counts and memory |
| Redis | Authentication/reachability, dataset versus RSS, connected/blocked clients and persistence latency |
| Node/Relay/runtime | adxlet state, route/stream generation, sandboxd/runtime identity, Execd result and cgroup events |
| Host and image/storage services | Available memory, CPU throttling, disk/IO/network, PID/FD limits and image acquisition |

The optional monitor chart provides Prometheus, Grafana, Loki and Tempo.
Correlate the selected deployment's labels and request/trace IDs across metrics,
logs and traces. Check Collector health, scrape freshness and export queues
alongside application metrics. Per-sandbox detail is useful for targeted
investigation; keep routine scraping and detailed sampling at appropriate scales.

## Check reverse traffic through the complete path

A reverse HTTP request starts in the sandbox and reaches the SDK host through
Execd, node forwarding, Ingress and the SDK TunnelClient before contacting the
configured upstream. Verify:

1. The expected server/gateway addresses and one active reverse tunnel for the sandbox.
2. Application-level heartbeat/connection continuity and reconnect rate.
3. A guest-originated request that returns the expected upstream body.
4. Client-side FD/local-port limits, upstream latency and SDK-host CPU/memory.

The [reverse-tunnel API](../sdk/python/README.md#reverse-tunnels) and
[verified HTTP benchmark](../sdk/python/benchmarks/bench_tunnel.py) provide the
public path. A connected WebSocket and a successful business response are
separate observations.

## Investigate memory with a fixed workload

Keep sandbox population, payload and concurrency explicit. Compare the same
process/Pod identity across steady work, lifecycle changes, connection changes
and cleanup. Track RSS/PSS and actual parent-cgroup memory alongside state-holder
counts and allocator observations when available.

Live sandboxes, directories and connection buffers have release conditions;
the allocator can retain pages after objects are freed. Use release-supported
reclamation controls for the latter, and reduce unnecessary churn or retained
clients for the former. For deeper ownership analysis, use a small isolated
reproducer with matching ADX/runtime artifacts and native allocation sampling.

Evaluate cleanup after authoritative physical zero and natural receipt expiry,
under the same control-process identity. See
[capacity and memory planning](capacity-and-memory.md) for allocation scopes
and business usage recommendations.

## Verify recovery and prepare a report

After a targeted change, repeat the failing public operation and check retained
sandbox state, resource pressure and error rate. Expand coverage only after the
small check succeeds. An actionable report contains the operation and IDs,
version/image identities, time window, redacted error and logs, resource/state
evidence, reproduction steps and the observed recovery result.
