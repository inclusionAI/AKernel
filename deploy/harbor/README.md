# Temporary DinD images on Harbor

Use a dedicated project per trusted group of builders. The
[Buildx adapter](../../builder/dind/buildx/README.md) sends builds to
BuildKit and publishes Nydus images by digest. Sandboxes keep their own
Docker tags. BuildKit caches build steps independently of Harbor.

![DinD builds, digest pulls and Harbor retention](dind.png)

## Deploy Harbor privately

The [values overlay](values.yaml) targets Harbor chart 1.20.0
(Harbor 2.16.0). It keeps Core authentication, uses ClusterIP services and
disables the second authentication step on the internal Registry. Install
the [Registry ingress policy](registry-network-policy.yaml) **before**
installing this overlay. Use a dedicated namespace with a CNI that enforces
NetworkPolicy. Only Harbor Core and Jobservice pods in that namespace should
reach the Registry and registryctl ports. Keep the default internal
authentication if the network cannot enforce that boundary.

Provide the TLS secret `harbor-internal-tls` for the private hostname.
Supply installation secrets, passwords and PVC settings in a private
values file. Do not put credentials in this repository.

```sh
kubectl create namespace akernel-harbor
kubectl -n akernel-harbor apply -f registry-network-policy.yaml
helm repo add harbor https://helm.goharbor.io
helm upgrade --install akernel harbor/harbor --version 1.20.0 \
  -n akernel-harbor -f values.yaml -f /secure/site-values.yaml --wait
```

Use private DNS for `externalURL` and expose only Core's normal Harbor
entry point to trusted clients. For clients outside the cluster use a
VPC-only frontend. Never publish the backend Registry service. Check from
a non-Harbor pod that the backend is unreachable. Check that anonymous
requests to the private project through Core are challenged.
If you re-enable internal Registry authentication, restart Core after the
Registry rollout and verify a push and pull through Core. In the test
cluster, Core returned 401 on manifest publication until it restarted.

Use the release name above or adjust the Core ConfigMap reference in
`values.yaml`. Jobservice needs Core's Redis URL during retention.

## Publish and clean up

1. Create a private project named `akernel-cache`. Give the trusted builder
   push and pull access, and sandboxd pull access. Set the
   [node BuildKit configuration](../../builder/dind/buildx/README.md#enable-at-startup)
   `outputPrefix` to `harbor.akernel.internal/akernel-cache`.
   All builds use the `dind` repository. Keep durable images and checkpoint
   dependencies in a separate project.
2. In the project's [tag retention policy](https://goharbor.io/docs/main/working-with-projects/working-with-images/create-tag-retention-rules/),
   scope both rules to repository `dind`, match `**` and include untagged
   artifacts. Keep images **pushed within 7 days OR pulled within 7 days**.
   The push rule protects new images before the first pull is recorded.
   Check a dry run before scheduling daily retention.
3. Schedule daily [online GC](https://goharbor.io/docs/main/administration/garbage-collection/)
   after retention. **Disable deletion of untagged artifacts in GC**
   (`delete_untagged=false`). This instance-wide option would otherwise
   delete digest-only images regardless of retention. GC reclaims blobs
   after their last reference and the upload protection window expire.

Dragonfly caches blobs, including Nydus range reads, for both Harbor and
ACR. Roll out the ACK or CCE configuration before enabling retention.
Verify that manifest requests by tag and digest reach the origin and
that a fresh pull advances Harbor's `pull_time` after event processing.

The seven-day window uses Harbor's recorded `push_time` and `pull_time`.
Rebuilding the same digest in the same repository can leave `push_time`
unchanged. If sandboxd serves the manifest from its cache, Harbor sees no
pull. Local Docker hits and Nydus range reads also leave `pull_time` unchanged.

When neither timestamp is within the window, the next scheduled retention
run can remove the image even with free space available. A running sandbox
can then lose access to uncached layers. Allow storage headroom for the
retention window and GC delay. Reaching quota can block pushes.

When upgrading, drain old publishers and keep their repositories available
until dependent sandboxes and checkpoints expire. Start with a fresh prefix.
