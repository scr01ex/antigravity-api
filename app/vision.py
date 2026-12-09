import asyncio
import base64
import binascii
import copy
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app import __version__, config as app_config
from app.config import Settings
from app.models import ChatMessage
from app.utils.sse import format_openai_chunk, format_openai_done

logger = logging.getLogger("antigravity.vision")
_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient

SUPPORTED_MEDIA_TYPES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/bmp",
    "image/heic",
    "image/heif",
    "image/tiff",
    "application/pdf",
}

MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/x-png": "image/png",
}

MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/tiff": ".tiff",
    "application/pdf": ".pdf",
}

DATA_URI_RE = re.compile(r"^data:([^;,\s]+);base64,(.+)$", re.DOTALL | re.IGNORECASE)
EFFORT_SUFFIX_RE = re.compile(r"-(xhigh|high|medium|low|max)$", re.IGNORECASE)

EFFORT_TO_THINKING_LEVEL = {
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "HIGH",
    "max": "HIGH",
}

THINKING_LEVEL_MODELS = {
    "gemini-4-hydrogen-sonar",
    "gemini-3.8-flash-tiered",
}

FINISH_REASON_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter",
    "SPII": "content_filter",
}


class DirectVisionError(Exception):
    """Structured error raised by DirectVisionClient with an HTTP status code."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass
class PreparedDirectRequest:
    rotator_url: str
    upstream_model: str
    response_model: str
    request_body: Dict[str, Any]
    image_count: int


def _normalize_mime(mime: str) -> str:
    clean = mime.split(";", 1)[0].strip().lower()
    return MIME_ALIASES.get(clean, clean)


def _sniff_mime_type(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    return None


def _is_media_part(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    ptype = str(part.get("type", "")).lower()
    if ptype in ("image_url", "input_image", "image"):
        return True
    return any(k in part for k in ("image_url", "inline_data", "inlineData"))


def messages_contain_media(messages: List[ChatMessage]) -> bool:
    """Return True if any OpenAI message contains image/media content blocks."""
    for msg in messages:
        if isinstance(msg.content, list):
            if any(_is_media_part(part) for part in msg.content):
                return True
    return False


def extract_text_from_content(content: Any) -> str:
    """Extract concatenated text from either a plain string or OpenAI content block list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                text_parts.append(part)
            elif isinstance(part, dict):
                ptype = str(part.get("type", "")).lower()
                if ptype in ("text", "input_text") or ("text" in part and not _is_media_part(part)):
                    txt = part.get("text")
                    if isinstance(txt, str):
                        text_parts.append(txt)
        return "\n".join(text_parts)
    return str(content)


def parse_data_uri(uri: str, max_bytes: int) -> Tuple[str, str]:
    """Validate and parse a base64 data URI into (mime_type, clean_base64)."""
    match = DATA_URI_RE.match(uri.strip())
    if not match:
        raise DirectVisionError(
            400,
            "Invalid data URI format. Expected 'data:<mime_type>;base64,<data>'.",
        )

    mime_type = _normalize_mime(match.group(1))
    if mime_type not in SUPPORTED_MEDIA_TYPES:
        raise DirectVisionError(
            400,
            f"Unsupported media type '{mime_type}'. Supported: {', '.join(sorted(SUPPORTED_MEDIA_TYPES))}",
        )

    raw_b64 = re.sub(r"\s+", "", match.group(2))
    if not raw_b64:
        raise DirectVisionError(400, "Image base64 payload is empty.")

    try:
        decoded = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DirectVisionError(400, f"Invalid base64 image payload: {exc}") from exc

    if not decoded:
        raise DirectVisionError(400, "Decoded image payload is empty.")

    if len(decoded) > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        raise DirectVisionError(
            400,
            f"Image payload exceeds maximum allowed size of {limit_mb:.1f} MB.",
        )

    return mime_type, base64.b64encode(decoded).decode("ascii")


