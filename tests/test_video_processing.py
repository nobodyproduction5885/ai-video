"""Real regression coverage replaces the original unconditional placeholders."""

from __future__ import annotations

from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from app.media_runtime import parse_frame_rate
from app.video_processing import VideoMetadata, VideoProcessor, validate_video_file


def test_init_and_supported_formats():
    with VideoProcessor() as processor:
        assert processor._video_capture is None
        assert ".mp4" in processor.SUPPORTED_FORMATS


def test_metadata_creation():
    metadata = VideoMetadata(10.0, 1920, 1080, 30.0, 300, "h264", 5000000, "mp4")
    assert (metadata.duration, metadata.width, metadata.height, metadata.fps) == (
        10,
        1920,
        1080,
        30,
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("30000/1001", 30000 / 1001),
        ("24", 24),
        ("29.97", 29.97),
        ("0/0", 0),
        ("N/A", 0),
        ("-30/1", 0),
        (None, 0),
        ("__import__('os').system('false')", 0),
        ("1" * 100, 0),
    ],
)
def test_bounded_frame_rate_parser(value, expected):
    assert parse_frame_rate(value) == expected


def fake_capture(fps=30, count=4):
    cap = Mock()
    cap.get.side_effect = lambda prop: fps if prop == cv2.CAP_PROP_FPS else count
    cap.read.return_value = (True, np.zeros((16, 16, 3), dtype=np.uint8))
    return cap


def test_subframe_interval_always_advances():
    processor = VideoProcessor()
    cap = fake_capture()
    processor._video_capture = cap
    frames = processor.extract_frames(interval=0.00001)
    assert [frame.frame_number for frame in frames] == [0, 1, 2, 3]
    assert cap.read.call_count == 4
    assert processor.extract_frames(end_time=0) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"interval": 0},
        {"interval": -1},
        {"interval": float("nan")},
        {"start_time": -1},
        {"end_time": -1},
        {"max_frames": True},
        {"max_frames": -1},
        {"max_frames": 0},
    ],
)
def test_invalid_extraction_ranges_do_not_read(kwargs):
    processor = VideoProcessor()
    processor._video_capture = fake_capture()
    assert processor.extract_frames(**kwargs) == []
    processor._video_capture.read.assert_not_called()


def test_zero_fps_and_bad_metadata_are_safe(monkeypatch, tmp_path):
    processor = VideoProcessor()
    processor._video_capture = fake_capture(fps=0)
    assert processor.extract_frames() == []
    import app.video_processing as module

    monkeypatch.setattr(
        module,
        "probe_media",
        lambda _: {
            "streams": [{"codec_type": "video", "r_frame_rate": "0/0", "nb_frames": "N/A"}],
            "format": {"duration": "N/A"},
        },
    )
    metadata = processor._extract_metadata_ffprobe(tmp_path / "video.mp4")
    assert metadata.fps == 0 and metadata.frame_count == 0 and metadata.duration == 0


def test_compression_bitrate_uses_bits_not_kilobits(monkeypatch, tmp_path):
    processor = VideoProcessor()
    monkeypatch.setattr(
        processor,
        "get_metadata",
        lambda _: VideoMetadata(10, 320, 180, 12, 120, "h264", 0, "mp4", 1, 8000),
    )
    spy = Mock(return_value=True)
    monkeypatch.setattr(processor, "_transcode", spy)
    assert processor.compress_video(tmp_path / "in.mp4", tmp_path / "out.mp4", target_size_mb=1)
    options = spy.call_args.args[2]
    value = options[options.index("-b:v") + 1]
    assert value == str(int(8 * 1024 * 1024 * 0.97 / 10) - 128000)
    assert not value.endswith("k")
    assert not processor.compress_video(tmp_path / "in.mp4", tmp_path / "out.mp4", target_size_mb=0)


@pytest.mark.parametrize(
    "target,video,audio,muxer",
    [
        ("mp4", "libx264", "aac", "mp4"),
        ("webm", "libvpx-vp9", "libopus", "webm"),
        ("avi", "mpeg4", "libmp3lame", "avi"),
    ],
)
def test_target_format_controls_codecs(monkeypatch, tmp_path, target, video, audio, muxer):
    processor = VideoProcessor()
    spy = Mock(return_value=True)
    monkeypatch.setattr(processor, "_transcode", spy)
    assert processor.convert_format(tmp_path / "in.mp4", tmp_path / ("out." + target), target)
    options = spy.call_args.args[2]
    assert options[options.index("-c:v") + 1] == video
    assert options[options.index("-c:a") + 1] == audio
    assert options[options.index("-f") + 1] == muxer
    assert not processor.convert_format(tmp_path / "in.mp4", tmp_path / "out.wrong", target)


def test_format_invalid_and_nonexistent_file(tmp_path):
    assert not VideoProcessor().convert_format(tmp_path / "in.mp4", tmp_path / "out.exe", "exe")
    assert not validate_video_file(tmp_path / "missing.mp4")
