import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import AsyncIterator

from fastapi import FastAPI

from backend.core.config import Settings
from backend.database.connection import DatabaseService
from backend.core.logging import configure_logging


logger = logging.getLogger(__name__)


def create_lifespan(settings: Settings, database: DatabaseService):
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_dir, settings.log_level)
        logger.info("Initializing MARDA local services.")
        await asyncio.to_thread(database.initialize)
        app.state.database = database
        await asyncio.to_thread(app.state.routine_service.ensure_defaults, "local")
        await asyncio.to_thread(app.state.knowledge_library.import_legacy_notes, "local")
        app.state.chat_service.recover_interrupted_tasks()
        await asyncio.to_thread(app.state.unified_scheduler.recover_on_startup)
        await asyncio.to_thread(app.state.social_hub_service.recover_telegram_personal_on_startup, "local")
        if getattr(app.state, "security_guard", None) is not None:
            await asyncio.to_thread(app.state.security_guard.initialize_on_startup, "local")
        if getattr(app.state, "command_notch_service", None) is not None:
            app.state.command_notch_service.start_background_trackers("local")
        scheduler_worker = asyncio.create_task(
            app.state.unified_scheduler.run(),
            name="marda-unified-scheduler",
        )
        try:
            yield
        finally:
            await asyncio.to_thread(app.state.social_hub_service.shutdown_telegram_personal)
            if getattr(app.state, "command_notch_service", None) is not None:
                await asyncio.to_thread(app.state.command_notch_service.shutdown)
            app.state.unified_scheduler.request_shutdown()
            scheduler_worker.cancel()
            with suppress(asyncio.CancelledError):
                await scheduler_worker
            await app.state.chat_service.shutdown()
            app.state.database.initialized = False
            logger.info("MARDA local services stopped.")

    return lifespan