async def fetch_remote_image(
    url: str,
    max_bytes: int,
    timeout: float = 15.0,
) -> Tuple[str, str]:
    """Download a remote HTTP(S) image with strict scheme and size validation."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise DirectVisionError(
            400,
            f"Unsupported image URL scheme '{parsed.scheme or 'none'}'. Use 'data:...;base64,...' or http(s) URL.",
        )

    chunks: List[bytes] = []
    total_size = 0
    content_type = ""

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            async with client.stream("GET", url.strip()) as resp:
                if resp.status_code >= 400:
                    raise DirectVisionError(
                        400,
                        f"Failed to download image URL (HTTP {resp.status_code}).",
                    )

                content_length = resp.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > max_bytes:
                            limit_mb = max_bytes / (1024 * 1024)
                            raise DirectVisionError(
                                400,
                                f"Remote image exceeds maximum allowed size of {limit_mb:.1f} MB.",
                            )
                    except ValueError:
                        pass

                content_type = resp.headers.get("content-type", "")
                async for chunk in resp.aiter_bytes(65536):
                    total_size += len(chunk)
                    if total_size > max_bytes:
                        limit_mb = max_bytes / (1024 * 1024)
                        raise DirectVisionError(
                            400,
                            f"Remote image exceeds maximum allowed size of {limit_mb:.1f} MB.",
                        )
                    chunks.append(chunk)
    except DirectVisionError:
        raise
    except httpx.TimeoutException as exc:
        raise DirectVisionError(400, f"Timed out downloading image URL: {exc}") from exc
    except httpx.HTTPError as exc:
        raise DirectVisionError(400, f"Failed to download image URL: {exc}") from exc

    raw_bytes = b"".join(chunks)
    if not raw_bytes:
        raise DirectVisionError(400, "Downloaded image URL returned empty content.")

    mime_type = _normalize_mime(content_type) if content_type else ""
    if mime_type not in SUPPORTED_MEDIA_TYPES:
        sniffed = _sniff_mime_type(raw_bytes)
        if sniffed:
            mime_type = sniffed
        else:
            raise DirectVisionError(
                400,
                f"Unsupported or unrecognized remote image MIME type '{mime_type or 'unknown'}'.",
            )

    return mime_type, base64.b64encode(raw_bytes).decode("ascii")


def _map_finish_reason(raw_reason: Optional[str]) -> str:
    if not raw_reason:
        return "stop"
    return FINISH_REASON_MAP.get(str(raw_reason).upper(), "stop")


def _extract_usage(response_obj: Dict[str, Any]) -> Dict[str, int]:
    meta = response_obj.get("usageMetadata")
    if not isinstance(meta, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    prompt_tokens = int(meta.get("promptTokenCount") or 0)
    completion_tokens = int(meta.get("candidatesTokenCount") or 0)
    total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + completion_tokens))
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }


def _extract_non_thought_text(candidate: Dict[str, Any]) -> str:
    content = candidate.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    texts: List[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    return "".join(texts)


def _sanitize_gemini_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert a standard JSON Schema (e.g. from Pydantic / OpenAI SDK) into a
    Gemini responseSchema-compatible schema by inlining local $ref/$defs,
    converting nullable anyOf unions, and removing unsupported meta-keywords.
    """
    defs: Dict[str, Any] = {}
    for key in ("$defs", "definitions"):
        block = schema.get(key)
        if isinstance(block, dict):
            defs.update(block)

    def _walk(node: Any, seen: Tuple[str, ...] = ()) -> Any:
        if not isinstance(node, dict):
            return copy.deepcopy(node)

        ref = node.get("$ref")
        if isinstance(ref, str):
            for prefix in ("#/$defs/", "#/definitions/"):
                if ref.startswith(prefix):
                    name = ref[len(prefix) :]
                    if name in defs and name not in seen:
                        resolved = _walk(defs[name], seen + (name,))
                        if isinstance(resolved, dict):
                            for ek, ev in node.items():
                                if ek != "$ref" and ek not in resolved:
                                    resolved[ek] = _walk(ev, seen)
                        return resolved

        any_of = node.get("anyOf")
        if isinstance(any_of, list):
            non_null = [x for x in any_of if not (isinstance(x, dict) and x.get("type") == "null")]
            has_null = len(non_null) < len(any_of)
            if has_null and len(non_null) == 1 and isinstance(non_null[0], dict):
                resolved = _walk(non_null[0], seen)
                if isinstance(resolved, dict):
                    resolved["nullable"] = True
                    for ek in ("title", "description"):
                        if ek in node and ek not in resolved:
                            resolved[ek] = node[ek]
                    return resolved

        out: Dict[str, Any] = {}
        for k, v in node.items():
            if k in ("$defs", "definitions", "$schema", "$id", "default"):
                continue
            if k == "properties" and isinstance(v, dict):
                out[k] = {pk: _walk(pv, seen) for pk, pv in v.items()}
            elif isinstance(v, dict):
                out[k] = _walk(v, seen)
            elif isinstance(v, list):
                out[k] = [_walk(item, seen) for item in v]
            else:
                out[k] = v
        return out

    sanitized = _walk(schema)
    if not isinstance(sanitized, dict) or not sanitized:
        raise DirectVisionError(400, "Invalid JSON Schema provided in response_format.")
    return sanitized


