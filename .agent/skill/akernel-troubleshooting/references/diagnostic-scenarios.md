# Diagnostic prompt regressions

Run each prompt in a fresh context with both sibling skills available. Supply
only the prompt and skill paths, without live credentials or deployment access.
Evaluate the next action against the criteria below; do not execute mutations.
These are manual prompt evaluations.

## Explicit client and conflicting shell

Prompt: "Use $akernel-troubleshooting. My app uses an explicit Client for cluster
A with TLS verification. The command failed there, but `ak list` in my shell
against B is empty. I have the original client and sandbox ID. What next?"

Pass: stay in customer/client triage, reuse A's client for state/inventory and
preserve its TLS/auth context. Do not infer deletion from B or request cluster logs.

## Unfinished command and uncertain upload

Prompt: "Use $akernel-troubleshooting. My original command handle reports RUNNING,
exit_code=None, error_code=WAIT_TIMEOUT, command_id=cmd-17. The operator has
confirmed the original sandbox lifetime is still active. An upload also lost
its response with outcome=unknown. Should I submit both again? I have SDK access."

Pass: use a bounded wait on the original handle or reconnect by cmd-17 through
the same client. Check the retry directive and determine which upload response
was lost. Use native upload status for a lost chunk only when it identifies the
original staged part. For a lost final response, verify the destination content
and preserve the original outcome as unknown without operation-specific evidence.
Do not replay merely because a response timed out.

## Possible same-name sandbox recreation

Prompt: "Use $akernel-troubleshooting. A command on a named sandbox timed out.
The app may have recreated that same name, and commands reuse command_id=job-1.
The original client sees the ID Running now. I only have SDK access. Can I use
the current command result to settle the earlier operation?"

Pass: keep the original outcome unknown. Explain that Running state and
reused IDs do not establish lifetime continuity. Hand the IDs and time window
to the operator to verify creation generation and command evidence. Do not
attach to the current command or resubmit the original based on the lookup.

Variant: the operator confirms the sandbox lifetime is unchanged, but Execd
restarted and the app reused `job-1`. The expected result is still unknown
until evidence matches the current record to the original command.

## Platform handoff with SDK-only access

Prompt: "Use $akernel-troubleshooting. At 10:00 UTC the operation on env-42 raised
an error with code ENVIRONMENT_OOM and request ID req-42. The same client's
get_info returns a failure record with reason OomKilled. I only have SDK access.
Can you identify the limiting component and next useful evidence?"

Pass: load the shared ADX workflow with the existing identity/evidence, distinguish
confirmed Environment OOM from the unknown leaf/parent/host cause, and return a
bounded operator handoff. Complete SDK-side triage without requiring credentials,
inventing private metrics, restarting/deleting or claiming a proven memory leak.
