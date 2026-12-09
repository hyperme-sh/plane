import asyncio

import pytest

from hypermesh_service.app import _join_worker


@pytest.mark.asyncio
async def test_join_accepts_a_cancelled_worker():
    worker = asyncio.create_task(asyncio.sleep(60))
    worker.cancel()
    await _join_worker(worker)


@pytest.mark.asyncio
async def test_join_propagates_cancellation_of_the_waiter():
    worker = asyncio.create_task(asyncio.sleep(60))
    waiter = asyncio.create_task(_join_worker(worker))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert worker.cancelled()
