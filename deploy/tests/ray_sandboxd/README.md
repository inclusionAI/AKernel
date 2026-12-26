# Test the AKernel backend on stock Ray

This opt-in test creates an isolated kind cluster with a Head and one
privileged Linux Worker. The Head runs the reaper and a loopback-only Ray
Serve proxy. The Worker runs sandboxd and hosts all positive-CPU sandboxes.
Ray cluster authentication and the HTTP bearer token use separate credentials.

Use a dedicated rootful Podman connection with cgroup v2, OverlayFS-capable
node storage, TUN, FUSE, and the [AKernel network ACL prerequisites](../../README.md).
Install Git, Go, curl, Python 3.10+, kind, kubectl and Podman on the client.
Initialize the sandboxd submodule. Have a local AKernel all-in-one image with
the pinned distill-fs release on that connection. The harness compiles sandboxd
from the AKernel gitlink with the [Ray Worker interceptor](../../../integrations/ray-sandboxd/worker/),
installs its checksum-pinned gVisor release including
adjacent helpers and installs the three wheels in a clean image venv.
Use the Linux wheel for the image's Python ABI and architecture, built from
the official Ray commit pinned in [run.py](run.py). The checker reads the
wheel's commit before building and verifies the imported code at image build.

Run from the AKernel root. Supply a fresh output directory for the two
AKernel wheels and the matching official Ray wheel separately.

```bash
export CONTAINER_CONNECTION=podman-machine-default-root
export AKERNEL_IMAGE=localhost/akernel/all-in-one:my-tag
export RAY_WHEEL=/absolute/path/to/ray-3.0.0.dev0-cp312-cp312-manylinux2014_aarch64.whl
out=$(mktemp -d)
python3 -m build --wheel --outdir "$out" sdk/python
python3 -m build --wheel --outdir "$out" integrations/ray-sandboxd
export SDK_WHEEL=$(ls "$out"/akernel_sdk-*.whl)
export PLUGIN_WHEEL=$(ls "$out"/akernel_ray_backend-*.whl)
kit=deploy/tests/ray_sandboxd/run.py
python3 "$kit" check
python3 "$kit" up
python3 "$kit" test
python3 "$kit" status
python3 "$kit" down
```

`check` runs offline. `up` needs the Go modules, Python package index,
GitHub release assets and kind node image available. The verified gVisor
archive is cached under `.akernel/ray-sandboxd/` and rechecked on reuse.
Set `KIND_NODE_IMAGE` to select a compatible node
image. The Worker fetches `SANDBOXD_TEST_IMAGE` (default
`mirror.gcr.io/library/python:3.12-slim`) at test time. The guest must contain
`/usr/local/bin/python3` and `/bin/sh`. Run on an idle Worker. The test kills
its dedicated fault actor while a control guest is still running, and checks
both daemon inventory and Ray resource release. A second fault drops the
acknowledgement after a successful sandboxd Start RPC. It checks that the
runtime recovers without issuing another Start and that a command timeout
leaves the recovered guest usable. A third fault stalls a loopback OCI
manifest request until Start times out and discards the error trailers.
It checks that the failed attempt's GCS claim clears while its host is
still alive, then verifies the empty inventory and restored Ray resources.

The kubeconfig, cluster identity and operation lock live under
`.akernel/ray-sandboxd/`. Use `status` for diagnostics, then `down` to remove
the matching test cluster. The Podman machine and its images are retained.
Recreate the cluster after changing a wheel or test script.

After an interrupted `up` or `down`, retry `down` on the same rootful
connection. If creation stopped before saving the container ID, recovery
checks the ownership label in the control plane's `/kind/kubeadm.conf`.
If that file was never written, identity cannot be verified, or orphaned
Podman volumes remain, the runner keeps the profile for manual inspection.
The lifecycle tests run offline with
`python3 -m unittest discover -s deploy/tests/ray_sandboxd -p test_run.py`.
