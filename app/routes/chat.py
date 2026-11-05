import os
from typing import Optional
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from app.bridge import bridge
from app.models import ChatCompletionRequest

router = APIRouter(prefix="/v1", tags=["OpenAI Chat"])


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
        return last_msg.content if isinstance(last_msg.content, str) else str(last_msg.content)

    if len(request.messages) == 1:
        msg = request.messages[0]
        return msg.content if isinstance(msg.content, str) else str(msg.content)

    # Multi-message client history without established conversation_id
    parts = []
    for msg in request.messages:
        content_str = msg.content if isinstance(msg.content, str) else str(msg.content)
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
):
    """
    OpenAI-compatible /v1/chat/completions endpoint.
    Supports both streaming (SSE) and synchronous responses, conversation continuation,
    and automatic [API] prefix tagging on first turn.
    """
    if request.cwd and not os.path.isdir(request.cwd):
        raise HTTPException(
            status_code=400,
            detail=f"Working directory does not exist or is not a directory: {request.cwd}",
        )

    conversation_id = request.conversation_id or x_conversation_id
    prompt = _extract_prompt(request, conversation_id)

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
    )

    headers = {}
    if result.get("conversation_id"):
        headers["X-Conversation-Id"] = result["conversation_id"]

    return JSONResponse(content=result, headers=headers)
