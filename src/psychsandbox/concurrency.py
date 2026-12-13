"""Ordered async results with cancellation that drains every child task."""
from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar


T = TypeVar("T")
U = TypeVar("U")


DEFAULT_MODEL_CONCURRENCY = 3


def model_concurrency(requested: int | None = None) -> int:
    raw = os.getenv("MODEL_MAX_CONCURRENCY", str(DEFAULT_MODEL_CONCURRENCY))
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError("MODEL_MAX_CONCURRENCY must be an integer from 1 to 32") from exc
    if not 1 <= value <= 32:
        raise RuntimeError("MODEL_MAX_CONCURRENCY must be an integer from 1 to 32")
    enabled = os.getenv("MODEL_CONCURRENCY_ENABLED", "1").strip()
    if enabled not in {"0", "1"}:
        raise RuntimeError("MODEL_CONCURRENCY_ENABLED must be 0 or 1")
    if enabled == "0":
        return 1
    return value if requested is None else min(value, requested)


async def gather_and_drain(coroutines: Iterable[Awaitable[T]]) -> list[T]:
    """Preserve input order and the original exception, never orphan work."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_pair(
    first: Callable[[], Awaitable[T]], second: Callable[[], Awaitable[U]],
) -> tuple[T, U]:
    """Join two independent branches, respecting the project's serial mode."""
    if model_concurrency() == 1:
        return await first(), await second()
    left, right = await gather_and_drain((first(), second()))
    return left, right
