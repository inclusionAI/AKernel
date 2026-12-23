import fcntl
import io
import json
import os
import signal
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
THIRD = "sha256:" + "c" * 64
FOURTH = "sha256:" + "d" * 64
RECEIPT = {"containerimage.digest": DIGEST}


class _FakeDockerEngine:
    """Stateful in-memory Docker tag store for rollback regression tests."""

    def __init__(self, tags, refs):
        self.tags = dict(tags)
        self.refs = dict(refs)

    def local_images(self, repository):
        return (
            {
                name: value
                for name, value in self.tags.items()
                if not name.startswith("akernel-rollback:")
            },
            set(self.refs),
        )

    def backups(self):
        return [name for name in self.tags if name.startswith("akernel-rollback:")]

    def run(self, args, **kwargs):
        if args[:2] == ["docker", "tag"]:
            src, dst = args[2], args[3]
            if src in self.refs:
                self.tags[dst] = self.refs[src]
            elif src in self.tags:
                self.tags[dst] = self.tags[src]
            else:
                if kwargs.get("check"):
                    raise subprocess.CalledProcessError(1, args)
                return subprocess.CompletedProcess(args, 1)
            return subprocess.CompletedProcess(args, 0)
        if args[:3] == ["docker", "image", "rm"]:
            name = args[3]
            if name in self.tags:
                del self.tags[name]
                return subprocess.CompletedProcess(args, 0)
            return subprocess.CompletedProcess(args, 1)
        if args[:3] == ["docker", "image", "inspect"]:
            name = args[3]
            return subprocess.CompletedProcess(args, 0 if name in self.tags else 1)
        raise AssertionError(f"unexpected docker command: {args}")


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
            if args[:2] == ["docker", "tag"] and args[-1] == "third":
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
                ["image", "rm", "third"],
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

    def test_multi_tag_matrix_matches_rollback_invariants(self):
        app = "docker.io/library/app:v1"
        worker = "docker.io/library/worker:v1"
        ref_c = REPO + "@" + THIRD
        ref_d = REPO + "@" + FOURTH
        cases = [
            ("success", None, "C", "D"),
            ("http_400_before_write", subprocess.CalledProcessError, "A", "B"),
            ("sigint_before_write", KeyboardInterrupt, "A", "B"),
            ("sigint_after_write", KeyboardInterrupt, "A", "B"),
            ("write_applied_response_lost", subprocess.CalledProcessError, "A", "B"),
        ]
        for mode, expected_exc, expected_app, expected_worker in cases:
            with self.subTest(mode=mode):
                engine = _FakeDockerEngine(
                    {app: "A", worker: "B"}, {ref_c: "C", ref_d: "D"}
                )

                def execute(args, engine=engine, mode=mode, **kwargs):
                    if args == ["docker", "tag", ref_d, worker]:
                        if mode == "http_400_before_write":
                            raise subprocess.CalledProcessError(1, args)
                        if mode == "sigint_before_write":
                            raise KeyboardInterrupt()
                        if mode == "sigint_after_write":
                            engine.run(args, **kwargs)
                            raise KeyboardInterrupt()
                        if mode == "write_applied_response_lost":
                            engine.run(args, **kwargs)
                            raise subprocess.CalledProcessError(1, args)
                    return engine.run(args, **kwargs)

                self.run.side_effect = execute
                err = io.StringIO()
                with (
                    patch.object(
                        plugin, "local_images", side_effect=engine.local_images
                    ),
                    patch.object(sys, "stderr", err),
                ):
                    if expected_exc is None:
                        plugin.tag_results(REPO, {app: ref_c, worker: ref_d})
                    else:
                        with self.assertRaises(expected_exc):
                            plugin.tag_results(REPO, {app: ref_c, worker: ref_d})
                self.assertEqual(engine.tags.get(app), expected_app)
                self.assertEqual(engine.tags.get(worker), expected_worker)
                self.assertEqual(engine.backups(), [])
                self.assertEqual(err.getvalue(), "")

    def test_tag_rollback_retains_unverified_backup_on_restore_failure(self):
        app = "docker.io/library/app:v1"
        worker = "docker.io/library/worker:v1"
        ref_c = REPO + "@" + THIRD
        ref_d = REPO + "@" + FOURTH
        engine = _FakeDockerEngine({app: "A", worker: "B"}, {ref_c: "C", ref_d: "D"})
        worker_backup = None

        def execute(args, **kwargs):
            nonlocal worker_backup
            if args[:3] == ["docker", "tag", worker] and args[3].startswith(
                "akernel-rollback:"
            ):
                worker_backup = args[3]
            if args == ["docker", "tag", ref_d, worker]:
                engine.run(args, **kwargs)
                raise subprocess.CalledProcessError(1, args)
            if args[:2] == ["docker", "tag"] and args[3] == worker and args[2] != ref_d:
                return subprocess.CompletedProcess(args, 1)
            return engine.run(args, **kwargs)

        self.run.side_effect = execute
        err = io.StringIO()
        with (
            patch.object(plugin, "local_images", side_effect=engine.local_images),
            patch.object(sys, "stderr", err),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            plugin.tag_results(REPO, {app: ref_c, worker: ref_d})
        self.assertIsNotNone(worker_backup)
        self.assertEqual(engine.tags[app], "A")
        self.assertEqual(engine.tags[worker], "D")
        self.assertEqual(engine.backups(), [worker_backup])
        self.assertEqual(engine.tags[worker_backup], "B")
        self.assertIn(worker, err.getvalue())
        self.assertIn(worker_backup, err.getvalue())

    def test_tag_rollback_retains_unverified_backups_on_secondary_interrupt(self):
        app = "docker.io/library/app:v1"
        worker = "docker.io/library/worker:v1"
        ref_c = REPO + "@" + THIRD
        ref_d = REPO + "@" + FOURTH
        for interrupt_on in (worker, app):
            with self.subTest(interrupt_on=interrupt_on):
                engine = _FakeDockerEngine(
                    {app: "A", worker: "B"}, {ref_c: "C", ref_d: "D"}
                )
                created = {}

                def execute(
                    args,
                    engine=engine,
                    created=created,
                    interrupt_on=interrupt_on,
                    **kwargs,
                ):
                    if args[:2] == ["docker", "tag"] and args[3].startswith(
                        "akernel-rollback:"
                    ):
                        created[args[2]] = args[3]
                    if args == ["docker", "tag", ref_d, worker]:
                        engine.run(args, **kwargs)
                        raise subprocess.CalledProcessError(1, args)
                    if (
                        args[:2] == ["docker", "tag"]
                        and args[2].startswith("akernel-rollback:")
                        and args[3] == interrupt_on
                    ):
                        raise KeyboardInterrupt()
                    return engine.run(args, **kwargs)

                self.run.side_effect = execute
                err = io.StringIO()
                with (
                    patch.object(
                        plugin, "local_images", side_effect=engine.local_images
                    ),
                    patch.object(sys, "stderr", err),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    plugin.tag_results(REPO, {app: ref_c, worker: ref_d})
                expected_retained = (
                    [created[app], created[worker]]
                    if interrupt_on == worker
                    else [created[app]]
                )
                self.assertEqual(sorted(engine.backups()), sorted(expected_retained))
                for backup in expected_retained:
                    self.assertIn(backup, err.getvalue())

    def test_new_tag_inflight_failure_before_and_after_write(self):
        app = "docker.io/library/app:v1"
        new_tag = "docker.io/library/new:v1"
        ref_c = REPO + "@" + THIRD
        ref_d = REPO + "@" + FOURTH
        for mode in ("before_write", "after_write", "after_write_rm_fails"):
            with self.subTest(mode=mode):
                engine = _FakeDockerEngine({app: "A"}, {ref_c: "C", ref_d: "D"})

                def execute(args, engine=engine, mode=mode, **kwargs):
                    if args == ["docker", "tag", ref_d, new_tag]:
                        if mode != "before_write":
                            engine.run(args, **kwargs)
                        raise subprocess.CalledProcessError(1, args)
                    if mode == "after_write_rm_fails" and args == [
                        "docker",
                        "image",
                        "rm",
                        new_tag,
                    ]:
                        return subprocess.CompletedProcess(args, 1)
                    return engine.run(args, **kwargs)

                self.run.side_effect = execute
                err = io.StringIO()
                with (
                    patch.object(
                        plugin, "local_images", side_effect=engine.local_images
                    ),
                    patch.object(sys, "stderr", err),
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    plugin.tag_results(REPO, {app: ref_c, new_tag: ref_d})
                self.assertEqual(engine.tags[app], "A")
                self.assertEqual(engine.backups(), [])
                if mode == "after_write_rm_fails":
                    self.assertEqual(engine.tags.get(new_tag), "D")
                    self.assertIn(new_tag, err.getvalue())
                else:
                    self.assertNotIn(new_tag, engine.tags)
                    self.assertEqual(err.getvalue(), "")

    def test_backup_creation_failure_leaves_destinations_untouched(self):
        app = "docker.io/library/app:v1"
        worker = "docker.io/library/worker:v1"
        ref_c = REPO + "@" + THIRD
        ref_d = REPO + "@" + FOURTH
        for mode, exc_type in (
            ("before_write", subprocess.CalledProcessError),
            ("after_write", subprocess.CalledProcessError),
            ("interrupt", KeyboardInterrupt),
        ):
            with self.subTest(mode=mode):
                engine = _FakeDockerEngine(
                    {app: "A", worker: "B"}, {ref_c: "C", ref_d: "D"}
                )

                def execute(args, engine=engine, mode=mode, **kwargs):
                    if args[:3] == ["docker", "tag", worker] and args[3].startswith(
                        "akernel-rollback:"
                    ):
                        if mode == "after_write":
                            engine.run(args, **kwargs)
                        if mode == "interrupt":
                            raise KeyboardInterrupt()
                        raise subprocess.CalledProcessError(1, args)
                    return engine.run(args, **kwargs)

                self.run.side_effect = execute
                err = io.StringIO()
                with (
                    patch.object(
                        plugin, "local_images", side_effect=engine.local_images
                    ),
                    patch.object(sys, "stderr", err),
                    self.assertRaises(exc_type),
                ):
                    plugin.tag_results(REPO, {app: ref_c, worker: ref_d})
                self.assertEqual(engine.tags, {app: "A", worker: "B"})
                self.assertEqual(engine.backups(), [])
                self.assertEqual(err.getvalue(), "")

    def test_defer_signals_in_main_and_worker_threads(self):
        app = "docker.io/library/app:v1"
        worker = "docker.io/library/worker:v1"
        ref_c = REPO + "@" + THIRD
        ref_d = REPO + "@" + FOURTH

        # Main thread: SIGTERM delivered during rollback is deferred until
        # rollback and backup cleanup finish, then delivered to original handler.
        received = []
        previous_term = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous_term)
        signal.signal(signal.SIGTERM, lambda signum, _frame: received.append(signum))
        engine = _FakeDockerEngine({app: "A", worker: "B"}, {ref_c: "C", ref_d: "D"})
        signaled = False

        def execute_main(args, **kwargs):
            nonlocal signaled
            if args == ["docker", "tag", ref_d, worker]:
                raise subprocess.CalledProcessError(1, args)
            if (
                not signaled
                and args[:2] == ["docker", "tag"]
                and args[2].startswith("akernel-rollback:")
            ):
                signaled = True
                signal.raise_signal(signal.SIGTERM)
                self.assertEqual(received, [])
            return engine.run(args, **kwargs)

        self.run.side_effect = execute_main
        with (
            patch.object(plugin, "local_images", side_effect=engine.local_images),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            plugin.tag_results(REPO, {app: ref_c, worker: ref_d})
        self.assertEqual(received, [signal.SIGTERM])
        self.assertEqual(engine.tags, {app: "A", worker: "B"})
        self.assertEqual(engine.backups(), [])

        # Worker thread: signal registration is safely skipped.
        worker_engine = _FakeDockerEngine(
            {app: "A", worker: "B"}, {ref_c: "C", ref_d: "D"}
        )

        def execute_worker(args, **kwargs):
            if args == ["docker", "tag", ref_d, worker]:
                raise subprocess.CalledProcessError(1, args)
            return worker_engine.run(args, **kwargs)

        self.run.side_effect = execute_worker
        with (
            patch.object(
                plugin, "local_images", side_effect=worker_engine.local_images
            ),
            ThreadPoolExecutor(1) as pool,
        ):
            future = pool.submit(plugin.tag_results, REPO, {app: ref_c, worker: ref_d})
            with self.assertRaises(subprocess.CalledProcessError):
                future.result(timeout=5)
        self.assertEqual(worker_engine.tags, {app: "A", worker: "B"})
        self.assertEqual(worker_engine.backups(), [])

    def test_build_pull_skips_alias_policy_and_forwards_pull_flag(self):
        rule = {
            "action": "CONVERT",
            "selector": {
                "identifier": "docker-image://docker.io/library/busybox:latest",
                "matchType": "EXACT",
            },
            "updates": {"identifier": "docker-image://" + REF},
        }
        seen = {}

        def execute(args, **kwargs):
            if args[0] == plugin.BUILDX:
                seen["args"] = args
                seen["env"] = kwargs["env"]
                Path(args[args.index("--metadata-file") + 1]).write_text(
                    json.dumps(RECEIPT)
                )

        self.run.side_effect = execute
        self.capture.side_effect = [
            "default",
            "Driver: remote",
            json.dumps({"docker.io/library/app:v1": REF}),
            json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
        ]
        with patch.object(plugin, "alias_policy", return_value=[rule]) as policy:
            plugin.main(["buildx", "build", "--pull", "-t", "app:v1", "."])
        policy.assert_not_called()
        self.assertIn("--pull", seen["args"])
        self.assertNotIn("EXPERIMENTAL_BUILDKIT_SOURCE_POLICY", seen["env"])

    def test_compose_bake_all_pull_skips_alias_policy_and_preserves_pull(self):
        plan = {
            "group": {"default": {"targets": ["api", "worker"]}},
            "target": {
                "api": {"tags": ["api:v1"], "output": ["type=docker"], "pull": True},
                "worker": {
                    "tags": ["worker:v1"],
                    "output": ["type=docker"],
                    "pull": True,
                },
                "runtime-dep": {"tags": ["dep:v1"], "output": ["type=docker"]},
            },
        }
        written_plan = {}
        seen_env = {}

        def execute(args, **kwargs):
            if args[0] == plugin.BUILDX:
                written_plan.update(
                    json.loads(Path(args[args.index("--file") + 1]).read_text())
                )
                seen_env.update(kwargs["env"])
                Path(args[args.index("--metadata-file") + 1]).write_text(
                    json.dumps({"api": RECEIPT, "worker": RECEIPT})
                )

        self.run.side_effect = execute
        self.capture.side_effect = [
            "default",
            "Driver: remote",
            json.dumps({"docker.io/library/api:v1": REF}),
            json.dumps({"docker.io/library/worker:v1": REF}),
            json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
            json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
        ]
        with (
            patch.object(sys, "stdin", io.StringIO(json.dumps(plan))),
            patch.object(
                plugin,
                "alias_policy",
                side_effect=AssertionError("alias_policy should be skipped"),
            ),
            patch.object(plugin, "local_images", return_value=({}, set())),
        ):
            plugin.main(["bake", "-f", "-"])
        self.assertNotIn("EXPERIMENTAL_BUILDKIT_SOURCE_POLICY", seen_env)
        self.assertTrue(written_plan["target"]["api"]["pull"])
        self.assertTrue(written_plan["target"]["worker"]["pull"])
        self.assertEqual(set(written_plan["target"]), {"api", "worker"})

    def test_compose_bake_mixed_pull_depends_on_local_aliases(self):
        rule = {
            "action": "CONVERT",
            "selector": {
                "identifier": "docker-image://docker.io/library/busybox:latest",
                "matchType": "EXACT",
            },
            "updates": {"identifier": "docker-image://" + REF},
        }
        for other_target in (
            {"tags": ["worker:v1"], "output": ["type=docker"], "pull": False},
            {"tags": ["worker:v1"], "output": ["type=docker"]},
        ):
            base_plan = {
                "group": {"default": {"targets": ["api", "worker"]}},
                "target": {
                    "api": {
                        "tags": ["api:v1"],
                        "output": ["type=docker"],
                        "pull": True,
                    },
                    "worker": other_target,
                },
            }
            # Without local aliases, mixed pull targets proceed normally.
            with self.subTest(aliases=False, has_pull_key="pull" in other_target):
                written_plan = {}
                seen_env = {}

                def execute(
                    args, written=written_plan, recorded_env=seen_env, **kwargs
                ):
                    if args[0] == plugin.BUILDX:
                        written.update(
                            json.loads(Path(args[args.index("--file") + 1]).read_text())
                        )
                        recorded_env.update(kwargs["env"])
                        Path(args[args.index("--metadata-file") + 1]).write_text(
                            json.dumps({"api": RECEIPT, "worker": RECEIPT})
                        )

                self.run.reset_mock()
                self.run.side_effect = execute
                self.capture.side_effect = [
                    "default",
                    "Driver: remote",
                    json.dumps({"docker.io/library/api:v1": REF}),
                    json.dumps({"docker.io/library/worker:v1": REF}),
                    json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
                    json.dumps([{"Id": OTHER, "RepoDigests": [REF]}]),
                ]
                with (
                    patch.object(sys, "stdin", io.StringIO(json.dumps(base_plan))),
                    patch.object(plugin, "alias_policy", return_value=[]),
                    patch.object(plugin, "local_images", return_value=({}, set())),
                ):
                    plugin.main(["bake", "-f", "-"])
                self.assertNotIn("EXPERIMENTAL_BUILDKIT_SOURCE_POLICY", seen_env)
                self.assertTrue(written_plan["target"]["api"]["pull"])
                if "pull" in other_target:
                    self.assertFalse(written_plan["target"]["worker"]["pull"])
                else:
                    self.assertNotIn("pull", written_plan["target"]["worker"])

            # With local aliases, mixed pull targets fail closed before solving.
            with self.subTest(aliases=True, has_pull_key="pull" in other_target):
                self.run.reset_mock()
                self.run.side_effect = None
                self.capture.side_effect = [
                    "default",
                    "Driver: remote",
                    json.dumps({"docker.io/library/api:v1": REF}),
                    json.dumps({"docker.io/library/worker:v1": REF}),
                ]
                with (
                    patch.object(sys, "stdin", io.StringIO(json.dumps(base_plan))),
                    patch.object(plugin, "alias_policy", return_value=[rule]),
                    self.assertRaisesRegex(ValueError, "cannot mix pull"),
                ):
                    plugin.main(["bake", "-f", "-"])
                self.run.assert_not_called()

    def test_compose_plan_rejects_non_boolean_pull(self):
        for bad_pull in ("true", 1, 0, None, ["true"]):
            plan = {
                "group": {"default": {"targets": ["api"]}},
                "target": {
                    "api": {
                        "tags": ["api:v1"],
                        "output": ["type=docker"],
                        "pull": bad_pull,
                    }
                },
            }
            with (
                self.subTest(bad_pull=bad_pull),
                self.assertRaisesRegex(ValueError, "boolean"),
            ):
                plugin.compose_plan(plan, "repo:build", "export")
