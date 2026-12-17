"""Run a command in a fresh DinD sandbox with digest-pinned workload images."""

import argparse
import json
import logging
import math
import os
import re
import shlex
import signal
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FrameType

from akernel_sdk import (
    BackendOperationError,
    CommandExitException,
    CommandResult,
    DockerImagePreparationError,
    DockerRuntime,
    TimeoutException,
    prepare_docker_images,
)
from akernel_sdk.commands import CommandHandle
from akernel_sdk.sandbox import Sandbox
from httpx import TransportError

logger = logging.getLogger(__name__)


def parse_images(value: str) -> object:
    def unique_names(pairs: list[tuple[str, object]]) -> dict[str, object]:
        images = dict(pairs)
        if len(images) != len(pairs):
            raise argparse.ArgumentTypeError("each Docker name must be unique")
        return images

    try:
        return json.loads(value, object_pairs_hook=unique_names)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(error.msg) from error


def write_output(stdout: str, stderr: str) -> None:
    sys.stdout.write(stdout)
    sys.stderr.write(stderr)


def cancel_timed_out_command(
    handle: CommandHandle, partial: CommandResult | None
) -> None:
    stdout = partial.stdout if partial is not None else ""
    stderr = partial.stderr if partial is not None else ""
    try:
        handle.kill()
    except BackendOperationError as error:
        logger.warning("Could not cancel the timed-out command: %s", error)
    try:
        output = handle.wait(timeout=5)
        stdout = output.stdout or stdout
        stderr = output.stderr or stderr
    except BackendOperationError as error:
        logger.warning("Could not collect output from the timed-out command: %s", error)
    write_output(stdout, stderr)


def finish_wait_deadline(handle: CommandHandle, error: BackendOperationError) -> int:
    cancel_timed_out_command(handle, error.command_result)
    details = [
        f"{name}={value}"
        for name, value in (
            ("code", error.code),
            ("outcome", error.outcome),
            ("retry", error.retry),
            ("request_id", error.request_id),
            ("command_id", error.command_id),
        )
        if value is not None
    ]
    context = f" [{', '.join(details)}]" if details else ""
    print(f"Workload wait deadline reached{context}: {error}", file=sys.stderr)
    return 124


def retryable_status_read(error: BackendOperationError) -> bool:
    if error.outcome == "terminal":
        return False
    if error.retry is not None:
        return error.retry in ("after_backoff", "same_operation")
    if isinstance(error, TimeoutException):
        return True
    if type(error) is not BackendOperationError or error.code is not None:
        return False

    # The ADX client can wrap a transport error before the SDK maps it.
    cause = error.__cause__
    return isinstance(cause, TransportError) or isinstance(
        getattr(cause, "__cause__", None), TransportError
    )


def run_workload(sandbox: Sandbox, command: list[str], timeout: int) -> int:
    handle = sandbox.commands.run(shlex.join(command), background=True)
    deadline = time.monotonic() + timeout
    wait_seconds = timeout
    while True:
        try:
            result = handle.wait(timeout=wait_seconds, check=True)
        except CommandExitException as error:
            write_output(error.stdout, error.stderr)
            command_result = error.command_result
            exit_signal = (
                command_result.exit_signal if command_result is not None else None
            )
            if exit_signal is not None and exit_signal > 0:
                return 128 + exit_signal
            return error.exit_code
        except BackendOperationError as error:
            if error.code == "WAIT_TIMEOUT" and error.command_result is not None:
                return finish_wait_deadline(handle, error)

            if not retryable_status_read(error):
                raise

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.25, remaining))
                # The SDK accepts whole seconds. Round up to avoid an early timeout.
                wait_seconds = math.ceil(deadline - time.monotonic())
                if wait_seconds > 0:
                    continue
            return finish_wait_deadline(handle, error)

        write_output(result.stdout, result.stderr)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--managed-profile", help="start the profile-backed strict image Engine"
    )
    mode.add_argument(
        "--images",
        type=parse_images,
        metavar="JSON",
        help="Docker names mapped to digest-pinned registry references",
    )
    parser.add_argument(
        "--timeout", type=int, default=60, help="command timeout in seconds"
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="command after --")
    args = parser.parse_args(argv)

    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("supply the workload command after --")
    if args.timeout < 1:
        parser.error("--timeout must be positive")

    dind_image = os.environ.get("AKERNEL_DIND_IMAGE", "")
    if not args.managed_profile and not re.fullmatch(
        r"[^@\s]+@sha256:[0-9a-f]{64}", dind_image
    ):
        parser.error(
            "AKERNEL_DIND_IMAGE must be a registry image pinned by SHA-256 digest"
        )

    try:
        with TemporaryDirectory(prefix="akernel-dind-") as metadata:
            if args.managed_profile:
                runtime = DockerRuntime(
                    profile=args.managed_profile, strict_images=True
                )
                sandbox = Sandbox(**runtime.sandbox_options(runtime="runsc"))
            else:
                plan = prepare_docker_images(
                    args.images,
                    output_dir=metadata,
                    bridge_binary=Path("/usr/local/bin/akernel-image-bridge"),
                )
                runtime = DockerRuntime(images=plan)
                sandbox = Sandbox(
                    image=dind_image,
                    storage_mb=4096,
                    **runtime.sandbox_options(runtime="runsc"),
                )
            cleanup_failed = False
            try:
                runtime.start(sandbox)
                status = run_workload(sandbox, command, args.timeout)
            finally:
                try:
                    sandbox.kill()
                except Exception as error:
                    cleanup_failed = True
                    logger.warning(
                        "Sandbox cleanup failed for %s: %s", sandbox.id, error
                    )
            return 1 if cleanup_failed and status == 0 else status
    except (DockerImagePreparationError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


def terminate(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
