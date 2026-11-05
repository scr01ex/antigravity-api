import os
from typing import AsyncGenerator
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from app.bridge import bridge
from app.models import AgentRunRequest
from app.utils.sse import format_sse

router = APIRouter(prefix="/v1/agent", tags=["Native Antigravity Agent"])


def _validate_agent_request(request: AgentRunRequest) -> None:
    if not request.prompt or not request.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt cannot be empty")
    if request.cwd and not os.path.isdir(request.cwd):
        raise HTTPException(
            status_code=400,
            detail=f"Working directory does not exist or is not a directory: {request.cwd}",
        )


async def _sse_event_generator(request: AgentRunRequest) -> AsyncGenerator[str, None]:
    async for event in bridge.stream_raw_events(
        prompt=request.prompt,
        conversation_id=request.conversation_id,
        model=request.model,
        mode=request.mode,
        effort=request.effort,
        cwd=request.cwd,
        dangerously_skip_permissions=request.dangerously_skip_permissions,
    ):
        event_name = event.get("event", "message")
        yield format_sse(data=event, event=event_name)


@router.post("/run")
async def run_agent(request: AgentRunRequest):
    """
    Native Antigravity Agent execution endpoint.
    Exposes full agent capabilities including modes (accept-edits, auto, plan),
    custom cwd, and reasoning effort levels.
    """
    _validate_agent_request(request)
    if request.stream:
        return StreamingResponse(
            _sse_event_generator(request),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "Access-Control-Allow-Origin": "*",
            },
        )

    full_response = ""
    resolved_conv_id = request.conversation_id
    status = "SUCCESS"
    usage = {}
    events = []

    async for event in bridge.stream_raw_events(
        prompt=request.prompt,
        conversation_id=request.conversation_id,
        model=request.model,
        mode=request.mode,
        effort=request.effort,
        cwd=request.cwd,
        dangerously_skip_permissions=request.dangerously_skip_permissions,
    ):
        events.append(event)
        etype = event.get("event")
        if etype == "init":
            resolved_conv_id = event.get("conversation_id", resolved_conv_id)
        elif etype == "step_update":
            update = event.get("step_update", {})
            if update.get("step_type") == "agent_response" and update.get("text_delta"):
                full_response += update["text_delta"]
        elif etype == "result":
            res = event.get("result", {})
            status = res.get("status", "SUCCESS")
            usage = res.get("usage", {})
        elif etype == "error":
            status = "ERROR"

    return JSONResponse(
        content={
            "status": status,
            "conversation_id": resolved_conv_id,
            "response": full_response,
            "usage": usage,
            "events_count": len(events),
        },
        headers={"X-Conversation-Id": resolved_conv_id or ""},
    )


@router.post("/stream")
async def stream_agent(request: AgentRunRequest):
    """
    Direct SSE stream of all raw Antigravity agent events (init, step_update, result).
    """
    _validate_agent_request(request)
    return StreamingResponse(
        _sse_event_generator(request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Access-Control-Allow-Origin": "*",
        },
    )
