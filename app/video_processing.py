"""Legacy media utilities, retained with bounded execution and safe numeric parsing.

New productions use app.composition. Conversion/compression never overwrite an
existing output. A target size is an approximate single-pass budget, not a guarantee.
"""

from __future__ import annotations

import logging
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, overload

import cv2
import numpy as np

from .media_runtime import MediaError, parse_frame_rate, probe_media, run_tool


logger = logging.getLogger(__name__)


@dataclass
class VideoMetadata:
    duration: float
    width: int
    height: int
    fps: float
    frame_count: int
    codec: str
    bitrate: int
    format: str
    audio_channels: int = 0
    audio_sample_rate: int = 0


@dataclass
class VideoFrame:
    frame_number: int
    timestamp: float
    image: np.ndarray
    metadata: dict[str, Any]


@overload
def _number(value: Any, integer: Literal[True]) -> int: ...


@overload
def _number(value: Any, integer: Literal[False] = False) -> float: ...


def _number(value: Any, integer: bool = False) -> int | float:
    try:
        number = float(value)
        if not math.isfinite(number) or number < 0:
            return 0
        return int(number) if integer else number
    except (ValueError, TypeError, OverflowError):
        return 0


class VideoProcessor:
    SUPPORTED_FORMATS = {
        ".mp4": "mp4v",
        ".avi": "XVID",
        ".mov": "mp4v",
        ".mkv": "mp4v",
        ".webm": "VP80",
        ".flv": "FLV1",
        ".wmv": "WMV2",
    }
    ENCODING_PROFILES = {
        "mp4": ("libx264", "aac", "mp4"),
        "mov": ("libx264", "aac", "mov"),
        "mkv": ("libx264", "aac", "matroska"),
        "webm": ("libvpx-vp9", "libopus", "webm"),
        "avi": ("mpeg4", "libmp3lame", "avi"),
        "flv": ("flv", "libmp3lame", "flv"),
        "wmv": ("wmv2", "wmav2", "asf"),
    }

    def __init__(self) -> None:
        self._video_capture: cv2.VideoCapture | None = None
        self._current_video_path: Path | None = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def close(self):
        if self._video_capture is not None:
            self._video_capture.release()
        self._video_capture = None
        self._current_video_path = None

    def load_video(self, video_path: Path) -> bool:
        self.close()
        if not video_path.is_file():
            return False
        try:
            self._video_capture = cv2.VideoCapture(str(video_path.resolve()))
            if not self._video_capture.isOpened():
                self.close()
                return False
            self._current_video_path = video_path
            return True
        except (cv2.error, OSError):
            self.close()
            return False

    def get_metadata(self, video_path: Path | None = None) -> VideoMetadata | None:
        target = video_path or self._current_video_path
        if target is None or not target.is_file():
            return None
        return self._extract_metadata_ffprobe(target) or self._extract_metadata_opencv(target)

    def _extract_metadata_ffprobe(self, video_path: Path) -> VideoMetadata | None:
        try:
            data = probe_media(video_path)
            video = next((s for s in data["streams"] if s.get("codec_type") == "video"), None)
            audio: dict = next((s for s in data["streams"] if s.get("codec_type") == "audio"), {})
            if not video:
                return None
            info = data.get("format", {})
            return VideoMetadata(
                duration=_number(info.get("duration", video.get("duration", 0))),
                width=_number(video.get("width", 0), True),
                height=_number(video.get("height", 0), True),
                fps=parse_frame_rate(video.get("avg_frame_rate"))
                or parse_frame_rate(video.get("r_frame_rate")),
                frame_count=_number(video.get("nb_frames", 0), True),
                codec=video.get("codec_name", "unknown"),
                bitrate=_number(info.get("bit_rate", 0), True),
                format=info.get("format_name", "unknown"),
                audio_channels=_number(audio.get("channels", 0), True),
                audio_sample_rate=_number(audio.get("sample_rate", 0), True),
            )
        except (MediaError, ValueError, TypeError, KeyError):
            return None

    def _extract_metadata_opencv(self, video_path: Path) -> VideoMetadata | None:
        cap = cv2.VideoCapture(str(video_path.resolve()))
        try:
            if not cap.isOpened():
                return None
            fps = _number(cap.get(cv2.CAP_PROP_FPS))
            count = _number(cap.get(cv2.CAP_PROP_FRAME_COUNT), True)
            return VideoMetadata(
                count / fps if fps else 0,
                int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                fps,
                count,
                "unknown",
                0,
                video_path.suffix[1:],
            )
        except (cv2.error, ValueError, OverflowError):
            return None
        finally:
            cap.release()

    def extract_frames(
        self,
        start_time: float = 0,
        end_time: float | None = None,
        interval: float = 1.0,
        max_frames: int | None = None,
    ) -> list[VideoFrame]:
        """Sub-frame intervals advance at least one frame; invalid ranges return no frames."""
        if self._video_capture is None:
            return []
        try:
            if (
                not math.isfinite(interval)
                or interval <= 0
                or not math.isfinite(start_time)
                or start_time < 0
            ):
                return []
            if end_time is not None and (not math.isfinite(end_time) or end_time < start_time):
                return []
            if max_frames is not None and (type(max_frames) is not int or max_frames < 0):
                return []
            fps = self._video_capture.get(cv2.CAP_PROP_FPS)
            if not math.isfinite(fps) or fps <= 0:
                return []
            total = int(self._video_capture.get(cv2.CAP_PROP_FRAME_COUNT))
            start = int(start_time * fps)
            end = min(total, int(end_time * fps)) if end_time is not None else total
            step = max(1, int(interval * fps))
            frames: list[VideoFrame] = []
            allocated = 0
            for number in range(start, end, step):
                if max_frames is not None and len(frames) >= max_frames:
                    break
                self._video_capture.set(cv2.CAP_PROP_POS_FRAMES, number)
                ok, image = self._video_capture.read()
                if not ok:
                    break
                allocated += image.nbytes
                if allocated > 256 * 1024 * 1024 or len(frames) >= 10_000:
                    logger.error("Frame extraction exceeds memory budget; use smaller batches")
                    return []
                frames.append(
                    VideoFrame(
                        number,
                        number / fps,
                        image,
                        {
                            "width": image.shape[1],
                            "height": image.shape[0],
                            "channels": image.shape[2] if image.ndim > 2 else 1,
                        },
                    )
                )
            return frames
        except (ValueError, TypeError, OverflowError, cv2.error):
            return []

    def get_thumbnail(
        self, time_position: float = 0, size: tuple[int, int] = (320, 240)
    ) -> np.ndarray | None:
        if (
            len(size) != 2
            or any(type(n) is not int or not 1 <= n <= 4096 for n in size)
            or not math.isfinite(time_position)
            or time_position < 0
        ):
            return None
        frames = self.extract_frames(start_time=time_position, max_frames=1)
        return cv2.resize(frames[0].image, size) if frames else None

    def detect_scenes(
        self, threshold: float = 30.0, min_scene_length: int = 30
    ) -> list[tuple[int, int]]:
        if (
            self._video_capture is None
            or not math.isfinite(threshold)
            or threshold < 0
            or min_scene_length < 0
        ):
            return []
        total = int(self._video_capture.get(cv2.CAP_PROP_FRAME_COUNT))
        scenes = []
        previous = None
        start = 0
        try:
            for number in range(0, total, 10):
                self._video_capture.set(cv2.CAP_PROP_POS_FRAMES, number)
                ok, frame = self._video_capture.read()
                if not ok:
                    break
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if (
                    previous is not None
                    and number - start > min_scene_length
                    and np.mean(cv2.absdiff(gray, previous)) > threshold
                ):
                    scenes.append((start, number))
                    start = number
                previous = gray
            if start < total:
                scenes.append((start, total))
            return scenes
        except (cv2.error, ValueError):
            return []

    def _transcode(self, input_path: Path, output_path: Path, options: list[str]) -> bool:
        if not input_path.is_file() or output_path.exists() or output_path.is_symlink():
            return False
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".media-", dir=output_path.parent) as folder:
                staged = Path(folder) / output_path.name
                run_tool(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-v",
                        "error",
                        "-n",
                        "-protocol_whitelist",
                        "file",
                        "-i",
                        str(input_path.resolve()),
                        *options,
                        str(staged.resolve()),
                    ],
                    300,
                )
                if not staged.is_file() or not staged.stat().st_size:
                    return False
                # Same-volume, no-clobber publication (including concurrent output creation).
                os.link(staged, output_path)
            return True
        except (MediaError, OSError):
            logger.exception("Media conversion failed")
            return False

    def convert_format(
        self,
        input_path: Path,
        output_path: Path,
        target_format: str = "mp4",
        quality: str = "medium",
    ) -> bool:
        target = target_format.lower().lstrip(".")
        quality_bitrate = {"low": "800k", "medium": "2000k", "high": "5000k"}
        if (
            target not in self.ENCODING_PROFILES
            or output_path.suffix.lower() != "." + target
            or quality not in quality_bitrate
        ):
            return False
        video, audio, muxer = self.ENCODING_PROFILES[target]
        return self._transcode(
            input_path,
            output_path,
            [
                "-c:v",
                video,
                "-c:a",
                audio,
                "-b:v",
                quality_bitrate[quality],
                "-b:a",
                "128k",
                "-f",
                muxer,
            ],
        )

    def compress_video(
        self,
        input_path: Path,
        output_path: Path,
        target_size_mb: float | None = None,
        quality: str = "medium",
    ) -> bool:
        if output_path.suffix.lower() not in {".mp4", ".mkv", ".mov"}:
            return False
        bitrate = {"low": "800k", "medium": "1500k", "high": "3000k"}.get(quality)
        if bitrate is None:
            return False
        if target_size_mb is not None:
            if not math.isfinite(target_size_mb) or target_size_mb <= 0:
                return False
            metadata = self.get_metadata(input_path)
            if not metadata or metadata.duration <= 0 or not math.isfinite(metadata.duration):
                return False
            total = int(target_size_mb * 8 * 1024 * 1024 * 0.97 / metadata.duration)
            video = total - (128_000 if metadata.audio_channels else 0)
            if video < 1000:
                return False
            bitrate = str(video)  # Bits per second: deliberately no 'k' suffix.
        return self._transcode(
            input_path,
            output_path,
            ["-c:v", "libx264", "-b:v", bitrate, "-c:a", "aac", "-b:a", "128k"],
        )

    def extract_audio(self, input_path: Path, output_path: Path) -> bool:
        codec = {".mp3": "libmp3lame", ".wav": "pcm_s16le"}.get(output_path.suffix.lower())
        return self._transcode(input_path, output_path, ["-vn", "-c:a", codec]) if codec else False

    def create_timelapse(self, frame_paths: list[Path], output_path: Path, fps: int = 30) -> bool:
        if (
            not frame_paths
            or type(fps) is not int
            or not 1 <= fps <= 60
            or output_path.exists()
            or output_path.is_symlink()
            or output_path.suffix.lower() not in {".mp4", ".avi"}
        ):
            return False
        writer = None
        try:
            first = cv2.imread(str(frame_paths[0]))
            if first is None:
                return False
            height, width = first.shape[:2]
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix=".timelapse-", dir=output_path.parent
            ) as folder:
                staged = Path(folder) / output_path.name
                codec = "mp4v" if output_path.suffix.lower() == ".mp4" else "XVID"
                writer = cv2.VideoWriter(
                    str(staged), cv2.VideoWriter.fourcc(*codec), fps, (width, height)
                )
                if not writer.isOpened():
                    return False
                try:
                    for path in frame_paths:
                        frame = cv2.imread(str(path))
                        if frame is None:
                            return False
                        writer.write(cv2.resize(frame, (width, height)))
                finally:
                    writer.release()
                    writer = None
                if not validate_video_file(staged):
                    return False
                os.link(staged, output_path)
            return True
        except (OSError, cv2.error):
            return False
        finally:
            if writer is not None:
                writer.release()

    def analyze_video_quality(self, video_path: Path) -> dict[str, Any]:
        metadata = self.get_metadata(video_path)
        if metadata is None:
            return {}
        with VideoProcessor() as sample:
            if not sample.load_video(video_path):
                return {}
            frames = sample.extract_frames(
                interval=max(metadata.duration / 10, 0.001), max_frames=10
            )
        metrics = []
        for frame in frames:
            gray = cv2.cvtColor(frame.image, cv2.COLOR_BGR2GRAY)
            metrics.append(
                (
                    float(np.mean(gray)),
                    float(np.std(gray)),
                    float(cv2.Laplacian(gray, cv2.CV_64F).var()),
                )
            )
        averages = np.mean(metrics, axis=0) if metrics else (0, 0, 0)
        quality = dict(
            zip(
                ("avg_brightness", "avg_contrast", "avg_sharpness"),
                map(float, averages),
                strict=True,
            )
        )
        return {
            "metadata": {
                "duration": metadata.duration,
                "resolution": f"{metadata.width}x{metadata.height}",
                "fps": metadata.fps,
                "bitrate": metadata.bitrate,
            },
            "quality_metrics": quality,
            "estimated_quality_score": self._calculate_quality_score(quality),
            "limitation": "Heuristic image metrics, not perceptual or factual quality validation.",
        }

    def _calculate_quality_score(self, quality_metrics: dict[str, float]) -> float:
        if not quality_metrics:
            return 0.0
        brightness = max(0, 1 - abs(quality_metrics.get("avg_brightness", 0) - 128) / 128)
        contrast = min(quality_metrics.get("avg_contrast", 0) / 50, 1)
        sharpness = min(quality_metrics.get("avg_sharpness", 0) / 500, 1)
        return (brightness + contrast + sharpness) / 3 * 100


def get_supported_formats() -> list[str]:
    return list(VideoProcessor.SUPPORTED_FORMATS)


def validate_video_file(video_path: Path) -> bool:
    if not video_path.is_file():
        return False
    cap = cv2.VideoCapture(str(video_path.resolve()))
    try:
        return cap.isOpened() and cap.read()[0]
    except cv2.error:
        return False
    finally:
        cap.release()


def batch_process_videos(
    video_paths: list[Path], operation: str, output_dir: Path, **kwargs
) -> list[tuple[Path, bool]]:
    results = []
    with VideoProcessor() as processor:
        for path in video_paths:
            suffix = path.suffix
            if operation == "convert":
                suffix = "." + kwargs.get("target_format", "mp4").lower().lstrip(".")
            if operation == "extract_audio":
                suffix = ".mp3"
            output = output_dir / f"{path.stem}_processed{suffix}"
            method = {
                "compress": processor.compress_video,
                "convert": processor.convert_format,
                "extract_audio": processor.extract_audio,
            }.get(operation)
            try:
                success = bool(method and method(path, output, **kwargs))
            except (TypeError, ValueError, OSError):
                success = False
            results.append((output, success))
    return results
