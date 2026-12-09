import asyncio
from concurrent.futures import Future
from unittest.mock import Mock

import pytest

from app.core.exceptions import BusinessException
from app.core.workload import CpuPool, WorkLane


@pytest.mark.asyncio
async def test_100_jobs_are_admitted_and_cancelled_waiters_release_capacity():
    lane = WorkLane(workers=4, capacity=100)
    release = asyncio.Event()
    active = peak = 0

    async def job():
        nonlocal active, peak
        async with lane.enter():
            active += 1
            peak = max(peak, active)
            try:
                await release.wait()
            finally:
                active -= 1

    tasks = [asyncio.create_task(job()) for _ in range(100)]
    try:
        await asyncio.sleep(0)
        assert (lane.pending, active) == (100, 4)
        with pytest.raises(BusinessException) as full:
            await job()
        assert full.value.code == 503
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[-1]
        replacement = asyncio.create_task(job())
        release.set()
        await asyncio.gather(*tasks[:-1], replacement)
        assert peak == 4 and lane.pending == 0
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_disconnected_request_does_not_release_a_running_process_slot():
    pool = CpuPool(workers=1, capacity=1)
    running = Future()
    running.set_running_or_notify_cancel()
    pool.executor = Mock()
    pool.executor.submit.return_value = running
    request = asyncio.create_task(pool.run(sum, [1]))
    await asyncio.sleep(0)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    with pytest.raises(BusinessException):
        await pool.run(sum, [2])
    running.set_result(1)
    assert await pool.run(sum, [1]) == 1
