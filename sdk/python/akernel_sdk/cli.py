# Copyright (c) 2026 Ant Group Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""AKernel SDK CLI — ak command for managing sandbox instances."""

import argparse
import json
import os
import ssl
import sys
import threading
from collections.abc import Sequence
from typing import cast
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from ._addresses import Endpoint, api_endpoint_from_env
from ._backends.registry import RAY, selected_backend
from ._resource_api import (
    ResourceAPIError,
    parse_resource_nodes,
    query_resource_view,
)
from ._tls import create_ssl_context as _create_ssl_context
from ._tls import verification_from_env
from .pty import Pty, PtyError

DEFAULT_COMMAND = "/bin/bash"


def _get_auth_token() -> str:
    """Return the configured token or exit with a user-facing error."""

    token = os.environ.get("AKERNEL_TOKEN", "").strip()
    if not token:
        print("Error: AKERNEL_TOKEN is not set", file=sys.stderr)
        sys.exit(1)
    return token


def _get_endpoint(configure) -> Endpoint:
    try:
        return configure()
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)


def _make_get_request(url: str, token: str, ssl_context: ssl.SSLContext) -> dict:
    req = request.Request(url, method="GET", headers={"X-AUTH": token})
    try:
        with request.urlopen(req, context=ssl_context) as response:
            return {"status": response.status, "body": response.read().decode("utf-8")}
    except HTTPError as e:
        return {"status": e.code, "body": e.read().decode("utf-8")}
    except URLError as e:
        print(f"Error: failed to send request: {e}", file=sys.stderr)
        sys.exit(1)


def _make_delete_request(
    url: str,
    token: str,
    ssl_context: ssl.SSLContext,
) -> dict:
    """Delete a sandbox through the public API and return status and body."""

    req = request.Request(
        url,
        method="DELETE",
        headers={"X-Auth": token},
    )
    try:
        with request.urlopen(req, context=ssl_context) as response:
            return {
                "status": response.status,
                "body": response.read().decode("utf-8"),
            }
    except HTTPError as error:
        return {
            "status": error.code,
            "body": error.read().decode("utf-8"),
        }
    except URLError as error:
        raise RuntimeError(f"failed to send request: {error}") from error


def _fmt_cpu(millicores: float) -> str:
    """Format CPU value: use cores for >=1 core, millicores otherwise."""
    if millicores == 0:
        return "0"
    cores = millicores / 1000.0
    if cores >= 1.0:
        return f"{cores:.1f}"
    return f"{millicores:.0f}m"


def _fmt_mem(mb: float) -> str:
    """Format memory value in GB."""
    return f"{mb / 1024:.1f}G"


def _fmt_resource_count(value: float) -> str:
    return str(int(value)) if value.is_integer() else f"{value:g}"


def _fmt_xpu(capacity: dict[str, float], allocatable: dict[str, float]) -> str:
    values = []
    for name, total in sorted(capacity.items()):
        fields = name.split("/", 1)
        if len(fields) != 2 or fields[0].upper() not in {"GPU", "NPU", "TPU"}:
            continue
        available = allocatable.get(name, 0.0)
        values.append(
            f"{fields[0].lower()}/{fields[1]} "
            f"{_fmt_resource_count(available)}/{_fmt_resource_count(total)}"
        )
    return ", ".join(values) or "-"


_NODE_STATUS_NAMES = {
    0: "OK",
    1: "EVICTING",
    2: "RECOVERING",
    3: "TO_BE_DELETED",
}


def _fmt_node_status(value: object) -> str:
    """Render YuanRong resource-unit states without hiding unavailable nodes."""

    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return _NODE_STATUS_NAMES.get(value, str(value))
    if isinstance(value, str):
        text = value.strip()
        normalized = text.upper().replace("-", "_")
        if normalized == "NORMAL":
            return "OK"
        if normalized in _NODE_STATUS_NAMES.values():
            return normalized
        return text or "-"
    return "-" if value is None else str(value)


