# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Build sandboxd with Ray Start result reporting, leaving the checkout intact."""

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def instrument_start(source):
    # Each marker is inside a branch that immediately returns the error.
    # Fail closed when the pinned daemon's preparation sequence changes.
    reserve = "sandboxID, err := h.sandboxManager.ReserveID(startReq.SandboxID)"
    prepare = "if fsResult.err != nil || resourceResult.err != nil {"
    metadata = "if resolveErr != nil {"
    launch = "if err := h.startSandboxRuntime(ctx, startReq.Runtime, runtimeConfig); err != nil {"
    hooks = (reserve, prepare, metadata, launch)
    if any(source.count(hook) != 1 for hook in hooks) or not (
        source.index(reserve)
        < source.index(prepare)
        < source.index(metadata)
        < source.index(launch)
    ):
        raise SystemExit("Review sandboxd Start preparation for this revision")
    return source.replace(prepare, prepare + "\n\t\trayPreparationFailed(ctx)").replace(
        metadata,
        "resolveErr = rayImageProcessError(ctx, resolvedImageProcess, resolveErr)\n\t\t"
        + metadata
        + "\n\t\t\trayPreparationFailed(ctx)",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--arch", choices=("arm64", "amd64"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve()
    cmd = source / "cmd/sandboxd"
    server = source / "internal/server"
    service_file = server / "server.go"
    main_file = cmd / "main.go"
    original = main_file.read_text()
    hook = "grpc.UnaryInterceptor(trace.InjectTraceInterceptor)"
    if original.count(hook) != 1 or (server / "ray_start_result.go").exists():
        raise SystemExit(
            "Review the sandboxd interceptor registration for this revision"
        )
    with tempfile.TemporaryDirectory() as tmp:
        # Only the dedicated Ray binary gets this interceptor. Preserve the
        # original entrypoint, tracing, server lifecycle and generated API.
        service = Path(tmp) / "server.go"
        service.write_text(instrument_start(service_file.read_text()))
        entry = Path(tmp) / "main.go"
        entry.write_text(
            original.replace(
                hook,
                "grpc.ChainUnaryInterceptor(trace.InjectTraceInterceptor, server.RayStartResults())",
            )
        )
        overlay = Path(tmp) / "overlay.json"
        overlay.write_text(
            json.dumps(
                {
                    "Replace": {
                        str(main_file): str(entry),
                        str(service_file): str(service),
                        str(server / "ray_start_result.go"): str(
                            HERE / "start_result.go"
                        ),
                    }
                }
            )
        )
        subprocess.run(
            [
                "go",
                "build",
                "-trimpath",
                "-buildvcs=false",
                "-overlay",
                str(overlay),
                "-o",
                str(args.output.resolve()),
                "./cmd/sandboxd",
            ],
            cwd=source,
            env=dict(
                os.environ,
                GOOS="linux",
                GOARCH=args.arch,
                CGO_ENABLED="0",
                GOWORK="off",
            ),
            check=True,
        )


if __name__ == "__main__":
    main()
