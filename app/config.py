import logging
from functools import lru_cache
from typing import Optional
import httpx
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

    # Direct multimodal / vision path via antigravity-rotator (no agy subprocess)
    direct_vision_enabled: bool = True
    direct_vision_model: str = "gemini-4-hydrogen-sonar"
    direct_vision_timeout: float = 120.0
    direct_vision_max_image_mb: float = 20.0

    # Logging settings (matches rotator: 5MB limit, 2 backups)
    log_file: str = "api.log"
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 2

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache()
def get_settings() -> Settings:
    return Settings()


async def is_rotator_alive(url: Optional[str] = None, timeout: float = 1.0) -> bool:
    """
    Check if Antigravity Rotator is reachable at the given URL.
    Returns True if an HTTP connection is successfully established (any HTTP status code).
    """
    target_url = url or get_settings().rotator_url
    if not target_url:
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            # We just need to verify that port is open and server is listening
            await client.get(target_url)
            return True
    except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError):
        return False
    except Exception as exc:
        logger.debug("Rotator check exception: %s", exc)
        return False


def is_rotator_alive_sync(url: Optional[str] = None, timeout: float = 1.0) -> bool:
    """
    Synchronous check for rotator availability.
    """
    target_url = url or get_settings().rotator_url
    if not target_url:
        return False
    try:
        with httpx.Client(timeout=timeout) as client:
            client.get(target_url)
            return True
    except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError):
        return False
    except Exception as exc:
        logger.debug("Rotator sync check exception: %s", exc)
        return False
