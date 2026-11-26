import logging
import sys
from contextlib import asynccontextmanager

# Configure Windows Proactor event loop for subprocess support on Windows
if sys.platform == "win32":
    import asyncio
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except Exception:
        pass

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.bridge import bridge
from app.config import get_settings, is_rotator_alive
from app.logging_config import setup_logging
from app.routes import agent, chat, system
from app.vision import direct_client

setup_logging()
logger = logging.getLogger("antigravity.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logger.info("==================================================")
    logger.info(" Antigravity API Bridge v%s starting...", __version__)
    logger.info(
        " Host: %s:%d | Safe Mode: %s | Default Direct Mode: %s (%s)",
        settings.host,
        settings.port,
        settings.safe_mode,
        settings.default_direct_mode,
        settings.direct_mode_model,
    )

    rotator_ok = await is_rotator_alive(settings.rotator_url)
    if rotator_ok:
        logger.info(" Antigravity Rotator is ONLINE at %s", settings.rotator_url)
    else:
        logger.warning(" Antigravity Rotator is OFFLINE at %s (running in direct mode)", settings.rotator_url)

    # Sync and ensure all past API session titles start with [API]
    try:
        patched_count = await bridge.patch_all_api_conversations()
        if patched_count > 0:
            logger.info(" Normalized %d API session titles with [API] prefix", patched_count)
    except Exception as exc:
        logger.debug(" Session title normalization error: %s", exc)

    # Warm up live model catalog from agy CLI so model/effort resolution uses current capabilities
    try:
        models = await bridge.list_models(force_refresh=True)
        logger.info(" Loaded %d available models from Antigravity catalog", len(models))
    except Exception as exc:
        logger.debug(" Model catalog warm-up error: %s", exc)

    logger.info("==================================================")
    yield
    await direct_client.aclose()
    logger.info("Antigravity API Bridge stopped.")


app = FastAPI(
    title="Antigravity API Bridge",
    description="High-performance streaming API bridge connecting external clients with the local Antigravity (agy) engine and rotator.",
    version=__version__,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Conversation-Id", "X-Direct-Mode", "X-Resolved-Model"],
)

app.include_router(system.router)
app.include_router(chat.router)
app.include_router(agent.router)


@app.get("/", tags=["Root"])
async def root():
    settings = get_settings()
    return JSONResponse(
        content={
            "name": "Antigravity API Bridge",
            "version": __version__,
            "status": "online",
            "docs": "/docs",
            "endpoints": {
                "chat_completions": "/v1/chat/completions",
                "models": "/v1/models",
                "agent_run": "/v1/agent/run",
                "health": "/health",
            },
            "rotator_url": settings.rotator_url,
        }
    )
