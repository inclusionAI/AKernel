import json
import os
import shlex
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path


class ManagedDockerClientTest(unittest.TestCase):
    def test_selects_only_simple_builds_on_the_managed_socket(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            socket.socket(socket.AF_UNIX) as sock,
        ):
            directory = Path(temp)
            public = directory / "docker.sock"
            sock.bind(str(public))
            marker = directory / "ready"
            marker.write_text(str(public) + "\n")
            docker = directory / "docker"
            docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "if sys.argv[-4:-2] == ['context', 'inspect']:\n"
                "    print(os.environ['ENDPOINT'])\n"
                "    with open(os.environ['PROBE'], 'w') as f: json.dump(sys.argv[1:-4], f)\n"
                "else: print(json.dumps([sys.argv[1:], os.getenv('DOCKER_BUILDKIT')]))\n"
            )
            docker.chmod(0o755)
            wrapper = directory / "wrapper"
            source = Path(__file__).with_name("docker-client.sh").read_text()
            wrapper.write_text(
                source.replace(
                    "/usr/local/libexec/akernel/docker", shlex.quote(str(docker))
                ).replace("/run/akernel-managed-engine.ready", shlex.quote(str(marker)))
            )
            endpoint = "unix://" + str(public)
            probe = directory / "probe"
            for prefix, command, server, mode, inspected in [
                (["--config", "a b"], ["build", "-q", "."], endpoint, "0", True),
                (
                    ["--host", endpoint, "-D"],
                    ["image", "build", "."],
                    endpoint,
                    "0",
                    True,
                ),
                (
                    ["-H" + endpoint, "--log-level=info"],
                    ["builder", "build", "."],
                    endpoint,
                    "0",
                    True,
                ),
                (
                    ["--context", "remote"],
                    ["build", "."],
                    "tcp://example:2376",
                    "1",
                    True,
                ),
                (
                    ["--config=a b"],
                    ["buildx", "build", "--load", "."],
                    endpoint,
                    "1",
                    False,
                ),
                ([], ["pull", "busybox"], endpoint, "1", False),
                (
                    [],
                    ["image", "build", "."],
                    "unix://" + str(directory / "other"),
                    "1",
                    True,
                ),
                ([], ["build", "."], None, "1", False),
            ]:
                with self.subTest(args=prefix + command, server=server):
                    probe.unlink(missing_ok=True)
                    if server is None:
                        marker.unlink()
                    env = dict(
                        os.environ,
                        DOCKER_BUILDKIT="1",
                        ENDPOINT=server or "",
                        PROBE=str(probe),
                    )
                    out = subprocess.check_output(
                        ["bash", wrapper, *prefix, *command], env=env
                    )
                    self.assertEqual(json.loads(out), [prefix + command, mode])
                    self.assertEqual(probe.exists(), inspected)
                    if inspected:
                        self.assertEqual(json.loads(probe.read_bytes()), prefix)
