#!/bin/bash

# Copyright (c) 2026 Ant Group Corporation.
#
# SPDX-License-Identifier: Apache-2.0
# This script starts the akernel in standalone mode

set -e

# Configuration
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${SCRIPT_DIR}/config"
DATA_DIR="${AKERNEL_STANDALONE_DATA_DIR:-${SCRIPT_DIR}/data}"
NODE_CONTAINER_NAME="akernel-node"
IMAGE="${IMAGE:-akerneldev/all-in-one:latest}"
TOKEN_FILE="${DATA_DIR}/token"
SANDBOXD_CONFIG_FILE="${DATA_DIR}/sandboxd/config.toml"
AKERNEL_NAT_BACKEND="${AKERNEL_NAT_BACKEND:-iptables}"
AKERNEL_ENABLE_RUNC="${AKERNEL_ENABLE_RUNC:-false}"
AKERNEL_ENABLE_EGRESS="${AKERNEL_ENABLE_EGRESS:-true}"
AKERNEL_BOOTSTRAP_MODE="${AKERNEL_BOOTSTRAP_MODE:-bind}"
AKERNEL_CONTROL_BIND="${AKERNEL_CONTROL_BIND:-0.0.0.0}"
AKERNEL_CONTROL_PORT="${AKERNEL_CONTROL_PORT:-443}"
AKERNEL_DATA_BIND="${AKERNEL_DATA_BIND:-0.0.0.0}"
AKERNEL_DATA_PORT="${AKERNEL_DATA_PORT:-80}"
AKERNEL_ENDPOINT_HOST="${AKERNEL_ENDPOINT_HOST:-127.0.0.1}"
AKERNEL_CHUNK_DB_SIZE="${AKERNEL_CHUNK_DB_SIZE:-}"
AKERNEL_FIRECRACKER_BACKEND="${AKERNEL_FIRECRACKER_BACKEND:-kvm}"
AKERNEL_PVM_MEMORY_LIMIT_ENABLED="${AKERNEL_PVM_MEMORY_LIMIT_ENABLED-false}"

# Container runtime command (docker or pouch)
DOCKER_CMD=""
DOCKER_PREFIX=()
CONTAINER_PLATFORM_ARGS=()
PROXY_RUN_ARGS=()
GPU_RUN_ARGS=()
AFS_RUN_ARGS=()

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Probe the authenticated ADX edge without exposing the API key in the curl
# command line. curl reads its header from stdin, so the key does not appear in
# process listings or normal command logs.
probe_adx_health() {
    local url="$1"
    local token

    if [[ ! -s "${TOKEN_FILE}" ]]; then
        return 1
    fi
    token="$(< "${TOKEN_FILE}")"
    printf 'header = "X-Auth: %s"\n' "${token}" \
        | curl --noproxy '*' -fkSs --config - "${url}" > /dev/null
}

probe_adx_capacity() {
    local url="$1"
    local token
    local response

    if [[ ! -s "${TOKEN_FILE}" ]]; then
        return 1
    fi
    token="$(< "${TOKEN_FILE}")"
    response="$(
        printf 'header = "X-Auth: %s"\n' "${token}" \
            | curl --noproxy '*' -fkSs --config - "${url}"
    )" || return 1
    python3 -c '
import json
import sys

try:
    payload = json.load(sys.stdin)
except (json.JSONDecodeError, OSError):
    raise SystemExit(1)

items = payload.get("items")
if not isinstance(items, list):
    raise SystemExit(1)

for item in items:
    if not isinstance(item, dict):
        continue
    allocatable = item.get("allocatable")
    if not isinstance(allocatable, dict):
        continue
    if allocatable.get("CPU", 0) > 0 and allocatable.get("Memory", 0) > 0:
        raise SystemExit(0)
raise SystemExit(1)
' <<< "${response}"
}

probe_adx_data_listener() {
    local url="$1"
    local status

    status="$(
        curl --noproxy '*' -sS -o /dev/null -w '%{http_code}' "${url}"
    )" || return 1
    [[ "${status}" == "426" ]]
}

