"""Application factory and CLI entrypoint."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import __version__
from .api import health_router, router
from .config import ConfigError, Settings
from .db import Database, PostgresDatabase
from .queue import create_job_queue
from .runner import DockerRunner, Runner
from .scheduler import Scheduler
from .storage import Limits, Storage


def create_app(settings: Settings | None = None, runner: Runner | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        db = PostgresDatabase(settings.database_url) if settings.database_url else Database(settings.db_path)
        storage = Storage(
            settings.data_dir,
            Limits(settings.max_report_bytes, settings.max_extracted_bytes, settings.max_report_files),
        )
        scheduler = Scheduler(
            settings, db, storage, runner or DockerRunner(settings), queue=create_job_queue(settings.redis_url)
        )
        app.state.db, app.state.storage, app.state.scheduler = db, storage, scheduler
        try:
            await scheduler.start()
            yield
        finally:
            await scheduler.stop()
            db.close()

    app = FastAPI(
        title="GVD Core",
        version=__version__,
        description="Orchestrates ephemeral gvd-scanner containers and serves their reports.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.include_router(health_router)
    app.include_router(router)
    return app


def run() -> None:
    import uvicorn

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"gvd-core: configuration error: {exc}", file=sys.stderr)
        sys.exit(2)
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Single process on purpose: the queue and the running containers are owned by this process.
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        workers=1,
        proxy_headers=True,
    )


if __name__ == "__main__":
    run()