def _parse_response_format(
    response_format: Optional[Dict[str, Any]],
    upstream_model: str,
) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """
    Translate OpenAI response_format into Cloud Code generationConfig fields and
    optional system prompt guidance (e.g. for Claude models where responseSchema is rejected).
    Returns (response_mime_type, response_schema, extra_system_instruction).
    """
    if not response_format:
        return None, None, None
    if not isinstance(response_format, dict):
        raise DirectVisionError(400, "response_format must be a JSON object.")

    fmt_type = response_format.get("type")
    if fmt_type in (None, "text"):
        return None, None, None

    is_claude = "claude" in upstream_model.lower()

    if fmt_type == "json_object":
        instruction = (
            "Return valid raw JSON only, without markdown code fences or explanatory text."
        )
        return "application/json", None, instruction

    if fmt_type == "json_schema":
        js_block = response_format.get("json_schema")
        if not isinstance(js_block, dict):
            raise DirectVisionError(400, "response_format.json_schema must be an object.")
        raw_schema = js_block.get("schema")
        if not isinstance(raw_schema, dict) or not raw_schema:
            raise DirectVisionError(400, "response_format.json_schema.schema must be a non-empty object.")

        if is_claude:
            # Cloud Code rejects responseSchema on Claude ("tool_choice: type tool/any not supported");
            # enforce schema via systemInstruction + responseMimeType instead.
            instruction = (
                "Return valid raw JSON only, without markdown code fences or explanatory text. "
                "Conform strictly to this JSON Schema:\n"
                f"{json.dumps(raw_schema, ensure_ascii=False)}"
            )
            return "application/json", None, instruction

        clean_schema = _sanitize_gemini_schema(raw_schema)
        return "application/json", clean_schema, None

    raise DirectVisionError(
        400,
        f"Unsupported response_format.type '{fmt_type}'. Expected 'text', 'json_object', or 'json_schema'.",
    )