# Check prerequisites
check_prerequisites() {
    log_info "Checking prerequisites..."

    # Check Docker first, if not found, check Pouch
    if command -v docker &> /dev/null; then
        DOCKER_CMD="docker"
        log_info "Found Docker as container engine"
    elif command -v pouch &> /dev/null; then
        DOCKER_CMD="pouch"
        log_info "Found Pouch as container engine"
    else
        log_error "Neither Docker nor Pouch is installed or not in PATH"
        exit 1
    fi

    # Check if container runtime daemon is running. Prefer direct access so
    # users in the docker/pouch group do not need sudo; fall back to
    # passwordless sudo for hosts that require it.
    if ${DOCKER_CMD} info &> /dev/null; then
        DOCKER_PREFIX=()
    elif sudo -n ${DOCKER_CMD} info &> /dev/null; then
        DOCKER_PREFIX=(sudo)
    else
        log_error "${DOCKER_CMD} daemon is not running"
        exit 1
    fi

    log_info "${DOCKER_CMD} is available"

    if [[ ! -c /dev/kvm ]]; then
        log_warn "/dev/kvm is unavailable; standalone will support runsc but will not advertise Kata or Firecracker"
    elif [[ ! -r /dev/kvm || ! -w /dev/kvm ]]; then
        log_warn "/dev/kvm is not accessible to the current user; verify that the privileged node container can access it before using Kata or Firecracker"
    fi

    if ! command -v curl &> /dev/null; then
        log_error "curl is required to verify the standalone endpoint"
        exit 1
    fi
    if ! command -v python3 &> /dev/null; then
        log_error "python3 is required to verify the ADX resource directory"
        exit 1
    fi

    local port
    for port in "${AKERNEL_CONTROL_PORT}" "${AKERNEL_DATA_PORT}"; do
        if [[ ! "${port}" =~ ^[0-9]+$ || "${port}" -lt 1 || "${port}" -gt 65535 ]]; then
            log_error "standalone ports must be integers between 1 and 65535"
            exit 1
        fi
    done
    if [[ "${AKERNEL_CONTROL_BIND}:${AKERNEL_CONTROL_PORT}" == \
          "${AKERNEL_DATA_BIND}:${AKERNEL_DATA_PORT}" ]]; then
        log_error "control and data listeners cannot use the same host address and port"
        exit 1
    fi
    if [[ -z "${AKERNEL_ENDPOINT_HOST}" ]]; then
        log_error "AKERNEL_ENDPOINT_HOST must not be empty"
        exit 1
    fi

    case "${AKERNEL_ENABLE_RUNC}" in
        true|false)
            ;;
        *)
            log_error "AKERNEL_ENABLE_RUNC must be true or false"
            exit 1
            ;;
    esac
    case "${AKERNEL_FIRECRACKER_BACKEND}" in
        kvm|pvm) ;;
        *)
            log_error "AKERNEL_FIRECRACKER_BACKEND must be kvm or pvm"
            exit 1
            ;;
    esac
    case "${AKERNEL_PVM_MEMORY_LIMIT_ENABLED}" in
        true|false) ;;
        *)
            log_error "AKERNEL_PVM_MEMORY_LIMIT_ENABLED must be true or false"
            exit 1
            ;;
    esac
    if [[ "${AKERNEL_FIRECRACKER_BACKEND}" == pvm ]] &&
        ! python3 "${SCRIPT_DIR}/prepare-pvm-memory.py" --help >/dev/null; then
        exit 1
    fi
    if [[ "${DATA_DIR}" != /* ]]; then
        log_error "AKERNEL_STANDALONE_DATA_DIR must be an absolute path"
        exit 1
    fi

    # Check if config files exist
    local config_files=(
        "config.json"
        "oss.json"
        "registry.json"
        "sandboxd_config.toml"
        "oss_auths.json"
        "registry_auths.json"
    )

    local missing=0
    for file in "${config_files[@]}"; do
        if [[ ! -f "${CONFIG_DIR}/${file}" ]]; then
            log_error "Missing config file: ${CONFIG_DIR}/${file}"
            missing=1
        fi
    done

    if [[ $missing -eq 1 ]]; then
        exit 1
    fi

    log_info "All config files found"
}

prepare_data() {
    # config/ holds inputs; image_manager/ is runtime state that sandboxd wipes
    # on pod change. Create the profile only after read-only launch gates pass.
    mkdir -p "${DATA_DIR}/sandboxd/config" "${DATA_DIR}/sandboxd/image_manager"
    log_info "Data directory: ${DATA_DIR}"
}


# Stop and remove existing container
cleanup_existing() {
    if "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} container inspect "${NODE_CONTAINER_NAME}" &> /dev/null; then
        log_warn "Existing container '${NODE_CONTAINER_NAME}' found; run stop.sh first"
        exit 1
    fi
}

# Pull an image when it is not already available locally.
ensure_image() {
    local image="$1"
    if "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} image inspect "${image}" &> /dev/null; then
        validate_image_platform "${image}"
        log_info "Using local image: ${image}"
        return 0
    fi

    log_info "Pulling image: ${image}"
    if "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} pull "${CONTAINER_PLATFORM_ARGS[@]}" "${image}"; then
        validate_image_platform "${image}"
        log_info "Image pulled successfully"
    else
        log_error "Failed to pull image: ${image}"
        exit 1
    fi
}

validate_container_proxy() {
    local proxy="${AKERNEL_CONTAINER_PROXY:-}"
    if [[ -z "${proxy}" ]]; then
        return 0
    fi
    local no_proxy="${AKERNEL_CONTAINER_NO_PROXY:-localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"
    if [[ "${proxy}${no_proxy}" == *$'\r'* || "${proxy}${no_proxy}" == *$'\n'* ]]; then
        log_error "Container proxy configuration must not contain line breaks"
        exit 1
    fi
}

configure_container_proxy() {
    local proxy="${AKERNEL_CONTAINER_PROXY:-}"
    if [[ -z "${proxy}" ]]; then
        return 0
    fi
    validate_container_proxy
    local no_proxy="${AKERNEL_CONTAINER_NO_PROXY:-localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"
    local proxy_tmp
    proxy_tmp="$(umask 077; mktemp "${DATA_DIR}/.proxy.env.XXXXXX")"
    if ! (
        umask 077
        printf '%s\n' \
            "HTTP_PROXY=${proxy}" "HTTPS_PROXY=${proxy}" "ALL_PROXY=${proxy}" \
            "http_proxy=${proxy}" "https_proxy=${proxy}" "all_proxy=${proxy}" \
            "NO_PROXY=${no_proxy}" "no_proxy=${no_proxy}" > "${proxy_tmp}" &&
            chmod 0600 "${proxy_tmp}" &&
            mv -f -- "${proxy_tmp}" "${DATA_DIR}/proxy.env"
    ); then
        rm -f -- "${proxy_tmp}"
        log_error "Could not write protected container proxy configuration"
        exit 1
    fi
    log_info "Using configured container proxy"

    PROXY_RUN_ARGS=(
        --add-host=host.docker.internal:host-gateway
        --env-file "${DATA_DIR}/proxy.env"
        -v "${DATA_DIR}/proxy.env:/etc/akernel/proxy.env:ro"
    )
}

configure_gpu() {
    if [[ "${AKERNEL_ENABLE_GPU:-false}" != "true" ]]; then
        return 0
    fi
    if [[ "${DOCKER_CMD}" != "docker" ]]; then
        log_error "AKERNEL_ENABLE_GPU currently requires Docker"
        exit 1
    fi

    GPU_RUN_ARGS=(
        --gpus "${AKERNEL_GPU_DEVICES:-all}"
        -e NVIDIA_DRIVER_CAPABILITIES="${NVIDIA_DRIVER_CAPABILITIES:-compute,utility}"
    )
    log_info "Enabling NVIDIA GPU access for the AKernel node container"
}

configure_network() {
    local config_tmp="${SANDBOXD_CONFIG_FILE}.tmp"
    local pvm_config
    local sed_args=(
        -E
        -e "s/^[[:space:]]*nat_backend[[:space:]]*=.*/nat_backend=\"${AKERNEL_NAT_BACKEND}\"/"
    )

    if [[ "${AKERNEL_ENABLE_EGRESS:-true}" == true ]]; then
        sed_args+=(-e '/^\[plugin\.network\]$/a\
selective_egress_port=19004\
trusted_local_endpoints=["10.88.0.1:19003"]
')
    fi

    if [[ "${AKERNEL_FIRECRACKER_BACKEND}" == pvm ]]; then
        case "${AKERNEL_PVM_MEMORY_LIMIT_ENABLED-false}" in
            true|false) ;;
            *)
                log_error "AKERNEL_PVM_MEMORY_LIMIT_ENABLED must be true or false"
                exit 1
                ;;
        esac
        if ! grep -q '^\[plugin.runtime.firecracker\]$' \
            "${CONFIG_DIR}/sandboxd_config.toml" || \
           ! grep -q '^firecracker="/usr/local/bin/firecracker"$' \
            "${CONFIG_DIR}/sandboxd_config.toml"; then
            log_error "PVM selection requires the standard Firecracker config section and binary entry"
            exit 1
        fi
        pvm_config="$(python3 "${SCRIPT_DIR}/prepare-pvm-memory.py" \
            "${CONFIG_DIR}/sandboxd_config.toml" "${AKERNEL_PVM_MEMORY_LIMIT_ENABLED-false}")" || exit 1
        sed_args+=(
            -e 's/^firecracker=/firecracker-pvm=/'
            -e 's/^\[plugin.runtime.firecracker\]$/[plugin.runtime.firecracker_pvm]/'
            -e '/^kata=/d'
        )
    fi

    case "${AKERNEL_NAT_BACKEND}" in
        iptables|bpfnat)
            ;;
        *)
            log_error "AKERNEL_NAT_BACKEND must be 'iptables' or 'bpfnat'"
            exit 1
            ;;
    esac

    if ! grep -q '^[[:space:]]*nat_backend[[:space:]]*=' \
        "${CONFIG_DIR}/sandboxd_config.toml"; then
        log_error "Missing nat_backend in ${CONFIG_DIR}/sandboxd_config.toml"
        exit 1
    fi
    if [[ "${AKERNEL_ENABLE_RUNC}" == "true" ]]; then
        if ! grep -q '^[[:space:]]*# AKERNEL_RUNTIME_RUNC[[:space:]]*$' \
            "${CONFIG_DIR}/sandboxd_config.toml"; then
            log_error "AKERNEL_ENABLE_RUNC requires the # AKERNEL_RUNTIME_RUNC marker in sandboxd_config.toml"
            exit 1
        fi
        sed_args+=(
            -e 's|^[[:space:]]*# AKERNEL_RUNTIME_RUNC[[:space:]]*$|runc="/usr/local/bin/runc"|'
        )
        if ! awk '
            /^[[:space:]]*\[/ {
                in_runtime = ($0 ~ /^[[:space:]]*\[plugin\.runtime\][[:space:]]*(#.*)?$/)
            }
            /^[[:space:]]*# AKERNEL_DIRECT_RESOLVER[[:space:]]*$/ {
                count++
                if (!in_runtime) invalid = 1
            }
            END { exit !(count == 1 && !invalid) }
        ' "${CONFIG_DIR}/sandboxd_config.toml"; then
            log_error "AKERNEL_ENABLE_RUNC requires exactly one # AKERNEL_DIRECT_RESOLVER marker under [plugin.runtime] in sandboxd_config.toml"
            exit 1
        fi
        local resolver_args=(--output "${DATA_DIR}/sandboxd/config/direct-resolv.conf")
        if [[ -n "${AKERNEL_RUNC_RESOLV_CONF:-}" ]]; then
            resolver_args+=(--source "${AKERNEL_RUNC_RESOLV_CONF}")
        fi
        python3 "${SCRIPT_DIR}/select-resolver.py" "${resolver_args[@]}"
        sed_args+=(
            -e 's|^[[:space:]]*# AKERNEL_DIRECT_RESOLVER[[:space:]]*$|direct_resolv_conf_path="/home/akernel/sandboxd/config/direct-resolv.conf"|'
        )
    fi
    case "${AKERNEL_RUNSC_CHECKPOINT_MODE-full}" in
        full) ;;
        incremental)
            if [[ -n "${AKERNEL_AFS_MOUNT:-}" ]]; then
                log_error "Standalone runsc incremental requires local checkpoint storage"
                exit 1
            fi
            local template="${CONFIG_DIR}/sandboxd_config.toml"
            if [[ "$(grep -cx '# AKERNEL_RUNSC_CHECKPOINT_MODE' "$template")" != 1 ||
                  "$(grep -c '^filestore_dir_size=.*# AKERNEL_NATIVE_FILESTORE$' "$template")" != 1 ]]; then
                log_error "Incremental runsc requires the checkpoint mode and native filestore markers"
                exit 1
            fi
            sed_args+=(
                -e 's/^filestore_dir_size=.*# AKERNEL_NATIVE_FILESTORE$/filestore_dir_size=""/'
                -e '/^# AKERNEL_RUNSC_CHECKPOINT_MODE$/c\
checkpoint_mode="incremental"\
lazy_demand_only=true\
restore_map_unit=65536\
extra_args=["--net-raw=true", "--restore-parent-pages=immutable"]'
            )
            ;;
        *)
            log_error "AKERNEL_RUNSC_CHECKPOINT_MODE must be full or incremental"
            exit 1
            ;;
    esac

    if [[ -n "${AKERNEL_CHUNK_DB_SIZE}" ]]; then
        if [[ ! "${AKERNEL_CHUNK_DB_SIZE}" =~ ^[0-9]+(B|KiB|MiB|GiB|TiB)?$ ]]; then
            log_error "AKERNEL_CHUNK_DB_SIZE must be whole bytes or an integer with B/KiB/MiB/GiB/TiB"
            exit 1
        fi
        if ! grep -q '^[[:space:]]*# AKERNEL_CHUNK_DB_SIZE[[:space:]]*$' \
            "${CONFIG_DIR}/sandboxd_config.toml"; then
            log_error "AKERNEL_CHUNK_DB_SIZE requires the # AKERNEL_CHUNK_DB_SIZE marker in sandboxd_config.toml"
            exit 1
        fi
        sed_args+=(
            -e "s|^[[:space:]]*# AKERNEL_CHUNK_DB_SIZE[[:space:]]*$|chunk_db_size=\"${AKERNEL_CHUNK_DB_SIZE}\"|"
        )
    fi
    if [[ "${AKERNEL_FIRECRACKER_BACKEND}" == pvm ]]; then
        sed "${sed_args[@]}" <<< "${pvm_config}" > "${config_tmp}"
    else
        sed "${sed_args[@]}" "${CONFIG_DIR}/sandboxd_config.toml" > "${config_tmp}"
    fi
    # Validate the effective TOML before replacing the last usable config.
    python3 - "${config_tmp}" "${AKERNEL_RUNSC_CHECKPOINT_MODE-full}" <<'PYCONFIG'
