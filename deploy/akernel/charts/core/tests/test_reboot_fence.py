"""A closed reboot fence must outlive the worker Pod that closed it."""
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]
FENCE_DIR = "/var/lib/akernel/reboot"
DROP_IN = "/etc/systemd/system/sandboxd.service.d/reboot-fence.conf"


def render(ephemeral, **node):
    values = {"adx": {"tls": {"existingSecret": "test-tls"}},
              "node": {"homeDisk": {"useEphemeralPVC": ephemeral}, **node}}
    result = subprocess.run(["helm", "template", "test", str(CHART), "-f", "-"],
                            input=yaml.safe_dump(values), text=True, capture_output=True, check=True)
    objects = {obj["metadata"]["name"]: obj for obj in yaml.safe_load_all(result.stdout) if obj}
    pod = objects["akernel-node"]["spec"]["template"]["spec"]
    worker = next(c for c in pod["containers"] if c["name"] == "akernel-node")
    return (objects["akernel-node-config"]["data"],
            {m["mountPath"]: m for m in worker["volumeMounts"]},
            {v["name"]: v for v in pod["volumes"]})


class RebootFenceTest(unittest.TestCase):
    def test_host_backed_home_keeps_existing_fence(self):
        config, mounts, volumes = render(False, hostDiskPath="/srv/akernel")
        self.assertNotIn("reboot-fence.conf", config)
        self.assertNotIn(DROP_IN, mounts)
        self.assertNotIn(FENCE_DIR, mounts)
        self.assertEqual(volumes[mounts["/home/akernel"]["name"]]["hostPath"]["path"], "/srv/akernel")

    def test_ephemeral_home_replacement_reuses_node_fence_directory(self):
        config, mounts, volumes = render(True)
        self.assertIn("ephemeral", volumes[mounts["/home/akernel"]["name"]])
        self.assertEqual(mounts[DROP_IN], {"mountPath": DROP_IN, "name": "akernel-node-config",
                                           "subPath": "reboot-fence.conf", "readOnly": True})
        self.assertEqual(config["reboot-fence.conf"].splitlines(), [
            "[Service]", f"Environment=AKERNEL_REBOOT_FENCE_PATH={FENCE_DIR}/.reboot-fence"])
        # Both a restarted service and a new Pod need the same writable directory
        # for atomic fence updates, independent of the home claim and Pod UID.
        self.assertEqual(mounts[FENCE_DIR], {"name": "reboot-fence", "mountPath": FENCE_DIR})
        self.assertEqual(volumes["reboot-fence"]["hostPath"],
                         {"path": FENCE_DIR, "type": "DirectoryOrCreate"})

    def test_sandbox_host_path_roots_cannot_expose_fence(self):
        with self.assertRaises(subprocess.CalledProcessError) as err:
            render(True, hostPathRoots=[{"path": "/var/lib/akernel", "source": "/dev/disk", "fsType": "xfs"}])
        self.assertIn(f"overlaps {FENCE_DIR}", err.exception.stderr)


if __name__ == "__main__":
    unittest.main()
