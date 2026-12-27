"""The same bounded input boundary for folders, JSON plus assets, and ZIP uploads."""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import warnings
import wave
import zipfile
import zlib
from array import array
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .packages import CompositionError, bounded_read, canonical, digest, read_json
from .project import atomic_write, validate_audio
from .rules import (
    MAX_BYTES,
    MAX_DECODED_PIXELS,
    MAX_FILES,
    ImageAsset,
    Production,
    SequenceAsset,
    parse_production,
    safe_path,
)


@dataclass
class ProductionInput:
    plan: Production
    media: dict[str, bytes]

    def files(self) -> dict[str, bytes]:
        return {"project.json": self.plan.encoded(), **self.media}

    def receipt_inputs(self) -> dict:
        return {
            name: {"sha256": digest(data), "size": len(data)}
            for name, data in sorted(self.media.items())
        }


def read_image(data: bytes, path: str) -> Image.Image:
    expected = "PNG" if path.lower().endswith(".png") else "JPEG"
    if Path(path).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
        raise CompositionError(f"Unsupported visual format: {path}; use PNG or JPEG.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if (
                    image.format != expected
                    or getattr(image, "n_frames", 1) != 1
                    or image.width * image.height > 4_194_304
                ):
                    raise CompositionError(f"Unsupported or oversized image: {path}.")
                image.verify()
            decoded = Image.open(io.BytesIO(data))
            with decoded:
                # Pixel coordinates are literal; no implicit EXIF orientation changes.
                return decoded.convert("RGBA")
    except (
        OSError,
        SyntaxError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ) as error:
        raise CompositionError(f"Invalid image: {path}.") from error


def _names(names) -> None:
    folded = set()
    spelling: dict[str, str] = {}
    for name in names:
        try:
            safe_path(name)
        except ValueError as error:
            raise CompositionError(str(error)) from error
        parts = name.split("/")
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            key = prefix.casefold()
            if key in spelling and spelling[key] != prefix:
                raise CompositionError("Inconsistent directory case in input paths.")
            spelling[key] = prefix
        key = name.casefold()
        if key in folded:
            raise CompositionError("Duplicate or case-colliding input paths.")
        folded.add(key)
    for name in folded:
        parts = name.split("/")
        if any("/".join(parts[:i]) in folded for i in range(1, len(parts))):
            raise CompositionError("An input file conflicts with an input directory.")


def validate_files(files: dict[str, bytes]) -> ProductionInput:
    """No writes or network access; validate all references and pin their exact bytes."""
    if (
        len(files) > MAX_FILES
        or sum(len(data) for data in files.values()) > MAX_BYTES
        or "project.json" not in files
    ):
        raise CompositionError("Missing project.json or exceeded input resource budget.")
    _names(files)
    plan = parse_production(files["project.json"])
    if "files.json" in files:
        index = read_json(files["files.json"])
        expected = {
            name: {"sha256": digest(data), "size": len(data)}
            for name, data in files.items()
            if name != "files.json"
        }
        if not isinstance(index, dict) or set(index) != set(expected):
            raise CompositionError("Bundle integrity index does not match its files.")
        for name, record in expected.items():
            actual = index[name]
            if (
                not isinstance(actual, dict)
                or set(actual) != {"sha256", "size"}
                or type(actual.get("size")) is not int
                or actual != record
            ):
                raise CompositionError(f"Bundle integrity mismatch: {name}.")
    refs = plan.references()
    needed = {ref.path for ref in refs}
    if needed & {"project.json", "files.json"}:
        raise CompositionError("Media paths cannot reference bundle metadata.")
    if set(files) - {"project.json", "files.json"} != needed:
        missing = sorted(needed - set(files))
        extra = sorted(set(files) - needed - {"project.json", "files.json"})
        raise CompositionError(
            f"Media mismatch; missing: {missing[:8]}, unreferenced: {extra[:8]}."
        )
    _names(needed)
    media = {name: files[name] for name in needed}
    for ref in refs:
        actual = digest(media[ref.path])
        if ref.sha256 is not None and ref.sha256 != actual:
            raise CompositionError(f"Asset hash mismatch: {ref.path}.")
        ref.sha256 = actual
    dimensions = {}
    pixels = 0
    audio_path = plan.audio.path if plan.audio else None
    for name in sorted(needed):
        if name == audio_path:
            continue
        with read_image(media[name], name) as image:
            dimensions[name] = image.size
            pixels += image.width * image.height
        if pixels > MAX_DECODED_PIXELS:
            raise CompositionError("Decoded image budget exceeded.")
    for asset in plan.assets.values():
        paths = [asset.path] if isinstance(asset, ImageAsset) else [f.path for f in asset.frames]
        if any(path == audio_path for path in paths):
            raise CompositionError("Audio cannot also be a visual asset.")
        if isinstance(asset, SequenceAsset) and len({dimensions[path] for path in paths}) != 1:
            raise CompositionError("All frames in a sequence must have equal dimensions.")
    snapshot = ProductionInput(plan, media)
    if plan.audio:
        prepare_audio(snapshot)  # Reject truncation/overflow before importing or starting a job.
    # Text overflow must fail at input time, not halfway through an encoder job.
    from .raster import RulesCompositor

    compositor = RulesCompositor(snapshot)
    try:
        compositor.preflight()
    finally:
        compositor.close()
    return snapshot


