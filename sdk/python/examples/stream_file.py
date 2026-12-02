"""Hash a completed remote artifact without downloading it to local disk."""

import argparse
import hashlib
import logging

from akernel_sdk import Sandbox


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sandbox_id")
    parser.add_argument("path")
    parser.add_argument("--timeout", type=float, default=1800)
    args = parser.parse_args()
    sandbox = Sandbox.connect(args.sandbox_id)
    digest = hashlib.sha256()
    received = 0
    try:
        with sandbox.files.stream_file(args.path, timeout=args.timeout) as chunks:
            for chunk in chunks:
                digest.update(chunk)
                received += len(chunk)
            if not chunks.completed:
                raise RuntimeError("file stream was cancelled before completion")
    finally:
        sandbox.close()
    logging.info("sha256=%s bytes=%d path=%s", digest.hexdigest(), received, args.path)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
