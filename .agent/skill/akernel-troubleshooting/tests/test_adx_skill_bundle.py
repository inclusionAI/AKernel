"""Protect offline integrity and pinned-source comparison without network access."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SKILL = Path(__file__).resolve().parents[1]
BUNDLE = SKILL.parent / "adx-troubleshooting"
SPEC = importlib.util.spec_from_file_location("bundle_check", SKILL / "scripts/check_adx_skill.py")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="adx-skill-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / "bundle"
        shutil.copytree(BUNDLE, self.bundle)
        self.manifest = json.loads((self.bundle / "upstream.json").read_text())

    def source(self):
        repo = self.root / "source.git"
        target = repo / self.manifest["path"]
        shutil.copytree(self.bundle, target)
        git = ["git", "-C", str(repo)]
        for args in (["init", "--quiet"], ["add", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                      "commit", "--quiet", "-m", "fixture"]):
            subprocess.run(git + args, check=True, capture_output=True)
        self.manifest["repository"] = str(repo)[:-4]
        self.manifest["revision"] = subprocess.check_output(
            git + ["rev-parse", "HEAD"], text=True).strip()

    def test_offline_bundle(self):
        self.assertTrue(checker.check_bundle(self.bundle)["consistent"])
        self.assertFalse(checker.check_bundle(self.bundle)["upstream_checked"])

    def test_modified_file_is_rejected(self):
        (self.bundle / "SKILL.md").write_text("changed")
        with self.assertRaises(ValueError):
            checker.check_bundle(self.bundle)

    def test_unapproved_repository_is_rejected(self):
        self.manifest["repository"] = "https://example.invalid/other"
        (self.bundle / "upstream.json").write_text(json.dumps(self.manifest))
        with self.assertRaises(ValueError):
            checker.check_bundle(self.bundle)

    def test_pinned_source_matches(self):
        self.source()
        checker.check_upstream(self.bundle, self.manifest)

    def test_source_comparison_rejects_rehashed_local_change(self):
        self.source()
        data = b"changed locally"
        (self.bundle / "SKILL.md").write_bytes(data)
        local = json.loads((self.bundle / "upstream.json").read_text())
        local["files"]["SKILL.md"] = hashlib.sha256(data).hexdigest()
        (self.bundle / "upstream.json").write_text(json.dumps(local))
        self.assertTrue(checker.check_bundle(self.bundle)["consistent"])
        with self.assertRaises(ValueError):
            checker.check_upstream(self.bundle, self.manifest)

    def test_missing_source_revision_fails(self):
        self.source()
        self.manifest["revision"] = "0" * 40
        with self.assertRaises(subprocess.CalledProcessError):
            checker.check_upstream(self.bundle, self.manifest)


if __name__ == "__main__":
    unittest.main()
