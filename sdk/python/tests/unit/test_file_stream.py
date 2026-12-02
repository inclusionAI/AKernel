"""Public file streaming keeps lazy errors and explicit cleanup usable."""

import unittest
from unittest.mock import MagicMock

from adx_environment._transport import EnvironmentError as NativeError
from adx_environment._transport import EnvironmentHTTPError

from akernel_sdk._backends import adx
from akernel_sdk._backends.errors import (
    BackendOperationError,
    NotFoundException,
    TimeoutException,
)
from akernel_sdk.filesystem import Filesystem


class FileStreamTest(unittest.TestCase):
    def make_files(self, chunks):
        native = MagicMock()
        native.stream_file.return_value = chunks
        return Filesystem(adx._FilesystemDriver(native)), native

    def test_public_stream_forwards_options_and_closes_on_early_exit(self):
        closed = []

        def source():
            try:
                yield b"first"
                yield b"second"
            finally:
                closed.append(True)

        files, native = self.make_files(source())
        with files.stream_file("/output.zip", chunk_size=4096, timeout=600) as stream:
            self.assertEqual(next(stream), b"first")
        self.assertEqual(closed, [True])
        self.assertEqual(list(stream), [])
        native.stream_file.assert_called_once_with(
            "/output.zip", chunk_size=4096, timeout=600
        )

    def test_errors_during_iteration_are_normalized(self):
        failures = [
            (EnvironmentHTTPError(404, {}, "missing"), NotFoundException),
            (NativeError("budget", code="DOWNLOAD_TIMEOUT"), TimeoutException),
            (
                NativeError("short", code="INVALID_DOWNLOAD_RESPONSE"),
                BackendOperationError,
            ),
        ]
        for original, expected in failures:
            with self.subTest(error=type(original).__name__, code=original.code):

                def source(failure=original):
                    yield b"first"
                    raise failure

                files, _ = self.make_files(source())
                stream = files.stream_file("/output.zip")
                self.assertEqual(next(stream), b"first")
                with self.assertRaises(expected) as caught:
                    next(stream)
                self.assertIs(caught.exception.__cause__, original)
                self.assertEqual(caught.exception.code, original.code)

    def test_completion_state_is_forwarded(self):
        native_stream = MagicMock(completed=False)
        files, _ = self.make_files(native_stream)
        stream = files.stream_file("/output.zip")
        self.assertFalse(stream.completed)
        native_stream.completed = True
        self.assertTrue(stream.completed)

    def test_copy_timeout_retains_legacy_error_type(self):
        original = NativeError("budget", code="DOWNLOAD_TIMEOUT")
        files, native = self.make_files(None)
        native.copy_to_local.side_effect = original
        with self.assertRaises(BackendOperationError) as caught:
            files.copy_to_local("/output.zip", "/local/output.zip")
        self.assertIs(type(caught.exception), BackendOperationError)
        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(caught.exception.code, original.code)
