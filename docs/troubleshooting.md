# Troubleshooting AKernel

AI agents can start with the [AKernel troubleshooting skill](../.agent/skill/akernel-troubleshooting/SKILL.md).
It follows the customer-facing checks below and invokes the bundled
[ADX troubleshooting skill](../.agent/skill/adx-troubleshooting/SKILL.md) for
platform-owned issues. The bundled copy comes from `.agent/skill/adx-troubleshooting/`
in the [ADX repository](https://gitcode.com/openJiuwen/agent-dx).

For Codex named invocation, install both siblings in its user skill directory.
From the repository root, with no prior installation of these names:

```sh
mkdir -p "$HOME/.agents/skills"
cp -R .agent/skill/akernel-troubleshooting "$HOME/.agents/skills/"
cp -R .agent/skill/adx-troubleshooting "$HOME/.agents/skills/"
```

Start Codex and confirm both names in `/skills`. Then ask:
"Use `$akernel-troubleshooting` to investigate this sandbox's command timeout
and identify the next read-only check." See [Codex skill discovery](https://developers.openai.com/codex/skills/).
Other agents can read the `AGENTS.md` links directly.

Start with the public operation that failed, identify the sandbox and deployment,
then follow the owning layer. This keeps SDK, routing, scheduling, runtime and
application failures distinguishable while preserving the evidence needed for
recovery.

## Establish the client and deployment identity

Record the installed `akernel-sdk` and `adx-environment` versions, AKernel source
or image digest, runtime, server/gateway addresses, tenant and time window.
Use the [SDK connection contract](../sdk/python/README.md#install-and-configure)
for TLS and endpoint selection. The global SDK uses `AKERNEL_GATEWAY_ADDRESS`
for ports and tunnels and `AKERNEL_SERVER_ADDRESS` for commands and files. An
explicit `Client` uses `gateway_address=` for ports and tunnels when supplied,
and defaults to its API endpoint otherwise.

Reuse the failing request's sandbox or explicit `Client`. An explicit client
leaves the environment and global SDK/CLI defaults unchanged; use
`client.Sandbox.get_info(id)` and its inventory when the application uses it.
Only switch to the global SDK or CLI after confirming the same endpoint, tenant,
authentication and TLS context. In that confirmed CLI context:

```sh
ak --verify-tls --ca-file /path/to/public-ca.pem resources
ak --verify-tls --ca-file /path/to/public-ca.pem list
```

Use your deployment's public CA. Tenant keys and administrator keys can have
different inventory visibility. `ak resources` describes the scheduling ledger,
so pair it with measured resource usage when investigating pressure.

For one existing sandbox, use the same client's `get_info(id)` and its structured state
and failure details. Preserve the logical sandbox ID together with the backend
Environment, operation and request IDs when present. Use this directory lookup
and existing evidence if the sandbox's lifecycle or idle timer must stay
unchanged. On ADX, direct command and file reads can wake a paused sandbox or
count as activity.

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

With SDK-only access, complete these public checks and pass the IDs, time window
and error/state evidence to the deployment operator. Continue the following
private deployment checks only with available authorized access.

## Inspect the deployment without replacing it

For source standalone deployments, use the Docker context and profile of the
incident. From the repository root, run `make standalone-status` with the same
absolute `AKERNEL_STANDALONE_DATA_DIR` used to launch the deployment if it was
overridden. The [standalone guide](../deploy/standalone/README.md) describes the
profile state. Set `NODE_CONTAINER_ID` to the full ID in
`containers["akernel-node"]` in the profile's `source-state.json` (under
`.akernel/standalone/data` by default). If the recorded container is absent,
use retained logs for the affected container.

```sh
docker inspect --format '{{.Id}} {{.Config.Image}} {{.State.Status}} {{.State.OOMKilled}}' \
  "${NODE_CONTAINER_ID:?set the recorded container ID}" &&
docker logs --tail 200 --timestamps "$NODE_CONTAINER_ID"
```

For Kubernetes, select the intended context and namespace explicitly:

```sh
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get pods \
  -l 'app in (akernel-adx-coordinator,akernel-adx-ingress-api)' -o wide
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get events --field-selector type=Warning --sort-by=.lastTimestamp
```

Use the request or trace ID and the failure window to locate the serving Pod in
logs or traces. If its identity is unknown, check bounded **component** logs
from each candidate replica for that window. The supervisor stream can help
identify startup or restart events. Set `COORDINATOR_POD` and `INGRESS_API_POD`
to the exact Pod names for the roles involved. Set `FAILURE_START` to the start
of the window as an RFC 3339 timestamp.

```sh
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" logs "$COORDINATOR_POD" -c coordinator \
  --since-time="$FAILURE_START" --tail=200 --timestamps
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" logs "$INGRESS_API_POD" -c ingress-api \
  --since-time="$FAILURE_START" --tail=200 --timestamps
```

These commands show up to the latest 200 lines of the current container since
`FAILURE_START`. Add `--previous` to `kubectl logs` only if the immediately
previous container in that Pod handled the incident. Verify against the
failure time and container identity. For an older instance, a replaced Pod,
or a tail that misses the incident, query retained logs by request/trace ID
and both ends of the failure window. Scope the query to the cluster, `adx_env`,
namespace and Pod name. Use Pod UID, container ID, restart count, node and
image ID when correlating Kubernetes samples across restarts.

Each eligible execution node should have its ready `akernel-node` Pod. A ready
control Pod establishes process health; an actual SDK operation checks the
business path.

`kubectl logs` shows the `adxctl` supervisor stream. Read component files from the
same Pod and container. `kubectl exec` accesses the current container. After a
restart, use its component files for the incident only if a shared log volume
retained the affected instance's records and the timestamps match. Otherwise
use retained telemetry. With embedded Ingress, the API Server and Ingress
write to `apiserver.log`. If your configuration launches a separate `ingress` service,
check `ingress.log` in the role's `state_dir/logs` for forwarding and tunnel
issues. These examples use the chart's role paths:

```sh
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" exec "$COORDINATOR_POD" -c coordinator -- \
  tail -n 200 /home/akernel/adx/run/coordinator/logs/coordinator.log
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" exec "$INGRESS_API_POD" -c ingress-api -- \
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
PID and start time across steady work, lifecycle changes, connection changes
and cleanup. Track RSS/PSS and actual parent-cgroup memory alongside state-holder
counts and allocator observations when available. Compare counters on the same
cgroup instance, and record Pod UID, container ID and restart count to identify
restarts.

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

After a targeted change, reconcile the original operation and check retained
sandbox state, resource pressure and error rate. A `WAIT_TIMEOUT` only ends
the local wait. Before observing the command again, check that the original
sandbox lifetime still owns it. A same-name recreation can reuse the sandbox
and command IDs, and `Sandbox.get_info()` does not expose creation generation.
Use the [bundled ADX lifetime checks](../.agent/skill/adx-troubleshooting/SKILL.md)
when platform evidence is available. When continuity is uncertain, preserve
the original result as unknown and hand the sandbox/command IDs and failure
window to the operator. Even within the same lifetime, an expired command
record or lost Execd registry can allow the command ID to be reused. When
reuse is possible, request evidence tied to the original command before
attributing a result.

When continuity is established, wait on the original handle within a bounded
deadline or use `sandbox.commands.connect(command_id).wait(timeout=30)`
through the original client. Recheck lifetime before attributing the result.
For unknown outcomes, preserve operation identity and follow the retry
directive. After a lost
resumable chunk response, check the acknowledged offset only if you have the
original upload identity and status confirms that its staged part still exists.
For eligible resumable uploads, the public SDK's `copy_from_local()` handles
chunk offsets internally. After a lost final upload or commit response, verify
the current destination content.
Keep the original result unknown without evidence tied to that operation.
Repeat a side-effecting operation only when that specific replay is safe and
authorized.
Expand coverage after this targeted check succeeds. An actionable report contains
the operation and IDs, version/image identities, time window, redacted error and
logs, resource/state evidence, reproduction steps and the observed recovery result.
