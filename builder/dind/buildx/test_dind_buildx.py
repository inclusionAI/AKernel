import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import dind_buildx as plugin

REGISTRY = "registry.test:5055"
REPO = REGISTRY + "/managed/session/dind"
DIGEST = "sha256:" + "a" * 64
REF = REPO + "@" + DIGEST
OTHER = "sha256:" + "b" * 64
RECEIPT = {"containerimage.digest": DIGEST}


class BuildxPlugin(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.enterContext(patch.object(plugin, "SOCKET_DIR", str(root)))
        self.probe = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.probe)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUILDX_BUILDER": "default",
                    "AKERNEL_DIND_BUILDER": "akernel-remote",
                    "AKERNEL_DIND_OUTPUT_PREFIX": REGISTRY + "/managed/session",
                },
                clear=True,
            )
        )
        self.run = self.enterContext(patch.object(subprocess, "run"))
        self.capture = self.enterContext(
            patch.object(
                plugin, "capture", side_effect=["default", "Driver: remote", ""]
            )
        )

    def test_plugin_metadata_and_version_are_official(self):
        with patch.object(os, "execv") as delegate:
            for argv in (["docker-cli-plugin-metadata"], ["buildx", "version"]):
                plugin.main(argv)
                delegate.assert_called_with(plugin.BUILDX, [plugin.BUILDX, *argv])
        self.run.assert_not_called()

    def test_only_current_session_aliases_are_pinned(self):
        name = "docker.io/library/base:v1"
        # The other image has a local tag in the output repository, but no
        # explicit digest record: Docker can synthesize RepoDigests for it.
        listing = "\n".join(
            [
                json.dumps([{"digest": DIGEST}, ["base:v1", REF]]),
                json.dumps([{"digest": OTHER}, [REPO + ":unpublished", "other:v1"]]),
            ]
        )
        self.capture.side_effect = [
            f"{DIGEST}\n{DIGEST}\n{OTHER}",
            listing,
            json.dumps(
                {
                    name: REF,
                    REPO + ":unpublished": REPO + "@" + OTHER,
                    "docker.io/library/other:v1": REPO + "@" + OTHER,
                }
            ),
        ]
        (rule,) = plugin.alias_policy(REPO)
        self.assertEqual(rule["selector"]["identifier"], "docker-image://" + name)
        self.assertEqual(rule["updates"]["identifier"], "docker-image://" + REF)
        self.assertEqual(self.capture.call_args_list[1].args[-2:], (DIGEST, OTHER))

    def test_build_load_publishes_once_then_pulls_by_digest(self):
        def execute(args, **kwargs):
            if args[0] == plugin.BUILDX:
                fcntl.flock(self.probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(self.probe, fcntl.LOCK_UN)
                self.assertEqual(args[1:4], ["build", "--builder", "akernel-remote"])
                self.assertNotIn(
                    "DOCKER_CLI_PLUGIN_ORIGINAL_CLI_COMMAND", kwargs["env"]
                )
                self.assertNotIn("--load", args)
                self.assertEqual(
                    set(args[args.index("--output") + 1].split(",")),
                    {
                        "type=image",
                        "push=true",
                        "compression=nydus",
                        "force-compression=true",
                        "oci-mediatypes=true",
                        "nydus-fs-version=5",
                    },
                )
                self.assertTrue(
                    args[args.index("--tag") + 1].startswith(REPO + ":build-")
                )
                self.assertEqual(args[-2:], ["--", "."])
                Path(args[args.index("--metadata-file") + 1]).write_text(
                    json.dumps(RECEIPT)
                )

        self.run.side_effect = execute
        self.capture.side_effect = [
            "default",
            "Driver: remote",
            json.dumps({"docker.io/library/app:v1": REF}),
            "",
            json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
        ]
        iid = self.root / "iid"
        with (
            patch.object(sys, "stdout", io.StringIO()) as out,
            patch.dict(
                os.environ, {"DOCKER_CLI_PLUGIN_ORIGINAL_CLI_COMMAND": "docker"}
            ),
        ):
            plugin.main(
                [
                    "buildx",
                    "build",
                    "-q",
                    "--load",
                    "-t",
                    "app:v1",
                    "--iidfile",
                    str(iid),
                    ".",
                ]
            )
        self.assertEqual(out.getvalue().strip(), OTHER)
        self.assertEqual(iid.read_text(), OTHER)
        self.assertEqual(
            [c.args[0] for c in self.run.call_args_list[1:]],
            [
                ["docker", "pull", "--quiet", REF],
                ["docker", "tag", REF, "docker.io/library/app:v1"],
            ],
        )

    def test_compose_rewrites_only_publication(self):
        plan = {
            "group": {"default": {"targets": ["api", "db"]}},
            "target": {
                name: {
                    "tags": [name],
                    "output": ["type=docker"],
                    "args": {"BASE": "base:v1"},
                }
                for name in ("api", "db")
            },
        }
        tags = plugin.compose_plan(plan, "repo:build", "export")
        self.assertEqual(tags, {"api": ["api"], "db": ["db"]})
        for index, target in enumerate(plan["target"].values()):
            self.assertEqual(target["tags"], [f"repo:build-{index}"])
            self.assertEqual(target["args"], {"BASE": "base:v1"})
            self.assertEqual(target["output"], ["export"])
        with self.assertRaises(ValueError):
            plugin.compose_plan(plan, "repo:another", "export")

    def test_invalid_second_receipt_prevents_all_pulls(self):
        with self.assertRaisesRegex(ValueError, "invalid BuildKit manifest digest"):
            plugin.pull_results(
                REPO,
                {"api": ["api"], "db": ["db"]},
                {"api": RECEIPT, "db": {"containerimage.digest": DIGEST + ":latest"}},
            )
        self.run.assert_not_called()
        self.capture.assert_not_called()

    def test_second_digest_mismatch_preserves_both_tags(self):
        self.capture.side_effect = [
            json.dumps([{"Id": DIGEST, "RepoDigests": [REF]}]),
            json.dumps([{"Id": DIGEST, "RepoDigests": [REF]}]),
        ]
        with self.assertRaisesRegex(ValueError, "published digest"):
            plugin.pull_results(
                REPO,
                {"api": ["api"], "db": ["db"]},
                {"api": RECEIPT, "db": {"containerimage.digest": OTHER}},
            )
        self.assertEqual(
            [c.args[0][1] for c in self.run.call_args_list], ["pull", "pull"]
        )

    def test_failed_solve_never_calls_docker_pull(self):
        self.capture.side_effect = [
            "default",
            "Driver: remote",
            '{"app:latest":"unused"}',
            "",
        ]
        self.run.side_effect = subprocess.CalledProcessError(1, ["buildx"])
        with self.assertRaises(subprocess.CalledProcessError):
            plugin.main(["buildx", "build", "-t", "app", "."])
        self.run.assert_called_once()

    def test_official_solver_uses_standalone_arguments_for_build_and_bake(self):
        plan = {
            "group": {"default": {"targets": ["web"]}},
            "target": {"web": {"output": ["type=docker"], "tags": ["web"]}},
        }
        for prefix in ([], ["buildx"]):
            env = {"DOCKER_CLI_PLUGIN_ORIGINAL_CLI_COMMAND": "docker"} if prefix else {}
            for args in (["build", "."], ["bake", "-f", "-"]):
                with (
                    self.subTest(prefix=prefix, args=args),
                    patch.dict(os.environ, env),
                    patch.object(sys, "stdin", io.StringIO(json.dumps(plan))),
                ):
                    self.capture.side_effect = ["default", "Driver: remote", ""]
                    if args[0] == "bake":
                        self.capture.side_effect = [
                            "default",
                            "Driver: remote",
                            '{"web:latest":"unused"}',
                            "",
                        ]
                    self.run.side_effect = subprocess.CalledProcessError(1, args)
                    with self.assertRaises(subprocess.CalledProcessError):
                        plugin.main([*prefix, *args])
                    call = self.run.call_args
                    self.assertEqual(
                        call.args[0][:3], [plugin.BUILDX, args[0], "--builder"]
                    )
                    self.assertNotIn(
                        "DOCKER_CLI_PLUGIN_ORIGINAL_CLI_COMMAND", call.kwargs["env"]
                    )

    def test_conflicting_outputs_or_builder_are_rejected(self):
        with patch.object(sys, "stderr", io.StringIO()):
            for flag in (
                "--push",
                "--output=type=docker",
                "--builder=local",
                "--platform=linux/arm64",
            ):
                with self.subTest(flag), self.assertRaises(SystemExit):
                    plugin.main(["buildx", "build", flag, "."])
        with self.assertRaisesRegex(ValueError, "global"):
            plugin.main(["buildx", "--builder", "other", "build", "."])
        for key, value in [
            ("DOCKER_HOST", "tcp://remote"),
            ("BUILDX_BUILDER", "local"),
        ]:
            with patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                plugin.main(["buildx", "build", "."])
        self.run.assert_not_called()

    def test_unconfigured_install_delegates_every_command(self):
        with patch.dict(os.environ, clear=True), patch.object(os, "execv") as delegate:
            for argv in (["buildx", "build", "--push", "."], ["bake", "-f", "-"]):
                plugin.main(argv)
                delegate.assert_called_with(plugin.BUILDX, [plugin.BUILDX, *argv])
        self.capture.assert_not_called()

    def test_invalid_or_partial_configuration_fails_closed(self):
        with patch.object(os, "execv") as delegate:
            for key, value in [
                ("AKERNEL_DIND_BUILDER", ""),
                ("AKERNEL_DIND_OUTPUT_PREFIX", ""),
                ("AKERNEL_DIND_OUTPUT_PREFIX", "team/build"),
                ("AKERNEL_DIND_OUTPUT_PREFIX", "https://registry.test/a"),
                ("AKERNEL_DIND_OUTPUT_PREFIX", "registry.test/a,push=false"),
                ("AKERNEL_DIND_OUTPUT_PREFIX", "docker.io/team"),
                ("AKERNEL_DIND_OUTPUT_PREFIX", "index.docker.io/team"),
                ("AKERNEL_DIND_OUTPUT_PREFIX", "registry-1.docker.io:443/team"),
            ]:
                with (
                    patch.dict(os.environ, {key: value}),
                    self.assertRaises(ValueError),
                ):
                    plugin.main(["buildx", "build", "."])
        delegate.assert_not_called()
        self.capture.assert_not_called()

    def test_local_driver_and_saved_remote_context_are_rejected(self):
        self.capture.side_effect = ["default", "Driver: docker-container", "elsewhere"]
        for _ in range(2):
            with self.assertRaises(ValueError):
                plugin.main(["buildx", "b", "."])
        self.run.assert_not_called()

    def test_tag_failure_restores_an_overwritten_tag_and_removes_new_alias(self):
        commands = []

        def execute(args, **kwargs):
            commands.append(args[1:])
            if args[-1] == "third":
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0)

        self.run.side_effect = execute
        with (
            patch.object(
                plugin, "local_images", return_value=({"first": OTHER}, set())
            ),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            plugin.tag_results(REPO, dict.fromkeys(["first", "second", "third"], REF))
        backup = commands[0][-1]
        self.assertEqual(
            commands,
            [
                ["tag", "first", backup],
                ["tag", REF, "first"],
                ["tag", REF, "second"],
                ["tag", REF, "third"],
                ["image", "rm", "second"],
                ["tag", backup, "first"],
                ["image", "rm", backup],
            ],
        )

    def test_compose_resolved_subset_and_dependencies(self):
        for selected in (["app"], ["app", "base"]):
            plan = {
                "group": {"default": {"targets": selected}},
                "target": {
                    n: {"tags": [n], "output": ["type=docker"]} for n in selected
                },
            }
            plan["target"]["runtime-dependency"] = {
                "tags": ["never:published"],
                "output": ["type=docker"],
            }
            if "base" in selected:
                plan["target"]["app"]["contexts"] = {"parent": "target:base"}
            self.assertEqual(
                plugin.compose_plan(plan, "publish", "export"),
                {n: [n] for n in selected},
            )
            self.assertEqual(set(plan["target"]), set(selected))
            if "base" in selected:
                self.assertEqual(
                    plan["target"]["app"]["contexts"], {"parent": "target:base"}
                )
        plan["group"]["default"]["targets"].append("undefined")
        with self.assertRaisesRegex(ValueError, "resolved Compose"):
            plugin.compose_plan(plan, "publish", "export")

    def test_tag_failure_preserves_receipts(self):
        meta, iid = self.root / "meta", self.root / "iid"
        meta.write_bytes(b"old metadata")
        for preexisting in (False, True):
            if preexisting:
                iid.write_bytes(b"old id")

            def execute(args, **kwargs):
                if args[0] == plugin.BUILDX:
                    Path(args[args.index("--metadata-file") + 1]).write_text(
                        json.dumps(RECEIPT)
                    )
                elif args[:2] == ["docker", "tag"]:
                    raise subprocess.CalledProcessError(72, args)

            self.run.side_effect = execute
            self.capture.side_effect = [
                "default",
                "Driver: remote",
                json.dumps({"app:v1": REF}),
                "",
                json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
            ]
            with self.assertRaises(subprocess.CalledProcessError):
                plugin.main(
                    [
                        "build",
                        "--iidfile",
                        str(iid),
                        "--metadata-file",
                        str(meta),
                        "-t",
                        "app:v1",
                        ".",
                    ]
                )
            self.assertEqual(meta.read_bytes(), b"old metadata")
            self.assertEqual(
                iid.read_bytes() if iid.exists() else None,
                b"old id" if preexisting else None,
            )

    def test_parent_snapshot_waits_for_commit_or_rollback(self):
        name = "docker.io/library/parent:v1"
        new = REPO + "@" + OTHER
        flock = fcntl.flock
        tags = {}
        reader_started = Event()

        def snapshot(repository):
            copied = tags.copy()
            reader_started.set()  # Also lets the unlocked implementation finish.
            return copied, {REF, new}

        def observe_lock(fd, operation):
            if operation == fcntl.LOCK_SH:
                reader_started.set()
            flock(fd, operation)

        for final in (REF, new):
            tags[name] = new  # Writer has applied the first of its tags.
            reader_started.clear()
            with (
                self.subTest(final=final),
                ThreadPoolExecutor(1) as pool,
                patch.object(plugin, "local_images", side_effect=snapshot),
                patch.object(fcntl, "flock", side_effect=observe_lock),
            ):
                with plugin.tag_lock(fcntl.LOCK_EX):
                    reader = pool.submit(plugin.alias_policy, REPO)
                    self.assertTrue(reader_started.wait(timeout=5))
                    tags[name] = final
                (rule,) = reader.result(timeout=5)
                self.assertEqual(
                    rule["updates"]["identifier"], "docker-image://" + final
                )

    def test_alias_snapshots_can_share_the_lock(self):
        def snapshot(repository):
            # A second reader may enter, a writer may not.
            fcntl.flock(self.probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(self.probe, fcntl.LOCK_UN)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(self.probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return {}, set()

        with patch.object(plugin, "local_images", side_effect=snapshot):
            self.assertEqual(plugin.alias_policy(REPO), [])
        fcntl.flock(self.probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_reserved_local_repository_rejected_before_solving(self):
        plan = {
            "group": {"default": {"targets": ["web"]}},
            "target": {"web": {"output": ["type=docker"], "tags": [REPO]}},
        }
        for argv in (["build", "-t", REPO, "."], ["bake", "-f", "-"]):
            self.capture.side_effect = [
                "default",
                "Driver: remote",
                json.dumps({REPO + ":latest": REF}),
            ]
            with (
                patch.object(sys, "stdin", io.StringIO(json.dumps(plan))),
                self.assertRaisesRegex(ValueError, "reserved"),
            ):
                plugin.main(argv)
            self.run.assert_not_called()

    def test_neighboring_repositories_can_be_local_tags(self):
        names = [
            REPO + "-neighbor:v1",
            REPO + "/child:latest",
            "docker.io/library/dind:v1",
        ]
        self.capture.side_effect = [json.dumps(dict.fromkeys(names, REF))]
        self.assertEqual(plugin.output_tags(REPO, {"web": names}), {"web": names})

    def test_normalize_images_prefers_executable_node_bridge(self):
        node_bridge = self.root / "node-bridge"
        node_bridge.write_text("#!/bin/sh\n")
        node_bridge.chmod(0o755)
        guest_bridge = self.root / "guest-bridge"
        guest_bridge.write_text("#!/bin/sh\n")
        guest_bridge.chmod(0o755)
        aliases = {"app:v1": REF}
        normalized = {"docker.io/library/app:v1": REF}
        self.capture.side_effect = [json.dumps(normalized)]
        with (
            patch.object(plugin, "NODE_BRIDGE", str(node_bridge)),
            patch.object(plugin, "GUEST_BRIDGE", str(guest_bridge)),
        ):
            self.assertEqual(plugin.normalize_images(aliases), normalized)
        self.capture.assert_called_once_with(
            str(node_bridge),
            "--mode",
            "normalize-images",
            data=json.dumps(aliases),
        )

    def test_normalize_images_falls_back_to_guest_bridge(self):
        missing_bridge = self.root / "missing-bridge"
        non_exec_bridge = self.root / "non-exec-bridge"
        non_exec_bridge.write_text("#!/bin/sh\n")
        non_exec_bridge.chmod(0o644)
        aliases = {"app:v1": REF}
        normalized = {"docker.io/library/app:v1": REF}
        for candidate in (missing_bridge, non_exec_bridge):
            with self.subTest(candidate=candidate.name):
                self.capture.reset_mock()
                self.capture.side_effect = [json.dumps(normalized)]
                with patch.object(plugin, "NODE_BRIDGE", str(candidate)):
                    self.assertEqual(plugin.normalize_images(aliases), normalized)
                self.capture.assert_called_once_with(
                    plugin.GUEST_BRIDGE,
                    "--mode",
                    "normalize-images",
                    data=json.dumps(aliases),
                )
