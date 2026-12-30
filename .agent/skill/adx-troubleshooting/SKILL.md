---
name: adx-troubleshooting
description: Diagnose ADX Environment creation, scheduling, recovery, command/file forwarding, reverse tunnels, runtime exits, OOM, latency or control-plane memory growth. Use directly for ADX operations or as the shared platform workflow invoked by an AKernel troubleshooting skill.
---

# ADX troubleshooting

Follow this workflow against the identified deployment. It is self-contained:
an ADX source checkout is useful for deeper tracing but is not required for
operational diagnosis. Accept an upstream client's evidence handoff and reuse
already established target, identities and authorization.

## 1. Establish the operation and target

Resolve the endpoint/tenant, deployment mode, namespace/context or host, affected
Environment, failure window and requested action from existing task context.
Ask only for missing information that changes the target or next check. Record
package/image/runtime identity separately from this skill's source revision.
Use the deployed release's returned schema and capabilities; absent fields stay
unknown rather than becoming zero.

Keep the operation's `request_id`, `operation_id`, `environment_id`, `command_id`,
node/runtime ID and creation and assignment generations when supplied, plus
`code`, `retry`, `outcome` and the original client error. Begin with one
affected identity and a bounded time window.

## 2. Select the owning path

| Symptom | First evidence | Follow-up owner |
| --- | --- | --- |
| Authentication, TLS or wrong endpoint | Client policy, service entrypoint, tenant and returned rejection | API/Ingress before scheduling |
| Create queued or resources refused | Queue age, node admission/heartbeat, requested runtime and placement/resource rejection | Coordinator → adxlet |
| Runtime/readiness failure | Authoritative state, assigned node/runtime and readiness failure | adxlet → sandboxd/runtime → Execd |
| Command/file/port failure on a retained Environment | Command result, live state and route generation | Ingress → node Relay → Execd/user port |
| Reverse traffic fails | Connection/heartbeat, guest-originated request and matching upstream response | Execd → Relay → Ingress → TunnelClient/upstream |
| Growing memory or latency | Fixed population/concurrency, process identity and actual parent resources | Component owner, allocator or host/generator pressure |

Query authoritative lifecycle state before replaying a timed-out mutation.
On ADX, direct command and file reads can wake a paused Environment or count
as activity. If its lifecycle or idle timer must stay unchanged, use the
directory state and existing evidence. Preserve the returned `outcome` and
`retry` fields. Keep an ambiguous timeout or lost response unknown unless
authoritative evidence resolves it. `WAIT_TIMEOUT` ends the local wait.

Before waiting again or recovering a command, compare the original create
response's `creationGeneration` with the same tenant's current
`creation_generation` from `GET /api/instances?instance_id=...`. Require two
known, positive values that match. Missing, null or zero leaves continuity
unknown. The assignment
`generation` may change across a cross-node resume. A same-name recreation
changes the creation generation and can reuse the Environment ID and command ID.
A Running state or a create replay with `newlyCreated=false` alone does not
establish continuity. Python `Environment.get_info()` does not expose the
creation generation. If it differs or the available evidence cannot confirm
continuity, keep the original result unknown and hand the IDs and time window
to the platform operator.

A directory lookup can be cached, and command reads do not carry a lifetime
predicate. Check the creation generation before and after observing a command.
If recreation may overlap the observation or the view may be stale, require
platform evidence linking the command route or result to the original lifetime.

Within the same lifetime, command IDs can also be reused after the original
record and tombstone expire or the Execd registry is lost. If reuse is
possible, the retention window elapsed, or Execd changed, match the command's
original creation time or corroborate its result with operation-specific
evidence.

Once continuity is established, use a bounded wait such as `wait(timeout=30)`
on the original handle. Where recovery is supported, retrieve the handle with
`environment.commands.get(command_id)` using the original deployment and
client configuration. Keep the result unknown if the original lifetime or
command record cannot be verified.

After a lost resumable chunk response, use the acknowledged offset
only when native status finds the staged part for the original upload ID and
path. After a lost final upload or commit response, verify the current
destination content. Matching content confirms the file state. Preserve the
unknown commit outcome without evidence tied to that operation.

