import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import managed_images as managed


class ManagedImageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.plan = self.directory / "plan.json"
        self.profile = {
            "plan": str(self.plan),
            "registry": "registry.test",
            "prefix": "poc/session",
        }
        self.layer = "sha256:" + "a" * 64

    def blob(self, data, kind):
        raw = json.dumps(data).encode()
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        (self.directory / (digest.replace(":", "-") + ".json")).write_bytes(raw)
        return {"digest": digest, "size": len(raw), "mediaType": kind}

    def image(self, cmd):
        config = self.blob(
            {
                "os": "linux",
                "architecture": "amd64",
                "config": {"Cmd": [cmd]},
                "rootfs": {"diff_ids": [self.layer]},
            },
            "config",
        )
        manifest = self.blob({"config": config}, "manifest")
        return {
            "reference": "registry.test/poc/session/app@" + manifest["digest"],
            "target": manifest,
            "chain_id": self.layer,
            "config": config,
            "root": "/opt/akernel-images/" + manifest["digest"][7:],
        }

    def check_image(self, image, *, root=None, update=None, images=None, readonly=True):
        self.plan.write_text(json.dumps({"images": images or [image]}))
        target = image["target"]
        inspection = {"Id": target["digest"], "Descriptor": target, "RootFS": {}}
        inspection.update(update or {})
        snapshot = {
            "Kind": "Committed",
            "Labels": {
                "containerd.io/snapshot/agent-service.image-root": root or image["root"]
            },
        }
        with (
            patch.object(managed, "inspect_image", return_value=inspection),
            patch.object(managed, "run", return_value=json.dumps(snapshot).encode()),
            patch.object(
                managed.os,
                "statvfs",
                return_value=SimpleNamespace(f_flag=os.ST_RDONLY if readonly else 0),
            ),
        ):
            return managed.verify(self.profile, image["reference"])

    def test_docker_28_manifest_id_without_rootfs_and_same_chain_config_alias(self):
        a, b = self.image("first"), self.image("second")
        receipt = self.check_image(b, root=a["root"], images=[a, b])
        self.assertEqual(receipt["image"], b["reference"])
        self.assertEqual(receipt["id"], b["target"]["digest"])
        with self.assertRaises(managed.IdentityConflict):
            self.check_image(b, update={"Id": a["config"]["digest"]}, images=[a, b])

    def test_verify_checks_descriptor_config_chain_and_readonly_root(self):
        a, b = self.image("first"), self.image("second")
        for kwargs in (
            {"update": {"Descriptor": b["target"]}},
            {"update": {"Descriptor": dict(a["target"], size=1234)}},
            {"root": b["root"]},
            {"readonly": False},
        ):
            with (
                self.subTest(kwargs=kwargs),
                self.assertRaises(managed.IdentityConflict),
            ):
                self.check_image(a, **kwargs)
        for image in (
            dict(a, config=b["config"]),
            dict(a, chain_id=b["target"]["digest"]),
        ):
            with self.assertRaises(managed.IdentityConflict):
                self.check_image(image)
        (
            self.directory / (a["config"]["digest"].replace(":", "-") + ".json")
        ).write_bytes(b"{}")
        with self.assertRaises(managed.IdentityConflict):
            self.check_image(a)

    def test_scope_checked_before_registry_or_broker(self):
        for repo in ["registry.test/poc/session-other/name", "elsewhere.test/example"]:
            with (
                patch.object(managed, "PULL_REPOS", self.directory / "absent"),
                patch.object(managed, "run") as run,
                self.assertRaises(PermissionError),
            ):
                managed.pull(self.profile, self.directory, repo + ":v1")
            run.assert_not_called()

    def test_mutable_tag_resolved_again_and_pinned_before_register(self):
        name = "registry.test/poc/session/app:v1"
        with (
            patch.object(managed, "run", side_effect=[b"first", b"second"]) as invoke,
            patch.object(managed, "register") as register,
        ):
            for payload in (b"first", b"second"):
                managed.pull(self.profile, self.directory, name)
                ref = (
                    name.rsplit(":", 1)[0]
                    + "@sha256:"
                    + hashlib.sha256(payload).hexdigest()
                )
                register.assert_called_with(self.profile, ref, [ref, name])
        self.assertEqual(invoke.call_count, 2)

    def test_session_registry_siblings_remain_out_of_scope(self):
        allow = self.directory / "repos"
        allow.write_text("registry.test/poc/other/base\n")
        with (
            patch.object(managed, "PULL_REPOS", allow),
            patch.object(managed, "run") as invoke,
            self.assertRaises(PermissionError),
        ):
            managed.pull(
                self.profile, self.directory, "registry.test/poc/other/base:latest"
            )
        invoke.assert_not_called()

    def test_reserialized_index_must_be_restored_and_read_back(self):
        raw = b'{"schemaVersion":2,"manifests":[]}'
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        source = "docker://external.test/image@" + digest
        for readback, accepted in [(raw, True), (b"changed", False)]:
            with (
                self.subTest(accepted=accepted),
                patch.object(
                    managed, "run", side_effect=[b"", b"rewritten", raw, b"", readback]
                ) as cmd,
            ):
                if accepted:
                    self.assertTrue(
                        managed.copy_image(
                            self.profile,
                            self.directory,
                            source,
                            external=True,
                            preserve=True,
                        ).endswith("@" + digest)
                    )
                else:
                    with self.assertRaises(managed.IdentityConflict):
                        managed.copy_image(
                            self.profile,
                            self.directory,
                            source,
                            external=True,
                            preserve=True,
                        )
                source_read = cmd.call_args_list[2].args[0]
                self.assertIn("--no-creds", source_read)
                self.assertNotIn(managed.AUTH, source_read)
                publish = cmd.call_args_list[3]
                self.assertIn("publish-index", publish.args[0])
                self.assertEqual(publish.kwargs["input"], raw)

    def test_external_copy_digest_mismatch_prevents_registration(self):
        sources = self.directory / "allowed"
        sources.write_text("docker.io/library/busybox\n")
        with (
            patch.object(managed, "PULL_REPOS", sources),
            patch.object(
                managed,
                "copy_image",
                return_value="registry.test/poc/session/engine@sha256:" + "b" * 64,
            ),
            patch.object(managed, "register") as register,
            self.assertRaises(managed.IdentityConflict),
        ):
            managed.pull(
                self.profile, self.directory, "docker.io/library/busybox@" + self.layer
            )
        register.assert_not_called()

    def test_build_discovers_missing_sources_and_preserves_prepared_aliases(self):
        known = "docker.io/library/task:v1"
        fresh = "registry.other/team/base:latest"
        allow = self.directory / "repositories"
        allow.write_text("registry.other/team/base\n")
        archive = self.directory / "context.tar"
        with (
            patch.object(managed, "PULL_REPOS", allow),
            patch.object(
                managed, "run", return_value=json.dumps([known, fresh]).encode()
            ) as discovery,
            patch.object(managed, "verify", side_effect=[{}, managed.ImageMissing()]),
            patch.object(managed, "pull") as pull,
        ):
            managed.prepare_build_sources(
                self.profile, self.directory, archive, "custom", {"BASE": fresh}, False
            )
            self.assertEqual(
                json.loads(discovery.call_args.kwargs["input"]),
                {"dockerfile": "custom", "args": {"BASE": fresh}},
            )
            pull.assert_called_once_with(self.profile, self.directory, fresh)
        with (
            patch.object(managed, "PULL_REPOS", allow),
            patch.object(
                managed, "run", return_value=json.dumps([known, fresh]).encode()
            ),
            patch.object(managed, "verify", return_value={}) as verify,
            patch.object(managed, "pull") as pull,
        ):
            managed.prepare_build_sources(
                self.profile, self.directory, archive, "Dockerfile", {}, True
            )
            verify.assert_called_once_with(self.profile, known)
            pull.assert_called_once_with(self.profile, self.directory, fresh)

    def test_digest_spelling_uses_verified_target_even_when_tag_has_moved(self):
        old, new = self.image("old"), self.image("new")
        digest = old["target"]["digest"]
        repo = "registry.example:5000/team/base"
        tag = repo + ":moving"
        canonical = repo + "@" + digest
        combined = tag + "@" + digest
        self.plan.write_text(json.dumps({"images": [old, new]}))
        images = (
            f"REF TYPE DIGEST\n{canonical} manifest {digest}\n"
            f"{tag} manifest {new['target']['digest']}\n"
        )
        with (
            patch.object(managed, "PULL_REPOS", self.directory / "absent"),
            patch.object(
                managed,
                "run",
                side_effect=[json.dumps([combined]).encode(), images.encode()],
            ),
            patch.object(managed, "verify", side_effect=managed.ImageMissing()),
            patch.object(managed, "pull") as pull,
        ):
            spellings = managed.prepare_build_sources(
                self.profile,
                self.directory,
                self.directory / "context.tar",
                "Dockerfile",
                {},
                True,
            )
            pull.assert_called_once_with(self.profile, self.directory, canonical)
            policy = managed.build_policy(self.profile, self.directory, spellings)
        prefix = "docker-image://"
        conversions = {
            r["selector"]["identifier"]: r["updates"]["identifier"]
            for r in json.loads(policy.read_bytes())["rules"]
            if r["action"] == "CONVERT"
        }
        self.assertEqual(
            conversions,
            {
                prefix + canonical: prefix + old["reference"],
                prefix + combined: prefix + old["reference"],
                prefix + tag: prefix + new["reference"],
            },
        )

        # Refuse a digest alias that drifted between preflight and policy generation.
        tampered = f"REF TYPE DIGEST\n{canonical} manifest {new['target']['digest']}\n"
        with (
            patch.object(managed, "run", return_value=tampered.encode()),
            self.assertRaises(managed.IdentityConflict),
        ):
            managed.build_policy(self.profile, self.directory, spellings)

    def test_untagged_build_publishes_and_registers_its_digest(self):
        self.plan.write_text('{"images":[]}')
        digest = "sha256:" + "f" * 64

        def run(args, **kwargs):
            if "build-sources" in args:
                return b"[]"
            self.assertEqual(args[:3], ["docker", "buildx", "build"])
            self.assertIn("push=true", args[args.index("--output") + 1])
            self.assertEqual(kwargs["stdin"].read(), b"context")
            (self.directory / "metadata.json").write_text(
                json.dumps({"containerimage.digest": digest})
            )
            return b""

        with (
            patch.object(managed, "run", side_effect=run),
            patch.object(managed, "PULL_REPOS", self.directory / "absent"),
            patch.object(managed, "EXPORT_FORMAT", self.directory / "absent"),
            patch.object(managed, "register", return_value={"id": digest}) as register,
        ):
            profile = self.profile | {"builder": "remote"}
            self.assertEqual(
                managed.build(
                    profile, self.directory, {"q": ["1"]}, io.BytesIO(b"context")
                ),
                {"id": digest},
            )
        (_, reference, aliases), _ = register.call_args
        self.assertTrue(reference.startswith("registry.test/poc/session/"))
        self.assertTrue(reference.endswith("@" + digest))
        self.assertEqual(aliases, [])

    def test_denied_build_source_never_reaches_solve_or_publisher(self):
        with (
            patch.object(managed, "PULL_REPOS", self.directory / "absent"),
            patch.object(managed, "verify", side_effect=managed.ImageMissing),
            patch.object(
                managed, "tagged_names", return_value=["docker.io/library/task:v1"]
            ),
            patch.object(
                managed, "run", return_value=b'["private.example/root/base:latest"]'
            ) as invoke,
            self.assertRaises(PermissionError),
        ):
            managed.build(
                self.profile | {"builder": "remote"},
                self.directory,
                {"t": ["task:v1"]},
                io.BytesIO(b"ctx"),
            )
        self.assertEqual(invoke.call_count, 1)
        self.assertIn("build-sources", invoke.call_args.args[0])

    def test_partial_or_unsupported_build_and_load_rejected(self):
        with self.assertRaises(ValueError):
            managed.build(
                self.profile,
                self.directory,
                {"remote": ["http://arbitrary"]},
                io.BytesIO(),
            )
        with self.assertRaises(ValueError):
            managed.load(
                self.profile, self.directory, {"unexpected": ["1"]}, io.BytesIO()
            )
