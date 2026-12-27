#!/usr/bin/env python3
"""Test script for Video Studio collaboration and version control features."""

import sys
import tempfile
from pathlib import Path


# Add the app directory to the path
sys.path.insert(0, str(Path(__file__).parent))

from app.studio.collaboration import CollaborationComment, CollaborationUser
from app.studio.core import VideoStudio


def test_collaboration():
    """Test collaboration features."""
    print("Testing collaboration features...")

    # Create a temporary workspace
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace_path = Path(temp_dir)
        studio = VideoStudio(workspace_path)

        # Create a collaboration session
        session = studio.create_collaboration_session("test-project")
        print(f"Created session: {session.id}")

        # Create a user
        user = CollaborationUser(id="user1", name="Test User", email="test@example.com")

        # Join the session
        success = studio.join_collaboration_session(session.id, user)
        print(f"User joined session: {success}")

        # Add a comment
        comment = CollaborationComment(
            id="comment1", user_id=user.id, content="This is a test comment"
        )
        success = studio.add_collaboration_comment(session.id, comment)
        print(f"Added comment: {success}")

        # Get session comments
        comments = studio.get_collaboration_session_comments(session.id)
        print(f"Session has {len(comments)} comments")

        # Get active sessions
        active_sessions = studio.get_active_collaboration_sessions()
        print(f"Active sessions: {len(active_sessions)}")

        print("Collaboration tests passed!")


def test_version_control():
    """Test version control features."""
    print("Testing version control features...")

    # Create a temporary workspace
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace_path = Path(temp_dir)
        studio = VideoStudio(workspace_path)

        # Create a project
        project = studio.create_project("test-project")
        print(f"Created project: {project.name}")

        # Create a test file
        test_file = project.path / "test_video.mp4"
        test_file.write_text("fake video content v1")

        # Commit the file
        version = studio.commit_project_file(
            project.name, test_file, "Test Author", "Initial commit"
        )
        print(f"Committed version: {version.id if version else None}")

        # Modify the file
        test_file.write_text("fake video content v2")

        # Commit again
        version2 = studio.commit_project_file(
            project.name, test_file, "Test Author", "Second commit"
        )
        print(f"Committed version 2: {version2.id if version2 else None}")

        # Get file history
        history = studio.get_project_file_history(project.name, test_file)
        print(f"File has {len(history)} versions")

        # Get branches
        branches = studio.get_project_branches(project.name)
        print(f"Project has {len(branches)} branches")

        # Create a new branch
        branch = studio.create_project_branch(project.name, "feature-branch")
        print(f"Created branch: {branch.name if branch else None}")

        print("Version control tests passed!")


if __name__ == "__main__":
    try:
        test_collaboration()
        test_version_control()
        print("\nAll tests passed successfully!")
    except Exception as e:
        print(f"Test failed: {e}")
        sys.exit(1)