## 3. Collect the smallest useful evidence

Use existing authenticated SDK/API state queries. For supervisor status, use the
running role's resolved deployment file if available. For a file with
placeholders, match the role's startup environment and overrides so that status
uses the same `state_dir`. Set `ADX_DEPLOYMENT_CONFIG` to that file and run
`adxctl --config "$ADX_DEPLOYMENT_CONFIG" status`. Use `adxctl status` when the
role uses the CLI default under the same environment. On Kubernetes, select the
identified Pod and role container. Follow the first failure through component
logs and traces using request/trace IDs and Environment/generation. Start with
at most 200 log lines per relevant component and expand within the failure
window if needed.

Compare private monitoring summaries: API/Ingress result and in-flight counts,
Coordinator queue/directory/node freshness, Redis clients/memory/persistence,
adxlet/runtime usage and source-generator queues. Check metric freshness and
Collector/export errors before interpreting a flat or missing chart. Scope
per-Environment metrics to the affected case.

With SDK-only access, collect public state/errors and provide the compact
identity/time-window handoff to the deployment operator. Continue platform checks
only with available authorized access; do not infer private metrics or require
cluster credentials to complete customer-side triage.

For Linux resource pressure, bind `/proc/PID/cgroup` to the actual cgroup2 mount
and inspect leaf and ancestors: `memory.current`, `memory.max`, `memory.events`,
`cpu.stat`, `cpu.max` and PID limits. Compare counter deltas on the same cgroup
instance at each level. Record its mount and inode, and for Kubernetes record
the Pod UID, container ID and restart count. Use PID and start time for process
measurements. A Worker control Pod may not own the runtime parent; shared
runsc/Sentry RSS is not additive physical memory.

For socket pressure, include FD limits/counts, connection states and generator
local-port/TIME_WAIT headroom. For Redis, use bounded authenticated INFO and
latency/persistence observations; avoid full-state scans to diagnose a single
operation. Global command counters do not identify a caller or key.

## 4. Resolve memory ownership or execution pressure

For memory, first distinguish retained Environments/directories/history/queues/
connections from allocator-resident pages. Compare the same process through
steady work, lifecycle/connection changes and release conditions. Inspect
available allocator/state-holder metrics and periodic-reclaim completion/failure
counters. RSS alone neither proves a leak nor quantifies reclaimable bytes.

For an OOM hypothesis, check structured runtime failure when available and
correlate leaf, parent or host evidence with the affected runtime and time.
A kernel OOM record for the matching victim and cgroup can confirm the kill.
Exit 137 alone is insufficient.
For throughput, measure completed work and queue/dispatch lag while checking the
generator before assigning a platform bottleneck.

If ownership remains unclear, use a small isolated reproduction with matching
artifacts and native allocation sampling. Bound trace/profile duration and
storage; keep detailed capture off the ordinary high-load path.

## 5. Act and verify

Perform read-only checks by default. Continue a repair or isolated reproduction
within authorization already given; obtain permission only for actions outside
that scope. Do not erase state, restart components or delete retained workloads
merely to get a clean observation. Keep credentials and raw captures private.

For a source fix, identify the owning component and nearest regression, make the
smallest change and run its applicable checks. Then verify the original public
operation, current state and resource trend. Reconcile the original operation
first; repeat a side-effecting request only when that specific replay is safe
and authorized. A tunnel requires a verified guest request/response as well as
connection liveness. Memory cleanup distinguishes
stop-load, DELETE, physical zero, natural receipt expiry and same-process tail.

Report **component → finding → evidence → action → verification** concisely.
Separate a confirmed cause from a hypothesis and name only the next observation
needed for this case if blocked. Do not expand the customer response into a
catalog of unrelated investigations or unexecuted tests.

For release-specific source inspection, use `platform/api/http/error-contract.md`
from the deployed ADX revision. The ADX repository also has command and capacity
guides at `docs/deployment/troubleshooting.md` and
`docs/performance/sandbox-capacity.md` in revisions that include this guidance.
