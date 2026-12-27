"""Caller-owned scene cache storage fails closed and remains bounded."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.composition import scene_cache
from app.composition.packages import CompositionError, canonical, digest
from app.composition.scene_cache import SceneCache, cache_schema
from app.media_runtime import MediaError, RenderCancelled


KEY_A = "1" * 64
KEY_B = "2" * 64
KEY_C = "3" * 64


def cache(root: Path, budget: int = 1_000_000, **kwargs) -> SceneCache:
    return SceneCache(root, budget, deadline=time.monotonic() + 30, **kwargs)


def video(tmp_path: Path, size: int = 1024) -> Path:
    path = tmp_path / "video.mp4"
    path.write_bytes(b"v" * size)
    return path


def inventory(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_store_lookup_canonical_manifest_and_budget(tmp_path):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        assert owner.lookup(KEY_A) == (None, "absent")
        stored = owner.store(KEY_A, {"z": 3, "a": "one"}, source)
        entry, reason = owner.lookup(KEY_A)
        assert reason == "hit" and entry is not None
        assert entry.artifact == {"a": "one", "z": 3}
        assert entry.video.read_bytes() == source.read_bytes()
        manifest_path = owner.root / KEY_A / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        assert canonical(manifest) == manifest_path.read_bytes()
        assert manifest["files"]["video.mp4"] == {
            "sha256": digest(source.read_bytes()),
            "size": 1024,
        }
        assert stored["bytes"] == sum(len(data) for data in inventory(owner.root).values())
        assert stored["bytes"] <= stored["max_bytes"]
        assert stored["entry_bytes"] < stored["bytes"]
    assert not (tmp_path / "cache" / ".lock").exists()
    assert source.read_bytes() == b"v" * 1024
    assert cache_schema()["additionalProperties"] is False


@pytest.mark.parametrize(
    "mutation", ["artifact", "video", "manifest", "unknown", "duplicate", "key"]
)
def test_corrupt_or_truncated_entry_is_a_miss(tmp_path, mutation):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        owner.store(KEY_A, {"identity": "one"}, source)
        entry = owner.root / KEY_A
        if mutation in {"artifact", "video", "manifest"}:
            name = {"artifact": "artifact.json", "video": "video.mp4", "manifest": "manifest.json"}[
                mutation
            ]
            (entry / name).write_bytes((entry / name).read_bytes()[:4])
        else:
            manifest = json.loads((entry / "manifest.json").read_bytes())
            if mutation == "unknown":
                manifest["unknown"] = True
            elif mutation == "key":
                manifest["key"] = KEY_B
            else:
                data = canonical(manifest)
                (entry / "manifest.json").write_bytes(
                    data[:-1] + b',"key":"' + KEY_A.encode() + b'"}'
                )
            if mutation != "duplicate":
                (entry / "manifest.json").write_bytes(canonical(manifest))
        assert owner.lookup(KEY_A) == (None, "corrupt")
        owner.discard(KEY_A)
        assert owner.lookup(KEY_A) == (None, "absent")


@pytest.mark.parametrize("field,value", [("schema", "ai-video-scene-cache/v2"), ("revision", 2)])
def test_version_mismatch_is_a_miss(tmp_path, field, value):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        owner.store(KEY_A, {}, source)
        path = owner.root / KEY_A / "manifest.json"
        data = json.loads(path.read_bytes())
        data[field] = value
        path.write_bytes(canonical(data))
        assert owner.lookup(KEY_A) == (None, "schema-mismatch")


@pytest.mark.parametrize("name", ["manifest.json", "artifact.json", "video.mp4"])
def test_missing_entry_file_is_a_miss(tmp_path, name):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        owner.store(KEY_A, {}, source)
        (owner.root / KEY_A / name).unlink()
        assert owner.lookup(KEY_A) == (None, "corrupt")


def test_oversize_does_not_evict_existing_or_publish(tmp_path):
    source = video(tmp_path)
    root = tmp_path / "cache"
    with cache(root, 2200) as owner:
        owner.store(KEY_A, {}, source)
        before = inventory(root)
        source.write_bytes(b"v" * 2200)
        with pytest.raises(CompositionError, match="budget"):
            owner.store(KEY_B, {}, source)
        assert inventory(root) == before
        assert owner.lookup(KEY_A)[1] == "hit"


def test_eviction_uses_lexicographic_keys_not_age_or_enumeration(tmp_path):
    source = video(tmp_path)
    with cache(tmp_path / "sizing") as owner:
        entry_size = owner.store(KEY_A, {}, source)["entry_bytes"]
        marker_size = owner.stats()["bytes"] - entry_size
    with cache(tmp_path / "cache", entry_size * 2 + marker_size) as owner:
        owner.store(KEY_B, {}, source)
        owner.store(KEY_A, {}, source)
        result = owner.store(KEY_C, {}, source)
        assert result["evicted_keys"] == [KEY_A]
        assert owner.lookup(KEY_A)[1] == "absent"
        assert owner.lookup(KEY_B)[1] == "hit"
        assert owner.lookup(KEY_C)[1] == "hit"
        assert owner.stats()["bytes"] <= owner.max_bytes


def test_smaller_budget_deterministically_evicts_on_open(tmp_path):
    source = video(tmp_path)
    root = tmp_path / "cache"
    with cache(root) as owner:
        one = owner.store(KEY_A, {}, source)
        owner.store(KEY_B, {}, source)
    with cache(root, one["bytes"]) as owner:
        assert owner.lookup(KEY_A)[1] == "absent"
        assert owner.lookup(KEY_B)[1] == "hit"


def test_lock_never_removed_by_another_owner(tmp_path):
    root = tmp_path / "cache"
    with cache(root):
        with pytest.raises(CompositionError, match="busy"):
            with cache(root):
                pytest.fail("Second owner acquired cache")
        assert (root / ".lock").exists()
    (root / ".lock").touch()
    with pytest.raises(CompositionError, match="busy"):
        with cache(root):
            pass
    assert (root / ".lock").exists()


@pytest.mark.parametrize("budget", [True, 0, -1, "10000", 10.5])
def test_budget_must_be_explicit_positive_integer(tmp_path, budget):
    with pytest.raises(CompositionError, match="budget"):
        cache(tmp_path / "cache", budget)


def test_unowned_root_is_never_adopted_or_cleaned(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    (root / "user.txt").write_bytes(b"keep")
    before = inventory(root)
    with pytest.raises(CompositionError, match="caller-owned"):
        with cache(root):
            pass
    assert inventory(root) == before


def test_unowned_entry_content_rejects_cleanup(tmp_path):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        owner.store(KEY_A, {}, source)
        (owner.root / KEY_A / "unowned.txt").write_bytes(b"keep")
        before = inventory(owner.root)
        with pytest.raises(CompositionError):
            owner.discard(KEY_A)
        assert inventory(owner.root) == before


def test_partial_pending_directory_never_hit_and_cleaned_on_open(tmp_path):
    root = tmp_path / "cache"
    with cache(root):
        pass
    pending = root / f".pending-{KEY_A}"
    pending.mkdir()
    (pending / "video.mp4").write_bytes(b"partial")
    with cache(root) as owner:
        assert not pending.exists()
        assert owner.lookup(KEY_A) == (None, "absent")


def test_publication_failure_removes_pending_and_never_hits(tmp_path, monkeypatch):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        real_write = owner._write

        def fail_manifest(path, data):
            if path.name == "manifest.json":
                raise OSError("injected write interruption")
            real_write(path, data)

        monkeypatch.setattr(owner, "_write", fail_manifest)
        with pytest.raises(OSError, match="interruption"):
            owner.store(KEY_A, {}, source)
        assert owner.lookup(KEY_A) == (None, "absent")
        assert not list(owner.root.glob(".pending-*"))


def test_atomic_rename_failure_never_hits(tmp_path, monkeypatch):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        original = Path.rename

        def fail_pending(path, target):
            if path.name.startswith(".pending-"):
                raise OSError("injected rename failure")
            return original(path, target)

        monkeypatch.setattr(Path, "rename", fail_pending)
        with pytest.raises(OSError, match="rename failure"):
            owner.store(KEY_A, {}, source)
        assert owner.lookup(KEY_A) == (None, "absent")
        assert not list(owner.root.glob(".pending-*"))


def test_cancel_before_open_does_not_create_cache(tmp_path):
    stop = tmp_path / "cancel"
    stop.touch()
    with pytest.raises(RenderCancelled):
        with cache(tmp_path / "cache", cancel_file=stop):
            pass
    assert not (tmp_path / "cache").exists()


def test_cancel_during_publication_cleans_pending_and_releases_lock(tmp_path, monkeypatch):
    source = video(tmp_path)
    stop = tmp_path / "cancel"
    root = tmp_path / "cache"
    with pytest.raises(RenderCancelled), cache(root, cancel_file=stop) as owner:
        real_write = owner._write

        def cancel_after_artifact(path, data):
            real_write(path, data)
            if path.name == "artifact.json":
                stop.touch()

        monkeypatch.setattr(owner, "_write", cancel_after_artifact)
        owner.store(KEY_A, {}, source)
    assert not (root / ".lock").exists()
    assert not (root / KEY_A).exists()
    assert not list(root.glob(".pending-*"))


def test_timeout_does_not_create_cache(tmp_path):
    with pytest.raises(MediaError, match="time budget"):
        with SceneCache(tmp_path / "cache", 1000, deadline=time.monotonic() - 1):
            pass
    assert not (tmp_path / "cache").exists()


def test_cache_operations_require_exclusive_context(tmp_path):
    owner = cache(tmp_path / "cache")
    with pytest.raises(CompositionError, match="context"):
        owner.lookup(KEY_A)


def test_cache_parent_traversal_rejected(tmp_path):
    with pytest.raises(CompositionError, match="parent traversal"):
        cache(tmp_path / "nonexistent" / ".." / "cache")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction")
@pytest.mark.parametrize("nested", [False, True])
def test_windows_junction_cache_root_or_ancestry_rejected(tmp_path, nested):
    target = tmp_path / "target"
    target.mkdir()
    (target / "sentinel").write_bytes(b"unchanged")
    junction = tmp_path / "junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    try:
        before = inventory(target)
        with pytest.raises(CompositionError, match="reparse"):
            cache(junction / "child" if nested else junction)
        assert inventory(target) == before
    finally:
        os.rmdir(junction)


def test_streaming_copy_checks_size_before_budget_can_be_exceeded(tmp_path, monkeypatch):
    source = video(tmp_path, 2 * scene_cache.COPY_CHUNK_BYTES)
    with cache(tmp_path / "cache", 4 * scene_cache.COPY_CHUNK_BYTES) as owner:
        real_write = owner._write

        def grow_after_artifact(path, data):
            real_write(path, data)
            if path.name == "artifact.json":
                with source.open("ab") as stream:
                    stream.write(b"x")

        monkeypatch.setattr(owner, "_write", grow_after_artifact)
        with pytest.raises(CompositionError, match="changed"):
            owner.store(KEY_A, {}, source)
        assert owner.lookup(KEY_A) == (None, "absent")
        assert owner.stats()["bytes"] < 1000


@pytest.mark.parametrize("data", [b'{"a":1,"a":2}', b'{ "a": 1 }', b"[]"])
def test_artifact_json_remains_strict_even_with_matching_file_hash(tmp_path, data):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        owner.store(KEY_A, {}, source)
        entry = owner.root / KEY_A
        (entry / "artifact.json").write_bytes(data)
        manifest = json.loads((entry / "manifest.json").read_bytes())
        manifest["files"]["artifact.json"] = {"sha256": digest(data), "size": len(data)}
        (entry / "manifest.json").write_bytes(canonical(manifest))
        assert owner.lookup(KEY_A) == (None, "corrupt")


def test_bounded_manifest_read(tmp_path):
    source = video(tmp_path)
    with cache(tmp_path / "cache", 3_000_000) as owner:
        owner.store(KEY_A, {}, source)
        (owner.root / KEY_A / "manifest.json").write_bytes(
            b"x" * (scene_cache.MAX_METADATA_BYTES + 1)
        )
        assert owner.lookup(KEY_A) == (None, "corrupt")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction")
def test_windows_junction_cache_entry_is_never_read_or_removed(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "video.mp4").write_bytes(b"unchanged")
    with cache(tmp_path / "cache") as owner:
        junction = owner.root / KEY_A
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        try:
            before = inventory(target)
            with pytest.raises(CompositionError, match="reparse"):
                owner.lookup(KEY_A)
            with pytest.raises(CompositionError, match="reparse"):
                owner.discard(KEY_A)
            assert inventory(target) == before
        finally:
            os.rmdir(junction)


def test_hardlinked_cache_content_is_rejected_without_mutating_target(tmp_path):
    source = video(tmp_path)
    with cache(tmp_path / "cache") as owner:
        owner.store(KEY_A, {}, source)
        cached_video = owner.root / KEY_A / "video.mp4"
        cached_video.unlink()
        os.link(source, cached_video)
        with pytest.raises(CompositionError, match="regular files"):
            owner.lookup(KEY_A)
        with pytest.raises(CompositionError, match="regular files"):
            owner.discard(KEY_A)
        assert source.read_bytes() == b"v" * 1024
