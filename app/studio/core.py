from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import SETTINGS
from ..logging_utils import setup_logging
from .collaboration import CollaborationManager
from .version_control import VideoVersionControl


setup_logging(SETTINGS.log_level)
logger = logging.getLogger(__name__)


@dataclass
class VideoStudioProject:
    """Represents a video studio project."""

    name: str
    path: Path
    templates: list[str] = field(default_factory=list)
    editors: list[str] = field(default_factory=list)
    generators: list[str] = field(default_factory=list)
    workflows: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    version_control: VideoVersionControl | None = None

    def __post_init__(self):
        """Initialize version control for the project."""
        if self.version_control is None:
            self.version_control = VideoVersionControl(self.path)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VideoStudioProject:
        """Create project from dictionary data."""
        return cls(
            name=data["name"],
            path=Path(data["path"]),
            templates=data.get("templates", []),
            editors=data.get("editors", []),
            generators=data.get("generators", []),
            workflows=data.get("workflows", []),
            config=data.get("config", {}),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert project to dictionary."""
        return {
            "name": self.name,
            "path": str(self.path),
            "templates": self.templates,
            "editors": self.editors,
            "generators": self.generators,
            "workflows": self.workflows,
            "config": self.config,
        }


class VideoStudioPlugin(ABC):
    """Abstract base class for video studio plugins."""

    def __init__(self, name: str, version: str = "1.0.0"):
        self.name = name
        self.version = version

    @abstractmethod
    def get_capabilities(self) -> list[str]:
        """Return list of capabilities provided by this plugin."""
        pass

    @abstractmethod
    def initialize(self) -> None:
        """Initialize the plugin."""
        pass

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"


class VideoEditorPlugin(VideoStudioPlugin):
    """Plugin for AI-powered video editing capabilities."""

    def get_capabilities(self) -> list[str]:
        return [
            "auto_edit",
            "scene_detection",
            "color_correction",
            "audio_sync",
            "effects_application",
        ]

    def initialize(self) -> None:
        logger.info(f"Initializing video editor plugin: {self.name}")


class ContentGeneratorPlugin(VideoStudioPlugin):
    """Plugin for AI content generation."""

    def get_capabilities(self) -> list[str]:
        return [
            "script_generation",
            "scene_creation",
            "dialogue_writing",
            "visual_storytelling",
            "content_optimization",
        ]

    def initialize(self) -> None:
        logger.info(f"Initializing content generator plugin: {self.name}")


class WorkflowEnginePlugin(VideoStudioPlugin):
    """Plugin for automated video production workflows."""

    def get_capabilities(self) -> list[str]:
        return [
            "pipeline_automation",
            "batch_processing",
            "quality_assurance",
            "distribution_management",
            "collaboration_tools",
        ]

    def initialize(self) -> None:
        logger.info(f"Initializing workflow engine plugin: {self.name}")


class VideoStudio:
    """Main video studio framework for AI video production development."""

    def __init__(self, workspace_path: Path | None = None):
        self.workspace_path = workspace_path or Path.cwd()
        self.projects: dict[str, VideoStudioProject] = {}
        self.plugins: dict[str, VideoStudioPlugin] = {}
        self.templates: dict[str, dict[str, Any]] = {}

        # Create studio directories
        self.studio_dir = self.workspace_path / ".video-studio"
        self.projects_dir = self.studio_dir / "projects"

        # Find templates directory relative to this module
        import app.studio

        studio_module_path = Path(app.studio.__file__).parent
        self.templates_dir = studio_module_path.parent / "templates"

        # Initialize collaboration manager
        self.collaboration = CollaborationManager(self.studio_dir)

        self._ensure_directories()
        self._load_plugins()
        self._load_projects()
        self._load_templates()

    def _ensure_directories(self) -> None:
        """Ensure required directories exist."""
        self.studio_dir.mkdir(exist_ok=True)
        self.projects_dir.mkdir(exist_ok=True)
        self.templates_dir.mkdir(exist_ok=True)

    def _load_plugins(self) -> None:
        """Load and initialize default plugins."""
        plugins = [
            VideoEditorPlugin("video-editor", "1.0.0"),
            ContentGeneratorPlugin("content-generator", "1.0.0"),
            WorkflowEnginePlugin("workflow-engine", "1.0.0"),
        ]

        for plugin in plugins:
            try:
                plugin.initialize()
                self.plugins[plugin.name] = plugin
                logger.info(f"Registered plugin: {plugin}")
            except Exception as e:
                logger.error(f"Failed to load plugin {plugin.name}: {e}")

    def _load_projects(self) -> None:
        """Load existing projects from disk."""
        projects_file = self.studio_dir / "projects.json"
        if projects_file.exists():
            try:
                with open(projects_file) as f:
                    data = json.load(f)
                    for project_data in data.get("projects", []):
                        project = VideoStudioProject.from_dict(project_data)
                        self.projects[project.name] = project
                        logger.info(f"Loaded project: {project.name}")
            except Exception as e:
                logger.error(f"Failed to load projects: {e}")

    def _load_templates(self) -> None:
        """Load available project templates."""
        if self.templates_dir.exists():
            for template_file in self.templates_dir.glob("*.json"):
                try:
                    with open(template_file) as f:
                        template_data = json.load(f)
                        template_name = template_file.stem
                        self.templates[template_name] = template_data
                        logger.info(f"Loaded template: {template_name}")
                except Exception as e:
                    logger.error(f"Failed to load template {template_file}: {e}")

    def _save_projects(self) -> None:
        """Save projects to disk."""
        projects_file = self.studio_dir / "projects.json"
        data = {"projects": [project.to_dict() for project in self.projects.values()]}
        try:
            with open(projects_file, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save projects: {e}")

    def create_project(
        self, name: str, template: str | None = None, path: Path | None = None
    ) -> VideoStudioProject:
        """Create a new video studio project."""
        if name in self.projects:
            raise ValueError(f"Project '{name}' already exists")

        project_path = path or (self.workspace_path / name)
        project_path.mkdir(exist_ok=True)

        project = VideoStudioProject(name=name, path=project_path)

        if template and template in self.templates:
            self._apply_template(project, template)

        self.projects[name] = project
        self._save_projects()

        logger.info(f"Created project: {name} at {project_path}")
        return project

    def _apply_template(self, project: VideoStudioProject, template_name: str) -> None:
        """Apply a template to a project."""
        template = self.templates[template_name]

        # Create project structure
        for file_path, content in template.get("files", {}).items():
            full_path = project.path / file_path
            full_path.parent.mkdir(parents=True, exist_ok=True)

            if isinstance(content, str):
                with open(full_path, "w") as f:
                    f.write(content)
            elif isinstance(content, dict):
                with open(full_path, "w") as f:
                    json.dump(content, f, indent=2)

        # Update project metadata
        project.templates.append(template_name)
        project.config.update(template.get("config", {}))

        logger.info(f"Applied template {template_name} to project {project.name}")

    def get_projects(self) -> list[VideoStudioProject]:
        """Get all projects."""
        return list(self.projects.values())

    def get_plugins(self) -> list[VideoStudioPlugin]:
        """Get all registered plugins."""
        return list(self.plugins.values())

    def get_available_templates(self) -> list[str]:
        """Get list of available template names."""
        return list(self.templates.keys())

    def get_capabilities(self) -> list[str]:
        """Get all available capabilities from plugins."""
        capabilities = set()
        for plugin in self.plugins.values():
            capabilities.update(plugin.get_capabilities())
        return sorted(list(capabilities))

    # Collaboration methods
    def create_collaboration_session(self, project_name: str):
        """Create a collaboration session for a project."""
        return self.collaboration.create_session(project_name)

    def join_collaboration_session(self, session_id: str, user):
        """Join a collaboration session."""
        return self.collaboration.join_session(session_id, user)

    def leave_collaboration_session(self, session_id: str, user_id: str):
        """Leave a collaboration session."""
        return self.collaboration.leave_session(session_id, user_id)

    def add_collaboration_comment(self, session_id: str, comment):
        """Add a comment to a collaboration session."""
        return self.collaboration.add_comment(session_id, comment)

    def resolve_collaboration_comment(self, session_id: str, comment_id: str, user_id: str):
        """Resolve a comment in a collaboration session."""
        return self.collaboration.resolve_comment(session_id, comment_id, user_id)

    def get_active_collaboration_sessions(self):
        """Get all active collaboration sessions."""
        return self.collaboration.get_active_sessions()

    def get_collaboration_session_comments(self, session_id: str):
        """Get comments for a collaboration session."""
        return self.collaboration.get_session_comments(session_id)

    def get_collaboration_session_users(self, session_id: str):
        """Get users in a collaboration session."""
        return self.collaboration.get_session_users(session_id)

    # Version control methods
    def commit_project_file(
        self, project_name: str, file_path: Path, author: str | None = None, message: str = ""
    ):
        """Commit a file in a project to version control."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return None
        return project.version_control.commit_file(file_path, author, message)

    def get_project_file_history(self, project_name: str, file_path: Path):
        """Get version history for a file in a project."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return []
        return project.version_control.get_file_history(file_path)

    def checkout_project_version(
        self, project_name: str, version_id: str, target_path: Path | None = None
    ):
        """Checkout a specific version of a file in a project."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return False
        return project.version_control.checkout_version(version_id, target_path)

    def create_project_branch(
        self, project_name: str, branch_name: str, from_branch: str | None = None
    ):
        """Create a new branch in a project."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return None
        return project.version_control.create_branch(branch_name, from_branch)

    def switch_project_branch(self, project_name: str, branch_name: str):
        """Switch to a different branch in a project."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return False
        return project.version_control.switch_branch(branch_name)

    def get_project_branches(self, project_name: str):
        """Get all branches in a project."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return []
        return project.version_control.get_branches()

    def get_project_current_branch(self, project_name: str):
        """Get the current branch in a project."""
        project = self.projects.get(project_name)
        if not project or not project.version_control:
            return None
        return project.version_control.get_current_branch()
