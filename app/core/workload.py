"""限制等待队列长度，把重计算交给独立 Python 进程。"""
import asyncio
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import asynccontextmanager
from threading import BoundedSemaphore

from app.config import settings
from app.core.exceptions import BusinessException


class WorkLane:
    def __init__(self, workers: int, capacity: int):
        self.slots = asyncio.Semaphore(workers)
        self.capacity = capacity
        self.pending = 0

    @asynccontextmanager
    async def enter(self):
        if self.pending >= self.capacity:
            raise BusinessException(503, "请求较多，请稍后重试")
        self.pending += 1
        try:
            async with self.slots:
                yield
        finally:
            self.pending -= 1


class CpuPool:
    def __init__(self, workers: int, capacity: int):
        self.workers = workers
        self.capacity = BoundedSemaphore(capacity)
        self.executor = None

    async def run(self, function, *args):
        if not self.capacity.acquire(blocking=False):
            raise BusinessException(503, "计算请求较多，请稍后重试")
        try:
            if self.executor is None:
                self.executor = ProcessPoolExecutor(
                    self.workers, mp_context=multiprocessing.get_context("spawn")
                )
            future = self.executor.submit(function, *args)
        except BaseException as exc:
            self.capacity.release()
            if isinstance(exc, BrokenProcessPool):
                self.executor.shutdown(wait=False, cancel_futures=True)
                self.executor = None
            raise
        # 已开始的进程计算无法随 HTTP 断开而取消，必须等实际结束才归还名额。
        future.add_done_callback(lambda _: self.capacity.release())
        return await asyncio.wrap_future(future)

    async def close(self):
        if self.executor is not None:
            executor, self.executor = self.executor, None
            await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)


cpu_pool = CpuPool(settings.CPU_WORKERS, settings.LOCAL_JOB_CAPACITY)
