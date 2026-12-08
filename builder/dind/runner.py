"""Run a command in a fresh DinD sandbox with digest-pinned workload images."""

import argparse
import json
import os
import re
import shlex
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FrameType

from akernel_sdk import (
    DockerImagePreparationError,
    DockerRuntime,
    prepare_docker_images,
)
from akernel_sdk.sandbox import Sandbox


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--images",
        required=True,
        type=json.loads,
        metavar="JSON",
        help="Docker names mapped to digest-pinned registry references",
    )
    parser.add_argument(
        "--timeout", type=int, default=60, help="command timeout in seconds"
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="command after --")
    args = parser.parse_args()

    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("supply the workload command after --")
    if args.timeout < 1:
        parser.error("--timeout must be positive")

    dind_image = os.environ.get("AKERNEL_DIND_IMAGE", "")
    if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", dind_image):
        parser.error(
            "AKERNEL_DIND_IMAGE must be a registry image pinned by SHA-256 digest"
        )

    try:
        with TemporaryDirectory(prefix="akernel-dind-") as metadata:
            plan = prepare_docker_images(
                args.images,
                output_dir=metadata,
                bridge_binary=Path("/usr/local/bin/akernel-image-bridge"),
            )
            runtime = DockerRuntime(images=plan)
            with Sandbox(
                image=dind_image,
                storage_mb=4096,
                **runtime.sandbox_options(runtime="runsc"),
            ) as sandbox:
                runtime.start(sandbox)
                result = sandbox.commands.run(shlex.join(command), timeout=args.timeout)
                sys.stdout.write(result.stdout)
                sys.stderr.write(result.stderr)
                exit_code = result.exit_code
                if exit_code is None:
                    parser.exit(1, f"{parser.prog}: workload exit status is unknown\n")
                return exit_code
    except (DockerImagePreparationError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


def terminate(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