def handle_resources(debug: bool = False):
    """Query cluster resource information and display in table format."""
    try:
        data = query_resource_view()
    except (ResourceAPIError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        if isinstance(error, ResourceAPIError) and error.body:
            print(f"Response: {error.body}", file=sys.stderr)
        sys.exit(1)

    if debug:
        print("=== Raw JSON Response ===")
        print(json.dumps(data, indent=2, ensure_ascii=False))
        print()

    nodes = parse_resource_nodes(data) if isinstance(data, dict) else []
    if not nodes:
        print("No resource data in response.")
        return

    # ── Summary accumulators ──
    total_cpu_total = 0.0
    total_cpu_used = 0.0
    total_mem_total = 0.0
    total_mem_used = 0.0
    total_disk_total = 0.0
    total_disk_allocated = 0.0
    disk_nodes = 0

    # ── Build per-node rows ──
    headers = [
        "ID",
        "STATUS",
        "CPU",
        "CPU USED",
        "CPU%",
        "MEM",
        "MEM USED",
        "MEM%",
        "DISK",
        "DISK ALLOC",
        "DISK%",
        "XPU",
        "HOST IP",
    ]
    rows = []
    for node in nodes:
        nid = node.id or "-"
        # Protobuf JSON omits the default enum value. YuanRong defines
        # NORMAL as zero, so an absent status is a normal node rather than an
        # unknown state.
        st = _fmt_node_status(node.status)

        capacity = node.capacity
        allocatable = node.allocatable
        labels = node.labels

        cpu_total = capacity.get("CPU", 0)  # millicores
        cpu_al = allocatable.get("CPU", 0)  # millicores
        cpu_used = cpu_total - cpu_al  # millicores

        # Skip nodes with less than 1 core capacity
        if cpu_total < 1000:
            continue

        mem_total = capacity.get("Memory", 0)
        mem_al = allocatable.get("Memory", 0)
        mem_used = mem_total - mem_al
        disk_cells = ["-"] * 3
        if "Disk" in capacity and "Disk" in allocatable:
            disk_total = capacity["Disk"]
            disk_available = allocatable["Disk"]
            disk_allocated = disk_total - disk_available
            disk_usage = 100 * disk_allocated / disk_total if disk_total > 0 else 0
            disk_cells = [
                _fmt_mem(disk_total),
                _fmt_mem(disk_allocated),
                f"{disk_usage:.1f}%",
            ]
            total_disk_total += disk_total
            total_disk_allocated += disk_allocated
            disk_nodes += 1
        host_ips = labels.get("HOST_IP", ["-"])
        host_ip = host_ips[0] if host_ips else "-"

        total_cpu_total += cpu_total / 1000.0
        total_cpu_used += cpu_used / 1000.0
        total_mem_total += mem_total
        total_mem_used += mem_used

        cpu_usage = (cpu_used / cpu_total) * 100 if cpu_total > 0 else 0
        mem_usage = (mem_used / mem_total) * 100 if mem_total > 0 else 0

        rows.append(
            [
                nid,
                st,
                _fmt_cpu(cpu_total),
                _fmt_cpu(cpu_used),
                f"{cpu_usage:.1f}%",
                _fmt_mem(mem_total),
                _fmt_mem(mem_used),
                f"{mem_usage:.1f}%",
                *disk_cells,
                _fmt_xpu(capacity, allocatable),
                host_ip,
            ]
        )

    # Calculate column widths
    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], len(cell))

    def fmt_row(cells):
        return "  ".join(c.rjust(col_widths[i]) for i, c in enumerate(cells))

    # ── Summary ──
    cluster_cpu_usage = (
        (total_cpu_used / total_cpu_total) * 100 if total_cpu_total > 0 else 0
    )
    cluster_mem_usage = (
        (total_mem_used / total_mem_total) * 100 if total_mem_total > 0 else 0
    )

    print("=== Cluster Resource Summary ===")
    print(f"  Nodes:       {len(rows)}")
    print(f"  CPU  total:  {total_cpu_total:.1f} cores")
    print(f"  CPU  used:   {total_cpu_used:.1f} cores ({cluster_cpu_usage:.1f}%)")
    print(f"  MEM  total:  {_fmt_mem(total_mem_total)}")
    print(f"  MEM  used:   {_fmt_mem(total_mem_used)} ({cluster_mem_usage:.1f}%)")
    if disk_nodes:
        disk_usage = (
            100 * total_disk_allocated / total_disk_total if total_disk_total > 0 else 0
        )
        print(f"  DISK total:  {_fmt_mem(total_disk_total)}")
        print(f"  DISK alloc:  {_fmt_mem(total_disk_allocated)} ({disk_usage:.1f}%)")
        if disk_nodes != len(rows):
            print(f"  Disk data:   {disk_nodes}/{len(rows)} nodes")
    else:
        print("  DISK total:  -")
        print("  DISK alloc:  -")
    print()

    # ── Per-node table ──
    # Print header (left-aligned) and separator
    print("  ".join(h.ljust(col_widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in col_widths))
    for row in rows:
        print(fmt_row(row))


def handle_list(quiet: bool = False):
    """List visible running instances from the API Server directory.

    When *quiet* is set, print only instance IDs (one per line) so the output
    pipes cleanly into ``xargs ak delete``.
    """
    endpoint = _get_endpoint(api_endpoint_from_env)
    token = _get_auth_token()
    ssl_context = _create_ssl_context()

    list_url = f"{endpoint.base_url()}/api/instances?pageSize=1000"
    instances: list[dict] = []
    seen_tokens: set[str] = set()
    while True:
        result = _make_get_request(list_url, token, ssl_context)
        if result["status"] != 200:
            print(f"Error: server returned status {result['status']}", file=sys.stderr)
            print(f"Response: {result['body']}", file=sys.stderr)
            sys.exit(1)

        try:
            payload = json.loads(result["body"])
        except json.JSONDecodeError as error:
            print(f"Error: failed to parse response: {error}", file=sys.stderr)
            sys.exit(1)
        page_value: object
        if isinstance(payload, list):
            page_value, next_page_token = payload, ""
        elif isinstance(payload, dict):
            page_value = payload.get("items")
            next_page_token = payload.get("nextPageToken", "")
        else:
            page_value, next_page_token = None, ""
        if not isinstance(page_value, list) or not all(
            isinstance(instance, dict) for instance in page_value
        ):
            print("Error: invalid instance list response", file=sys.stderr)
            sys.exit(1)
        page = cast(list[dict], page_value)
        if not isinstance(next_page_token, str):
            print("Error: invalid instance page token", file=sys.stderr)
            sys.exit(1)
        instances.extend(page)
        if not next_page_token:
            break
        if next_page_token in seen_tokens:
            print("Error: repeated instance page token", file=sys.stderr)
            sys.exit(1)
        seen_tokens.add(next_page_token)
        list_url = (
            f"{endpoint.base_url()}/api/instances?pageSize=1000"
            f"&pageToken={quote(next_page_token, safe='')}"
        )

    running = [inst for inst in instances if inst.get("status") == "running"]

    if quiet:
        for inst in running:
            inst_id = inst.get("id", "")
            if inst_id:
                print(inst_id)
        return

    if not running:
        print("No running instances found.")
        return

    # Print header
    id_width = max(len(inst.get("id", "")) for inst in running)
    id_width = max(id_width, 2)

    tenant_width = max(
        len("TENANT"), max(len(inst.get("tenant_id") or "-") for inst in running)
    )
    print(f"{'ID':<{id_width}}  {'TENANT':<{tenant_width}}  STATUS")
    print(f"{'-' * id_width}  {'-' * tenant_width}  ------")
    for inst in running:
        inst_id = inst.get("id", "unknown")
        tenant = inst.get("tenant_id") or "-"
        status = inst.get("status", "unknown")
        print(f"{inst_id:<{id_width}}  {tenant:<{tenant_width}}  {status}")


def handle_delete(instance_ids: list[str]) -> None:
    """Terminate sandbox instances through the public Sandbox API."""

    endpoint = _get_endpoint(api_endpoint_from_env)
    token = _get_auth_token()
    ssl_context = _create_ssl_context()
    failed = []
    for instance_id in instance_ids:
        try:
            result = _make_delete_request(
                f"{endpoint.base_url()}/api/environment/v1/environments/"
                f"{quote(instance_id, safe='')}",
                token,
                ssl_context,
            )
            if result["status"] not in (200, 202, 204, 404):
                raise RuntimeError(
                    f"server returned status {result['status']}: {result['body']}"
                )
            print(f"deleted: {instance_id}")
        except Exception as error:
            print(f"failed to delete {instance_id}: {error}", file=sys.stderr)
            failed.append(instance_id)

    if failed:
        sys.exit(1)


class _RawTerminal:
    """Context manager for raw terminal mode."""

    def __init__(self, fd):
        import termios

        self.fd = fd
        self.old = termios.tcgetattr(fd)

    def __enter__(self):
        import tty

        tty.setraw(self.fd)
        return self

    def __exit__(self, *exc):
        import termios

        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)


