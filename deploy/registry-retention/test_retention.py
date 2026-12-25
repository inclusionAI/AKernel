"""Disposable image retention state and Registry replay regressions."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from retention import Conflict, PublicationNotFound, Retention, server_handler


class RetentionTests(TestCase):
    def setUp(self):
        data = TemporaryDirectory()
        self.addCleanup(data.cleanup)
        root = Path(data.name)
        token = root / "token"
        token.write_text("fixture-token")
        self.database = root / "retention.sqlite"
        self.config = {
            "adx_origin": "https://api.example.test",
            "runner_token_file": str(token),
            "adx_token_file": str(token),
            "initial_slot": "a",
            "default_ttl_seconds": 30,
            "max_ttl_seconds": 120,
            "auto_delete": True,
            "registries": {
                slot: {
                    "origin": f"https://registry-{slot}.example.test",
                    "profile": f"managed-build-{slot}",
                    "repository_prefix": "builds",
                }
                for slot in ("a", "b")
            },
        }
        self.retention = Retention(self.config, self.database)
        self.clock = patch("retention.time.time", return_value=1000.0).start()
        self.addCleanup(patch.stopall)

    def publication(self, ttl=None):
        build = self.retention.begin(ttl)
        registry = self.retention.registries[build["profile"][-1]]
        repository = registry.authority + "/builds/" + "a" * 32 + "/service-0"
        reference = repository + "@sha256:" + "b" * 64
        tag = repository + ":" + build["tag"]
        self.retention.plan(build["id"], tag)
        with patch.object(registry, "resolve", return_value=reference):
            outcome = self.retention.commit(build["id"], reference)
        return build, reference, outcome["expires_at"]

    def dind_session(self, name, session=None, generation=1, first=None):
        state = {"id": "default-" + name, "generation": generation, "creation_generation": first or generation}
        with patch.object(self.retention, "observe", return_value=state):
            return self.retention.dind_session("default-" + name, session)["session"]

    def dind_publish(self, session, claim):
        reference = claim["tag"].split(":build-")[0] + "@sha256:" + "b" * 64
        with patch.object(self.retention.registries["a"], "resolve", return_value=reference):
            self.retention.dind_finish(session, claim["id"], reference)
        return reference

    def test_dind_one_writer_sliding_expiry_and_rebuild(self):
        self.config["max_ttl_seconds"] = 604800
        self.retention = Retention(self.config, self.database)
        r = self.retention
        key = "sha256:" + "a" * 64
        sessions = [self.dind_session(str(i)) for i in range(8)]
        start = threading.Barrier(len(sessions))

        def claim(session):
            start.wait(5)
            return r.dind_claim(session, key)

        with ThreadPoolExecutor(max_workers=len(sessions)) as workers:
            claims = list(workers.map(claim, sessions))
        self.assertEqual(claims.count({"wait": True}), 7)
        writer = next(i for i, item in enumerate(claims) if "tag" in item)
        build = claims[writer]
        other = sessions[writer - 1]
        with self.assertRaises(Conflict):
            r.dind_finish(other, build["id"])
        reference = self.dind_publish(sessions[writer], build)
        self.clock.return_value += 86399
        self.assertEqual(r.dind_claim(other, key)["reference"], reference)
        with r.database_session() as db:
            row = r.publication(db, build["id"])
            self.assertEqual((row["last_used_at"], row["expires_at"]), (87399, 173799))
        self.clock.return_value += 86400
        self.assertNotEqual(r.dind_claim(other, key)["tag"], build["tag"])
        self.assertEqual(r.candidates(), [])  # Expired, still mounted.

    def test_dind_snapshot_and_restored_member_protect_expired_image(self):
        r = self.retention
        source = self.dind_session("source")
        build = r.dind_claim(source, "")
        self.dind_publish(source, build)
        self.clock.return_value += 301
        r.dind_stop("default-source", source, 1)
        with patch.object(r, "observe", return_value=None), patch.object(
            r, "snapshot_data", return_value={
                "items": [{"state": "ready", "snapshotId": "s", "image": "other/root"}],
                "nextPageToken": "",
            }
        ):
            r.reconcile_dind()
        self.assertEqual(r.candidates(), [])
        self.dind_session("clone", source)
        with patch.object(r, "source_has_snapshot", return_value=False), patch.object(
            r, "observe", side_effect=lambda name: {} if name == "default-clone" else None
        ):
            self.clock.return_value += 301
            r.reconcile_dind()
        self.assertEqual(r.candidates(), [])
        r.dind_stop("default-clone", source, 1)
        with patch.object(r, "observe", return_value=None), patch.object(
            r, "source_has_snapshot", return_value=False
        ):
            self.clock.return_value += 301
            r.reconcile_dind()
        self.assertEqual([row["id"] for row in r.candidates()], [build["id"]])
        with self.assertRaises(Conflict):
            r.dind_claim(source, "")

    def test_dind_directory_loss_requires_worker_stop_even_after_restart(self):
        r = self.retention
        session = self.dind_session("lost", generation=3)
        self.assertEqual(self.dind_session("lost", generation=3), session)
        build = r.dind_claim(session, "")
        self.dind_publish(session, build)
        self.clock.return_value += 301
        r = Retention(self.config, self.database)
        with patch.object(r, "observe", return_value=None), patch.object(
            r, "source_has_snapshot", return_value=False
        ), patch.object(r.registries["a"], "delete") as delete:
            r.dind_stop("default-lost", session, 2)
            r.dind_stop("default-lost", session, 4, creation_generation=4)
            r.sweep(apply=True)
            delete.assert_not_called()
            self.assertEqual(r.status()["dind_awaiting_stop"], [
                {"instance": "default-lost", "creation_generation": 3, "assignment_generation": 3}
            ])
            r.dind_stop("default-lost", session, 3)
            r.dind_stop("default-lost", session, 3)
            r.reconcile_dind()
            self.assertEqual([row["id"] for row in r.candidates()], [build["id"]])

    def test_dind_sweep_cannot_remove_a_rejoin_during_snapshot_lookup(self):
        r = self.retention
        for name, first in (("replacement", 11), ("resume", 4)):
            session = self.dind_session(name, generation=4)
            identity = "default-" + name
            build = r.dind_claim(session, "")
            self.dind_publish(session, build)
            r.dind_stop(identity, session, 4)
            self.clock.return_value += 301

            def register_again(instance, reference):
                self.assertEqual(instance, identity)
                self.assertEqual(self.dind_session(name, session, 11, first), session)
                return False

            with patch.object(r, "observe", return_value=None), patch.object(
                r, "source_has_snapshot", side_effect=register_again
            ) as lookup:
                r.reconcile_dind()
                lookup.assert_called_once_with(identity, None)
            # A late replay must not release the paused clone's independent checkpoint.
            r.dind_stop(identity, session, 4, creation_generation=4)
            with patch.object(r, "observe", return_value=None), patch.object(
                r, "source_has_snapshot", return_value=False
            ):
                r.reconcile_dind()
                self.assertNotIn(build["id"], [row["id"] for row in r.candidates()])
                r.dind_stop(identity, session, 11, creation_generation=first)
                r.reconcile_dind()
                self.assertIn(build["id"], [row["id"] for row in r.candidates()])

    def test_dind_resume_observation_invalidates_stop_before_directory_loss(self):
        r = self.retention
        session = self.dind_session("move", generation=3)
        r.dind_stop("default-move", session, 3)
        state = {"generation": 5, "creation_generation": 3}
        with patch.object(r, "observe", return_value=state):
            r.reconcile_dind()
            with self.assertRaises(Conflict):
                r.dind_session("default-move", session, owner_generation=2, creation_generation=2)
        self.clock.return_value += 301
        with patch.object(r, "observe", return_value=None), patch.object(
            r, "source_has_snapshot", return_value=False
        ):
            r.reconcile_dind()
            self.assertEqual(r.status()["dind_awaiting_stop"][0]["assignment_generation"], 5)
            r.dind_stop("default-move", session, 5)
            r.reconcile_dind()
            with self.assertRaises(Conflict):
                r.dind_claim(session, "")

    def test_dind_upgrade_preserves_unknown_lifetime_across_name_reuse(self):
        r = self.retention
        session = self.dind_session("legacy")
        build = r.dind_claim(session, "")
        self.dind_publish(session, build)
        with r.database_session(write=True) as db:
            db.execute("DROP TABLE dind_members")
            db.execute("""CREATE TABLE dind_members(session TEXT, instance TEXT, retry_at INTEGER,
                       PRIMARY KEY(session,instance))""")
            db.execute("CREATE INDEX dind_retry ON dind_members(retry_at)")
            db.execute("INSERT INTO dind_members VALUES (?, 'default-legacy', 0)", (session,))
        self.retention = r = Retention(self.config, self.database)
        self.dind_session("legacy", session, generation=7)
        r.dind_stop("default-legacy", session, 7)
        self.clock.return_value += 301
        with patch.object(r, "observe", return_value=None), patch.object(
            r, "source_has_snapshot", return_value=False
        ):
            r.reconcile_dind()
        self.assertEqual(r.candidates(), [])
        self.assertEqual(r.status()["dind_awaiting_stop"], [
            {"instance": "default-legacy", "creation_generation": 0, "assignment_generation": 0}
        ])

    def test_interrupted_dind_push_reconciles_only_after_fencing(self):
        r = self.retention
        session = self.dind_session("interrupted")
        build = r.dind_claim(session, "sha256:" + "a" * 64)
        r.dind_finish(session, build["id"])
        r.switch("b")
        reference = build["tag"].split(":build-")[0] + "@sha256:" + "b" * 64
        with patch.object(r.registries["a"], "resolve", return_value=reference):
            r.seal("a")
        r.ready("a")
        self.clock.return_value += 121
        self.assertEqual([row["reference"] for row in r.candidates()], [reference])

    def test_dind_failed_or_lost_writer_does_not_block_retry(self):
        r = self.retention
        session = self.dind_session("build")
        key = "sha256:" + "c" * 64
        first = r.dind_claim(session, key)
        r.dind_finish(session, first["id"])
        second = r.dind_claim(session, key)
        self.assertNotEqual(first["id"], second["id"])
        self.clock.return_value += 1800
        retry = r.dind_claim(session, key)
        self.assertNotEqual(second["id"], retry["id"])
        self.dind_publish(session, second)
        self.assertEqual(r.dind_claim(session, key), {"wait": True})

    def test_release_shortens_only_the_named_publication_and_keeps_live_holds(self):
        _, reference, previous = self.publication()
        hold = self.retention.acquire(reference, "busy")["id"]
        self.retention.switch("b")
        _, other, other_expiry = self.publication()
        self.clock.return_value += 3
        released = self.retention.release(reference)
        self.assertLess(released["expires_at"], previous)
        self.clock.return_value += 5
        self.assertEqual(self.retention.release(reference), released)
        self.assertEqual(self.retention.candidates(), [])
        with self.assertRaises(Conflict):
            self.retention.acquire(reference, "new")
        self.retention.cancel(hold)
        self.assertEqual([r["reference"] for r in self.retention.candidates()], [reference])
        self.assertGreater(other_expiry, released["expires_at"])
        self.retention.acquire(other, "still-admitted")

    def test_release_racing_with_acquire_never_drops_an_admitted_hold(self):
        _, reference, _ = self.publication()
        start = threading.Barrier(2)

        def acquire():
            start.wait(5)
            try:
                return self.retention.acquire(reference, "consumer")["id"]
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(acquire)
            start.wait(5)
            self.retention.release(reference)
            hold = pending.result(timeout=5)
        self.assertEqual(bool(self.retention.candidates()), hold is None)
        if hold is not None:
            self.retention.cancel(hold)
        self.assertEqual(len(self.retention.candidates()), 1)

    def test_legacy_ledger_checks_known_owners_before_binding(self):
        _, reference, _ = self.publication()
        self.retention.acquire(reference, "known-instance")
        with self.retention.database_session(write=True) as db:
            db.execute("DROP TABLE ledger_owner")
        with self.assertRaisesRegex(ValueError, "different tenant"):
            Retention({**self.config, "tenant": "elsewhere"}, self.database)
        Retention(self.config, self.database)

    def test_only_an_exact_owned_receipt_can_be_released(self):
        _, reference, expiry = self.publication()
        registry = self.retention.registries["a"]
        for invalid in [reference.split("@")[0] + ":latest", "sha256:" + "b" * 64]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.retention.release(invalid)
        for unknown in [reference.replace(registry.authority, "outside.test"),
                        reference.replace("builds", "durable"), reference[:-1] + "c"]:
            with self.subTest(unknown=unknown), self.assertRaises(PublicationNotFound):
                self.retention.release(unknown)
        with self.retention.database_session() as db:
            self.assertEqual(db.execute("SELECT expires_at FROM publications").fetchone()[0], expiry)
        self.assertTrue(self.retention.scope(reference)["managed"])
        self.assertTrue(self.retention.scope(reference[:-1]+"c")["managed"])
        for alias in [registry.authority.upper(), registry.authority + ".:443"]:
            self.assertTrue(self.retention.scope(reference.replace(registry.authority, alias))["managed"])
        self.assertFalse(self.retention.scope(reference.replace(registry.authority, registry.authority + ":5000"))["managed"])
        self.assertFalse(self.retention.scope(reference.replace(registry.authority, "outside.test"))["managed"])

    def test_configured_namespace_and_writer_define_scope(self):
        self.config["registries"]["a"]["repository_prefix"] = "team/hub-builds"
        policy = Retention(self.config, self.database.with_name("scoped.sqlite"))
        build = policy.begin()
        authority = policy.registries["a"].authority
        base = f"{authority}/team/hub-builds"
        self.assertTrue(policy.scope(f"{base}/unexpected:latest")["managed"])
        self.assertFalse(policy.scope(f"{base}-durable/image:latest")["managed"])
        self.assertFalse(policy.scope(f"{authority}/builds/app:latest")["managed"])
        suffix = f"/{'b' * 32}/service-0:{build['tag']}"
        for tag in (f"{base}/unexpected:{build['tag']}", f"{authority}/builds{suffix}"):
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "scope"):
                policy.plan(build["id"], tag)
        policy.plan(build["id"], base + suffix)

    def test_repository_prefix_cannot_escape_the_publication_layout(self):
        for prefix in ("", "team//builds", "team/../builds", "team/dotted.builds", "z" * 256):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "repository_prefix"):
                self.config["registries"]["a"]["repository_prefix"] = prefix
                Retention(self.config, self.database.with_name("invalid.sqlite"))

    def test_repository_scope_is_bound_to_persisted_slot(self):
        self.config["registries"]["a"]["repository_prefix"] = "another-prefix"
        with self.assertRaisesRegex(ValueError, "durable state"):
            Retention(self.config, self.database)

    def test_existing_ledger_binds_only_the_scope_of_its_publications(self):
        _, reference, _ = self.publication()
        with self.retention.database_session(write=True) as db:
            db.execute("ALTER TABLE slots DROP COLUMN repository_prefix")
        self.config["registries"]["a"]["repository_prefix"] = "different-prefix"
        with self.assertRaisesRegex(ValueError, "scope"):
            Retention(self.config, self.database)
        self.config["registries"]["a"]["repository_prefix"] = "builds"
        reopened = Retention(self.config, self.database)
        self.assertTrue(reopened.scope(reference)["managed"])
        self.assertIn("id", reopened.acquire(reference, "reopened"))

    def test_observation_only_and_terminal_release(self):
        build, reference, _ = self.publication()
        observe = Retention({**self.config, "auto_delete": False}, self.database)
        expires = observe.release(reference)
        self.assertEqual(len(observe.sweep(apply=False)), 1)
        with self.assertRaisesRegex(ValueError, "disabled"):
            observe.sweep(apply=True)
        registry = self.retention.registries["a"]
        with patch.object(registry, "worklist", return_value=["sha256:" + "b" * 64]), patch.object(registry, "delete"):
            self.retention.sweep(apply=True)
        self.assertEqual(self.retention.release(reference), expires)
        with self.retention.database_session() as db:
            self.assertEqual(self.retention.publication(db, build["id"])["state"], "deleted")
        self.clock.return_value += self.retention.terminal_receipt_seconds + 1
        self.retention.prune_terminal()
        with self.assertRaises(PublicationNotFound):
            self.retention.release(reference)

    def test_slot_names_are_configurable_and_ledger_identity_survives_token_rotation(self):
        profiles = {slot: {**cfg, "profile": f"writer-{slot}"} for slot, cfg in self.config["registries"].items()}
        second = self.database.with_name("tenant.sqlite")
        config = {**self.config, "registries": profiles, "tenant": "test-team"}
        self.assertEqual(Retention(config, second).begin()["profile"], "writer-a")
        for change in ({"tenant": "other"}, {"adx_origin": "https://other.example.test"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "ledger owner"):
                Retention({**config, **change}, second)
        Retention(config, second)

    def test_ttl_policy_durable_and_idempotent(self):
        build, reference, expires = self.publication()
        self.assertEqual(expires, 1030)
        self.clock.return_value = 1200
        reopened = Retention(self.config, self.database)
        self.assertEqual(reopened.commit(build["id"], reference)["expires_at"], expires)
        self.retention = reopened
        self.retention.switch("b")
        self.assertEqual(self.publication(60)[2], 1260)
        for invalid in (0, -1, True, 1.5, "60", 121):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                reopened.begin(invalid)

    def test_live_and_uncertain_sandbox_protect_expired_image(self):
        _, reference, expires = self.publication()
        hold = self.retention.acquire(reference, "task-1")["id"]
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.retention.bind(hold, "default-task-1")
        self.clock.return_value = expires
        with self.assertRaises(Conflict):
            self.retention.acquire(reference, "task-2")
        with patch.object(self.retention, "observe", side_effect=OSError):
            self.assertEqual(self.retention.sweep(apply=False), [])
        self.clock.return_value += 61
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.assertEqual(self.retention.sweep(apply=False), [])
        self.clock.return_value += 61
        with patch.object(self.retention, "observe", return_value=None):
            self.assertEqual(self.retention.sweep(apply=False), [])
            self.assertEqual(self.retention.status()["awaiting_stop_confirmation"][0]["id"], hold)
            self.retention.finish(hold, "default-task-1")
            self.assertEqual(len(self.retention.sweep(apply=False)), 1)

    def test_stable_id_delete_can_only_identify_current_bound_holds(self):
        _, reference, _ = self.publication()
        held = self.retention.acquire(reference, "task")["id"]
        self.retention.acquire(reference, "task")
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.retention.bind(held, "default-task")
            self.assertEqual(self.retention.stop_holds("default-task", reference), {"holds": [held]})
            with self.assertRaises(Conflict):
                self.retention.stop_holds("default-task", reference + "0")
        with patch.object(self.retention, "observe", return_value=None), self.assertRaises(Conflict):
            self.retention.stop_holds("default-task", reference)
        with self.assertRaises(ValueError):
            self.retention.stop_holds("other-task", reference)

    def test_named_stop_fences_admission_and_acknowledges_only_same_assignment(self):
        _, ref, _ = self.publication()
        service = self.retention
        name, instance = "replay", "default-replay"
        owner, sibling, pending = [service.acquire(ref, name)["id"] for _ in range(3)]
        token, other = ("delete-" + c * 32 for c in "ab")
        observed = {"image": ref, "generation": 8, "status": "running"}
        with patch.object(service, "observe", return_value=observed):
            for hold in (owner, sibling):
                service.bind(hold, instance)
            service.protect_snapshots(instance, ref)
            service.stop_holds(instance, ref, hold=owner, stop_request=token)
            with self.assertRaisesRegex(Conflict, "stop .*progress"):
                service.acquire(ref, name)
            with self.assertRaisesRegex(Conflict, "stop .*progress"):
                service.stop_holds(instance, ref, hold=sibling, stop_request=other)
            service.cancel_stop(instance, other)
            with self.assertRaises(Conflict):
                service.acquire(ref, name)
            service.cancel_stop(instance, token)
            service.stop_holds(instance, ref, hold=owner, stop_request=token)
        reopened = Retention(self.config, self.database)
        self.assertEqual(reopened.status()["pending_stops"], [{
            "id": owner, "instance": instance, "assignment_generation": observed["generation"], "stop_request": token,
        }])
        with self.assertRaises(Conflict):
            reopened.acquire(ref, name)
        with self.assertRaisesRegex(Conflict, "another assignment"):
            reopened.finish(owner, instance, generation=9)
        reopened.finish(owner, instance, generation=8)
        replacement = reopened.acquire(ref, name)["id"]
        with patch.object(reopened, "observe", return_value={**observed, "generation": 9}):
            reopened.bind(replacement, instance)
            self.assertTrue(reopened.stop_holds(instance, ref, hold=sibling)["stopped"])
            with self.assertRaisesRegex(Conflict, "assignment changed"):
                reopened.stop_holds(instance, ref, hold=replacement, expected_generation=8)
            reopened.finish(owner, instance, generation=8)
            reopened.reconcile_holds()
        with reopened.database_session() as db:
            rows = {row["id"]: row for row in db.execute("SELECT * FROM holds")}
        self.assertEqual(set(rows), {pending, replacement})
        self.assertEqual(rows[pending]["bound"], 0)
        self.assertFalse(rows[replacement]["finished"])

    def test_holds_follow_only_the_original_lifetime_across_worker_recovery(self):
        _, ref, _ = self.publication()
        service, instance = self.retention, "default-job"
        owners = [service.acquire(ref, "job")["id"] for _ in range(2)]
        state = {"image":ref, "generation":8, "creation_generation":4, "status":"running"}
        with patch.object(service, "observe", return_value=state):
            for owner in owners:
                service.bind(owner, instance, owner_generation=8, creation_generation=4)
        token = "delete-" + "f"*32
        for unrelated in ({"generation":9,"creation_generation":9}, {"generation":9,"creation_generation":None}):
            with patch.object(service, "observe", return_value={**state, **unrelated}):
                with self.assertRaises(Conflict):
                    service.stop_holds(instance, ref, hold=owners[0], stop_request=token)
                with self.assertRaises(Conflict):
                    service.stop_holds(instance, ref, expected_generation=9, stop_request=token)
        resumed = {**state,"generation":9,"status":"failed"}
        with patch.object(service, "observe", return_value=resumed):
            for options in ({"hold":owners[0],"owner_generation":8,"creation_generation":4}, {"expected_generation":9}):
                receipt = service.stop_holds(instance, ref, stop_request=token, **options)
                self.assertEqual(set(receipt["holds"]), set(owners))
                self.assertEqual(receipt["generation"], 9)
                service.cancel_stop(instance, token)
            with self.assertRaises(Conflict):
                service.finish(owners[0], instance, generation=8)
            service.finish(owners[0], instance, generation=9)
        with patch.object(service, "observe", return_value=None):
            service.reconcile_holds()
        self.assertTrue(service.acquire(ref,"job")["id"])

    def test_late_old_worker_receipt_cannot_retire_a_resumed_lifetime(self):
        _, ref, _ = self.publication()
        service, instance = self.retention, "default-resume"
        hold = service.acquire(ref, "resume")["id"]
        initial = {"image":ref, "generation":8, "creation_generation":5, "status":"running"}
        with patch.object(service, "observe", return_value=initial):
            service.bind(hold, instance)
            service.stop_holds(instance,ref,hold=hold,stop_request="delete-"+"f"*32)
            service.finish(hold, instance, generation=8)
        with patch.object(service, "observe", return_value={**initial, "generation":9}):
            service.reconcile_holds()
            with self.assertRaises(Conflict):
                service.finish(hold, instance, generation=8)
            receipt = service.stop_holds(instance, ref, hold=hold, stop_request="delete-"+"a"*32)
            self.assertEqual((receipt["generation"], receipt["holds"]), (9, [hold]))

    def test_mixed_version_or_stale_observation_cannot_release_a_live_resumed_hold(self):
        _, ref, expiry = self.publication()
        service, instance = self.retention, "default-job"
        hold = service.acquire(ref, "job")["id"]
        initial = {"image": ref, "generation": 8, "creation_generation": 4, "status": "running"}
        with patch.object(service, "observe", return_value=initial):
            service.bind(hold, instance)
            service.finish(hold, instance, generation=8)
        self.clock.return_value = expiry + 1
        with patch.object(service, "observe", return_value={**initial, "generation": 9, "creation_generation": None}):
            service.reconcile_holds()
        with service.database_session(write=True) as db:
            stale = db.execute("SELECT h.*, ? AS reference FROM holds h WHERE id=?", (ref, hold)).fetchone()
            self.assertTrue(stale["finished"])
            service.reconcile_finished(db, stale, {**initial, "generation": 9})
            service.reconcile_finished(db, stale, None)
            current = db.execute("SELECT * FROM holds WHERE id=?", (hold,)).fetchone()
            self.assertEqual((current["finished"], current["assignment_generation"]), (0, 9))
        self.assertEqual(service.candidates(), [])

    def test_explicit_rollback_can_finish_only_its_own_unbound_reservation(self):
        _, ref, _ = self.publication()
        first, other = [self.retention.acquire(ref, "create")["id"] for _ in range(2)]
        observed = {"image": ref, "generation": 12, "status": "running"}
        with patch.object(self.retention, "observe", return_value=observed):
            with self.assertRaisesRegex(Conflict, "original creation assignment"):
                self.retention.stop_holds("default-create", ref, hold=first, stop_request="delete-"+"d"*32)
            self.retention.stop_holds("default-create", ref, hold=first, owner_generation=12,
                                      stop_request="delete-"+"d"*32)
            self.retention.cancel(first)
        self.retention.finish(first, "default-create", generation=12)
        with patch.object(self.retention, "observe", return_value=None):
            self.retention.reconcile_holds()
        with self.retention.database_session() as db:
            self.assertEqual([r["id"] for r in db.execute("SELECT * FROM holds")], [other])

    def test_reused_name_does_not_pin_deleted_checkpoints_forever(self):
        _, ref, _ = self.publication()
        h = self.retention.acquire(ref, "source")["id"]
        observed = {"image": ref, "generation": 3, "status": "running"}
        with patch.object(self.retention, "observe", return_value=observed):
            self.retention.bind(h, "default-source")
            self.retention.protect_snapshots("default-source", ref)
        self.retention.finish(h, "default-source", generation=3)
        with patch.object(self.retention, "observe", return_value={**observed, "generation": 4, "creation_generation": 4}):
            self.retention.reconcile_holds()
            for exists in (True, False):
                with patch.object(self.retention, "source_has_snapshot", return_value=exists):
                    self.retention.reconcile_snapshot_sources()
                self.assertEqual(bool(self.retention.status()["snapshot_sources"]), exists)
                self.clock.return_value += 65

    def test_api_credentials_are_scoped_to_route_and_rotate(self):
        token = self.database.parent / "api-token"
        token.write_text("tenant-token")
        policy = Retention({**self.config, "api_token_file": str(token)}, self.database)
        with ThreadingHTTPServer(("127.0.0.1", 0), server_handler(policy)) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            def post(path, credential, payload=None):
                client = HTTPConnection(*server.server_address, timeout=5)
                try:
                    client.request("POST", path, body=json.dumps(payload if payload is not None else {"reference": "alpine"}),
                                   headers={"Authorization": "Bearer " + credential})
                    response = client.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    client.close()
            try:
                route = "/api/akernel/v1/images/"
                self.assertEqual(post(route + "scope", "tenant-token"), (200, {"managed": False}))
                self.assertEqual(post(route + "scope", "fixture-token")[0], 401)
                self.assertEqual(post("/v1/scope", "tenant-token")[0], 401)
                self.assertEqual(post("/v1/scope", "fixture-token")[0], 200)
                session = self.dind_session("guest")
                stop = dict(environment_id="default-guest", session=session, generation=1)
                self.assertEqual(post(route + "dind-stop", session, stop)[0], 401)
                self.assertEqual(post("/v1/dind-stop", session, stop)[0], 401)
                self.assertEqual(len(policy.status()["dind_awaiting_stop"]), 1)
                self.assertEqual(post(route + "dind-stop", "tenant-token", stop)[0], 200)
                self.assertEqual(policy.status()["dind_awaiting_stop"], [])
                self.assertEqual(post(route + "release-hold", "tenant-token")[0], 404)
                _, ref, _ = self.publication()
                self.assertEqual(post(route + "release", "fixture-token", {"reference": ref})[0], 401)
                self.assertEqual(post(route + "release", "tenant-token", {"reference": ref})[0], 202)
                status, body = post(route + "release", "tenant-token", {"reference": ref[:-1] + "c"})
                self.assertEqual((status, body["code"]), (404, "IMAGE_NOT_FOUND"))
                token.write_text("rotated")
                self.assertEqual(post(route + "scope", "tenant-token")[0], 401)
                self.assertEqual(post(route + "scope", "rotated")[0], 200)
            finally:
                server.shutdown()
                worker.join()

    def test_lost_create_response_is_reconciled_without_guessing(self):
        _, reference, expires = self.publication()
        hold = self.retention.acquire(reference, "task-1")["id"]
        self.clock.return_value = expires
        with patch.object(self.retention, "observe", return_value=None):
            self.assertEqual(self.retention.sweep(apply=False), [])
        self.assertEqual(self.retention.status()["unconfirmed_holds"][0]["id"], hold)
        self.clock.return_value += 61
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.assertEqual(self.retention.sweep(apply=False), [])
        self.assertEqual(self.retention.status()["unconfirmed_holds"], [])
        self.clock.return_value += 61
        with patch.object(self.retention, "observe", return_value=None):
            self.assertEqual(self.retention.sweep(apply=False), [])
            self.retention.release_stopped(hold)
            self.assertEqual(len(self.retention.sweep(apply=False)), 1)

    def test_publication_repository_is_exclusive(self):
        _, reference, _ = self.publication()
        duplicate = self.retention.begin()
        tag = reference.split("@", 1)[0] + ":" + duplicate["tag"]
        with self.assertRaises(Conflict):
            self.retention.plan(duplicate["id"], tag)

    def test_absent_registry_tag_cannot_commit_without_a_digest(self):
        build = self.retention.begin()
        repository = "registry-a.example.test/builds/" + "a" * 32 + "/service-0"
        self.retention.plan(build["id"], repository + ":" + build["tag"])
        registry = self.retention.registries["a"]
        with (
            patch.object(registry, "resolve", return_value=None),
            self.assertRaises(ValueError),
        ):
            self.retention.commit(build["id"], None)

    def test_binding_checks_the_authoritative_instance_image(self):
        _, reference, _ = self.publication()
        hold = self.retention.acquire(reference, "task-1")["id"]
        with (
            patch.object(self.retention, "observe", return_value={"image": "legacy"}),
            self.assertRaises(Conflict),
        ):
            self.retention.bind(hold, "default-task-1")
        self.assertEqual(self.retention.status()["unconfirmed_holds"][0]["id"], hold)

    def test_retry_uses_persisted_manifest_worklist(self):
        build, reference, expires = self.publication()
        a = self.retention.registries["a"]
        self.clock.return_value = expires
        with (
            patch.object(a, "worklist", return_value=["sha256:" + "b" * 64]) as plan,
            patch.object(a, "delete", side_effect=[OSError("disconnect"), None]) as delete,
        ):
            self.retention.sweep(apply=True)
            self.clock.return_value += 61
            self.retention.sweep(apply=True)
        self.assertEqual(plan.call_count, 1)
        self.assertEqual(delete.call_count, 2)
        with self.retention.database_session() as db:
            self.assertEqual(self.retention.publication(db, build["id"])["state"], "deleted")

    def test_terminal_receipts_expire_in_batches_without_removing_live_state(self):
        self.config["terminal_receipt_seconds"] = 60
        self.retention = Retention(self.config, self.database)
        for _ in range(257):
            self.retention.cancel_build(self.retention.begin()["id"])
        deleted, _, expires = self.publication()
        self.clock.return_value = expires
        with (
            patch.object(self.retention.registries["a"], "worklist", return_value=["sha256:" + "b" * 64]),
            patch.object(self.retention.registries["a"], "delete"),
        ):
            self.retention.sweep(apply=True)
        self.retention.switch("b")
        live, reference, _ = self.publication()
        hold_id = self.retention.acquire(reference, "reader")["id"]
        pending = self.retention.begin()
        repo = self.retention.registries["b"].authority + "/builds/" + "c" * 32 + "/service-0"
        self.retention.plan(pending["id"], repo + ":" + pending["tag"])

        self.clock.return_value = 1059
        self.assertEqual(self.retention.prune_terminal(), 0)
        self.clock.return_value = 1060
        self.assertEqual(self.retention.prune_terminal(), 256)
        self.assertEqual(self.retention.prune_terminal(), 1)
        self.clock.return_value = expires + 60
        self.assertEqual(self.retention.prune_terminal(), 1)
        with self.retention.database_session() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM publications WHERE id=?", (deleted["id"],)).fetchone())
            self.assertEqual(self.retention.publication(db, pending["id"])["state"], "planned")
            self.assertEqual(self.retention.publication(db, live["id"])["state"], "published")
            self.assertIsNotNone(db.execute("SELECT 1 FROM holds WHERE id=?", (hold_id,)).fetchone())

    def test_migration_starts_terminal_grace_and_preserves_unconfirmed_abandonment(self):
        cancelled = self.retention.begin()
        self.retention.cancel_build(cancelled["id"])
        pending = self.retention.begin()
        repo = self.retention.registries["a"].authority + "/builds/" + "a" * 32 + "/service-0"
        self.retention.plan(pending["id"], repo + ":" + pending["tag"])
        self.retention.switch("b")
        with patch.object(self.retention.registries["a"], "resolve", return_value=None):
            self.retention.seal("a")
        with self.retention.database_session(write=True) as db:
            db.execute("DROP INDEX publication_terminal")
            db.execute("DROP INDEX publication_abandoned_gc")
            db.execute("ALTER TABLE publications DROP COLUMN terminal_at")
        self.config["terminal_receipt_seconds"] = 10
        self.clock.return_value = 5000
        self.retention = Retention(self.config, self.database)
        self.assertEqual(self.retention.prune_terminal(), 0)
        self.clock.return_value = 5010
        self.retention = Retention(self.config, self.database)
        self.assertEqual(self.retention.prune_terminal(), 1)
        with self.retention.database_session() as db:
            self.assertEqual(self.retention.publication(db, pending["id"])["state"], "abandoned")

    def test_switch_drains_old_publications_without_rebinding(self):
        stale = self.retention.begin()
        self.retention.switch("b")
        self.assertEqual(self.retention.begin()["profile"], "managed-build-b")
        with self.assertRaises(Conflict):
            self.retention.plan(
                stale["id"],
                "registry-a.example.test/builds/"
                + "f" * 32
                + "/service-0:"
                + stale["tag"],
            )
        with self.assertRaises(Conflict):
            self.retention.switch("a")
        self.retention.seal("a")
        with self.assertRaises(Conflict):
            self.retention.switch("a")
        self.retention.ready("a")
        self.retention.switch("a")
        self.assertEqual(self.retention.begin()["profile"], "managed-build-a")

    def test_only_authoritative_not_found_releases_a_hold(self):
        identity = "default-task"
        with patch("retention.request", return_value=(404, {}, b"{}")):
            with self.assertRaises(ValueError):
                self.retention.observe(identity)
        with patch(
            "retention.request",
            return_value=(
                404,
                {},
                b'{"error":{"code":"NOT_FOUND","environmentId":"default-task"}}',
            ),
        ):
            self.assertIsNone(self.retention.observe(identity))

    def test_slot_cannot_be_rebound_to_different_storage_origin(self):
        self.config["registries"]["a"]["origin"] = "https://elsewhere.example.test"
        with self.assertRaises(ValueError):
            Retention(self.config, self.database)

    def test_snapshot_survives_source_deletion_and_restore_holds_expired_image(self):
        build, reference, expires = self.publication()
        source = "default-task"
        hold = self.retention.acquire(reference, "task")["id"]
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.retention.bind(hold, source)
            self.clock.return_value = expires
            with self.assertRaises(Conflict):
                self.retention.acquire(reference, "new-consumer")
            self.retention.protect_snapshots(source, reference)
        self.retention.finish(hold, source)
        self.retention = Retention(self.config, self.database)
        with (
            patch.object(self.retention, "observe", return_value=None),
            patch.object(self.retention, "source_has_snapshot", return_value=True) as catalogue,
        ):
            self.assertEqual(self.retention.sweep(apply=False), [])
            catalogue.assert_called_once_with(source, reference)
        self.assertEqual(self.retention.status()["holds"], [])
        self.assertEqual(self.retention.status()["snapshot_sources"], [{"slot": "a", "count": 1}])
        with patch.object(self.retention, "snapshot_data", return_value={
            "snapshotId": "snapshot-1", "state": "ready", "image": reference,
        }):
            restore = self.retention.acquire(reference, "clone", snapshot_id="snapshot-1")["id"]
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.retention.bind(restore, "default-clone")
        self.clock.return_value += 61
        with (
            patch.object(self.retention, "observe", return_value=None),
            patch.object(self.retention, "source_has_snapshot", side_effect=OSError),
        ):
            self.assertEqual(self.retention.sweep(apply=False), [])
        self.assertEqual(self.retention.status()["snapshot_sources"], [{"slot": "a", "count": 1}])
        self.clock.return_value += 61
        with (
            patch.object(self.retention, "observe", return_value=None),
            patch.object(self.retention, "source_has_snapshot", return_value=False),
        ):
            self.assertEqual(self.retention.sweep(apply=False), [])
            self.assertEqual(self.retention.status()["snapshot_sources"], [])
            self.retention.finish(restore, "default-clone")
            self.assertEqual(self.retention.sweep(apply=False), [{
                "id": build["id"], "slot": "a", "reference": reference,
            }])

    def test_stale_snapshot_observation_cannot_remove_a_new_source_generation(self):
        _, reference, _ = self.publication()
        source = "default-task"
        hold = self.retention.acquire(reference, "task")["id"]
        with patch.object(self.retention, "observe", return_value={"image": reference}):
            self.retention.bind(hold, source)
            self.retention.protect_snapshots(source, reference)
        self.retention.finish(hold, source)

        def reused_source(*_):
            new_hold = self.retention.acquire(reference, "task")["id"]
            with patch.object(self.retention, "observe", return_value={"image": reference}):
                self.retention.bind(new_hold, source)
                self.retention.protect_snapshots(source, reference)
            self.retention.finish(new_hold, source)
            self.retention.reconcile_holds()
            return False

        with (
            patch.object(self.retention, "observe", return_value=None),
            patch.object(self.retention, "source_has_snapshot", side_effect=reused_source),
        ):
            self.retention.reconcile_holds()
            self.retention.reconcile_snapshot_sources()
        self.assertEqual(self.retention.status()["holds"], [])
        self.assertEqual(self.retention.status()["snapshot_sources"], [{"slot": "a", "count": 1}])


if __name__ == "__main__":
    main()
