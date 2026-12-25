# Private build cache on Harbor

Run one Go manager and one private Harbor project per trusted builder group.
Use this project only for rebuildable results. The manager owns repositories
of the form `<project>/<id>/service-0:build-<id>`. ACR, arbitrary pushes,
BuildKit's own cache and other projects are outside its deletion scope.

![Build cache, Harbor and Dragonfly](dind-gc.png)

## Deploy Harbor privately

The [values overlay](harbor/values.yaml) targets Harbor chart 1.20.0
(Harbor 2.16.0). It keeps Core authentication, uses ClusterIP services and
disables the second authentication step on the internal Registry. Install
the [Registry ingress policy](harbor/registry-network-policy.yaml) **before**
installing this overlay. Use a dedicated namespace with a CNI that enforces
NetworkPolicy. Only Harbor Core and Jobservice pods in that namespace should
reach the Registry and registryctl ports. Keep the default internal
authentication if the network cannot enforce that boundary.

Provide the TLS secret `harbor-internal-tls` for the private hostname.
Supply installation secrets, passwords and PVC settings in a private
values file. Do not put credentials in this repository.

```sh
kubectl create namespace akernel-harbor
kubectl -n akernel-harbor apply -f harbor/registry-network-policy.yaml
helm repo add harbor https://helm.goharbor.io
helm upgrade --install akernel harbor/harbor --version 1.20.0 \
  -n akernel-harbor -f harbor/values.yaml -f /secure/site-values.yaml --wait
```

Use private DNS for `externalURL` and expose only Core's normal Harbor
entry point to trusted clients. For clients outside the cluster use a
VPC-only frontend. Never publish the backend Registry service. Check from
a non-Harbor pod that the backend is unreachable. Check that anonymous
requests to the private project through Core are challenged.

1. Create a private project named `akernel-cache` and give it a finite
   storage quota. Leave space on the underlying volume for other projects,
   uploads and delayed physical GC. Project usage is a logical measure.
   Harbor deduplicates storage across projects.
2. Give the manager a project robot with project read, quota read,
   repository read, artifact read/delete and tag list. Use separate
   publisher and pull credentials in the trusted BuildKit service and
   sandboxd. Never put the manager credentials in a sandbox.
3. Schedule [Harbor online GC](https://goharbor.io/docs/main/administration/garbage-collection/)
   as an operator. Allow for Harbor's recent-upload protection window.
   The manager calls the project API to delete eligible artifacts. It
   needs no admin permissions or access to the storage volume.
4. Use a separate project such as `akernel-persistent` for durable roots
   and checkpoint dependencies. Give the cache robot no access to it.
   Immutable tags can protect individual artifacts against deletion.
   Do not enable a separate expiry policy on the cache project.

## Deploy the manager

Start with an empty SQLite file. This replaces the previous ledger and
maintenance driver. There is no import or rolling migration. Drain old
publishers first and keep any still-required images accessible. Keep the
same tenant, project, origin, database and WAL on manager restart.

Set the builder token and Harbor robot file paths in
[config.example.json](config.example.json). The robot file contains JSON
fields `username` and `password`. The builder file contains a separate
opaque token shared with trusted SDK hosts. Use Go 1.25 or newer with CGO
and a C compiler.

```sh
go test -race ./...
go build -trimpath -o registry-manager .
./registry-manager -config /etc/retention/config.json \
  -database /var/lib/retention/state.sqlite -listen 0.0.0.0:8443 \
  -tls-cert /etc/retention/tls/tls.crt -tls-key /etc/retention/tls/tls.key
```

The manager checks the project quota at startup. Serve only on a private
network with TLS or behind a trusted TLS proxy. See the
[Buildx adapter](../../builder/dind/buildx/README.md#shared-results)
for SDK setup.

## Build protocol

Send the builder token in the Bearer header. Use a random 32-character
lowercase hex `writer` per solve and an optional SHA-256 `key` for
reproducible inputs.

- `POST /v1/builds/claim` accepts `writer` and `key`. A hit returns `tag`
  and `reference`. Retry on `wait: true`. Otherwise publish to `tag` and
  retain the returned `id`.
- `POST /v1/builds/finish` accepts `writer`, `publication` (the reserved ID)
  and `reference` (repository with digest). The manager verifies the tag
  in Harbor. Omit the reference after a failed build. Unconfirmed
  publications lose their cache key and are reconciled by tag.

The defaults allow 16 active builds, 1,800 seconds per reservation and a
30-second maintenance interval. Set `max_in_flight_builds`,
`build_timeout_seconds` and `poll_seconds` under `capacity` to tune them.

## Eviction and access time

At 80% of project quota the manager selects the least recently used
eligible artifacts until usage falls to 65%. The default minimum idle
period of 24 hours is a grace period. An idle image can remain indefinitely
below the high watermark. Cache hits and publication update SQLite.
Under pressure the manager checks each candidate's Harbor artifact
`pull_time`, tag and digest. A recent manifest pull moves it back in the
queue. It rechecks pressure and checks for concurrent cache hits before
claiming a deletion.

The Redis quota provider improves concurrent pushes but reports usage
asynchronously. SQLite tracks bytes already submitted for removal against
the same usage reading across restarts. Shared layers may delay the next
eviction until usage changes. Monitor physical free space and leave quota
headroom. Harbor may reject new pushes at the hard limit.

No SDK release, ADX query or per-read proxy is required. Blob reads,
including Nydus ranges, and entirely local Docker reuse do not refresh
Harbor's artifact clock. A long-running sandbox can outlive the grace
period. Never rely on an evictable image for durable restore.

## Share Dragonfly with ACR

The ACK and CCE Terraform modules accept an optional list of registry
hosts. When omitted they preserve the existing behavior for all registries.
When provided, only those hosts cache digest manifests. An empty list
caches blobs only. Use exact lowercase registry names with a port when
needed. Keep the Harbor host out of the list so Core observes its manifest
pulls. Mutable tags always go upstream.

```hcl
dragonfly_seed_tuning = {
  manifest_cache_hosts = ["example-registry-vpc.cn-hongkong.cr.aliyuncs.com"]
}
```

Both origins retain blob caching. A Dragonfly cache hit is invisible to
Harbor. Verify that a new sandbox pulling a cached build by digest
advances the artifact's `pull_time` after event processing.
