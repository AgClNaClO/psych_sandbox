"""Shared model request slots and payload-free, per-HTTP-attempt telemetry."""
from __future__ import annotations

import asyncio
import errno
import os
import time
import weakref
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .artifacts import runtime_root


current_request: ContextVar[RequestTiming | None] = ContextVar("request_timing", default=None)


@dataclass
class _LocalLimits:
    shared: asyncio.Semaphore
    scoring: asyncio.Semaphore


# The loop keeps the limits alive while requests are outstanding. Weak values
# avoid retaining a closed loop via a semaphore that has previously blocked.
_local_limits: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


class RequestSlots:
    """One pool per project across models, endpoints and worker processes.

    Locks belong to open handles, so cancellation and process exit release them.
    Credentials are neither stored nor used to split a user's model allowance.
    """

    def __init__(self, limit: int, *, scoring: bool = False):
        project = Path(__file__).resolve().parents[2]
        self.directory = runtime_root(project) / ".model-request-slots" / "shared"
        self.limit = limit
        self.scoring = scoring

    @asynccontextmanager
    async def acquire(self):
        key = (asyncio.get_running_loop(), self.directory, self.limit)
        limits = _local_limits.get(key)
        if limits is None:
            limits = _LocalLimits(asyncio.Semaphore(self.limit), asyncio.Semaphore(self.limit))
            _local_limits[key] = limits
        # A candidate can fan out into dozens of independent scale requests.
        # Admit only one pool's worth at a time so the next dialogue turn can
        # join the FIFO. Scoring alone can still occupy every HTTP slot.
        admission = limits.scoring if self.scoring else nullcontext()
        async with admission, limits.shared:
            self.directory.mkdir(parents=True, exist_ok=True)
            while True:
                for index in range(self.limit):
                    lock_path = self.directory / f"{index}.lock"
                    handle = None
                    try:
                        handle = lock_path.open("a+b")
                        handle.seek(0, 2)
                        if not handle.tell():
                            handle.write(b"0")
                            handle.flush()
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        if handle is not None:
                            handle.close()
                        if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} and getattr(exc, "winerror", None) not in {5, 32, 33}:
                            raise
                        continue
                    try:
                        yield
                    finally:
                        try:
                            handle.seek(0)
                            if os.name == "nt":
                                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                            else:
                                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                        finally:
                            handle.close()
                    return
                await asyncio.sleep(0.025)


@dataclass
class RequestTiming:
    slots: RequestSlots
    started: float = field(default_factory=time.monotonic)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    queue_seconds: float = 0.0
    response_seconds: float = 0.0
    retry_wait_seconds: float = 0.0
    last_finished: float | None = None

    def begin_attempt(self, started: float) -> None:
        if self.last_finished is not None:
            # Includes SDK and outer backoff, plus preparation between attempts.
            self.retry_wait_seconds += started - self.last_finished

    def finish_attempt(self, queued: float, sending: float | None, **metadata) -> None:
        finished = time.monotonic()
        queue = (sending if sending is not None else finished) - queued
        response = finished - sending if sending is not None else 0.0
        self.queue_seconds += queue
        self.response_seconds += response
        self.last_finished = finished
        self.attempts.append({
            "index": len(self.attempts) + 1,
            "sent": sending is not None,
            "queue_seconds": queue, "response_seconds": response, **metadata,
        })

    def summary(self) -> dict:
        total = time.monotonic() - self.started
        sent = sum(attempt["sent"] for attempt in self.attempts)
        return {
            "total_seconds": total, "queue_seconds": self.queue_seconds,
            "response_seconds": self.response_seconds,
            "retry_wait_seconds": self.retry_wait_seconds,
            "overhead_seconds": max(0.0, total - self.queue_seconds
                                    - self.response_seconds - self.retry_wait_seconds),
            "http_attempts": sent,
            "retries": max(0, sent - 1), "attempts": self.attempts,
        }


def instrumented_http_client(**kwargs):
    """Keep SDK defaults and retries, timing each actual HTTP send separately."""
    from openai import DefaultAsyncHttpxClient

    class InstrumentedClient(DefaultAsyncHttpxClient):
        async def send(self, request, **options):
            timing = current_request.get()
            if timing is None:
                return await super().send(request, **options)
            queued = time.monotonic()
            timing.begin_attempt(queued)
            sending = None
            metadata: dict[str, Any] = {"outcome": "cancelled"}
            try:
                async with timing.slots.acquire():
                    sending = time.monotonic()
                    response = await super().send(request, **options)
                    metadata = {
                        "outcome": "success" if response.status_code < 400 else "error",
                        "status_code": response.status_code,
                    }
                    return response
            except Exception as exc:
                metadata = {"outcome": "error", "error_type": type(exc).__name__}
                raise
            finally:
                timing.finish_attempt(queued, sending, **metadata)

    return InstrumentedClient(**kwargs)