import sys
try:
    import tomllib
except ModuleNotFoundError:
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        sys.exit("Standalone configuration requires Python 3.11+ or tomli on Python 3.10")

with open(sys.argv[1], "rb") as config:
    runtime = tomllib.load(config)["plugin"]["runtime"]
runsc = runtime.get("runsc", {})
if runsc.get("checkpoint_mode", "full") != sys.argv[2]:
    sys.exit("runsc checkpoint_mode does not match AKERNEL_RUNSC_CHECKPOINT_MODE")
if runsc.get("checkpoint_ro_root") or runsc.get("checkpoint_rw_root"):
    sys.exit("Standalone runsc cannot use shared checkpoint views")
if sys.argv[2] == "incremental" and (
    runtime.get("filestore_dir_size")
    or runtime.get("checkpoint_sync", {}).get("sync_output") is not True
    or runsc.get("background_restore") is not True
):
    sys.exit("Incremental runsc requires native filestore, output sync and background restore")
PYCONFIG
    mv "${config_tmp}" "${SANDBOXD_CONFIG_FILE}"

    if [[ "${AKERNEL_ENABLE_RUNC}" == "true" ]]; then
        log_info "Enabling the optional runc sandbox runtime"
    fi

    if [[ "${AKERNEL_NAT_BACKEND}" == "bpfnat" ]]; then
        log_warn "Using the experimental bpfnat network backend"
    else
        log_info "Using the iptables network backend"
    fi
}

