#!/usr/bin/env python3
"""Verify the runtime reuses an intact, architecture-matched ADX component."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


class E2bRuntimeTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "e2b_runtime", ROOT / "builder/scripts/prepare-e2b-runtime.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "component"
        self.source.mkdir()
        self.output = self.root / "output"
        for name in ("adx-execd", "adx-init", "adx-bootstrap.img", "adx-runtime-rootfs.img", "envd-LICENSE"):
            (self.source / name).write_bytes(name.encode())
        self.envd = {"architecture": "x86_64", "version": "0.9.0",
                     "revision": "a" * 40, "sha256": "b" * 64}
        self.write_manifest()

    def write_manifest(self):
        (self.source / "envd-manifest.json").write_text(json.dumps(self.envd))
        files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in self.source.iterdir() if p.name != "manifest.json"}
        (self.source / "manifest.json").write_text(json.dumps({
            "schema_version": 1, "component": "execd", "commit": "c" * 40,
            "target": "x86_64-unknown-linux-gnu", "files": files}))

    def test_reuses_runtime_bytes_and_retains_provenance_and_license(self):
        self.module.prepare(self.source, self.output, "amd64")
        self.assertEqual((self.output / "akernel-runtime-rootfs.img").read_bytes(),
                         (self.source / "adx-runtime-rootfs.img").read_bytes())
        for original, copied in (("manifest.json", "adx-component-manifest.json"),
                                 ("envd-manifest.json", "envd/manifest.json"),
                                 ("envd-LICENSE", "envd/LICENSE")):
            self.assertEqual((self.source / original).read_bytes(),
                             (self.output / "runtime-metadata" / copied).read_bytes())

    def test_separate_envd_matches_provenance_and_platform(self):
        binary = self.source / "adx-envd"
        binary.write_bytes(b"envd")
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "envd provenance"):
            self.module.prepare(self.source, self.output, "amd64")
        self.envd["sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
        self.write_manifest()
        self.module.prepare(self.source, self.output, "amd64")
        spec = importlib.util.spec_from_file_location(
            "verify_e2b_release", ROOT / "builder/scripts/verify-e2b-release.py")
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        manifest = self.output / "runtime-metadata/adx-component-manifest.json"
        component = json.loads(manifest.read_text())
        release = {"commit": component["commit"], "target": component["target"],
                   "files": {f"runtime/{name}": component["files"][name]
                             for name in ("adx-execd", "adx-init", "adx-bootstrap.img")}}
        path = self.root / "release.json"
        path.write_text(json.dumps(release))
        with self.assertRaisesRegex(ValueError, "envd"):
            verifier.verify(manifest, path)
        release["files"]["bin/runtime/envd/envd"] = self.envd["sha256"]
        path.write_text(json.dumps(release))
        verifier.verify(manifest, path)

    def test_release_must_match_commit_target_and_execd_bytes(self):
        spec = importlib.util.spec_from_file_location(
            "verify_e2b_release", ROOT / "builder/scripts/verify-e2b-release.py")
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        component = json.loads((self.source / "manifest.json").read_text())
        release = {"commit": component["commit"], "target": component["target"],
                   "files": {f"runtime/{name}": component["files"][name]
                             for name in ("adx-execd", "adx-init", "adx-bootstrap.img")}}
        release_path = self.root / "release.json"
        release_path.write_text(json.dumps(release))
        verifier.verify(self.source / "manifest.json", release_path)
        for name in ("adx-init", "adx-bootstrap.img"):
            changed = dict(release["files"], **{"runtime/" + name: "0" * 64})
            release_path.write_text(json.dumps({**release, "files": changed}))
            with self.assertRaisesRegex(ValueError, name):
                verifier.verify(self.source / "manifest.json", release_path)
        for key in ("commit", "target", "files"):
            changed = {**release, key: {} if key == "files" else "different"}
            release_path.write_text(json.dumps(changed))
            with self.subTest(key=key), self.assertRaises(ValueError):
                verifier.verify(self.source / "manifest.json", release_path)

        release_path.write_text(json.dumps(release))
        self.module.prepare(self.source, self.output, "amd64")
        manifest_path = self.output / "runtime-metadata/adx-component-manifest.json"
        verifier.verify(manifest_path, release_path, runtime=self.output, architecture="amd64")
        with self.assertRaisesRegex(ValueError, "node architecture"):
            verifier.verify(manifest_path, release_path, runtime=self.output, architecture="arm64")
        for path in ("akernel-runtime-rootfs.img", "runtime-metadata/envd/manifest.json",
                     "runtime-metadata/envd/LICENSE"):
            with self.subTest(path=path):
                artifact = self.output / path
                original = artifact.read_bytes()
                artifact.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "runtime artifact checksum mismatch"):
                    verifier.verify(manifest_path, release_path, runtime=self.output, architecture="amd64")
                artifact.write_bytes(original)

        for path, component_name, release_name in (
                ("akernel-runtime-rootfs.img", "adx-runtime-rootfs.img", "runtime/adx-runtime-rootfs.img"),
                ("runtime-metadata/envd/manifest.json", "envd-manifest.json", "runtime/envd/manifest.json"),
                ("runtime-metadata/envd/LICENSE", "envd-LICENSE", "runtime/envd/LICENSE")):
            with self.subTest(release_name=release_name):
                artifact = self.output / path
                original = artifact.read_bytes()
                release["files"][release_name] = component["files"][component_name]
                release_path.write_text(json.dumps(release))
                verifier.verify(manifest_path, release_path, runtime=self.output, architecture="amd64")
                artifact.write_bytes(b"unexpected carrier artifact")
                component["files"][component_name] = hashlib.sha256(artifact.read_bytes()).hexdigest()
                manifest_path.write_text(json.dumps(component))
                with self.assertRaisesRegex(ValueError, "platform release checksum mismatch"):
                    verifier.verify(manifest_path, release_path, runtime=self.output, architecture="amd64")
                artifact.write_bytes(original)
                component["files"][component_name] = release["files"][release_name]
                manifest_path.write_text(json.dumps(component))

        manifest_path.unlink()
        with self.assertRaises(FileNotFoundError):
            verifier.verify(manifest_path, release_path, runtime=self.output, architecture="amd64")

    def test_checks_the_guest_binaries_before_publishing_the_runtime(self):
        header = bytearray(64)
        header[:7] = b"\x7fELF\x02\x01\x01"
        header[16:24] = b"\x02\x00\x3e\x00\x01\x00\x00\x00"
        header[52] = 64
        execd = bytes(header) + b"execd"
        envd = bytes(header) + b"envd"
        (self.source / "adx-execd").write_bytes(execd)
        (self.source / "adx-init").write_bytes(execd)
        self.envd["sha256"] = hashlib.sha256(envd).hexdigest()
        self.write_manifest()
        run = self.module.subprocess.run

        def extract_or_run(command, **kwargs):
            if command[0] != "fsck.erofs":
                return run(command, **kwargs)
            bin_dir = Path(command[1].split("=", 1)[1]) / "usr/local/bin"
            bin_dir.mkdir(parents=True)
            files = {"envd": guest_envd}
            if Path(command[-1]).name == "adx-bootstrap.img" or embedded:
                files["adx-execd"] = execd
            for name, data in files.items():
                file = bin_dir / name
                file.write_bytes(data)
                file.chmod(0o755)
            return None

        with mock.patch.object(self.module.subprocess, "run", side_effect=extract_or_run):
            embedded = True
            guest_envd = envd
            with self.assertRaisesRegex(ValueError, "must not embed Execd"):
                self.module.prepare(self.source, self.output, "amd64", verify_guest_binaries=True)
            embedded = False
            guest_envd = envd + b"changed"
            with self.assertRaisesRegex(ValueError, "guest binary checksum mismatch: envd"):
                self.module.prepare(self.source, self.output, "amd64", verify_guest_binaries=True)
            self.assertFalse(self.output.exists())
            guest_envd = envd
            self.module.prepare(self.source, self.output, "amd64", verify_guest_binaries=True)
            self.assertTrue(self.output.is_dir())

    def test_rejects_missing_envd_tampering_symlinks_and_wrong_architecture(self):
        cases = ("missing envd", "tampered rootfs", "symlink", "wrong target",
                 "wrong envd architecture", "invalid envd digest")
        for case in cases:
            with self.subTest(case=case):
                self.write_manifest()
                original = (self.source / "adx-runtime-rootfs.img").read_bytes()
                if case == "missing envd":
                    (self.source / "envd-LICENSE").unlink()
                elif case == "tampered rootfs":
                    (self.source / "adx-runtime-rootfs.img").write_bytes(b"changed")
                elif case == "symlink":
                    path = self.source / "envd-LICENSE"
                    path.unlink()
                    path.symlink_to(self.source / "adx-execd")
                else:
                    path = self.source / "manifest.json"
                    manifest = json.loads(path.read_text())
                    if case == "wrong target":
                        manifest["target"] = "aarch64-unknown-linux-gnu"
                        path.write_text(json.dumps(manifest))
                    else:
                        key, value = (("architecture", "aarch64") if case == "wrong envd architecture"
                                      else ("sha256", "invalid"))
                        self.envd[key] = value
                        self.write_manifest()
                with self.assertRaises(ValueError):
                    self.module.prepare(self.source, self.output, "amd64")
                self.assertFalse(self.output.exists())
                (self.source / "adx-runtime-rootfs.img").write_bytes(original)
                license_path = self.source / "envd-LICENSE"
                if license_path.is_symlink():
                    license_path.unlink()
                license_path.write_bytes(b"envd-LICENSE")
                self.envd.update(architecture="x86_64", sha256="b" * 64)


if __name__ == "__main__":
    unittest.main()
