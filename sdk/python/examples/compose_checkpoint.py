"""Run a Compose service process, snapshot it, and attach the original process.

Requires an owned endpoint with native DinD enabled for your tenant.
Example: python sdk/python/examples/compose_checkpoint.py ./project \
    --file ./project/compose.yaml \
    --image registry.example/team/dind@sha256:... --service worker \
    --command 'exec ./worker'
"""

import argparse
import tempfile
from pathlib import Path

from akernel_sdk import ComposeProject, Sandbox


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--file", action="append", required=True, type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--service", required=True)
    parser.add_argument("--command", required=True)
    args = parser.parse_args()
    extra = {"dind": True, "dockerStorageMB": 8192}
    snapshot = None
    with tempfile.TemporaryDirectory(prefix="akernel-compose-example-") as output:
        project = ComposeProject.prepare(
            args.directory,
            args.file,
            output_dir=Path(output),
        )
        try:
            with Sandbox.create(
                image=args.image,
                cpu=4000,
                memory=8192,
                storage_mb=30720,
                failover=False,
                runtime="runsc",
                extra_config=extra,
            ) as source:
                project.start_runtime(source)
                project.build()
                project.pull()
                project.up()
                process = project.service(args.service).start_command(args.command)
                # Sandboxd/runsc captures all processes without guest signals.
                snapshot = source.create_snapshot(timeout=300)
                project_state, command_id = project.descriptor, process.command_id
            # Context exit acknowledges deletion before the clone continues.
            with Sandbox.from_snapshot(
                snapshot, failover=False, extra_config=extra
            ) as restored:
                project = ComposeProject.attach(restored, project_state)
                original = restored.commands.connect(command_id)
                print("Restored original command", original.command_id)
                print("Exit code:", original.wait(timeout=300))
        finally:
            if snapshot is not None:
                Sandbox.delete_snapshot(snapshot)


if __name__ == "__main__":
    main()
