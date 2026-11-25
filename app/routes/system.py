import time
from fastapi import APIRouter
from app import __version__
from app.bridge import bridge
from app.config import get_settings, is_rotator_alive
from app.models import (
    CleanupRequest,
    CleanupResponse,
    HealthResponse,
    ModelCard,
    ModelListResponse,
)

router = APIRouter(tags=["System"])


@router.get("/health", response_model=HealthResponse)
async def health_check():
    """System health check and upstream rotator connectivity status."""
    settings = get_settings()
    rotator_online = await is_rotator_alive(settings.rotator_url)
    return HealthResponse(
        status="ok",
        version=__version__,
        rotator_online=rotator_online,
        rotator_url=settings.rotator_url,
        safe_mode=settings.safe_mode,
        default_model=settings.default_model,
        direct_vision_enabled=settings.direct_vision_enabled,
        direct_vision_model=settings.direct_vision_model,
    )


@router.get("/v1/models", response_model=ModelListResponse)
async def list_models(refresh: bool = False):
    """OpenAI-compatible models catalog supported by Antigravity."""
    raw_models = await bridge.list_models(force_refresh=refresh)
    model_cards = [
        ModelCard(
            id=m["id"],
            object="model",
            created=int(time.time()),
            owned_by="antigravity",
        )
        for m in raw_models
    ]
    return ModelListResponse(object="list", data=model_cards)


@router.get("/v1/rotator/status")
async def rotator_status():
    """Check connectivity to the local Antigravity Rotator."""
    settings = get_settings()
    alive = await is_rotator_alive(settings.rotator_url)
    return {
        "rotator_url": settings.rotator_url,
        "is_alive": alive,
        "details": "Ready to intercept HTTP 429 quota limits" if alive else "Rotator offline",
    }


@router.post("/v1/cleanup", response_model=CleanupResponse)
async def cleanup_sessions(request: CleanupRequest = CleanupRequest()):
    """
    Garbage Collector: Clean up temporary API conversations and free storage.
    By default cleans only sessions created with [API] prefix, safeguarding personal history.
    """
    result = await bridge.cleanup_conversations(
        conversation_id=request.conversation_id,
        only_api=request.only_api,
        older_than_seconds=request.older_than_seconds,
    )
    return CleanupResponse(**result)


@router.delete("/v1/conversations/{conversation_id}", response_model=CleanupResponse)
async def delete_conversation(conversation_id: str):
    """Delete a specific conversation session by ID."""
    result = await bridge.cleanup_conversations(
        conversation_id=conversation_id,
        only_api=False,
    )
    return CleanupResponse(**result)