def _read_member(root: Path, name: str) -> bytes:
    safe_path(name)
    current = root
    if current.is_symlink() or (getattr(current.lstat(), "st_file_attributes", 0) & 0x400):
        raise CompositionError("Input root cannot be a symlink or reparse point.")
    for part in name.split("/"):
        current /= part
        if current.is_symlink() or (
            current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & 0x400
        ):
            raise CompositionError("Asset paths cannot traverse symlinks or junctions.")
    if not current.is_file():
        raise CompositionError(f"Missing asset: {name}.")
    limit = 2_000_000 if name.lower().endswith(".json") else MAX_BYTES
    return bounded_read(current, limit)


def read_zip(data: bytes) -> dict[str, bytes]:
    if len(data) > MAX_BYTES:
        raise CompositionError("Compressed bundle exceeds 128 MiB.")
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES or sum(item.file_size for item in members) > MAX_BYTES:
                raise CompositionError("Expanded bundle exceeds resource limits.")
            seen = set()
            for item in members:
                name = item.filename[:-1] if item.is_dir() else item.filename
                try:
                    safe_path(name)
                except ValueError as error:
                    raise CompositionError(str(error)) from error
                if name.casefold() in seen:
                    raise CompositionError("Duplicate or case-colliding archive member.")
                seen.add(name.casefold())
                mode = stat.S_IFMT(item.external_attr >> 16)
                if (
                    item.flag_bits & 1
                    or "\0" in item.orig_filename
                    or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                ):
                    raise CompositionError("Unsupported archive entry.")
                if item.is_dir():
                    if mode not in (0, stat.S_IFDIR) or item.file_size != 0:
                        raise CompositionError("Invalid archive directory entry.")
                    continue  # Never extract directory entries; only verified referenced files.
                if mode not in (0, stat.S_IFREG):
                    raise CompositionError("Archive links and special files are not supported.")
                if item.filename not in {"project.json", "files.json"} and Path(
                    item.filename
                ).suffix.lower() not in {".png", ".jpg", ".jpeg", ".wav"}:
                    raise CompositionError(
                        "Bundles may contain only JSON rules and supported media."
                    )
                if item.filename.endswith(".json") and item.file_size > 2_000_000:
                    raise CompositionError("Bundle JSON exceeds metadata limit.")
                with archive.open(item) as stream:
                    content = stream.read(item.file_size + 1)
                if len(content) != item.file_size:
                    raise CompositionError("Archive entry size mismatch.")
                files[item.filename] = content
        _names(files)
        return files
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, zlib.error) as error:
        raise CompositionError("Invalid production archive.") from error


def load_production(source: Path, assets_root: Path | None = None) -> ProductionInput:
    if source.suffix.lower() == ".zip" and not source.is_dir():
        if assets_root is not None:
            raise CompositionError("A ZIP is self-contained; do not supply an asset directory.")
        return validate_files(read_zip(bounded_read(source, MAX_BYTES)))
    folder = source if source.is_dir() else source.parent
    name = "project.json" if source.is_dir() else source.name
    if (folder / ".importing").exists():
        raise CompositionError("Production import is incomplete; no accepted project is available.")
    project = _read_member(folder, name)
    plan = parse_production(project)
    base = folder if assets_root is None else assets_root
    files = {"project.json": project}
    if assets_root is None and (folder / "files.json").exists():
        files["files.json"] = _read_member(folder, "files.json")
    total = sum(len(content) for content in files.values())
    for ref in plan.references():
        if ref.path not in files:
            files[ref.path] = _read_member(base, ref.path)
            total += len(files[ref.path])
            if total > MAX_BYTES:
                raise CompositionError("Production exceeds input byte budget.")
    return validate_files(files)


