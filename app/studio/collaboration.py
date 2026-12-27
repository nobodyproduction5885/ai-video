from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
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
class CollaborationUser:
    """Represents a user in the collaboration system."""

    id: str
    name: str
    email: str
    avatar: str | None = None
    is_online: bool = False
    last_seen: datetime = field(default_factory=datetime.now)
    permissions: list[str] = field(default_factory=lambda: ["read"])

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CollaborationUser:
        """Create user from dictionary data."""
        return cls(
            id=data["id"],
            name=data["name"],
            email=data["email"],
            avatar=data.get("avatar"),
            is_online=data.get("is_online", False),
            last_seen=datetime.fromisoformat(data["last_seen"])
            if "last_seen" in data
            else datetime.now(),
            permissions=data.get("permissions", ["read"]),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert user to dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "avatar": self.avatar,
            "is_online": self.is_online,
            "last_seen": self.last_seen.isoformat(),
            "permissions": self.permissions,
        }


@dataclass
class CollaborationComment:
    """Represents a comment in the collaboration system."""

    id: str
    user_id: str
    content: str
    timestamp: datetime = field(default_factory=datetime.now)
    resolved: bool = False
    replies: list[CollaborationComment] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CollaborationComment:
        """Create comment from dictionary data."""
        return cls(
            id=data["id"],
            user_id=data["user_id"],
            content=data["content"],
            timestamp=datetime.fromisoformat(data["timestamp"])
            if "timestamp" in data
            else datetime.now(),
            resolved=data.get("resolved", False),
            replies=[cls.from_dict(reply) for reply in data.get("replies", [])],
            metadata=data.get("metadata", {}),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert comment to dictionary."""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "content": self.content,
            "timestamp": self.timestamp.isoformat(),
            "resolved": self.resolved,
            "replies": [reply.to_dict() for reply in self.replies],
            "metadata": self.metadata,
        }


@dataclass
class CollaborationSession:
    """Represents a collaboration session for a video project."""

    id: str
    project_name: str
    active_users: dict[str, CollaborationUser] = field(default_factory=dict)
    comments: list[CollaborationComment] = field(default_factory=list)
    version_history: list[dict[str, Any]] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    last_activity: datetime = field(default_factory=datetime.now)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CollaborationSession:
        """Create session from dictionary data."""
        return cls(
            id=data["id"],
            project_name=data["project_name"],
            active_users={
                uid: CollaborationUser.from_dict(user)
                for uid, user in data.get("active_users", {}).items()
            },
            comments=[
                CollaborationComment.from_dict(comment) for comment in data.get("comments", [])
            ],
            version_history=data.get("version_history", []),
            created_at=datetime.fromisoformat(data["created_at"])
            if "created_at" in data
            else datetime.now(),
            last_activity=datetime.fromisoformat(data["last_activity"])
            if "last_activity" in data
            else datetime.now(),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert session to dictionary."""
        return {
            "id": self.id,
            "project_name": self.project_name,
            "active_users": {uid: user.to_dict() for uid, user in self.active_users.items()},
            "comments": [comment.to_dict() for comment in self.comments],
            "version_history": self.version_history,
            "created_at": self.created_at.isoformat(),
            "last_activity": self.last_activity.isoformat(),
        }


class CollaborationManager:
    """Manages collaboration features for video studio projects."""

    def __init__(self, studio_dir: Path):
        self.studio_dir = studio_dir
        self.collaboration_dir = studio_dir / "collaboration"

        # Ensure parent directory exists
        self.studio_dir.mkdir(exist_ok=True)
        self.collaboration_dir.mkdir(exist_ok=True)

        self.sessions: dict[str, CollaborationSession] = {}
        self.event_listeners: dict[str, list[Callable]] = {}
        self._lock = threading.Lock()

        # Auto-save every 30 seconds
        self._start_auto_save()

        self._load_sessions()

    def _start_auto_save(self) -> None:
        """Start background auto-save thread."""

        def auto_save_worker():
            while True:
                time.sleep(30)
                self._save_sessions()

        thread = threading.Thread(target=auto_save_worker, daemon=True)
        thread.start()

    def _load_sessions(self) -> None:
        """Load collaboration sessions from disk."""
        sessions_file = self.collaboration_dir / "sessions.json"
        if sessions_file.exists():
            try:
                with open(sessions_file) as f:
                    data = json.load(f)
                    for session_data in data.get("sessions", []):
                        session = CollaborationSession.from_dict(session_data)
                        self.sessions[session.id] = session
                        logger.info(f"Loaded collaboration session: {session.id}")
            except Exception as e:
                logger.error(f"Failed to load collaboration sessions: {e}")

    def _save_sessions(self) -> None:
        """Save collaboration sessions to disk."""
        sessions_file = self.collaboration_dir / "sessions.json"
        with self._lock:
            data = {"sessions": [session.to_dict() for session in self.sessions.values()]}
            try:
                with open(sessions_file, "w") as f:
                    json.dump(data, f, indent=2)
            except Exception as e:
                logger.error(f"Failed to save collaboration sessions: {e}")

    def create_session(self, project_name: str) -> CollaborationSession:
        """Create a new collaboration session for a project."""
        session_id = str(uuid4())
        session = CollaborationSession(id=session_id, project_name=project_name)

        with self._lock:
            self.sessions[session_id] = session

        self._emit_event("session_created", session)
        logger.info(f"Created collaboration session: {session_id} for project: {project_name}")
        return session

    def get_session(self, session_id: str) -> CollaborationSession | None:
        """Get a collaboration session by ID."""
        return self.sessions.get(session_id)

    def join_session(self, session_id: str, user: CollaborationUser) -> bool:
        """Join a collaboration session."""
        session = self.get_session(session_id)
        if not session:
            return False

        with self._lock:
            session.active_users[user.id] = user
            session.last_activity = datetime.now()
            user.is_online = True

        self._emit_event("user_joined", session, user)
        logger.info(f"User {user.name} joined session {session_id}")
        return True

    def leave_session(self, session_id: str, user_id: str) -> bool:
        """Leave a collaboration session."""
        session = self.get_session(session_id)
        if not session or user_id not in session.active_users:
            return False

        user = session.active_users[user_id]
        with self._lock:
            user.is_online = False
            user.last_seen = datetime.now()
            # Keep user in active_users for history, but mark as offline

        self._emit_event("user_left", session, user)
        logger.info(f"User {user.name} left session {session_id}")
        return True

    def add_comment(self, session_id: str, comment: CollaborationComment) -> bool:
        """Add a comment to a collaboration session."""
        session = self.get_session(session_id)
        if not session:
            return False

        with self._lock:
            session.comments.append(comment)
            session.last_activity = datetime.now()

        self._emit_event("comment_added", session, comment)
        logger.info(f"Added comment to session {session_id}: {comment.content[:50]}...")
        return True

    def resolve_comment(self, session_id: str, comment_id: str, user_id: str) -> bool:
        """Resolve a comment in a collaboration session."""
        session = self.get_session(session_id)
        if not session:
            return False

        comment = next((c for c in session.comments if c.id == comment_id), None)
        if not comment:
            return False

        with self._lock:
            comment.resolved = True
            session.last_activity = datetime.now()

        self._emit_event("comment_resolved", session, comment)
        logger.info(f"Resolved comment {comment_id} in session {session_id}")
        return True

    def add_version(self, session_id: str, version_data: dict[str, Any]) -> bool:
        """Add a version entry to the session's version history."""
        session = self.get_session(session_id)
        if not session:
            return False

        version_entry = {
            "id": str(uuid4()),
            "timestamp": datetime.now().isoformat(),
            "data": version_data,
        }

        with self._lock:
            session.version_history.append(version_entry)
            session.last_activity = datetime.now()

        self._emit_event("version_added", session, version_entry)
        logger.info(f"Added version to session {session_id}")
        return True

    def get_active_sessions(self) -> list[CollaborationSession]:
        """Get all active collaboration sessions."""
        return [
            session
            for session in self.sessions.values()
            if session.active_users
            and any(user.is_online for user in session.active_users.values())
        ]

    def get_session_comments(self, session_id: str) -> list[CollaborationComment]:
        """Get all comments for a session."""
        session = self.get_session(session_id)
        return session.comments if session else []

    def get_session_users(self, session_id: str) -> list[CollaborationUser]:
        """Get all users in a session."""
        session = self.get_session(session_id)
        return list(session.active_users.values()) if session else []

    def add_event_listener(self, event_type: str, callback: Callable) -> None:
        """Add an event listener for collaboration events."""
        if event_type not in self.event_listeners:
            self.event_listeners[event_type] = []
        self.event_listeners[event_type].append(callback)

    def _emit_event(self, event_type: str, *args) -> None:
        """Emit an event to all registered listeners."""
        if event_type in self.event_listeners:
            for callback in self.event_listeners[event_type]:
                try:
                    callback(*args)
                except Exception as e:
                    logger.error(f"Error in event listener for {event_type}: {e}")

    def cleanup_inactive_sessions(self, max_age_hours: int = 24) -> int:
        """Clean up inactive collaboration sessions."""
        cutoff_time = datetime.now().replace(hour=datetime.now().hour - max_age_hours)
        inactive_sessions = []

        with self._lock:
            for session_id, session in self.sessions.items():
                if session.last_activity < cutoff_time:
                    inactive_sessions.append(session_id)

            for session_id in inactive_sessions:
                del self.sessions[session_id]

        if inactive_sessions:
            self._save_sessions()
            logger.info(f"Cleaned up {len(inactive_sessions)} inactive collaboration sessions")

        return len(inactive_sessions)
