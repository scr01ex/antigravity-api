import logging
import os
from typing import Optional
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from app import config as app_config
from app.bridge import bridge
from app.models import ChatCompletionRequest
from app.vision import (
    DirectVisionError,
    direct_client,
    extract_text_from_content,
    messages_contain_media,
)

router = APIRouter(prefix="/v1", tags=["OpenAI Chat"])
logger = logging.getLogger("antigravity.chat")


def _extract_prompt(request: ChatCompletionRequest, conversation_id: Optional[str]) -> str:
    """
    Extract effective prompt from OpenAI messages list.
    If resuming an existing conversation, takes the latest user message.
    If starting fresh with multiple messages, combines system and prior turns into context.
    """
    if not request.messages:
        raise HTTPException(status_code=400, detail="messages list cannot be empty")

    if conversation_id:
        # Conversation already has context on agy side; take the last message
        last_msg = request.messages[-1]
        return extract_text_from_content(last_msg.content)

    if len(request.messages) == 1:
        msg = request.messages[0]
        return extract_text_from_content(msg.content)

    # Multi-message client history without established conversation_id
    parts = []
    for msg in request.messages:
        content_str = extract_text_from_content(msg.content)
        if msg.role == "system":
            parts.append(f"[System Instruction]:\n{content_str}")
        elif msg.role == "assistant":
            parts.append(f"[Assistant]:\n{content_str}")
        else:
            parts.append(f"[User]:\n{content_str}")
    return "\n\n".join(parts)


@router.post("/chat/completions")
async def chat_completions(
    request: ChatCompletionRequest,
    x_conversation_id: Optional[str] = Header(None, alias="X-Conversation-Id"),
    x_direct_mode: Optional[bool] = Header(None, alias="X-Direct-Mode"),
):
    """
    OpenAI-compatible /v1/chat/completions endpoint.
    Supports streaming (SSE) and synchronous responses, OpenAI Vision (image_url / base64
    via fast direct rotator path) and conversation continuation.
    """
    if not request.messages:
        raise HTTPException(status_code=400, detail="messages list cannot be empty")

    settings = app_config.get_settings()
    has_media = messages_contain_media(request.messages)
    direct_override = request.direct if request.direct is not None else x_direct_mode

    if direct_override is not None:
        if has_media and direct_override is False and not settings.vision_via_agy_cli:
            raise HTTPException(
                status_code=400,
                detail="Multimodal/image messages require direct mode (direct cannot be false).",
            )
        use_direct = bool(direct_override)
    elif has_media:
        use_direct = not bool(settings.vision_via_agy_cli)
    else:
        use_direct = bool(settings.default_direct_mode)

    if use_direct:
        conversation_id = request.conversation_id or x_conversation_id
        if conversation_id:
            logger.debug(
                "[Chat] Direct mode is stateless and uses OpenAI messages history; ignoring conversation_id=%s",
                conversation_id,
            )
        try:
            prepared = await direct_client.prepare_request(
                messages=request.messages,
                model=request.model,
                effort=request.effort,
                temperature=request.temperature,
                top_p=request.top_p,
                max_tokens=request.max_tokens,
                response_format=request.response_format,
            )
        except DirectVisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        direct_headers = {
            "X-Direct-Mode": "true",
            "X-Resolved-Model": prepared.upstream_model,
        }

        if request.stream:
            return StreamingResponse(
                direct_client.stream_openai_chunks(prepared),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "Access-Control-Allow-Origin": "*",
                    **direct_headers,
                },
            )

        try:
            result = await direct_client.run_sync(prepared)
        except DirectVisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        return JSONResponse(content=result, headers=direct_headers)

    if request.cwd and not os.path.isdir(request.cwd):
        raise HTTPException(
            status_code=400,
            detail=f"Working directory does not exist or is not a directory: {request.cwd}",
        )

    conversation_id = request.conversation_id or x_conversation_id
    add_dirs = None
    cleanup_dirs = None

    if has_media:
        try:
            prompt, media_dir, image_count = await direct_client.materialize_media_for_agy(
                messages=request.messages,
                conversation_id=conversation_id,
                response_format=request.response_format,
            )
        except DirectVisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        if media_dir:
            add_dirs = [media_dir]
            cleanup_dirs = [media_dir]
            logger.info("[Chat] Routing %d image attachment(s) via agy CLI (--add-dir %s)", image_count, media_dir)
    else:
        prompt = _extract_prompt(request, conversation_id)

    bridge_kwargs = {}
    if add_dirs:
        bridge_kwargs["add_dirs"] = add_dirs
        bridge_kwargs["cleanup_dirs"] = cleanup_dirs
    if has_media:
        bridge_kwargs["rotator_pool"] = "api"
    if settings.auto_cleanup_api_conversations:
        bridge_kwargs["auto_cleanup_conversation"] = True

    if request.stream:
        return StreamingResponse(
            bridge.stream_openai_chunks(
                prompt=prompt,
                conversation_id=conversation_id,
                model=request.model,
                mode=request.mode,
                effort=request.effort,
                cwd=request.cwd,
                dangerously_skip_permissions=request.dangerously_skip_permissions,
                **bridge_kwargs,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "Access-Control-Allow-Origin": "*",
            },
        )

    result = await bridge.run_sync(
        prompt=prompt,
        conversation_id=conversation_id,
        model=request.model,
        mode=request.mode,
        effort=request.effort,
        cwd=request.cwd,
        dangerously_skip_permissions=request.dangerously_skip_permissions,
        **bridge_kwargs,
    )

    headers = {}
    if result.get("conversation_id"):
        headers["X-Conversation-Id"] = result["conversation_id"]

    return JSONResponse(content=result, headers=headers)
