"""
Test configuration and fixtures for Video Studio tests.
"""

import shutil
import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """Create a temporary directory for tests."""
    temp_path = Path(tempfile.mkdtemp())
    try:
        yield temp_path
    finally:
        shutil.rmtree(temp_path, ignore_errors=True)


@pytest.fixture
def sample_video_path() -> Path:
    """Path to a sample video file for testing."""
    # This would be a small test video file
    return Path(__file__).parent / "fixtures" / "sample.mp4"


@pytest.fixture
def test_config():
    """Test configuration settings."""
    return {
        "log_level": "DEBUG",
        "temp_dir": "/tmp/video-studio-test",
        "max_video_size": 100 * 1024 * 1024,  # 100MB
    }
