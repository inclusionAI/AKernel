---
name: akernel-troubleshooting
description: Help AKernel customers diagnose SDK errors, sandbox creation/resource problems, command/file/PTY failures, reverse tunnels, deployment health or memory/latency growth. Start at the public Sandbox API and hand platform-owned evidence to the bundled ADX troubleshooting skill.
---

# AKernel customer troubleshooting

Use this as the customer entry point. Start with the existing sandbox and public
SDK/deployment interfaces. For ADX-owned evidence, load and follow the bundled
[ADX troubleshooting skill](../adx-troubleshooting/SKILL.md); reuse its workflow
instead of inventing a second platform diagnosis procedure.

## 1. Identify the customer-visible failure

Resolve the endpoint/tenant, standalone or Kubernetes target, affected sandbox,
time window and requested action from existing context. Ask only for missing
information needed for the next check. Record SDK/dependency versions and image/
package/runtime identities without printing keys or protected profile contents.

Inspect the original error and its `code`, `retry`, `outcome`, request/operation/
Environment IDs and failure details. Record command exit/stdout/stderr separately
from sandbox state. Use the same authenticated endpoint and tenant throughout.

## 2. Check the public and deployment boundaries

Use bounded read-only checks. In a source checkout, `docs/troubleshooting.md`
provides detailed commands; the following checks also work from an installed
client and the supplied deployment context:

- Reuse the failing request's sandbox object or explicit `Client`.
  With an explicit client, use `client.Sandbox.get_info(id)` and its inventory;
  it does not change global SDK/CLI defaults. Use `Sandbox.get_info(id)`,
  `ak resources` or `ak list` only after matching endpoint, tenant, authentication
  and TLS context. Account for visibility before treating absence as deletion.
- Verify server/gateway and TLS policy for the failing path.
  `AKERNEL_GATEWAY_ADDRESS` affects port/tunnel routing, not command/file routing.
- For source standalone, use `make standalone-status`; for an existing container,
  use bounded `docker inspect`/`docker logs` with its recorded identity.
  For Kubernetes, select context/namespace and check Pod UID,
  restart count, image/node and the relevant bounded logs. Read component files
  as well as the supervisor stream.

Avoid creating a replacement or entering a context manager around an existing
sandbox merely to inspect it. Preserve original operation identity on unknown
outcomes and follow the returned retry contract.

## 3. Hand platform evidence to ADX

Before the handoff, run the packaged check from this skill's directory, or use
the helper's absolute path (standard-library Python; no network, submodule or
deployment access):

```sh
python3 scripts/check_adx_skill.py
```

This checks offline consistency with recorded file digests. If it fails, report
the packaging mismatch and use an intact reviewed bundle before following its
instructions. The provenance identifies the diagnostic skill; deployed ADX
binaries still have their own release identity. Bundle updates also run this
helper with `--upstream` in CI to compare both files with the pinned GitCode
commit; ordinary customer diagnosis uses the offline default.

Load [ADX troubleshooting](../adx-troubleshooting/SKILL.md) when evidence points
to scheduling/placement, node/runtime startup or exit, route/forwarding, Redis,
component resource pressure or control-plane memory. Pass this compact handoff:

- Exact target, tenant, sandbox/public Environment identity and time window.
- SDK/image/package/runtime versions; operation/request/trace IDs when supplied.
- Original structured error and authoritative state observation.
- Relevant bounded log/metric/resource observations with timestamps and identities.
- Checks already performed and actions already authorized.

Follow the shared skill in the same investigation, carrying customer context
forward. An initialized `src/agent-dx` checkout is optional; the bundled workflow
covers operational triage without it. Use source only when it matches the
component/release being investigated.

With SDK-only access, finish public-state/error checks and provide this handoff
to the deployment operator. Request only the missing bounded evidence; continue
private log/metric checks only with available authorized access.

## 4. Close the customer loop

For reverse HTTP, verify a guest-originated request and matching SDK-host upstream
response, then check heartbeat/reconnect behavior, client FD/local ports and
upstream latency. For memory, retain population/concurrency and process identity,
separating scheduling allocations, runtime physical usage and allocator pages.
In a source checkout, use `docs/capacity-and-memory.md` for budget context.

Carry out an authorized targeted fix or isolated reproduction, then reconcile
and verify the original operation, retained state, resources and error rate:

- For `WAIT_TIMEOUT`, keep waiting on the original handle or reconnect through
  the same sandbox/client with `sandbox.commands.connect(command_id).wait(...)`.
  The wait deadline does not establish remote completion; do not resubmit it.
- For `outcome="unknown"`, retain the original operation identity and follow
  the returned retry directive. After an upload loses its response, inspect the
  destination or acknowledged offset before any replay.
- Repeat a side-effecting operation only when that specific replay is safe and
  authorized. Reuse authorization; do not restart/delete workloads to observe them.

Return a short customer answer: affected layer, supported cause, evidence,
recommended/applied action and verification. Preserve unknowns only where they
matter to this case; keep credentials, raw captures and internal work history out
of the shared answer.

For prompt-based regression cases, see [diagnostic scenarios](references/diagnostic-scenarios.md).
