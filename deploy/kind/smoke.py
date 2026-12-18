# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Exercise the local kind deployment through the public SDK."""

import logging
import os
from pathlib import Path
import re
import sys


def diagnostic(error: BaseException) -> str:
    # Transport errors may include an authenticated WebSocket URL or headers.
    message = " ".join(str(error).split())
    token = os.environ.get("AKERNEL_TOKEN", "").strip()
    if token:
        message = message.replace(token, "[redacted]")
    if re.search(
        r"(?i)://|authorization|x-auth|(?:api|admin)[-_ ]?key|bearer|password|token\s*[=:]|eyJ[\w-]+\.",
        message,
    ):
        return type(error).__name__
    return f"{type(error).__name__}: {message[:1000]}"


def safe_id(sandbox_id: object) -> str:
    token = os.environ.get("AKERNEL_TOKEN", "").strip()
    if not isinstance(sandbox_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", sandbox_id):
        return "[redacted]"
    if token and token in sandbox_id:
        return "[redacted]"
    return sandbox_id


def configure(data: Path) -> None:
    # Load the private profile here, after uv has resolved the SDK dependencies.
    if not re.fullmatch(r"127\.0\.0\.1:[0-9]+", os.environ.get("AKERNEL_SERVER_ADDRESS", "")):
        raise ValueError("expected a local kind API endpoint")
    token = (data / "token").read_text().strip()
    cert = data / "public.pem"
    if not token or "\n" in token or "\r" in token or not cert.is_file():
        raise ValueError("invalid kind credentials")
    os.environ.update(AKERNEL_TOKEN=token, AKERNEL_VERIFY_TLS="1", SSL_CERT_FILE=str(cert))


def main(data: Path) -> int:
    logging.disable(sys.maxsize)
    sandbox = None
    failed = False
    stage = "load credentials"
    try:
        configure(data)
        stage = "import SDK"
        from akernel_sdk import Sandbox

        stage = "create sandbox"
        sandbox = Sandbox(cpu=1000, memory=1024)
        stage = "run command"
        result = sandbox.commands.run("printf kind-ok")
        if result.exit_code != 0 or result.stdout != "kind-ok":
            raise RuntimeError(f"unexpected command result (exit {result.exit_code})")

        stage = "write file"
        sandbox.files.write("/tmp/kind-test.txt", "file-round-trip")
        stage = "read file"
        if sandbox.files.read("/tmp/kind-test.txt") != "file-round-trip":
            raise RuntimeError("file contents differ")
    except Exception as error:
        print(f"kind SDK test failed during {stage}: {diagnostic(error)}", file=sys.stderr)
        failed = True
        # ADX can report failed rollback before the constructor returns a handle.
        for cleanup in getattr(error, "cleanup_errors", ()):
            identity = safe_id(getattr(error, "environment_id", None))
            print(f"kind SDK rollback failed for sandbox {identity}: {diagnostic(cleanup)}", file=sys.stderr)
    finally:
        # Context exit only logs cleanup errors if the workload also failed.
        if sandbox is not None:
            try:
                sandbox.kill()
            except Exception as error:
                print(
                    f"kind SDK test failed during delete sandbox {safe_id(sandbox.id)}: "
                    f"{diagnostic(error)}",
                    file=sys.stderr,
                )
                failed = True

    if failed:
        return 1

    print("kind SDK test passed (create, command, file round trip, delete)")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: smoke.py DATA_DIR")
    sys.exit(main(Path(sys.argv[1])))