def _terminal_size() -> tuple[int, int]:
    import shutil

    try:
        terminal_size = shutil.get_terminal_size()
        return terminal_size.lines, terminal_size.columns
    except Exception:
        return 24, 80


def _write_terminal_data(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def handle_exec(instance_id: str, command: str | Sequence[str]) -> int:
    """Attach the local terminal to an interactive sandbox process."""

    import contextlib
    import select
    import signal

    rows, cols = _terminal_size()
    resize_pending = threading.Event()
    previous_sigwinch = None

    print(f"Connecting to {instance_id}...", file=sys.stderr)
    print("Press Ctrl+] to disconnect", file=sys.stderr)

    try:
        session = Pty(instance_id).create(
            command,
            rows=rows,
            cols=cols,
            on_data=_write_terminal_data,
        )

        def request_resize(_signum, _frame):
            resize_pending.set()

        previous_sigwinch = signal.signal(signal.SIGWINCH, request_resize)
        stdin_fd = sys.stdin.fileno()
        terminal_context = (
            _RawTerminal(stdin_fd) if sys.stdin.isatty() else contextlib.nullcontext()
        )

        with session, terminal_context:
            while not session.done:
                if resize_pending.is_set():
                    resize_pending.clear()
                    new_rows, new_cols = _terminal_size()
                    session.resize(rows=new_rows, cols=new_cols)

                ready, _, _ = select.select([stdin_fd], [], [], 0.1)
                if not ready:
                    continue
                data = os.read(stdin_fd, 4096)
                if not data:
                    session.close_stdin()
                    return session.wait()
                if b"\x1d" in data:
                    print(
                        "\n[Escape sequence detected, disconnecting...]",
                        file=sys.stderr,
                    )
                    session.close()
                    return 0
                session.send_stdin(data)
            return session.wait()
    except KeyboardInterrupt:
        print("\nDisconnected", file=sys.stderr)
        return 130
    except (PtyError, TimeoutError, OSError) as error:
        print(f"\nConnection error: {error}", file=sys.stderr)
        return 1
    finally:
        if previous_sigwinch is not None:
            signal.signal(signal.SIGWINCH, previous_sigwinch)


def main():
    parser = argparse.ArgumentParser(prog="ak", description="AKernel SDK CLI")
    parser.add_argument(
        "--verify-tls",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="verify HTTPS/WSS certificates (env: AKERNEL_VERIFY_TLS; default: off)",
    )
    parser.add_argument(
        "--ca-file",
        help="trusted PEM CA/certificate bundle; enables TLS verification",
    )
    sub = parser.add_subparsers(dest="command")

    resources_parser = sub.add_parser(
        "resources", help="Query cluster resource information"
    )
    resources_parser.add_argument(
        "--debug",
        action="store_true",
        help="Print raw JSON response for debugging",
    )

    list_parser = sub.add_parser("list", help="List all running instances")
    list_parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Print only instance IDs (suitable for `ak list -q | xargs ak delete`)",
    )

    exec_parser = sub.add_parser("exec", help="Execute command in a sandbox instance")
    exec_parser.add_argument("instance_id", help="Instance ID")
    exec_parser.add_argument(
        "cmdline",
        nargs="*",
        default=None,
        help="Command to execute (default: /bin/bash)",
    )

    delete_parser = sub.add_parser(
        "delete", help="Terminate one or more sandbox instances"
    )
    delete_parser.add_argument(
        "instance_ids",
        nargs="+",
        help="Instance IDs to delete (one or more)",
    )

    images = sub.add_parser("image", help="Manage tenant-owned build images")
    image_commands = images.add_subparsers(dest="image_command", required=True)
    release = image_commands.add_parser(
        "release", help="Request early expiry of a managed build"
    )
    release.add_argument("reference", help="Immutable repository@sha256 reference")

    args = parser.parse_args()

    if args.ca_file:
        if args.verify_tls is False:
            parser.error("--ca-file cannot be combined with --no-verify-tls")
        os.environ["SSL_CERT_FILE"] = args.ca_file
        os.environ["AKERNEL_VERIFY_TLS"] = "1"
    elif args.verify_tls is not None:
        os.environ["AKERNEL_VERIFY_TLS"] = "1" if args.verify_tls else "0"
    try:
        verification_from_env()
    except ValueError as error:
        parser.error(str(error))

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    if selected_backend() == RAY:
        parser.error("the ak CLI requires the ADX backend")

    if args.command == "resources":
        handle_resources(debug=args.debug)
    elif args.command == "list":
        handle_list(quiet=args.quiet)
    elif args.command == "exec":
        cmd = args.cmdline if args.cmdline else [DEFAULT_COMMAND]
        sys.exit(handle_exec(args.instance_id, cmd))
    elif args.command == "image":
        from . import release_image
        from ._backends.errors import BackendOperationError

        try:
            release_image(args.reference)
        except (BackendOperationError, ValueError, OSError) as error:
            parser.exit(1, f"ak image release: {error}\n")
        print("Image expiry requested.")
    elif args.command == "delete":
        handle_delete(args.instance_ids)


if __name__ == "__main__":
    main()
