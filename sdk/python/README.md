# AKernel Python SDK

For native Docker builds, Compose and checkpoint recovery, see [Docker in your own sandbox](#run-docker-in-your-own-sandbox-image).

`akernel-sdk` is the Python interface for creating and managing remote AKernel
sandboxes. Applications use one stable API for commands, files, interactive
PTYs, port forwarding, and reverse tunnels.

## Navigation

- [AKernel Python SDK](#akernel-python-sdk)
  - [Navigation](#navigation)
  - [Install and configure](#install-and-configure)
  - [Experimental Ray Sandbox backend](#experimental-ray-sandbox-backend)
  - [Create a sandbox](#create-a-sandbox)
    - [Experimental GPU and writable storage](#experimental-gpu-and-writable-storage)
    - [Selective HTTP egress](#selective-http-egress)
    - [Network ACLs](#network-acls)
  - [Sandbox runtimes](#sandbox-runtimes)
  - [Commands](#commands)
  - [Filesystem](#filesystem)
  - [Interactive PTYs](#interactive-ptys)
  - [Port forwarding](#port-forwarding)
  - [Lifecycle compatibility](#lifecycle-compatibility)
  - [Reusable snapshots](#reusable-snapshots)
  - [Local failover and reload](#local-failover-and-reload)
  - [Reverse tunnels](#reverse-tunnels)
  - [Rootfs and mounts](#rootfs-and-mounts)
  - [Launch from a Dockerfile](#launch-from-a-dockerfile)
  - [Resources and lifecycle](#resources-and-lifecycle)
  - [CLI](#cli)
  - [Examples and tests](#examples-and-tests)
  - [Public value types](#public-value-types)

## Install and configure

AKernel SDK requires Python 3.10 or newer.

This guide describes the SDK at the selected source revision or release tag.
For package installations, read the guide at the corresponding release tag and
consult the [release notes](https://github.com/inclusionAI/AKernel/releases) for
version-specific feature availability and changes.

Install the stable SDK from PyPI:

```bash
python -m pip install akernel-sdk
```

To include published release candidates:

```bash
python -m pip install --pre akernel-sdk
```

Choose an SDK version compatible with the deployed backend and pin its exact
published version for reproducible installations. To install from source, pin
the tested commit and run from the repository root:

```bash
python -m pip install ./sdk/python
```

For source builds, record the commit and artifact digest as well as the package
version; version metadata alone may not identify unpublished source changes.

The SDK's ADX dependency is declared in [pyproject.toml](./pyproject.toml).
The ADX adapter translates the public AKernel `Sandbox` API
to `adx_environment.Environment`. Deploy a matching ADX release exposing
`/api/environment/v1` for lifecycle, resources and command subscriptions.

Source installs and CI resolve the declared ADX dependency from the package index.
CI checks AKernel wheel and source distribution installs in separate clean
environments, including `pip check`, imports, version checks, and the `ak` CLI.

Configure the public AKernel entrypoint and the deployment token:

```bash
export AKERNEL_SERVER_ADDRESS="akernel.example.com"
export AKERNEL_TOKEN="<token>"
```

Address behavior is deterministic:

- A host or IP without a port uses HTTPS/WSS on 443 for the frontend and HTTP
  on 80 for public sandbox port URLs.
- `host:port` preserves shared-port behavior: control uses HTTPS/WSS and
  public sandbox URLs use HTTP/WS on that explicit port.
- `AKERNEL_GATEWAY_ADDRESS` overrides only the port-forwarding and reverse
  tunnel data endpoint for nonstandard ports or TLS gateways. An override
  without a scheme uses HTTP/WS. Scheme-qualified overrides without a port
  use 443 for HTTPS/WSS and 80 for HTTP/WS; an explicit port is preserved.
  Exec and file transfer continue to use `AKERNEL_SERVER_ADDRESS`.

For a shared HTTPS control and tunnel entrypoint, set both addresses explicitly:

```bash
export AKERNEL_SERVER_ADDRESS="https://akernel.example.com"
export AKERNEL_GATEWAY_ADDRESS="$AKERNEL_SERVER_ADDRESS"
```

The shell expands the double-quoted variable in this example. The SDK does not expand `$NAME` or `${NAME}` within address values and rejects unresolved variables before creating a sandbox. Use literal URLs in configuration files whose loader does not expand variables.

### TLS certificate verification

`AKERNEL_VERIFY_TLS` controls certificate-chain and hostname verification for
the SDK's HTTPS control, command and file requests, command-watch WebSockets,
PTYs, CLI inventory/deletion and resource queries. It defaults to `0` to retain
the current self-signed deployment behavior. HTTPS still encrypts the connection
with this default, but does not authenticate the server certificate.

For an entrypoint with a certificate trusted by the default certificate stores:

```bash
export AKERNEL_VERIFY_TLS=1
```

For a private CA or a standalone self-signed certificate, additionally configure
the trusted PEM bundle before the first SDK operation:

```bash
export AKERNEL_VERIFY_TLS=1
export SSL_CERT_FILE="/path/to/trusted-ca-or-certificate.pem"
```

The standalone operator can provide the existing
`<data-directory>/adx/tls/ingress-public.pem` file. For Kubernetes, the operator
can provide `public.pem` from the configured ADX TLS Secret. This is public
certificate material; clients do not need the server's private key or the
administrator API key to establish certificate trust. Use the hostname or IP
listed in the certificate's subject alternative names. The default standalone
certificate covers `localhost` and `127.0.0.1`; replace it with a certificate
matching the public hostname for remote access.

The CLI accepts global options before the subcommand:

```bash
ak --verify-tls list
ak --ca-file /path/to/trusted-ca-or-certificate.pem resources
ak --ca-file /path/to/trusted-ca-or-certificate.pem exec <sandbox-id>
```

`--ca-file` configures `SSL_CERT_FILE` and enables verification. The explicit
`--no-verify-tls` option selects the existing unverified mode and cannot be
combined with `--ca-file`. Environment boolean values accept `1/true/yes/on`
and `0/false/no/off`; invalid values fail rather than disabling verification.

CA loading follows the underlying transport when verification is enabled:

| Transport | Trust-source contract |
|---|---|
| SDK control, command and file HTTP requests (HTTPX) | A nonempty `SSL_CERT_FILE` takes precedence over `SSL_CERT_DIR` and is loaded explicitly. A missing or malformed file raises an error during client construction, even if the directory contains a usable CA. If no file is selected, HTTPX uses `SSL_CERT_DIR` when set, otherwise its default CA bundle. |
| CLI inventory/deletion, SDK resource queries, PTY and command-watch (Python SSL/OpenSSL) | Use OpenSSL's default trust paths, including `SSL_CERT_FILE` and `SSL_CERT_DIR`. A missing or malformed file can be ignored while a usable CA directory still validates the server. |

`--ca-file` sets the process trust-file variable; it does not restrict all
transports to that file as their sole trust source or guarantee an error for
an invalid path. Check the selected PEM file before use. For a private CA,
configure a valid file and unset `SSL_CERT_DIR` to avoid an additional
environment-selected directory; OpenSSL can still use its default trust paths.
These loading differences do not disable certificate-chain or hostname checks
in verified mode. When verification is off, these service transports do not
load the CA sources to authenticate the server.

Verification failures do not fall back to unverified TLS. The process backend
and dependency HTTP pools retain their configuration, so set trust and
verification before first use; restart the client after changing CA material.

Certificate issuance and renewal remain deployment responsibilities. Registry
TLS, reverse-tunnel upstream HTTPS trust and SSH host keys have separate
configuration; this setting controls the AKernel service connection.

## Experimental Ray Sandbox backend

ADX remains the default. To use an existing
[Ray Sandbox HTTP service](https://docs.ray.io/en/latest/core/sandboxes.html#http-api-service),
set the backend before importing `akernel_sdk`. Use the HTTP(S) service
origin and supply the bearer token separately. The SDK rejects addresses
with credentials, a path prefix, a query or a fragment. The client uses
HTTPX and needs no local Ray installation.

```bash
export AKERNEL_BACKEND=ray
export AKERNEL_SERVER_ADDRESS=https://ray-sandbox.example.com
export AKERNEL_TOKEN="<ray-service-token>"
export AKERNEL_VERIFY_TLS=1
```

```python
from akernel_sdk import Sandbox

with Sandbox(image="python:3.12-slim", cpu=1000, memory=1024) as sb:
    sb.files.write("/tmp/message", "hello")
    print(sb.commands.run("cat /tmp/message", check=True).stdout)
    assert sb.files.read("/tmp/message") == "hello"
```

Ray requires an explicit `image`. Use a public OCI image with `/bin/sh` for
SDK commands and workers that can enforce CPU and memory limits. Ray requires
a CPU limit of at least 10 millicores. If `cpu_limit` is zero, the SDK uses
`cpu` as the limit. A smaller request is valid with a sufficient explicit
limit. The SDK requests a writable root and uses Ray's default isolated
network. Ray accepts up to 16 labels with 1–256 characters per key and up
to 256 per value.

The SDK omits `ttl_seconds`, so Ray applies `max_ttl_seconds` (7 days by
default) regardless of activity. The timer starts when the host actor
begins booting. It cannot reclaim an actor still waiting for placement.
The SDK rejects custom `idle_timeout` values and selective HTTP `access` rules.

`schedule_timeout` bounds submission and waiting for placement. Image pull
and startup use the remaining `create_timeout`. If scheduling times out after
Ray returns a new sandbox ID, the SDK requests deletion. Ray may take its
full scheduling grace period (60 seconds by default) to acknowledge it.
Ray can report `terminating` during scheduling or a slow runtime deletion.
Create rollback accepts this acknowledgement. For an explicit deletion,
the SDK then polls status until Ray reports termination or the sandbox is
gone. A timeout leaves the outcome unknown. After Ray acknowledges a
queued deletion, retries through the same SDK client resume polling.
This also applies to context exit and `Sandbox.kill_by_id()`.

The SDK allows up to 10 extra seconds to observe a command's final result
without extending its execution limit. If submission is ambiguous,
`BackendOperationError` carries the sandbox ID in `environment_id` and
`outcome="unknown"`. The command may have started even if `command_id`
is missing. Check its effects before submitting it again.

If the create response is lost, `BackendOperationError.operation_id` holds
Ray's `client_token` and `outcome` is `"unknown"`. A sandbox created by that
request can remain until its TTL expires unless you delete it by ID.
Each new `Sandbox(...)` uses a fresh token. To retry the same operation,
send the same create options and token to Ray's `POST /api/v1/sandboxes`.
This can create a sandbox if the original is gone. Verify the returned ID
before calling `Sandbox.kill_by_id()`.

This backend supports foreground commands, absolute-path file reads and
writes, status and deletion. When Ray supplies an error message for a failed
sandbox, `get_info()` exposes it in `SandboxInfo.failure["message"]`.
Ray omits permissions and modification time from write responses, so
`EntryInfo` reports `""` and `0.0` for those fields.
`close()` disconnects locally. Context exit and `kill()` wait for logical
termination. PTYs, snapshots, port forwarding and the `ak` CLI are unavailable.

## Create a sandbox

```python
from akernel_sdk import Sandbox

with Sandbox(cpu=1000, memory=2048) as sandbox:
    result = sandbox.commands.run("printf hello")
    print(result.stdout)
```

The constructor accepts:

```python
Sandbox(
    image: str | None = None,
    rootfs: S3Config | None = None,
    runtime: str = "runsc",
    cpu: int = 1000,
    memory: int = 4096,
    cpu_limit: int = 0,
    mem_limit: int = 0,
    idle_timeout: int = 300,
    schedule_timeout: int = 30,
    env: dict[str, str] | None = None,
    name: str | None = None,
    cwd: str | None = None,
    port_forwardings: list[int] | None = None,
    mounts: list[Mount] | None = None,
    reverse_tunnel: HttpReverseTunnel | None = None,
    detached: bool = False,
    node_id: str | None = None,
    *,
    labels: Mapping[str, str] | None = None,
    xpu: str | None = None,
    storage_mb: int | None = None,
    storage_limit_mb: int = 0,
    network_policy: NetworkPolicy | None = None,
    access: Access | None = None,
    dockerfile: DockerfileLaunch | None = None,
    extra_config: Mapping[str, object] | None = None,
)
```

### Environment labels

Pass `labels` to `Sandbox(...)` or `Sandbox.create(...)` to label the new
ADX Environment. A snapshot restore accepts the same option through
`Sandbox.create(snapshot_id, labels=...)` or `Sandbox.from_snapshot(...)`.

```python
from akernel_sdk import Sandbox

with Sandbox.create(labels={"team": "search", "workload": "indexer"}) as sandbox:
    print(sandbox.id)
```

Use up to 256 string pairs. Keys must contain a non-whitespace character
and cannot contain `:` or `=`. Omitting `labels` leaves the field out of
the request. An explicit `{}` sends an empty map. Labels are independent
of node placement, process environment variables and runtime `extra_config`.
Reusing a named sandbox does not update its labels.

Keep secrets out of labels. Deployments that enable Coordinator label
export can expose eligible labels in `adx_environment_info` metrics.

### Experimental GPU and writable storage

Request a whole NVIDIA GPU by type, exact product model, and count:

```python
with Sandbox(xpu="gpu:l20:1") as sandbox:
    print(sandbox.commands.run("nvidia-smi -L").stdout)
```

The `type:model:count` value is case-insensitive and canonicalized to lower
case. The model is required and matched exactly; wildcard models are not
supported. The bundled backend currently requires the gVisor `runsc` runtime
and a node configured for gVisor nvproxy. Runtime compatibility is validated
by the backend rather than the SDK.

Set the storage scheduling quota and actual writable root filesystem hard limit
in MiB:

```python
with Sandbox(storage_mb=4 * 1024, storage_limit_mb=20 * 1024) as sandbox:
    print(sandbox.commands.run("df -h /").stdout)
```

`storage_mb` is the scheduling quota: the storage amount reserved when placing
the sandbox. `storage_limit_mb` is the actual hard limit on writable-root
capacity. In this example, scheduling reserves 4 GiB while the writable root
can grow up to 20 GiB. Reserving less than the hard limit permits storage
overcommit; the limit does not guarantee that the node has enough physical
space for all sandboxes to reach their limits simultaneously.

`storage_limit_mb=0` follows `storage_mb`, or the cluster default when the
scheduling quota is omitted. If only a positive limit is given, the backend
also reserves that amount for scheduling. A positive limit must be at least
the explicit scheduling quota. Limits must be nonnegative integers; booleans
are rejected.

Explicit writable storage quotas are supported by `runsc` and Firecracker
and use sandboxd's disk-backed filestore (ext4 in the bundled standalone
deployment, XFS in the Terraform-managed Aliyun profile). Runtime compatibility
is validated by the backend. If `storage_limit_mb` is not supported by the
selected backend, a nonzero value fails explicitly. See
[`examples/gpu_sandbox.py`](./examples/gpu_sandbox.py) and
[`examples/storage_sandbox.py`](./examples/storage_sandbox.py).

### Selective HTTP egress

Use `access=` with an administrator key on a
[worker with selective egress enabled](../../deploy/README.md#selective-http-egress).
Reinstall with the dependencies pinned in [pyproject.toml](pyproject.toml)
when upgrading an existing client.
Passing access with a dependency that lacks inline access support raises
`UnsupportedBackendFeatureError` before creation.

```python
from akernel_sdk import Access, Rule, Sandbox

access = Access(rules=[Rule.http(
    "reports.example.org", port=80, method="POST",
    set_request_headers={"X-Report-Source": "build-agent"},
)])
with Sandbox(access=access) as sandbox:
    print(sandbox.commands.run("hostname").stdout)
```

Omit `path_exact` for dynamic POST paths. Set it to a path such as
`/v1/reports` to restrict the match. Omit `method` to match any supported
method. The proxy replaces matching header names case-insensitively.
**Use only non-secret header values.** ADX stores them in plain configuration.
Access applies to IPv4 HTTP/1.1 requests using managed DNS. Other destinations
remain subject to `network_policy`. Access alone does not enforce a deny-by-default
network policy. Use `Sandbox(...)` or `Sandbox.create(...)` for fresh sandboxes.
Snapshots and forked children do not inherit these rules. Supply them explicitly
with `Sandbox.create(snapshot_id, access=access)` or
`Sandbox.from_snapshot(snapshot_id, access=access)`. Updating the network ACL
does not replace the HTTP rules. See [the example](examples/selective_egress.py).

### Network ACLs

Omit `network_policy` to leave all sandbox networking unrestricted. An empty
`NetworkPolicy()` is equivalent and is omitted from the creation request:

```python
from akernel_sdk import NetworkPolicy, Sandbox

with Sandbox() as unrestricted:
    print(unrestricted.commands.run("python3 -c 'import socket; "
                                    "socket.getaddrinfo(\"github.com\", 443)'"))
```

Block new sandbox flows except the YuanRong control proxy and published
sandbox-port routes with the compatibility helper:

```python
with Sandbox(network_policy=NetworkPolicy.block()) as sandbox:
    result = sandbox.commands.run("printf 'control plane still works'")
    assert result.exit_code == 0
```

Commands and lifecycle operations continue to work in block mode. The policy
also publishes the sandbox targets required by direct filesystem I/O, reverse
tunnels, and explicit `port_forwardings`. Replies on those allowed paths are
stateful. Other new network flows remain denied.

Deny conventional DNS lookups for exact names or leading `*.` suffix
patterns:

```python
policy = NetworkPolicy.deny_dns("github.com", "*.github.com")
with Sandbox(network_policy=policy) as sandbox:
    blocked = sandbox.commands.run(
        "python3 -c 'import socket; socket.getaddrinfo(\"github.com\", 443)'"
    )
    assert blocked.exit_code != 0
```

An exact pattern matches only that name. For example, `github.com` does not
match `api.github.com`, while `*.github.com` matches descendants but not
the apex. Supply both when both should be denied. Patterns are normalized to
lower-case ASCII without a trailing dot; international names are converted to
punycode. Each pattern may be an exact name or begin with one leading
`*.`. The remaining name is at most 253 characters; each dot-separated label
is 1-63 letters, digits, underscores, or hyphens, and a hyphen cannot start or
end a label. Other wildcard placements and `?` are rejected.

Create an egress allowlist with the high-level helper. Rules may select an
IPv4 address or CIDR, an exact or leading-wildcard DNS name, TCP or UDP peer
ports, and a priority:

```python
from akernel_sdk import NetworkRule, PortRange

policy = NetworkPolicy.allowlist(
    [
        NetworkRule(
            domain="*.example.com",
            protocol="tcp",
            port_range=PortRange(443),
            priority=200,
        ),
        NetworkRule(
            cidr="192.0.2.10",
            protocol="tcp",
            port_range=PortRange(8000, 8010),
        ),
    ]
)
with Sandbox(network_policy=policy) as sandbox:
    print(sandbox.commands.run("curl https://api.example.com").stdout)
```
Replace the complete policy of a running sandbox atomically with
`update_network_policy`. Passing `None` or an empty `NetworkPolicy()`
clears the policy and restores unrestricted networking:

```python
with Sandbox() as sandbox:
    sandbox.update_network_policy(NetworkPolicy.block())
    sandbox.update_network_policy(
        NetworkPolicy.deny_dns("github.com", "*.github.com")
    )
    sandbox.update_network_policy(None)
```

The desired policy survives sandboxd restarts, explicit reloads, and same-node
failover. Dynamic replacement is supported by the default
bundled backend.

For independent ingress and egress defaults, deny rules, sandbox-side port
ranges, DNS allowlists, or stateless matching, construct the schema v2 model
directly with `TrafficPolicy`, `NetworkRule`, `DNSPolicy`, and `DNSRule`.
Traffic rules are evaluated by highest priority first; an equal-priority deny
wins. Stateful mode is the default and permits reply traffic. Priority
`4294967295` is reserved for control-plane and published-port rules, so user
priorities are limited to `1..4294967294`.
In stateless mode, a protected published-port rule covers ingress only; add an
explicit egress rule for the matching sandbox source port when the application
must send a reply. This avoids turning a published port into an unrestricted
egress escape hatch.

Domain traffic rules authorize IPv4 addresses learned from an allowed
original DNS query, following its complete CNAME chain. The authorization
uses the answer TTL, clamped to 1..3600 seconds, and is replaced when the name
is resolved again with an IPv4 A or ANY query. Existing connections that
depended on an expired or replaced authorization are removed. Parallel AAAA
queries do not revoke IPv4 grants. DNS names not covered by a domain traffic
rule can still resolve when the DNS policy allows the query, but their answers
do not grant packet access. While a DNS policy or domain traffic rule is
active, ordinary TCP and UDP DNS is accepted only through sandboxd's managed
resolver; a traffic rule for another port-53 resolver does not bypass it.
The resulting enforcement is at IPv4 and transport layers. Another virtual
host sharing an authorized address and port is not distinguishable; use an
application proxy when hostname-level isolation is required.

Network policy replacement uses whole-policy semantics. The legacy
`block_network` and `dns_blacklist` fields cannot be combined with schema v2
sections. DNS policies cover ordinary UDP and TCP DNS and return a refused
response for denied queries; DNS-over-HTTPS and connections to a known IP are
outside DNS filtering. Packet rules are IPv4. sandboxd accepts 256 combined
traffic rules; the backend reserves entries from that limit for the Function
Proxy and each distinct published sandbox port. IPv6 traffic is dropped
whenever a traffic or DNS policy is active, preventing an alternate resolver
from bypassing the IPv4 policy. Arbitrary non-IP Ethernet protocols are
outside the portable ACL contract. Domain and DNS patterns are normalized
through IDNA.

See [`examples/network_policy.py`](./examples/network_policy.py) for the
compatibility modes and generic allowlist. Deployment nodes must have network
ACL support enabled; the bundled standalone, Helm, and Terraform
configurations enable it. Drain existing sandboxes before upgrading a node to
an ACL-enabled sandboxd configuration, as described in the
[deployment guide](../../deploy/README.md#network-acls).

## Sandbox runtimes

AKernel uses the gVisor `runsc` runtime when `runtime` is omitted. Runtime
identifiers and optional `extra_config` are forwarded to the selected backend
instead of being restricted or interpreted by an SDK-owned registry. Values in
`extra_config` must be JSON-compatible. The bundled deployment advertises
`runsc`, Kata Containers, and Firecracker by default when their host
prerequisites are available.

Kata and Firecracker require at least one cluster node whose sandboxd instance
successfully initialized the requested runtime with a usable `/dev/kvm`
device. Nodes without KVM remain available for runsc workloads and do not
advertise either VM runtime. The bundled Firecracker configuration disables
virtio-fs and uses EROFS image roots and mounts. OCI/Nydus image roots and
HostPath directories require an operator-enabled compatible virtio-fs profile;
see [enabling Firecracker directory access](#enabling-firecracker-directory-access).
OCI image mounts, GPUs, and nested KVM remain unsupported.

The all-in-one image can optionally package a native Linux `runc` backend.
Operators build it with `AKERNEL_ENABLE_RUNC=true` and enable it explicitly
because it provides host-kernel container isolation, not the user-space kernel
boundary of runsc. Guided cloud profiles use
`make config ENABLE_RUNC=true`; standalone deployments use
`AKERNEL_ENABLE_RUNC=true`, and direct Helm deployments use
`node.config.sandboxd.enableRunc=true`. After it is advertised:

```python
with Sandbox(runtime="runc") as sandbox:
    print(sandbox.commands.run("uname -s").stdout)

with Sandbox(
    runtime="runc",
    extra_config={"enableKVM": True},
) as sandbox_with_kvm:
    print(sandbox_with_kvm.commands.run("test -c /dev/kvm").exit_code)
```

`enableKVM` is owned by the runc backend and requires a usable `/dev/kvm` on
the selected node. Runc supports OCI/EROFS root filesystems, read-only mounts,
networking, command execution, and the default writable overlay. Experimental
GPU requests remain runsc-only; explicit `storage_mb` quotas are supported by
runsc and Firecracker. See the
[sandbox runtime comparison](../../src/sandboxd/doc/runtime.md) for the
runtime capability boundaries.

See [`examples/sandbox_runtime.py`](./examples/sandbox_runtime.py) for a runnable example.

## Commands

Run a foreground command:

```python
result = sandbox.commands.run(
    "printf $GREETING",
    envs={"GREETING": "hello"},
    cwd="/tmp",
    timeout=60,
)
print(result.stdout, result.stderr, result.exit_code)
```

Run and control a background command:

```python
handle = sandbox.commands.run("sleep 30", background=True)
print(handle.pid)

for process in sandbox.commands.list():
    print(process.pid, process.command, process.running)

handle.kill()
```

Enable stdin only when it is needed:

```python
handle = sandbox.commands.run("wc -l", background=True, stdin=True)
handle.send_stdin("one\ntwo\n")
handle.close_stdin()
result = handle.wait(timeout=15)
```

Commands can be reattached by stable `command_id` (preferred) or an observed
PID without submitting them again. A returned handle binds its stable ID once;
reusing the same PID for another command cannot redirect its identity, wait,
stdin or kill operations. Direct PID operations remain convenience lookups:

```python
handle = sandbox.commands.run("sleep 2; printf done", background=True)
command_id = handle.command_id
sandbox.close()
attached = Sandbox.connect(sandbox.sandbox_id)
try:
    result = attached.commands.connect(command_id).wait(timeout=30, check=True)
finally:
    attached.close()
```

`check=True` on run/wait opts into `CommandExitException` for nonzero exit,
retaining stdout, stderr and exit_code, and `TimeoutException` for an unfinished
observation. The default continues returning `CommandResult`. Authentication,
permission, missing-resource, timeout, rate-limit and service-busy exceptions
subclass `BackendOperationError` and retain structured service context.

An ADX foreground command deadline raises `TimeoutException` with its native
error code and any available partial `command_result`. Its message identifies
the deadline; stdout/stderr remain command output. A wait deadline does not
establish a terminal remote exit. Managed builds and Compose operations retain
available partial output in their configured logs, preserving the original
exception if local log persistence fails.

Foreground commands return a backend-neutral `CommandResult`. Background
commands return an AKernel `CommandHandle`; its lifecycle operations are
delegated to the selected backend.

With the ADX backend, `handle.wait(timeout)` returns
`CommandResult(exit_code=None, status="RUNNING", error_code="WAIT_TIMEOUT")`
when the wait deadline expires. The command keeps running; a later `wait()` can
observe its completion. `handle.kill()` and `sandbox.commands.kill(pid)` return
`False` when the command does not exist or has already finished.

PTY session wrappers are not retained by the factory after the caller releases
them. A successful `wait()` also removes the completed session from its tracked
sessions. A wait timeout keeps the session active; use `close()` or a context
manager to terminate an interactive session explicitly.

## Filesystem

```python
sandbox.files.write("/tmp/message.txt", "hello")
print(sandbox.files.read("/tmp/message.txt"))

sandbox.files.write("/tmp/data.bin", b"\x00\x01")
print(sandbox.files.read("/tmp/data.bin", format="bytes"))

for entry in sandbox.files.list("/tmp"):
    print(entry.path, entry.type, entry.size)

sandbox.files.make_dir("/workspace")
sandbox.files.rename("/tmp/message.txt", "/workspace/message.txt")
sandbox.files.remove("/workspace/message.txt")
```

Copy local files or directories through the ADX file-transfer API:

```python
sandbox.files.copy_from_local("./project", "/workspace/project")
sandbox.files.copy_to_local("/workspace/result.json", "./result.json")
```

Stream a completed artifact without writing a local copy or loading the whole file:

```python
import hashlib

digest = hashlib.sha256()
with sandbox.files.stream_file("/workspace/output.zip", timeout=1800) as chunks:
    for chunk in chunks:
        digest.update(chunk)
    if not chunks.completed:
        raise RuntimeError("file stream was cancelled before completion")
artifact_sha256 = digest.hexdigest()
```

`stream_file(path, *, chunk_size=262144, timeout=None)` returns a synchronous
iterator with `close()`, `closed`, `completed`, and `with` support. Chunks are nonempty bytes
of at most `chunk_size`; reads occur only when the caller requests the next chunk.
The source must remain unchanged throughout the transfer. Direct downloads resume
interrupted or short responses at the delivered offset; invalid ranges, an ignored
resume Range, conflicting lengths and excess bytes fail without replaying data.
Explicit non-direct clients use bounded RPC reads. Symlinks follow the download
API and use response length information instead of the link's own stat size.

The timeout starts on first iteration and includes metadata, retries and consumer
waits. None uses `ADX_DIRECT_DOWNLOAD_TIMEOUT` (300 seconds); a negative value
disables the total deadline. The SDK checks this budget before and after each
read. For download requests with a finite budget, the socket read timeout is
set when the request starts to the smaller of the remaining budget and
`ADX_DIRECT_DOWNLOAD_IDLE_TIMEOUT` (30 seconds by default). Consumer waits do
not shorten that already-selected socket timeout.
If a subsequent socket read stalls, it can therefore overrun the remaining
budget by almost that original read timeout before the SDK raises
`TimeoutException`. For example, with `timeout=1`, an immediate first byte and
a 0.8-second consumer pause, the next stalled read can return the timeout at
about 1.8 seconds. A pause that already exhausts the budget fails before the
next read. This is a synchronous read budget, not a hard wall-clock deadline for
the whole upload; use a smaller idle timeout when prompt detection of a stalled
source matters.

Iteration errors use public SDK exceptions and retain service error codes and
the original cause. `FILE_NOT_FOUND` codes and the legacy `file.stat` HTTP 400
response whose message identifies the requested path map to `NotFoundException`.
The legacy response's status remains 400 and its code remains `None` when the
service provided no code. Other HTTP 400 errors remain `BackendOperationError`.

Close the stream on early exit or cancellation. One thread may iterate while
another calls `close()`. Closing marks `closed` immediately, stops subsequent
reads and releases an active download response without closing the shared
client. It does not wait for the reader thread to exit; an in-progress download
read can take until its socket timeout to return.

The initial `file.stat` metadata request is not interrupted by `close()`.
`ADX_DIRECT_DOWNLOAD_IDLE_TIMEOUT` applies to download requests, including
response-body reads, but does not bound metadata lookup. With a negative total
timeout, metadata has no SDK read timeout, so a stalled request can keep the
reader blocked after `close()` until the server responds or the transport
fails. Use a finite total timeout when cancellation must bound the wait for
stalled metadata. Once that request returns, a closed stream does not start
the download.

A plain `break` does not close a retained stream, and the SDK starts no reader
or watchdog thread.
`closed` includes completion, failure and cancellation. `completed` becomes true
only after successful iteration and available length checks. Early close leaves
it false, even if iteration then ends without an exception; closing a completed
stream preserves the successful result.

SDK buffers do not grow with file size. Application queues and in-flight multipart
bodies require their own memory limit. Finish an object-store upload only when
`stream.completed` is true and abort unfinished multipart uploads on failure
or cancellation. The SDK owns only the source stream. See
[`examples/stream_file.py`](examples/stream_file.py) for a runnable hashing example.

## Interactive PTYs

Use `sandbox.pty` for an interactive byte stream with stdin, streaming output, terminal resizing, and an exit status:

```python
import sys

from akernel_sdk import Sandbox


def write_output(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


with Sandbox() as sandbox:
    with sandbox.pty.create(on_data=write_output) as session:
        session.send_stdin(b"echo hello from PTY\n")
        session.resize(rows=40, cols=120)
        session.send_stdin(b"exit 7\n")
        print(session.wait())
```

PTY output remains bytes so the SDK does not guess the terminal encoding. Use `session.close_stdin()` to signal end-of-input while continuing to receive output. A session belongs to its WebSocket connection: closing it terminates the remote interactive process, and reconnecting to an existing session is not supported.

Use `sandbox.commands` instead when the caller needs separate stdout and stderr, a complete `CommandResult`, or a controllable background process. The former `Shell` API and its actor `bash_*` methods were removed before the v0.1.0 public API was released.

## Port forwarding

Declare each sandbox port at creation time:

```python
from akernel_sdk import Sandbox

with Sandbox(port_forwardings=[8080]) as sandbox:
    server = sandbox.commands.run(
        "python3 -m http.server 8080 --bind 0.0.0.0",
        background=True,
    )
    print(sandbox.get_port_url(8080))
    server.kill()
```

`get_port_url()` rejects undeclared ports. Pass `internal=True` only when a
deployment operator explicitly wants the direct ADX Ingress address instead of the
public gateway.

## Lifecycle compatibility

These APIs follow E2B's Python naming while preserving AKernel's existing
constructor, ID, detached cleanup, command-result and creation-budget contracts.

```python
from akernel_sdk import Client, SandboxQuery, SandboxState

client = Client(api_url="https://akernel.example.com", api_key="<tenant-key>",
                verify_tls=True)
# An explicit Client captures its own API/gateway/token. It neither changes
# os.environ nor redirects top-level Sandbox operations. Specify gateway_address
# when the data gateway differs. Addresses must be HTTP(S) origins without paths.
source = client.Sandbox.create(image="python:3.13-slim", idle_timeout=600)
identity = source.sandbox_id  # source.id remains supported
try:
    source.files.write("/tmp/progress", "saved")
    assert source.pause()  # beta_pause() is an alias; already paused returns False
    source.close()         # closes local transports, retaining the remote sandbox
    restored = client.Sandbox.connect(identity)
    try:
        assert restored.sandbox_id == identity
        assert restored.files.read("/tmp/progress") == "saved"
    finally:
        restored.close()
    print(client.Sandbox.get_info(identity))  # get_by_id(identity) also supported
    pages = client.Sandbox.list(limit=20,
        query=SandboxQuery(state=[SandboxState.RUNNING, SandboxState.PAUSED]))
    while pages.has_next:
        for info in pages.next_items():
            print(info.sandbox_id, info.state)
finally:
    source.close()
    client.Sandbox.kill(identity)  # bool: False means already absent
```

`connect` attaches to Running or resumes Paused under the **same logical ID**.
It does not create a replacement, rerun a Dockerfile, restart a command, or create
`cwd`. It waits for Pausing/Resuming to settle and errors on other states. Its
`timeout` is a logical connection/resume wait budget; transport retry margins and
tunnel initialization can add elapsed time. Supply `port_forwardings` and
`reverse_tunnel` again to reconstruct local routing; do not reuse old PTYs or
streams. A failed attachment closes only local resources and never deletes the
existing sandbox. As with fresh sandboxes, a connected handle's context manager
owns remote deletion unless `detached=True`; use `close()` to retain it.

Pause creates an anonymous in-place checkpoint with permanent retention until
explicit deletion. It is separate from `create_snapshot()`'s reusable catalog
snapshot and `from_snapshot()`'s new ID. The SDK stops its own reverse tunnel
before pause so that its reconnect loop cannot immediately demand-resume the
sandbox. Other connected clients or inbound traffic may still resume it.
Pause errors and unknown outcomes propagate; False means authoritatively paused.

| Operation | Ownership and result |
| --- | --- |
| `sandbox.close()` | Idempotent local disconnect; does not delete the remote sandbox. Closing PTYs terminates their interactive processes. |
| `sandbox.kill()` / context exit | Existing behavior: owned handles delete remote state and close locally; detached handles only close locally. Returns None. |
| `sandbox.kill(delete_remote=True)` | Explicit remote deletion, including detached or previously closed handles. Failures remain retryable. |
| `Sandbox.kill(id)` / `Sandbox.kill_by_id(id)` | Canonical by-ID deletion, returns bool. False means already absent; permission/network/unknown errors propagate. |
| `Sandbox.delete(sandbox_id=id)` | Explicit by-ID deletion returning None; existing positional `Sandbox.delete(name)` continues to delete a named detached sandbox. |
| `sandbox.get_info()` / `Sandbox.get_info(id)` | Handle or canonical directory query; `get_by_id(id)` is an explicit class alias. |
| `Sandbox.list(query=..., limit=20, next_token=None)` | Lazy paginator. `next_items()` fetches one filtered page, `has_next` and `next_token` retain progress. Errors do not advance the cursor. Default states are Running and Paused. |

### Timeouts and supported backend surface

All budgets use seconds. The constructor, fresh `Sandbox.create()`,
`Sandbox.create(snapshot_id=...)` and compatible `Sandbox.from_snapshot()`
accept `init_timeout=30`, an integer in 1..86400. Booleans are rejected.
The constructor's `create_timeout` and factory/restore `timeout` have identical
logical creation-budget semantics:

- Omitted: derive `schedule_timeout + init_timeout + 30`.
- Explicit: require at least that minimum, preserving the supplied value exactly.
  Invalid combinations raise `ValueError` before allocating an environment;
  fork validates before capturing its temporary snapshot. The 30-second reserve
  follows the supported ADX create contract. AKernel prevents native automatic
  budget expansion rather than silently changing an explicit caller limit.
- Defaults stay scheduling 30, initialization 30, logical creation 90 seconds.
  `ADX_ENVIRONMENT_CREATE_TIMEOUT` does not override the public SDK budget.

```python
# A 120-second initialization policy derives a 180-second create budget.
with Sandbox(init_timeout=120, failover=True) as sandbox:
    print(sandbox.commands.run("echo ready").stdout)
# Sandbox(init_timeout=120, create_timeout=150) raises before allocation.
```

| Budget | Covered stages and limits |
| --- | --- |
| `schedule_timeout` | Central scheduling queue, where that path is used; default 30. |
| `init_timeout` during fresh create / reusable-snapshot restore | Execd initialization and readiness after backend preparation, within the remaining total create deadline. Cold image/checkpoint preparation and runtime start also consume the logical creation budget. |
| `init_timeout` during in-place reload / same-node failover | The retained server execution policy bounds the initialization attempt, including execution preparation, checkpoint materialization, runtime restore, Execd readiness and route activation. It does not bound prior teardown or all reconciliation/cleanup. |
| `create_timeout` / factory `timeout` | Logical creation of a new environment, including admission, preparation, start and publication. Not a running lifetime or a wall-clock guarantee for the Python call or physical cleanup. |
| Client observation / transport | Separate deadlines. Native create transport adds its communication margin; tunnel setup and client bootstrap have independent bounds. Native reload uses 300 seconds plus communication margin (default 30) per transport attempt, with the same operation identity on transport retries. |
| `idle_timeout` | Inactivity before reclamation, not a maximum lifetime. |

The stage coverage above describes the pinned backend packaged by this revision;
initialization is not only Execd work on every lifecycle path. A larger
initialization policy does not extend unrelated backend RPC, transport, task or
command-wait deadlines. Configure cold-image total budgets separately.
`reload()` does not accept per-call initialization or observation overrides.
A `False` reload result is not proof that a server operation was canceled.

Initialization policy persists on the server and is reused by manual reload and
automatic failover, including after `connect()`. Named creation can reuse an
existing environment and does not replace that policy. Reusable-snapshot
restore creates a new environment with the requested policy (default 30), not
a policy inferred from snapshot metadata.

Enable DEBUG logging for `akernel_sdk._backends.adx` to see resolved request
budgets. These diagnostics contain budget scalars and operation/identity fields,
not tokens, environment variables, mounts, runtime configuration or request bodies.
A reused/connected environment's actual policy cannot be queried by this SDK;
reload diagnostics mark it as server-owned rather than reporting a local default
as its effective policy. Creation errors retain server `failure`, `probe_failure`,
request ID and operation ID when supplied; their reason/message identify the
failing stage. Missing server context remains unknown. For reload returning
False, inspect server lifecycle diagnostics for the environment ID; do not retry
rollback or replay the business command to obtain diagnostics.
The maintained `ak` CLI currently exposes inventory, exec and delete, without a
create or restore command.

Timeout configuration uses the Environment lifecycle operations supported by
the declared ADX dependency. The deployed backend must support the documented
creation and recovery semantics.
Custom user metadata and filtering, a running-lifetime deadline/set_timeout,
live command-output callbacks, and per-command user selection are outside this
public SDK surface. They require separately reviewed backend capabilities; the
SDK does not emulate them with scheduler labels, idle timers or output replay.

## Reusable snapshots

Reusable snapshots require a cluster and runtime that support reusable
memory/filesystem snapshots. Unsupported operations fail with the backend's
structured error.

```python
from akernel_sdk import Sandbox

snapshot = None
try:
    with Sandbox(image="python:3.12-slim") as source:
        source.files.write("/tmp/progress", "turn 10")
        snapshot = source.create_snapshot(name="turn-10", timeout=300)
        print(Sandbox.get_snapshot(snapshot.snapshot_id))
        # Source resumes after capture; it can also be deleted independently.

    with Sandbox.create(snapshot.snapshot_id) as restored:
        assert restored.files.read("/tmp/progress") == "turn 10"
finally:
    if snapshot is not None:
        Sandbox.delete_snapshot(snapshot.snapshot_id)
```

| API | Result / semantics |
| --- | --- |
| `sandbox.create_snapshot(name=None, *, timeout=300)` | `SnapshotInfo(snapshot_id, names)`; captures runtime memory and filesystem, then the source continues. Timeout is 1..3600 seconds. |
| `Sandbox.get_snapshot(snapshot_id)` | Query catalog metadata by opaque ID; pending deletion may still return metadata. |
| `Sandbox.list_snapshots(name=None, limit=None, next_token=None)` | Lazy `SnapshotPaginator`; `limit` is the page size. Returns the accessible catalog, optionally filtered by name. |
| `Sandbox.delete_snapshot(snapshot_id)` | Idempotent when absent, returns `None` after acceptance; active references can reject deletion with `SNAPSHOT_IN_USE`. |
| `Sandbox.create(snapshot_id, ...)` | New `Sandbox`, new ID and fresh commands/files/PTY facades; does not delete or change the source. Accepts an ID or `SnapshotInfo`. |
| `Sandbox.from_snapshot(snapshot_id, ...)` | Retained compatibility entry point with the same options, validation, errors and ownership as `create`. |

The naming and paginator pattern follow E2B, including
`Sandbox.create(snapshot.snapshot_id)`. Without a snapshot ID,
`Sandbox.create(image=...)` creates a fresh sandbox, and `Sandbox.create()`
uses the cluster default rootfs. Existing constructors and
`Sandbox.from_snapshot(...)` remain supported. AKernel does not resolve E2B
or agentenv template aliases or another platform's snapshot IDs.
Listing is a class-level catalog operation, including when accessed through an
instance; delete returns `None` because the backend does not distinguish absent from
newly deleted snapshots. Only memory/filesystem capture is exposed; no
unsupported filesystem-only mode or fabricated timestamps/storage metrics.

```python
pages = Sandbox.list_snapshots(name="turn-10", limit=20)
while pages.has_next:
    for snapshot in pages.next_items():
        print(snapshot.snapshot_id, snapshot.names)
# Save pages.next_token between pages to resume a listing later.
```

Restore inherits captured runtime and CPU/memory geometry rather than applying
constructor defaults. It does not replay a Dockerfile, image ENTRYPOINT, CMD or
working-directory creation. `cwd` only sets the command default. `idle_timeout`
(default 300), `schedule_timeout` (30), `init_timeout` (30), `timeout` (schedule timeout + init timeout + 30), `name`,
`detached`, `failover`, `node_id`, `labels`, `port_forwardings`, `mounts`, `reverse_tunnel`
and `network_policy` configure the new environment/client. Rebind the local
`HttpReverseTunnel` target explicitly; source client sockets/PTYs/Python handles
are not restored. Supply `network_policy` explicitly to preserve restrictions:
the pinned ADX backend does not inherit captured execution policy on restore.
An omitted or empty policy uses the backend default. A supplied policy is
applied during creation, before the restored workload is made available.
For mounted external data, consistency and availability remain the caller's
responsibility; restore does not copy node-local HostPath storage.

Snapshots outlive their source and do not expire automatically. Delete them
explicitly. Current ADX rejects deletion with `BackendOperationError` code
`SNAPSHOT_IN_USE` while environments or templates retain references. A rejected
delete leaves the snapshot available. If ADX confirms the delete did not start
and every reported sandbox is already absent from the directory, the SDK
makes up to three new delete requests after waiting 1, 3 and 5 seconds
respectively. Otherwise it returns the conflict without resubmitting. Release
any remaining users before retrying.
Older deployments can accept deletion before references are released. On either
version, an acknowledged delete prevents new restores and never kills existing
sandboxes; physical collection is asynchronous. Catalog records may remain
queryable while Deleting, so a successful
`get_snapshot()` is not a readiness or physical-deletion check. Once collection
marks the snapshot Deleted, the backend returns not-found. The
current backend descriptor exposes only ID and names, not catalog state; the
service validates readiness on `create()` / `from_snapshot()`. Storage locality
and cross-node restore depend on cluster configuration. Capturing complete
process state does not imply a full physical copy: incremental/reflink storage
is a runtime/deployment concern, not selected
by this API. These APIs are separate from anonymous failover/reload checkpoints.

A remote snapshot does not save the host harness conversation or cursor, model
requests, or external service state. Quiesce tools and model streams and pair
local harness state with the returned ID. A restore can execute concurrently
with its source; the harness must fence the old instance before allowing a
recovered agent to proceed. It must not also relaunch an agent whose process
memory has been restored.

`BackendOperationError` preserves status, code, retry/outcome, request ID and
operation ID when supplied. Snapshot creation makes one request attempt. Restore
uses the native transport's same-operation retries (stable request ID); the
public SDK does not initiate a second logical restore. On unknown outcome,
reconcile using the supplied identity instead of blindly calling create/restore
again. Before creation is confirmed, native unknown-outcome context can contain
a lookup name rather than a canonical ID; do not pass it blindly to `ak delete`.
After creation is confirmed, failure context retains the canonical ID. Read-only
route checks retry temporary 409/503 responses within a 10-second retry window,
without recreating the sandbox. A blocking transport call is separately bounded.
Initialization failures, including interruption during tunnel startup, attempt
to delete the known-created clone and preserve the original error. Failed
rollback errors remain in `cleanup_errors` for diagnosis and explicit retry.
See [`examples/snapshots.py`](./examples/snapshots.py).

`timeout` must be at least `schedule_timeout + init_timeout + 30` seconds; shorter budgets raise
`ValueError` before a create request. This prevents the pinned native SDK from
silently increasing the supplied budget. It is the frontend's logical creation
budget, not a wall-clock deadline for the entire Python call: transport margins,
tunnel/readiness setup, facade binding and cleanup can add elapsed time.

## Fork a running sandbox

`sandbox.fork(count=N)` captures one reusable memory/filesystem snapshot and
derives N new running sandboxes. It returns an ordered `list[Sandbox | Exception]`
with exactly one result per requested child. A child failure does not kill
successful siblings; a capture failure raises for the whole call. The source
keeps its ID and idle policy and continues after capture.

```python
from akernel_sdk import ForkCleanupError, Sandbox

children = []
pending_snapshot = None
try:
    with Sandbox(image="python:3.13-slim-bookworm") as source:
        # Explicitly acknowledge this fresh example's unrestricted policy;
        # older API versions omit creation ownership from their responses.
        source.update_network_policy(None)
        source.files.write("/tmp/state", "captured")
        try:
            results = source.fork(count=3)
        except ForkCleanupError as error:
            # Preserve handles even when resource cleanup was not acknowledged.
            children.extend(r for r in error.results if isinstance(r, Sandbox))
            children.extend(error.pending_sandboxes)
            pending_snapshot = error.snapshot_id
            raise
        for result in results:
            if isinstance(result, Exception):
                print("child failed:", result)
            else:
                children.append(result)
                print(result.id, result.files.read("/tmp/state"))
finally:
    # Production callers should attempt every deletion and retain failed IDs.
    for child in children:
        child.kill()
    if pending_snapshot is not None:
        Sandbox.delete_snapshot(pending_snapshot)
```

The maintained [`examples/fork.py`](./examples/fork.py) attempts cleanup for all
known children even when one deletion fails, and preserves workload exceptions.

| Parameter | Meaning |
| --- | --- |
| `count=1` | Integer 1..20; booleans are rejected. |
| `idle_timeout=None` | Child idle timeout in seconds; omitted inherits the source's configured idle timeout. Zero disables idle expiry. |
| `snapshot_timeout=300` | Capture operation deadline in seconds, 1..3600. |
| `restore_timeout=None` | Logical creation budget per child in seconds; minimum/default is the handle's schedule timeout + effective child init timeout + 30. Checked before capture. |
| `init_timeout=None` | Child initialization budget, integer seconds 1..86400. Omission inherits this handle's creation configuration; an override applies only to children. Connected handles use 30 by default. Named reuse retains the handle's requested configuration for children; neither path queries or changes the existing server initialization policy. |

Children inherit captured resources. Fork explicitly supplies the source
client's last acknowledged network policy with each create request, including
successful policy updates since source creation. After an uncertain/interrupted
policy update it refuses to capture until a policy is successfully reapplied.
Serialize policy changes and captures in the application. This differs from a
bare `from_snapshot()` call, which requires an explicit policy for restrictions.
As with restore, the logical create budget excludes client/transport overhead;
the client's cwd, declared ports, mounts and reverse tunnel are rebound with
fresh handles. Children are non-detached owned handles even if the source is
detached. Writes to each child's captured root filesystem and process memory
are independent. External services and writable HostPath mounts remain shared
external state. Quiesce model/tool streams before capture, reconnect affected
connections afterwards, and do not relaunch processes already restored from
memory. Deleting the source or one child does not delete its siblings.

The count/ordered partial-result convention follows
[E2B fork](https://docs.e2b.dev/sandbox/fork). Deliberate differences:

- AKernel provides an instance method, not E2B's additional fork-by-ID
  class variant. There is no separate all-or-nothing `clone()` operation.
- The supported ADX SDK and packaged Environment API have
  snapshot/create/delete primitives but no native batch fork method/route.
  The ADX adapter captures once and then creates children **sequentially**;
  this is multiple requests, not E2B's single server-side fork operation.
- E2B fork's `timeout` is an absolute child lifetime. AKernel exposes
  `idle_timeout` and named operation deadlines instead of promising a lifetime
  its backend does not implement. There is no ambiguous `timeout` alias.
- Only a confirmed new environment's creation policy is trusted. Named reuse
  can retain an older specification even when the constructor succeeds; missing
  ownership confirmation and connected handles are unconfirmed too. Fork fails
  with `NETWORK_POLICY_UNCONFIRMED` before capture until the caller successfully
  reapplies the intended policy with `update_network_policy(policy)`. Passing
  constructor arguments again does not prove they changed an existing sandbox.
- Temporary snapshot deletion is requested after all creates settle. When the
  backend explicitly rejects it with `SNAPSHOT_IN_USE`/`not_started`, each child
  exposes `fork_snapshot_id`; the SDK retains the snapshot and deletes it after
  the last owned child's confirmed `kill()`. `close()` does not release a live
  child's reference. Save the ID if deleting children by ID, from another client,
  or after a client restart; then delete the snapshot explicitly after its users
  are released. No background or garbage-collection deletion is performed.
  Other initial cleanup failures raise `ForkCleanupError`: `results` retains
  successful child handles, `snapshot_id` supports retrying deletion, and
  `cleanup_error` preserves the original error. A failed client binding whose
  child deletion fails or is unconfirmed is retained in `pending_sandboxes`;
  retry `kill()` after deciding that remote deletion is intended.
  Actual cleanup exceptions are in `child_cleanup_errors`; local-only closure
  need not raise one. With no other cleanup error, `cleanup_error.code` is the
  SDK-generated `CLEANUP_UNCONFIRMED` (`outcome="not_started"` for remote
  deletion). If snapshot cleanup
  fails on the last child kill, that call raises `ForkCleanupError` with the
  snapshot ID; retry that child's `kill()` or delete the snapshot explicitly.
  Confirmed child deletion is not repeated during that retry.

Unknown capture/create outcomes preserve `BackendOperationError` request and
lookup identity; the SDK does not initiate an extra logical attempt. An
unconfirmed create may still exist remotely. Distinguish native lookup names
from canonical IDs when reconciling. Confirmed-created IDs, including failures
during native bootstrap or public binding, remain in `environment_id`; rollback
failures remain in `cleanup_errors`. Interruption, including during final
snapshot deletion, attempts ownership-aware rollback of every known child and
deletion of the temporary snapshot, and re-raises the original exception
object/type. Automatic rollback deletes only confirmed newly created children;
false or missing ownership closes local resources only. Local closure is not
remote deletion: these children stay pending with retryable handles, even when
local closure succeeds. An explicit `kill()` can delete such a child by ID after
the local client has closed. Reconciliation data
on that exception includes `snapshot_id`, `created_environment_ids`,
`pending_environment_ids`, `pending_sandboxes`, `cleanup_errors`, and
`creation_errors`. Pending sandboxes are cleanup-only public handles: retry
`kill()` without rebinding commands, files or tunnels. Query or connect separately
if inspection is needed. Errors from a second interruption during cleanup are
retained alongside other cleanup errors rather than replacing the first one.
After releasing unresolved users, explicitly retry snapshot deletion. Unknown
creation errors retain their lookup/request context; do not blindly delete a
lookup name as though it were a confirmed-created ID.
Restore readiness and native session/tunnel initialization can fail before a
child reaches the fork result list. Secondary interruptions while closing or
rolling back are retained on the original exception. Known unresolved bootstrap
children still appear in the fork's pending IDs and cleanup-only handles; their
failed automatic rollback is not repeated before returning the cancellation.
`creation_errors` combines the complete backend result set with earlier public
binding errors, deduplicated by exception identity. It preserves nested request,
operation, lookup and rollback context even if binding an earlier child is
interrupted. Uncertain creation errors do not grant ownership or trigger deletion
of their lookup names.

Run real isolation, partial-failure and cleanup acceptance on a supporting
deployment using a complete image that contains Python 3 (not a CLI mount image):

```bash
AKERNEL_RUN_INTEGRATION=1 \
AKERNEL_TEST_IMAGE=python:3.13-slim-bookworm \
PYTHONPATH=sdk/python \
python sdk/python/tests/integration/test_fork.py
```

The companion `tests/integration/test_fork_network.py` covers two independent
tunnels (default and custom listen ports), private published-port responses,
creation-time and updated deny policy, and isolated child policy clearing.
It first verifies an allowed TCP baseline against `AKERNEL_TEST_EGRESS_HOST`
(default `1.1.1.1`) and `AKERNEL_TEST_EGRESS_PORT` (443); an unreachable baseline
fails instead of producing a false policy pass. Run both suites with:

```bash
AKERNEL_RUN_INTEGRATION=1 AKERNEL_TEST_IMAGE=python:3.13-slim-bookworm \
PYTHONPATH=sdk/python python -m unittest \
  tests.integration.test_fork tests.integration.test_fork_network -v
```

The partial-failure case injects one client-side error before its child create;
the other two children are real. The cleanup case injects one deletion failure
and verifies explicit retry. The suite checks real process memory/PID/open-file
offsets, private writes, source/sibling independence, and snapshot collection.
It never changes cluster configuration or induces a platform capacity failure.

## Local failover and reload

`Sandbox(failover=True)` opts into same-node recovery of the same logical
sandbox after its physical runtime fails. `sandbox.reload()` requests the same
rollback explicitly. It returns `False` whenever the rollback is not completed,
including when no usable local anonymous checkpoint exists, the sandbox is
already closed, or the backend reports an operational failure. A successful
reload preserves `sandbox.id` and the existing commands, filesystem, and PTY
facades. The SDK also confirms the data route with a read-only process
listing before reporting success. A temporary route conflict is retried within
a 10-second window; it never reissues the rollback. Other errors, explicit
non-retryable errors, or an expired wait return `False`.

Recovery points are local and follow the source sandbox lifecycle. They are
created by sandbox workloads through Execd's internal `POST /checkpoint`
endpoint on `/run/akernel/execd.sock`. A successful request returns
`{"status":"completed"}`; a concurrent checkpoint request returns HTTP 409.
This Unix-socket protocol is experimental and is not a stable public AKernel
SDK interface. These anonymous checkpoints have no public catalog; use the
separate reusable snapshot APIs above when you need an independent snapshot ID
and restoration to a new sandbox.

The bundled runsc and Firecracker runtimes support this recovery flow. The
maintained example validates it with runsc and installs curl in the sandbox
before calling the internal Unix-socket endpoint, so the default RRT runtime
profile is sufficient:

```bash
AKERNEL_TEST_RUNTIME=runsc python examples/failover_reload.py
```

See [`examples/failover_reload.py`](./examples/failover_reload.py) for the
internal trigger used during integration.

## Reverse tunnels

A reverse tunnel lets sandbox code call an HTTP or HTTPS service reachable
from the machine running the SDK:

```python
from akernel_sdk import HttpReverseTunnel, Sandbox

tunnel = HttpReverseTunnel(
    target="https://service.example.com",
    reverse_port=8765,
    listen_port=8766,
    connect_timeout=60,
    http_timeout_seconds=3600,
)

with Sandbox(reverse_tunnel=tunnel) as sandbox:
    result = sandbox.commands.run(
        f"curl {sandbox.reverse_tunnel.url}/health"
    )
```

`reverse_port` carries the WebSocket tunnel through ADX Ingress. `listen_port` is
the loopback HTTP listener used inside the sandbox. Consequently,
`sandbox.reverse_tunnel.url` is always
`http://127.0.0.1:<listen_port>`, even when `target` uses HTTPS.

`http_timeout_seconds` sets the HTTP wait for a new sandbox's Execd and the
SDK-side tunnel client. It accepts integer seconds from 1 through 86400.
The backend checks server support before creation and requires the server to
confirm the requested value. This is independent of `connect_timeout`, which
bounds WebSocket setup. When omitted, the server keeps its deployment default
and the client uses its `ADX_TUNNEL_HTTP_TIMEOUT` setting (600 seconds by default)
unless the server returns an explicit saved value. Do not pass this reserved
environment variable through sandbox `envs`.

Named creation keeps the existing sandbox's setting and rejects an explicit
timeout that differs. Snapshot restore inherits the captured timeout; it does
not apply the tunnel descriptor's creation-time value. When reconnecting with
`Sandbox.connect`, pass the original timeout to configure the new local client;
reconnecting does not change Execd's saved configuration.

When `pause()` fails and the sandbox stays running, automatic tunnel
reconnection keeps the previously effective client timeout.

For an HTTPS target, the SDK-side tunnel client performs the TLS handshake and
certificate verification. The sandbox application talks only to its loopback
HTTP listener. AKernel supports one HTTP/HTTPS reverse tunnel per sandbox and
does not expose a general TCP tunnel.

The bundled backend supports custom internal tunnel
ports. Its frontend derives the WebSocket port from the HTTP listener, so
`reverse_port` must equal `listen_port - 1`. Both ports are reserved inside
that sandbox while the tunnel is active and must not also appear in
`port_forwardings`; they do not occupy ports on the SDK host.

Replacing a network policy can interrupt the existing tunnel connection. After
acknowledgement, the SDK that owns the tunnel actively retires its old transport
and reuses its reconnect loop, keeping the session and resumable requests.
Return from `update_network_policy()` confirms policy installation; tunnel
readiness may follow, so retry requests during recovery. Updates through another
client or raw HTTP use the existing heartbeat fallback (20-second interval and
10-second pong timeout by default).

## Rootfs and mounts

Use a public OCI image:

```python
with Sandbox(image="ubuntu:24.04") as sandbox:
    print(sandbox.commands.run("cat /etc/os-release").stdout)
```

To start the effective OCI image `ENTRYPOINT` and `CMD` as the managed sandbox
workload, enable entrypoint inheritance and wait for its exit status:

```python
with Sandbox(image="example/worker:latest", inherit_entrypoint=True) as sandbox:
    exit_code = sandbox.wait_entrypoint()
    print(exit_code, sandbox.entrypoint_exit_info)
```

For this image-inheritance path, `sandbox.startup_command` is `None`.
`wait_entrypoint()` returns an integer exit code; `entrypoint_exit_info`
contains the structured exit details collected by that call. Waiting observes
process exit, not application readiness. An inherited process exiting after
successful sandbox creation does not by itself terminate the sandbox.
For a long-running service, check its application health endpoint separately.

`Sandbox(cwd=...)` sets the default working directory for subsequent
`sandbox.commands.run()` calls that omit `cwd`. With `inherit_entrypoint=True`,
the image process starts in the image's OCI `WORKDIR`; the constructor's
`cwd` does not override it. For example, if the image declares `WORKDIR /app`:

```python
with Sandbox(
    image="example/worker:latest", inherit_entrypoint=True, cwd="/tmp"
) as sandbox:
    # The inherited image entrypoint starts in /app.
    print(sandbox.commands.run("pwd").stdout)  # /tmp
    print(sandbox.commands.run("pwd", cwd="/").stdout)  # /
```

Or use an object in S3-compatible storage as the rootfs:

```python
from akernel_sdk import S3Config, Sandbox

rootfs = S3Config(
    endpoint="https://s3.example.com",
    bucket="akernel-rootfs",
    object="ubuntu-24.04/rootfs.img",
    access_key="<optional>",
    secret_key="<optional>",
)

with Sandbox(rootfs=rootfs) as sandbox:
    print(sandbox.commands.run("cat /etc/os-release").stdout)
```

`image` and `rootfs` are mutually exclusive. The SDK generates the backend
wire representation; callers do not pass raw rootfs JSON or override the
runtime inside an S3 object. When neither source is supplied, AKernel sends
only the selected isolation runtime and openYuanRong overlays it onto the
rootfs configured by the deployed service.

The default Firecracker profile uses the deployed EROFS root when `image`
and `rootfs` are omitted; explicit `rootfs` S3 objects must contain raw EROFS
images. `Sandbox(runtime="firecracker", image="ubuntu:24.04")` requires the
operator-enabled virtio-fs profile described below. With that profile, OCI and
Nydus roots use the image manager's directory directly. The shared root stays
read-only and each sandbox writes to its private node-local ext4 overlay.
Use `nydusify convert --fs-version 5` to reproduce the RAFS v5 fixture for
this Firecracker profile.

### Enabling Firecracker directory access

This is a node deployment setting, not an SDK `extra_config` option. Helm and
standalone keep `plugin.runtime.firecracker.virtiofs_enabled=false` by default.
Operators who need OCI/Nydus roots or HostPath directories must:

1. Qualify a KVM-capable image containing the compatible Firecracker VMM,
   guest kernel/agent and virtiofsd. Include the Firecracker build payload.
2. Drain existing Firecracker sandboxes before changing the runtime profile.
   Recreate recovery points when the rootfs or mount layout changes.
3. In Helm, update the `[plugin.runtime.firecracker]` section of
   `node.config.sandboxd.config` to `virtiofs_enabled=true` (`core.node...` in
   the umbrella chart), preserving the rest of the TOML configuration. For
   standalone, update the same section in the sandboxd configuration used by
   the launcher. Restart the drained node services with the updated profile.
4. Verify a fresh Sandbox using the required root or HostPath directory,
   including permissions, private writes and checkpoint/reload, before
   admitting workloads. Keep runtime state and private writable layers on
   node-local disk, separate from shared checkpoints.

An incompatible runtime or filesystem profile requires new recovery points;
do not restore old checkpoints across that migration.

The same `S3Config` type can be used as a read-only mount source:

```python
from akernel_sdk import Mount

mount = Mount(target="/models", type="erofs", s3_config=rootfs)
with Sandbox(mounts=[mount]) as sandbox:
    print(sandbox.commands.run("ls /models").stdout)
```

OCI images can also be mounted read-only:

```python
mount = Mount(target="/opt/tools", image_url="ubuntu:24.04")
```

Use a durable OCI image for each mount, including when restoring a checkpoint.
Keep its digest available for the lifetime of the sandbox and its checkpoints.
The retention ledger can protect a published temporary image used as a sandbox root.

Firecracker S3 mounts use `type="erofs"` with a raw EROFS image. It rejects
`image_url` mounts. HostPath directories require the enabled virtio-fs profile
above; the default profile rejects them.

### Node HostPath bind mounts

Trusted management clients can bind an existing node-visible path into a
sandbox. For example, expose a prepared log directory on a selected runsc node:

```python
from akernel_sdk import Mount, Sandbox

logs = Mount(
    target="/app/logs",       # Path inside the sandbox.
    host_path="/app/logs",    # Path visible to sandboxd on the selected node.
    read_only=False,           # Explicitly allow application log writes.
)
with Sandbox(node_id="<prepared-node-id>", mounts=[logs]) as sandbox:
    print(sandbox.commands.run("ls -ld /app/logs").stdout)
```

`read_only=True` is the default. HostPath supports `type="bind"` only;
`read_only=False` is rejected for Image/S3 mounts, which remain read-only.
Exactly one of `image_url`, `s3_config`, or `host_path` is required. The source
must be an absolute POSIX path without traversal components or control
characters. By default, the source must already exist. To create a missing
HostPath directory, pass `create_if_missing=True`. On create or restore,
a worker can also create missing parents below a
[verified storage root](../../deploy/docs/hostpath-roots.md) enabled by the
operator. Other paths and older workers require the parent to exist. The
flag is independent of sandbox write access. It never creates the storage
mount. Symlinks, non-directories and insufficient permissions fail creation.

For example, with `/mnt/workload-logs` mounted, enabled and authorized on
each eligible worker, a service can request its own directory on first use.

```python
from akernel_sdk import Mount, Sandbox

logs = Mount(
    host_path="/mnt/workload-logs/demo/run-001",
    target="/app/logs",
    read_only=False,
    create_if_missing=True,
)
with Sandbox(runtime="runsc", image="python:3.12-slim", mounts=[logs]) as sb:
    sb.commands.run("echo ready > /app/logs/probe.txt")
```

Only `run-001` is bound at `/app/logs`. After deletion the worker retains
`demo/run-001/probe.txt`. A second service can use a sibling path without
changing worker configuration. New parents normally use mode 0755 subject
to umask and filesystem inheritance. Retries leave existing permissions,
ownership and data unchanged.

In Kubernetes, the node Pod must first see the source, for example through an
operator-managed `hostPath` volume and matching `volumeMount`. An ECS directory
does not become visible to sandboxd merely because its path is in the SDK
request. Directory ownership and permissions must allow the sandbox's process
UID/GID to use it. Separate workers' local directories are separate data;
`node_id` selects the prepared node but does not replicate storage. Data written
through a bind can outlive the sandbox. Runtime-specific mount restrictions
are enforced by the deployed backend. Firecracker HostPath directories,
including read-only directories, require the operator-enabled virtio-fs profile.
Read-only regular-file injection can use the default Firecracker profile;
writable regular-file mounts are unsupported.

For operator-managed Kubernetes preparation and the retention/C/R contract, see
[node-local application directories](../../deploy/docs/node-local-directories.md).

Restrict HostPath creation to trusted management clients and source paths
controlled by the operator. These mounts do not provide per-tenant source-path
isolation; SDK path validation and read-only defaults do not authorize access
to the node's filesystem. Server permission errors are returned through the
normal `BackendOperationError` fields.

The maintained example requires an explicit node and source. It lists the
read-only mount by default; `--write` creates one uniquely named log file and
leaves that file on the node:

```bash
python sdk/python/examples/hostpath_mounts.py \
  --node-id <prepared-node-id> --host-path /app/logs --write
```

## Launch from a Dockerfile

Dockerfile direct launch is a supported AKernel SDK capability and will remain
available. Its documented strict subset evolves incrementally with production
experience; unsupported inputs continue to fail closed. The specific API surface
may evolve, with documentation and migration guidance for material changes. It
is not a general-purpose Docker build.

`FROM` supplies only the root filesystem; inherited OCI configuration is not
applied. Precheck the context, then pass its launch configuration to `Sandbox`:

```python
from akernel_sdk import DockerfileLaunch, LocalDockerContext, Sandbox, check_direct_launch
context = LocalDockerContext("Dockerfile", context_dir=".")
if check_direct_launch(context).direct_launchable:
    with Sandbox(dockerfile=DockerfileLaunch(context, run_timeout=300)) as sandbox:
        startup = sandbox.startup_command
        if startup is not None:
            # For a finite CMD/ENTRYPOINT, collect its exit code and output.
            result = startup.wait(timeout=60)
            print(result.exit_code, result.stdout, result.stderr)
```

`startup_command` is a `CommandHandle` for the Dockerfile's background
`CMD`/`ENTRYPOINT`. It is `None` when `auto_start_cmd=False` or no startup
command is declared. The handle supports `wait(timeout=...)` and `kill()`;
construction confirms dispatch, while application readiness requires a
separate health check. For long-running services, perform that check instead
of waiting for exit during startup.

`wait_entrypoint()` is exclusive to image launches with
`inherit_entrypoint=True`; calling it on a Dockerfile launch raises
`RuntimeError`, and `entrypoint_exit_info` is `None`. See the
[image launch examples](#rootfs-and-mounts) for that path.

`RUN`, `COPY`, and `ADD` run on every launch without a snapshot or cache;
unsupported Dockerfiles must be built externally. Read the complete contract,
security boundaries, and supported syntax in
[the Dockerfile launch guide](./docs/launch-from-dockerfile.md). See the
[runnable example](./examples/dockerfile_launch.py).

## Resources and lifecycle

The cluster can opt into [resource oversubscription](../../deploy/README.md#resource-oversubscription),
which is disabled by default. With it enabled, API Server derives scheduling
requests from execution limits and the configured CPU/memory/disk ratios;
SDK callers keep using the existing resource parameters. Runtime limits stay
unchanged. Existing sandboxes and resumes retain saved resources; new
snapshot-based sandboxes use the current cluster creation policy.

`resources()` returns stable `NodeInfo` values rather than backend objects:

```python
from akernel_sdk import resources

for node in resources():
    print(node.id, node.status, node.capacity, node.allocatable, node.labels)
```

Accelerators appear under keys such as `GPU/l20`. Capacity is the total card
count and allocatable is the currently free count. `ak resources` renders the
same information as, for example, `gpu/l20 1/4`. Its status column renders only
normal nodes as `OK`; unavailable states remain explicit as `EVICTING`,
`RECOVERING`, or `TO_BE_DELETED`.

Use a context manager or call `kill()` in a `finally` block. The SDK does not
delete sandboxes during garbage collection or interpreter exit. Cleanup failures
propagate and can be retried explicitly; existing workload exceptions are
preserved on context exit. Server `idle_timeout` is a fallback, not a maximum
lifetime.

For a named detached sandbox, explicitly delete it when it is no longer needed:

```python
sandbox = Sandbox(name="worker", detached=True)
sandbox.kill()             # closes local clients; remote sandbox remains
Sandbox.delete("worker")   # terminates the named remote sandbox
```

When the backend accepts creation with an existing successful name, it returns
that sandbox and its original resource allocation; changed arguments never
resize it. Some older deployments reject changed specifications with CONFLICT
instead of reusing them. If local initialization fails while reusing a result,
the SDK closes
its local handle and preserves the original workload. Automatic rollback
removes a remote instance only when the server confirms this create owns it.
This applies to backend readiness and cwd setup, public facade construction,
and Dockerfile COPY, RUN or startup-dispatch failures.
Use `get_info()` to inspect the retained allocation, or delete the named
sandbox before creating a replacement with a different specification.

`sandbox.id` (also `sandbox.sandbox_id`) is the logical ID shown by `ak list`. `get_info()` returns a
`SandboxInfo` containing `id`, state, requested CPU, memory, XPU and storage,
and the OCI image when one was configured.

## CLI

The `ak` CLI is installed with the SDK package:

```bash
ak resources
ak list
ak list --quiet
ak exec <sandbox-id>
ak exec <sandbox-id> -- /bin/sh
ak delete <sandbox-id> [<sandbox-id> ...]
```

It uses the same `AKERNEL_SERVER_ADDRESS` and `AKERNEL_TOKEN` environment as
the Python API.

`ak list` displays `ID`, `TENANT`, and `STATUS`. Administrator keys can see
instances across tenants; tenant keys only see their own instances. `ak list
--quiet` still prints only IDs. A server that omits `tenant_id` is displayed
with `-` in the tenant column; the CLI does not guess the owner.

`ak resources` displays per-node CPU, memory, disk, and accelerator resources.
`DISK` is scheduling capacity, `DISK ALLOC` is allocated capacity, and
`DISK%` is the allocated fraction. Disk values use GiB (`G`) after converting the API's MiB values.
The cluster summary totals disk capacity and allocation.
CPU/MEM used values and disk allocation describe the scheduling ledger, not
measured process usage or filesystem occupancy. Missing disk values are
shown as `-` and excluded from disk totals.

## Examples and tests

Maintained examples are under [`examples/`](./examples):

- `basic_usage.py`
- `command_stdin.py`
- `custom_image.py`
- `dockerfile_launch.py`
- `snapshots.py`
- `lifecycle.py`
- `failover_reload.py`
- `gpu_sandbox.py`
- `hostpath_mounts.py`
- `named_sandbox.py`
- `network_policy.py`
- `selective_egress.py` requires a configured test receiver and worker
- `pty.py`
- `port_forwarding.py`
- `reverse_tunnel.py`
- `s3_rootfs_and_mounts.py`
- `storage_sandbox.py`

Run unit tests without a deployment:

```bash
PYTHONPATH=sdk/python \
  python -m unittest discover -s sdk/python/tests/unit -t sdk/python -v
```

Run the integration suite against a configured deployment:

```bash
export AKERNEL_RUN_INTEGRATION=1
PYTHONPATH=sdk/python \
  python -m unittest discover -s sdk/python/tests/integration -t sdk/python -v
```

Set `AKERNEL_TEST_RUNTIME=firecracker` or `firecracker-pvm` and
`AKERNEL_TEST_IMAGE=ubuntu:24.04` after explicitly enabling a compatible
virtio-fs profile on the test node to exercise the same suite, including
checkpoint/reload, against a directory image root. `AKERNEL_TEST_IMAGE` also
accepts a Nydus image reference and enables checks for private writes and
network policy replacement. Use immutable digest references when qualifying a
runtime release, and run both OCI and Nydus images. The pinned distill-fs
requires Nydus RAFS v5.

The network checks use `https://example.com/` by default. Set
`AKERNEL_TEST_NETWORK_URL` to an HTTP endpoint reachable from the sandbox to
verify an isolated deployment without external network access. The suite checks
access before blocking new flows, SDK command execution while blocked, and
access after removing the policy. Images can include `curl` and CA certificates
in advance; otherwise the suite installs them using `apt-get`. Omit
`AKERNEL_TEST_IMAGE` to test the deployed default EROFS root.

Load and transfer benchmarks live under [`benchmarks/`](./benchmarks) and are
not part of the default test suite.

## Public value types

| Type | Fields |
|---|---|
| `CommandResult` | `stdout`, `stderr`, `exit_code`, `status`, `error_code`, `error_message`, `exit_signal`, `truncated`, per-stream truncation and end reasons, `output_complete` |
| `CommandInfo` | `pid`, `command`, `running`, `command_id`, `status`, `exit_code`, `exit_signal` |
| `EntryInfo` | `name`, `path`, `type`, `size`, `permissions`, `modified_time` |
| `SandboxInfo` | `id`, `state`, `cpu`, `memory`, `image`, `xpu`, `storage_mb`, `failure` |
| `NodeInfo` | `id`, `status`, `capacity`, `allocatable`, `labels` |
| `S3Config` | `endpoint`, `bucket`, `object`, optional credentials |
| `Mount` | `target`, exactly one of `image_url` / `s3_config` / `host_path`, `type`, `read_only` (default `True`, writable only for HostPath), `create_if_missing` (default `False`, HostPath only) |
| `HttpReverseTunnel` | `target`, `reverse_port`, `listen_port`, `connect_timeout`, `http_timeout_seconds` |
| `PortRange` | `first`, `last` |
| `NetworkRule` | action, direction, protocol, peer and sandbox port selectors, priority |
| `TrafficPolicy` | independent ingress/egress defaults, rules, mode |
| `DNSRule` | `pattern`, `action` |
| `DNSPolicy` | `default_action`, `rules` |
| `Access` | creation-time sequence of HTTP rules |
| `Rule.http` | exact host, port, optional method and path, request headers |
| `NetworkPolicy` | legacy fields or schema v2 `traffic` and `dns` sections |
| `DockerfileLaunch` | `context`, `auto_start_cmd`, `run_timeout` |
| `DockerContext` | Abstract Dockerfile and build-context source |
| `DockerContextEntry` | `path`, `kind`, `mode` |
| `LocalDockerContext` | Local Dockerfile and context implementation |

## Backend errors

`BackendOperationError` preserves optional service context directly on the
public exception: `code`, `retry`, `outcome`, `request_id`, `operation_id`,
`environment_id`, `status_code`, `scheduling_failure`, `failure`,
`probe_failure`, `request_forwarded`, `stage`, and `filesystem`. Fields absent from the backend response
are `None`; the original exception remains in `__cause__`. `cleanup_errors` is a
tuple of rollback failures (empty when absent). Known-created IDs and these
errors are also attached to interruption exceptions without changing their type.

`first_error` retains the native client's first failed attempt when a later retry reports a different failure; otherwise it is `None`. The final exception's `code`, `retry` and `outcome` still govern retry and cleanup decisions. The original final native exception remains in `__cause__`. For a conditional sandbox stop, the SDK reports retry guidance for the whole operation across worker requests.

```python
from akernel_sdk import BackendOperationError, Sandbox

try:
    sandbox = Sandbox(cpu=1000, memory=2048)
except BackendOperationError as error:
    print(error.code, error.retry, error.outcome, error.request_id)
    print(error.scheduling_failure)
else:
    sandbox.kill()
```

A service-confirmed cancelled scheduling request uses `outcome="not_started"`
and `retry="never"`: the configured queue wait has finished. Capacity and
placement details are available in `scheduling_failure` when supported by the
server and ADX SDK. An older backend can omit those details. Ambiguous execution
results retain `outcome="unknown"` and `retry="same_operation"`; preserve the
original identity when querying or retrying. Do not infer execution or cleanup
from a timeout message. `status_code` describes the service failure (including
an SSE final event's error code); it need not equal the stream's HTTP status.

Confirmed scheduling cancellations with structured diagnostics raise
`SchedulingError`, a subclass of `BackendOperationError`. If no worker is
eligible and CPU, memory or disk shortages contribute, the exception is the
more specific `InsufficientResourcesError`, which also subclasses
`SchedulingError`. Existing `except BackendOperationError` handlers still work.

The service's `error.schedulingFailure` object is retained as
`error.scheduling_failure`, with its original field names and values:

| Field | Meaning |
| --- | --- |
| `snapshotRevision` | Revision of the scheduling snapshot at queue expiry; retained for diagnostics. |
| `nodeCount` | Number of workers known to the scheduler. Zero establishes `no_workers`. |
| `eligibleNodes` | Number passing all hard placement checks in that snapshot. A positive value produces `queue_timeout`. |
| `requested` | Requested resources: `cpu_millis` in millicores, `memory_bytes` and `disk_bytes` in bytes. |
| `maxCapacity`, `maxAvailable` | Resource objects with the same keys/units. Maxima span workers; available values already subtract reservations. |
| `rejections` | Map of rejection keys to worker counts. Counts may overlap; zero counts do not establish blockers. |

Counters and resource amounts use unsigned 64-bit integers; booleans, negative
values and numeric strings are not coerced into valid evidence. Missing or
unusable eligibility data cannot establish a resource shortage; classification
also requires valid positive resource-rejection counts. Additional fields and
future rejection keys remain available in the original object.
Keep schema extensions aligned with ADX's `platform/api/http/error-contract.md`;
older deployments expose only cluster-wide maxima.

The scheduling exceptions expose:

- `reasons`: a tuple of positive worker rejection keys from the service, sorted
  by key. Counts can overlap; their sum is not a worker count. Unknown future
  rejection keys are retained.
- `resource_shortages`: contributing resource names (`"cpu"`, `"memory"`,
  `"disk"`), in that order. Other constraints can also contribute.
- `capacity_reason` is `"request_exceeds_capacity"` when no otherwise compatible
  worker can fit the complete scalar request even at its total capacity. It is
  `"capacity_reserved"` when a compatible worker could fit after releasing
  reservations. It is `None` without positive, consistent same-worker evidence.
- `suggestions`: a tuple of concrete recovery suggestions. The exception message
  includes these suggestions, readable requested resources, and rejection counts.

```python
from akernel_sdk import InsufficientResourcesError, Sandbox, SchedulingError

try:
    sandbox = Sandbox(cpu=2000, memory=8192, storage_mb=20480)
except InsufficientResourcesError as error:
    print("Unavailable resources:", ", ".join(error.resource_shortages))
    print(error)  # Summary and actions; this does not retry the request.
    print("All placement blockers:", error.reasons)
except SchedulingError as error:
    print(error)  # Runtime, devices, placement, volumes, workers, or queue budget.
else:
    sandbox.kill()
```

| Reported blocker | Action to consider |
| --- | --- |
| `insufficient_cpu`, `insufficient_memory`, `insufficient_disk` | Reduce the request, release idle sandboxes, or add suitable worker capacity. |
| `runtime_fit`, `device_fit` | Select a supported runtime or available accelerator model/count, or add compatible workers. |
| `node_available`, `no_workers` | Ask the operator to check worker health/registration and register healthy workers. |
| `node_affinity`, `placement_groups`, `environment_affinity`, `topology_spread` | Adjust placement constraints or add workers that satisfy them. |
| `waiting_for_volume`, `volume_topology` | Wait for the volume to be released or select workers with access to its storage. |

For example, a mixed rejection produces a message like:

```text
create sandbox failed: the cluster has insufficient resources for this request;
no worker satisfies all resource and placement requirements.
Requested: 2 CPU, 8 GiB memory, 20 GiB disk.
Worker rejections: insufficient memory (14), unsupported runtime (1).
Suggestions: Reduce the memory request, release idle sandboxes, or add workers
with more available memory. Select a supported runtime or add workers that
advertise the requested runtime.
```

When the snapshot still has eligible workers, `reasons` is `("queue_timeout",)`
and `resource_shortages` is empty: the queue budget expired, but resource shortage
is not established. Missing or unusable diagnostic fields produce
`reasons=("unknown",)` and retain the raw diagnostic for investigation. Older
services without a structured diagnosis keep their existing exception behavior.
In particular, `nodeCount > 0`, `eligibleNodes == 0` and an empty `rejections`
map produce `unknown`: workers exist, but the snapshot does not explain the
rejection. This case establishes neither `no_workers` nor a resource shortage.
Plain transport timeouts, initialization failures, backend rate limits and
uncertain outcomes do not become scheduling errors just because their message
mentions resources or a deadline.

The service's `code`, `retry`, `outcome`, IDs and original `scheduling_failure`
are preserved; the native message remains in `__cause__`. No additional attempt,
backoff or queue budget is introduced. `retry="never"` means this queue wait is
finished; after addressing the blockers, callers may deliberately start a new
create request. Unknown outcomes keep their original same-operation semantics.

Each global maximum may come from a different worker. With a supporting
coordinator, `scheduling_failure["compatibleResources"]` includes `nodeCount`,
`fitsCapacityNodes`, `maxCapacity` and `maxAvailable`. The fit count tests all
dimensions on one worker. Device rejections can also identify reserved,
unhealthy, missing kind/model or insufficient device count. CPU throttling
during execution is a performance observation. A scheduling CPU rejection
describes the worker's admission budget at queue expiry.

### Runtime diagnostics

| Observation | Public SDK result | Agent action |
| --- | --- | --- |
| Directory confirms the environment was OOM-killed | `SandboxOOMError`, `code="ENVIRONMENT_OOM"`, and `failure` | Read `Sandbox.get_info(id).failure` or list with `SandboxQuery(state=["failed"])`. Inspect the memory limit and workload before starting another sandbox. |
| Command exits unsuccessfully | `CommandResult.exit_code`, `exit_signal` and output. With `check=True`, `CommandExitException.command_result` retains the result. | A real SIGKILL has signal 9. An ordinary `exit 137` has no signal. Only a confirmed environment failure establishes sandbox OOM. |
| File operation reports ENOSPC or EDQUOT | `StorageExhaustedError` with `FILESYSTEM_NO_SPACE` or `FILESYSTEM_QUOTA_EXCEEDED` | Inspect `filesystem["operation"]` and `["errno"]`. ENOSPC can include sampled `available_bytes` and `available_inodes` for the affected filesystem. Check the destination or resume offset after a partial write. |
| Command registry refuses a new record | `RateLimitException` with `RESOURCE_EXHAUSTED`, HTTP 429 and the stable `command_id` | Follow the reported retry directive. An ambiguous command submission retains its command identity for reconciliation. |
| A file upload loses its response | `BackendOperationError` with `OUTCOME_UNKNOWN` and `outcome="unknown"` | Inspect the target or uploaded offset before replay. Older runtimes may report a full disk this way. |

Resumable file copies re-read the local source at the acknowledged remote offset after an interrupted chunk and stop on a terminal resource error.

When supported by the service, create failures include a machine-readable
`stage` such as `scheduling`, `runtime_prepare`, `runtime_start`,
`readiness`, `route_activation` or `state_publish`. Read the retry/outcome
of the operation that failed. For example, connecting to a known failed
sandbox has `outcome="not_started"` for that attachment, while the directory
records the previous execution's terminal failure. If this connection first
resumed the sandbox and then observed a failed state, it reports `terminal`.
A local `CONNECT_TIMEOUT` after issuing resume leaves its outcome unknown.
If the directory lookup returns HTTP 503 after a successful resume,
`Sandbox.connect()` reports `outcome="unknown"` and preserves the lookup
error details.

### Client-managed Docker/Compose runtime

The client-managed API below requires a compatible runsc deployment with Sandboxd managed file-backed tmpfs support. Select reflink checkpoint mode and durable sync in deployment configuration; the SDK never modifies cluster settings. See [runtime prerequisites](../../builder/image-bridge/README.md).

```python
from pathlib import Path
from akernel_sdk import DockerRuntime, Sandbox, prepare_compose_images

images = prepare_compose_images(
    "./project", ["./project/docker-compose.yaml"],
    output_dir="./diagnostics/images",
    bridge_binary="/opt/tools/akernel-image-bridge",
)
runtime = DockerRuntime(
    images=images, bridge_binary=Path("/opt/tools/akernel-image-bridge"),
    writable_mb=2048, writable_backing="file",
)
sandbox = Sandbox(
    image=DockerRuntime.default_image, cpu=4000, memory=8192,
    storage_mb=30720, cwd="/", failover=False,
    **runtime.sandbox_options(),
)
try:
    runtime.start(sandbox, network="bridge")
    # Upload the original project; run ordinary docker compose build/up here.
    # Persist any client-side state that must stay aligned with the snapshot.
    snapshot = sandbox.create_snapshot(timeout=300)
    sandbox.kill()  # Fence the source before creating a running clone.
    restored = Sandbox.from_snapshot(
        snapshot, cwd="/", failover=False, **runtime.sandbox_options(),
        # Explicitly rebind any reverse_tunnel and current network_policy here.
    )
    try:
        print(restored.commands.run("docker ps", check=True).stdout)
        # Continue using restored, which wraps the captured processes. Do not
        # call runtime.start(), rerun builds, or restart the agent command.
    finally:
        restored.kill()
        Sandbox.delete_snapshot(snapshot.snapshot_id)
finally:
    sandbox.kill()
```

The SDK prepares manifest/config metadata only. Sandboxd's existing OCI/ROFS image manager supplies immutable shared lower roots; containerd uses a private managed upper. Credentials for metadata discovery and node layer fetching are separate. No task image build/push or user image plan is required. Original definitions are read without rewriting them. Managed bridge networking preserves original default/custom IPv4 bridge networks, service DNS and TCP/UDP userland port mappings; Harbor continues to own its normal service, bind, resource and verifier overlays.

`from_snapshot(..., extra_config=...)` and `create(snapshot_id=..., extra_config=...)` forward validated, defensively copied runtime configuration. Supply the same managed-upper geometry and image mounts on restore. Native ADX DTOs, client connection/TLS handling and reconstructed commands/files/tunnel handles stay inside the SDK. Snapshot restore does not capture local Python harness state or external services; callers own alignment, fencing the previous execution and deleting snapshots.

`DockerRuntime.default_image` is the public Docker Hub image
`docker.io/library/docker:28.3.3-dind`. Fresh runtime startup installs missing
Alpine support packages (Python 3, Bash, util-linux and related tools). This
requires access to Docker Hub and Alpine package repositories; no custom runtime
image build or registry push is needed. A compatible prebuilt image can still be
selected explicitly to avoid installing packages during startup. Restore never
repeats runtime installation or starts another Docker daemon.

### Run Docker in your own sandbox image

For on-demand pulls, follow the [DinD image and SDK example](../../builder/dind/README.md#on-demand-pulls-with-a-user-image).
For an 8 GiB root filesystem and a separate 48 GiB Docker writable layer, use

```python
extra = {"dind": True, "dockerStorageMB": 49152}
with Sandbox.create(image=guest, storage_mb=8192, extra_config=extra) as sandbox:
    DockerRuntime().start(sandbox)
    sandbox.commands.run("docker info", check=True)
```

Set `dind` and `dockerStorageMB` alongside any other sandbox settings in
`extra_config`. Use runsc and specify the root `storage_mb` or
`storage_limit_mb`. The SDK adds the Docker size in MiB to the scheduling
request and hard limit once on creation. Restore with
`Sandbox.from_snapshot(snapshot, extra_config=extra)` to reuse the saved quotas.

For native Compose, pass the same `extra_config` when creating the sandbox.
Use `project.start_runtime(sandbox)` to launch Docker and stage the project.
Plain `DockerRuntime().sandbox_options()` leaves `extra_config` to the caller.
Pre-registered image plans supply their own mounts and storage options.

Start Docker only in a fresh guest. The reference image uses a shell
launcher and needs no Python installation inside the sandbox.

### Prepare named Docker images in a fresh sandbox

Use `prepare_docker_images()` when a workload already calls `docker run` and the
runner knows the published digest for each name. Supply a mapping from Docker
names or tags to SHA-256-pinned registry references. Docker's reference parser
normalizes short names, applies the default tag, and rejects conflicting aliases.
Several names can select the same source. A supported index must select one
Linux/amd64 image. The registered target retains the supplied manifest or index
digest.

For a containerized client with a bundled SDK and image bridge, use the
[DinD image runner](../../builder/dind/README.md).

#### Worker requirements and placement

Named image preparation supports ordinary OCI and Docker schema 2 images and
prebuilt Nydus RAFS v5 and v6 on Linux/amd64 runsc. The deployed worker image
determines which formats it can mount. AKernel worker builds install the
[pinned distill-fs release](../../builder/distill-fs-versions.env), and the
worker checks the actual bootstrap and supported features at mount time.
For standalone deployments, see
[container image selection](../../deploy/standalone/README.md#container-image-version).

- Use `runtime.sandbox_options()` for normal scheduling in a pool where every
  eligible runsc worker supports the requested format.
- During a mixed v5/v6 rollout, use
  `runtime.sandbox_options(node_id="...")` to place a v6 workload on a compatible
  worker.

The Linux client uses an image bridge built for its architecture. The
Linux/amd64 guest needs a bridge with `docker_images_schema: 1`. The example
uses one Linux/amd64 binary for both roles. On another Linux architecture, use
a native helper for `prepare_docker_images()` and a Linux/amd64 helper for
`DockerRuntime`. If the outer image provides `/opt/akernel-image-bridge`,
`DockerRuntime(images=plan)` uses the preinstalled guest helper. See the
[image bridge guide](../../builder/image-bridge/README.md) for build and worker
setup.

The SDK fetches and verifies manifest and config bytes over HTTPS. Configure
Registry access separately on the client and the worker. The worker supplies
the immutable read-only roots, and each sandbox owns its Docker names,
containerd metadata, and writable layers.

#### Create and restore a sandbox

```python
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from akernel_sdk import DockerRuntime, Sandbox, prepare_docker_images

helper = Path(os.environ["IMAGE_BRIDGE_BINARY"])
with TemporaryDirectory() as metadata:
    plan = prepare_docker_images(
        {"task-runner:current": os.environ["PINNED_TASK_IMAGE"]},
        output_dir=metadata,
        bridge_binary=helper,
    )
    runtime = DockerRuntime(images=plan, bridge_binary=helper)
    options = runtime.sandbox_options()
    with Sandbox(
        image=DockerRuntime.default_image, cpu=1000, memory=2048, storage_mb=4096,
        **options,
    ) as sandbox:
        runtime.start(sandbox)
        result = sandbox.commands.run(
            "docker run --rm --pull=never task-runner:current", check=True
        )
        print(result.stdout)
```

Each plan stores metadata in a separate directory under `output_dir`. Keep that
directory while creating or restoring its sandboxes. Capture a running sandbox
with `sandbox.create_snapshot()` and
restore it with `Sandbox.from_snapshot(snapshot, **options)`, using the same
image plan and writable-layer settings. The restore inherits the snapshot's
runtime and Docker state. See the [DinD restore and upgrade requirements](../../builder/dind/README.md#checkpoint-and-restore).
File-backed
writable layers require same-filesystem reflink support for checkpoints.

#### Readiness and diagnostics

`runtime.start(sandbox)` returns after each committed image snapshot and Docker
name passes verification against the plan. Explicit pulls contact the registry.
Ordinary pulls of other images use the sandbox's private storage. Enable INFO logging for
`akernel_sdk._image_resolver` and `akernel_sdk._docker_runtime` to record metadata
resolution and guest startup/verification times. The worker reports the mount
time and cache events. To confirm sharing between two live sandboxes, compare
the read-only source mounted at `/opt/akernel-images/<digest-hex>` in their worker
OCI specs. For total latency include the intervening `Sandbox(...)` allocation.

`DockerImagePreparationError.stage` and `.images` identify failures in registry
access, validation, format or runtime support, daemon startup and registration.
Unknown declared RAFS versions fail during preparation.
Worker-side mount or allocation errors propagate from `Sandbox(...)` with their
backend diagnostics. A caller selecting the outer runtime can validate it with
`sandbox_options(runtime=...)` before allocation. The sandbox context manager
deletes private state after a startup failure. Retry in a fresh sandbox or
apply the workload's fallback policy.

#### Named image integration tests

The opt-in integration test takes a dedicated single worker and a test registry.
Publish small OCI and RAFS v5 Linux/amd64 fixtures with `/bin/sh` and an
entrypoint printing the same marker. Use a third ordinary image with a distinct
layer and the same entrypoint for native pulls. Set the usual SDK connection
variables and the following fixture inputs.

| Variable | Value |
| --- | --- |
| `AKERNEL_RUN_DOCKER_IMAGE_TESTS` | `1` |
| `AKERNEL_TEST_DIND_IMAGE`, `AKERNEL_TEST_IMAGE_BRIDGE_BINARY` | Compatible DinD image and Linux/amd64 helper |
| `AKERNEL_TEST_PREBUILT_OCI`, `AKERNEL_TEST_PREBUILT_NYDUS` | Published digest references |
| `AKERNEL_TEST_PREBUILT_NYDUS_V6` | Optional native v6 digest reference for an upgraded worker pool |
| `AKERNEL_TEST_RAFS_V6_NODE_ID` | Optional node pin for the v6 fixture in a mixed worker pool |
| `AKERNEL_TEST_DOCKER_ALIAS` | An unpublished tag in the test registry |
| `AKERNEL_TEST_NATIVE_IMAGE`, `AKERNEL_TEST_IMAGE_MARKER` | Third image's published tag and expected output |

From the repository root run
`PYTHONPATH=sdk/python python -m unittest -v tests.integration.test_docker_images`.

### Compose projects and service processes

`ComposeProject`, `ServiceHandle` and `ServiceProcessHandle` expose project, service and process operations. They use Docker in the sandbox through Agent DX command, file and tunnel interfaces. A complete client-side example is in [compose_checkpoint.py](examples/compose_checkpoint.py).

`ComposeProject.prepare()` freezes a private local copy of the selected context and Compose bytes and produces sandbox options. After staging, `start_runtime()` records the active services reported by the guest’s official `docker compose config --services` in the descriptor, including services from included projects and the selected profiles. The host-network overlay uses Compose’s resolved model. Client-managed pre-registration separately discovers image inputs during preparation. Put `output_dir` outside the input context. Keep build contexts inside the selected directory. The default `network="bridge"` preserves original Compose network definitions, Docker IPAM, DNS and published TCP/UDP ports. The explicit `network="host"` compatibility profile still adds host/loopback aliases and rejects explicit Compose networks. Scaled service process handles are rejected. Task files are not rewritten. Generic SDK defaults contain no Harbor service or artifact names.

Native `project.up()` honors the project’s Compose policy. For example, `pull_policy: always` can contact the registry even when the image is present. After building locally or with the optional Buildx plugin, use `project.up(build=False, pull="never")` to start those exact local images with `--no-build --pull never`. Pass `build=True` to request a build on startup. The native pull choices are `"always"`, `"missing"`, and `"never"`.

In client-managed automatic image mode, both Dockerfile bases and image-only services use pinned ROFS mounts. `pull()` verifies their Docker references and committed snapshots; `up()` verifies them again and prevents native repeat pulls. This includes `image: name:tag@sha256:...`, for which native Compose's missing policy can still request layer extraction. Tags are resolved once during preparation; missing or changed registrations fail without fallback. Without automatic images, native Compose pull behavior is retained.

Client-managed discovery requires an image bridge reporting `discover_schema: 2`
via `--mode capabilities`. Discovery
confines build/Dockerfile and `.env` reads to the frozen context and receives
only explicitly supplied project variables. `include` / `extends.file` and
remote contexts are not supported in client-managed discovery. Valid shared chains
across different manifests/configs are supported after OCI configuration checks.

```python
from pathlib import Path
from akernel_sdk import ComposeProject, DockerRuntime, Sandbox

project = ComposeProject.prepare(
    "./project", ["./project/docker-compose.yaml"],
    runtime=DockerRuntime(bridge_binary=Path("/opt/tools/akernel-image-bridge"),
                          writable_mb=2048, writable_backing="file"),
    auto_images=True, output_dir="./artifacts/compose",
)
sandbox = Sandbox(image=DockerRuntime.default_image, cpu=4000,
                  memory=8192, storage_mb=30720, cwd="/", failover=False,
                  **project.sandbox_options())
try:
    project.start_runtime(sandbox)       # fresh creation only
    project.build(timeout=600)
    project.pull(timeout=600)
    # Apply the application's running network policy here if required.
    project.up(wait_timeout=600)
    worker = project.service("worker")
    print(worker.exec("uname -s").stdout)  # POSIX sh by default
    process = worker.start_command("exec ./worker", cwd="/app")
    snapshot = sandbox.create_snapshot(timeout=300)
    project_state, command_id = project.descriptor, process.command_id
    # Persist these JSON descriptors with application/harness state as needed.
    sandbox.kill(delete_remote=True, require_confirmation=True)
    restored = Sandbox.from_snapshot(snapshot, cwd="/", failover=False,
                                     **project.sandbox_options())
    try:
        attached = ComposeProject.attach(restored, project_state)
        original = restored.commands.connect(command_id)  # no build/up/relaunch
    finally:
        restored.kill()
        Sandbox.delete_snapshot(snapshot.snapshot_id)
finally:
    sandbox.kill()
```

`ServiceHandle` provides exec, upload/download (including directories), stop and process start. `start_command()` starts native Compose exec through the sandbox command API without installing a service monitor or requiring Python in the service. Its handle PID belongs to the outer Docker CLI; persist its stable `command_id` and reconnect through `restored.commands.connect(command_id)` after whole-sandbox restore. The runtime captures the Docker CLI, dockerd and inner process together. Do not use the outer PID to signal an inner service process. Whole-sandbox checkpointing requires no application stop/continue or model-idle barrier.

The separate explicit `start_process()` API returns a `ServiceProcessHandle` for callers that need inner PID/tree signalling. Select shell, login behavior, cwd, user and environment explicitly; the SDK does not assign a special main service. `ServiceProcessHandle` uses a stable process token, Docker container ID/start time and Linux process start time. Its in-service monitor and identity record are captured with the sandbox. It supports inspect, tree stop/continue/terminate/kill and exit-code wait. Python 3 is required only for managed service processes, not ordinary service exec. The process is detached from the short-lived docker-exec submission; outer command PIDs are not used to signal the inner process.

Unknown start failures retain `error.process_descriptor`; attach using that token to observe the original execution instead of submitting it again. A restarted/replaced container or changed process identity is rejected. A partial runtime startup is fresh-only and cannot be replayed on the same project object; delete the owned sandbox after failure. Compose failures retain phase, exit code, stdout/stderr and diagnostic logs. The SDK never silently retries a side-effecting Compose operation with an unknown outcome.

`ComposeProject.attach()` only reconstructs client bindings. It does not upload files, start daemons, build images or recreate services. Snapshot restore must retain the same mount/upper options, rebind tunnels and the current network policy, and fence the previous execution before resuming it. Application conversation state and checkpoint timing remain with the application. Descriptors may contain explicit project environment values; store them with the same protection as application configuration.


### Native Compose networking and model tunnels

The Linux/amd64 runsc Docker profile requires Docker 28's operator-owned
`--net-raw=true` and `--allow-packet-socket-write=true` flags. The outer runtime
image supplies `ip`, `iptables-legacy` and `iptables-legacy-restore`. No task
Dockerfile or Compose edit is needed. These are node/runtime prerequisites;
the SDK never changes a deployment. Existing shared ROFS lower and file-backed
upper mounts are independent of the network choice.

The SDK enables IPv4 forwarding and MASQUERADE inside the sandbox and keeps independent
bridges from routing directly to each other. Docker owns bridge creation, IPAM,
embedded DNS and TCP/UDP userland port proxies. Global dockerd iptables handling
is disabled because this runsc lacks Docker's `addrtype` matcher. A daemon-only
PATH selects legacy tools for Docker's per-container DNS DNAT; system symlinks
and original user files are preserved. IPv6-only egress, non-bridge drivers and
arbitrary Docker firewall/driver options are outside the supported profile.

After restore, the guest uplink remains `eth0` even if the host TAP changes.
New outbound connections use the current sandbox IP automatically.
`attach()` remains free of remote operations. Established connections
inside the sandbox, including through its published-port proxy, are retained.
Connections to external peers do not acquire address-migration guarantees.

An `HttpReverseTunnel` listens on the **outer** loopback. For a service on its
own bridge, install Python 3 in the outer guest for the optional relay, then use the service-specific controlled entry point:

```python
# Pass the same HttpReverseTunnel on fresh creation and Sandbox.from_snapshot.
url = project.service("worker").expose_tunnel(tunnel)
process = project.service("worker").start_process(
    "exec python3 worker.py", envs={"MODEL_BASE_URL": url},
)
```

`expose_tunnel()` binds an ephemeral port only on an attached IPv4 gateway and
accepts only that service's IP. It relays TCP bytes without changing URLs,
authentication headers, HTTP or SSE. An internal bridge can use its local
gateway without gaining general egress. Host-network services retain the
original loopback URL. The relay and JSON descriptor enter the sandbox snapshot;
restored projects reuse the entry point without starting another listener.
Container replacement, a missing relay descriptor on restore, or ambiguous
launch outcomes fail closed. Network-none and IPv6-only services cannot use this
IPv4 entry point.

Run the opt-in real network regression only against an owned test instance:

```sh
AKERNEL_RUN_COMPOSE_TESTS=1 \
AKERNEL_TEST_DIND_IMAGE='<compatible-dind-image>' \
AKERNEL_TEST_IMAGE_BRIDGE_BINARY='/absolute/path/akernel-image-bridge' \
python -m unittest tests.integration.test_compose_network -v
```

It checks default/custom DNS, aliases, disjoint-network isolation, TCP/UDP port
mappings, peer-restricted model HTTP/auth/SSE, new egress, and original service
and published-port TCP sockets across two snapshot/delete/restore cycles. All
owned environments and snapshots are deleted; no deployment is changed.

Explicit service process-tree control freezes waiters before descendants and thaws descendants before waiters, preserving Bash job-control wait semantics. Numeric PID order is not used as ancestry. Whole-sandbox checkpointing does not require these signals.

### Migrate from managed Docker profiles

Replace `DockerRuntime(profile=...)`, `DockerRuntime.managed()` and
`managedRuntimeProfile` with an explicit guest image and native runsc DinD.
Replace `build_image(context)` with a native Docker build in that guest.
For example, given a project staged in `/work` with a Dockerfile and Compose file:

```python
extra = {"dind": True, "dockerStorageMB": 8192}
with Sandbox.create(
    image=guest, runtime="runsc", storage_mb=4096, extra_config=extra,
) as sandbox:
    DockerRuntime().start(sandbox)
    sandbox.commands.run("docker build -t app:local .", cwd="/work", check=True)
    sandbox.commands.run("docker compose up -d --wait", cwd="/work", check=True)
```

This requests 4 GiB for the root and 8 GiB for Docker. Docker uses the default
guest socket. Use a builder compatible with the chosen snapshotter and output.
For registry publication, configure the builder's own scoped write access.
Pin published images by digest for subsequent consumption. Remote Nydus builds
can use the [optional Buildx adapter](../../builder/dind/buildx/README.md)
shipped with the image bridge. Enable it at Docker startup with a remote
BuildKit endpoint and an output prefix. The adapter requires official Buildx
and runs without Python in the guest. To reuse builds across trusted sandboxes,
set [`AKERNEL_DIND_CACHE_URL`](../../builder/dind/buildx/README.md#shared-results)
on the SDK host at startup and restore. The default cache TTL is 24 hours
since publication or the last hit.

Native pulls use the node image manager and its registry credentials. Include
the original `extra_config` on restore. Preserve the tool bundle, Docker disk,
image digests and `extra_images.json`. Fence the source, restore the snapshot,
and attach the saved descriptor or command ID without replaying startup,
build, pull or Compose up. Legacy profile snapshots cannot migrate in place.
Recreate their workloads under native DinD and take new snapshots.
See the [node setup and recovery guide](../../builder/dind/README.md).

### Retained registry publications

For images published through the separate retention service, call
`release_image("registry/repository@sha256:…")` or use
`ak image release <reference>` to request early expiry.
One
tenant credential can release recorded publications owned by that tenant.
The request leaves running sandboxes and recoverable snapshots protected.
An explicit `Client(api_url=..., api_key=..., verify_tls=...)` uses that cluster,
credential and TLS policy for all sandbox image operations, including mount
admission, restore and cleanup. Process-level private retention overrides apply
only to the environment-configured SDK.

If stopping a managed sandbox reports an uncertain outcome or receipt failure,
keep its handle and call `kill()` again. After confirmed teardown the SDK
retries only the receipt. The retention service protects the digest and fences
managed reuse of the same name while the stop is unresolved. Before resuming
a saved process that needs exclusive access, an owning handle can call
`sandbox.kill(delete_remote=True, require_confirmation=True)` for either a
managed or durable image. This requires the ADX generation-conditional stop
endpoint. The worker must confirm the expected assignment is deleted and holds
no resources. A missing endpoint, missing worker, or ordinary DELETE response
cannot authorize the clone. For a durable image, retry an interrupted strict
stop on the same owning or connected handle. After dispatch, the handle reuses
the original request ID and assignment even if the directory entry disappears
or a new sandbox takes the name. If ADX explicitly reports that the first
request never started, the next call checks the handle's original lifetime
again and can stop a resumed assignment using a new request ID. A refusal
after a timeout leaves the original request pending.

For a managed sandbox, retry an interrupted `kill()` on the same handle returned
by `Sandbox(...)`, `Sandbox.from_snapshot(...)`, or `Sandbox.connect(...)`.
Retry `Sandbox.kill_by_id(id)` from the same process and client. Once the
ledger reserves an assignment, retries use its generation and the original
stop request ID, even if the sandbox has disappeared from the directory.
After worker confirmation, retries only finish the reserved image holds.
A first `not_started` refusal can cancel the reservation when the server
echoes the stop request ID in the error body or the `X-Request-Id` header.
All supplied request, operation and environment IDs must match the stop.
If cancellation fails, the next retry completes it and reports the rejection.

Once dispatched, a stop awaiting worker proof reports `outcome="unknown"`
and `retry="same_operation"`. For example, a replay rejected with HTTP 403
preserves that status for diagnosis and keeps the reservation. Once access is
restored, retry on the same handle or by-ID client to retrieve the receipt.
A forked child calling `kill_by_id` looks up the ID again, which can refer
to a new assignment after name reuse.

Physical storage is reclaimed asynchronously according to the operator's GC
policy. The operation can be repeated while its terminal receipt is retained.

See the [operator guide](../../deploy/registry-retention/README.md) for retention
and capacity maintenance. Keep Docker service image digests available while
their checkpoints exist.
