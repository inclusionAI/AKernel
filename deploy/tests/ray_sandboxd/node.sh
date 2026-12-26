#!/bin/bash
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
cd /opt/smoke
ray_args=(--node-ip-address="$POD_IP" --object-store-memory=134217728 --block)
if [[ $1 == head ]]; then
    # Keep positive-CPU sandbox actors off the head. Start the reaper outside
    # the Serve replicas and fail the pod if either service exits.
    python -m ray.scripts.scripts start --head --port=6379 --num-cpus=0 \
        --include-dashboard=false "${ray_args[@]}" &
    head=$!
    for _ in {1..90}; do
        kill -0 "$head"
        if [[ -f /tmp/ray/ray_current_cluster ]] && (echo >"/dev/tcp/$POD_IP/6379") 2>/dev/null; then
            break
        fi
        sleep 1
    done
    RAY_ADDRESS=auto python -m akernel_ray_backend &
    wait -n "$head" "$!"
    exit 1
fi

# containerd already mounted cgroup2. Save the worker's path before unshare
# makes /proc/1/cgroup relative to this process's new cgroup namespace.
cg=/sys/fs/cgroup
if [[ $1 == worker ]]; then
    membership=$(</proc/1/cgroup)
    [[ $$ == 1 && $membership == 0::/* && -f $cg/cgroup.controllers ]] || {
        echo "Expected worker PID 1 on cgroup v2, got $membership" >&2
        exit 1
    }
    own=$cg
    if ! grep -qx 1 "$cg/cgroup.procs"; then
        own="$cg${membership#0::}"
    fi
    if [[ $own == *'/../'* ]] || ! grep -qx 1 "$own/cgroup.procs"; then
        echo "Cannot identify worker cgroup for $membership" >&2
        exit 1
    fi
    exec unshare --mount --cgroup --propagation private /bin/bash "$0" delegated "$own"
fi
[[ $1 == delegated && $$ == 1 && $(</proc/1/cgroup) == '0::/' ]] || {
    echo "Expected PID 1 at the root of a private cgroup namespace" >&2
    exit 1
}
# Only expose the worker subtree to sandboxd, never delegate the kind node's
# root. When the runtime already scoped the mount to this worker, reuse it.
if [[ $2 != "$cg" ]]; then
    mount --bind "$2" "$cg"
fi
if ! grep -qx 1 "$cg/cgroup.procs" || [[ ! -w $cg/cgroup.subtree_control ]] ||
    ! awk '$4 == "/" && $5 == "/sys/fs/cgroup" && / - cgroup2 / {found=1} END {exit !found}' /proc/self/mountinfo; then
    echo "Expected a writable cgroup2 mount rooted at worker PID 1" >&2
    grep ' - cgroup2 ' /proc/self/mountinfo >&2 || true
    exit 1
fi
cat "$cg/cgroup.controllers"
mkdir "$cg/ray-services"
echo 0 > "$cg/ray-services/cgroup.procs"
[[ $(</proc/1/cgroup) == '0::/ray-services' ]] || {
    echo "PID 1 did not move into ray-services" >&2
    exit 1
}
echo '+cpu +memory +pids' > "$cg/cgroup.subtree_control"
enabled=$(<"$cg/cgroup.subtree_control")
echo "Worker cgroup controllers: $enabled"
for controller in cpu memory pids; do
    [[ " $enabled " == *" $controller "* ]] || {
        echo "Missing cgroup controller: $controller" >&2
        exit 1
    }
done
for device in /dev/net/tun /dev/fuse; do
    [[ -c $device ]] || { echo "Missing Worker device: $device" >&2; exit 1; }
done
if [[ ! -r /proc/sys/net/bridge/bridge-nf-call-iptables ]]; then
    echo "Load br_netfilter on the Podman host before starting the Worker" >&2
    exit 1
fi
runsc --version
# Exercise the same two mounts as the OCI image and private runsc rootfs
# before downloading any layers. These mounts stay in our private namespace.
data=/var/lib/sandboxd
echo "sandboxd storage: $(stat -f -c %T "$data")"
probe=$(mktemp -d "$data/.overlay-check.XXXXXX")
mkdir "$probe"/{base,layer,image,upper,work,rootfs}
mount -t overlay overlay -o "lowerdir=$probe/layer:$probe/base" "$probe/image"
if ! mount -t overlay overlay \
    -o "lowerdir=$probe/image,upperdir=$probe/upper,workdir=$probe/work" "$probe/rootfs"; then
    echo "runsc needs an OverlayFS-compatible upperdir on the sandboxd volume" >&2
    exit 1
fi
umount "$probe/rootfs"
umount "$probe/image"
rm -rf -- "$probe"
install -d -m 0700 /run/sandboxd
(umask 077; exec sandboxd -config /etc/sandboxd/sandboxd.toml -log-file /tmp/sandboxd.log) &
daemon=$!
trap 'tail -n 80 /tmp/sandboxd.log 2>/dev/null || true' EXIT
for _ in {1..90}; do
    kill -0 "$daemon"
    if [[ -S $RAY_SANDBOXD_SOCKET ]] && sbox list; then break; fi
    sleep 1
done
test -S "$RAY_SANDBOXD_SOCKET"
chmod 0600 "$RAY_SANDBOXD_SOCKET"
sbox list
tail -n 12 /tmp/sandboxd.log
python -m ray.scripts.scripts start --address="$HEAD_IP:6379" \
    --node-manager-port=20001 --num-cpus=4 --memory=2147483648 \
    --resources='{"sandboxd_runsc":1}' "${ray_args[@]}" &
worker=$!
# Stop the test pod if either service exits. Send daemon diagnostics to kubectl logs.
tail -n 0 -F /tmp/sandboxd.log &
wait -n "$daemon" "$worker"
exit 1
