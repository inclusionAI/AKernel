# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the public SDK against AKernel's sandboxd-backed Ray service."""

import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx

from akernel_sdk import (
    Access,
    BackendOperationError,
    HttpReverseTunnel,
    Mount,
    NetworkPolicy,
    Rule,
    S3Config,
    TimeoutException,
)
from akernel_sdk._backends import registry
from akernel_sdk._backends.errors import (
    UnsupportedBackendFeatureError,
    UnsupportedCreationOption,
)
from akernel_sdk._client import Client
from akernel_sdk.sandbox import Sandbox

IMAGE = "docker.io/library/python:3.12-slim"
ID = "sb-0123456789abcdef012345"
ROOT = "/api/v1/sandboxes"
BOX = f"{ROOT}/{ID}"
EXEC = "ex-0123456789ab"


class RayBackendTest(unittest.TestCase):
    def setUp(self):
        self.profile = httpx.Response(200, json={"backend": "sandboxd", "version": 1})
        self.probes = []
        self.clients: list[httpx.Client] = []
        self.requests: list[httpx.Request] = []
        self.replies: list[tuple[str, str, httpx.Response | httpx.HTTPError]] = []
        env = {
            "AKERNEL_BACKEND": "ray",
            "AKERNEL_SERVER_ADDRESS": "https://ray.test:8443",
            "AKERNEL_TOKEN": "test-ray",
        }
        client = httpx.Client

        def mock_client(**options):
            http = client(transport=httpx.MockTransport(self.respond), **options)
            self.clients.append(http)
            self.addCleanup(http.close)
            return http

        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        for patcher in (
            patch.object(registry, "_selected_backend", registry._select_backend()),
            patch.object(registry, "_loaded_backend", None),
            patch.object(httpx, "Client", mock_client),
            patch.object(httpx, "post", side_effect=AssertionError("image retention")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def respond(self, request):
        if request.url.path == "/api/v1/akernel/sandboxd":
            self.assertEqual(request.method, "GET")
            self.assertNotIn("Authorization", request.headers)
            self.probes.append(request)
            return self.profile
        self.requests.append(request)
        self.assertTrue(self.replies, f"unexpected {request.method} {request.url}")
        method, path, response = self.replies.pop(0)
        self.assertEqual((request.method, request.url.path), (method, path))
        self.assertEqual(request.url.host, "ray.test")
        self.assertEqual(request.url.port, 8443)
        self.assertEqual(request.headers["Authorization"], "Bearer test-ray")
        self.assertNotIn("X-Auth", request.headers)
        if isinstance(response, httpx.HTTPError):
            raise response
        return response

    def reply(self, method, path, code=200, **body):
        self.replies.append((method, path, httpx.Response(code, json=body)))

    def create(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending", image=IMAGE)
        self.reply("GET", BOX, sandbox_id=ID, status="running", image=IMAGE)

    def test_generic_ray_never_receives_sandbox_requests(self):
        for status, body in (
            (404, {"detail": "Not Found"}),
            (200, {"status": "ok"}),
            (200, {"backend": "sandboxd", "version": 2}),
        ):
            self.profile = httpx.Response(status, json=body)
            for operation in (
                lambda: Sandbox(image=IMAGE, idle_timeout=0),
                lambda: Sandbox.kill_by_id(ID),
                lambda: Sandbox.get_info(sandbox_id=ID),
            ):
                with self.subTest(status=status, body=body, operation=operation):
                    with self.assertRaisesRegex(
                        UnsupportedBackendFeatureError, "sandboxd"
                    ):
                        operation()
        self.assertFalse(self.requests)
        self.assertEqual(len(self.probes), 9)

    def test_profile_timeout_precedes_submission(self):
        with patch.object(
            registry.load_backend().client,
            "send",
            side_effect=httpx.ReadTimeout("slow"),
        ):
            with self.assertRaises(TimeoutException) as caught:
                Sandbox(image=IMAGE, idle_timeout=0)
        self.assertEqual(caught.exception.outcome, "not_started")
        self.assertIsNone(caught.exception.operation_id)
        with patch("akernel_sdk._backends.ray.time") as clock:
            clock.monotonic.side_effect = [0, 1.1]
            with self.assertRaises(TimeoutException) as caught:
                Sandbox(image=IMAGE, idle_timeout=0, schedule_timeout=1)
        self.assertEqual(caught.exception.outcome, "not_started")
        self.assertIsNone(caught.exception.operation_id)
        self.assertFalse(self.requests)

    def test_physical_confirmation_is_rejected_before_delete(self):
        self.create()
        sandbox = Sandbox(image=IMAGE, idle_timeout=0)
        with self.assertRaisesRegex(UnsupportedBackendFeatureError, "physical"):
            sandbox.kill(require_confirmation=True)
        self.assertEqual([r.method for r in self.requests], ["POST", "GET"])
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        sandbox.kill()
        self.assertFalse(self.replies)

    def test_idle_reclamation_must_be_disabled_explicitly(self):
        for options in ({}, {"idle_timeout": 300}, {"idle_timeout": 1}):
            with self.assertRaisesRegex(UnsupportedCreationOption, "idle_timeout=0"):
                Sandbox(image=IMAGE, **options)
        self.assertFalse(self.requests or self.probes)

    def test_sandbox_lifecycle(self):
        self.create()
        self.reply("POST", BOX + "/execs", 202, exec_id=EXEC, status="running")
        self.reply(
            "GET",
            f"{BOX}/execs/{EXEC}",
            exec_id=EXEC,
            status="completed",
            exit_code=7,
            stdout="out",
            stderr="err",
        )
        path = "/tmp/a & b"
        data = b"\x00\xff"
        self.replies.extend(
            [
                ("PUT", BOX + "/files", httpx.Response(204)),
                ("GET", BOX + "/files", httpx.Response(200, content=data)),
            ]
        )
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")

        with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
            self.assertEqual(sandbox.id, ID)
            payload = json.loads(self.requests[0].content)
            self.assertEqual(payload["image"], IMAGE)
            self.assertIs(payload["rootless"], False)
            self.assertEqual(payload["network"], "none")
            self.assertNotIn("ttl_seconds", payload)
            resources = payload["resources"]
            self.assertEqual(resources["cpu_request"], 1)
            self.assertEqual(resources["cpu_limit"], 1)
            self.assertEqual(resources["memory_request_mb"], 4096)
            self.assertEqual(resources["memory_limit_mb"], 4096)
            result = sandbox.commands.run("exit 7")
            self.assertEqual(
                (result.exit_code, result.stdout, result.stderr), (7, "out", "err")
            )
            self.assertEqual(json.loads(self.requests[2].content)["shell"], "/bin/sh")
            self.assertGreater(float(self.requests[3].url.params["wait_seconds"]), 0)
            sandbox.files.write(path, data)
            self.assertEqual(sandbox.files.read(path, format="bytes"), data)
            self.assertEqual(self.requests[4].content, data)
            for request in self.requests[4:6]:
                self.assertEqual(request.url.params["path"], path)
        self.assertFalse(self.replies)

    def test_cpu_minimum_applies_to_the_effective_limit(self):
        for cpu, cpu_limit in ((9, 0), (1, 9)):
            with self.subTest(cpu=cpu, cpu_limit=cpu_limit):
                with self.assertRaisesRegex(UnsupportedCreationOption, "10 millicores"):
                    Sandbox(image=IMAGE, idle_timeout=0, cpu=cpu, cpu_limit=cpu_limit)
                self.assertFalse(self.requests)

        for cpu, cpu_limit in ((10, 0), (1, 10)):
            with self.subTest(cpu=cpu, cpu_limit=cpu_limit):
                self.create()
                self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
                with Sandbox(image=IMAGE, idle_timeout=0, cpu=cpu, cpu_limit=cpu_limit):
                    resources = json.loads(self.requests[-2].content)["resources"]
                    self.assertEqual(resources["cpu_request"], cpu / 1000)
                    self.assertEqual(resources["cpu_limit"], 0.01)

    def test_failure_message_survives_handle_and_by_id_queries(self):
        self.create()
        message = "Sandbox runtime stopped unexpectedly"
        for _ in range(2):
            self.reply("GET", BOX, sandbox_id=ID, status="error", error=message)
        self.reply("GET", BOX, sandbox_id=ID, status="error", error=None)
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0, cpu=500, memory=128) as sandbox:
            handle = sandbox.get_info()
            self.assertEqual((handle.cpu, handle.memory), (500, 128))
            for info in (handle, Sandbox.get_by_id(ID)):
                self.assertEqual(info.state, "failed")
                self.assertEqual(info.failure, {"message": message})
            self.assertIsNone(sandbox.get_info().failure)

    def test_label_limits_fail_before_dispatch(self):
        for labels, limit in (
            ({str(i): "" for i in range(17)}, "at most 16 labels"),
            ({"k" * 257: ""}, "keys must be 1-256 characters"),
            ({"key": "v" * 257}, "values must be at most 256 characters"),
        ):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(UnsupportedCreationOption, limit):
                    Sandbox(image=IMAGE, idle_timeout=0, labels=labels)
                self.assertFalse(self.requests)

    def test_labels_at_ray_limits_are_forwarded(self):
        labels = {str(i): "" for i in range(15)}
        labels["k" * 256] = "v" * 256
        self.create()
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0, labels=labels):
            self.assertEqual(json.loads(self.requests[0].content)["labels"], labels)

    def test_validation_errors_include_only_locations_and_messages(self):
        self.reply(
            "POST",
            ROOT,
            422,
            detail=[
                {
                    "loc": ["body", "labels"],
                    "msg": "at most 16 labels are allowed",
                    "input": {"env": {"TOKEN": "secret-value"}},
                },
                {"loc": ["body", "items", 0], "msg": "invalid item"},
                {"loc": ["body"], "msg": "invalid request"},
                {"loc": ["body"], "msg": "fourth error"},
            ],
        )
        with self.assertRaises(BackendOperationError) as caught:
            Sandbox(image=IMAGE, idle_timeout=0)
        self.assertEqual(caught.exception.status_code, 422)
        message = str(caught.exception)
        self.assertIn("Ray Sandbox HTTP 422: body.labels: at most 16 labels", message)
        self.assertIn("body.items.0: invalid item", message)
        self.assertNotIn("secret-value", message)
        self.assertNotIn("fourth error", message)

    def test_string_validation_detail_is_bounded(self):
        self.reply("POST", ROOT, 422, detail="invalid workdir " + "x" * 600)
        with self.assertRaises(BackendOperationError) as caught:
            Sandbox(image=IMAGE, idle_timeout=0)
        self.assertEqual(caught.exception.status_code, 422)
        message = str(caught.exception)
        self.assertIn("Ray Sandbox HTTP 422: invalid workdir", message)
        self.assertLessEqual(len(message), 500)

    def test_ambiguous_creates_retain_distinct_tokens_without_replay(self):
        self.replies.append(("POST", ROOT, httpx.ReadTimeout("lost response")))
        self.reply("POST", ROOT, 202, status="pending")
        tokens = set()
        for _ in range(2):
            with self.assertRaises(BackendOperationError) as caught:
                Sandbox(image=IMAGE, idle_timeout=0)
            token = json.loads(self.requests[-1].content)["client_token"]
            self.assertTrue(token)
            tokens.add(token)
            self.assertEqual(caught.exception.operation_id, token)
            self.assertEqual(caught.exception.outcome, "unknown")
            self.assertIsNone(caught.exception.environment_id)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(tokens), 2)

    def test_schedule_timeout_rolls_back_pending_create(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending")
        self.reply("GET", BOX, sandbox_id=ID, status="pending")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with patch("akernel_sdk._backends.ray.time") as clock:
            clock.monotonic.side_effect = lambda: 1.1 if len(self.requests) >= 2 else 0
            with self.assertRaises(TimeoutException) as caught:
                Sandbox(
                    image=IMAGE, idle_timeout=0, schedule_timeout=1, create_timeout=600
                )
        self.assertEqual(caught.exception.environment_id, ID)
        self.assertLessEqual(self.requests[1].extensions["timeout"]["read"], 1)
        self.assertFalse(self.replies)

    def test_schedule_timeout_accepts_queued_termination(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending")
        self.reply("GET", BOX, sandbox_id=ID, status="pending")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.replies.append(("GET", BOX, httpx.ReadTimeout("still pending")))
        with patch("akernel_sdk._backends.ray.time") as clock:
            clock.monotonic.side_effect = lambda: 1.1 if len(self.requests) >= 2 else 0
            with self.assertRaises(TimeoutException) as caught:
                Sandbox(
                    image=IMAGE, idle_timeout=0, schedule_timeout=1, create_timeout=600
                )
        self.assertEqual(caught.exception.environment_id, ID)
        self.assertFalse(caught.exception.cleanup_errors)
        self.assertEqual(
            [r.method for r in self.requests], ["POST", "GET", "DELETE", "GET"]
        )
        self.assertGreaterEqual(self.requests[2].extensions["timeout"]["read"], 60)
        self.assertLessEqual(self.requests[3].extensions["timeout"]["read"], 1)
        self.reply("GET", BOX, sandbox_id=ID, status="pending")
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")
        with patch("akernel_sdk._backends.ray.time.sleep"):
            self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertEqual([r.method for r in self.requests].count("DELETE"), 1)
        self.assertFalse(self.replies)

    def test_queued_rollbacks_retire_without_callers_revisiting_ids(self):
        previous = None
        for i in range(100):
            box_id = f"sb-{i:022x}"
            path = f"{ROOT}/{box_id}"
            if previous:
                self.reply("GET", previous, 404, error={"code": "sandbox_not_found"})
                previous = None
            self.reply("POST", ROOT, 202, sandbox_id=box_id, status="pending")
            self.replies.append(("GET", path, httpx.ReadTimeout("not scheduled")))
            self.reply("DELETE", path, sandbox_id=box_id, status="terminating")
            if i % 2 == 0:
                # This rollback will only finish after its constructor exits.
                self.reply("GET", path, sandbox_id=box_id, status="pending")
                previous = path
            else:
                self.reply("GET", path, sandbox_id=box_id, status="terminated")
            with self.assertRaises(TimeoutException) as caught:
                Sandbox(image=IMAGE, idle_timeout=0)
            self.assertFalse(caught.exception.cleanup_errors)
        self.assertFalse(registry.load_backend()._terminating)
        self.assertFalse(self.replies)

    def test_stalled_rollbacks_block_new_creates_without_evicting_claims(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending")
        self.replies.append(("GET", BOX, httpx.ReadTimeout("not scheduled")))
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, sandbox_id=ID, status="pending")
        with self.assertRaises(TimeoutException):
            Sandbox(image=IMAGE, idle_timeout=0)
        with patch("akernel_sdk._backends.ray._MAX_PENDING_TERMINATIONS", 1):
            self.reply("GET", BOX, sandbox_id=ID, status="pending")
            with self.assertRaises(BackendOperationError) as caught:
                Sandbox(image=IMAGE, idle_timeout=0)
            self.assertEqual(caught.exception.outcome, "not_started")
            self.reply("GET", BOX, sandbox_id=ID, status="terminated")
            self.assertTrue(Sandbox.kill_by_id(ID))
            self.create()
            self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
            Sandbox(image=IMAGE, idle_timeout=0).kill()
        self.assertFalse(self.replies)

    def test_image_pull_can_use_remaining_creation_budget(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending")
        self.reply("GET", BOX, sandbox_id=ID, status="pulling")
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0, schedule_timeout=1):
            self.assertEqual(self.requests[1].url.params["wait_seconds"], "0")
            self.assertGreater(self.requests[2].extensions["timeout"]["read"], 1)

    def test_placed_host_checking_resources_uses_creation_budget(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending")
        self.reply("GET", BOX, sandbox_id=ID, status="pending", image=IMAGE)
        self.reply("GET", BOX, sandbox_id=ID, status="running", image=IMAGE)
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with patch("akernel_sdk._backends.ray.time") as clock:
            clock.monotonic.side_effect = lambda: 2 if len(self.requests) >= 3 else 0
            with Sandbox(
                image=IMAGE, idle_timeout=0, schedule_timeout=1, create_timeout=61
            ):
                self.assertGreater(self.requests[2].extensions["timeout"]["read"], 1)

    def test_late_start_does_not_extend_creation_deadline(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending")
        self.reply("GET", BOX, sandbox_id=ID, status="pulling")
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with patch("akernel_sdk._backends.ray.time") as clock:
            clock.monotonic.side_effect = lambda: 62 if len(self.requests) >= 3 else 0
            with self.assertRaises(TimeoutException):
                Sandbox(
                    image=IMAGE, idle_timeout=0, schedule_timeout=1, create_timeout=61
                )
        self.assertFalse(self.replies)

    def test_failed_create_preserves_lookup_error_when_rollback_fails(self):
        self.reply("POST", ROOT, 202, sandbox_id=ID, status="pending", image=IMAGE)
        self.reply(
            "GET",
            BOX,
            503,
            error={"code": "sandbox_unavailable", "message": "boot lookup failed"},
        )
        self.reply("DELETE", BOX, 409, error={"code": "conflict", "message": "busy"})
        with self.assertRaises(BackendOperationError) as caught:
            Sandbox(image=IMAGE, idle_timeout=0)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(caught.exception.environment_id, ID)
        self.assertEqual(len(caught.exception.cleanup_errors), 1)
        self.assertFalse(self.replies)

    def test_unexpected_replay_never_takes_ownership(self):
        self.reply("POST", ROOT, 200, sandbox_id=ID, status="running")
        with self.assertRaises(BackendOperationError) as caught:
            Sandbox(image=IMAGE, idle_timeout=0)
        self.assertEqual(caught.exception.outcome, "unknown")
        self.assertIsNone(caught.exception.environment_id)
        self.assertEqual(len(self.requests), 1)

    def test_ambiguous_command_submission_is_not_replayed(self):
        self.create()
        with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
            for response in (
                httpx.ReadTimeout("lost acknowledgement"),
                httpx.Response(202, content=b"{"),
                httpx.Response(202, json={"status": "running"}),
                httpx.Response(408),
                httpx.Response(503, json={"error": {"code": "sandbox_unavailable"}}),
            ):
                with self.subTest(response=response):
                    self.replies.append(("POST", BOX + "/execs", response))
                    before = len(self.requests)
                    with self.assertRaises(BackendOperationError) as caught:
                        sandbox.commands.run("echo once >> /tmp/log")
                    self.assertEqual(len(self.requests), before + 1)
                    self.assertEqual(caught.exception.environment_id, ID)
                    self.assertIsNone(caught.exception.command_id)
                    self.assertEqual(caught.exception.outcome, "unknown")
            self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")

    def test_command_rejection_keeps_service_error(self):
        self.create()
        self.reply("POST", BOX + "/execs", 400, error={"code": "invalid_request"})
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
            with self.assertRaises(BackendOperationError) as caught:
                sandbox.commands.run("true", timeout=999999)
            self.assertEqual(caught.exception.status_code, 400)
            self.assertEqual(caught.exception.code, "invalid_request")
            self.assertEqual(caught.exception.environment_id, ID)
            self.assertIsNone(caught.exception.outcome)

    def test_command_poll_failure_keeps_identity_without_resubmission(self):
        self.create()
        self.reply("POST", BOX + "/execs", 202, exec_id=EXEC, status="running")
        self.reply("GET", f"{BOX}/execs/{EXEC}", 503)
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
            with self.assertRaises(BackendOperationError) as caught:
                sandbox.commands.run("echo once")
            self.assertEqual(caught.exception.command_id, EXEC)
            self.assertEqual(caught.exception.environment_id, ID)
            self.assertEqual(caught.exception.outcome, "unknown")

    def test_command_timeout_can_arrive_after_execution_deadline(self):
        self.create()
        self.reply("POST", BOX + "/execs", 202, exec_id=EXEC, status="running")
        self.reply("GET", f"{BOX}/execs/{EXEC}", exec_id=EXEC, status="running")
        self.reply("GET", f"{BOX}/execs/{EXEC}", exec_id=EXEC, status="timeout")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with (
            Sandbox(image=IMAGE, idle_timeout=0) as sandbox,
            patch("akernel_sdk._backends.ray.time") as clock,
        ):
            clock.monotonic.side_effect = lambda: 1.1 if len(self.requests) >= 4 else 0
            with self.assertRaises(TimeoutException) as caught:
                sandbox.commands.run("sleep 2", timeout=1)
            self.assertEqual(json.loads(self.requests[2].content)["timeout_seconds"], 1)
            self.assertEqual(caught.exception.command_id, EXEC)
            result = caught.exception.command_result
            assert result is not None
            self.assertEqual(result.status, "timeout")

    def test_delete_by_id_queues_after_describe_timeout(self):
        self.replies.append(("GET", BOX, httpx.ReadTimeout("still scheduling")))
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertEqual([r.method for r in self.requests], ["GET", "DELETE"])
        for request in self.requests:
            self.assertGreater(request.extensions["timeout"]["read"], 60)

    def test_slow_termination_is_observed_without_another_delete(self):
        self.reply("GET", BOX, sandbox_id=ID, status="pending")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("GET", BOX, 404, error={"code": "sandbox_not_found"})
        with patch("akernel_sdk._backends.ray.time.sleep"):
            self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertFalse(self.replies)

    def test_by_id_termination_prevents_context_exit_deleting_a_reused_id(self):
        self.create()
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0) as old:
            self.assertTrue(Sandbox.kill_by_id(old.id))
            self.create()
            replacement = Sandbox(image=IMAGE, idle_timeout=0)
        self.assertEqual([r.method for r in self.requests].count("DELETE"), 1)
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        replacement.kill()
        self.assertFalse(self.replies)

    def test_context_exit_resumes_queued_kill_after_poll_timeout(self):
        self.create()
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.replies.append(("GET", BOX, httpx.ReadTimeout("lost status")))
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")
        with (
            self.assertRaises(TimeoutException),
            Sandbox(image=IMAGE, idle_timeout=0) as sandbox,
        ):
            sandbox.kill()
        self.assertEqual(
            [r.method for r in self.requests], ["POST", "GET", "DELETE", "GET", "GET"]
        )
        self.assertFalse(self.replies)

    def test_context_exit_checks_status_after_lost_delete_reply(self):
        self.create()
        self.replies.append(("DELETE", BOX, httpx.ReadTimeout("lost reply")))
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
            with self.assertRaises(TimeoutException) as caught:
                sandbox.kill()
            self.assertEqual(caught.exception.outcome, "unknown")
            self.assertEqual(caught.exception.environment_id, ID)
        self.assertEqual(
            [r.method for r in self.requests], ["POST", "GET", "DELETE", "GET"]
        )
        self.assertFalse(self.replies)

    def test_ambiguous_delete_is_shared_by_handle_and_by_id_retries(self):
        for response in (
            httpx.ReadTimeout("lost reply"),
            httpx.Response(200, content=b"invalid"),
            httpx.Response(200, json={"sandbox_id": "other", "status": "terminated"}),
            httpx.Response(503, json={"error": {"code": "sandbox_unavailable"}}),
        ):
            with self.subTest(response=response):
                self.create()
                self.replies.append(("DELETE", BOX, response))
                self.reply("GET", BOX, 503, error={"code": "sandbox_unavailable"})
                self.reply("GET", BOX, sandbox_id=ID, status="terminated")
                with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
                    with self.assertRaises(BackendOperationError) as caught:
                        sandbox.kill()
                    self.assertEqual(caught.exception.outcome, "unknown")
                    with self.assertRaises(BackendOperationError) as poll:
                        Sandbox.kill_by_id(ID)
                    self.assertEqual(poll.exception.outcome, "unknown")
                    self.assertTrue(Sandbox.kill_by_id(ID))
                self.assertFalse(self.replies)

    def test_by_id_delete_observes_in_flight_handle_delete(self):
        self.create()
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")
        dispatched = threading.Event()
        release = threading.Event()
        respond = self.respond

        def delay_ack(request):
            response = respond(request)
            if request.method == "DELETE":
                dispatched.set()
                self.assertTrue(release.wait(timeout=5))
            return response

        with patch.object(self, "respond", delay_ack), ThreadPoolExecutor(1) as pool:
            sandbox = Sandbox(image=IMAGE, idle_timeout=0)
            deletion = pool.submit(sandbox.kill)
            try:
                self.assertTrue(dispatched.wait(timeout=5))
                self.assertTrue(Sandbox.kill_by_id(ID))
            finally:
                release.set()
            deletion.result(timeout=5)
        self.assertFalse(self.replies)

    def test_queued_kill_survives_by_id_retry_until_confirmation(self):
        self.create()
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, 503, error={"code": "sandbox_unavailable"})
        with Sandbox(image=IMAGE, idle_timeout=0) as sandbox:
            with self.assertRaises(BackendOperationError):
                sandbox.kill()
            self.reply("GET", BOX, sandbox_id=ID, status="running")
            self.reply("GET", BOX, 404, error={"code": "sandbox_not_found"})
            with patch("akernel_sdk._backends.ray.time.sleep"):
                self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertEqual([r.method for r in self.requests].count("DELETE"), 1)

        # Ray can reuse an ID after its previous actor is gone.
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertFalse(self.replies)

    def test_termination_requires_authoritative_confirmation(self):
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        for code, body in (
            (404, {"error": {"code": "other"}}),
            (200, {"sandbox_id": "other", "status": "terminated"}),
        ):
            with self.subTest(code=code):
                self.reply("GET", BOX, code, **body)
                with self.assertRaises(BackendOperationError):
                    Sandbox.kill_by_id(ID)
                self.assertFalse(self.replies)
        self.reply("GET", BOX, sandbox_id=ID, status="terminated")
        self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertEqual([r.method for r in self.requests].count("DELETE"), 1)

    def test_termination_polling_shares_delete_deadline(self):
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminating")
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        with patch("akernel_sdk._backends.ray.time") as clock:
            clock.monotonic.side_effect = lambda: (0, 0, 61, 71)[len(self.requests)]
            with self.assertRaises(TimeoutException) as caught:
                Sandbox.kill_by_id(ID)
        self.assertEqual(caught.exception.outcome, "unknown")
        self.assertLessEqual(self.requests[-1].extensions["timeout"]["read"], 9)
        self.assertFalse(self.replies)

    def test_delete_by_id_only_bypasses_known_actor_failures(self):
        for status, code in ((409, "unschedulable"), (503, "sandbox_unavailable")):
            self.reply("GET", BOX, status, error={"code": code})
            self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
            self.assertTrue(Sandbox.kill_by_id(ID))
        self.reply("GET", BOX, 404, error={"code": "sandbox_not_found"})
        self.assertFalse(Sandbox.kill_by_id(ID))
        for status in (404, 409, 503):
            self.reply("GET", BOX, status, error={"code": "other"})
            with self.assertRaises(BackendOperationError):
                Sandbox.kill_by_id(ID)
        self.assertFalse(self.replies)

    def test_child_uses_fresh_pool_without_closing_parent_pool(self):
        backend = registry.load_backend()
        self.reply("GET", BOX, sandbox_id=ID, status="running")
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with patch("akernel_sdk._backends.ray.os.getpid", return_value=-1):
            backend.close()
            self.assertTrue(Sandbox.kill_by_id(ID))
        self.assertEqual(len(self.clients), 2)
        self.assertFalse(self.clients[0].is_closed)
        self.assertFalse(self.replies)

    def test_invalid_ray_origins_fail_before_dispatch(self):
        for address in (
            "https://ray.test/tenant-a",
            "ray.test:8443/tenant-a",
            "https://user:secret@ray.test",
            "https://ray.test?token=secret",
            "https://ray.test#fragment",
            "ftp://ray.test",
            "https:///missing-host",
        ):
            with self.subTest(address=address):
                os.environ["AKERNEL_SERVER_ADDRESS"] = address
                with self.assertRaisesRegex(ValueError, "origin"):
                    Sandbox(image=IMAGE, idle_timeout=0)
                with self.assertRaisesRegex(ValueError, "origin"):
                    Client()
                with self.assertRaisesRegex(ValueError, "origin"):
                    Client(server_address=address)
                self.assertFalse(self.clients)
                self.assertFalse(self.requests)

    def test_environment_and_explicit_client_use_same_origin(self):
        for address, port in (
            ("http://ray.test", 80),
            ("ray.test", 443),
            ("http://ray.test:8181", 8181),
        ):
            os.environ["AKERNEL_SERVER_ADDRESS"] = address
            endpoint = registry._config_from_env().api_endpoint
            self.assertEqual(endpoint.port, port)
            for client in (Client(), Client(server_address=address)):
                config = client.Sandbox._bound_config
                assert config is not None
                self.assertEqual(config.api_endpoint, endpoint)

    def test_rejected_delete_can_be_retried_after_local_close(self):
        self.create()
        self.reply("DELETE", BOX, 403, error={"code": "forbidden"})
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        os.environ.update(AKERNEL_SERVER_ADDRESS="other.test", AKERNEL_TOKEN="other")
        client = Client(server_address="https://ray.test:8443", token="test-ray")
        sandbox = client.Sandbox(image=IMAGE, idle_timeout=0)
        sandbox.close()
        self.assertEqual(len(self.requests), 2)
        with self.assertRaises(BackendOperationError):
            sandbox.kill()
        sandbox.kill()
        self.assertFalse(self.replies)

    def test_cwd_sets_workdir_on_create(self):
        self.create()
        self.reply("DELETE", BOX, sandbox_id=ID, status="terminated")
        with Sandbox(image=IMAGE, idle_timeout=0, cwd="/work/dir"):
            payload = json.loads(self.requests[0].content)
            self.assertEqual(payload["workdir"], "/work/dir")

    def test_unsupported_options_fail_before_dispatch(self):
        for option, value in (
            ("image", None),
            ("runtime", "kata"),
            ("idle_timeout", 301),
            ("rootfs", S3Config("https://s3.example.org", "bucket", "root.img")),
            ("name", "named"),
            ("port_forwardings", [8080]),
            ("mounts", [Mount("/logs", host_path="/node/logs")]),
            ("reverse_tunnel", HttpReverseTunnel("localhost:8000")),
            ("detached", True),
            ("failover", True),
            ("inherit_entrypoint", True),
            ("node_id", "node-1"),
            ("xpu", "gpu:l20:1"),
            ("storage_mb", 1024),
            ("storage_limit_mb", 1024),
            ("access", Access(rules=[Rule.http("api.test", method="POST")])),
            ("network_policy", NetworkPolicy.block()),
            ("extra_config", {"debug": True}),
        ):
            with self.subTest(option=option):
                options = {"idle_timeout": 0, option: value}
                if option not in ("image", "rootfs"):
                    options["image"] = IMAGE
                reason = "runsc" if option == "runtime" else option
                with self.assertRaisesRegex(UnsupportedCreationOption, reason):
                    Sandbox(**options)
                self.assertFalse(self.requests)
