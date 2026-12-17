# DinD image runner

Use the runner to start a fresh Linux/amd64 runsc sandbox for a task that
already invokes Docker. The task supplies its Docker names and registry
references pinned by SHA-256 digest. OCI and prebuilt Nydus images can share the
same plan. The worker provides the read-only image roots, and the sandbox owns
its Docker state and writable layers.

## Build

Build both images from the same AKernel checkout. The runner installs that
checkout's SDK and builds the client image bridge for its own Linux
architecture. Build the DinD guest for Linux/amd64. It contains the guest
bridge and the Docker startup tools.

```sh
docker buildx build --target runner --load -f builder/dind/Dockerfile -t akernel-dind-runner:local .
docker buildx build --target dind --platform linux/amd64 --load -f builder/dind/Dockerfile -t akernel-dind:local .
```

Use the deployment's image registry to make the DinD image available to the
workers. Configure the runner with its published digest and record the
source revision and digests of both images when updating the deployment.

## Run a task

Set the [SDK connection and TLS settings](../../sdk/python/README.md#install-and-configure)
in the runner environment. Set `AKERNEL_DIND_IMAGE` to the pinned DinD image
reference. For a private registry, configure read access for the runner and
for the workers. A Docker credential helper used by the runner must be
available inside its image. Pass credentials through the deployment's
existing environment or secret mounts.

Supply the workload's image mapping and original command. The values in
`--images` contain the registry and repository as well as the digest. The
following command passes the service endpoint, token and DinD image to the
runner.

```sh
docker run --rm \
  -e AKERNEL_SERVER_ADDRESS -e AKERNEL_GATEWAY_ADDRESS -e AKERNEL_VERIFY_TLS \
  -e AKERNEL_TOKEN -e AKERNEL_DIND_IMAGE \
  akernel-dind-runner:local \
  --images '{"task:current":"registry.example/team/task@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}' \
  -- docker run --rm --pull=never task:current
```

The runner starts Docker with the bridge already in the guest image, forwards
the command's output and returns its exit code. A signal termination returns
`128 + signal number`. On sandbox deletion failure, the runner reports the
sandbox ID on stderr and returns 1 if the workload succeeded. It preserves a
nonzero workload exit status.

The runner requests 4 GiB of sandbox storage. Set `--timeout` to change the
command wait deadline from its default of 60 seconds. Retryable status-read
failures reuse the existing command and its remaining wait budget. When the
deadline is reached, the runner tries to cancel the command and then gives the
SDK up to five seconds to collect more output. It forwards the available output and returns
124 after attempting sandbox cleanup. Use `-- sh -c '...'` for shell syntax.
The sandbox is scoped to the command.

Use a runsc worker pool where every eligible worker supports the requested
image format. See the [SDK guide](../../sdk/python/README.md#prepare-named-docker-images-in-a-fresh-sandbox)
for worker requirements and snapshot-based workloads.

### Run with a managed profile

Use `--managed-profile` to run workloads that discover images after startup.
The authorized profile selects the guest image, Registry prefix, remote
builder and storage floor. For example, with the busybox repository enabled
in the tools image, run this inside the configured runner container:

```sh
python /usr/local/lib/akernel/dind-runner.py --managed-profile harbor-v1 \
  --timeout 300 -- docker run --rm busybox:1.37 echo ready
```

See the [strict Engine instructions](../managed-docker/README.md#strict-engine-for-dynamic-dind-images)
for packaging, source authorization, build/load/commit behavior and pull policies.
