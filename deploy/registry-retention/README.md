# Private build image cache

Run one Go Registry manager per trusted builder group. All registered
builds share the same cache and eviction policy, whether the result is
later used as a root image, a Docker image or another build input. It
only manages per-build repositories allocated by this service. External
ACR images, arbitrary pushes and BuildKit's local build cache remain
outside its scope.

## When an image can disappear

A published image has no expiry date. A successful publish, cache hit,
or Registry pull notification updates its last use. Distribution sends
notifications for manifest pulls and blob reads, including HTTP Range
reads. Concurrent notifications share a SQLite transaction. The manager
acknowledges them after commit and rounds access times up by at most a
minute. Late deliveries never move the timestamp backwards.

At 80% usage the affected volume stops taking new builds. New work can
switch to the other volume. A maintenance pass considers up to 256 idle
images, oldest first. The default minimum idle time is 24 hours. The
manager checks for a fresh pressure sample and unchanged last use when
claiming each deletion. An interrupted delete resumes from its recorded
manifest list. After offline GC the controller measures the volume
again. Pressure clears at or below 65%. If both volumes lack space,
new allocations return HTTP 503 until one recovers. Cache hits still work.

Distribution notifications are asynchronous and best effort. A local
Docker run or cached Nydus read can be invisible to the Registry.
Sandbox stops and checkpoint operations do not change the access clock.
The manager never polls ADX. **Keep durable root images and checkpoint
dependencies outside this cache.** Evicting a cold blob can break a
later lazy read. Rebuilding a cache miss does not repair a mounted image.

