"""Answer streams stay alive through long silences, and still cancel on disconnect."""

import asyncio
from collections.abc import AsyncIterator

from nexus.api.answers import HEARTBEAT, with_heartbeat


async def test_silence_is_filled_with_heartbeats_and_events_pass_through_in_order() -> None:
    async def slow() -> AsyncIterator[bytes]:
        yield b"meta"
        await asyncio.sleep(0.25)  # the model is loading
        yield b"delta"
        yield b"done"

    out = [chunk async for chunk in with_heartbeat(slow(), every_s=0.05)]

    events = [c for c in out if c != HEARTBEAT]
    assert events == [b"meta", b"delta", b"done"]
    assert out.count(HEARTBEAT) >= 3
    assert out[0] == b"meta"  # nothing is delayed waiting for a heartbeat


async def test_no_heartbeat_when_events_keep_coming() -> None:
    async def fast() -> AsyncIterator[bytes]:
        for i in range(5):
            yield str(i).encode()

    assert [c async for c in with_heartbeat(fast(), every_s=1)] == [b"0", b"1", b"2", b"3", b"4"]


async def test_closing_the_stream_cancels_the_source() -> None:
    cancelled = asyncio.Event()

    async def endless() -> AsyncIterator[bytes]:
        try:
            yield b"meta"
            await asyncio.sleep(3600)  # generation that would run forever
            yield b"never"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    stream = with_heartbeat(endless(), every_s=0.05)
    assert await anext(stream) == b"meta"
    await anext(stream)  # a heartbeat: the source is still running
    await stream.aclose()  # the client disconnected

    await asyncio.wait_for(cancelled.wait(), timeout=1)
