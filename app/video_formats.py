"""
Video format compatibility and validation utilities for Video Studio.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)


@dataclass
class VideoFormat:
    """Video format specification."""

    extension: str
    name: str
    mime_type: str
    max_size_mb: int
    supports_audio: bool
    supports_subtitles: bool
    quality_levels: list[str]
    typical_codecs: list[str]
    description: str


# Comprehensive video format compatibility matrix
VIDEO_FORMATS = {
    ".mp4": VideoFormat(
        extension=".mp4",
        name="MP4",
        mime_type="video/mp4",
        max_size_mb=500,
        supports_audio=True,
        supports_subtitles=True,
        quality_levels=["low", "medium", "high", "4k"],
        typical_codecs=["h264", "h265", "av1"],
        description="Most widely supported format, excellent for web and mobile",
    ),
    ".avi": VideoFormat(
        extension=".avi",
        name="AVI",
        mime_type="video/x-msvideo",
        max_size_mb=1000,
        supports_audio=True,
        supports_subtitles=False,
        quality_levels=["low", "medium", "high"],
        typical_codecs=["xvid", "divx", "h264"],
        description="Legacy format with wide compatibility but larger file sizes",
    ),
    ".mov": VideoFormat(
        extension=".mov",
        name="QuickTime",
        mime_type="video/quicktime",
        max_size_mb=750,
        supports_audio=True,
        supports_subtitles=True,
        quality_levels=["low", "medium", "high", "4k"],
        typical_codecs=["h264", "prores", "h265"],
        description="Apple format, excellent quality, preferred for professional editing",
    ),
    ".mkv": VideoFormat(
        extension=".mkv",
        name="Matroska",
        mime_type="video/x-matroska",
        max_size_mb=1000,
        supports_audio=True,
        supports_subtitles=True,
        quality_levels=["low", "medium", "high", "4k", "8k"],
        typical_codecs=["h264", "h265", "av1", "vp9"],
        description="Open format with excellent subtitle and multi-audio support",
    ),
    ".webm": VideoFormat(
        extension=".webm",
        name="WebM",
        mime_type="video/webm",
        max_size_mb=200,
        supports_audio=True,
        supports_subtitles=True,
        quality_levels=["low", "medium", "high"],
        typical_codecs=["vp8", "vp9", "av1"],
        description="Web-optimized open format, great for streaming",
    ),
    ".flv": VideoFormat(
        extension=".flv",
        name="Flash Video",
        mime_type="video/x-flv",
        max_size_mb=300,
        supports_audio=True,
        supports_subtitles=False,
        quality_levels=["low", "medium"],
        typical_codecs=["h264", "vp6"],
        description="Legacy web format, limited modern support",
    ),
    ".wmv": VideoFormat(
        extension=".wmv",
        name="Windows Media Video",
        mime_type="video/x-ms-wmv",
        max_size_mb=500,
        supports_audio=True,
        supports_subtitles=False,
        quality_levels=["low", "medium", "high"],
        typical_codecs=["wmv", "vc1"],
        description="Microsoft format, Windows-optimized",
    ),
}


def get_format_info(file_path: Path) -> VideoFormat | None:
    """Get format information for a video file."""
    extension = file_path.suffix.lower()
    return VIDEO_FORMATS.get(extension)


def is_supported_format(file_path: Path) -> bool:
    """Check if a video format is supported."""
    return get_format_info(file_path) is not None


def validate_video_file(file_path: Path, max_size_mb: int | None = None) -> dict[str, Any]:
    """
    Validate a video file for upload.

    Returns:
        Dictionary with validation results and metadata
    """
    result: dict[str, Any] = {
        "valid": False,
        "errors": [],
        "warnings": [],
        "format_info": None,
        "file_size_mb": 0,
    }

    try:
        # Check if file exists
        if not file_path.exists():
            result["errors"].append("File does not exist")
            return result

        # Check file size
        file_size_bytes = file_path.stat().st_size
        file_size_mb = file_size_bytes / (1024 * 1024)
        result["file_size_mb"] = round(file_size_mb, 2)

        # Check format support
        format_info = get_format_info(file_path)
        if not format_info:
            result["errors"].append(f"Unsupported video format: {file_path.suffix}")
            return result

        result["format_info"] = format_info

        # Check file size against format limits
        format_max_size = max_size_mb or format_info.max_size_mb
        if file_size_mb > format_max_size:
            result["errors"].append(
                f"File size ({file_size_mb:.1f}MB) exceeds limit ({format_max_size}MB)"
            )
            return result

        # Warnings for large files
        if file_size_mb > format_info.max_size_mb * 0.8:
            result["warnings"].append("File is quite large and may take longer to process")

        # Check if file is readable
        try:
            with file_path.open("rb") as f:
                # Read first few bytes to verify file integrity
                header = f.read(1024)
                if len(header) < 100:
                    result["errors"].append("File appears to be corrupted or too small")
                    return result
        except Exception as e:
            result["errors"].append(f"Cannot read file: {e}")
            return result

        # If we get here, the file is valid
        result["valid"] = True
        logger.info(
            f"Video file validated: {file_path.name} ({file_size_mb:.1f}MB, {format_info.name})"
        )

    except Exception as e:
        result["errors"].append(f"Validation error: {e}")
        logger.error(f"Error validating video file {file_path}: {e}")

    return result


def get_recommended_formats() -> list[VideoFormat]:
    """Get list of recommended video formats for upload."""
    return [
        VIDEO_FORMATS[".mp4"],
        VIDEO_FORMATS[".mov"],
        VIDEO_FORMATS[".mkv"],
        VIDEO_FORMATS[".webm"],
    ]


def get_format_compatibility_matrix() -> dict[str, Any]:
    """Get comprehensive format compatibility information."""
    return {
        "supported_formats": {
            ext: {
                "name": fmt.name,
                "mime_type": fmt.mime_type,
                "max_size_mb": fmt.max_size_mb,
                "supports_audio": fmt.supports_audio,
                "supports_subtitles": fmt.supports_subtitles,
                "quality_levels": fmt.quality_levels,
                "typical_codecs": fmt.typical_codecs,
                "description": fmt.description,
            }
            for ext, fmt in VIDEO_FORMATS.items()
        },
        "recommended_formats": [".mp4", ".mov", ".mkv"],
        "web_optimized_formats": [".mp4", ".webm"],
        "professional_formats": [".mov", ".mkv"],
        "legacy_formats": [".avi", ".flv", ".wmv"],
    }
