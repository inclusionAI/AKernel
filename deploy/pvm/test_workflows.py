"""Offline contracts for PVM qualification and the reviewed PR gate."""

import base64
import copy
import unittest
from pathlib import Path
from unittest.mock import Mock

import yaml
from check_review import check_review

ROOT = Path(__file__).resolve().parents[2]
REPO = "inclusionAI/AKernel"
SHA = "a" * 40


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "number": 123,
            "state": "open",
            "base": {"repo": {"full_name": REPO}, "ref": "develop"},
            "head": {"sha": SHA},
        }
        self.event = {
            "action": "submitted",
            "repository": {"full_name": REPO},
            "review": {"commit_id": SHA, "body": "/pvm", "user": {"login": "reviewer"}},
            "pull_request": copy.deepcopy(self.pr),
        }
        self.responses = {
            f"repos/{REPO}/collaborators/reviewer/permission": {"permission": "write"},
            f"repos/{REPO}/pulls/123": self.pr,
            f"repos/{REPO}/contents/deploy/pvm/host-profile.json?ref={SHA}": {
                "encoding": "base64",
                "content": base64.b64encode(b'{"schema": 1}'),
            },
        }
        self.get = Mock(side_effect=self.responses.__getitem__)

    def test_reviewed_commit_with_profile_needs_no_action_metadata(self):
        check_review(self.event, self.get)
        self.assertEqual([call.args[0] for call in self.get.call_args_list], list(self.responses))

    def test_require_explicit_request_for_event_head(self):
        for changes in ({"body": "looks good"}, {"commit_id": "b" * 40}):
            event = copy.deepcopy(self.event)
            event["review"].update(changes)
            with self.assertRaises(ValueError):
                check_review(event, self.get)
        self.get.assert_not_called()

    def test_reject_non_writer_before_reading_pr(self):
        get = Mock(return_value={"permission": "read"})
        with self.assertRaisesRegex(ValueError, "write access"):
            check_review(self.event, get)
        self.assertEqual(get.call_count, 1)

    def test_reject_closed_retargeted_or_updated_pr(self):
        for changes in (
            {"state": "closed"},
            {"head": {"sha": "b" * 40}},
            {"base": {"repo": {"full_name": REPO}, "ref": "main"}},
        ):
            with self.subTest(changes=changes):
                get = Mock(side_effect=[{"permission": "admin"}, self.pr | changes])
                with self.assertRaisesRegex(ValueError, "open PR"):
                    check_review(self.event, get)

    def test_reject_invalid_profile(self):
        get = Mock(side_effect=[{"permission": "admin"}, self.pr, {"encoding": "none"}])
        with self.assertRaisesRegex(ValueError, "profile"):
            check_review(self.event, get)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        workflows = ROOT / ".github/workflows"
        self.workflow = yaml.safe_load((workflows / "pvm-e2e.yml").read_text())
        self.request = self.workflow["jobs"]["request"]
        self.l1 = self.workflow["jobs"]["pvm-adx"]

    def test_review_only_calls_the_maintained_workflow(self):
        caller = yaml.safe_load((ROOT / ".github/workflows/pvm-pr.yml").read_text())
        self.assertEqual(caller["on"], {"pull_request_review": {"types": ["submitted"]}})
        (job,) = caller["jobs"].values()
        self.assertEqual(job["uses"], "inclusionAI/AKernel/.github/workflows/pvm-e2e.yml@develop")
        self.assertNotIn("secrets", job)
        self.assertEqual(self.workflow["on"], {"workflow_dispatch": None, "workflow_call": None})

    def test_authorize_before_allocating_an_l1(self):
        self.assertEqual(self.request["runs-on"], "ubuntu-latest")
        self.assertEqual(
            self.request["if"],
            "github.event_name == 'workflow_dispatch' || github.event_name == 'pull_request_review'",
        )
        steps = self.request["steps"]
        self.assertEqual(steps[0]["with"]["ref"], "${{ job.workflow_sha }}")
        checks = {s["if"]: s["run"] for s in steps if "run" in s}
        self.assertIn("check_review.py", checks["github.event_name == 'pull_request_review'"])
        self.assertIn("pvm-request.py", checks["github.event_name == 'workflow_dispatch'"])
        self.assertEqual(self.l1["needs"], "request")
        self.assertNotIn("if", self.l1)
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(self.workflow["cache-mode"], "none")

    def test_preexisting_pr_head_needs_no_local_action(self):
        # Older heads have run-adx-ci.sh but no .github/actions/pvm-adx.
        steps = self.l1["steps"]
        self.assertFalse(any(s.get("uses", "").startswith("./") for s in steps))
        self.assertTrue(any("run-adx-ci.sh" in s.get("run", "") for s in steps))
        self.assertEqual(
            self.l1["env"]["PVM_SOURCE_SHA"],
            "${{ github.event.pull_request.head.sha || github.sha }}",
        )
        self.assertEqual(steps[0]["with"]["ref"], "${{ env.PVM_SOURCE_SHA }}")
        self.assertFalse(steps[0]["with"]["persist-credentials"])

    def test_shared_queue_and_dedicated_upstream_runners(self):
        self.assertEqual(self.l1["concurrency"], {"group": "pvm-isolated-l1", "queue": "max"})
        self.assertIn(
            "github.event_name == 'workflow_dispatch' && github.event.repository.fork",
            self.l1["runs-on"],
        )
        for label in ("pvm-pr-l1-ubuntu7", "pvm-l1-ubuntu7"):
            self.assertIn(f'{{"group":"akernel-pvm","labels":"{label}"}}', self.l1["runs-on"])


if __name__ == "__main__":
    unittest.main()
