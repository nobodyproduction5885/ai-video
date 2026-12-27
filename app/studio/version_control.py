from __future__ import annotations

import hashlib
import json
import logging
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..config import SETTINGS
from ..logging_utils import setup_logging


setup_logging(SETTINGS.log_level)
logger = logging.getLogger(__name__)


@dataclass
class VideoVersion:
    """Represents a version of a video file."""

    id: str
    file_path: Path
    hash: str
    timestamp: datetime = field(default_factory=datetime.now)
    metadata: dict[str, Any] = field(default_factory=dict)
    parent_version: str | None = None
    author: str | None = None
    message: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VideoVersion:
        """Create version from dictionary data."""
        return cls(
            id=data["id"],
            file_path=Path(data["file_path"]),
            hash=data["hash"],
            timestamp=datetime.fromisoformat(data["timestamp"])
            if "timestamp" in data
            else datetime.now(),
            metadata=data.get("metadata", {}),
            parent_version=data.get("parent_version"),
            author=data.get("author"),
            message=data.get("message", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert version to dictionary."""
        return {
            "id": self.id,
            "file_path": str(self.file_path),
            "hash": self.hash,
            "timestamp": self.timestamp.isoformat(),
            "metadata": self.metadata,
            "parent_version": self.parent_version,
            "author": self.author,
            "message": self.message,
        }


@dataclass
class VideoBranch:
    """Represents a branch in the version control system."""

    name: str
    head_version: str | None = None
    created_at: datetime = field(default_factory=datetime.now)
    description: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VideoBranch:
        """Create branch from dictionary data."""
        return cls(
            name=data["name"],
            head_version=data.get("head_version"),
            created_at=datetime.fromisoformat(data["created_at"])
            if "created_at" in data
            else datetime.now(),
            description=data.get("description", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert branch to dictionary."""
        return {
            "name": self.name,
            "head_version": self.head_version,
            "created_at": self.created_at.isoformat(),
            "description": self.description,
        }


class VideoVersionControl:
    """Version control system for video files."""

    def __init__(self, project_path: Path):
        self.project_path = project_path
        self.vcs_dir = project_path / ".vcs"
        self.versions_dir = self.vcs_dir / "versions"
        self.branches_dir = self.vcs_dir / "branches"
        self.objects_dir = self.vcs_dir / "objects"

        self.versions: dict[str, VideoVersion] = {}
        self.branches: dict[str, VideoBranch] = {}
        self.current_branch = "main"

        self._ensure_directories()
        self._load_data()

    def _ensure_directories(self) -> None:
        """Ensure VCS directories exist."""
        self.vcs_dir.mkdir(exist_ok=True)
        self.versions_dir.mkdir(exist_ok=True)
        self.branches_dir.mkdir(exist_ok=True)
        self.objects_dir.mkdir(exist_ok=True)

    def _load_data(self) -> None:
        """Load versions and branches from disk."""
        # Load versions
        versions_file = self.vcs_dir / "versions.json"
        if versions_file.exists():
            try:
                with open(versions_file) as f:
                    data = json.load(f)
                    for version_data in data.get("versions", []):
                        version = VideoVersion.from_dict(version_data)
                        self.versions[version.id] = version
            except Exception as e:
                logger.error(f"Failed to load versions: {e}")

        # Load branches
        branches_file = self.vcs_dir / "branches.json"
        if branches_file.exists():
            try:
                with open(branches_file) as f:
                    data = json.load(f)
                    for branch_data in data.get("branches", []):
                        branch = VideoBranch.from_dict(branch_data)
                        self.branches[branch.name] = branch
            except Exception as e:
                logger.error(f"Failed to load branches: {e}")

        # Create main branch if it doesn't exist
        if "main" not in self.branches:
            self.branches["main"] = VideoBranch(name="main")
            self._save_branches()

    def _save_versions(self) -> None:
        """Save versions to disk."""
        versions_file = self.vcs_dir / "versions.json"
        data = {"versions": [version.to_dict() for version in self.versions.values()]}
        try:
            with open(versions_file, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save versions: {e}")

    def _save_branches(self) -> None:
        """Save branches to disk."""
        branches_file = self.vcs_dir / "branches.json"
        data = {"branches": [branch.to_dict() for branch in self.branches.values()]}
        try:
            with open(branches_file, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save branches: {e}")

    def _calculate_file_hash(self, file_path: Path) -> str:
        """Calculate SHA256 hash of a file."""
        hash_sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                hash_sha256.update(chunk)
        return hash_sha256.hexdigest()

    def _store_file_object(self, file_path: Path, version_id: str) -> str:
        """Store a copy of the file in the objects directory."""
        file_hash = self._calculate_file_hash(file_path)
        object_path = self.objects_dir / file_hash

        if not object_path.exists():
            shutil.copy2(file_path, object_path)

        return file_hash

    def commit_file(
        self, file_path: Path, author: str | None = None, message: str = ""
    ) -> VideoVersion | None:
        """Commit a file to version control."""
        if not file_path.exists():
            logger.error(f"File does not exist: {file_path}")
            return None

        # Calculate file hash
        file_hash = self._calculate_file_hash(file_path)

        # Check if file has changed
        current_branch = self.branches.get(self.current_branch)
        if current_branch and current_branch.head_version:
            head_version = self.versions.get(current_branch.head_version)
            if (
                head_version
                and head_version.hash == file_hash
                and head_version.file_path == file_path
            ):
                logger.info(f"No changes detected for {file_path}")
                return head_version

        # Store file object
        self._store_file_object(file_path, str(uuid4()))

        # Create new version
        parent_version = current_branch.head_version if current_branch else None
        version = VideoVersion(
            id=str(uuid4()),
            file_path=file_path,
            hash=file_hash,
            parent_version=parent_version,
            author=author,
            message=message,
        )

        self.versions[version.id] = version

        # Update branch head
        if current_branch:
            current_branch.head_version = version.id

        self._save_versions()
        self._save_branches()

        logger.info(f"Committed version {version.id} for {file_path}")
        return version

    def get_file_history(self, file_path: Path) -> list[VideoVersion]:
        """Get the version history for a file."""
        file_versions = [v for v in self.versions.values() if v.file_path == file_path]
        return sorted(file_versions, key=lambda v: v.timestamp, reverse=True)

    def checkout_version(self, version_id: str, target_path: Path | None = None) -> bool:
        """Checkout a specific version of a file."""
        version = self.versions.get(version_id)
        if not version:
            logger.error(f"Version not found: {version_id}")
            return False

        object_path = self.objects_dir / version.hash
        if not object_path.exists():
            logger.error(f"File object not found: {version.hash}")
            return False

        target = target_path or version.file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(object_path, target)

        logger.info(f"Checked out version {version_id} to {target}")
        return True

    def create_branch(self, name: str, from_branch: str | None = None) -> VideoBranch | None:
        """Create a new branch."""
        if name in self.branches:
            logger.error(f"Branch already exists: {name}")
            return None

        from_branch_name = from_branch or self.current_branch
        source_branch = self.branches.get(from_branch_name)
        if not source_branch:
            logger.error(f"Source branch not found: {from_branch_name}")
            return None

        branch = VideoBranch(
            name=name,
            head_version=source_branch.head_version,
            description=f"Branch created from {from_branch_name}",
        )

        self.branches[name] = branch
        self._save_branches()

        logger.info(f"Created branch: {name}")
        return branch

    def switch_branch(self, name: str) -> bool:
        """Switch to a different branch."""
        if name not in self.branches:
            logger.error(f"Branch not found: {name}")
            return False

        self.current_branch = name
        logger.info(f"Switched to branch: {name}")
        return True

    def merge_branches(
        self, source_branch: str, target_branch: str, author: str | None = None
    ) -> bool:
        """Merge one branch into another."""
        source = self.branches.get(source_branch)
        target = self.branches.get(target_branch)

        if not source or not target:
            logger.error(f"Branch not found: {source_branch} or {target_branch}")
            return False

        if not source.head_version:
            logger.info(f"Nothing to merge from {source_branch}")
            return True

        # For simplicity, just update target head to source head
        # In a real VCS, this would involve merge conflict resolution
        target.head_version = source.head_version
        self._save_branches()

        logger.info(f"Merged {source_branch} into {target_branch}")
        return True

    def get_branches(self) -> list[VideoBranch]:
        """Get all branches."""
        return list(self.branches.values())

    def get_current_branch(self) -> VideoBranch | None:
        """Get the current branch."""
        return self.branches.get(self.current_branch)

    def get_version_diff(self, version_id1: str, version_id2: str) -> dict[str, Any]:
        """Get differences between two versions."""
        version1 = self.versions.get(version_id1)
        version2 = self.versions.get(version_id2)

        if not version1 or not version2:
            return {"error": "Version not found"}

        # For now, just return basic metadata diff
        # In a real implementation, this would compare file contents
        return {
            "version1": version1.to_dict(),
            "version2": version2.to_dict(),
            "differences": {
                "timestamp_diff": (version2.timestamp - version1.timestamp).total_seconds(),
                "author_changed": version1.author != version2.author,
                "message_changed": version1.message != version2.message,
            },
        }
