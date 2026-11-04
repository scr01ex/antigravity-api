import json
import time
from typing import Any, Dict, Optional, Union


def format_sse(data: Union[Dict[str, Any], str], event: Optional[str] = None) -> str:
    """Format raw data into a Server-Sent Events (SSE) data block."""
    if isinstance(data, (dict, list)):
        payload = json.dumps(data, ensure_ascii=False)
    else:
        payload = str(data)

    lines = []
    if event:
        lines.append(f"event: {event}")
    for line in payload.splitlines():
        lines.append(f"data: {line}")
    lines.append("\n")
    return "\n".join(lines)


def format_openai_chunk(
    chat_id: str,
    model: str,
    delta_content: Optional[str] = None,
    finish_reason: Optional[str] = None,
    usage: Optional[Dict[str, Any]] = None,
    created: Optional[int] = None,
) -> str:
    """Format a single OpenAI-compatible streaming completion chunk."""
    delta: Dict[str, Any] = {}
    if delta_content is not None:
        delta["content"] = delta_content

    chunk: Dict[str, Any] = {
        "id": chat_id,
        "object": "chat.completion.chunk",
        "created": created or int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }

    if usage is not None:
        chunk["usage"] = usage

    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


def format_openai_done() -> str:
    """Format the standard OpenAI streaming end marker."""
    return "data: [DONE]\n\n"
