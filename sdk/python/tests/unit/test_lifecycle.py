# Copyright (c) 2026 Ant Group Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Lifecycle ownership, authoritative state and filtered pagination regressions."""

import multiprocessing
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from adx_environment._transport import EnvironmentNotFound

from akernel_sdk import Sandbox, SandboxQuery, SandboxState
from akernel_sdk import sandbox as public
from akernel_sdk._addresses import Endpoint
from akernel_sdk._backends import adx, registry
from akernel_sdk._backends.adx import AdxBackend, _Session
from akernel_sdk._backends.base import BackendConfig, SandboxConnectSpec
from akernel_sdk._backends.errors import BackendOperationError
from akernel_sdk.types import SandboxInfo


class PublicLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.backend = MagicMock()
        self.session = MagicMock(id="sandbox-a")
        self.session.get_info.return_value = SandboxInfo(
            "sandbox-a", "running", 1000, 1024, "python"
        )
        self.backend.create.return_value = self.session
        self.backend.connect.return_value = self.session
        patcher = patch.object(public, "load_backend", return_value=self.backend)
        self.load = patcher.start()
        self.addCleanup(patcher.stop)

    def test_class_and_instance_identity_and_lookup(self):
        source = Sandbox()
        self.assertEqual(source.sandbox_id, source.id)
        self.assertEqual(source.get_info().sandbox_id, source.id)
        self.backend.get_sandbox.return_value = source.get_info()
        self.assertEqual(Sandbox.get_info("sandbox-a").id, source.id)
        self.assertEqual(Sandbox.get_by_id("sandbox-a").id, source.id)
        source.kill()

    def test_close_keeps_remote_and_owned_kill_after_close_deletes(self):
        source = Sandbox()
        source.close()
        source.close()
        self.session.terminate.assert_not_called()
        self.session.close.assert_called_once()
        source.kill()
        source.kill()
        self.session.terminate.assert_called_once()

    def test_detached_legacy_kill_and_explicit_remote_delete(self):
        source = Sandbox(detached=True)
        source.kill()
        self.session.terminate.assert_not_called()
        source.kill(delete_remote=True)
        source.kill(delete_remote=True)
        self.session.terminate.assert_called_once()

    def test_strict_stop_requires_worker_confirmation_even_for_a_durable_image(self):
        source = Sandbox()
        self.session.terminate.side_effect = [False, True]
        with self.assertRaisesRegex(BackendOperationError, "unconfirmed"):
            source.kill(require_confirmation=True)
        source.kill(require_confirmation=True)
        source.kill(require_confirmation=True)
        self.assertEqual(self.session.terminate.call_count, 2)
        self.session.terminate.assert_called_with(require_confirmation=True)

        previously_stopped = Sandbox()
        self.session.terminate.side_effect = None
        self.session.terminate.return_value = None
        previously_stopped.kill()
        with self.assertRaisesRegex(BackendOperationError, "unconfirmed"):
            previously_stopped.kill(require_confirmation=True)

    def test_remote_delete_error_is_retryable_after_local_close(self):
        source = Sandbox()
        self.session.terminate.side_effect = [BackendOperationError("unknown"), None]
        with self.assertRaises(BackendOperationError):
            source.kill()
        source.kill()
        self.assertEqual(self.session.terminate.call_count, 2)
        self.session.close.assert_called_once()

    def test_by_id_delete_preserves_named_delete_and_errors(self):
        self.backend.delete_sandbox.return_value = True
        self.assertTrue(Sandbox.kill("sandbox-a"))
        self.backend.delete_sandbox.assert_called_once_with("sandbox-a")
        Sandbox.delete(sandbox_id="sandbox-b")
        self.backend.delete_sandbox.assert_called_with("sandbox-b")
        Sandbox.delete("legacy-name")
        self.backend.delete_named.assert_called_once_with("legacy-name")
        with self.assertRaises(ValueError):
            Sandbox.delete("legacy-name", sandbox_id="sandbox-a")

    def test_pause_alias_and_unknown_outcomes_are_not_false(self):
        source = Sandbox()
        self.session.pause.side_effect = [True, False, BackendOperationError("unknown")]
        self.assertTrue(source.pause(timeout=42))
        self.assertFalse(source.beta_pause(timeout=42))
        with self.assertRaises(BackendOperationError):
            source.pause()
        self.assertEqual(self.session.pause.call_count, 3)
        source.close()
        with self.assertRaises(RuntimeError):
            source.pause()
        source.kill()

    def test_connect_never_creates_and_uses_fresh_facades(self):
        with Sandbox.connect("sandbox-a", cwd="/existing") as connected:
            self.assertEqual(connected.id, "sandbox-a")
            spec = self.backend.connect.call_args.args[0]
            self.assertEqual(spec.command_cwd, "/existing")
            self.session.files.make_dir.assert_not_called()
            self.backend.create.assert_not_called()
        self.session.terminate.assert_called_once()

    def test_attachment_binding_failure_must_not_delete_target(self):
        failure = BackendOperationError("metadata unavailable")
        self.session.get_info.side_effect = failure
        with self.assertRaises(BackendOperationError) as raised:
            Sandbox.connect("sandbox-a")
        self.assertIs(raised.exception, failure)
        self.session.terminate.assert_not_called()
        self.session.close.assert_called_once()
        self.assertEqual(failure.environment_id, "sandbox-a")

    @patch.dict(os.environ, AKERNEL_DIND_CACHE_URL="https://cache.test")
    @patch("akernel_sdk._ephemeral_images.Retention")
    def test_reconnect_registers_dind_after_lost_restore_and_retries_only_receipt(
        self, retention
    ):
        session = self.session
        session.assignment_generation, session.creation_generation = 7, 5
        session.files.exists.side_effect = lambda path: (
            path == "/run/akernel-dind-cache.json"
        )
        session.files.read.return_value = (
            '{"session":"family","url":"https://cache.test"}'
        )
        request = retention.return_value.request
        request.return_value = {"session": "family"}
        handle = Sandbox.connect("sandbox-a")
        request.assert_called_once_with(
            "dind-session",
            environment_id="sandbox-a",
            session="family",
            owner_generation=7,
            creation_generation=5,
        )
        session.files.write.assert_not_called()
        session.terminate.return_value = True
        session.stop_generation = 8  # Same lifetime after a cross-node resume.
        request.side_effect = [
            BackendOperationError("lost"),
            BackendOperationError("lost"),
            {},
        ]
        with self.assertRaisesRegex(BackendOperationError, "lost"):
            handle.kill()
        handle.kill()
        handle.kill()
        session.terminate.assert_called_once_with(require_confirmation=True)
        request.assert_called_with(
            "dind-stop",
            session="family",
            environment_id="sandbox-a",
            generation=8,
            creation_generation=5,
        )
        self.assertEqual(request.call_count, 4)

    @patch.dict(os.environ, AKERNEL_DIND_CACHE_URL="https://cache.test")
    @patch("akernel_sdk._ephemeral_images.Retention")
    def test_reconnect_dind_never_reports_an_unconfirmed_stop(self, retention):
        self.session.files.read.return_value = '{"session":"family"}'
        request = retention.return_value.request
        request.side_effect = BackendOperationError("register failed")
        with self.assertRaisesRegex(BackendOperationError, "register failed"):
            Sandbox.connect("sandbox-a")
        self.session.terminate.assert_not_called()
        request.side_effect = None
        request.return_value = {"session": "family"}
        handle = Sandbox.connect("sandbox-a")
        self.session.terminate.return_value = False
        with self.assertRaisesRegex(BackendOperationError, "unconfirmed"):
            handle.kill()
        self.assertEqual(request.call_count, 2)
        self.session.terminate.assert_called_once_with(require_confirmation=True)

    def test_lazy_pages_preserve_failed_cursor(self):
        info = SandboxInfo("sandbox-a", "paused", 1000, 1024, "python")
        self.backend.list_sandboxes.side_effect = [
            ([info], "next"),
            BackendOperationError("unavailable"),
            ([], None),
        ]
        query = SandboxQuery(state=[SandboxState.PAUSED])
        pages = Sandbox.list(query=query, limit=1)
        self.backend.list_sandboxes.assert_not_called()
        self.assertEqual(pages.next_items(), [info])
        with self.assertRaises(BackendOperationError):
            pages.next_items()
        self.assertEqual(pages.next_token, "next")
        self.assertEqual(pages.next_items(), [])
        self.assertFalse(pages.has_next)
        self.backend.list_sandboxes.assert_called_with(query, "next", 1)

    def test_validation_precedes_backend_access(self):
        for method, options in (
            (Sandbox.connect, {"sandbox_id": ""}),
            (Sandbox.connect, {"sandbox_id": "a", "timeout": 0}),
            (Sandbox.connect, {"sandbox_id": "a", "cwd": "relative"}),
            (Sandbox.connect, {"sandbox_id": "a", "detached": 1}),
            (Sandbox.list, {"limit": True}),
            (Sandbox.list, {"limit": 1001}),
            (Sandbox.list, {"query": {}}),
            (Sandbox.kill, {"sandbox_id": ""}),
        ):
            with (
                self.subTest(method=method, options=options),
                self.assertRaises((TypeError, ValueError)),
            ):
                method(**options)
        self.load.assert_not_called()


class NativeLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.backend = AdxBackend(
            BackendConfig(
                Endpoint("api.example", 443, "https", True),
                Endpoint("gateway.example", 443, "https", True),
                "test-only",
                True,
            )
        )

    def test_state_filter_fills_page_without_losing_server_cursor(self):
        requests = []
        pages = [
            {
                "items": [
                    {"id": "failed", "status": "failed"},
                    {"id": "paused", "status": "paused"},
                ],
                "nextPageToken": "one",
            },
            {"items": [{"id": "running", "status": "running"}], "nextPageToken": "two"},
            {"items": [{"id": "last", "status": "paused"}]},
        ]

        def respond(_client, request, **kwargs):
            requests.append(request)
            return httpx.Response(200, json=pages.pop(0), request=request)

        with patch.object(httpx.Client, "send", autospec=True, side_effect=respond):
            first, token = self.backend.list_sandboxes(SandboxQuery(), None, 2)
            second, end = self.backend.list_sandboxes(SandboxQuery(), token, 2)
        self.assertEqual([row.id for row in first], ["paused", "running"])
        self.assertEqual([row.id for row in second], ["last"])
        self.assertEqual(token, "two")
        self.assertIsNone(end)
        self.assertEqual([r.url.params["pageSize"] for r in requests], ["2", "1", "2"])
        self.assertEqual(requests[2].url.params["pageToken"], "two")

    def test_deleting_an_attached_temporary_image_by_id_reports_only_confirmed_stop(
        self,
    ):
        image = "registry.test/builds/" + "a" * 32 + "/service-0"
        image += "@sha256:" + "b" * 64
        for status in (200, 202, 404):
            with self.subTest(status=status):
                identity = f"default-task-{status}"
                client = MagicMock()
                client._http_error = adx.EnvironmentClient._http_error
                client.environment_info.return_value = {
                    "image": image,
                    "status": "failed", "generation": 7,
                }

                def stop(_url, *, headers, json, timeout, _status=status, _id=identity):
                    self.assertEqual(json, {"generation": 7})
                    return httpx.Response(
                        _status,
                        json={
                            "code": _status,
                            "data": {
                                "environmentId": _id,
                                "state": "deleted",
                                "generation": 7,
                                "resourcesHeld": False,
                                "requestId": headers["X-Request-Id"],
                            },
                        },
                    )

                client._http.post.side_effect = stop
                retention = MagicMock()
                retention.request.side_effect = [
                    {"holds": ["bound-before-delete"], "generation": 7}, {}
                ]
                with (
                    patch(
                        "akernel_sdk._backends.adx.EnvironmentClient",
                        return_value=client,
                    ),
                    patch(
                        "akernel_sdk._backends.adx.Retention.for_image",
                        return_value=retention,
                    ),
                ):
                    if status == 200:
                        self.assertTrue(self.backend.delete_sandbox(identity))
                        retention.request.assert_called_with(
                            "finish",
                            hold="bound-before-delete",
                            environment_id=identity, generation=7,
                        )
                    else:
                        with self.assertRaises(BackendOperationError) as pending:
                            self.backend.delete_sandbox(identity)
                        self.assertEqual(pending.exception.outcome, "unknown")
                        self.assertEqual(pending.exception.retry, "same_operation")
                        [(args, kwargs)] = retention.request.call_args_list
                        self.assertEqual(args, ("stop-holds",))
                        self.assertEqual(kwargs["environment_id"], identity)
                        self.assertEqual(kwargs["reference"], image)
                        self.assertEqual(
                            kwargs["stop_request"],
                            client._http.post.call_args.kwargs["headers"][
                                "X-Request-Id"
                            ],
                        )
                client.delete.assert_not_called()

    def test_durable_strict_stop_replays_after_directory_removal_or_replacement(self):
        for connect in (False, True):
            for replaced in (False, True):
                with self.subTest(connect=connect, replaced=replaced):
                    self.check_durable_stop_replay(connect, replaced)

    def check_durable_stop_replay(self, connect, replaced):
        image = "registry.test/durable:latest"
        identity = "default-job"
        native = MagicMock(id=identity, newly_created=True)
        native._assignment_generation = 7
        native._creation_generation = 5

        def start(spec):
            return _Session(native, spec, self.backend._connection)

        client = MagicMock()
        # The same sandbox has resumed on assignment 8 since create/connect.
        record = dict(
            image=image, status="running", generation=8, creation_generation=5
        )
        client.environment_info.return_value = record
        requests = []

        def stop(url, *, headers, json, timeout):
            requests.append((url, headers["X-Request-Id"], json["generation"]))
            if len(requests) == 1:
                if replaced:
                    client.environment_info.return_value = dict(
                        record, generation=9, creation_generation=9
                    )
                else:
                    client.environment_info.side_effect = EnvironmentNotFound("gone")
                raise httpx.ReadTimeout("stopped, response lost")
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "environmentId": identity,
                        "requestId": headers["X-Request-Id"],
                        "generation": 9 if len(requests) == 2 else 8,
                        "state": "deleted",
                        "resourcesHeld": False,
                    },
                },
            )

        client._http.post.side_effect = stop
        with (
            patch.object(public, "load_backend", return_value=self.backend),
            patch.object(self.backend, "create", side_effect=start),
            patch.object(self.backend, "connect", side_effect=start),
            patch.object(adx.Retention, "for_image", return_value=None),
            patch.object(adx, "EnvironmentClient", return_value=client),
            patch.object(adx.adx_environment.Environment, "delete") as ordinary,
        ):
            handle = Sandbox.connect(identity) if connect else Sandbox(image=image)
            with self.assertRaises(BackendOperationError) as timeout:
                handle.kill(require_confirmation=True)
            self.assertEqual(timeout.exception.outcome, "unknown")
            self.assertEqual(timeout.exception.retry, "same_operation")
            with self.assertRaisesRegex(
                BackendOperationError, "unconfirmed"
            ) as pending:
                # Even an ordinary retry must not delete a same-name replacement.
                handle.kill(require_confirmation=not replaced)
            self.assertEqual(pending.exception.outcome, "unknown")
            self.assertEqual(pending.exception.retry, "same_operation")
            handle.kill(require_confirmation=True)
            handle.kill(require_confirmation=True)
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests, [requests[0]] * 3)
        self.assertEqual(requests[0][2], 8)
        client.environment_info.assert_called_once_with(identity)
        client.delete.assert_not_called()
        ordinary.assert_not_called()

    def test_durable_strict_stop_revalidates_only_after_definitive_first_refusal(self):
        for connect in (False, True):
            for scenario in (
                "resume",
                "replacement",
                "lost_then_refused",
                "bare_409",
                "foreign_refusal",
                "explicit_404",
            ):
                with self.subTest(connect=connect, scenario=scenario):
                    self.check_durable_stop_refusal(connect, scenario)

    def check_durable_stop_refusal(self, connect, scenario):
        identity = "default-job"
        native = MagicMock(id=identity, newly_created=True)
        native._assignment_generation = 8
        native._creation_generation = 5
        client = MagicMock()
        client._http_error = adx.EnvironmentClient._http_error
        record = dict(
            image="test/durable", status="running", generation=8, creation_generation=5
        )
        client.environment_info.return_value = record
        requests = []

        def start(spec):
            return _Session(native, spec, self.backend._connection)

        def stop(url, *, headers, json, timeout):
            request_id = headers["X-Request-Id"]
            requests.append((json["generation"], request_id))
            if len(requests) == 1:
                client.environment_info.return_value = dict(
                    record,
                    generation=9,
                    creation_generation=9 if scenario == "replacement" else 5,
                )
                if scenario == "lost_then_refused":
                    raise httpx.ReadTimeout("response lost")
                if scenario == "bare_409":
                    return httpx.Response(409)
            if len(requests) == 1 or (
                len(requests) == 2 and scenario == "lost_then_refused"
            ):
                return httpx.Response(
                    404 if scenario == "explicit_404" else 409,
                    json={
                        "error": {
                            "outcome": "not_started",
                            "requestId": "other"
                            if scenario == "foreign_refusal"
                            else request_id,
                            "environmentId": identity,
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "state": "deleted",
                        "resourcesHeld": False,
                        "environmentId": identity,
                        "requestId": request_id,
                        "generation": json["generation"],
                    },
                },
            )

        client._http.post.side_effect = stop
        with (
            patch.object(public, "load_backend", return_value=self.backend),
            patch.object(self.backend, "create", side_effect=start),
            patch.object(self.backend, "connect", side_effect=start),
            patch.object(adx.Retention, "for_image", return_value=None),
            patch.object(adx, "EnvironmentClient", return_value=client),
            patch.object(adx.adx_environment.Environment, "delete") as ordinary,
        ):
            handle = (
                Sandbox.connect(identity) if connect else Sandbox(image=record["image"])
            )
            with self.assertRaises(BackendOperationError) as first:
                handle.kill(require_confirmation=True)
            if scenario == "foreign_refusal":
                self.assertEqual(first.exception.outcome, "unknown")
            if scenario == "replacement":
                with self.assertRaises(BackendOperationError):
                    handle.kill()
                self.assertEqual(len(requests), 1)
            else:
                if scenario == "lost_then_refused":
                    with self.assertRaises(BackendOperationError) as refused:
                        handle.kill(require_confirmation=True)
                    self.assertEqual(refused.exception.outcome, "unknown")
                handle.kill()
                handle.kill(require_confirmation=True)
                if scenario in {"resume", "explicit_404"}:
                    self.assertEqual([g for g, _ in requests], [8, 9])
                    self.assertNotEqual(requests[0][1], requests[1][1])
                else:
                    count = 3 if scenario == "lost_then_refused" else 2
                    self.assertEqual(requests, [requests[0]] * count)
            lookups = 2 if scenario in {"resume", "replacement", "explicit_404"} else 1
            self.assertEqual(client.environment_info.call_count, lookups)
            ordinary.assert_not_called()
            client.delete.assert_not_called()

    def test_created_handle_replays_reserved_stop(self):
        self.check_owner_stop_replay(restore=False)

    def test_restored_handle_replays_reserved_stop(self):
        self.check_owner_stop_replay(restore=True)

    def published_managed_image(self):
        # Run the shipped ledger and its SQLite schema in a temporary directory.
        retention_dir = (
            Path(__file__).resolve().parents[4] / "deploy/registry-retention"
        )
        with patch.object(sys, "path", [str(retention_dir), *sys.path]):
            from test_retention import Conflict, RetentionTests

        fixture = RetentionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        _, image, _ = fixture.publication()
        return fixture.retention, image, Conflict

    def check_owner_stop_replay(self, *, restore):
        service, image, Conflict = self.published_managed_image()
        record = {
            "image": image,
            "generation": 7,
            "creation_generation": 5,
            "status": "running",
        }
        service.observe = MagicMock(return_value=record)
        if restore:
            source = service.acquire(image, "source")["id"]
            service.bind(source, "default-source", 7, 5)
            service.protect_snapshots("default-source", image)
            service.snapshot_data = MagicMock(
                return_value={
                    "snapshotId": "saved",
                    "state": "ready",
                    "image": image,
                }
            )

        def request(action, **payload):
            return getattr(service, action.replace("-", "_"))(**payload)

        ledger = MagicMock()
        ledger.request.side_effect = request
        native = MagicMock(id="default-job", newly_created=True)
        native._assignment_generation = 7
        native._creation_generation = 5

        def start(spec):
            return _Session(native, spec, self.backend._connection)

        worker = MagicMock()

        def stop(url, *, headers, json, timeout):
            self.assertEqual(json, {"generation": 8})
            count = worker._http.post.call_count
            if count == 1:
                service.observe.return_value = None
                raise httpx.ReadTimeout("worker stopped; response lost")
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "environmentId": native.id,
                        "requestId": headers["X-Request-Id"],
                        "generation": 9 if count == 2 else 8,
                        "state": "deleted",
                        "resourcesHeld": False,
                    },
                },
            )

        worker._http.post.side_effect = stop
        with (
            patch.object(public, "load_backend", return_value=self.backend),
            patch.object(self.backend, "create", side_effect=start),
            patch.object(self.backend, "from_snapshot", side_effect=start),
            patch.object(self.backend, "snapshot_image", return_value=image),
            patch.object(adx.Retention, "for_image", return_value=ledger),
            patch.object(adx, "EnvironmentClient", return_value=worker),
        ):
            handle = (
                Sandbox.from_snapshot("saved", name="job")
                if restore
                else Sandbox(image=image, name="job")
            )
            record["generation"] = 8  # Same lifetime resumed on another assignment.
            for _ in range(2):
                with self.assertRaises(BackendOperationError) as pending:
                    handle.kill(require_confirmation=restore)
                self.assertEqual(pending.exception.outcome, "unknown")
                self.assertEqual(pending.exception.retry, "same_operation")
                with self.assertRaisesRegex(Conflict, "stop.*in progress"):
                    service.acquire(image, "job")
            handle.kill(require_confirmation=restore)
            handle.kill(require_confirmation=restore)
            self.assertTrue(service.acquire(image, "job")["id"])

        worker.environment_info.assert_not_called()
        acquire, bind, reservation, finish = ledger.request.call_args_list
        self.assertEqual(
            [c.args[0] for c in (acquire, bind, reservation, finish)],
            ["acquire", "bind", "stop-holds", "finish"],
        )
        self.assertEqual(reservation.kwargs["hold"], bind.kwargs["hold"])
        self.assertEqual(reservation.kwargs["owner_generation"], 7)
        self.assertEqual(reservation.kwargs["creation_generation"], 5)
        self.assertEqual(finish.kwargs["generation"], 8)
        self.assertEqual(worker._http.post.call_count, 3)
        for call in worker._http.post.call_args_list:
            self.assertEqual(
                call.kwargs["headers"]["X-Request-Id"],
                reservation.kwargs["stop_request"],
            )

    def test_kill_by_id_retries_receipt_before_looking_up_a_reused_name(self):
        lookup = MagicMock()
        lookup.environment_info.return_value = {
            "image": "registry.test/digest",
            "status": "running",
            "generation": 8,
        }
        ledger = MagicMock()
        busy = BackendOperationError("unavailable", status_code=503)
        ledger.request.side_effect = [
            {"generation": 8, "holds": ["held"]},
            busy,
            busy,
            {},
        ]
        with (
            patch.object(public, "load_backend", return_value=self.backend),
            patch("akernel_sdk._backends.adx.EnvironmentClient", return_value=lookup),
            patch("akernel_sdk._backends.adx.Retention.for_image", return_value=ledger),
            patch(
                "akernel_sdk._backends.adx._confirmed_delete", return_value=True
            ) as stop,
        ):
            with self.assertRaises(BackendOperationError):
                Sandbox.kill_by_id("tenant-job")
            lookup.environment_info.side_effect = EnvironmentNotFound("already gone")
            self.assertTrue(Sandbox.kill_by_id("tenant-job"))
            lookup.environment_info.assert_called_once_with("tenant-job")
            self.assertFalse(Sandbox.kill_by_id("tenant-job"))
        stop.assert_called_once()
        self.assertEqual(
            [c.args[0] for c in ledger.request.call_args_list],
            ["stop-holds", "finish", "finish", "finish"],
        )
        ledger.request.assert_called_with(
            "finish", hold="held", environment_id="tenant-job", generation=8
        )

    def test_kill_by_id_replays_ambiguous_stop_for_original_assignment(self):
        lookup = MagicMock()
        lookup.environment_info.return_value = {
            "image": "registry.test/digest",
            "status": "running",
            "generation": 8,
        }
        ledger = MagicMock()
        ledger.request.side_effect = [{"generation": 8, "holds": ["held"]}, {}]
        with (
            patch.object(registry, "_loaded_backend", self.backend),
            patch.object(adx, "EnvironmentClient", return_value=lookup),
            patch.object(adx.Retention, "for_image", return_value=ledger),
            patch.object(
                adx,
                "_confirmed_delete",
                side_effect=[TimeoutError("response lost"), True],
            ) as stop,
        ):
            with self.assertRaises(BackendOperationError):
                Sandbox.kill_by_id("tenant-job")
            lookup.environment_info.return_value = {
                "image": "replacement",
                "status": "running",
                "generation": 9,
            }
            self.assertTrue(Sandbox.kill_by_id("tenant-job"))
        lookup.environment_info.assert_called_once()
        first, retry = stop.call_args_list
        self.assertEqual(first.args, retry.args)
        self.assertIs(first.kwargs["replay"], False)
        self.assertIs(retry.kwargs["replay"], True)
        reservation, finish = ledger.request.call_args_list
        self.assertEqual(retry.args[2]["generation"], 8)
        self.assertEqual(retry.args[3], reservation.kwargs["stop_request"])
        self.assertEqual(
            finish.kwargs, dict(hold="held", environment_id="tenant-job", generation=8)
        )

    def test_kill_by_id_reuses_reservation_after_lost_ledger_response(self):
        lookup = MagicMock()
        lookup.environment_info.return_value = {
            "image": "registry.test/digest", "generation": 8, "status": "running",
        }
        ledger = MagicMock()
        ledger.request.side_effect = [
            BackendOperationError("lost response"),
            {"generation": 8, "holds": ["held"]}, {},
        ]
        with (
            patch.object(registry, "_loaded_backend", self.backend),
            patch.object(adx, "EnvironmentClient", return_value=lookup),
            patch.object(adx.Retention, "for_image", return_value=ledger),
            patch.object(adx, "_confirmed_delete", return_value=True) as stop,
        ):
            with self.assertRaises(BackendOperationError):
                Sandbox.kill_by_id("tenant-job")
            self.assertTrue(Sandbox.kill_by_id("tenant-job"))
        first, retry, finish = ledger.request.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(first.kwargs["expected_generation"], 8)
        self.assertEqual(finish.args, ("finish",))
        stop.assert_called_once()

    @unittest.skipUnless(
        "fork" in multiprocessing.get_all_start_methods(), "requires POSIX fork"
    )
    def test_kill_by_id_after_fork_observes_the_completed_parent_delete(self):
        ctx = multiprocessing.get_context("fork")
        parent_pid = os.getpid()
        delivering = threading.Event()
        allow_finish = threading.Event()
        parent_done = ctx.Event()

        def finish(*args, **kwargs):
            self.assertEqual(os.getpid(), parent_pid, "replayed a parent receipt")
            delivering.set()
            self.assertTrue(allow_finish.wait(10))
            return {}

        receipt = adx._ImageStopReceipt(
            MagicMock(request=finish), ("held",), "tenant-job", 8
        )

        def remote_delete(*args, **kwargs):
            return receipt if os.getpid() == parent_pid else False

        def retry_in_child():
            self.assertTrue(parent_done.wait(10))
            self.assertFalse(Sandbox.kill_by_id("tenant-job"))

        child = ctx.Process(target=retry_in_child)
        with (
            patch.object(registry, "_loaded_backend", self.backend),
            patch.object(adx, "_delete_by_id", remote_delete),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            parent = pool.submit(Sandbox.kill_by_id, "tenant-job")
            try:
                self.assertTrue(delivering.wait(10))
                # Exercise a fork while both a Future and its mutex are in use.
                with self.backend._local_deletes().lock:
                    child.start()
                allow_finish.set()
                self.assertTrue(parent.result(timeout=10))
                parent_done.set()
                child.join(timeout=5)
                self.assertEqual(child.exitcode, 0, "child delete failed or hung")
            finally:
                allow_finish.set()
                if child.is_alive():
                    child.kill()
                    child.join(timeout=5)

    def test_concurrent_first_deletes_in_a_child_share_one_state(self):
        parent_state = self.backend._local_deletes()
        constructor = adx._ByIdDeletes
        first_callers = threading.Barrier(2)

        def new_state():
            first_callers.wait(timeout=5)
            return constructor()

        with (
            patch.object(adx.os, "getpid", return_value=-1),
            patch.object(adx, "_ByIdDeletes", new_state),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(self.backend._local_deletes)
            second = pool.submit(self.backend._local_deletes)
            self.assertIs(first.result(timeout=5), second.result(timeout=5))
            self.assertIsNot(first.result(), parent_state)

    def test_connected_kill_retries_uncertain_stop_after_directory_removal(self):
        directory = MagicMock()
        directory.environment_info.return_value = {
            "image": "registry.test/image",
            "generation": 8,
            "status": "running",
        }
        native = MagicMock(id="tenant-job")
        native.commands.list.return_value = []
        ledger = MagicMock()
        ledger.request.side_effect = [{"generation": 8, "holds": ["held"]}, {}]
        with (
            patch.object(registry, "_loaded_backend", self.backend),
            patch.object(adx, "EnvironmentClient", return_value=directory),
            patch.object(adx._OwnedSandbox, "from_id", return_value=native),
            patch.object(adx.Retention, "for_image", return_value=ledger),
            patch.object(
                adx, "_confirmed_delete", side_effect=[TimeoutError(), False, True]
            ) as stop,
        ):
            handle = Sandbox.connect("tenant-job")
            with self.assertRaises(BackendOperationError):
                handle.kill()
            directory.environment_info.side_effect = EnvironmentNotFound("removed")
            with self.assertRaisesRegex(BackendOperationError, "not confirmed"):
                handle.kill()
            self.assertEqual(ledger.request.call_count, 1)
            handle.kill()
        first, second, third = stop.call_args_list
        self.assertEqual(first.args, second.args)
        self.assertEqual(second.args, third.args)
        self.assertIs(first.kwargs["replay"], False)
        self.assertIs(second.kwargs["replay"], True)
        self.assertIs(third.kwargs["replay"], True)
        reservation, finish = ledger.request.call_args_list
        self.assertEqual(first.args[3], reservation.kwargs["stop_request"])
        self.assertEqual(first.args[2]["generation"], 8)
        self.assertEqual(finish.args, ("finish",))
        self.assertEqual(
            finish.kwargs, dict(hold="held", environment_id="tenant-job", generation=8)
        )

    def test_managed_refusal_reports_the_outcome_of_the_whole_stop(self):
        # The decoder can synthesize error.request_id from the outgoing request.
        # Only an ID present on the wire can authorize cancellation.
        cases = (
            ("body echo", {"requestId": "match"}, None, True),
            ("header echo", {}, "match", True),
            (
                "all agree",
                {"requestId": "match", "operationId": "match"},
                "match",
                True,
            ),
            ("after timeout", {"requestId": "match"}, None, False),
            ("explicit unknown", {"requestId": "match"}, None, False),
            ("no IDs", {}, None, False),
            ("foreign request", {"requestId": "foreign"}, None, False),
            ("foreign header", {"requestId": "match"}, "foreign", False),
            ("foreign body", {"requestId": "foreign"}, "match", False),
            (
                "foreign operation",
                {"requestId": "match", "operationId": "foreign"},
                None,
                False,
            ),
            ("foreign operation without echo", {"operationId": "foreign"}, None, False),
            ("matching operation without echo", {"operationId": "match"}, None, False),
            (
                "foreign instance",
                {"requestId": "match", "environmentId": "foreign"},
                None,
                False,
            ),
            ("bare", {}, None, False),
        )
        for name, body_ids, header_id, cancelled in cases:
            with self.subTest(response=name):
                self.check_managed_stop_refusal(
                    name, body_ids, header_id, cancelled=cancelled
                )

    def check_managed_stop_refusal(self, name, body_ids, header_id, *, cancelled):
        service, image, Conflict = self.published_managed_image()
        sandbox_name = name.lower().replace(" ", "-")
        identity = "default-" + sandbox_name
        record = dict(
            image=image, generation=8, creation_generation=5, status="running"
        )
        service.observe = MagicMock(return_value=record)
        hold = service.acquire(image, sandbox_name)["id"]
        service.bind(hold, identity, 8, 5)
        ledger = MagicMock()
        ledger.request.side_effect = lambda action, **payload: getattr(
            service, action.replace("-", "_")
        )(**payload)
        client = MagicMock()
        client.environment_info.return_value = record
        client._http_error = adx.EnvironmentClient._http_error
        requests = []

        def stop(url, *, headers, json, timeout):
            request_id = headers["X-Request-Id"]
            requests.append((request_id, json["generation"]))
            if name == "after timeout" and len(requests) == 1:
                service.observe.return_value = None
                raise httpx.ReadTimeout("worker stopped; response lost")
            if len(requests) == (2 if name == "after timeout" else 1):
                if name == "bare":
                    return httpx.Response(403)
                ids = {"match": request_id, "foreign": "another-id"}
                error = {
                    "code": "PERMISSION_DENIED",
                    "outcome": "unknown"
                    if name == "explicit unknown"
                    else "not_started",
                    "retry": "never",
                    "requestForwarded": False,
                    "environmentId": identity,
                }
                error.update({key: ids[value] for key, value in body_ids.items()})
                return httpx.Response(
                    403,
                    json={"error": error},
                    headers={"X-Request-Id": ids[header_id]} if header_id else {},
                )
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "environmentId": identity,
                        "generation": 8,
                        "requestId": request_id,
                        "state": "deleted",
                        "resourcesHeld": False,
                    },
                },
            )

        client._http.post.side_effect = stop
        with (
            patch.object(public, "load_backend", return_value=self.backend),
            patch.object(adx, "EnvironmentClient", return_value=client),
            patch.object(adx.Retention, "for_image", return_value=ledger),
        ):
            if name == "after timeout":
                with self.assertRaises(BackendOperationError):
                    Sandbox.kill_by_id(identity)
            with self.assertRaises(adx.PermissionDeniedException) as raised:
                Sandbox.kill_by_id(identity)
            error = raised.exception
            self.assertEqual(error.status_code, 403)
            self.assertEqual(
                error.request_id,
                "another-id"
                if (body_ids.get("requestId") or header_id) == "foreign"
                else requests[-1][0],
            )
            if name != "bare":
                self.assertEqual(error.code, "PERMISSION_DENIED")
            if cancelled:
                self.assertEqual(error.outcome, "not_started")
                self.assertEqual(error.retry, "never")
                self.assertIs(error.request_forwarded, False)
                action = "cancel-stop"
            else:
                self.assertEqual(error.outcome, "unknown")
                self.assertEqual(error.retry, "same_operation")
                self.assertIsNone(error.request_forwarded)
                with self.assertRaisesRegex(Conflict, "stop.*in progress"):
                    service.acquire(image, sandbox_name)
                self.assertTrue(Sandbox.kill_by_id(identity))
                action = "finish"
            self.assertTrue(service.acquire(image, sandbox_name)["id"])
        self.assertEqual(
            [c.args[0] for c in ledger.request.call_args_list], ["stop-holds", action]
        )
        reservation = ledger.request.call_args_list[0].kwargs["stop_request"]
        self.assertEqual(requests, [(reservation, 8)] * len(requests))
        client.environment_info.assert_called_once_with(identity)

    def test_denied_stop_retries_only_cancellation_until_ledger_recovers(self):
        directory = MagicMock()
        directory.environment_info.return_value = {
            "image": "registry.test/image",
            "generation": 8,
            "status": "running",
        }
        ledger = MagicMock()
        unavailable = BackendOperationError("ledger unavailable", status_code=503)
        ledger.request.side_effect = [
            {"generation": 8, "holds": ["held"]},
            unavailable,
            unavailable,
            {},
        ]

        def deny(client, identity, record, request_id, *, replay):
            self.assertIs(replay, False)
            raise adx.EnvironmentHTTPError(
                403,
                {},
                "worker denied stop",
                request_id=request_id,
                environment_id=identity,
                code="PERMISSION_DENIED",
                outcome="not_started",
            )

        with (
            patch.object(registry, "_loaded_backend", self.backend),
            patch.object(adx, "EnvironmentClient", return_value=directory),
            patch.object(adx.Retention, "for_image", return_value=ledger),
            patch.object(adx, "_confirmed_delete", side_effect=deny) as stop,
        ):
            for status in (403, 503, 403):
                with self.assertRaises(BackendOperationError) as raised:
                    Sandbox.kill_by_id("tenant-job")
                self.assertEqual(raised.exception.status_code, status)
            stop.assert_called_once()
            directory.environment_info.assert_called_once()
            directory.environment_info.side_effect = EnvironmentNotFound("removed")
            self.assertFalse(Sandbox.kill_by_id("tenant-job"))
        reserve, first, second, third = ledger.request.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        self.assertEqual(first.args, ("cancel-stop",))
        self.assertEqual(first.kwargs["stop_request"], reserve.kwargs["stop_request"])

    def test_attached_managed_stop_replays_only_the_receipt_after_two_503s(self):
        spec = SandboxConnectSpec("tenant-job", 60, None, (), None, False)
        native = MagicMock(id="tenant-job")
        session = _Session(native, spec, self.backend._connection)
        session.assignment_generation = 8
        lookup = MagicMock()
        lookup.environment_info.return_value = {
            "image": "r.test/digest",
            "status": "failed",
            "generation": 8,
        }
        ledger = MagicMock()
        busy = BackendOperationError("ledger unavailable", status_code=503)
        ledger.request.side_effect = [
            {"generation": 8, "holds": ["first", "second"]},
            busy,
            busy,
            {},
            {},
        ]
        with (
            patch("akernel_sdk._backends.adx.EnvironmentClient", return_value=lookup),
            patch("akernel_sdk._backends.adx.Retention.for_image", return_value=ledger),
            patch(
                "akernel_sdk._backends.adx._confirmed_delete", return_value=True
            ) as stop,
        ):
            with self.assertRaises(BackendOperationError):
                session.terminate(require_confirmation=True)
            self.assertTrue(session.terminate(require_confirmation=True))
        self.assertEqual(lookup.environment_info.call_count, 1)
        stop.assert_called_once()
        self.assertEqual(
            [
                (c.kwargs["hold"], c.kwargs["generation"])
                for c in ledger.request.call_args_list[1:]
            ],
            [("first", 8), ("first", 8), ("first", 8), ("second", 8)],
        )

    def test_absent_and_forbidden_delete_are_distinct(self):
        for status in (404, 403):
            requests = []

            def respond(_client, request, _requests=requests, _status=status, **kwargs):
                _requests.append(request)
                return httpx.Response(
                    _status, json={"message": "missing or denied"}, request=request
                )

            with patch.object(httpx.Client, "send", autospec=True, side_effect=respond):
                if status == 404:
                    self.assertFalse(self.backend.delete_sandbox("absent"))
                else:
                    with self.assertRaises(BackendOperationError):
                        self.backend.delete_sandbox("forbidden")
            self.assertTrue(all(r.method == "GET" for r in requests))

    def test_connect_resumes_once_and_never_creates_or_deletes(self):
        control = MagicMock()
        control.environment_info.side_effect = [
            {"status": "paused"},
            {"status": "running"},
        ]
        native = MagicMock(id="sandbox-a")
        native.commands.list.return_value = []
        with (
            patch("akernel_sdk._backends.adx.EnvironmentClient", return_value=control),
            patch(
                "akernel_sdk._backends.adx._OwnedSandbox.from_id", return_value=native
            ),
            patch("akernel_sdk._backends.adx.time.sleep"),
        ):
            session = self.backend.connect(
                SandboxConnectSpec("sandbox-a", 60, None, (), None, False)
            )
        self.assertEqual(session.id, "sandbox-a")
        control.resume.assert_called_once_with("sandbox-a")
        control.delete.assert_not_called()
        native.close.assert_not_called()


if __name__ == "__main__":
    unittest.main()
