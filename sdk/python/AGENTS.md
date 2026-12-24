# Python SDK and CLI

The [SDK guide](README.md) defines the public API. Keep public types,
docstrings, unit tests, the guide and [examples](examples/) in sync. Keep
maintained tests and examples here. Put native conversions and connection
logic in `akernel_sdk._backends`. Preserve existing constructors, ID access,
detached kill, unchecked command results and compatible backend selectors
without reviving retired dependencies.

## Verification

From the repository root, install the development extra in a virtual
environment with `python3 -m pip install -e './sdk/python[dev]'`.
Run `make sdk-test` for unit tests, benchmark driver tests and DinD helpers.
Use `make sdk-check` for the complete local gate. Benchmarks themselves
require a separate workload run.

For sandbox and fork integration, use `AKERNEL_RUN_INTEGRATION=1` with the
required backend and image. Compose, native DinD and Docker image suites
have separate opt-ins in [their tests](tests/integration/). Check skips,
runtime selection (`AKERNEL_TEST_RUNTIME` where supported) and placement. The [deployment checks](../../deploy/AGENTS.md#verification)
cover ingress, hardware and storage prerequisites. Keep real backend results
separate from client checks. Clean up owned workloads and host services on
both success and failure.

## Connection and request boundaries

- Preserve `AKERNEL_SERVER_ADDRESS=host[:port]` and `AKERNEL_TOKEN`.
  `AKERNEL_GATEWAY_ADDRESS` affects published port URLs and reverse tunnels.
  Commands and files use the server address. Keep HTTP wait time separate
  from WebSocket setup. `HttpReverseTunnel.http_timeout_seconds` configures
  both endpoints on fresh creation. Restore inherits the captured setting
  and reconnect changes only the local client. Preserve reserved env keys.
- Share [TLS policy](akernel_sdk/_tls.py) across SDK connections, PTY,
  inventory, resource queries and CLI. Preserve real TLS regressions for
  [trust sources](README.md#tls-certificate-verification). `--ca-file` sets
  `SSL_CERT_FILE`. HTTPX prioritizes that file, while OpenSSL default paths
  can validate through a CA directory even with an invalid file.
- Forward runtime IDs and JSON-compatible `extra_config` to the backend
  for capability checks. Keep Environment labels separate from placement
  and runtime options. Omit absent labels. Distinguish scheduling quota
  `storage_mb` from writable-root limit `storage_limit_mb`. A positive limit
  alone reserves that amount. A zero limit follows quota or cluster defaults.
- [HostPath](../../deploy/docs/hostpath-roots.md) is for trusted callers and
  controlled roots. ADX authorizes access. Only capable sandboxd workers
  prepare missing sources on start or restore with explicit opt-in. Keep
  serialization in the adapter and propagate permission errors. Default to
  read-only, require explicit writable binds and keep image/S3 mounts
  read-only. Never create or replicate host directories in the client.

## Identity, ownership and errors

- Use an isolated Client, explicit by-ID lookup/deletion and lazy filtered
  pagination. Named creation may reuse a successful Environment and its
  allocation. Verify retained resources with `get_info()` in the replay test.
  After successful connection or reuse, context exit deletes the remote
  sandbox unless `detached=True`. Use `close()` outside a context manager
  to disconnect locally. Keep deletion failures retryable and preserve
  workload errors.
- On initialization failure, including facade setup and Dockerfile application,
  use `BackendSession.rollback_creation()`. Only `newlyCreated=true` permits
  deletion during rollback. On reuse, attachment or unknown ownership,
  close local clients and preserve the workload. Retain known IDs and
  `cleanup_errors` even for secondary failures during bootstrap or tunnel setup.
- Capture the stable command ID atomically on start/connect. Bind wait,
  stdin and kill to that identity even if PIDs are reused. Reconnect without
  replay. A foreground deadline raises `TimeoutException` with a timeout
  label, partial `command_result`, native code and retry/outcome guidance.
  Preserve stderr as output and keep the primary error if writing logs fails.
- Preserve [structured errors](README.md#backend-errors), native causes and
  missing context as `None`. Map native permission failures without inventing
  a status. A directory 503 after resume leaves the connect outcome unknown.
  Keep retry policy backend-owned. For confirmed cancelled queue requests
  with diagnostics, use `SchedulingError`. Use `InsufficientResourcesError`
  only when scalar shortages contribute and no worker qualifies. Keep all
  blockers and raw diagnostics. Global maxima cannot prove usable capacity.

## Snapshots and fork

- Pause/connect and same-node failover/reload keep the logical ID and saved
  policy. The Execd local checkpoint socket is internal. Reusable snapshots
  have independent IDs. Keep `Sandbox.create(snapshot_id)` and
  `Sandbox.from_snapshot()` equivalent. Restore retains captured geometry,
  uses server-resolved reservations and skips fresh setup. Keep fresh
  creation available without a snapshot. Do not resolve foreign aliases.
- Validate initialization and restore budgets before creation or fork
  capture. Derive omitted budgets from scheduling + initialization + 30s.
  Never widen explicit budgets. Thread `init_timeout` (integer 1..86400,
  default 30s) through all creation paths. Fork inherits handle settings with
  a child-only override. Connected handles use the documented child default.
  Distinguish logical budgets from transport, cleanup and idle timeouts.
- Supply `network_policy` explicitly on restore. Fork forwards the client's
  acknowledged ACL. Trust the initial policy only for confirmed new ownership.
  Named reuse, missing ownership and connect require a successful explicit
  `update_network_policy()` before fork.
- Snapshots and forked children never inherit selective HTTP `access` rules.
  Pass them explicitly on restore. Verify the [dependency pin](pyproject.toml)
  against ADX and reject unsupported clients before an access-managed create.
- Fork captures once, then composes snapshot, create and delete operations.
  Return ordered child handles or exceptions, retaining partial successes.
  Children are owned even for a detached source. Only
  `SNAPSHOT_IN_USE/not_started` defers shared snapshot deletion until the
  last child is deleted. Expose `fork_snapshot_id` for reconciliation.
  Keep other cleanup failures visible and retryable via `ForkCleanupError`.
- Cancellation includes final snapshot cleanup. Preserve the original failure,
  unresolved IDs, pending handles, snapshot ID, backend and binding errors,
  and secondary interruptions. Merge pending bootstrap children without
  blind retries. Keep a cleanup handle for explicit kill until remote
  deletion is acknowledged.
- Use [fork integration](tests/integration/test_fork.py) with a complete
  Python root for memory, FD and private write isolation. Use
  [network integration](tests/integration/test_fork_network.py) with a
  reachable baseline for tunnels, ports, policy inheritance and child isolation.

## Docker and Compose

The [direct Dockerfile interpreter](docs/launch-from-dockerfile.md) accepts a
strict subset. `FROM` supplies the filesystem only. Keep `DockerContext.walk()`
structured and backend-neutral, including modes and empty directories. Reject
unsafe manifests and unsupported syntax. Preserve Dockerfile-specific ignore
precedence. Include Dockerfiles and ignore files unless excluded by the active
matcher. Update [the example](examples/dockerfile_launch.py) and document
migration for material changes.

[Managed Compose](docs/managed-compose.md) uses the
[managed builder and DinD](../../builder/AGENTS.md#managed-docker-and-dind).
Keep task orchestration in the caller. Avoid changing runtime pins for client
work. Preserve these boundaries when modifying the SDK.

- Validate `build_image()` preparation requests before creation. Preserve
  existing limits, defaults and cleanup on all outcomes. Coalesce advisory
  resource probes per authenticated backend for at most a second. Discard
  inherited state before locking. Never cache failures, share credentials,
  throttle creates or substitute cached results for authorization.
- Check helper capabilities and `discover_schema: 2` before sending input. Confine reads
  to the frozen project including Dockerfiles, contexts and `.env`. Reject
  external includes/extends in client discovery. Never inherit unspecified
  host variables. Validate manifest, config and chain relationships while
  allowing distinct target digests for one chain. Keep the empty automatic
  plan for scratch-only builds. When inheriting image startup,
  set `inherit_entrypoint=artifact.has_startup_command` so images with empty
  commands remain usable as interactive roots.
- Client-managed runtimes own discovery, ROFS plans and daemon startup.
  Platform-managed nodes supply tools, credentials, collection and launch
  parameters. Managed profiles and pre-registered plans supply their own
  options. For [native DinD](README.md#run-docker-in-your-own-sandbox-image),
  set root storage at creation and pass the same `dind` and `dockerStorageMB`
  in `extra_config` on creation and restore. Rebind mounts without restarting
  Docker. Use `bind_runtime()` for fresh prepared descriptors
  and pure `attach()` with saved tunnels for recovery. Preserve JSON-compatible
  descriptors and explicit build, network-policy and up boundaries.
- Expose service handles after discovery. `start_command()` uses native
  Compose exec with an outer CLI PID and stable ID. Keep Python
  `start_process()` optional. Whole-sandbox recovery requires no interpreter,
  signals or replay. Fence the source and check container/process start
  times before signals. Preserve unknown outcomes and cancellation errors.
- Preserve IPv4 bridges, forwarding, NAT, per-service tunnels and daemon-only
  legacy iptables selection for DNS. Use stable eth0 and MASQUERADE for new
  connections. Avoid claims of external TCP address migration. Run real-process
  unit tests with owned-process cleanup, `make sdk-check` and the applicable
  [Compose network regression](tests/integration/test_compose_network.py).
