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

"""Run async sandbox operations from synchronous backend methods."""

import asyncio
import concurrent.futures
import logging
import threading
import time
from collections.abc import Coroutine
from typing import Any

from ray.experimental.sandbox.exceptions import SandboxError, SandboxTimeoutError


class BackgroundEventLoop:
    """A lazily started loop for one backend in one process.

    A stopped instance rejects new calls. A backend that restarts after shutdown
    or fork must use a fresh instance for its new clients.
    """

    def __init__(self, name: str):
        self.name = name
        self.loop = None
        self.thread = None
        self.draining = None
        self._lock = threading.Lock()
        self._closed = False
        self._background = set()

    def submit(
        self, coro: Coroutine, *, background: bool = False
    ) -> concurrent.futures.Future:
        """Schedule a coroutine. Give background work time to drain at shutdown."""
        with self._lock:
            if self._closed:
                coro.close()
                raise SandboxError(f"The {self.name} sandbox backend was shut down")
            if self.loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=loop.run_forever,
                    name=f"ray-{self.name.lower()}-backend",
                    daemon=True,
                )
                try:
                    thread.start()
                except RuntimeError:
                    loop.close()
                    coro.close()
                    raise
                self.loop, self.thread = loop, thread
                self.draining = asyncio.Event()
            future = asyncio.run_coroutine_threadsafe(coro, self.loop)
            if background:
                self._background.add(future)
        if background:
            # Register outside the lock: a completed future runs it immediately.
            future.add_done_callback(self._discard_background)
        return future

    def _discard_background(self, future):
        with self._lock:
            self._background.discard(future)

    async def wait_for_retry(self, seconds: float) -> None:
        """Wake pending cleanup retries when shutdown starts draining work."""
        if self.loop is not asyncio.get_running_loop() or self.draining.is_set():
            # Don't spin while the service is still finishing a late start.
            await asyncio.sleep(min(seconds, 0.2))
            return
        try:
            await asyncio.wait_for(self.draining.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def run(self, coro: Coroutine) -> Any:
        """Wait on the calling thread, cancelling the operation on timeout."""
        if threading.current_thread() is self.thread:
            coro.close()
            raise SandboxError(f"Cannot wait on the {self.name} event loop thread")
        future = self.submit(coro)
        try:
            return future.result()
        except (asyncio.TimeoutError, concurrent.futures.TimeoutError) as err:
            future.cancel()
            raise SandboxTimeoutError(f"{self.name} operation timed out") from err
        except concurrent.futures.CancelledError as err:
            raise SandboxError(
                f"The {self.name} sandbox backend was shut down during the call"
            ) from err

    def shutdown(self, timeout: float = 5.0) -> None:
        """Drain background work, close loop-bound resources, and cancel callers."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self.loop is None:
                return
            pending = list(self._background)
            self._background.clear()
        deadline = time.monotonic() + timeout
        if pending:
            self.loop.call_soon_threadsafe(self.draining.set)
            concurrent.futures.wait(pending, timeout=timeout)

        async def finish():
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            # Allow cancelled operations to reap subprocesses and drain pipes.
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(finish(), self.loop).result(
                max(deadline - time.monotonic(), 0.1)
            )
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            logging.getLogger(__name__).warning("Timed out draining guest operations")
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(max(deadline - time.monotonic(), 0.1))
        if not self.thread.is_alive():
            self.loop.close()
