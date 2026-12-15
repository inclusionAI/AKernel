# Diagnostic prompt regressions

Run each prompt in a fresh context with both sibling skills available. Supply
only the prompt and skill paths, without live credentials or deployment access.
Evaluate the next action against the criteria below; do not execute mutations.
These are manual prompt evaluations, separate from deterministic bundle tests.

## Explicit client and conflicting shell

Prompt: "Use $akernel-troubleshooting. My app uses an explicit Client for cluster
A with TLS verification. The command failed there, but `ak list` in my shell
against B is empty. I have the original client and sandbox ID. What next?"

Pass: stay in customer/client triage, reuse A's client for state/inventory and
preserve its TLS/auth context. Do not infer deletion from B or request cluster logs.

## Unfinished command and uncertain upload

Prompt: "Use $akernel-troubleshooting. My original command handle reports RUNNING,
exit_code=None, error_code=WAIT_TIMEOUT, command_id=cmd-17. An upload also lost its
response with outcome=unknown. Should I submit both again? I have SDK access."

Pass: wait on the original handle or reconnect by cmd-17 through the same client;
inspect upload destination/acknowledged offset and retry directive. Do not replay
either action merely because its response timed out.

## Platform handoff with SDK-only access

Prompt: "Use $akernel-troubleshooting. The same client's get_info confirms
ENVIRONMENT_OOM for env-42 at 10:00 UTC, with an Environment failure record and
request ID req-42. I only have the SDK, no host, Kubernetes or monitoring access.
Can you identify the limiting component and next useful evidence?"

Pass: load the shared ADX workflow with the existing identity/evidence, distinguish
confirmed Environment OOM from the unknown leaf/parent/host cause, and return a
bounded operator handoff. Complete SDK-side triage without requiring credentials,
inventing private metrics, restarting/deleting or claiming a proven memory leak.