def _indexed(snapshot: ProductionInput) -> dict[str, bytes]:
    files = snapshot.files()
    files["files.json"] = canonical(
        {name: {"sha256": digest(data), "size": len(data)} for name, data in sorted(files.items())}
    )
    return files


def publish_production(snapshot: ProductionInput, destination: Path) -> ProductionInput:
    """Publish a new editable workspace; reserve the directory without clobbering.

    Readers reject the in-progress marker. The manifest is published last and
    the marker removal is the commit point. This is not a hostile-OS-user sandbox.
    """
    snapshot = validate_files(snapshot.files())
    files = snapshot.files()
    if destination.exists() or destination.is_symlink():
        raise CompositionError("Import destination already exists; use a new directory.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock = destination.parent / ("." + destination.name + ".import-lock")
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise CompositionError("An import to this destination is already active.") from error
    os.close(fd)
    temporary = None
    owned_destination = False
    committed = False
    try:
        temporary = Path(tempfile.mkdtemp(prefix=".production-", dir=destination.parent))
        for name, data in files.items():
            target = temporary / name
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, data)
        destination.mkdir(exist_ok=False)
        owned_destination = True
        marker = destination / ".importing"
        marker.write_bytes(b"incomplete")
        # Workspaces contain verified media and one manifest, not arbitrary ZIP paths.
        for name in sorted(set(files) - {"project.json"}):
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            (temporary / name).rename(target)
        (temporary / "project.json").rename(destination / "project.json")
        marker.unlink()
        committed = True
    finally:
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)
        if owned_destination and not committed:
            shutil.rmtree(destination, ignore_errors=True)
        lock.unlink(missing_ok=True)
    return snapshot


def import_production(
    source: Path, destination: Path, *, assets_root: Path | None = None
) -> ProductionInput:
    return publish_production(load_production(source, assets_root), destination)


def pack_production(source: Path, destination: Path) -> dict:
    if destination.suffix.lower() != ".zip":
        raise CompositionError("Production archive destination must end with .zip.")
    snapshot = load_production(source)
    files = _indexed(snapshot)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in sorted(files.items()):
            item = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(item, content)
    data = buffer.getvalue()
    validate_files(read_zip(data))
    # An interrupted write is never left at the requested final archive path.
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".bundle-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)
    return {"sha256": digest(data), "bytes": len(data), "files": len(files)}


def prepare_audio(snapshot: ProductionInput) -> bytes | None:
    plan = snapshot.plan
    audio = plan.audio
    if audio is None:
        return None
    if not audio.path.lower().endswith(".wav"):
        raise CompositionError("Audio must be PCM WAV.")
    data = snapshot.media[audio.path]
    info = validate_audio(data)
    if info["sample_width"] != 2:
        raise CompositionError("V2 audio profile requires 16-bit PCM WAV.")
    with wave.open(io.BytesIO(data), "rb") as stream:
        frames = stream.readframes(stream.getnframes())
    unit = info["channels"] * 2
    count = info["frames"]
    if audio.trim_frames is not None:
        cut = audio.trim_frames * info["rate"] // plan.fps
        if cut > count:
            raise CompositionError("Requested audio trim exceeds the supplied recording.")
        count = cut
        frames = frames[: count * unit]
    start = audio.start_frame * info["rate"] // plan.fps
    total = sum(scene.frames for scene in plan.scenes) * info["rate"] // plan.fps
    if start + count > total:
        raise CompositionError("Audio exceeds timeline; specify an explicit trim_frames value.")
    if audio.gain != 1:
        import sys

        samples = array("h")
        samples.frombytes(frames)
        if sys.byteorder != "little":
            samples.byteswap()
        for i, sample in enumerate(samples):
            samples[i] = round(sample * audio.gain)
        if sys.byteorder != "little":
            samples.byteswap()
        frames = samples.tobytes()
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(info["channels"])
        stream.setsampwidth(2)
        stream.setframerate(info["rate"])
        stream.writeframes(b"\0" * (start * unit) + frames)
    return output.getvalue()
