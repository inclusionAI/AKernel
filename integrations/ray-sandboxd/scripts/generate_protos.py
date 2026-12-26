# /// script
# requires-python = ">=3.10"
# dependencies = ["grpcio-tools==1.62.3"]
# ///
"""Generate the Python bindings from the sandboxd gitlink in AKernel's index."""

import argparse
import subprocess
import tempfile
from pathlib import Path

from grpc_tools import protoc

PROJECT = Path(__file__).resolve().parents[1]
REPO = PROJECT.parents[1]
PACKAGE = Path("akernel_ray_backend/generated")
PROTO = "api/runtime/v1/sandbox-api.proto"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail on stale bindings")
    args = parser.parse_args()
    pin = subprocess.check_output(
        ["git", "rev-parse", ":src/sandboxd"], cwd=REPO, text=True
    ).strip()
    source = subprocess.check_output(
        ["git", "show", f"{pin}:{PROTO}"], cwd=REPO / "src/sandboxd"
    )
    with tempfile.TemporaryDirectory() as tmp:
        # The virtual include path gives both generated modules package-qualified
        # imports without editing the generated code or the upstream schema.
        path = Path(tmp) / Path(PROTO).name
        path.write_bytes(source)
        result = protoc.main(
            [
                "protoc",
                f"-I{PACKAGE.as_posix()}={tmp}",
                f"--python_out={tmp}",
                f"--grpc_python_out={tmp}",
                str(path),
            ]
        )
        if result:
            raise SystemExit(result)
        for name in ("sandbox_api_pb2.py", "sandbox_api_pb2_grpc.py"):
            generated = (Path(tmp) / PACKAGE / name).read_bytes()
            target = PROJECT / PACKAGE / name
            if args.check:
                if not target.is_file() or target.read_bytes() != generated:
                    raise SystemExit(f"{name} is out of date for sandboxd {pin}")
            else:
                target.write_bytes(generated)
    print(
        f"Verified sandboxd {pin}" if args.check else f"Generated from sandboxd {pin}"
    )


if __name__ == "__main__":
    main()
