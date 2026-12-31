#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Exercise a cold writer using two RW mounts of one disposable JuiceFS volume."""

import argparse
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path


def check(creator: Path, writer: Path) -> None:
    with tempfile.TemporaryDirectory(dir=creator) as work:
        origin = Path(work)
        cold = writer / origin.name
        (origin / "probe").write_bytes(b"lookup")
        paths = []
        for i in range(4):
            file = origin / f"file-{i}"
            file.touch()
            parent = origin / f"parent-{i}"
            parent.mkdir()
            os.link(file, parent / "link")
            paths.append(cold / file.name)

        # Warm only the top-level names. The hard-link parents must stay cold.
        for path in paths:
            if path.stat().st_nlink != 2:
                raise RuntimeError(f"missing hard link for {path}")
        start = threading.Barrier(len(paths) + 1)

        def extend(path: Path) -> None:
            start.wait(timeout=10)
            os.truncate(path, 8192)

        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            writes = [pool.submit(extend, path) for path in paths]
            start.wait(timeout=10)
            # Give a saturated pool time to fill before an unrelated lookup.
            wait(writes, timeout=0.1)
            if (cold / "probe").stat().st_size != 6:
                raise RuntimeError("independent metadata lookup failed")
            for future in writes:
                future.result()
        for path in paths:
            if path.stat().st_size != 8192:
                raise RuntimeError(f"truncate failed for {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("creator", type=Path)
    parser.add_argument("writer", type=Path)
    args = parser.parse_args()
    check(args.creator, args.writer)