validate_host_platform() {
    CONTAINER_PLATFORM_ARGS=()
    case "${AKERNEL_BOOTSTRAP_MODE:-bind}" in
        bind|erofs) ;;
        *) log_error "AKERNEL_BOOTSTRAP_MODE must be bind or erofs"; exit 1 ;;
    esac
    case "${AKERNEL_ENABLE_EGRESS:-true}" in
        true|false) ;;
        *) log_error "AKERNEL_ENABLE_EGRESS must be true or false"; exit 1 ;;
    esac
    if [[ "${AKERNEL_FIRECRACKER_BACKEND}" == pvm ]]; then
        AKERNEL_BOOTSTRAP_MODE=erofs
    fi
    case "${AKERNEL_ENABLE_GPU:-false}" in
        true|false) ;;
        *)
            log_error "AKERNEL_ENABLE_GPU must be true or false"
            exit 1
            ;;
    esac
    case "${AKERNEL_NAT_BACKEND}" in
        iptables|bpfnat) ;;
        *)
            log_error "AKERNEL_NAT_BACKEND must be 'iptables' or 'bpfnat'"
            exit 1
            ;;
    esac
    validate_container_proxy
    if [[ "${AKERNEL_ENABLE_GPU:-false}" == true && "${DOCKER_CMD}" != docker ]]; then
        log_error "AKERNEL_ENABLE_GPU currently requires Docker"
        exit 1
    fi
    if [[ "$(uname -s)" == "Darwin" ]]; then
        if [[ "${DOCKER_CMD}" != docker ||
              "$("${DOCKER_PREFIX[@]}" docker info --format '{{.OperatingSystem}}')" != OrbStack ]]; then
            log_error "macOS standalone requires OrbStack Docker"
            exit 1
        fi
        case "$("${DOCKER_PREFIX[@]}" docker info --format '{{.OSType}}/{{.Architecture}}')" in
            linux/arm64|linux/aarch64) ;;
            *)
                log_error "OrbStack standalone requires a native linux/arm64 Docker engine"
                exit 1
                ;;
        esac
        if [[ "${AKERNEL_ENABLE_GPU:-false}" != false ||
              "${AKERNEL_ENABLE_KATA:-false}" != false ||
              "${AKERNEL_ENABLE_FIRECRACKER:-false}" != false ||
              "${AKERNEL_NAT_BACKEND}" != iptables ]]; then
            log_error "OrbStack standalone requires iptables networking with Kata, Firecracker, and GPU disabled"
            exit 1
        fi
        CONTAINER_PLATFORM_ARGS=(--platform linux/arm64)
    fi
}

