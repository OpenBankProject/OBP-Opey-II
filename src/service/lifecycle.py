import os
import logging
import asyncio
from typing import AsyncGenerator
from fastapi import FastAPI
from contextlib import asynccontextmanager

from .redis_client import get_redis_client
from .mcp_tools_cache import initialize_mcp_tools, close_mcp_tools
from .streaming.orchestrator_repository import orchestrator_repository
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from .checkpointer import checkpointers

logger = logging.getLogger("service.lifecycle")

async def periodic_orchestrator_cleanup(interval_seconds: int = 600):
    """Periodically clean up inactive orchestrators"""
    while True:
        try:
            logger.info("Running scheduled cleanup of orchestrators")
            removed = orchestrator_repository.cleanup_inactive(max_age_seconds=3600)  # 1 hour timeout
            logger.info(f"Orchestrator cleanup completed: removed {removed} inactive orchestrators")
        except Exception as e:
            logger.error(f"Error during orchestrator cleanup: {e}", exc_info=True)
        
        await asyncio.sleep(interval_seconds)


async def periodic_cancellation_cleanup(interval_seconds: int = 300):
    """Periodically clean up stale cancellation flags"""
    from utils.cancellation_manager import cancellation_manager
    
    while True:
        try:
            logger.info("Running scheduled cleanup of cancellation flags")
            removed = await cancellation_manager.cleanup_old_flags(max_age_minutes=10)
            if removed > 0:
                logger.info(f"Cancellation cleanup completed: removed {removed} stale flags")
        except Exception as e:
            logger.error(f"Error during cancellation cleanup: {e}", exc_info=True)
        
        await asyncio.sleep(interval_seconds)

async def periodic_model_check(interval_seconds: int = 3600):
    """Check every hour that the configured model is still offered. When the provider has retired it, the next
    model of its size is used from then on, and the change is logged as a warning (which a monitor such as Senti
    reads from the log cache)."""
    from agent.utils.model_factory import describe_model
    while True:
        try:
            await asyncio.to_thread(describe_model)
        except Exception as e:
            logger.warning(f"Model check failed: {type(e).__name__}: {e}")
        await asyncio.sleep(interval_seconds)

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # Initialize redis client
    redis_client = await get_redis_client()

    # Initialize MCP tools
    try:
        tools = await initialize_mcp_tools()
        if tools:
            logger.info(f'✅ Loaded {len(tools)} MCP tools')
        else:
            logger.info('No MCP tools configured')
    except Exception as e:
        logger.error(f'Failed to initialize MCP tools: {e}')
        logger.warning('⚠️  MCP tools initialization failed - MCP tools will be unavailable')

    cleanup_task = asyncio.create_task(periodic_orchestrator_cleanup())
    cancellation_cleanup_task = asyncio.create_task(periodic_cancellation_cleanup())
    model_check_task = asyncio.create_task(periodic_model_check())
    
    # Ensures that the checkpointer is created and closed properly, and that only this one is used
    # for the whole app. Checkpoints (each conversation's working state) are kept in a local SQLite file.
    # If we ever store them in OBP-API instead (as dynamic entities), Opey should do it as a Platform App:
    # its own Consumer, holding the Roles it needs as Scopes, with an application token. Not an admin
    # username and password.
    async with AsyncSqliteSaver.from_conn_string(os.getenv('CHECKPOINT_DB_PATH', 'checkpoints.db')) as sql_checkpointer:
        checkpointers['aiosql'] = sql_checkpointer
        yield

    # Cleanup during shutdown
    await close_mcp_tools()
    
    # Cancel cleanup tasks during shutdown
    cleanup_task.cancel()
    cancellation_cleanup_task.cancel()
    model_check_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        logger.info("Orchestrator cleanup task cancelled during shutdown")
    try:
        await cancellation_cleanup_task
    except asyncio.CancelledError:
        logger.info("Cancellation cleanup task cancelled during shutdown")