The diagram shows how the [Buildx adapter](../../builder/dind/buildx/README.md#shared-results)
uses this policy in a Docker sandbox.

![Buildx results before and after moving to Registry access tracking](dind-gc.png)

## Deploy

1. Provision two independent Registry filesystems or PVCs with stable
   endpoints. Reserve a private repository prefix on each. Enable
   manifest deletion. Give trusted builders permission to push to both
   prefixes, sandboxd read access and the manager pull and delete access.
   Use a separate persistent local volume for the SQLite ledger.
2. Start from [config.example.json](config.example.json). Set the tenant,
   initial writer, volume identities, endpoints and maintenance driver.
   Provide two distinct bearer token files, one for builders and one for
   notifications. Restart the process after rotating these tokens.
   Registry token exchange uses the configured realm, service and JSON
   credentials file with `username` and `password`. Omit those three
   settings together for an anonymous test Registry.
3. Build on Linux with Go 1.25 or newer, CGO and a C compiler. Run one
   replica. Bind to loopback behind a trusted TLS proxy or use the TLS
   flags for a private listener. Keep the database and its WAL together.

```sh
cd deploy/registry-retention
go test -race ./...
go build -trimpath -o registry-manager .
./registry-manager -config /etc/retention/config.json \
  -database /var/lib/retention/state.sqlite -listen 0.0.0.0:8443 \
  -tls-cert /etc/retention/tls/tls.crt -tls-key /etc/retention/tls/tls.key
```

4. Configure Distribution on both volumes. Render the event token into
   the private configuration. Verify that a remote pull advances
   `images.last_used_at` before directing builds to the service.

```yaml
notifications:
  endpoints:
    - name: build-access
      url: https://image-retention.internal/v1/registry/events
      headers:
        Authorization: [Bearer <registry-events-token>]
      timeout: 2s
      threshold: 5
      backoff: 1s
```

### Build protocol

Only expose the build endpoints to the builder group. The writer is a
random 32-character lowercase hex ID per solve. A cache key is an optional
SHA-256 digest of all reproducible inputs. Omit it for uncacheable builds.

| POST endpoint | Request and result |
| --- | --- |
| `/v1/builds/claim` | Send `writer` and `key`. A hit returns `tag` and `reference`. Retry on `wait: true`. Otherwise push to the returned `tag` and retain the returned `id`. |
| `/v1/builds/finish` | Send `writer`, `publication` (the ID) and immutable `reference`. The manager verifies the tag and digest. Omit the reference after a failed build. |
| `/v1/registry/events` | Registry-only endpoint for Distribution notification envelopes. |

Each output owns `<prefix>/<id>/service-0:build-<id>`. Use one immutable
tag per output. Only the configured origin and this repository are
inspected. Extra tags prevent automatic removal. The old `/v1/dind/claim`
and `/v1/dind/finish` paths remain aliases for the Buildx adapter.

## Maintenance driver

Provide an executable at `capacity.driver`. It receives the action, slot
and configured storage ID as separate arguments. Verify the volume
identity on every call and make each operation retryable. The driver
runs outside the manager and owns the deployment-specific storage,
Registry lifecycle and physical GC.

| Action | Contract |
| --- | --- |
| `measure` | Return JSON with `storage_id`, `total_bytes`, `available_bytes` and boolean `writable`. This can run concurrently with maintenance. |
| `fence` | Stop all writers and upload purging on this volume. Preserve read access. Prevent old uploads from resuming after restoration. |
| `gc` | Verify the fence, process the optional cleanup plan on stdin, then dry-run and run Distribution GC on that filesystem. Preserve the fence through completion. Return the cleanup receipt on stdout. |
| `restore` | Verify GC has stopped, make the volume writable and check a push and a read. |

A fenced pass resolves incomplete pushes. A complete tag becomes a
normal cache entry. For missing tags, the GC driver receives JSON with
`abandoned_repositories`. For empty stdin run ordinary GC. For a nonempty
plan on a fenced filesystem, pipe the plan to the following helper and
forward its `cleaned_repositories` receipt only after GC succeeds.

```sh
registry-manager cleanup -writers-fenced \
  -rootdirectory /var/lib/registry -repository-prefix builds
```

The helper checks the per-build paths, skips tagged repositories and
rejects unexpected filesystem entries. Use an absolute root without
symlinks or nested mounts. It leaves shared blob removal to Distribution.

Capacity sampling runs every 10 seconds by default. A failed sample or
one older than 60 seconds blocks new allocations on that volume.
`max_in_flight_builds` defaults to 16 per slot. Leave headroom for those
uploads. `drain_seconds` defaults to 1800 and also bounds a cache writer's
exclusive reservation. Periodic rotation (every six hours by default,
zero disables scheduled rotation) reconciles incomplete builds and
collects unreferenced blobs. It never expires an idle publication on a
healthy volume. Set `capacity.min_idle_seconds` to a positive integer.
There is no per-image TTL or LRU opt-out.

## Upgrade from the Python service

This is a change to the operator and publisher interfaces. The SDK
already retired `build_image()`. Move any remaining publishers using
`begin/plan/commit` to the build protocol above. The new service has no
SDK hold, release, ADX observer or public image lifecycle routes.

1. Drain builders and old sessions. Resolve any remaining managed root
   holds, checkpoint sources, pending publications and maintenance on
   the old service. Keep that deployment separate if it still serves
   pinned workloads. Never delete their records to force migration.
2. Stop the old service and external maintenance processes. Back up the
   ledger, including its WAL. Remove the old public image lifecycle
   location and private SDK retention overrides for the migrated deployment.
3. Use the new config file with matching tenant, endpoints, profiles,
   prefixes and active slot. Move the old cache token to
   `build_token_file` and use `capacity.min_idle_seconds` for all builds.
   Replace the Python cleanup helper in the driver.
4. Start the manager with the drained database. One transaction imports
   published digests, keys and last access times, including results
   previously excluded from LRU. Missing times receive a full idle grace.
   Old tables remain untouched. Future starts use only the new tables.
   Verify a build, a cache hit and a pull on each configured endpoint.

Do not run both versions against the same storage. An old ledger cannot
describe publications or evictions made since the upgrade.
