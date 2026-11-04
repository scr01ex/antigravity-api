import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.config import get_settings


def setup_logging():
    """
    Configure application logging using RotatingFileHandler.
    Matches the pattern used in antigravity-rotator:
    5 MB maximum file size, 2 backup files, UTF-8 encoding.
    """
    settings = get_settings()
    log_file = Path(settings.log_file).resolve()
    max_bytes = settings.log_max_bytes
    backup_count = settings.log_backup_count

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG if settings.debug else logging.INFO)

    # Avoid duplicate handlers if setup_logging is called multiple times
    if getattr(root_logger, "_rotating_handler_configured", False):
        return

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    for uvicorn_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        u_log = logging.getLogger(uvicorn_name)
        u_log.handlers = [console_handler, file_handler]
        u_log.propagate = False

    # Silence noisy third-party HTTP client libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    # Global uncaught exception hook (matches rotator behavior)
    def _handle_exception(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logging.getLogger("antigravity").critical(
            "Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback)
        )

    sys.excepthook = _handle_exception
    root_logger._rotating_handler_configured = True
