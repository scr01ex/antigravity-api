import asyncio
import logging
import socket
from functools import lru_cache
from typing import Optional, Tuple
from urllib.parse import urlparse
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("antigravity.config")


class Settings(BaseSettings):
    host: str = "127.0.0.1"
    port: int = 8000
    debug: bool = False

    agy_path: str = "agy"
    rotator_url: Optional[str] = "http://127.0.0.1:8888"
    safe_mode: bool = True
    default_model: str = "gemini-4-hydrogen-high"
    api_session_prefix: str = "[API] "

    # Direct HTTP/SSE path via antigravity-rotator (no agy subprocess)
    default_direct_mode: bool = False
    vision_via_agy_cli: bool = True
    auto_cleanup_api_conversations: bool = True
    direct_mode_model: str = Field(
        default="gemini-4-hydrogen-sonar",
        validation_alias=AliasChoices(
            "direct_mode_model",
            "DIRECT_MODE_MODEL",
            "direct_vision_model",
            "DIRECT_VISION_MODEL",
        ),
    )
    direct_mode_timeout: float = Field(
        default=120.0,
        validation_alias=AliasChoices(
            "direct_mode_timeout",
            "DIRECT_MODE_TIMEOUT",
            "direct_vision_timeout",
            "DIRECT_VISION_TIMEOUT",
        ),
    )
    direct_mode_max_image_mb: float = Field(
        default=20.0,
        validation_alias=AliasChoices(
            "direct_mode_max_image_mb",
            "DIRECT_MODE_MAX_IMAGE_MB",
            "direct_vision_max_image_mb",
            "DIRECT_VISION_MAX_IMAGE_MB",
        ),
    )

    # Backward-compatible attribute aliases for legacy DIRECT_VISION_* naming
    @property
    def direct_vision_model(self) -> str:
        return self.direct_mode_model

    @property
    def direct_vision_timeout(self) -> float:
        return self.direct_mode_timeout

    @property
    def direct_vision_max_image_mb(self) -> float:
        return self.direct_mode_max_image_mb

    # Logging settings (matches rotator: 5MB limit, 2 backups)
    log_file: str = "api.log"
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 2

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )


@lru_cache()
def get_settings() -> Settings:
    return Settings()


def _parse_host_port(url: Optional[str]) -> Optional[Tuple[str, int]]:
    if not url:
        return None
    parsed = urlparse(url.strip())
    if not parsed.hostname:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.hostname, port


async def is_rotator_alive(url: Optional[str] = None, timeout: float = 1.0) -> bool:
    """
    Check if Antigravity Rotator is listening at the given URL via a fast local TCP connect.
    Avoids sending HTTP GET / through the proxy to upstream Google servers.
    """
    target_url = url or get_settings().rotator_url
    host_port = _parse_host_port(target_url)
    if not host_port:
        return False
    host, port = host_port
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except (OSError, asyncio.TimeoutError):
        return False
    except Exception as exc:
        logger.debug("Rotator check exception: %s", exc)
        return False


def is_rotator_alive_sync(url: Optional[str] = None, timeout: float = 1.0) -> bool:
    """
    Synchronous TCP reachability check for rotator availability.
    """
    target_url = url or get_settings().rotator_url
    host_port = _parse_host_port(target_url)
    if not host_port:
        return False
    host, port = host_port
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False
    except Exception as exc:
        logger.debug("Rotator sync check exception: %s", exc)
        return False