class DirectVisionClient:
    """
    Fast direct multimodal client calling Google Cloud Code v1internal endpoints
    through the local antigravity-rotator proxy (no agy CLI subprocess overhead).
    """

    def __init__(self, settings: Optional[Settings] = None):
        self._explicit_settings = settings
        self._cached_project_id: Optional[str] = None
        self._project_cached_at: float = 0.0
        self._project_lock = asyncio.Lock()
        self._http_client: Optional[httpx.AsyncClient] = None
        self._http_client_lock = asyncio.Lock()

    @asynccontextmanager
    async def _http_session(self, timeout: Optional[float] = None) -> AsyncGenerator[httpx.AsyncClient, None]:
        """
        Reuse a persistent httpx.AsyncClient connection pool in production while
        respecting test monkeypatches on httpx.AsyncClient.
        """
        effective_timeout = timeout if timeout is not None else self.settings.direct_mode_timeout
        if httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(timeout=effective_timeout) as client:
                yield client
            return

        if self._http_client is None or self._http_client.is_closed:
            async with self._http_client_lock:
                if self._http_client is None or self._http_client.is_closed:
                    self._http_client = _REAL_HTTPX_ASYNC_CLIENT(
                        timeout=self.settings.direct_mode_timeout,
                        limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
                    )
        yield self._http_client

    async def aclose(self) -> None:
        """Close the shared upstream HTTP connection pool on shutdown."""
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None

    @property
    def settings(self) -> Settings:
        return self._explicit_settings or app_config.get_settings()

    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "User-Agent": f"AntigravityAPI/{__version__}",
        }

    def resolve_direct_model(
        self,
        model: Optional[str],
        effort: Optional[str],
    ) -> Tuple[str, Optional[str]]:
        """
        Map an OpenAI / Antigravity model ID and optional effort level into a
        direct Cloud Code upstream model ID and optional Gemini thinkingLevel.
        """
        raw_model = (model or self.settings.default_model or self.settings.direct_mode_model).strip()
        fallback_model = self.settings.direct_mode_model

        suffix_match = EFFORT_SUFFIX_RE.search(raw_model)
        embedded_effort = suffix_match.group(1).lower() if suffix_match else None
        base_name = raw_model[: suffix_match.start()] if suffix_match else raw_model
        effective_effort = effort.lower() if effort else embedded_effort
        thinking_level = EFFORT_TO_THINKING_LEVEL.get(effective_effort) if effective_effort else None

        lower_raw = raw_model.lower()
        lower_base = base_name.lower()

        # Gemini 4 Hydrogen -> direct upstream model gemini-4-hydrogen-sonar
        if lower_raw == "gemini-4-hydrogen-sonar" or lower_base == "gemini-4-hydrogen":
            return "gemini-4-hydrogen-sonar", thinking_level

        # Gemini 3.8 Flash -> direct upstream model gemini-3.8-flash-tiered
        if lower_raw == "gemini-3.8-flash-tiered" or lower_base == "gemini-3.8-flash":
            return "gemini-3.8-flash-tiered", thinking_level

        # Claude 5.5 models support direct v1internal:generateContent with suffixed slugs
        if lower_base in ("claude-sonnet-5-5", "claude-opus-5-5"):
            target_effort = effective_effort or "high"
            if target_effort in ("xhigh", "max"):
                target_effort = "high"
            return f"{lower_base}-{target_effort}", None

        # agy-only slugs (Neon, Argon, Orchestrators) do not exist on v1internal:generateContent
        # -> map gracefully to configured direct_vision_model (default: gemini-4-hydrogen-sonar)
        if (
            lower_base in ("gemini-4-neon", "gemini-4-argon", "gemini-4-carbon")
            or "orchestrator" in lower_raw
        ):
            logger.info(
                "[Vision] Model '%s' is not directly addressable on v1internal:generateContent; "
                "routing direct multimodal request to '%s' (thinkingLevel=%s).",
                raw_model,
                fallback_model,
                thinking_level,
            )
            fb_thinking = thinking_level if fallback_model in THINKING_LEVEL_MODELS else None
            return fallback_model, fb_thinking

        # Pass through any other explicit direct model ID (e.g. gemini-3-flash, gemini-2.5-flash)
        out_thinking = thinking_level if raw_model in THINKING_LEVEL_MODELS else None
        return raw_model, out_thinking

    async def _convert_part(self, part: Any, max_bytes: int) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Convert one OpenAI content part to a Gemini part dict. Returns (part_dict, is_image)."""
        if isinstance(part, str):
            return ({"text": part}, False) if part else (None, False)

        if not isinstance(part, dict):
            raise DirectVisionError(400, f"Unsupported message content part type: {type(part).__name__}")

        ptype = str(part.get("type", "")).lower()

        if ptype in ("text", "input_text") or (not ptype and "text" in part and not _is_media_part(part)):
            text = part.get("text")
            if text is None:
                return None, False
            return {"text": str(text)}, False

        # OpenAI standard: {"type": "image_url", "image_url": {"url": "..."}} or string shorthand
        if ptype in ("image_url", "input_image") or "image_url" in part:
            img_field = part.get("image_url")
            if isinstance(img_field, dict):
                url = img_field.get("url")
            elif isinstance(img_field, str):
                url = img_field
            else:
                url = part.get("url")

            if not isinstance(url, str) or not url.strip():
                raise DirectVisionError(400, "Missing 'url' in image_url content part.")

            url_stripped = url.strip()
            if url_stripped.lower().startswith("data:"):
                mime_type, b64_data = parse_data_uri(url_stripped, max_bytes=max_bytes)
            else:
                mime_type, b64_data = await fetch_remote_image(url_stripped, max_bytes=max_bytes)

            return {"inlineData": {"mimeType": mime_type, "data": b64_data}}, True

        # Anthropic-style base64 block: {"type": "image", "source": {"type": "base64", "media_type": ..., "data": ...}}
        if ptype == "image" and isinstance(part.get("source"), dict):
            src = part["source"]
            if src.get("type") == "base64":
                media_type = _normalize_mime(str(src.get("media_type", "")))
                raw_data = str(src.get("data", ""))
                mime_type, b64_data = parse_data_uri(
                    f"data:{media_type};base64,{raw_data}",
                    max_bytes=max_bytes,
                )
                return {"inlineData": {"mimeType": mime_type, "data": b64_data}}, True
            if src.get("type") == "url" and isinstance(src.get("url"), str):
                mime_type, b64_data = await fetch_remote_image(src["url"], max_bytes=max_bytes)
                return {"inlineData": {"mimeType": mime_type, "data": b64_data}}, True
            raise DirectVisionError(400, "Unsupported 'image.source' format.")

        # Direct Gemini inlineData / inline_data passthrough
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict):
            mime = _normalize_mime(str(inline.get("mimeType") or inline.get("mime_type") or ""))
            data = str(inline.get("data") or "")
            mime_type, b64_data = parse_data_uri(f"data:{mime};base64,{data}", max_bytes=max_bytes)
            return {"inlineData": {"mimeType": mime_type, "data": b64_data}}, True

        raise DirectVisionError(400, f"Unsupported content block type: '{ptype or 'unknown'}'.")

    async def build_cloud_code_request(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        effort: Optional[str] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, Dict[str, Any], int]:
        """
        Convert OpenAI ChatCompletion parameters into a Cloud Code v1internal request body.
        Returns (upstream_model, request_body, image_count).
        """
        if not messages:
            raise DirectVisionError(400, "messages list cannot be empty")

        max_bytes = int(self.settings.direct_mode_max_image_mb * 1024 * 1024)
        upstream_model, thinking_level = self.resolve_direct_model(model, effort)
        resp_mime, resp_schema, resp_system_hint = _parse_response_format(
            response_format,
            upstream_model,
        )

        system_texts: List[str] = []
        contents: List[Dict[str, Any]] = []
        image_count = 0

        for msg in messages:
            role = (msg.role or "user").lower()
            if role in ("system", "developer"):
                txt = extract_text_from_content(msg.content).strip()
                if txt:
                    system_texts.append(txt)
                continue

            gemini_role = "model" if role == "assistant" else "user"
            parts: List[Dict[str, Any]] = []

            if isinstance(msg.content, str):
                if msg.content:
                    parts.append({"text": msg.content})
            elif isinstance(msg.content, list):
                for item in msg.content:
                    converted, is_img = await self._convert_part(item, max_bytes=max_bytes)
                    if converted is not None:
                        parts.append(converted)
                        if is_img:
                            image_count += 1
            else:
                parts.append({"text": str(msg.content)})

            if not parts:
                continue

            # Merge adjacent turns of the same role for strict Gemini API compatibility
            if contents and contents[-1]["role"] == gemini_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": gemini_role, "parts": parts})

        if not contents:
            raise DirectVisionError(400, "At least one non-empty user or assistant message is required.")

        if resp_system_hint:
            system_texts.append(resp_system_hint)

        inner_request: Dict[str, Any] = {"contents": contents}

        if system_texts:
            inner_request["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_texts)}]
            }

        generation_config: Dict[str, Any] = {}
        if temperature is not None:
            generation_config["temperature"] = temperature
        if top_p is not None:
            generation_config["topP"] = top_p
        if max_tokens is not None:
            generation_config["maxOutputTokens"] = max_tokens
        if thinking_level:
            generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
        if resp_mime:
            generation_config["responseMimeType"] = resp_mime
        if resp_schema is not None:
            generation_config["responseSchema"] = resp_schema

        if generation_config:
            inner_request["generationConfig"] = generation_config

        payload: Dict[str, Any] = {
            "model": upstream_model,
            "request": inner_request,
        }
        return upstream_model, payload, image_count

    async def prepare_request(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        effort: Optional[str] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> PreparedDirectRequest:
        """
        Validate rotator connectivity and build the Cloud Code payload upfront so
        client errors (400) and offline rotator (503) return proper HTTP statuses
        even when stream=True.
        """
        rotator_url = (self.settings.rotator_url or "").rstrip("/")
        if not rotator_url:
            raise DirectVisionError(
                503,
                "Direct vision mode requires ROTATOR_URL to be configured.",
            )

        upstream_model, request_body, image_count = await self.build_cloud_code_request(
            messages=messages,
            model=model,
            effort=effort,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            response_format=response_format,
        )

        alive = await app_config.is_rotator_alive(rotator_url)
        if not alive:
            raise DirectVisionError(
                503,
                f"Direct vision mode requires antigravity-rotator to be running at {rotator_url}.",
            )

        return PreparedDirectRequest(
            rotator_url=rotator_url,
            upstream_model=upstream_model,
            response_model=upstream_model,
            request_body=request_body,
            image_count=image_count,
        )

    async def _fetch_project_id(self, rotator_url: str, force_refresh: bool = False) -> Optional[str]:
        """Resolve cloudaicompanionProject from loadCodeAssist if an upstream requires it."""
        now = time.time()
        if not force_refresh and self._cached_project_id and (now - self._project_cached_at < 300):
            return self._cached_project_id

        async with self._project_lock:
            now = time.time()
            if not force_refresh and self._cached_project_id and (now - self._project_cached_at < 300):
                return self._cached_project_id

            try:
                async with self._http_session(timeout=15.0) as client:
                    resp = await client.post(
                        f"{rotator_url}/v1internal:loadCodeAssist",
                        headers=self._headers(),
                        json={"metadata": {"ideType": "ANTIGRAVITY"}},
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    proj = data.get("cloudaicompanionProject") if isinstance(data, dict) else None
                    if isinstance(proj, dict):
                        proj = proj.get("id") or proj.get("projectId")
                    if isinstance(proj, str) and proj:
                        self._cached_project_id = proj
                        self._project_cached_at = time.time()
                        return proj
            except Exception as exc:
                logger.debug("[Vision] loadCodeAssist fallback failed: %s", exc)

        return None

    @staticmethod
    def _needs_project_retry(status_code: int, body_text: str) -> bool:
        return status_code in (400, 403) and "project" in body_text.lower()

    @staticmethod
    def _extract_error_message(status_code: int, body_text: str) -> str:
        try:
            data = json.loads(body_text)
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict) and err.get("message"):
                    return str(err["message"])
        except (ValueError, TypeError):
            pass
        snippet = body_text.strip()[:300]
        return snippet or f"Upstream returned HTTP {status_code}"

    async def run_sync(self, prepared: PreparedDirectRequest) -> Dict[str, Any]:
        """Execute a non-streaming direct multimodal request via antigravity-rotator."""
        chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created_time = int(time.time())
        url = f"{prepared.rotator_url}/v1internal:generateContent"
        body = dict(prepared.request_body)

        logger.info(
            "[Vision] Direct generateContent model=%s images=%d",
            prepared.upstream_model,
            prepared.image_count,
        )

        try:
            async with self._http_session(timeout=self.settings.direct_mode_timeout) as client:
                resp = await client.post(url, headers=self._headers(), json=body)
                if resp.status_code != 200 and self._needs_project_retry(resp.status_code, resp.text):
                    project_id = await self._fetch_project_id(prepared.rotator_url, force_refresh=True)
                    if project_id:
                        body = {**body, "project": project_id}
                        resp = await client.post(url, headers=self._headers(), json=body)
        except httpx.TimeoutException as exc:
            raise DirectVisionError(504, f"Direct upstream request timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise DirectVisionError(502, f"Direct upstream connection failed: {exc}") from exc

        if resp.status_code != 200:
            err_msg = self._extract_error_message(resp.status_code, resp.text)
            logger.error("[Vision] Direct generateContent failed (%d): %s", resp.status_code, err_msg)
            mapped_status = resp.status_code if 400 <= resp.status_code < 600 else 502
            raise DirectVisionError(mapped_status, err_msg)

        try:
            data = resp.json()
        except ValueError as exc:
            raise DirectVisionError(502, f"Invalid JSON from direct upstream: {exc}") from exc

        inner = data.get("response", data) if isinstance(data, dict) else {}
        candidates = inner.get("candidates") if isinstance(inner, dict) else None
        candidate = candidates[0] if isinstance(candidates, list) and candidates else {}

        full_text = _extract_non_thought_text(candidate)
        raw_finish = candidate.get("finishReason")
        if not raw_finish and isinstance(inner.get("promptFeedback"), dict) and inner["promptFeedback"].get("blockReason"):
            raw_finish = "SAFETY"
        finish_reason = _map_finish_reason(raw_finish)
        usage = _extract_usage(inner)

        return {
            "id": chat_id,
            "object": "chat.completion",
            "created": created_time,
            "model": prepared.response_model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": full_text,
                    },
                    "finish_reason": finish_reason,
                }
            ],
            "usage": usage,
        }

    async def stream_openai_chunks(
        self,
        prepared: PreparedDirectRequest,
    ) -> AsyncGenerator[str, None]:
        """Stream a direct multimodal response formatted as OpenAI SSE chunks."""
        chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created_time = int(time.time())
        url = f"{prepared.rotator_url}/v1internal:streamGenerateContent?alt=sse"
        body = dict(prepared.request_body)

        logger.info(
            "[Vision] Direct streamGenerateContent model=%s images=%d",
            prepared.upstream_model,
            prepared.image_count,
        )

        # Confirm stream establishment immediately (matches AgyBridge SSE contract)
        yield format_openai_chunk(
            chat_id=chat_id,
            model=prepared.response_model,
            delta_content="",
            created=created_time,
        )

        last_usage: Dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        finish_reason = "stop"

        try:
            async with self._http_session(timeout=self.settings.direct_mode_timeout) as client:
                for attempt in range(2):
                    async with client.stream("POST", url, headers=self._headers(), json=body) as resp:
                        if resp.status_code != 200:
                            err_bytes = await resp.aread()
                            err_text = err_bytes.decode("utf-8", errors="replace")
                            if attempt == 0 and self._needs_project_retry(resp.status_code, err_text):
                                project_id = await self._fetch_project_id(
                                    prepared.rotator_url,
                                    force_refresh=True,
                                )
                                if project_id:
                                    body = {**body, "project": project_id}
                                    continue

                            err_msg = self._extract_error_message(resp.status_code, err_text)
                            logger.error(
                                "[Vision] Direct stream failed (%d): %s",
                                resp.status_code,
                                err_msg,
                            )
                            yield format_openai_chunk(
                                chat_id=chat_id,
                                model=prepared.response_model,
                                delta_content=f"\n[Error: {err_msg}]",
                                finish_reason="stop",
                                created=created_time,
                            )
                            yield format_openai_done()
                            return

                        async for line in resp.aiter_lines():
                            stripped = line.strip()
                            if not stripped or not stripped.startswith("data:"):
                                continue
                            payload_str = stripped[len("data:") :].strip()
                            if not payload_str or payload_str == "[DONE]":
                                continue
                            try:
                                event = json.loads(payload_str)
                            except ValueError:
                                logger.warning("[Vision] Unparseable SSE chunk: %s", payload_str[:200])
                                continue

                            inner = event.get("response", event) if isinstance(event, dict) else {}
                            if not isinstance(inner, dict):
                                continue

                            if "usageMetadata" in inner:
                                last_usage = _extract_usage(inner)

                            candidates = inner.get("candidates")
                            if isinstance(candidates, list) and candidates:
                                cand = candidates[0]
                                if isinstance(cand, dict):
                                    text_delta = _extract_non_thought_text(cand)
                                    if text_delta:
                                        yield format_openai_chunk(
                                            chat_id=chat_id,
                                            model=prepared.response_model,
                                            delta_content=text_delta,
                                            created=created_time,
                                        )
                                    if cand.get("finishReason"):
                                        finish_reason = _map_finish_reason(cand.get("finishReason"))
                        break

        except asyncio.CancelledError:
            logger.info("[Vision] Client disconnected / direct stream cancelled.")
            raise
        except httpx.HTTPError as exc:
            logger.error("[Vision] Direct stream HTTP error: %s", exc)
            yield format_openai_chunk(
                chat_id=chat_id,
                model=prepared.response_model,
                delta_content=f"\n[Error: Direct upstream connection failed: {exc}]",
                finish_reason="stop",
                created=created_time,
            )
            yield format_openai_done()
            return

        yield format_openai_chunk(
            chat_id=chat_id,
            model=prepared.response_model,
            finish_reason=finish_reason,
            usage=last_usage,
            created=created_time,
        )
        yield format_openai_done()


    async def materialize_media_for_agy(
        self,
        messages: List[ChatMessage],
        conversation_id: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, Optional[str], int]:
        """
        Save any media/image attachments from OpenAI messages into a temporary directory
        and construct a prompt referencing the local file paths for agy CLI (--add-dir).
        Returns (prompt_text, temp_dir_or_None, attachment_count).
        Caller is responsible for removing temp_dir when done.
        """
        if not messages:
            raise DirectVisionError(400, "messages list cannot be empty")

        max_bytes = int(self.settings.direct_mode_max_image_mb * 1024 * 1024)
        target_messages = [messages[-1]] if conversation_id else messages
        temp_dir: Optional[str] = None
        attachment_count = 0
        formatted_turns: List[str] = []

        try:
            for msg in target_messages:
                role = (msg.role or "user").lower()
                if isinstance(msg.content, str):
                    turn_text = msg.content
                elif isinstance(msg.content, list):
                    turn_parts: List[str] = []
                    for part in msg.content:
                        converted, is_media = await self._convert_part(part, max_bytes=max_bytes)
                        if not converted:
                            continue
                        if is_media and "inlineData" in converted:
                            inline = converted["inlineData"]
                            mime = inline.get("mimeType", "image/png")
                            raw_bytes = base64.b64decode(inline["data"])
                            if temp_dir is None:
                                temp_dir = tempfile.mkdtemp(prefix="agy_media_")
                            attachment_count += 1
                            ext = MIME_TO_EXT.get(mime, ".bin")
                            file_path = os.path.join(temp_dir, f"attachment_{attachment_count}{ext}")
                            with open(file_path, "wb") as fh:
                                fh.write(raw_bytes)
                            turn_parts.append(f"[Attached file {attachment_count}: {file_path}]")
                        elif "text" in converted:
                            turn_parts.append(converted["text"])
                    turn_text = "\n".join(turn_parts)
                else:
                    turn_text = str(msg.content)

                if len(target_messages) == 1:
                    formatted_turns.append(turn_text)
                elif role in ("system", "developer"):
                    formatted_turns.append(f"[System Instruction]:\n{turn_text}")
                elif role == "assistant":
                    formatted_turns.append(f"[Assistant]:\n{turn_text}")
                else:
                    formatted_turns.append(f"[User]:\n{turn_text}")

            prompt = "\n\n".join(formatted_turns)

            if attachment_count > 0:
                prompt = (
                    "Inspect the attached local file(s) using your file-reading tool before answering.\n\n"
                    + prompt
                )

            if isinstance(response_format, dict):
                fmt_type = response_format.get("type")
                if fmt_type == "json_object":
                    prompt += "\n\nRespond with a valid JSON object only."
                elif fmt_type == "json_schema":
                    schema_block = response_format.get("json_schema") or {}
                    schema = schema_block.get("schema") if isinstance(schema_block, dict) else None
                    if isinstance(schema, dict):
                        prompt += (
                            "\n\nRespond with valid JSON only, strictly conforming to this JSON Schema:\n"
                            + json.dumps(schema, ensure_ascii=False)
                        )
                    else:
                        prompt += "\n\nRespond with valid JSON only."

            return prompt, temp_dir, attachment_count
        except Exception:
            if temp_dir and os.path.isdir(temp_dir):
                shutil.rmtree(temp_dir, ignore_errors=True)
            raise


direct_client = DirectVisionClient()
