"""Offline contracts for PVM qualification and the reviewed PR gate."""

import base64
import copy
import subprocess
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

    def test_qualify_reviewed_commit(self):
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
        self.dispatch = yaml.safe_load((workflows / "pvm-e2e.yml").read_text())
        self.review = yaml.safe_load((workflows / "pvm-pr.yml").read_text())

    def test_dispatch_has_no_source_override(self):
        self.assertEqual(self.dispatch["on"], {"workflow_dispatch": None})
        jobs = self.dispatch["jobs"]
        for job in jobs.values():
            self.assertNotIn("ref", job["steps"][0]["with"])
        self.assertEqual(jobs["pvm-adx"]["env"]["PVM_SOURCE_SHA"], "${{ github.sha }}")
        guard = jobs["request"]["steps"][-1]["run"]
        for source, profile in [(SHA, SHA), ("", SHA), (SHA, ""), ("b" * 40, SHA), (SHA, "b" * 40)]:
            result = subprocess.run(
                ["bash", "-ec", guard],
                env={
                    "GITHUB_SHA": SHA,
                    "SOURCE_SHA": source,
                    "PROFILE_SHA": profile,
                },
            )
            self.assertEqual(result.returncode == 0, source == profile == SHA)

    def test_review_uses_base_validator_and_exact_pr_head(self):
        self.assertEqual(self.review["on"], {"pull_request_review": {"types": ["submitted"]}})
        jobs = self.review["jobs"]
        steps = jobs["request"]["steps"]
        self.assertEqual(steps[0]["with"]["ref"], "${{ github.event.pull_request.base.sha }}")
        self.assertEqual(steps[-1]["run"], "python3 deploy/pvm/check_review.py")
        job = jobs["pvm-adx"]
        head = "${{ github.event.pull_request.head.sha }}"
        self.assertEqual(job["steps"][0]["with"]["ref"], head)
        self.assertEqual(job["env"]["PVM_SOURCE_SHA"], head)
        self.assertIn("pvm-pr-l1-ubuntu7", job["runs-on"])
        self.assertNotIn("pvm-l1-ubuntu7", job["runs-on"])

    def test_shared_action_keeps_cleanup_and_evidence_on_failure(self):
        action = yaml.safe_load((ROOT / ".github/actions/pvm-adx/action.yml").read_text())
        steps = action["runs"]["steps"]
        for step in steps:
            if "run" in step:
                self.assertEqual(step["shell"], "bash")
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
        build = next(i for i, s in enumerate(steps) if "run-adx-ci.sh" in s.get("run", ""))
        cleanup = steps[build + 1 :]
        self.assertTrue(
            any(s.get("uses", "").startswith("actions/upload-artifact@") for s in cleanup)
        )
        for step in cleanup:
            self.assertEqual(step["if"], "always()")

    def test_both_paths_require_hosted_validation_before_l1(self):
        for workflow in (self.dispatch, self.review):
            self.assertEqual(workflow["permissions"], {"contents": "read"})
            jobs = workflow["jobs"]
            self.assertEqual(jobs["request"]["runs-on"], "ubuntu-latest")
            job = jobs["pvm-adx"]
            self.assertEqual(job["needs"], "request")
            self.assertNotIn("if", job)
            self.assertFalse(job["steps"][0]["with"]["persist-credentials"])
            self.assertEqual(job["steps"][1]["uses"], "./.github/actions/pvm-adx")


if __name__ == "__main__":
    unittest.main()
