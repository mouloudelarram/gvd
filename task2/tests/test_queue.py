from __future__ import annotations

import asyncio

from gvd_core.db import PostgresDatabase
from gvd_core.queue import MemoryJobQueue, RedisJobQueue


def test_memory_queue_is_fifo_and_can_be_reset() -> None:
    async def run() -> None:
        queue = MemoryJobQueue()
        await queue.reset(["first", "second"])
        assert await queue.dequeue() == "first"
        await queue.task_done("first")
        await queue.reset(["replacement"])
        assert await queue.dequeue() == "replacement"
        await queue.task_done("replacement")

    asyncio.run(run())


def test_redis_queue_moves_items_to_processing_and_acknowledges(monkeypatch) -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.values: dict[str, list[str]] = {}

        async def delete(self, *keys: str) -> None:
            for key in keys:
                self.values.pop(key, None)

        async def lpush(self, key: str, value: str) -> None:
            self.values.setdefault(key, []).insert(0, value)

        async def brpoplpush(self, source: str, destination: str, timeout: int) -> str | None:
            if not self.values.get(source):
                return None
            value = self.values[source].pop()
            self.values.setdefault(destination, []).insert(0, value)
            return value

        async def lrem(self, key: str, count: int, value: str) -> int:
            self.values[key].remove(value)
            return 1

        async def aclose(self) -> None:
            return

    fake = FakeRedis()
    monkeypatch.setattr("redis.asyncio.Redis.from_url", lambda *args, **kwargs: fake)

    async def run() -> None:
        queue = RedisJobQueue("redis://redis")
        await queue.reset(["first", "second"])
        assert await queue.dequeue() == "first"
        await queue.task_done("first")
        assert fake.values["gvd:jobs:processing"] == []

    asyncio.run(run())


def test_postgres_queries_translate_placeholders() -> None:
    assert PostgresDatabase._sql("UPDATE jobs SET status = ? WHERE id = ?") == (
        "UPDATE jobs SET status = %s WHERE id = %s"
    )
