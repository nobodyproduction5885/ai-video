from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


# Load .env if present so everything (CLI, server, tests) shares the same config.
load_dotenv()


def _strip_inline_comment(value: str) -> str:
    return value.split("#", 1)[0].strip()


def _get_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    value = _strip_inline_comment(value).lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def _int_from_env(key: str, default: int) -> int:
    raw = os.getenv(key)
    if raw is None:
        return default
    cleaned = _strip_inline_comment(raw)
    if not cleaned:
        return default
    return int(cleaned)


@dataclass
class Settings:
    # Video processing settings
    video_backend: str = field(default_factory=lambda: os.getenv("VIDEO_BACKEND", "opencv"))
    max_video_size: int = field(
        default_factory=lambda: _int_from_env("MAX_VIDEO_SIZE", default=100)
    )  # MB
    supported_formats: str = field(
        default_factory=lambda: os.getenv("SUPPORTED_FORMATS", "mp4,avi,mov,webm")
    )

    # AI model settings
    model_name: str = field(default_factory=lambda: os.getenv("MODEL_NAME", "llama3.2:3b"))
    ollama_host: str = field(
        default_factory=lambda: os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    )

    # Processing settings
    n_ctx: int = field(default_factory=lambda: _int_from_env("N_CTX", default=4096))
    n_threads: int = field(default_factory=lambda: _int_from_env("N_THREADS", default=0))
    temperature: float = field(default_factory=lambda: float(os.getenv("TEMPERATURE", "0.7")))

    # Studio settings
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    fastapi_host: str = field(default_factory=lambda: os.getenv("FASTAPI_HOST", "127.0.0.1"))
    fastapi_port: int = field(default_factory=lambda: _int_from_env("FASTAPI_PORT", default=8001))

    def __post_init__(self) -> None:
        self.video_backend = (self.video_backend or "opencv").strip().lower()
        if self.video_backend not in {"opencv", "ffmpeg", "moviepy"}:
            raise ValueError("VIDEO_BACKEND must be 'opencv', 'ffmpeg', or 'moviepy'")
        self.log_level = (self.log_level or "INFO").strip().upper()


SETTINGS = Settings()
