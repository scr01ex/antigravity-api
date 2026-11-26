import time
from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: str = Field(
        default="user",
        description="Role of the message author (system, user, assistant)",
        examples=["user"],
    )
    content: Union[str, List[Any]] = Field(
        ...,
        description="Content of the message",
        examples=["Hello! What models are available?"],
    )


class ChatCompletionRequest(BaseModel):
    model: Optional[str] = Field(
        default=None,
        description=(
            "Model ID to use for completion "
            "(e.g. gemini-4-hydrogen-high, gemini-4-neon-high, gemini-4-neon-xhigh, "
            "gemini-pro-orchestrator-neon)"
        ),
        examples=["gemini-4-hydrogen-high"],
    )
    messages: List[ChatMessage] = Field(
        ...,
        description="List of messages comprising the conversation",
        examples=[[{"role": "user", "content": "Hello! What can you do?"}]],
    )
    stream: bool = Field(default=False, description="Whether to stream response tokens via SSE")
    conversation_id: Optional[str] = Field(
        default=None,
        description="Antigravity conversation ID to resume (UUID)",
        examples=[None],
    )
    mode: Optional[Literal["accept-edits", "auto", "plan"]] = Field(
        default=None,
        description="Execution mode (accept-edits, auto, plan)",
        examples=["accept-edits"],
    )
    effort: Optional[Literal["low", "medium", "high", "xhigh", "max"]] = Field(
        default=None,
        description=(
            "Reasoning effort (low, medium, high, xhigh, max). "
            "xhigh is available on models such as Gemini 4 Neon and Gemini 4 Hydrogen; "
            "ignored for fixed-budget Orchestrator models."
        ),
        examples=["high"],
    )
    cwd: Optional[str] = Field(
        default=None,
        description="Working directory for the agent execution (defaults to workspace)",
        examples=[None],
    )
    dangerously_skip_permissions: Optional[bool] = Field(
        default=None, description="Override permission prompts"
    )
    direct: Optional[bool] = Field(
        default=None,
        description=(
            "Execution path override: true forces fast direct HTTP proxy through antigravity-rotator "
            "(no agy subprocess), false forces agy CLI bridge, null auto-selects direct mode for "
            "multimodal/image requests and agy CLI for text-only requests."
        ),
        examples=[None],
    )

    # Extra OpenAI compatibility fields (passed to direct mode where supported)
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    response_format: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Structured output format (used in direct mode): "
            "{'type': 'text' | 'json_object' | 'json_schema', 'json_schema': {...}}"
        ),
    )
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    user: Optional[str] = None


class AgentRunRequest(BaseModel):
    prompt: str = Field(
        ...,
        description="Instruction or task for the Antigravity agent",
        examples=["Analyze repository structure and summarize"],
    )
    conversation_id: Optional[str] = Field(
        default=None,
        description="Antigravity conversation ID to resume (UUID)",
        examples=[None],
    )
    model: Optional[str] = Field(
        default=None,
        description=(
            "Target model ID "
            "(e.g. gemini-4-hydrogen-high, gemini-4-neon-xhigh, gemini-pro-orchestrator-neon)"
        ),
        examples=["gemini-4-hydrogen-high"],
    )
    mode: Optional[Literal["accept-edits", "auto", "plan"]] = Field(
        default=None,
        description="Execution mode: accept-edits, auto, plan",
        examples=["accept-edits"],
    )
    effort: Optional[Literal["low", "medium", "high", "xhigh", "max"]] = Field(
        default=None,
        description=(
            "Reasoning effort: low, medium, high, xhigh, max "
            "(xhigh on Neon/Hydrogen; ignored for fixed-budget Orchestrator models)"
        ),
        examples=["high"],
    )
    cwd: Optional[str] = Field(
        default=None,
        description="Working directory for the agent (defaults to workspace)",
        examples=[None],
    )
    stream: bool = Field(default=False, description="Stream raw NDJSON/SSE events")
    dangerously_skip_permissions: Optional[bool] = Field(
        default=None, description="Bypass tool approval prompts"
    )


class ModelCard(BaseModel):
    id: str
    object: str = "model"
    created: int = Field(default_factory=lambda: int(time.time()))
    owned_by: str = "antigravity"


class ModelListResponse(BaseModel):
    object: str = "list"
    data: List[ModelCard]


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = "0.1.0"
    rotator_online: bool
    rotator_url: Optional[str] = None
    safe_mode: bool
    default_model: str
    default_direct_mode: bool = False
    direct_mode_model: str = "gemini-4-hydrogen-sonar"


class CleanupRequest(BaseModel):
    conversation_id: Optional[str] = Field(
        default=None,
        description="Optional single conversation ID to delete. If omitted, cleans up all API sessions.",
    )
    only_api: bool = Field(
        default=True,
        description="Safety guard: if True, only allows deleting conversations prefixed with [API] or from antigravity-api",
    )
    older_than_seconds: Optional[int] = Field(
        default=None,
        description="Optional minimum age in seconds to clean up",
    )


class CleanupResponse(BaseModel):
    status: str = "ok"
    deleted_count: int
    deleted_conversations: List[Dict[str, str]]

