# Verified HostPath roots

Use this option for trusted callers that choose a different directory for
each service or run. The [Python example](../../sdk/python/README.md#node-hostpath-bind-mounts)
uses the existing `Mount(create_if_missing=True)` API. No service name,
guest target or application-specific initializer is part of worker policy.

## Before enabling

1. Deploy a sandboxd that advertises `supports_host_path_creation` for the
   selected runtime and an Adxlet that forwards the intent on both start and
   restore. Check all eligible workers, or select one with `node_id`.
   AKernel's builder normally downloads a pinned ADX release archive. A change
   to an Agent DX checkout alone has no effect. Verify the running executables
   against the intended build, including the API Server and Adxlet. Existing
   pins predating this capability require a coordinated image update.
2. Mount the dedicated storage on each worker before starting it. Keep the
   root and parent directories under operator control. Separate disks do not
   replicate data. Use a stable source identifier that distinguishes the
   intended storage. The worker needs Linux `openat2`, `statx(STATX_MNT_ID)`
   and permission to create temporary binds in its own mount namespace.
3. Compare the expected source, filesystem type and root within the
   filesystem with the actual mount as seen by sandboxd. For a bind of
   a subdirectory on a larger disk, set `fs_root` to that subdirectory,
   for example `/workload-logs`. A dedicated filesystem normally uses `/`.
   Do not derive policy from whatever happens to be mounted at startup.

```bash
findmnt -M /mnt/workload-logs --nofsroot -no SOURCE,FSTYPE,FSROOT
for name in sandboxd adxlet; do
    sha256sum "/proc/$(pgrep -xo "$name")/exe"
done
```

## Helm

Apply the following values to the umbrella chart, substituting the verified
mount identity. For the core chart omit the `core` wrapper. Review the
rendered worker mounts, sandboxd TOML and API Server configuration together.

```yaml
core:
  adx:
    allowedHostPaths: ["/mnt/workload-logs"]
  node:
    hostPathRoots:
      - path: /mnt/workload-logs
        source: /dev/mapper/workload
        fsType: xfs
        fsRoot: /
```

```bash
helm template akernel deploy/akernel -f /path/to/hostpath-values.yaml
```

Each root adds one existing `hostPath` of type `Directory` to the worker.
The chart adds no guest mount, boot unit or initializer for it. Helm rejects
roots that overlap each other, the worker disk or any active worker mount.
Use normalized absolute paths without control characters for `path` and
`fsRoot`. The worker mount `path` cannot be `/`. Omitting `fsRoot` selects `/`.

The default root list is empty. When roots are enabled, an omitted or
empty `adx.allowedHostPaths` renders an empty allowlist. Adding a root
alone grants no access. Include any other approved inline mounts in that
list. Helm requires each entry to be a normalized absolute path without
control characters or the ADX wildcard `"*"` and passes it through unchanged.
Both `/` and `"*"` grant broad access when used in the allowlist.

ADX checks the requested path against the denylist and allowlist before
scheduling. A path grant includes that directory and all descendants.
Use the narrowest trusted scope. A caller allowed to mount the entire
parent can see other services' data even if their individual paths are
denied. This mechanism does not isolate mutually untrusted tenants.

Keep `node.applicationLogs.enabled` disabled unless you also need the
[legacy shared host alias](dual-sdk-and-application-logs.md). That option
may expose a shared baseline mount to every sandbox.

## Migrate from node.applicationLogs

The legacy default stores logs in `/home/akernel/shared/app-logs` and exposes
`/app/logs` to the worker and guest. The storage directory overlaps worker
state. The worker alias also conflicts with the legacy mount while it is
enabled. Use a separate worker path such as `/mnt/workload-logs`. Keep the
guest target at `/app/logs`.

1. Inventory writers, snapshots and existing data on each worker. Record a
   checksum of a known log on the storage volume. Drain callers that rely
   on the shared guest mount before switching them to individual binds.
   Retain the old mount and deployment for any compatible restores.
2. Provision the new mount on existing workers and in the new-worker
   provisioning process, before the worker becomes eligible for scheduling.
   To reuse the same data, bind the existing backing directory directly to
   the separate mountpoint. For example, if the intended XFS filesystem is
   mounted at `/home/akernel` with filesystem root `/`, the bind of
   `shared/app-logs` normally reports `/shared/app-logs` as its filesystem
   root. Compare `findmnt` on the host and inside the worker against the
   planned device, type and filesystem root. Check the saved log through
   the new mount. A fresh local disk does not contain another worker's logs.
3. Add the new root and explicitly authorize the required service prefixes.
   For the example bind above, the umbrella chart values during cutover
   could be

   ```yaml
   core:
     node:
       applicationLogs:
         enabled: true
       hostPathRoots:
         - path: /mnt/workload-logs
           source: /dev/mapper/workload
           fsType: xfs
           fsRoot: /shared/app-logs
     adx:
       allowedHostPaths: ["/mnt/workload-logs/payments"]
   ```

   Preserve other required grants during migration. A worker with the
   shared guest mount still exposes shared data to other sandboxes. Limit
   this overlap to the drained migration window. Switch native callers to
   `Mount(host_path="/mnt/workload-logs/payments/run-001", target="/app/logs",
   read_only=False, create_if_missing=True)`. E2B callers that depend on the
   baseline need a separate plan before it can be removed.
4. After all dependent callers and restores have moved, disable
   `node.applicationLogs.enabled`, withdraw obsolete grants and roll the
   workers. Keep the backing store and new mount. Verify that the rendered
   Pod has no legacy initializer or shared guest mount. Recheck the saved
   log's checksum through the new root. Historical files at its top level
   remain there and are outside the per-run bind.
5. Test a blank worker with only the verified storage provisioned. Direct
   a request to that worker using `node_id` and a fresh service/run path
   under an allowed prefix. Do not create either directory in advance.
   Write a probe through `/app/logs`, delete the sandbox and read the probe
   on the worker. Repeat with another fresh run, then check that a missing
   or incorrect storage mount fails without writing to the underlying disk
   on an isolated test worker.

## Standalone

Use a dedicated deployment directory. Append the following policy to
`deploy/standalone/config/sandboxd_config.toml` in that copy, adjusting
the identity to match the pre-provisioned storage.

```toml
[[plugin.host_path_roots]]
path = "/mnt/workload-logs"
source = "/dev/mapper/workload"
fs_type = "xfs"
fs_root = "/"
```

Copy [adx-standalone.yaml](../../builder/config/adx-standalone.yaml) to
`config/adx-standalone.yaml` beside that TOML and add
`allowed_host_paths: ["/mnt/workload-logs"]` under
`service_overrides.apiserver.config`. Preserve the rest of the profile.
The default Standalone launcher does not mount arbitrary host directories.
In the deployment copy of `start.sh`, add these Docker arguments to
`start_node_container` immediately before `--entrypoint`, once per worker.

```bash
        --mount "type=bind,src=/mnt/workload-logs,dst=/mnt/workload-logs" \
        --mount "type=bind,src=${CONFIG_DIR}/adx-standalone.yaml,dst=/etc/akernel/adx-standalone.yaml,readonly" \
```

Use `--mount` so a missing host source fails before the worker starts.
Verify the resulting mount in the running worker. If the storage is absent
but the mountpoint directory exists, sandboxd rejects the different backing
mount before creating children.

## Behavior and rollback

| Worker and request | Source behavior |
| --- | --- |
| False or omitted | The source must exist. No directory is created. |
| Either side predates delegation | Existing Adxlet preparation creates only the leaf. Keep recursive roots disabled during this phase. |
| Both sides capable, outside configured roots | sandboxd creates only the leaf under an existing parent. |
| Both sides capable, inside a configured root | sandboxd verifies the exact mount even for existing paths. True allows missing descendants. A missing root, wrong backing, symlink, non-directory or nested mount fails the request. |

New parents and default leaves use 0755 subject to the worker umask and
filesystem inheritance. The creator is the sandboxd process on delegated
requests. Explicit ADX `create_options` apply only to a new leaf. On a
verified root these options require ownership changes and atomic
`renameat2(RENAME_NOREPLACE)`. Concurrent first use keeps the winner's
attributes. Retries leave existing contents, ownership and permissions
unchanged. When explicitly creating both a parent and its child, request
the parent first to set its initial attributes. A non-creating bind sharing
the child can appear anywhere and can use a trailing slash. Application
writers still coordinate their own updates.

Only the requested directory is bound at the guest target. Data remains
after sandbox deletion and stays external to checkpoints. Restore reuses the
same creation policy. An empty replacement cannot recover lost data or open
files. Keep the original storage and compatible access options available.

To roll back, revoke new admission first, drain users and account for paused
environments and snapshots. Keep storage mounted. Remove the root policy
and restart the worker before reverting components. Older Adxlets can write
a leaf before sandboxd checks its backing, so keep dependent requests
disabled. Removing configuration never deletes application data.

## Local acceptance

Run on a disposable Linux worker with the SDK installed and configured for
that worker. The test runner needs a local view of the same storage. It
creates a unique subtree and retains the data for inspection. Run the SDK
example separately on a fresh root and check the probe on the worker.

```bash
AKERNEL_TEST_HOSTPATH_ROOTS=1 \
AKERNEL_TEST_HOSTPATH_ROOT=/mnt/workload-logs \
AKERNEL_TEST_HOSTPATH_VIEW=/mnt/workload-logs \
python -I deploy/akernel/tests/test_hostpath_roots_live.py -v
```
