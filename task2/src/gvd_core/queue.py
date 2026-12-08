"""Job queue adapters used by the scheduler."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from redis.exceptions import RedisError

log = logging.getLogger("gvd_core.queue")


class JobQueue(Protocol):
    async def reset(self, job_ids: list[str]) -> None: ...

    async def enqueue(self, job_id: str) -> None: ...

    async def dequeue(self) -> str: ...

    async def task_done(self, job_id: str) -> None: ...

    async def close(self) -> None: ...


class MemoryJobQueue:
    """Single-process queue for tests and local development."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()

    async def reset(self, job_ids: list[str]) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        for job_id in job_ids:
            await self.enqueue(job_id)

    async def enqueue(self, job_id: str) -> None:
        self._queue.put_nowait(job_id)

    async def dequeue(self) -> str:
        return await self._queue.get()

    async def task_done(self, job_id: str) -> None:
        self._queue.task_done()

    async def close(self) -> None:
        return


class RedisJobQueue:
    """Durable FIFO queue backed by Redis lists."""

    def __init__(self, redis_url: str, key_prefix: str = "gvd:jobs") -> None:
        from redis.asyncio import Redis

        self._redis = Redis.from_url(redis_url, decode_responses=True)
        self._ready = f"{key_prefix}:ready"
        self._processing = f"{key_prefix}:processing"

    async def reset(self, job_ids: list[str]) -> None:
        await self._redis.delete(self._ready, self._processing)
        for job_id in job_ids:
            await self.enqueue(job_id)

    async def enqueue(self, job_id: str) -> None:
        await self._redis.lpush(self._ready, job_id)

    async def dequeue(self) -> str:
        while True:
            try:
                result: object = await self._redis.brpoplpush(self._ready, self._processing, timeout=1)
            except RedisError:
                log.exception("Redis job queue unavailable; retrying")
                await asyncio.sleep(2)
                continue
            if isinstance(result, str):
                job_id = result
                return job_id

    async def task_done(self, job_id: str) -> None:
        try:
            await self._redis.lrem(self._processing, 1, job_id)
        except RedisError:
            log.exception("cannot acknowledge completed Redis queue item %s", job_id)

    async def close(self) -> None:
        try:
            await self._redis.aclose()
        except RedisError:
            log.exception("cannot close Redis connection")


def create_job_queue(redis_url: str | None) -> JobQueue:
    return RedisJobQueue(redis_url) if redis_url else MemoryJobQueue()
