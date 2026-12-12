"""Bounded recovery for outbound notifications. Never replay an ambiguous write."""

import asyncio
from collections.abc import Awaitable, Callable

import httpx

# Only connect failures occur before the request can reach its destination.
CONNECT_BACKOFF = (1, 3, 6, 10, 20, 30)


async def retry_connect[T](
    send: Callable[[], Awaitable[T]], *, delays: tuple[int, ...] | None = None
) -> T:
    for delay in CONNECT_BACKOFF if delays is None else delays:
        try:
            return await send()
        except (httpx.ConnectError, httpx.ConnectTimeout):
            await asyncio.sleep(delay)
    return await send()
