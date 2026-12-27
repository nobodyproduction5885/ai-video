from __future__ import annotations

import logging
import logging.handlers
import sys
from collections.abc import Iterable
from pathlib import Path

from rich.logging import RichHandler

from .config import SETTINGS


def _has_rich_handler(handlers: Iterable[logging.Handler]) -> bool:
    return any(isinstance(handler, RichHandler) for handler in handlers)


def _ensure_log_directory() -> Path:
    """Ensure the log directory exists."""
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    return log_dir


def setup_logging(level: str = "INFO", enable_file_logging: bool = True) -> None:
    """Configure comprehensive logging with Rich console output and optional file logging."""
    root_logger = logging.getLogger()

    # Clear existing handlers if we're reconfiguring
    if root_logger.handlers:
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)

    root_logger.setLevel(level.upper())

    # Console handler with Rich formatting
    console_handler = RichHandler(rich_tracebacks=True, markup=True, show_time=True, show_path=True)
    console_handler.setLevel(level.upper())
    root_logger.addHandler(console_handler)

    # File handlers for production logging
    if enable_file_logging:
        log_dir = _ensure_log_directory()

        # Main application log with rotation
        app_log_file = log_dir / "video_studio.log"
        file_handler = logging.handlers.RotatingFileHandler(
            app_log_file,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",  # 10MB
        )
        file_formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
        file_handler.setFormatter(file_formatter)
        file_handler.setLevel(logging.INFO)
        root_logger.addHandler(file_handler)

        # Error log for warnings and errors only
        error_log_file = log_dir / "errors.log"
        error_handler = logging.handlers.RotatingFileHandler(
            error_log_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",  # 5MB
        )
        error_handler.setFormatter(file_formatter)
        error_handler.setLevel(logging.WARNING)
        root_logger.addHandler(error_handler)

    # Configure specific loggers
    configure_third_party_loggers()


def configure_third_party_loggers() -> None:
    """Configure logging levels for third-party libraries."""
    # Reduce noise from common libraries
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    logging.getLogger("fastapi").setLevel(logging.INFO)
    logging.getLogger("opencv").setLevel(logging.WARNING)
    logging.getLogger("PIL").setLevel(logging.WARNING)
    logging.getLogger("matplotlib").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Get a configured logger for a module."""
    return logging.getLogger(name)


def log_system_info() -> None:
    """Log basic system information at startup."""
    logger = get_logger(__name__)
    logger.info("Video Studio starting up...")
    logger.info(f"Python version: {sys.version}")
    logger.info(f"Log level: {SETTINGS.log_level}")
    logger.info(f"Workspace: {Path.cwd()}")
    logger.info("=" * 50)
