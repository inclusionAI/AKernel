"""Exercise the public file stream against the installed ADX HTTP transport."""

import json
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
from adx_environment import ConnectionConfig, _transport
from adx_environment.filesystem import Filesystem as NativeFilesystem

from akernel_sdk._backends.adx import _FilesystemDriver
from akernel_sdk._backends.errors import (
    BackendOperationError,
    NotFoundException,
    TimeoutException,
)
from akernel_sdk.filesystem import Filesystem


@contextmanager
def file_server(error_body=None, *, metadata_events=None, idle_timeout=5):
    release = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request["action"])
            if metadata_events is not None:
                entered, resume = metadata_events
                entered.set()
                resume.wait()
            body = (
                error_body
                if error_body is not None
                else {
                    "name": "artifact",
                    "path": "/artifact",
                    "type": "file",
                    "size": 2,
                    "permissions": "600",
                    "modified_time": 0,
                }
            )
            payload = json.dumps(body).encode()
            try:
                self.send_response(400 if error_body is not None else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            requests.append("download")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"a")
            self.wfile.flush()
            release.wait(5)
            try:
                self.wfile.write(b"b")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    serving.start()
    try:
        with (
            httpx.Client(trust_env=False) as http,
            patch.object(_transport, "acquire_shared_http_client", return_value=http),
            patch.dict(
                "os.environ", {"ADX_DIRECT_DOWNLOAD_IDLE_TIMEOUT": str(idle_timeout)}
            ),
        ):
            native = _transport.EnvironmentClient(
                connection=ConnectionConfig(
                    server_address=f"127.0.0.1:{server.server_port}",
                    token="loopback-test",
                    use_tls=False,
                )
            )
            yield (
                Filesystem(_FilesystemDriver(NativeFilesystem(native, "test"))),
                requests,
            )
    finally:
        release.set()
        if metadata_events is not None:
            metadata_events[1].set()
        server.shutdown()
        server.server_close()
        serving.join(2)


class FileStreamHTTPTest(unittest.TestCase):
    def test_metadata_errors_preserve_missing_file_and_other_bad_requests(self):
        cases = [
            ({"error": "path not found: /missing"}, NotFoundException, None),
            (
                {"error": "missing", "error_code": "FILE_NOT_FOUND"},
                NotFoundException,
                "FILE_NOT_FOUND",
            ),
            (
                {"error": {"message": "missing", "code": "FILE_NOT_FOUND"}},
                NotFoundException,
                "FILE_NOT_FOUND",
            ),
            ({"error": "invalid request"}, BackendOperationError, None),
            ({"error": "path not found: /other"}, BackendOperationError, None),
            (
                {"error": "path not found: /missing", "error_code": "INVALID_PATH"},
                BackendOperationError,
                "INVALID_PATH",
            ),
        ]
        for body, expected_type, expected_code in cases:
            with self.subTest(body=body), file_server(body) as (files, requests):
                with files.stream_file("/missing", timeout=2) as stream:
                    with self.assertRaises(expected_type) as caught:
                        next(stream)
                    self.assertIs(type(caught.exception), expected_type)
                    self.assertEqual(caught.exception.status_code, 400)
                    self.assertEqual(caught.exception.code, expected_code)
                    self.assertEqual(caught.exception.__cause__.payload, body)
                    self.assertTrue(stream.closed)
                    self.assertFalse(stream.completed)
                self.assertEqual(requests, ["file.stat"])

    def test_copy_to_local_preserves_legacy_missing_file_error(self):
        body = {"error": "path not found: /missing"}
        with file_server(body) as (files, requests):
            with self.assertRaises(BackendOperationError) as caught:
                files.copy_to_local("/missing", "/unused-local-path")
            self.assertIs(type(caught.exception), BackendOperationError)
            self.assertEqual(caught.exception.status_code, 400)
            self.assertIsNone(caught.exception.code)
            self.assertEqual(caught.exception.__cause__.payload, body)
            self.assertEqual(requests, ["file.stat"])

    def test_consumer_wait_and_stalled_read_share_timeout_budget(self):
        for pause in (0.8, 1.1):
            with self.subTest(pause=pause), file_server() as (files, requests):
                with files.stream_file("/artifact", chunk_size=1, timeout=1) as stream:
                    started = time.monotonic()
                    self.assertEqual(next(stream), b"a")
                    time.sleep(pause)
                    read_started = time.monotonic()
                    with self.assertRaises(TimeoutException) as caught:
                        next(stream)
                    finished = time.monotonic()
                    self.assertEqual(caught.exception.code, "DOWNLOAD_TIMEOUT")
                    self.assertGreaterEqual(finished - started, 1)
                    # A stalled socket may retain the response's original read
                    # timeout. Also accept a transport that enforces it sooner.
                    self.assertLess(finished - read_started, 1.5 if pause < 1 else 0.5)
                    self.assertTrue(stream.closed)
                    self.assertFalse(stream.completed)
                self.assertEqual(requests, ["file.stat", "download"])

    def test_close_during_metadata_wait_preserves_incomplete_result(self):
        for timeout in (-1, 0.3):
            entered = threading.Event()
            resume = threading.Event()
            finished = threading.Event()
            results = []
            with (
                self.subTest(timeout=timeout),
                file_server(metadata_events=(entered, resume), idle_timeout=0.1) as (
                    files,
                    requests,
                ),
            ):
                stream = files.stream_file("/artifact", timeout=timeout)

                def consume(stream, results, finished):
                    try:
                        results.append(next(stream, None))
                    except Exception as error:
                        results.append(error)
                    finally:
                        finished.set()

                reader = threading.Thread(
                    target=consume, args=(stream, results, finished), daemon=True
                )
                reader.start()
                try:
                    self.assertTrue(entered.wait(2))
                    stream.close()
                    self.assertTrue(stream.closed)
                    self.assertFalse(stream.completed)
                    if timeout > 0:
                        self.assertTrue(finished.wait(1))
                    else:
                        # There is no bounded metadata wait with an unlimited
                        # budget; also accept transports that cancel sooner.
                        finished.wait(0.3)
                finally:
                    # Release the handler even if a reader is still inside
                    # file.stat, then join every reader owned by this test.
                    resume.set()
                    reader.join(2)
                    stream.close()
                self.assertFalse(reader.is_alive())
                self.assertEqual(results, [None])
                self.assertFalse(stream.completed)
                self.assertEqual(requests, ["file.stat"])
