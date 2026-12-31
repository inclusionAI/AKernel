"""Check the handoff from hosted resolution to a manually provisioned L1."""

import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/pvm-e2e.yml").read_text())
SHA = "a" * 40
DIGEST = "b" * 64


class QualificationTest(unittest.TestCase):
    def test_only_the_dispatch_tree_runs_on_github(self):
        self.assertEqual(set(WORKFLOW["on"]), {"workflow_dispatch"})
        self.assertEqual(WORKFLOW["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertEqual(WORKFLOW["cache-mode"], "none")
        (job,) = WORKFLOW["jobs"].values()
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        (checkout,) = [step for step in job["steps"] if "uses" in step]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"persist-credentials": False})
        self.assertNotIn("run-adx-ci.sh", str(job))

    def summarize(self, ref, reviewed):
        step = WORKFLOW["jobs"]["request"]["steps"][-1]
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            result = subprocess.run(
                ["bash", "-ec", step["run"]],
                env={
                    "SOURCE_REF": ref,
                    "REVIEWED_SHA": reviewed,
                    "PVM_SOURCE_SHA": SHA,
                    "PVM_PROFILE_DIGEST": DIGEST,
                    "GITHUB_STEP_SUMMARY": str(summary),
                },
                capture_output=True,
                timeout=5,
            )
            return result.returncode, summary.read_text() if summary.exists() else ""

    def test_dispatch_and_reviewed_head_produce_manual_inputs(self):
        for ref, reviewed in [("", ""), ("refs/pull/123/head", SHA)]:
            code, summary = self.summarize(ref, reviewed)
            self.assertEqual(code, 0)
            self.assertIn(f"export PVM_SOURCE_SHA={SHA}", summary)
            self.assertIn(f"export PVM_PROFILE_DIGEST={DIGEST}", summary)

    def test_missing_or_stale_review_produces_no_inputs(self):
        for reviewed in ("", "c" * 40):
            code, summary = self.summarize("refs/pull/123/head", reviewed)
            self.assertNotEqual(code, 0)
            self.assertEqual(summary, "")

    def test_l1_rejects_different_inputs_before_touching_the_guest(self):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        for sha, reason in [(SHA, "commit"), (head, "profile")]:
            with tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    ["bash", "deploy/pvm/run-adx-ci.sh"],
                    cwd=ROOT,
                    env={
                        "PVM_SOURCE_SHA": sha,
                        "PVM_PROFILE_DIGEST": DIGEST,
                        "PVM_CI_OUTPUT": directory,
                    },
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertFalse(list(Path(directory).iterdir()))


if __name__ == "__main__":
    unittest.main()