validate_image_platform() {
    local image="$1"
    if [[ "${#CONTAINER_PLATFORM_ARGS[@]}" -eq 0 ]]; then
        return 0
    fi
    local platform
    platform="$("${DOCKER_PREFIX[@]}" ${DOCKER_CMD} image inspect \
        --format '{{.Os}}/{{.Architecture}}' "${image}")"
    if [[ "${platform}" != linux/arm64 ]]; then
        log_error "Image ${image} is not native linux/arm64; select an ARM64 image reference. Existing local tags are not overwritten automatically"
        exit 1
    fi
}

validate_image_capabilities() {
    if [[ "${#CONTAINER_PLATFORM_ARGS[@]}" -gt 0 ]]; then
        local runtime
        for runtime in kata firecracker; do
            if [[ "$("${DOCKER_PREFIX[@]}" docker image inspect \
                --format "{{index .Config.Labels \"org.akernel.${runtime}.enabled\"}}" "${IMAGE}")" != false ]]; then
                log_error "OrbStack image must disable ${runtime}"
                exit 1
            fi
        done
    fi
    if [[ "${AKERNEL_ENABLE_RUNC}" == true &&
          "$("${DOCKER_PREFIX[@]}" ${DOCKER_CMD} image inspect \
            --format '{{index .Config.Labels "org.akernel.runc.enabled"}}' "${IMAGE}")" != true ]]; then
        log_error "AKERNEL_ENABLE_RUNC requires an image built with the runc payload enabled"
        exit 1
    fi
}

prepare_host_network_modules() {
    if [[ "${#CONTAINER_PLATFORM_ARGS[@]}" -gt 0 ]]; then
        "${DOCKER_PREFIX[@]}" docker run "${CONTAINER_PLATFORM_ARGS[@]}" --rm --privileged --net bridge \
            -e AKERNEL_ENABLE_RUNC="${AKERNEL_ENABLE_RUNC}" \
            -v "${SCRIPT_DIR}/orbstack-preflight.sh:/orbstack-preflight.sh:ro" \
            -v "${DATA_DIR}:/home/akernel" \
            --entrypoint /bin/bash "${IMAGE}" /orbstack-preflight.sh
        return
    fi

    local modprobe_bin
    modprobe_bin="$(command -v modprobe || true)"
    if [[ -z "${modprobe_bin}" ]]; then
        log_error "modprobe is required to load AKernel host network modules"
        exit 1
    fi

    if [[ "$(id -u)" -eq 0 ]]; then
        "${modprobe_bin}" tun
    elif sudo -n "${modprobe_bin}" tun; then
        :
    else
        log_error "Unable to load tun; run this script as root or allow passwordless sudo for modprobe"
        exit 1
    fi
    if [[ ! -c /dev/net/tun ]]; then
        log_error "tun loaded but /dev/net/tun is unavailable"
        exit 1
    fi
    log_info "Loaded host tun module for pooled TAP networking"

    if [[ "${AKERNEL_NAT_BACKEND}" != "iptables" ]]; then
        return 0
    fi

    if [[ "$(id -u)" -eq 0 ]]; then
        "${modprobe_bin}" ip_tables
        "${modprobe_bin}" iptable_filter
        "${modprobe_bin}" ip6_tables
        "${modprobe_bin}" ip6table_filter
        "${modprobe_bin}" br_netfilter
        "${modprobe_bin}" xt_physdev
        "${modprobe_bin}" nf_conntrack
        "${modprobe_bin}" nf_conntrack_netlink
        "${modprobe_bin}" xt_conntrack
        "${modprobe_bin}" xt_connmark
        "${modprobe_bin}" ip_set
        "${modprobe_bin}" ip_set_hash_ip
        "${modprobe_bin}" xt_set
    elif sudo -n "${modprobe_bin}" ip_tables &&
         sudo -n "${modprobe_bin}" iptable_filter &&
         sudo -n "${modprobe_bin}" ip6_tables &&
         sudo -n "${modprobe_bin}" ip6table_filter &&
         sudo -n "${modprobe_bin}" br_netfilter &&
         sudo -n "${modprobe_bin}" xt_physdev &&
         sudo -n "${modprobe_bin}" nf_conntrack &&
         sudo -n "${modprobe_bin}" nf_conntrack_netlink &&
         sudo -n "${modprobe_bin}" xt_conntrack &&
         sudo -n "${modprobe_bin}" xt_connmark &&
         sudo -n "${modprobe_bin}" ip_set &&
         sudo -n "${modprobe_bin}" ip_set_hash_ip &&
         sudo -n "${modprobe_bin}" xt_set; then
        :
    else
        log_error "Unable to load required iptables ACL modules; run this script as root or allow passwordless sudo for modprobe"
        exit 1
    fi

    if [[ ! -e /proc/sys/net/bridge/bridge-nf-call-iptables ||
          ! -e /proc/sys/net/bridge/bridge-nf-call-ip6tables ]]; then
        log_error "br_netfilter loaded but bridge netfilter sysctls are unavailable"
        exit 1
    fi
    log_info "Loaded host filter, bridge, conntrack, and ipset modules for the iptables ACL backend"
}

# AFS is managed independently; only its existing DFS mount is shared.
configure_afs() {
    AFS_RUN_ARGS=()
    if [[ -n "${AKERNEL_AFS_MOUNT:-}" ]]; then
        local mount_path
        mount_path="$(python3 "${SCRIPT_DIR}/validate-afs.py" "${AKERNEL_AFS_MOUNT}" \
          --prefix "${AKERNEL_AFS_CHECKPOINT_PREFIX:-akernel/checkpoints}")"
        AFS_RUN_ARGS=(
          --mount "type=bind,src=${mount_path},dst=/mnt/akernel-shared,bind-propagation=rslave"
          -e AKERNEL_AFS_CHECKPOINTS=true
          -e "AKERNEL_AFS_CHECKPOINT_PREFIX=${AKERNEL_AFS_CHECKPOINT_PREFIX:-akernel/checkpoints}"
        )
    fi
}

# Start the AKernel all-in-one container and publish Edge's distinct control
# and data listeners directly on the host.
start_node_container() {
    local endpoint_name
    local dind_args=()
    if [[ -f "${CONFIG_DIR}/buildkit.conf" ]]; then
        dind_args=(-v "${CONFIG_DIR}/buildkit.conf:/opt/akernel/dind/buildkit.conf:ro")
    fi
    local telemetry_args=()
    for endpoint_name in AKERNEL_ENV AKERNEL_CLUSTER_NAME PROMETHEUS_ENDPOINT LOKI_ENDPOINT TEMPO_ENDPOINT; do
        if [[ -n "${!endpoint_name:-}" ]]; then
            telemetry_args+=(-e "${endpoint_name}")
        fi
    done
    log_info "Starting container: ${NODE_CONTAINER_NAME}"
    "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} run -d \
        "${CONTAINER_PLATFORM_ARGS[@]}" \
        --name "${NODE_CONTAINER_NAME}" \
        --privileged \
        --net bridge \
        --restart always \
        -p "${AKERNEL_CONTROL_BIND}:${AKERNEL_CONTROL_PORT}:8443" \
        -p "${AKERNEL_DATA_BIND}:${AKERNEL_DATA_PORT}:8080" \
        -e container=oci \
        -e "AKERNEL_FIRECRACKER_BACKEND=${AKERNEL_FIRECRACKER_BACKEND}" \
        -e AKS_LOCAL_MODE="true" \
        -e AKERNEL_ROLE=standalone \
        "${telemetry_args[@]}" \
        "${dind_args[@]}" \
        -e NODE_NAME="$(hostname)" \
        -e POD_NAME=akernel-node-local \
        -e POD_NAMESPACE=default \
        -e TZ=Asia/Shanghai \
        -e AKERNEL_ENABLE_EGRESS="${AKERNEL_ENABLE_EGRESS}" \
        -e AKERNEL_BOOTSTRAP_MODE="${AKERNEL_BOOTSTRAP_MODE}" \
        -e ENABLE_TRACE="${ENABLE_TRACE:-false}" \
        -e AKERNEL_OVERSUBSCRIPTION="${AKERNEL_OVERSUBSCRIPTION:-}" \
        -e AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS="${AKERNEL_COORDINATOR_RECLAIM_INTERVAL_SECONDS:-}" \
        -e ENABLE_METRICS="${ENABLE_METRICS:-false}" \
        "${PROXY_RUN_ARGS[@]}" \
        "${GPU_RUN_ARGS[@]}" \
        "${AFS_RUN_ARGS[@]}" \
        --entrypoint=/usr/local/bin/akernel-entrypoint \
        -v "${DATA_DIR}:/home/akernel" \
        -v "${CONFIG_DIR}/oss_auths.json:/home/akernel/sandboxd/config/oss_auths.json:ro" \
        -v "${CONFIG_DIR}/oss.json:/home/akernel/sandboxd/config/oss.json:ro" \
        -v "${CONFIG_DIR}/registry_auths.json:/home/akernel/sandboxd/config/registry_auths.json:ro" \
        -v "${CONFIG_DIR}/registry.json:/home/akernel/sandboxd/config/registry.json:ro" \
        -v "${CONFIG_DIR}/config.json:/home/akernel/images/config.json:ro" \
        -v "${SANDBOXD_CONFIG_FILE}:/home/akernel/sandboxd/config.toml:ro" \
        "${IMAGE}"
}

wait_for_endpoints() {
    local control_url="$1"
    local data_url="$2"
    local retries=60
    local delay=2

    log_info "Waiting for ADX Edge and an allocatable node"
    for i in $(seq 1 ${retries}); do
        if probe_adx_capacity "${control_url}/api/environment/v1/resources" &&
           probe_adx_data_listener "${data_url}/api/environment/v1/resources"; then
            log_info "ADX control and data endpoints are ready"
            return 0
        fi

        if ! "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} inspect \
            --format '{{.State.Running}}' "${NODE_CONTAINER_NAME}" 2> /dev/null \
            | grep -q true; then
            log_error "AKernel node exited during startup"
            "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} logs "${NODE_CONTAINER_NAME}" || true
            return 1
        fi

        if [[ ${i} -eq ${retries} ]]; then
            log_error "ADX endpoints did not become ready with allocatable node capacity"
            return 1
        fi
        sleep ${delay}
    done
}

# Show status
show_status() {
    local control_url="$1"
    local data_url="$2"

    echo ""
    log_info "Container status:"
    "${DOCKER_PREFIX[@]}" ${DOCKER_CMD} ps -a \
        --filter "name=${NODE_CONTAINER_NAME}"

    echo ""
    log_info "Useful commands:"
    echo "  AKernel logs:  ${DOCKER_CMD} logs -f ${NODE_CONTAINER_NAME}"
    echo "  Enter AKernel: ${DOCKER_CMD} exec -it ${NODE_CONTAINER_NAME} bash"
    echo "  Control URL:   ${control_url}"
    echo "  Data URL:      ${data_url}"
    echo "  SDK token:     ${TOKEN_FILE}"
}

# Bootstrap credentials belong to deployment state, not certificate generation.
configure_auth() {
    python3 - "${DATA_DIR}" "${TOKEN_FILE}" <<'PYKEY'
import os
from pathlib import Path
import secrets
import sys
import tempfile

root, token = map(Path, sys.argv[1:])
key = root / "adx/secrets/admin-key"
key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
if not key.exists():
    value = token.read_text().strip() if token.is_file() else secrets.token_hex(32)
    if not 32 <= len(value.encode()) <= 512:
        raise SystemExit("deployment token must contain 32..512 bytes")
    fd, temporary = tempfile.mkstemp(prefix=".admin-key-", dir=key.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, key)
        except FileExistsError:
            pass  # Another initializer already published the deployment key.
    finally:
        os.unlink(temporary)
if not 32 <= len(key.read_text().strip().encode()) <= 512:
    raise SystemExit("deployment admin-key must contain 32..512 bytes")
os.chmod(key, 0o600)
if not token.is_symlink() or token.resolve() != key.resolve():
    link = token.with_name(".token-" + secrets.token_hex(8))
    try:
        link.symlink_to(os.path.relpath(key, token.parent))
        os.replace(link, token)
    finally:
        link.unlink(missing_ok=True)
PYKEY
}

write_sdk_env() {
    local sdk_address="${AKERNEL_ENDPOINT_HOST}"
    if [[ "${AKERNEL_CONTROL_PORT}" != 443 ]]; then
        sdk_address+=":${AKERNEL_CONTROL_PORT}"
    fi
    (
        umask 077
        mkdir -p "${DATA_DIR}"
        {
            printf 'export AKERNEL_SERVER_ADDRESS=%q\n' "${sdk_address}"
            # Private port forwarding carries credentials and must use TLS.
            printf 'export AKERNEL_GATEWAY_ADDRESS=%q\n' "https://${sdk_address}"
        } > "${DATA_DIR}/sdk.env"
        chmod 600 "${DATA_DIR}/sdk.env"
    )
}

main() {
    check_prerequisites
    cleanup_existing
    validate_host_platform
    configure_afs
    ensure_image "${IMAGE}"
    validate_image_capabilities
    prepare_data
    prepare_host_network_modules
    configure_auth
    configure_container_proxy
    configure_gpu
    configure_network
    start_node_container
    CONTROL_URL="https://${AKERNEL_ENDPOINT_HOST}:${AKERNEL_CONTROL_PORT}"
    DATA_URL="http://${AKERNEL_ENDPOINT_HOST}:${AKERNEL_DATA_PORT}"
    wait_for_endpoints "${CONTROL_URL}" "${DATA_URL}"
    show_status "${CONTROL_URL}" "${DATA_URL}"
    write_sdk_env

    log_info "AKernel started successfully in standalone mode"
    local sdk_address="${AKERNEL_ENDPOINT_HOST}"
    if [[ "${AKERNEL_CONTROL_PORT}" != 443 ]]; then
        sdk_address+=":${AKERNEL_CONTROL_PORT}"
    fi
    log_info "Set AKERNEL_SERVER_ADDRESS=${sdk_address}"
    log_info "Set AKERNEL_GATEWAY_ADDRESS=${CONTROL_URL}"
    log_info "Set AKERNEL_TOKEN=\$(cat ${TOKEN_FILE})"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
